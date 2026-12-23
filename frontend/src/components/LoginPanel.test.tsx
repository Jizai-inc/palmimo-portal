import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";

import { LoginPanel } from "@/components/LoginPanel";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";
import { getStatusApiV1WifiStatusGet } from "@/api/generated/wifi/wifi";

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.removeItem("palmimo.session");
});

function stubStatus(overrides: Partial<{ auth_state: string; device_id: string | null; state: string }> = {}) {
  server.use(
    http.get("*/api/v1/system/status", () =>
      HttpResponse.json({
        state: "unprovisioned",
        hostname: "palmimo-1234",
        auth_state: "set",
        device_id: null,
        versions: { portal: "0.1.0", sdk: null },
        last_wifi_attempt: null,
        adapters: "fake",
        state_dir: "/tmp",
        disk_free_bytes: 5_000_000_000,
        disk_total_bytes: 32_000_000_000,
        ntp_synchronized: true,
        ...overrides,
      }),
    ),
  );
}

describe("LoginPanel", () => {
  it("offers a show/hide toggle on the password field", async () => {
    stubStatus({ auth_state: "initial", device_id: "1234" });
    const user = userEvent.setup();
    renderWithProviders(<LoginPanel onLoggedIn={vi.fn()} onForgotPassword={vi.fn()} />);

    await user.click(await screen.findByRole("button", { name: "Show or hide password" }));

    expect(screen.getByLabelText("Password")).toHaveAttribute("type", "text");
  });

  it("shows the forgot-password link on the normal login screen when device_id is present", async () => {
    stubStatus({ auth_state: "set", device_id: "1234" });
    renderWithProviders(<LoginPanel onLoggedIn={vi.fn()} onForgotPassword={vi.fn()} />);

    expect(await screen.findByRole("button", { name: "Forgot your password?" })).toBeInTheDocument();
  });

  it("hides the forgot-password link when device_id is absent (DIY device)", async () => {
    stubStatus({ auth_state: "set", device_id: null });
    renderWithProviders(<LoginPanel onLoggedIn={vi.fn()} onForgotPassword={vi.fn()} />);

    await screen.findByLabelText("Password");
    expect(screen.queryByRole("button", { name: "Forgot your password?" })).not.toBeInTheDocument();
  });

  it("hides the forgot-password link on the sticker (initial) login screen even with device_id present", async () => {
    stubStatus({ auth_state: "initial", device_id: "1234" });
    renderWithProviders(<LoginPanel onLoggedIn={vi.fn()} onForgotPassword={vi.fn()} />);

    await screen.findByText("1234");
    expect(screen.queryByRole("button", { name: "Forgot your password?" })).not.toBeInTheDocument();
  });

  it("calls onForgotPassword when the link is clicked", async () => {
    stubStatus({ auth_state: "set", device_id: "1234" });
    const user = userEvent.setup();
    const onForgotPassword = vi.fn();
    renderWithProviders(<LoginPanel onLoggedIn={vi.fn()} onForgotPassword={onForgotPassword} />);

    await user.click(await screen.findByRole("button", { name: "Forgot your password?" }));

    expect(onForgotPassword).toHaveBeenCalledTimes(1);
  });

  it.each([
    "available", "read blocked", "write blocked", "read and write blocked",
  ])("authenticates requests after login with storage %s", async (storage) => {
    stubStatus({ auth_state: "set", device_id: "1234", state: "connected" });
    const user = userEvent.setup();
    const onLoggedIn = vi.fn();
    if (storage.includes("read")) {
      vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new DOMException("Storage blocked"); });
    }
    if (storage.includes("write")) {
      for (const method of ["setItem", "removeItem"] as const) {
        vi.spyOn(Storage.prototype, method).mockImplementation(() => { throw new DOMException("Storage blocked"); });
      }
    }
    let expectedToken = "owner-session";
    server.use(
      http.post("*/api/v1/auth/login", ({ request }) => request.headers.get("X-Requested-With") === "PalmimoPortal/2"
        ? HttpResponse.json({ status: "ok", mode: "full", session_token: "owner-session" })
        : new HttpResponse(null, { status: 403 })),
      http.get("*/api/v1/wifi/status", ({ request }) => request.headers.get("X-Palmimo-Session") === expectedToken
        ? HttpResponse.json({ state: "connected" })
        : new HttpResponse(null, { status: 401 })),
    );
    renderWithProviders(<LoginPanel onLoggedIn={onLoggedIn} onForgotPassword={vi.fn()} />);

    await user.type(await screen.findByLabelText("Password"), "hunter2");
    await user.click(screen.getByRole("button", { name: "Log in" }));

    await waitFor(() => expect(onLoggedIn).toHaveBeenCalledWith("full", true));
    if (storage === "available") expect(localStorage.getItem("palmimo.session")).toBe("owner-session");
    await expect(getStatusApiV1WifiStatusGet()).resolves.toMatchObject({ state: "connected" });

    if (storage === "write blocked") {
      vi.mocked(Storage.prototype.setItem).mockRestore();
      expectedToken = "other-tab-session";
      localStorage.setItem("palmimo.session", expectedToken);
      await expect(getStatusApiV1WifiStatusGet()).resolves.toMatchObject({ state: "connected" });
    }
  });

  it("invalidates the system/status query on a successful login", async () => {
    stubStatus({ auth_state: "set", device_id: "1234", state: "connected" });
    const user = userEvent.setup();
    server.use(http.post("*/api/v1/auth/login", () => HttpResponse.json({ status: "ok", mode: "full", session_token: "owner-session" })));
    const { queryClient } = renderWithProviders(<LoginPanel onLoggedIn={vi.fn()} onForgotPassword={vi.fn()} />);
    await screen.findByLabelText("Password"); // wait for the initial system/status fetch to settle
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    await user.type(screen.getByLabelText("Password"), "hunter2");
    await user.click(screen.getByRole("button", { name: "Log in" }));

    await waitFor(() =>
      expect(invalidateSpy).toHaveBeenCalledWith(expect.objectContaining({ queryKey: ["/api/v1/system/status"] })),
    );
  });

  it("calls onLoggedIn with mode initial after a sticker-password login", async () => {
    stubStatus({ auth_state: "initial", device_id: "1234" });
    const user = userEvent.setup();
    const onLoggedIn = vi.fn();
    server.use(http.post("*/api/v1/auth/login", () => HttpResponse.json({ status: "ok", mode: "initial", session_token: "sticker-session" })));
    renderWithProviders(<LoginPanel onLoggedIn={onLoggedIn} onForgotPassword={vi.fn()} />);

    await user.type(await screen.findByLabelText("Password"), "sticker-pw");
    await user.click(screen.getByRole("button", { name: "Log in" }));

    await waitFor(() => expect(onLoggedIn).toHaveBeenCalledWith("initial", false));
  });
});
