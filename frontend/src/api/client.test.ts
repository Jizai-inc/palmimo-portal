import { HttpResponse, http } from "msw";
import { afterEach, expect, it } from "vitest";

import { downloadAppDataApiV1AppsIdDataDownloadGet, getAppDataImageApiV1AppsIdDataImageGet } from "@/api/generated/apps/apps";
import {
  changePasswordEndpointApiV1AuthChangePasswordPost,
  logoutApiV1AuthLogoutPost,
  resetApiV1AuthResetPost,
} from "@/api/generated/auth/auth";
import { getStatusApiV1WifiStatusGet } from "@/api/generated/wifi/wifi";
import { server } from "@/test/server";

afterEach(() => localStorage.removeItem("palmimo.session"));

it("reads the session token again after another tab replaces it", async () => {
  const tokens: (string | null)[] = [];
  server.use(http.get("*/api/v1/wifi/status", ({ request }) => {
    tokens.push(request.headers.get("X-Palmimo-Session"));
    return HttpResponse.json({ state: "connected" });
  }));

  localStorage.setItem("palmimo.session", "first-session");
  await getStatusApiV1WifiStatusGet();
  localStorage.setItem("palmimo.session", "other-tab-session");
  await getStatusApiV1WifiStatusGet();

  expect(tokens).toEqual(["first-session", "other-tab-session"]);
});

it.each([
  ["logout", 200, logoutApiV1AuthLogoutPost],
  ["logout", 401, logoutApiV1AuthLogoutPost],
  ["reset", 200, resetApiV1AuthResetPost],
] as const)("preserves a newer session after %s responds with %s", async (endpoint, status, submit) => {
  let requestStarted: (token: string | null) => void = () => {};
  const sentToken = new Promise<string | null>((resolve) => { requestStarted = resolve; });
  let finish: () => void = () => {};
  const pending = new Promise<void>((resolve) => { finish = resolve; });
  localStorage.setItem("palmimo.session", "owner-session");
  server.use(http.post(`*/api/v1/auth/${endpoint}`, async ({ request }) => {
    requestStarted(request.headers.get("X-Palmimo-Session"));
    await pending;
    return HttpResponse.json({}, { status });
  }));

  const result = submit().then(() => 200, (error) => error.status as number);
  const token = await sentToken;
  localStorage.setItem("palmimo.session", "new-session");
  finish();

  expect(await result).toBe(status);
  expect(token).toBe("owner-session");
  expect(localStorage.getItem("palmimo.session")).toBe("new-session");
});

it("authenticates with the replacement token after changing the owner password", async () => {
  localStorage.setItem("palmimo.session", "owner-session");
  server.use(
    http.post("*/api/v1/auth/change-password", ({ request }) => request.headers.get("X-Palmimo-Session") === "owner-session"
      ? HttpResponse.json({ mode: "full", session_token: "replacement-session" })
      : new HttpResponse(null, { status: 401 })),
    http.get("*/api/v1/wifi/status", ({ request }) => request.headers.get("X-Palmimo-Session") === "replacement-session"
      ? HttpResponse.json({ state: "connected" })
      : new HttpResponse(null, { status: 401 })),
  );
  await changePasswordEndpointApiV1AuthChangePasswordPost({ current_password: "old", new_password: "new-password" });
  await expect(getStatusApiV1WifiStatusGet()).resolves.toMatchObject({ state: "connected" });
});

it.each([200, 403])("clears the session only after a successful reset, with HTTP %s", async (status) => {
  localStorage.setItem("palmimo.session", "owner-session");
  server.use(http.post("*/api/v1/auth/reset", () => HttpResponse.json({}, { status })));

  if (status === 200) await resetApiV1AuthResetPost();
  else await expect(resetApiV1AuthResetPost()).rejects.toMatchObject({ status });

  expect(localStorage.getItem("palmimo.session")).toBe(status === 200 ? null : "owner-session");
});

it("preserves binary bytes returned by the app data download", async () => {
  const bytes = Uint8Array.of(0, 128, 255);
  server.use(
    http.get("*/api/v1/apps/:id/data/download", () => HttpResponse.arrayBuffer(bytes.buffer)),
  );

  const download = await downloadAppDataApiV1AppsIdDataDownloadGet("zip.test", { path: "binary" });

  expect(new Uint8Array(await download.arrayBuffer())).toEqual(bytes);
});

it.each(["image/png", "image/jpeg", "image/gif", "image/webp"])("returns a Blob with unchanged %s bytes", async (type) => {
  const bytes = Uint8Array.of(0, 128, 255);
  server.use(http.get("*/api/v1/apps/:id/data/image", () =>
    HttpResponse.arrayBuffer(bytes.buffer, { headers: { "Content-Type": type } }),
  ));

  const image = await getAppDataImageApiV1AppsIdDataImageGet("zip.test", { path: "preview" });

  expect(Object.prototype.toString.call(image)).toBe("[object Blob]");
  expect(image.type).toBe(type);
  expect(new Uint8Array(await image.arrayBuffer())).toEqual(bytes);
});
