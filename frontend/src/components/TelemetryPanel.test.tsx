import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { expect, it, vi } from "vitest";

import type {
  TelemetrySettingsInput,
  TelemetrySettingsView,
  TelemetryView,
} from "@/api/generated/models";
import { getGetTelemetryApiV1TelemetryGetQueryKey } from "@/api/generated/telemetry/telemetry";
import { TelemetryPanel } from "@/components/TelemetryPanel";
import { TelemetryRecords } from "@/components/TelemetryRecords";
import i18n from "@/i18n";
import { deferDownload } from "@/test/deferDownload";
import { renderWithProviders, renderWithRouter } from "@/test/render";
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
    power_available: true,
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
      journald_readable: null,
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
      const input = (await request.json()) as TelemetrySettingsInput;
      requests.push(input);
      view.settings = {
        host_metrics: input.host_metrics,
        destinations: input.destinations.map((destination, index) => ({
          ...destination,
          id: destination.id ?? `new${index}`,
          otlp_http: destination.otlp_http
            ? {
                ...destination.otlp_http,
                headers: destination.otlp_http.headers.map((header) => ({
                  name: header.name,
                  has_value: !!header.value || !!header.keep,
                })),
              }
            : undefined,
        })),
      };
      return HttpResponse.json(view);
    }),
  );
  return { view, requests };
}

async function editDestination(
  user: ReturnType<typeof userEvent.setup>,
  name = "Local",
) {
  const row = await screen.findByRole("listitem", { name });
  await user.click(within(row).getByRole("button", { name: "Edit" }));
  return screen.findByRole("alertdialog");
}

it("previews HTTP URLs for the selected signals as the base URL changes", async () => {
  stub();
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  const dialog = await editDestination(user, "Backend");
  const endpoint = within(dialog).getByLabelText("Base URL");
  await user.clear(endpoint);
  await user.type(endpoint, "https://");
  expect(within(dialog).queryByText(/https:\/\/.*\/v1\//)).not.toBeInTheDocument();
  await user.type(endpoint, "h/otlp/");
  for (const signal of ["traces", "logs", "metrics"]) {
    expect(within(dialog).getByText(`https://h/otlp/v1/${signal}`)).toBeVisible();
  }
  await user.click(within(dialog).getByRole("checkbox", { name: "Logs" }));
  expect(within(dialog).queryByText("https://h/otlp/v1/logs")).not.toBeInTheDocument();
  expect(within(dialog).getByText("https://h/otlp/v1/traces")).toBeVisible();
  expect(within(dialog).getByText("https://h/otlp/v1/metrics")).toBeVisible();
});

it.each(["new", "existing"])(
  "associates a rejected HTTP endpoint with its field (%s destination)",
  async (mode) => {
    const view = fixture();
    view.settings.destinations[1].otlp_http!.headers = [];
    if (mode === "new") view.settings = structuredClone(view.defaults);
    stub(view);
    let rejected = false;
    server.use(
      http.put("*/api/v1/telemetry", async ({ request }) => {
        const input = (await request.json()) as TelemetrySettingsInput;
        const index = input.destinations.findIndex(
          (destination) => destination.otlp_http?.endpoint === "https://h/otlp",
        );
        expect(index).toBe(1);
        if (mode === "new")
          expect(input.destinations[index]).not.toHaveProperty("id");
        rejected = true;
        return HttpResponse.json(
          {
            error: {
              code: "validation_error",
              params: {
                location: `destinations.${index}.otlp_http.endpoint`,
                reason: "signal_path_in_endpoint",
              },
            },
          },
          { status: 422 },
        );
      }),
    );
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    if (mode === "new") {
      await user.click(
        await screen.findByRole("button", { name: "Add destination" }),
      );
      await user.click(
        screen.getByRole("menuitem", { name: "HTTP (OTLP/HTTP)" }),
      );
    } else {
      await editDestination(user, "Backend");
    }
    const dialog = screen.getByRole("alertdialog");
    const endpoint = within(dialog).getByLabelText("Base URL");
    await user.clear(endpoint);
    await user.type(endpoint, "https://h/otlp");
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(rejected).toBe(true));
    await waitFor(() => expect(endpoint).toHaveAttribute("aria-invalid", "true"));
    const descriptions = endpoint.getAttribute("aria-describedby")!
      .split(" ")
      .map((id) => document.getElementById(id)!);
    const reason = descriptions.find(
      (element) => element.getAttribute("role") === "alert",
    );
    expect(reason).toBeVisible();
    expect(reason).toHaveTextContent(/\S/);
    expect(endpoint.parentElement).toContainElement(reason!);
  },
);

it("shows a signal path error and hides HTTP previews while typing", async () => {
  const view = fixture();
  view.settings.destinations[1].otlp_http!.headers = [];
  stub(view);
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  const dialog = await editDestination(user, "Backend");
  const endpoint = within(dialog).getByLabelText("Base URL");
  await user.clear(endpoint);
  await user.type(endpoint, "https://h/otlp");
  expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
  expect(within(dialog).getByText("https://h/otlp/v1/traces")).toBeVisible();
  for (const signal of ["traces", "metrics", "logs"]) {
    await user.clear(endpoint);
    await user.type(endpoint, `https://h/otlp/v1/${signal}/`);
    const reason = within(dialog).getByRole("alert");
    expect(reason).toBeVisible();
    expect(reason).toHaveTextContent(/\S/);
    expect(endpoint).toHaveAttribute("aria-invalid", "true");
    expect(endpoint.getAttribute("aria-describedby")!.split(" ")).toContain(
      reason.id,
    );
    expect(within(dialog).queryByRole("list")).not.toBeInTheDocument();
  }
  await user.clear(endpoint);
  await user.type(endpoint, "https://h/otlp");
  expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
  expect(endpoint).not.toHaveAttribute("aria-invalid", "true");
  expect(within(dialog).getByText("https://h/otlp/v1/traces")).toBeVisible();
});

it("offers only platform update when the Collector is absent", async () => {
  stub({ ...fixture(), available: false });
  renderWithRouter(<TelemetryPanel />);
  expect(
    await screen.findByRole("link", { name: "Open software update" }),
  ).toHaveAttribute("href", "/settings/update");
  expect(
    screen.queryByRole("button", { name: "Add destination" }),
  ).not.toBeInTheDocument();
});

it("reveals metrics controls only when enabled and applies just that change", async () => {
  const { requests } = stub();
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  await user.click((await screen.findAllByRole("button", { name: "Edit" }))[0]);
  const dialog = await screen.findByRole("alertdialog", {
    name: "Device metrics",
  });
  expect(
    within(dialog).queryByLabelText("Collection interval (seconds)"),
  ).not.toBeInTheDocument();
  expect(within(dialog).queryByLabelText("CPU")).not.toBeInTheDocument();
  await user.click(within(dialog).getByLabelText("Collect metrics"));
  const interval = within(dialog).getByLabelText(
    "Collection interval (seconds)",
  );
  await user.clear(interval);
  await user.type(interval, "20");
  await user.click(
    within(dialog).getByRole("checkbox", { name: "Swap" }),
  );
  await user.click(within(dialog).getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
  );
  expect(screen.getByText(/Every 20 seconds:/)).toBeVisible();
  expect(requests[0].host_metrics).toMatchObject({
    enabled: true,
    interval_seconds: 20,
    scrapers: expect.arrayContaining(["paging"]),
  });
  expect(requests[0].destinations[1].otlp_http?.headers).toEqual([
    { name: "Authorization", keep: true },
  ]);
});

it("applies file details and selected signals without changing other items", async () => {
  const { requests } = stub();
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  const dialog = await editDestination(user);
  await user.type(within(dialog).getByLabelText("File location"), "expo/");
  expect(within(dialog).getByText("traces.jsonl")).toBeVisible();
  await user.click(within(dialog).getByLabelText("Traces"));
  expect(within(dialog).getByText("logs.jsonl")).toBeVisible();
  await user.click(within(dialog).getByLabelText("Logs"));
  const size = within(dialog).getByLabelText("Max file size (MB)");
  await user.clear(size);
  await user.type(size, "64");
  expect(
    within(dialog).getByText(i18n.t("telemetry.recordsRetained")),
  ).toBeVisible();
  await user.click(within(dialog).getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
  );
  expect(
    within(screen.getByRole("listitem", { name: "Local" })).getByText(
      "/var/log/palmimo/telemetry/expo/*.jsonl",
    ),
  ).toBeVisible();
  expect(requests[0].destinations[0]).toMatchObject({
    signals: ["metrics"],
    file: { path_prefix: "expo/", max_megabytes: 64 },
  });
  expect(requests[0].host_metrics.enabled).toBe(false);
});

it.each([false, true])(
  "keeps or replaces a configured secret without reading it (replace=%s)",
  async (replace) => {
    const { requests } = stub();
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    const dialog = await editDestination(user, "Backend");
    expect(
      within(dialog).getByLabelText("Key"),
    ).toHaveAccessibleDescription(i18n.t("telemetry.headerConfigured"));
    expect(
      within(dialog).getByRole("button", {
        name: "Remove Authorization",
      }),
    ).toBeVisible();
    await user.type(within(dialog).getByLabelText("Name"), " updated");
    if (replace) {
      await user.click(
        within(dialog).getByRole("button", {
          name: "Change value for Authorization",
        }),
      );
      await user.type(
        within(dialog).getByLabelText("Value"),
        "new-secret",
      );
    } else
      expect(
        within(dialog).queryByLabelText("Value"),
      ).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
    );
    expect(requests[0].destinations[1].otlp_http?.headers).toEqual([
      replace
        ? { name: "Authorization", value: "new-secret" }
        : { name: "Authorization", keep: true },
    ]);
  },
);

it.each([false, true])(
  "requires reentry after endpoint edits and preserves entered values across typo fixes (entered=%s)",
  async (entered) => {
    const { requests } = stub();
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    const dialog = await editDestination(user, "Backend");
    const endpoint = within(dialog).getByLabelText("Base URL");
    await user.clear(endpoint);
    await user.type(endpoint, "https://typo.example.com");
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    expect(
      within(dialog).getByText(i18n.t("telemetry.reenterHeaders")),
    ).toBeVisible();
    if (entered)
      await user.type(
        within(dialog).getByLabelText("Value"),
        "new-secret",
      );
    await user.clear(endpoint);
    await user.type(
      endpoint,
      entered ? "https://fixed.example.com" : "https://example.com",
    );
    if (entered)
      expect(within(dialog).getByLabelText("Value")).toHaveValue(
        "new-secret",
      );
    else {
      expect(
        within(dialog).queryByText(i18n.t("telemetry.reenterHeaders")),
      ).not.toBeInTheDocument();
      await user.type(within(dialog).getByLabelText("Name"), " updated");
    }
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].destinations[1].otlp_http?.headers).toEqual([
      entered
        ? { name: "Authorization", value: "new-secret" }
        : { name: "Authorization", keep: true },
    ]);
  },
);

it.each(["Local files", "HTTP (OTLP/HTTP)"])(
  "adds destinations below their list through a type menu (%s)",
  async (kind) => {
    const { requests } = stub();
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    const add = await screen.findByRole("button", { name: "Add destination" });
    const row = screen.getByRole("listitem", { name: "Backend" });
    expect(
      row.compareDocumentPosition(add) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    await user.click(add);
    expect(add).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("menuitem", { name: /Cloud/ })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    await user.click(screen.getByRole("menuitem", { name: kind }));
    const dialog = await screen.findByRole("alertdialog", {
      name: "Add destination",
    });
    expect(
      within(dialog).getByLabelText(
        kind === "Local files" ? "File location" : "Base URL",
      ),
    ).toBeVisible();
    await user.type(
      within(dialog).getByLabelText(
        kind === "Local files" ? "File location" : "Base URL",
      ),
      kind === "Local files" ? "expo/" : "https://new.example.com",
    );
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
    );
    expect(screen.getByRole("listitem", { name: kind })).toBeVisible();
    expect(requests[0].destinations[2]).not.toHaveProperty("id");
  },
);

it.each([
  "telemetry_config_failed_to_start",
  "telemetry_config_rejected",
  "telemetry_apply_timeout",
  "polkit_denied",
])("keeps the dialog and its secret on a failed save (%s)", async (code) => {
  stub();
  server.use(
    http.put("*/api/v1/telemetry", () =>
      HttpResponse.json(
        { error: { code, params: { reason: "validate_timeout" } } },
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
  const dialog = await editDestination(user, "Backend");
  await user.click(
    within(dialog).getByRole("button", {
      name: "Change value for Authorization",
    }),
  );
  await user.type(within(dialog).getByLabelText("Value"), "new-secret");
  await user.click(within(dialog).getByRole("button", { name: "Save" }));
  expect(
    await within(dialog).findByText(i18n.t(`errors.${code}`)),
  ).toBeVisible();
  await waitFor(() =>
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeEnabled(),
  );
  expect(within(dialog).getByLabelText("Value")).toHaveValue(
    "new-secret",
  );
  if (code === "telemetry_config_failed_to_start")
    expect(
      within(dialog).getByText(i18n.t("telemetry.reasons.validate_timeout")),
    ).toBeVisible();
});

it.each(["error", "applying"])(
  "retains the draft and failure after a disconnected save and refresh (%s)",
  async (refresh) => {
    const { view } = stub();
    let failed = false;
    let finished = false;
    server.use(
      http.put("*/api/v1/telemetry", () => {
        failed = true;
        return HttpResponse.error();
      }),
      http.get("*/api/v1/telemetry", () => {
        if (!failed) return HttpResponse.json(view);
        if (refresh === "error" && !finished)
          return HttpResponse.json(
            { error: { code: "system_backend_unavailable", params: {} } },
            { status: 503 },
          );
        return HttpResponse.json({
          ...view,
          status: { ...view.status, applying: !finished, applied: false },
        });
      }),
    );
    const user = userEvent.setup();
    const { queryClient } = renderWithRouter(<TelemetryPanel />);
    const dialog = await editDestination(user, "Backend");
    const endpoint = within(dialog).getByLabelText("Base URL");
    await user.clear(endpoint);
    await user.type(endpoint, "https://other.example.com");
    await user.type(
      within(dialog).getByLabelText("Value"),
      "new-secret",
    );
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(
      await within(dialog).findByText(i18n.t("common.networkError")),
    ).toBeVisible();
    if (refresh === "error")
      expect(
        await within(dialog).findByText(
          i18n.t("errors.system_backend_unavailable"),
        ),
      ).toBeVisible();
    else await waitFor(() => expect(endpoint).toBeDisabled());
    expect(within(dialog).getByLabelText("Value")).toHaveValue(
      "new-secret",
    );
    finished = true;
    await act(() =>
      queryClient.refetchQueries({
        queryKey: getGetTelemetryApiV1TelemetryGetQueryKey(),
      }),
    );
    await waitFor(() => expect(endpoint).toBeEnabled());
    expect(within(dialog).getByLabelText("Value")).toHaveValue(
      "new-secret",
    );
    expect(
      within(dialog).getByText(i18n.t("common.networkError")),
    ).toBeVisible();
    if (refresh === "applying")
      expect(
        within(dialog).getByText(i18n.t("telemetry.rolledBack")),
      ).toBeVisible();
  },
);

it.each([false, true])(
  "waits for a fresh response before exposing cached settings (first fetch fails=%s)",
  async (failFirst) => {
    stub();
    const user = userEvent.setup();
    let failed = false;
    let release!: () => void;
    const wait = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.get("*/api/v1/telemetry", async () => {
        await wait;
        if (failFirst && !failed) {
          failed = true;
          return HttpResponse.json(
            { error: { code: "system_backend_unavailable", params: {} } },
            { status: 503 },
          );
        }
        const fresh = fixture();
        fresh.settings.destinations[0].label = "Fresh local";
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
      screen.queryByRole("button", { name: "Edit" }),
    ).not.toBeInTheDocument();
    release();
    if (failFirst) {
      await screen.findByRole("button", { name: "Retry" });
      expect(
        screen.queryByRole("button", { name: "Edit" }),
      ).not.toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Retry" }));
    }
    expect(
      await screen.findByRole("listitem", { name: "Fresh local" }),
    ).toBeVisible();
  },
);

it("notifies and reloads an open editor when saved settings change elsewhere", async () => {
  const { view } = stub();
  const user = userEvent.setup();
  const { queryClient } = renderWithRouter(<TelemetryPanel />);
  const dialog = await editDestination(user);
  await user.type(within(dialog).getByLabelText("Name"), " draft");
  view.settings.destinations[0].label = "Changed elsewhere";
  await act(() =>
    queryClient.refetchQueries({
      queryKey: getGetTelemetryApiV1TelemetryGetQueryKey(),
    }),
  );
  await waitFor(() =>
    expect(within(dialog).getByLabelText("Name")).toHaveValue(
      "Changed elsewhere",
    ),
  );
  expect(
    within(dialog).getByText(i18n.t("telemetry.changedElsewhere")),
  ).toBeVisible();
  expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
});

it("keeps all actions disabled until a successful save has refreshed the list", async () => {
  const { view } = stub();
  let release!: () => void;
  let updating = false;
  const wait = new Promise<void>((resolve) => {
    release = resolve;
  });
  server.use(
    http.put("*/api/v1/telemetry", () => {
      updating = true;
      view.settings.destinations[0].label = "Updated local";
      return HttpResponse.json(view);
    }),
    http.get("*/api/v1/telemetry", async () => {
      if (updating) await wait;
      return HttpResponse.json(view);
    }),
  );
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  const dialog = await editDestination(user);
  await user.type(within(dialog).getByLabelText("Name"), " updated");
  await user.click(within(dialog).getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
  );
  expect(
    screen.getByRole("button", { name: "Add destination" }),
  ).toBeDisabled();
  release();
  expect(
    await screen.findByRole("listitem", { name: "Updated local" }),
  ).toBeVisible();
  await waitFor(() =>
    expect(
      screen.getByRole("button", { name: "Add destination" }),
    ).toBeEnabled(),
  );
});

it.each([false, true])(
  "restores defaults only after confirmation and resolves destination IDs (identical=%s)",
  async (identical) => {
    const view = fixture();
    view.settings.destinations = identical
      ? structuredClone(view.defaults.destinations)
      : [view.settings.destinations[1]];
    if (identical) view.settings.destinations[0].id = "saved001";
    const { requests } = stub(view);
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    await user.click(
      await screen.findByRole("button", { name: "Restore defaults" }),
    );
    expect(requests).toHaveLength(0);
    const dialog = screen.getByRole("alertdialog");
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
    );
    expect(requests[0].destinations[0].id).toBe(
      identical ? "saved001" : undefined,
    );
    expect(screen.getByRole("listitem", { name: "Local" })).toBeVisible();
  },
);

it("confirms deletion and prevents deleting the last destination", async () => {
  const { requests } = stub();
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  await user.click(
    within(await screen.findByRole("listitem", { name: "Local" })).getByRole(
      "button",
      { name: "Delete" },
    ),
  );
  const dialog = screen.getByRole("alertdialog");
  expect(
    within(dialog).getByText(i18n.t("telemetry.recordsRetained")),
  ).toBeVisible();
  expect(requests).toHaveLength(0);
  await user.click(within(dialog).getByRole("button", { name: "Delete" }));
  await waitFor(() =>
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
  );
  expect(
    screen.queryByRole("listitem", { name: "Local" }),
  ).not.toBeInTheDocument();
  const last = within(
    screen.getByRole("listitem", { name: "Backend" }),
  ).getByRole("button", { name: "Delete" });
  expect(last).toBeDisabled();
  expect(last).toHaveAttribute("title", i18n.t("telemetry.lastDestination"));
});

it.each(["signal", "scraper"])(
  "does not submit when a selection is changed back to its saved set (%s)",
  async (field) => {
    const view = fixture();
    view.settings.host_metrics.enabled = true;
    const { requests } = stub(view);
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    if (field === "signal") await editDestination(user);
    else
      await user.click(
        (await screen.findAllByRole("button", { name: "Edit" }))[0],
      );
    const dialog = screen.getByRole("alertdialog");
    const checkbox = within(dialog).getByLabelText(
      field === "signal" ? "Traces" : "CPU",
    );
    await user.click(checkbox);
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeEnabled();
    await user.click(checkbox);
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
    expect(requests).toHaveLength(0);
  },
);

it("can repair unreadable settings or reapply unchanged settings from the status card", async () => {
  const view = fixture();
  view.status.applied = false;
  view.status.saved_unreadable = true;
  view.settings = structuredClone(view.defaults);
  const { requests } = stub(view);
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  expect(
    await screen.findByText(i18n.t("telemetry.savedUnreadable")),
  ).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Apply again" }));
  await waitFor(() => expect(requests).toHaveLength(1));
});

it("disables edits during application and polls until it finishes", async () => {
  const view = fixture();
  view.status.applying = true;
  view.status.applied = false;
  stub(view);
  renderWithRouter(<TelemetryPanel />);
  await screen.findByText(i18n.t("telemetry.applying"));
  expect(
    screen.getByRole("button", { name: "Add destination" }),
  ).toBeDisabled();
  expect(
    screen
      .getAllByRole("button", { name: "Edit" })
      .every((button) => button.hasAttribute("disabled")),
  ).toBe(true);
  expect(
    screen
      .getAllByRole("button", { name: "Delete" })
      .every((button) => button.hasAttribute("disabled")),
  ).toBe(true);
  view.status.applying = false;
  await waitFor(
    () =>
      expect(
        screen.getByRole("button", { name: "Add destination" }),
      ).toBeEnabled(),
    { timeout: 2500 },
  );
});

it("connects a server validation reason to the affected prefix", async () => {
  stub();
  server.use(
    http.put("*/api/v1/telemetry", () =>
      HttpResponse.json(
        {
          error: {
            code: "validation_error",
            params: {
              location: "destinations.0.file.path_prefix",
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
  const dialog = await editDestination(user);
  const prefix = within(dialog).getByLabelText("File location");
  await user.type(prefix, "expo/");
  await user.click(within(dialog).getByRole("button", { name: "Save" }));
  await waitFor(() => expect(prefix).toHaveAttribute("aria-invalid", "true"));
  expect(prefix).toHaveAccessibleDescription(
    expect.stringContaining(i18n.t("telemetry.validation.overlapping_path")),
  );
});

it.each(["budget", "header", "signals", "metrics"])(
  "explains why a dialog cannot save (%s)",
  async (cause) => {
    const view = fixture();
    const local = view.settings.destinations[0];
    if (cause === "budget") {
      local.file!.max_megabytes = 256;
      local.file!.max_backups = 32;
    }
    if (cause === "header")
      view.settings.destinations[1].otlp_http!.headers[0].has_value = false;
    if (cause === "signals")
      view.settings.destinations.forEach((item) => {
        item.signals = [];
      });
    if (cause === "metrics") {
      view.settings.host_metrics.enabled = true;
      view.settings.destinations.forEach((item) => {
        item.signals = ["traces"];
      });
    }
    stub(view);
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    const dialog = await editDestination(
      user,
      cause === "header" ? "Backend" : "Local",
    );
    const messages = {
      budget: "telemetry.validation.disk_budget_exceeded",
      header: "telemetry.missingHeaderValue",
      signals: "telemetry.validation.signal_required",
      metrics: "telemetry.validation.metrics_destination_required",
    } as const;
    expect(
      within(dialog).getByRole("button", { name: "Save" }),
    ).toHaveAccessibleDescription(
      i18n.t(messages[cause as keyof typeof messages]),
    );
    expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
  },
);

it.each([false, true])(
  "refreshes readable recording rows and hides stale rows after failure (failure=%s)",
  async (failure) => {
    stub();
    let refreshed = false;
    server.use(
      http.get("*/api/v1/telemetry/files", () =>
        refreshed
          ? failure
            ? HttpResponse.json(
                { error: { code: "system_backend_unavailable", params: {} } },
                { status: 503 },
              )
            : HttpResponse.json({ available: true, files: [] })
          : HttpResponse.json({
              available: true,
              files: [
                {
                  path: "metrics.jsonl",
                  size: 634469,
                  modified_at: 100,
                  signal: "metrics",
                  active: true,
                },
                {
                  path: "logs.jsonl",
                  size: 3431764,
                  modified_at: 100,
                  signal: "logs",
                  active: false,
                },
              ],
            }),
      ),
    );
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    expect(await screen.findByText("634 KB")).toBeVisible();
    expect(screen.getByText("3.4 MB")).toBeVisible();
    refreshed = true;
    await user.click(screen.getByRole("button", { name: "Refresh list" }));
    if (failure)
      await screen.findByText(i18n.t("errors.system_backend_unavailable"));
    else await screen.findByText(i18n.t("telemetry.recordsEmpty"));
    expect(
      screen.queryByRole("listitem", { name: "metrics.jsonl" }),
    ).not.toBeInTheDocument();
  },
);

it("previews the last hundred lines with size warnings and saves an authenticated download", async () => {
  stub();
  const path = "expo/day 1-metrics.jsonl";
  const token = "telemetry-session";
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
    http.get("*/api/v1/telemetry/files/download", ({ request }) => {
      if (request.headers.get("X-Palmimo-Session") !== token) return new HttpResponse(null, { status: 401 });
      expect(new URL(request.url).searchParams.get("path")).toBe(path);
      return new HttpResponse('{"hello":"world"}\n', { headers: { "Content-Type": "application/x-ndjson" } });
    }),
  );
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  const row = await screen.findByRole("listitem", { name: path });
  const save = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const createObjectURL = vi.fn<(blob: Blob) => string>(() => "blob:telemetry");
  const revokeObjectURL = vi.fn();
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = createObjectURL;
    static revokeObjectURL = revokeObjectURL;
  });
  localStorage.setItem("palmimo.session", token);
  try {
    await user.click(within(row).getByRole("button", { name: "Download" }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(save.mock.contexts[0]).toHaveAttribute("download", "day 1-metrics.jsonl");
    const [[savedBlob]] = createObjectURL.mock.calls;
    expect(savedBlob.type).toBe("application/octet-stream");
    expect(await savedBlob.text()).toBe('{"hello":"world"}\n');
  } finally {
    localStorage.removeItem("palmimo.session");
    save.mockRestore();
    vi.unstubAllGlobals();
  }
  await user.click(within(row).getByRole("button", { name: "View" }));
  const dialog = screen.getByRole("alertdialog");
  expect(await within(dialog).findByText(/"hello": "world"/)).toBeVisible();
  expect(within(dialog).getByText("partial-record")).toBeVisible();
  expect(within(dialog).getByText(i18n.t("telemetry.truncated"))).toBeVisible();
  expect(
    within(dialog).getByText(i18n.t("telemetry.recordsLimited")),
  ).toBeVisible();
  await user.click(within(dialog).getByRole("button", { name: "Close" }));
  await waitFor(() =>
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
  );
});

it.each(["Download", "View"])("continues an active telemetry download when clicking %s on another row", async (action) => {
  const files = ["first.jsonl", "second.jsonl"].map((path) => ({ path, size: 5, modified_at: 100, active: false }));
  const firstRequested = vi.fn();
  let finish = () => {};
  const pending = new Promise<void>((resolve) => { finish = resolve; });
  const save = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = vi.fn(() => "blob:telemetry");
    static revokeObjectURL = vi.fn();
  });
  server.use(
    http.get("*/api/v1/telemetry/files", () => HttpResponse.json({ available: true, files })),
    http.get("*/api/v1/telemetry/files/content", () => HttpResponse.json({ lines: [], limited: false })),
    http.get("*/api/v1/telemetry/files/download", async ({ request }) => {
      if (new URL(request.url).searchParams.get("path") === files[0].path) {
        firstRequested();
        await pending;
      }
      return new HttpResponse("file", { headers: { "Content-Type": "application/x-ndjson" } });
    }),
  );
  const user = userEvent.setup();
  renderWithProviders(<TelemetryRecords />);
  try {
    const first = await screen.findByRole("listitem", { name: "first.jsonl" });
    await user.click(within(first).getByRole("button", { name: "Download" }));
    await waitFor(() => expect(firstRequested).toHaveBeenCalledTimes(1));

    const second = screen.getByRole("listitem", { name: "second.jsonl" });
    await user.click(within(second).getByRole("button", { name: action }));
    if (action === "Download") {
      await waitFor(() => expect(save.mock.contexts[0]).toHaveAttribute("download", files[1].path));
    } else {
      await screen.findByRole("alertdialog");
    }
    await act(async () => finish());

    await waitFor(() => expect(save.mock.contexts.map((link) => (link as HTMLAnchorElement).download)).toEqual(
      action === "Download" ? [files[1].path, files[0].path] : [files[0].path],
    ));
  } finally {
    finish();
    save.mockRestore();
    vi.unstubAllGlobals();
  }
});

it("aborts a telemetry download without saving on unmount", async () => {
  const path = "first.jsonl";
  const download = deferDownload("/api/v1/telemetry/files/download");
  const save = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = vi.fn(() => "blob:telemetry");
    static revokeObjectURL = vi.fn();
  });
  server.use(http.get("*/api/v1/telemetry/files", () => HttpResponse.json({
    available: true, files: [{ path, size: 5, modified_at: 100, active: false }],
  })));
  const user = userEvent.setup();
  const { unmount } = renderWithProviders(<TelemetryRecords />);
  try {
    const row = await screen.findByRole("listitem", { name: path });
    await user.click(within(row).getByRole("button", { name: "Download" }));
    await waitFor(() => expect(download.signal).toBeDefined());
    unmount();

    await act(async () => {
      download.release();
      await download.bodyRead;
    });
    expect(save).not.toHaveBeenCalled();
    expect(download.signal?.aborted).toBe(true);
  } finally {
    download.release();
    download.restore();
    save.mockRestore();
    vi.unstubAllGlobals();
  }
});

it("cancels a file edit and clears the retention notice when its prefix is restored", async () => {
  const { requests } = stub();
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  const dialog = await editDestination(user);
  const prefix = within(dialog).getByLabelText("File location");
  expect(
    within(dialog).queryByText(i18n.t("telemetry.recordsRetained")),
  ).not.toBeInTheDocument();
  await user.type(prefix, "expo/");
  expect(
    within(dialog).getByText(i18n.t("telemetry.recordsRetained")),
  ).toBeVisible();
  await user.clear(prefix);
  expect(
    within(dialog).queryByText(i18n.t("telemetry.recordsRetained")),
  ).not.toBeInTheDocument();
  await user.type(prefix, "unsaved/");
  await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await waitFor(() =>
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
  );
  expect(requests).toHaveLength(0);
  const reopened = await editDestination(user);
  expect(within(reopened).getByLabelText("File location")).toHaveValue("");
});

it("updates the file summary when limits or selected signals change", async () => {
  stub();
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  const dialog = await editDestination(user);
  const summary = within(dialog).getByRole("status");
  expect(summary).toHaveTextContent(/\b864\b/);
  const size = within(dialog).getByLabelText("Max file size (MB)");
  const backups = within(dialog).getByLabelText("Old files to keep");
  const days = within(dialog).getByLabelText("Days to keep old files");
  await user.clear(size);
  await user.type(size, "64");
  await user.clear(backups);
  await user.type(backups, "3");
  await user.clear(days);
  await user.type(days, "7");
  for (const value of [64, 3, 7, 768])
    expect(summary).toHaveTextContent(new RegExp(`\\b${value}\\b`));
  await user.click(within(dialog).getByLabelText("Traces"));
  expect(summary).toHaveTextContent(/\b512\b/);
});

it("keeps a successful save when the refresh after it fails", async () => {
  const { requests } = stub();
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  await user.click((await screen.findAllByRole("button", { name: "Edit" }))[0]);
  let dialog = await screen.findByRole("alertdialog", {
    name: "Device metrics",
  });
  await user.click(within(dialog).getByLabelText("Collect metrics"));
  server.use(
    http.get("*/api/v1/telemetry", () =>
      HttpResponse.json(
        { error: { code: "internal_error", params: {} } },
        { status: 500 },
      ),
    ),
  );
  await user.click(within(dialog).getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
  );
  dialog = await editDestination(user);
  const name = within(dialog).getByLabelText("Name");
  await user.clear(name);
  await user.type(name, "Recorder");
  await user.click(within(dialog).getByRole("button", { name: "Save" }));
  await waitFor(() => expect(requests).toHaveLength(2));
  expect(requests[1].host_metrics.enabled).toBe(true);
});

it.each([false, true])(
  "gates Power selection and saved content on platform capability (%s)",
  async (supported) => {
    const view = fixture();
    view.power_available = supported;
    view.settings.host_metrics.enabled = true;
    view.settings.host_metrics.scrapers = supported ? ["cpu"] : ["cpu", "power"];
    if (!supported) view.settings.destinations.forEach((destination) => { destination.signals = ["metrics"]; });
    const { requests } = stub(view);
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    await user.click(
      (await screen.findAllByRole("button", { name: "Edit" }))[0],
    );
    const dialog = await screen.findByRole("alertdialog");
    const power = within(dialog).getByRole("checkbox", { name: "Power" });
    expect(power).not.toBeChecked();
    if (supported) {
      expect(power).toBeEnabled();
      await user.click(power);
    } else {
      expect(power).toBeDisabled();
      expect(power).toHaveAccessibleDescription();
    }
    const interval = within(dialog).getByLabelText(
      "Collection interval (seconds)",
    );
    await user.clear(interval);
    await user.type(interval, "31");
    await user.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].host_metrics.scrapers.includes("power")).toBe(supported);
  },
);

it("blocks saving power when no destination receives logs", async () => {
  const view = fixture();
  view.settings.host_metrics.enabled = true;
  view.settings.destinations.forEach((destination) => {
    destination.signals = ["metrics"];
  });
  const { requests } = stub(view);
  const user = userEvent.setup();
  renderWithRouter(<TelemetryPanel />);
  await user.click((await screen.findAllByRole("button", { name: "Edit" }))[0]);
  const dialog = await screen.findByRole("alertdialog");
  await user.click(within(dialog).getByRole("checkbox", { name: "Power" }));
  expect(within(dialog).getByRole("button", { name: "Save" })).toBeDisabled();
  expect(
    within(dialog).getByRole("button", { name: "Save" }),
  ).toHaveAccessibleDescription();
  expect(requests).toHaveLength(0);
});


it.each([
  [true, true, true, false, true],
  [true, true, true, true, false],
  [true, true, true, null, false],
  [false, true, true, false, true],
  [true, false, true, false, false],
  [true, true, false, false, false],
] as const)(
  "shows power warnings for unavailable or unreadable power records (%s, %s, %s, %s)",
  async (supported, enabled, selected, readable, warns) => {
    const view = fixture();
    view.power_available = supported;
    view.settings.host_metrics.enabled = enabled;
    view.settings.host_metrics.scrapers = selected ? ["cpu", "power"] : ["cpu"];
    view.status.journald_readable = readable;
    stub(view);
    renderWithRouter(<TelemetryPanel />);
    await screen.findAllByRole("button", { name: "Edit" });
    const section = screen
      .getByRole("heading", { name: "Device metrics" })
      .closest("section")!;
    if (warns) expect(within(section).getByRole("status")).toBeVisible();
    else expect(within(section).queryByRole("status")).not.toBeInTheDocument();
  },
);

it.each([
  ["edit", false],
  ["reapply", false],
  ["edit", true],
] as const)(
  "blocks saving when no available host items remain (%s, %s)",
  async (entry, supported) => {
    const view = fixture();
    view.power_available = supported;
    view.settings.host_metrics.enabled = true;
    view.settings.host_metrics.scrapers = supported ? ["cpu"] : ["power"];
    view.status.applied = false;
    const { requests } = stub(view);
    const user = userEvent.setup();
    renderWithRouter(<TelemetryPanel />);
    await screen.findAllByRole("button", { name: "Edit" });
    if (!supported) {
      const section = screen
        .getByRole("heading", { name: "Device metrics" })
        .closest("section")!;
      expect(within(section).getByRole("status")).toBeVisible();
    }
    if (entry === "reapply")
      await user.click(screen.getByRole("button", { name: "Apply again" }));
    else await user.click(screen.getAllByRole("button", { name: "Edit" })[0]);
    const dialog = await screen.findByRole("alertdialog");
    if (supported)
      await user.click(within(dialog).getByRole("checkbox", { name: "CPU" }));
    else {
      expect(within(dialog).getByRole("status")).toBeVisible();
      expect(
        within(dialog).getByRole("checkbox", { name: "Power" }),
      ).not.toBeChecked();
    }
    const interval = within(dialog).getByLabelText(
      "Collection interval (seconds)",
    );
    await user.clear(interval);
    await user.type(interval, "31");
    const save = within(dialog).getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    expect(save).toHaveAccessibleDescription();
    await user.click(save);
    expect(requests).toHaveLength(0);
    await user.click(within(dialog).getByRole("checkbox", { name: "CPU" }));
    await user.click(save);
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0].host_metrics.scrapers).toEqual(["cpu"]);
  },
);
