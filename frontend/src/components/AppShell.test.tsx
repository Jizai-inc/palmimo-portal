import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory, createRootRoute, createRoute, createRouter } from "@tanstack/react-router";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { UpdateStatusResponse } from "@/api/generated/models";
import { getGetStatusApiV1SystemStatusGetMockHandler, getGetStatusApiV1SystemStatusGetResponseMock } from "@/api/generated/system/system.msw";
import { getGetStatusApiV1UpdateStatusGetMockHandler } from "@/api/generated/update/update.msw";
import { getGetStatusApiV1WifiStatusGetMockHandler } from "@/api/generated/wifi/wifi.msw";
import { AppShell } from "@/components/AppShell";
import { DisplayReconcileBanner } from "@/components/DisplayReconcileBanner";
import { NAV_ITEMS, SETTINGS_ITEMS } from "@/lib/navigation";
import { renderWithProviders } from "@/test/render";
import { stubMatchMedia } from "@/test/matchMedia";
import { server } from "@/test/server";

const IDLE_JOB = {
  kind: "update",
  state: "idle",
  target: null,
  step: null,
  error: null,
  started_at: null,
  finished_at: null,
  restarting_at: null,
};

const BASE_UPDATE_STATUS: UpdateStatusResponse = {
  installed: { tag: "v1.0.0", commit: "abc1234" },
  latest: { tag: "v1.0.0", name: "v1.0.0", published_at: "2026-01-01T00:00:00Z", html_url: "https://example.test/v1" },
  checked_at: Math.floor(Date.now() / 1000),
  update_available: false,
  previous_tag: null,
  retry_available: false,
  job: IDLE_JOB,
};

/** Registers the three status endpoints `AppShell` reads; `update` defaults to no update available unless overridden. */
function stubStatuses({ update }: { update?: UpdateStatusResponse } = {}) {
  server.use(
    getGetStatusApiV1WifiStatusGetMockHandler(),
    getGetStatusApiV1SystemStatusGetMockHandler(getGetStatusApiV1SystemStatusGetResponseMock({ running_app: null })),
    getGetStatusApiV1UpdateStatusGetMockHandler(update ?? BASE_UPDATE_STATUS),
  );
}

/** Fails `update/status` outright, so `AppShell` renders as if no status were known yet. */
function stubUpdateStatusError() {
  server.use(
    getGetStatusApiV1WifiStatusGetMockHandler(),
    getGetStatusApiV1SystemStatusGetMockHandler(getGetStatusApiV1SystemStatusGetResponseMock({ running_app: null })),
    http.get("*/api/v1/update/status", () => HttpResponse.json({ error: { code: "internal_error", params: {} } }, { status: 500 })),
  );
}

/**
 * A synthetic route tree that mounts `AppShell` at `/home` with every other `NAV_ITEMS` and
 * `SETTINGS_ITEMS` path present as a no-op leaf, so `<Link>` targets resolve without pulling in the app's real
 * screens (loaders, auth guard, network calls) that a route-tree-based render would trigger.
 */
function renderAppShell() {
  const rootRoute = createRootRoute();
  const shellRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: "/home",
    component: () => (
      <AppShell title="Test">
        <p>content</p>
      </AppShell>
    ),
  });
  const otherRoutes = [...NAV_ITEMS, ...SETTINGS_ITEMS].filter((item) => item.to !== "/home").map((item) =>
    createRoute({ getParentRoute: () => rootRoute, path: item.to, component: () => null }),
  );
  const routeTree = rootRoute.addChildren([shellRoute, ...otherRoutes]);
  const router = createRouter({ routeTree, history: createMemoryHistory({ initialEntries: ["/home"] }) });
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

  return render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

// SidebarNav remembers the Settings group's expand choice in localStorage.
beforeEach(() => localStorage.clear());

/** The header's nav toggle -- collapses the sidebar on desktop, opens the drawer on mobile (see AppShell.tsx). */
function toggleButton() {
  return screen.getByRole("button", { name: "Toggle sidebar" });
}

describe("AppShell mobile drawer", () => {
  it("is closed by default, with no drawer dialog in the document", async () => {
    stubStatuses();
    renderAppShell();

    await screen.findAllByText("Home");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("opens from the header toggle and lists every NAV_ITEMS entry", async () => {
    const user = userEvent.setup();
    stubStatuses();
    renderAppShell();
    await screen.findAllByText("Home");

    await user.click(toggleButton());

    const dialog = await screen.findByRole("dialog", { name: "Primary navigation" });
    for (const label of ["Home", "Apps", "Settings", "Docs"]) {
      expect(within(dialog).getByText(label)).toBeInTheDocument();
    }
  });

  it("closes when a drawer link is clicked", async () => {
    const user = userEvent.setup();
    stubStatuses();
    renderAppShell();
    await screen.findAllByText("Home");

    await user.click(toggleButton());
    const dialog = await screen.findByRole("dialog", { name: "Primary navigation" });
    await user.click(within(dialog).getByText("Apps"));

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("closes on Escape and restores focus to the toggle button", async () => {
    const user = userEvent.setup();
    stubStatuses();
    renderAppShell();
    await screen.findAllByText("Home");

    await user.click(toggleButton());
    await screen.findByRole("dialog", { name: "Primary navigation" });

    await user.keyboard("{Escape}");

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(toggleButton()).toHaveFocus();
  });

  it("closes when the backdrop is clicked", async () => {
    const user = userEvent.setup();
    stubStatuses();
    const { container } = renderAppShell();
    await screen.findAllByText("Home");

    await user.click(toggleButton());
    await screen.findByRole("dialog", { name: "Primary navigation" });
    const backdrop = container.querySelector('[data-testid="drawer-backdrop"]');
    expect(backdrop).not.toBeNull();
    await user.click(backdrop as Element);

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("closes via the drawer's own close button", async () => {
    const user = userEvent.setup();
    stubStatuses();
    renderAppShell();
    await screen.findAllByText("Home");

    await user.click(toggleButton());
    const dialog = await screen.findByRole("dialog", { name: "Primary navigation" });
    await user.click(within(dialog).getByRole("button", { name: "Close menu" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("locks body scroll while open and restores it on close", async () => {
    const user = userEvent.setup();
    stubStatuses();
    renderAppShell();
    await screen.findAllByText("Home");
    expect(document.body.style.overflow).not.toBe("hidden");

    await user.click(toggleButton());
    await screen.findByRole("dialog", { name: "Primary navigation" });
    expect(document.body.style.overflow).toBe("hidden");

    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(document.body.style.overflow).not.toBe("hidden");
  });

  it("traps Tab within the drawer, wrapping from the last control to the close button", async () => {
    const user = userEvent.setup();
    stubStatuses();
    renderAppShell();
    await screen.findAllByText("Home");

    await user.click(toggleButton());
    const dialog = await screen.findByRole("dialog", { name: "Primary navigation" });
    const closeButton = within(dialog).getByRole("button", { name: "Close menu" });
    const controls = dialog.querySelectorAll<HTMLElement>("a[href], button:not([disabled])");
    controls[controls.length - 1].focus();

    await user.tab();

    expect(closeButton).toHaveFocus();
  });

  it("closes the drawer when the viewport crosses into desktop width", async () => {
    const user = userEvent.setup();
    stubStatuses();
    const mediaQuery = stubMatchMedia(false);
    renderAppShell();
    await screen.findAllByText("Home");

    await user.click(toggleButton());
    await screen.findByRole("dialog", { name: "Primary navigation" });

    mediaQuery.setMatches("(min-width: 768px)", true);

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });
});

describe("AppShell desktop sidebar", () => {
  it("shrinks the sidebar to an icon rail from the header toggle without opening the drawer", async () => {
    const user = userEvent.setup();
    stubStatuses();
    stubMatchMedia(true);
    const { container } = renderAppShell();
    await screen.findAllByText("Home");
    expect(container.querySelector("aside")).not.toHaveAttribute("data-rail");

    await user.click(toggleButton());

    expect(container.querySelector("aside")).toHaveAttribute("data-rail");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("never attaches the drawer's document-level Escape/Tab listener at desktop width", async () => {
    const user = userEvent.setup();
    stubStatuses();
    stubMatchMedia(true);
    const addEventListenerSpy = vi.spyOn(document, "addEventListener");
    renderAppShell();
    await screen.findAllByText("Home");

    await user.click(toggleButton());

    expect(addEventListenerSpy).not.toHaveBeenCalledWith("keydown", expect.any(Function));
    addEventListenerSpy.mockRestore();
  });
});

describe("AppShell header", () => {
  it("shows the device name in the device menu trigger", async () => {
    server.use(
      getGetStatusApiV1WifiStatusGetMockHandler(),
      getGetStatusApiV1SystemStatusGetMockHandler(getGetStatusApiV1SystemStatusGetResponseMock({ hostname: "palmimo-1234", running_app: null })),
      getGetStatusApiV1UpdateStatusGetMockHandler(BASE_UPDATE_STATUS),
    );
    renderAppShell();

    expect(await screen.findByRole("button", { name: /palmimo-1234/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Account" })).toBeInTheDocument();
  });

  it("shows the running app from system status", async () => {
    server.use(
      getGetStatusApiV1WifiStatusGetMockHandler(),
      getGetStatusApiV1SystemStatusGetMockHandler(
        getGetStatusApiV1SystemStatusGetResponseMock({ running_app: { id: "robot", name: "Hello Robot", state: "running" } }),
      ),
      getGetStatusApiV1UpdateStatusGetMockHandler(BASE_UPDATE_STATUS),
    );
    renderAppShell();

    expect(await screen.findByText("Running app: Hello Robot")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Stop" })).toBeInTheDocument();
  });
});

describe("AppShell update badge", () => {
  it("renders an accessible update-available announcement when the update is available", async () => {
    stubStatuses({ update: { ...BASE_UPDATE_STATUS, update_available: true } });
    renderAppShell();

    await screen.findAllByText("Home");
    expect(await screen.findAllByText("Update available")).not.toHaveLength(0);
  });

  it("links the header badge to Settings → Software update and marks the Software update entry", async () => {
    stubStatuses({ update: { ...BASE_UPDATE_STATUS, update_available: true } });
    stubMatchMedia(true);
    const { container } = renderAppShell();

    const badge = await screen.findByRole("link", { name: "Update available" });
    expect(badge).toHaveAttribute("href", "/settings/update");
    const updateEntry = within(container.querySelector("aside") as HTMLElement).getByRole("link", { name: /^Software update/ });
    expect(within(updateEntry).getByText("Update available")).toBeInTheDocument();
  });

  it("renders no update-available announcement when already up to date", async () => {
    stubStatuses({ update: { ...BASE_UPDATE_STATUS, update_available: false } });
    renderAppShell();

    await screen.findAllByText("Home");
    expect(screen.queryAllByText("Update available")).toHaveLength(0);
  });

  it("renders no update-available announcement while update/status errors", async () => {
    stubUpdateStatusError();
    renderAppShell();

    await screen.findAllByText("Home");
    expect(screen.queryAllByText("Update available")).toHaveLength(0);
  });

  it("never calls update/check on mount or on drawer interactions", async () => {
    const user = userEvent.setup();
    const checkSpy = vi.fn();
    server.use(http.post("*/api/v1/update/check", () => (checkSpy(), HttpResponse.json(BASE_UPDATE_STATUS))));
    stubStatuses({ update: { ...BASE_UPDATE_STATUS, update_available: true } });
    renderAppShell();
    await screen.findAllByText("Home");

    await user.click(toggleButton());
    await screen.findByRole("dialog", { name: "Primary navigation" });
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());

    expect(checkSpy).not.toHaveBeenCalled();
  });
});

it("links failed face asset sets to their app while reconciliation runs", async () => {
  stubStatuses();
  server.use(http.get("*/api/v1/system/status", () => HttpResponse.json({
    ...getGetStatusApiV1SystemStatusGetResponseMock({ running_app: null }),
    display_reconcile: {
      running: true,
      failure_count: 1,
      failed_apps: [{ id: "zip.face", name: "Face app" }],
    },
  })));
  renderAppShell();

  expect(await screen.findByRole("link", { name: "Face app" })).toHaveAttribute("href", "/apps/zip.face");
  expect(await screen.findByRole("status", { name: "Preparing face assets" }, { timeout: 2000 })).toBeInTheDocument();
});


it("keeps the running indicator hidden for a short reconciliation", () => {
  vi.useFakeTimers();
  try {
    const { rerender } = renderWithProviders(<DisplayReconcileBanner status={{ running: true }} />);
    act(() => vi.advanceTimersByTime(100));
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    rerender(<DisplayReconcileBanner status={{ running: false }} />);
    act(() => vi.advanceTimersByTime(1000));
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    rerender(<DisplayReconcileBanner status={{ running: true }} />);
    act(() => vi.advanceTimersByTime(1000));
    expect(screen.getByRole("status", { name: "Preparing face assets" })).toBeInTheDocument();
  } finally {
    vi.useRealTimers();
  }
});
