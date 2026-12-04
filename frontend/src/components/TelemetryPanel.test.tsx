import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";

import type {
  TelemetrySettingsInput,
  TelemetrySettingsView,
  TelemetryView,
} from "@/api/generated/models";
import { getGetTelemetryApiV1TelemetryGetQueryKey } from "@/api/generated/telemetry/telemetry";
import { TelemetryPanel } from "@/components/TelemetryPanel";
import i18n from "@/i18n";
import { renderWithRouter } from "@/test/render";
import { server } from "@/test/server";

function fixture(): TelemetryView {
  const defaults: TelemetrySettingsView = {
    host_metrics: {
      enabled: false,
      interval_seconds: 30,
      scrapers: [
        "cpu",
        "memory",
        "load",
        "filesystem",
        "network",
        "temperature",
      ],
    },
    destinations: [
      {
        id: "local",
        kind: "file",
        label: "Local",
        signals: ["traces", "logs", "metrics"],
        file: {
          path_prefix: "",
          max_megabytes: 32,
          max_backups: 8,
          max_days: 14,
        },
      },
    ],
  };
  return {
    available: true,
    defaults,
    settings: {
      ...structuredClone(defaults),
      destinations: [
        ...structuredClone(defaults.destinations),
        {
          id: "backend1",
          kind: "otlp_http",
          label: "Backend",
          signals: ["traces", "logs", "metrics"],
          otlp_http: {
            endpoint: "https://example.com",
            compression: "gzip",
            queue_megabytes: 16,
            headers: [{ name: "Authorization", has_value: true }],
          },
        },
      ],
    },
    status: {
      applied: true,
      applying: false,
      saved_unreadable: false,
      healthy: true,
      source: "portal",
      reason: null,
      unit: { active_state: "active", sub_state: "running" },
    },
  };
}

function stub(view = fixture()) {
  const requests: TelemetrySettingsInput[] = [];
  server.use(
    http.get("*/api/v1/telemetry", () => HttpResponse.json(view)),
    http.get("*/api/v1/telemetry/files", () =>
      HttpResponse.json({ available: true, files: [] }),
    ),
    http.put("*/api/v1/telemetry", async ({ request }) => {
      requests.push((await request.json()) as TelemetrySettingsInput);
      return HttpResponse.json(view);
    }),
  );
  return { view, requests };
}

describe("TelemetryPanel", () => {
  it("offers only the platform update action when the Collector is absent", async () => {
    stub({ ...fixture(), available: false });
    renderWithRouter(<TelemetryPanel />);
    expect(
      await screen.findByRole("link", { name: "Open software update" }),
    ).toHaveAttribute("href", "/settings/update");
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Save" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Refresh recordings" }),
    ).not.toBeInTheDocument();
  });

  it.each([false, true])(
    "submits kept or replaced headers without retrieving stored secrets (replace=%s)",
    async (replace) => {
      const { requests } = stub();
      const user = userEvent.setup();
      renderWithRouter(<TelemetryPanel />);
      expect(
        await screen.findByRole("button", { name: "Save" }),
      ).toBeDisabled();
      const backend = screen.getByRole("group", { name: "Backend" });
      await user.clear(within(backend).getByLabelText("Name"));
      await user.type(within(backend).getByLabelText("Name"), "Updated");
      if (replace) {
        await user.click(
          within(backend).getByRole("button", {
            name: "Change value for Authorization",
          }),
        );
        await user.type(
          within(backend).getByLabelText("Header value"),
          "new-secret",
        );
      } else {
        expect(
          within(backend).queryByLabelText("Header value"),
        ).not.toBeInTheDocument();
      }
      await user.click(screen.getByRole("button", { name: "Save" }));
      await waitFor(() => expect(requests).toHaveLength(1));
      expect(requests[0].destinations[1].otlp_http?.headers).toEqual([
        replace
          ? { name: "Authorization", value: "new-secret" }
          : { name: "Authorization", keep: true },
      ]);
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Save" })).toBeDisabled(),
      );
      expect(screen.queryByLabelText("Header value")).not.toBeInTheDocument();
    },
  );

  it("requires reentry and sends no keep after changing a saved endpoint", async () => {
    const { requests } = stub();
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    const endpoint = await screen.findByLabelText("Endpoint URL");
    await user.clear(endpoint);
    await user.type(endpoint, "https://other.example.com");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(requests).toHaveLength(0);
    await user.type(screen.getByLabelText("Header value"), "reentered-secret");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].destinations[1].otlp_http?.headers).toEqual([
      { name: "Authorization", value: "reentered-secret" },
    ]);
    expect(requests[0].destinations[1].otlp_http?.endpoint).toBe(
      "https://other.example.com",
    );
  });

  it.each(["Local files", "HTTP (OTLP/HTTP)"])(
    "shows the selected destination details and disables Cloud (%s)",
    async (kind) => {
      stub();
      const user = userEvent.setup();
      renderWithRouter(<TelemetryPanel />);
      await user.click(
        await screen.findByRole("button", { name: "Add destination" }),
      );
      expect(screen.getByRole("button", { name: /Cloud/ })).toBeDisabled();
      await user.click(screen.getByRole("button", { name: kind }));
      const destination = screen.getByRole("group", {
        name: kind,
      });
      expect(
        within(destination).getByLabelText(
          kind === "Local files" ? "Path prefix" : "Endpoint URL",
        ),
      ).toBeVisible();
    },
  );

  it.each([
    "telemetry_config_failed_to_start",
    "telemetry_config_rejected",
    "telemetry_apply_timeout",
    "polkit_denied",
  ])(
    "displays a failed save and retains the edited form (%s)",
    async (code) => {
      stub();
      server.use(
        http.put("*/api/v1/telemetry", () =>
          HttpResponse.json(
            { error: { code, params: {} } },
            {
              status:
                code === "polkit_denied" || code === "telemetry_apply_timeout"
                  ? 503
                  : 422,
            },
          ),
        ),
      );
      const user = userEvent.setup();
      renderWithRouter(<TelemetryPanel />);
      const interval = await screen.findByLabelText(
        "Collection interval (seconds)",
      );
      await user.clear(interval);
      await user.type(interval, "20");
      await user.click(screen.getByRole("button", { name: "Save" }));
      expect(await screen.findByText(i18n.t(`errors.${code}`))).toBeVisible();
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Save" })).toBeEnabled(),
      );
      expect(interval).toHaveValue(20);
      expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    },
  );

  it("previews the selected recording and links its download", async () => {
    stub();
    const path = "expo/day 1-metrics.jsonl";
    server.use(
      http.get("*/api/v1/telemetry/files", () =>
        HttpResponse.json({
          available: true,
          files: [
            {
              path,
              size: 1024,
              modified_at: 100,
              signal: "metrics",
              active: false,
            },
          ],
        }),
      ),
      http.get("*/api/v1/telemetry/files/content", ({ request }) => {
        const url = new URL(request.url);
        expect(url.searchParams.get("path")).toBe(path);
        expect(url.searchParams.get("lines")).toBe("100");
        return HttpResponse.json({
          path,
          limited: true,
          lines: [
            {
              json: { nested: { hello: "world" } },
              text: null,
              truncated: false,
            },
            { json: null, text: "partial-record", truncated: true },
          ],
        });
      }),
    );
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    await user.click(
      await screen.findByRole("button", { name: new RegExp(path) }),
    );
    expect(await screen.findByText(/"hello": "world"/)).toBeVisible();
    expect(screen.getByText("partial-record")).toBeVisible();
    expect(screen.getByText(i18n.t("telemetry.recordsLimited"))).toBeVisible();
    expect(screen.getByText(i18n.t("telemetry.truncated"))).toBeVisible();
    const link = screen.getByRole("link", { name: "Download" });
    const url = new URL(link.getAttribute("href")!, "http://localhost");
    expect(url.pathname).toBe("/api/v1/telemetry/files/download");
    expect(url.searchParams.get("path")).toBe(path);
  });

  it("stages defaults without saving and omits an unknown default destination ID", async () => {
    const { view, requests } = stub();
    view.settings.destinations = [view.settings.destinations[1]];
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    await user.click(
      await screen.findByRole("button", { name: "Restore defaults" }),
    );
    expect(screen.getByLabelText("Path prefix")).toHaveValue("");
    expect(screen.queryByLabelText("Endpoint URL")).not.toBeInTheDocument();
    expect(requests).toHaveLength(0);
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].destinations[0]).not.toHaveProperty("id");
    expect(requests[0].destinations[0].kind).toBe("file");
  });

  it("reloads the saved settings with GET before enabling editing again", async () => {
    const { view } = stub();
    let saved = false;
    let release: () => void = () => {};
    server.use(
      http.get("*/api/v1/telemetry", () => {
        return HttpResponse.json(
          saved
            ? {
                ...view,
                settings: {
                  ...view.settings,
                  host_metrics: {
                    ...view.settings.host_metrics,
                    interval_seconds: 40,
                  },
                },
              }
            : view,
        );
      }),
      http.put("*/api/v1/telemetry", async () => {
        await new Promise<void>((resolve) => {
          release = resolve;
        });
        saved = true;
        return HttpResponse.json(view);
      }),
    );
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    const interval = await screen.findByLabelText(
      "Collection interval (seconds)",
    );
    await user.clear(interval);
    await user.type(interval, "20");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled(),
    );
    expect(interval).toBeDisabled();
    release();
    await waitFor(() =>
      expect(
        screen.getByLabelText("Collection interval (seconds)"),
      ).toHaveValue(40),
    );
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it.each(["error", "applying"])(
    "retains the draft and failure after a disconnected save and refresh (%s)",
    async (refresh) => {
      stub();
      let saved = false;
      let retried = false;
      const view = fixture();
      server.use(
        http.get("*/api/v1/telemetry", () => {
          if (!saved) return HttpResponse.json(view);
          if (!retried && refresh === "error")
            return HttpResponse.json(
              { error: { code: "system_backend_unavailable", params: {} } },
              { status: 503 },
            );
          return HttpResponse.json({
            ...view,
            status: { ...view.status, applying: !retried, applied: false },
          });
        }),
        http.put("*/api/v1/telemetry", () => {
          saved = true;
          return HttpResponse.error();
        }),
      );
      const user = userEvent.setup();
      const { queryClient } = renderWithRouter(<TelemetryPanel />);
      const endpoint = await screen.findByLabelText("Endpoint URL");
      await user.clear(endpoint);
      await user.type(endpoint, "https://other.example.com");
      await user.type(screen.getByLabelText("Header value"), "new-secret");
      await user.click(screen.getByRole("button", { name: "Save" }));
      expect(
        await screen.findByText(i18n.t("common.networkError")),
      ).toBeVisible();
      if (refresh === "error") {
        await screen.findByRole("button", { name: "Retry" });
        expect(
          screen.getAllByText(i18n.t("errors.system_backend_unavailable"))
            .length,
        ).toBeGreaterThan(0);
      } else {
        expect(
          await screen.findByText(i18n.t("telemetry.applying")),
        ).toBeVisible();
        expect(endpoint).toBeDisabled();
      }
      expect(endpoint).toHaveValue("https://other.example.com");
      expect(screen.getByLabelText("Header value")).toHaveValue("new-secret");
      retried = true;
      await act(() =>
        queryClient.refetchQueries({
          queryKey: getGetTelemetryApiV1TelemetryGetQueryKey(),
        }),
      );
      await waitFor(() => expect(endpoint).toBeEnabled());
      expect(endpoint).toHaveValue("https://other.example.com");
      expect(screen.getByLabelText("Header value")).toHaveValue("new-secret");
      expect(screen.getByText(i18n.t("common.networkError"))).toBeVisible();
      if (refresh === "applying")
        expect(screen.getByText(i18n.t("telemetry.rolledBack"))).toBeVisible();
    },
  );
});

it("saves host metrics, selected signals and the displayed disk budget together", async () => {
  const { requests } = stub();
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  await user.click(await screen.findByLabelText("Collect host metrics"));
  const interval = screen.getByLabelText("Collection interval (seconds)");
  await user.clear(interval);
  await user.type(interval, "10");
  await user.click(screen.getByLabelText("Paging"));
  const local = screen.getByRole("group", { name: "Local" });
  await user.click(within(local).getByLabelText("Traces"));
  await user.click(within(local).getByLabelText("Logs"));
  expect(
    screen.getByText(i18n.t("telemetry.diskBudget", { used: 320 })),
  ).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(requests).toHaveLength(1));
  expect(requests[0].host_metrics).toEqual({
    enabled: true,
    interval_seconds: 10,
    scrapers: expect.arrayContaining([
      "cpu",
      "memory",
      "load",
      "filesystem",
      "network",
      "temperature",
      "paging",
    ]),
  });
  expect(requests[0].host_metrics.scrapers).toHaveLength(7);
  expect(requests[0].destinations[0].signals).toEqual(["metrics"]);
});

it.each(["prefix", "delete"])(
  "explains that previous recordings remain after editing a file destination (%s)",
  async (change) => {
    const { requests } = stub();
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    const local = await screen.findByRole("group", {
      name: "Local",
    });
    if (change === "prefix")
      await user.type(within(local).getByLabelText("Path prefix"), "expo/");
    else
      await user.click(within(local).getByRole("button", { name: "Delete" }));
    expect(screen.getByText(i18n.t("telemetry.recordsRetained"))).toBeVisible();
    expect(requests).toHaveLength(0);
  },
);

it("hides old recording rows when refreshing the file list fails", async () => {
  stub();
  server.use(
    http.get(
      "*/api/v1/telemetry/files",
      () =>
        HttpResponse.json({
          available: true,
          files: [
            {
              path: "old.jsonl",
              size: 10,
              modified_at: 100,
              signal: null,
              active: false,
            },
          ],
        }),
      { once: true },
    ),
    http.get("*/api/v1/telemetry/files", () =>
      HttpResponse.json(
        { error: { code: "system_backend_unavailable", params: {} } },
        { status: 503 },
      ),
    ),
  );
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  await screen.findByRole("button", { name: /old.jsonl/ });
  await user.click(screen.getByRole("button", { name: "Refresh recordings" }));
  await screen.findByText(i18n.t("errors.system_backend_unavailable"));
  expect(
    screen.queryByRole("button", { name: /old.jsonl/ }),
  ).not.toBeInTheDocument();
});

it.each(["signal", "scraper"])(
  "disables saving when a selection is changed back to its saved set (%s)",
  async (field) => {
    const { requests } = stub();
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    await screen.findByRole("button", { name: "Save" });
    const checkbox =
      field === "signal"
        ? within(screen.getByRole("group", { name: "Local" })).getByLabelText(
            "Traces",
          )
        : screen.getByLabelText("CPU");
    await user.click(checkbox);
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    await user.click(checkbox);
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(requests).toHaveLength(0);
  },
);

it("keeps saving disabled when restoring identical defaults with a different file ID", async () => {
  const view = fixture();
  view.settings = structuredClone(view.defaults);
  view.settings.destinations[0].id = "saved001";
  const { requests } = stub(view);
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  await user.click(
    await screen.findByRole("button", { name: "Restore defaults" }),
  );
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  expect(
    screen.queryByText(i18n.t("telemetry.recordsRetained")),
  ).not.toBeInTheDocument();
  expect(requests).toHaveLength(0);
});

it("disables editing during application and polls until it finishes", async () => {
  const view = fixture();
  view.status.applying = true;
  view.status.applied = false;
  stub(view);
  renderWithRouter(<TelemetryPanel />);
  expect(await screen.findByText(i18n.t("telemetry.applying"))).toBeVisible();
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  expect(screen.getByLabelText("Collection interval (seconds)")).toBeDisabled();
  view.status.applying = false;
  await waitFor(
    () =>
      expect(
        screen.getByLabelText("Collection interval (seconds)"),
      ).toBeEnabled(),
    { timeout: 2500 },
  );
  expect(
    screen.queryByText(i18n.t("telemetry.applying")),
  ).not.toBeInTheDocument();
});

it("allows unreadable settings to be repaired by saving defaults without edits", async () => {
  const view = fixture();
  view.status.saved_unreadable = true;
  view.settings = structuredClone(view.defaults);
  const { requests } = stub(view);
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  expect(
    await screen.findByText(i18n.t("telemetry.savedUnreadable")),
  ).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(requests).toHaveLength(1));
  expect(requests[0].destinations[0].kind).toBe("file");
});

it("explains the launcher reason after a failed application is rolled back", async () => {
  stub();
  server.use(
    http.put("*/api/v1/telemetry", () =>
      HttpResponse.json(
        {
          error: {
            code: "telemetry_config_failed_to_start",
            params: { reason: "validate_timeout" },
          },
        },
        { status: 422 },
      ),
    ),
  );
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  const interval = await screen.findByLabelText(
    "Collection interval (seconds)",
  );
  await user.clear(interval);
  await user.type(interval, "20");
  await user.click(screen.getByRole("button", { name: "Save" }));
  expect(
    await screen.findByText(i18n.t("telemetry.reasons.validate_timeout")),
  ).toBeVisible();
});

it("waits for a fresh response before exposing a cached form", async () => {
  stub();
  let release!: () => void;
  const wait = new Promise<void>((resolve) => {
    release = resolve;
  });
  server.use(
    http.get("*/api/v1/telemetry", async () => {
      await wait;
      const fresh = fixture();
      fresh.settings.host_metrics.interval_seconds = 40;
      return HttpResponse.json(fresh);
    }),
  );
  const { queryClient } = renderWithRouter(<TelemetryPanel />);
  queryClient.setQueryDefaults(getGetTelemetryApiV1TelemetryGetQueryKey(), {
    staleTime: Infinity,
  });
  queryClient.setQueryData(
    getGetTelemetryApiV1TelemetryGetQueryKey(),
    fixture(),
  );
  await screen.findByText(i18n.t("common.loading"));
  expect(
    screen.queryByLabelText("Collection interval (seconds)"),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Save" }),
  ).not.toBeInTheDocument();
  release();
  expect(
    await screen.findByLabelText("Collection interval (seconds)"),
  ).toHaveValue(40);
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
});

it("warns and reloads when saved settings change elsewhere", async () => {
  const { view } = stub();
  const { queryClient } = renderWithRouter(<TelemetryPanel />);
  const user = userEvent.setup();
  const interval = await screen.findByLabelText(
    "Collection interval (seconds)",
  );
  await user.clear(interval);
  await user.type(interval, "20");
  view.settings.host_metrics.interval_seconds = 40;
  await act(() =>
    queryClient.refetchQueries({
      queryKey: getGetTelemetryApiV1TelemetryGetQueryKey(),
    }),
  );
  expect(
    await screen.findByText(i18n.t("telemetry.changedElsewhere")),
  ).toBeVisible();
  expect(interval).toHaveValue(40);
  expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
});

it("can reapply unchanged settings when they are not applied", async () => {
  const view = fixture();
  view.status.applied = false;
  const { requests } = stub(view);
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  await user.click(await screen.findByRole("button", { name: "Apply again" }));
  await waitFor(() => expect(requests).toHaveLength(1));
});

it("connects an overlapping prefix error to its input", async () => {
  stub();
  server.use(
    http.put("*/api/v1/telemetry", () =>
      HttpResponse.json(
        {
          error: {
            code: "validation_error",
            params: {
              location: "destinations[0].file.path_prefix",
              reason: "overlapping_path",
            },
          },
        },
        { status: 422 },
      ),
    ),
  );
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  const prefix = await screen.findByLabelText("Path prefix");
  await user.type(prefix, "expo/");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await screen.findByText(
    new RegExp(i18n.t("telemetry.validation.overlapping_path")),
  );
  expect(prefix).toHaveAttribute("aria-invalid", "true");
  expect(prefix).toHaveAccessibleDescription(
    expect.stringContaining(i18n.t("telemetry.validation.overlapping_path")),
  );
});

it.each([false, true])(
  "preserves entered secrets across endpoint edits and restores eligible keeps (entered=%s)",
  async (entered) => {
    const { requests } = stub();
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    const endpoint = await screen.findByLabelText("Endpoint URL");
    await user.clear(endpoint);
    await user.type(endpoint, "https://typo.example.com");
    if (entered)
      await user.type(screen.getByLabelText("Header value"), "new-secret");
    await user.clear(endpoint);
    await user.type(
      endpoint,
      entered ? "https://fixed.example.com" : "https://example.com",
    );
    if (entered)
      expect(screen.getByLabelText("Header value")).toHaveValue("new-secret");
    else {
      expect(
        screen.queryByText(i18n.t("telemetry.reenterHeaders")),
      ).not.toBeInTheDocument();
      await user.type(screen.getByLabelText("Path prefix"), "changed/");
    }
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].destinations[1].otlp_http?.headers).toEqual([
      entered
        ? { name: "Authorization", value: "new-secret" }
        : { name: "Authorization", keep: true },
    ]);
  },
);

it("identifies configured headers and exposes the add destination state", async () => {
  stub();
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  const name = await screen.findByLabelText("Header name");
  expect(name).toHaveAccessibleDescription(
    i18n.t("telemetry.headerConfigured"),
  );
  expect(
    screen.getByRole("button", { name: "Change value for Authorization" }),
  ).toBeVisible();
  expect(
    screen.getByRole("button", { name: "Remove header Authorization" }),
  ).toBeVisible();
  const add = screen.getByRole("button", { name: "Add destination" });
  expect(add).toHaveAttribute("aria-expanded", "false");
  await user.click(add);
  expect(add).toHaveAttribute("aria-expanded", "true");
});

it.each(["budget", "destinations", "header", "signals", "metrics"])(
  "explains why saving is blocked (%s)",
  async (cause) => {
    const view = fixture();
    const local = view.settings.destinations[0];
    if (cause === "budget") {
      local.file!.max_megabytes = 256;
      local.file!.max_backups = 32;
    }
    if (cause === "destinations") view.settings.destinations = [];
    if (cause === "header")
      view.settings.destinations[1].otlp_http!.headers[0].has_value = false;
    if (cause === "signals")
      view.settings.destinations.forEach((destination) => {
        destination.signals = [];
      });
    if (cause === "metrics") {
      view.settings.host_metrics.enabled = true;
      view.settings.destinations.forEach((destination) => {
        destination.signals = ["traces"];
      });
    }
    stub(view);
    renderWithRouter(<TelemetryPanel />);
    const save = await screen.findByRole("button", { name: "Save" });
    const messages = {
      budget: "telemetry.validation.disk_budget_exceeded",
      destinations: "telemetry.noDestinations",
      header: "telemetry.missingHeaderValue",
      signals: "telemetry.validation.signal_required",
      metrics: "telemetry.validation.metrics_destination_required",
    } as const;
    expect(save).toBeDisabled();
    expect(save).toHaveAccessibleDescription(
      i18n.t(messages[cause as keyof typeof messages]),
    );
  },
);
