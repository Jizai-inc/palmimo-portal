import i18n from "@/i18n";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { delay, HttpResponse, http } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getListAppsApiV1AppsGetMockHandler } from "@/api/generated/apps/apps.msw";
import { getGetPlatformApiV1PlatformGetQueryKey } from "@/api/generated/platform/platform";
import { getGetPlatformApiV1PlatformGetMockHandler } from "@/api/generated/platform/platform.msw";
import type { AppSummary, PlatformStatusResponse } from "@/api/generated/models";
import { AppsListPanel } from "@/components/AppsListPanel";
import { renderWithRouter } from "@/test/render";
import { startJob } from "@/test/startJob";
import { server } from "@/test/server";

const READY_PLATFORM: PlatformStatusResponse = {
  installed_at: null,
  installed_version: 1,
  latest: null,
  latest_error: null,
  ready: true,
  reason: null,
  required_version: 1,
  verify_diffs: [],
};

function app(overrides: Partial<AppSummary>): AppSummary {
  const name = overrides.name ?? "palmimo-teleop";
  return {
    autostart: false,
    broken_reason: null,
    credential_rejected: false,
    id: `zip.${name}`,
    installed_at: 1_700_000_000,
    last_job: null,
    latest_commit: null,
    name,
    source: { type: "git", official: false, url: "https://github.com/x/y", subdir: null, manifest: null, ref_kind: "tag", ref: "v1", commit: "abc" },
    status: "stopped",
    update_available: false,
    ...overrides,
  };
}

describe("AppsListPanel", () => {
  it.each(["pending", "error"] as const)("warns about possible app data loss when the platform query is %s", async (status) => {
    const user = userEvent.setup();
    server.use(
      http.get("*/api/v1/apps", () =>
        HttpResponse.json({ error: { code: "ledger_legacy", params: {} } }, { status: 409 }),
      ),
      http.get("*/api/v1/platform", async () => {
        if (status === "pending") await delay("infinite");
        return HttpResponse.json({}, { status: 500 });
      }),
    );
    const { queryClient } = renderWithRouter(<AppsListPanel />);

    await user.click(await screen.findByRole("button", { name: "Reset apps" }));
    await waitFor(() =>
      expect(queryClient.getQueryState(getGetPlatformApiV1PlatformGetQueryKey())?.status).toBe(status),
    );

    expect(screen.getByRole("alertdialog")).toHaveAccessibleDescription(/app data may also be deleted/i);
  });

  it.each([
    ["running", ["Stop"]],
    ["stopped", ["Start"]],
    ["failed", ["Start"]],
    ["needs_repair", ["Repair"]],
    ["broken", ["Repair"]],
  ] as const)("shows the %s status label and its action button", async (status, expectedButtons) => {
    server.use(
      getListAppsApiV1AppsGetMockHandler({ apps: [app({ status })] }),
      getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
    );
    renderWithRouter(<AppsListPanel />);

    await screen.findByText("palmimo-teleop");
    for (const label of expectedButtons) {
      expect(screen.getByRole("button", { name: label })).toBeInTheDocument();
    }
  });

  it("opens a running app from its button without showing the url", async () => {
    server.use(
      getListAppsApiV1AppsGetMockHandler({ apps: [app({ status: "running", url: "http://palmimo.local:8765" })] }),
      getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
    );
    renderWithRouter(<AppsListPanel />);

    const openLink = await screen.findByRole("link", { name: "Open app" });
    expect(openLink).toHaveAttribute("href", "http://palmimo.local:8765");
    expect(screen.queryByText("http://palmimo.local:8765")).not.toBeInTheDocument();
  });

  it("marks the default app and links an available update to the app page", async () => {
    server.use(
      getListAppsApiV1AppsGetMockHandler({ apps: [app({ update_available: true })], default_app: "zip.palmimo-teleop", autostart_conflict: [] }),
      getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
    );
    renderWithRouter(<AppsListPanel />);

    await screen.findByText("palmimo-teleop");
    expect(screen.getByText("Starts when Palmimo turns on")).toBeInTheDocument();
    expect(screen.getByText("Update available")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Update" })).toHaveAttribute("href", "/apps/zip.palmimo-teleop#about");
  });

  it("links a failed app to its logs", async () => {
    server.use(
      getListAppsApiV1AppsGetMockHandler({ apps: [app({ status: "failed", exit_code: 1 })] }),
      getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
    );
    renderWithRouter(<AppsListPanel />);

    expect(await screen.findByText("Stopped because of an error (exit code 1)")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "View logs" })).toHaveAttribute("href", "/apps/zip.palmimo-teleop/logs");
  });

  it("links to the app page to add a key when a required key is missing", async () => {
    server.use(
      getListAppsApiV1AppsGetMockHandler({ apps: [app({ missing_env: ["API_KEY"] })], default_app: null, autostart_conflict: [] }),
      getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
    );
    renderWithRouter(<AppsListPanel />);

    expect(await screen.findByText("Needs an API key before it can start")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Add key" })).toHaveAttribute("href", "/apps/zip.palmimo-teleop");
  });

  // credential was rejected (e.g. revoked token) and needs re-registering before it can update.
  it("shows a rejected-credential badge only on the app whose credential was rejected", async () => {
    server.use(
      getListAppsApiV1AppsGetMockHandler({
        apps: [app({ name: "palmimo-teleop", credential_rejected: true }), app({ name: "palmimo-companion", credential_rejected: false })],
      }),
      getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
    );
    renderWithRouter(<AppsListPanel />);

    await screen.findByText("palmimo-teleop");
    const rejectedRow = screen.getByText("palmimo-teleop").closest("li");
    const okRow = screen.getByText("palmimo-companion").closest("li");
    expect(rejectedRow && within(rejectedRow).getByText("Credential rejected")).toBeInTheDocument();
    expect(okRow && within(okRow).queryByText("Credential rejected")).not.toBeInTheDocument();
  });

  // (design doc 3.9's "same owner, two branches" case) would be indistinguishable in the list
  // -- same visible label, no way to tell which row starts which app.
  it("shows two apps with the same manifest name as separate rows distinguished by id and source", async () => {
    server.use(
      getListAppsApiV1AppsGetMockHandler({
        apps: [
          app({
            name: "teleop",
            id: "palmimo.teleop",
            source: { type: "git", official: true, url: "https://github.com/Jizai-inc/palmimo-devkit", subdir: "examples/teleop", manifest: null, ref_kind: "tag", ref: "v1", commit: "abc" },
          }),
          app({
            name: "teleop",
            id: "alice.teleop",
            source: { type: "git", official: false, url: "https://github.com/alice/teleop", subdir: null, manifest: null, ref_kind: "branch", ref: "main", commit: "def" },
          }),
        ],
      }),
      getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
    );
    renderWithRouter(<AppsListPanel />);

    const rows = (await screen.findAllByText("teleop", { selector: "span" })).map((node) => node.closest("li"));
    expect(rows).toHaveLength(2);
    const officialRow = rows.find((row) => row && within(row).queryByRole("link", { name: /palmimo\.teleop/ }));
    expect(officialRow && within(officialRow).getByRole("link", { name: /palmimo\.teleop/ })).toBeInTheDocument();
    expect(officialRow && within(officialRow).getByText("Official")).toBeInTheDocument();

    const forkRow = rows.find((row) => row !== officialRow);
    expect(forkRow && within(forkRow).getByRole("link", { name: /alice\.teleop/ })).toBeInTheDocument();
    expect(forkRow && within(forkRow).getByText("From GitHub: alice/teleop")).toBeInTheDocument();
    expect(forkRow && within(forkRow).queryByText("Official")).not.toBeInTheDocument();
  });

  it("shows an empty state when there are no apps", async () => {
    server.use(getListAppsApiV1AppsGetMockHandler({ apps: [] }), getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM));
    renderWithRouter(<AppsListPanel />);

    expect(await screen.findByText("No apps installed yet.")).toBeInTheDocument();
  });

  it("resets an old-format ledger after confirmation", async () => {
    const user = userEvent.setup();
    let reset = false;
    server.use(
      http.get("*/api/v1/apps", () =>
        reset
          ? HttpResponse.json({ apps: [] })
          : HttpResponse.json({ error: { code: "ledger_legacy", params: {} } }, { status: 409 }),
      ),
      http.post("*/api/v1/apps/reset", () => {
        reset = true;
        return HttpResponse.json({ paths: [], leftover_paths: [] }, { status: 202 });
      }),
      getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
    );
    renderWithRouter(<AppsListPanel />);

    expect(await screen.findByText("Reset the app ledger")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Reset apps" }));
    expect(await screen.findByRole("heading", { name: "Reset all apps?" })).toBeInTheDocument();
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Reset apps" }));

    expect(await screen.findByText("No apps installed yet.")).toBeInTheDocument();
  });

  it("resets an unreadable ledger after confirmation", async () => {
    const user = userEvent.setup();
    let reset = false;
    server.use(
      http.get("*/api/v1/apps", () =>
        reset
          ? HttpResponse.json({ apps: [] })
          : HttpResponse.json({ error: { code: "platform_state_corrupt", params: {} } }, { status: 409 }),
      ),
      http.post("*/api/v1/apps/reset", () => {
        reset = true;
        return HttpResponse.json({ paths: [], leftover_paths: [] }, { status: 202 });
      }),
      getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
    );
    renderWithRouter(<AppsListPanel />);

    expect(await screen.findByText("Reset the unreadable app ledger")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Reset apps" }));
    expect(await screen.findByRole("heading", { name: "Reset all apps?" })).toBeInTheDocument();
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Reset apps" }));

    expect(await screen.findByText("No apps installed yet.")).toBeInTheDocument();
  });

  it("keeps the reset dialog open and shows leftover paths", async () => {
    const user = userEvent.setup();
    server.use(
      http.get("*/api/v1/apps", () => HttpResponse.json({ error: { code: "ledger_legacy", params: {} } }, { status: 409 })),
      http.post("*/api/v1/apps/reset", () => HttpResponse.json({ paths: [], leftover_paths: ["/var/lib/palmimo/apps/alice.app"] }, { status: 202 })),
      getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
    );
    renderWithRouter(<AppsListPanel />);

    await user.click(await screen.findByRole("button", { name: "Reset apps" }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Reset apps" }));

    expect(await screen.findByRole("alertdialog")).toBeInTheDocument();
    expect(screen.getByText("/var/lib/palmimo/apps/alice.app")).toBeInTheDocument();
  });

  // install/start that the backend will 409 on (platform_not_ready) instead of being steered to
  // the update banner first.
  it("shows the platform-not-ready banner and disables Start until the platform is updated", async () => {
    const user = userEvent.setup();
    let updateStarted = false;
    server.use(
      getListAppsApiV1AppsGetMockHandler({ apps: [app({ status: "stopped" })] }),
      getGetPlatformApiV1PlatformGetMockHandler({
        ...READY_PLATFORM,
        ready: false,
        latest: { version: 2, tag: "v2", summary: "adds camera support", requires_portal: "0.1.0", restart_portal: false, reflash_required: false },
      }),
      http.post("*/api/v1/platform/update", () => {
        updateStarted = true;
        return HttpResponse.json({ job: { state: "running", step: "fetch", error: null, started_at: 1, finished_at: null, target_version: 2 } }, { status: 202 });
      }),
    );
    renderWithRouter(<AppsListPanel />);

    expect(await screen.findByText("Update the device platform")).toBeInTheDocument();
    expect(screen.getByText(/adds camera support/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Update now" }));
    await waitFor(() => expect(updateStarted).toBe(true));
  });

  it.each(["starting", "installing", "updating", "deleting"] as const)("disables Start for every app while another app is %s", async (status) => {
    server.use(
      getListAppsApiV1AppsGetMockHandler({
        apps: [app({ name: "app-a", status: "stopped" }), app({ name: "app-b", status })],
      }),
      getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
    );
    renderWithRouter(<AppsListPanel />);

    await screen.findByText("app-a");
    expect(screen.getByRole("button", { name: "Start" })).toBeDisabled();
  });

  describe("an app that exits on its own", () => {
    beforeEach(() => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
    });

    afterEach(() => {
      vi.useRealTimers();
    });

    it("shows a running app as stopped once it exits on its own", async () => {
      let exited = false;
      server.use(
        http.get("*/api/v1/apps", () => HttpResponse.json({ apps: [app({ status: exited ? "stopped" : "running" })] })),
        getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
      );
      renderWithRouter(<AppsListPanel />);
      await screen.findByRole("button", { name: "Stop" });

      exited = true;
      await act(() => vi.advanceTimersByTimeAsync(5_000));

      expect(await screen.findByRole("button", { name: "Start" })).toBeInTheDocument();
      expect(screen.getByText("Stopped")).toBeInTheDocument();
    });
  });
});

it.each([false, true])("shows public unavailability or retirement instead of an update badge, retired %s", async (retired) => {
  server.use(
    getListAppsApiV1AppsGetMockHandler({ apps: [app({ public_app_available: false, update_available: true, ...(retired ? { source: { ...app({}).source, official: true, legacy_official: "retired" as const } } : {}) })], default_app: null, autostart_conflict: [] }),
    getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
  );
  renderWithRouter(<AppsListPanel />);
  expect(await screen.findByText(retired ? i18n.t("apps.officialRetired") : i18n.t("apps.publicAppUnavailable"))).toBeInTheDocument();
  expect(screen.queryByText(i18n.t("apps.updateAvailableChip"))).not.toBeInTheDocument();
});

it("hides previously fetched installed apps after a failed refresh", async () => {
  server.use(getListAppsApiV1AppsGetMockHandler({ apps: [app({})] }), getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM));
  const { queryClient } = renderWithRouter(<AppsListPanel />);
  await screen.findByRole("button", { name: i18n.t("apps.startButton") });
  server.use(http.get("*/api/v1/apps", () => HttpResponse.json({ error: { code: "public_catalog_unavailable", params: {} } }, { status: 503 })));
  await act(() => queryClient.refetchQueries());
  expect(await screen.findByRole("alert")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: i18n.t("apps.startButton") })).not.toBeInTheDocument();
});

it("opens the start job after a list action receives 202", async () => {
  server.use(
    getListAppsApiV1AppsGetMockHandler({ apps: [app({ display_firmware: "none" })] }),
    getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
    http.post("*/api/v1/apps/zip.palmimo-teleop/start", () => HttpResponse.json({ job: startJob }, { status: 202 })),
    http.get("*/api/v1/apps/jobs/start-1", () => HttpResponse.json(startJob)),
  );
  renderWithRouter(<AppsListPanel />);
  await userEvent.click(await screen.findByRole("button", { name: "Start" }));
  expect(await screen.findByRole("progressbar")).toBeInTheDocument();
});

it.each([
  ["1", 2, true, true, true],
  ["2", 2, true, false, false],
  [null, 2, false, false, false],
  ["1", 1, true, false, true],
  ["1", 2, false, false, false],
] as const)("shows firmware guidance for requirement %s, desired %s and managed %s in the list", async (firmware, desired, managed, warning, badge) => {
  server.use(getListAppsApiV1AppsGetMockHandler({ apps: [app({ display_firmware: firmware, display_firmware_managed: managed })] }), getGetPlatformApiV1PlatformGetMockHandler({ ...READY_PLATFORM, display_firmware_desired: desired }));
  const { queryClient } = renderWithRouter(<AppsListPanel />);
  await screen.findByRole("button", { name: "Start" });
  await waitFor(() => expect(queryClient.getQueryData(getGetPlatformApiV1PlatformGetQueryKey())).toBeDefined());
  await waitFor(() => {
    expect(screen.queryByRole("alert") !== null).toBe(warning);
    expect(screen.queryByRole("note") !== null).toBe(badge);
  });
});

it("keeps the accepted job when another start is attempted before the response", async () => {
  let release!: () => void;
  const received = vi.fn();
  server.use(
    getListAppsApiV1AppsGetMockHandler({ apps: [app({ name: "a" }), app({ name: "b" })] }),
    getGetPlatformApiV1PlatformGetMockHandler(READY_PLATFORM),
    http.post("*/api/v1/apps/zip.a/start", async () => {
      received();
      await new Promise<void>((resolve) => { release = resolve; });
      return HttpResponse.json({ job: startJob }, { status: 202 });
    }),
    http.get("*/api/v1/apps/jobs/start-1", () => HttpResponse.json(startJob)),
  );
  renderWithRouter(<AppsListPanel />);
  const buttons = await screen.findAllByRole("button", { name: "Start" });
  try {
    await userEvent.click(buttons[0]);
    await waitFor(() => expect(received).toHaveBeenCalledOnce());
    expect(buttons[1]).toBeDisabled();
    await userEvent.click(buttons[1]);
    release();
    expect(await screen.findByRole("progressbar")).toBeInTheDocument();
  } finally {
    release?.();
  }
});
