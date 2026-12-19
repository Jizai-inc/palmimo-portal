import { HttpResponse, http } from "msw";
import { expect, it } from "vitest";

import { downloadAppDataApiV1AppsIdDataDownloadGet, getAppDataImageApiV1AppsIdDataImageGet } from "@/api/generated/apps/apps";
import { server } from "@/test/server";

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
