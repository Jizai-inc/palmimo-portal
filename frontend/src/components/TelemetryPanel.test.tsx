import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";

import type {
  TelemetrySettingsInput,
  TelemetrySettingsView,
  TelemetryView,
} from "@/api/generated/models";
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
          within(backend).getByRole("button", { name: "Change value" }),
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
      const { view } = stub();
      server.use(
        http.put("*/api/v1/telemetry", () =>
          HttpResponse.json({ error: { code, params: {} } }, { status: 422 }),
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
      expect(view.settings.host_metrics.interval_seconds).toBe(30);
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
    let reads = 0;
    let release: () => void = () => {};
    server.use(
      http.get("*/api/v1/telemetry", () => {
        reads++;
        return HttpResponse.json(
          reads > 1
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
    expect(reads).toBe(2);
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("hides stale settings if the GET after saving fails", async () => {
    stub();
    let reads = 0;
    server.use(
      http.get("*/api/v1/telemetry", () =>
        ++reads === 1
          ? HttpResponse.json(fixture())
          : HttpResponse.json(
              { error: { code: "system_backend_unavailable", params: {} } },
              { status: 503 },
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
    await screen.findByRole("button", { name: "Retry" });
    expect(screen.queryByLabelText("Endpoint URL")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Save" }),
    ).not.toBeInTheDocument();
  });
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
  let reads = 0;
  server.use(
    http.get("*/api/v1/telemetry/files", () =>
      ++reads === 1
        ? HttpResponse.json({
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
          })
        : HttpResponse.json(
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

it("retains edits when a refused restart restores the previous settings", async () => {
  stub();
  server.use(
    http.put("*/api/v1/telemetry", () => {
      return HttpResponse.json(
        { error: { code: "polkit_denied", params: {} } },
        { status: 503 },
      );
    }),
  );
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  const endpoint = await screen.findByLabelText("Endpoint URL");
  await user.clear(endpoint);
  await user.type(endpoint, "https://other.example.com");
  await user.type(screen.getByLabelText("Header value"), "new-secret");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await screen.findByText(i18n.t("errors.polkit_denied"));
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled(),
  );
  expect(screen.getByText(i18n.t("telemetry.applied"))).toBeVisible();
  expect(screen.getByLabelText("Header value")).toHaveValue("new-secret");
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
