import i18n from "@/i18n";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { getGetPublicCatalogApiV1CatalogPublicGetMockHandler } from "@/api/generated/catalog/catalog.msw";
import { getListAppsApiV1AppsGetMockHandler } from "@/api/generated/apps/apps.msw";
import { getGetStatusApiV1SystemStatusGetMockHandler } from "@/api/generated/system/system.msw";
import { getListSecretsApiV1SecretsGetMockHandler } from "@/api/generated/secrets/secrets.msw";
import type { PublicCatalogResponse } from "@/api/generated/models";
import { AddAppPanel } from "@/components/AddAppPanel";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";
import { systemStatus } from "@/test/systemStatusFixture";

const CATALOG: PublicCatalogResponse = {
  site_url: null,
  generated_at: "2026-11-09T00:00:00Z",
  fetched_at: 1_700_000_000,
  stale: false,
  reason: null,
  apps: [
    {
      public: { app_id: "019a3f2c-0000-7000-8000-000000000001", namespace: "palmimo", official: true },
      translations: {}, tags: [], thumbnail: null,
      public_page_url: "https://catalog.example/apps/019a3f2c-0000-7000-8000-000000000001",
      name: "palmimo-teleop",
      description: "Drive the robot from a browser.",
      devices: ["camera"],
      env: [
        { name: "WIFI_PASSWORD", required: true, description: "Wi-Fi password for the base station", help_url: null },
        { name: "LOG_LEVEL", required: false, description: "Verbosity", help_url: null },
      ],
      source: {
        type: "git",
        official: true,
        url: "https://github.com/Jizai-inc/palmimo-devkit",
        subdir: "examples/teleop",
        manifest: "palmimo.realtime.toml",
        ref_kind: "tag",
        ref: "v1.0.0",
        commit: "a".repeat(40),
      },
    },
  ],
};

const JOB_RESPONSE = {
  job: { id: "job-1", app_id: "palmimo.teleop", kind: "install", state: "running", step: "fetch", error: null, started_at: 1, finished_at: null, dropped_bindings: [], dropped_params: [], lock_generated: false },
};

async function openInstallDialog(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: "Install" }));
}

function installDialog() {
  return within(screen.getByRole("alertdialog"));
}

beforeEach(() => server.use(
  getListAppsApiV1AppsGetMockHandler({ apps: [], default_app: null, autostart_conflict: [] }),
  getGetStatusApiV1SystemStatusGetMockHandler(systemStatus()),
));

describe("AddAppPanel", () => {
  it("disables install while an app is running", async () => {
    server.use(
      getGetPublicCatalogApiV1CatalogPublicGetMockHandler(CATALOG),
      getListAppsApiV1AppsGetMockHandler({
        apps: [{ id: "palmimo.teleop", name: "teleop", status: "running", autostart: false, broken_reason: null, credential_rejected: false, installed_at: 1, last_job: null, latest_commit: null, update_available: false, source: { type: "git", official: false, url: "https://github.com/x/y", subdir: null, manifest: null, ref_kind: "tag", ref: "v1", commit: "abc" } }],
      }),
    );
    renderWithProviders(<AddAppPanel />);

    expect((await screen.findByRole("button", { name: "Install" })).closest("button")).toBeDisabled();
    expect(screen.getByText("Stop the running app before installing another app.")).toBeInTheDocument();
  });

  it("hides the tab bar when only one source is offered", async () => {
    server.use(getGetPublicCatalogApiV1CatalogPublicGetMockHandler(CATALOG));
    renderWithProviders(<AddAppPanel tabs={["catalog"]} />);

    await screen.findByText("palmimo-teleop");
    expect(screen.queryByRole("button", { name: "Official catalog" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "GitHub URL" })).not.toBeInTheDocument();
  });

  it("shows a catalog card's required and optional env badges", async () => {
    server.use(getGetPublicCatalogApiV1CatalogPublicGetMockHandler(CATALOG));
    renderWithProviders(<AddAppPanel />);

    await screen.findByText("palmimo-teleop");
    expect(screen.getByText("WIFI_PASSWORD")).toBeInTheDocument();
    expect(screen.getByText("Required")).toBeInTheDocument();
    expect(screen.getByText("LOG_LEVEL")).toBeInTheDocument();
    expect(screen.getByText("Optional")).toBeInTheDocument();
  });

  it("shows a human-readable label for a catalog app's declared device instead of its raw id", async () => {
    server.use(getGetPublicCatalogApiV1CatalogPublicGetMockHandler(CATALOG));
    renderWithProviders(<AddAppPanel />);

    expect(await screen.findByText("Camera")).toBeInTheDocument();
    expect(screen.queryByText("camera")).not.toBeInTheDocument();
  });

  it("confirms then installs the catalog UUID and displayed commit and reports the local ID", async () => {
    const user = userEvent.setup();
    const onInstalled = vi.fn();
    let installedBody: unknown;
    server.use(
      getGetPublicCatalogApiV1CatalogPublicGetMockHandler(CATALOG),
      http.post("*/api/v1/apps/install-public", async ({ request }) => {
        installedBody = await request.json();
        return HttpResponse.json(JOB_RESPONSE, { status: 202 });
      }),
      http.get("*/api/v1/apps/jobs/job-1", () => HttpResponse.json({ ...JOB_RESPONSE.job, state: "done", finished_at: 2 })),
    );
    renderWithProviders(<AddAppPanel onInstalled={onInstalled} />);
    await screen.findByRole("heading", { name: CATALOG.apps[0].name });
    await openInstallDialog(user);
    await user.click(installDialog().getByRole("button", { name: i18n.t("appAdd.installButton") }));
    await waitFor(() => expect(installedBody).toEqual({ public_app_id: CATALOG.apps[0].public.app_id, commit: CATALOG.apps[0].source.commit }));
    await waitFor(() => expect(onInstalled).toHaveBeenCalledWith("palmimo.teleop"));
  });

  describe.each([
    { free: 4_000_000_000, message: "4 GB of storage is free." },
    { free: 2_200_000_000, message: "Only 2.2 GB of storage is free. Large apps can need several GB, so this one may not fit." },
  ])("with $free bytes free", ({ free, message }) => {
    beforeEach(() => server.use(getGetStatusApiV1SystemStatusGetMockHandler(systemStatus({ disk_free_bytes: free }))));

    it("reports storage and still allows installing from the catalog", async () => {
      const user = userEvent.setup();
      server.use(getGetPublicCatalogApiV1CatalogPublicGetMockHandler(CATALOG));
      renderWithProviders(<AddAppPanel />);
      await screen.findByRole("heading", { name: CATALOG.apps[0].name });
      await openInstallDialog(user);

      expect(await installDialog().findByText(message)).toBeInTheDocument();
      expect(installDialog().getByRole("button", { name: "Install" })).toBeEnabled();
    });

    it("reports storage and still allows installing from GitHub", async () => {
      const user = userEvent.setup();
      server.use(
        getListSecretsApiV1SecretsGetMockHandler({ secrets: [] }),
        http.post("*/api/v1/apps/preview", () =>
          HttpResponse.json({ name: "my-app", namespace: "alice", suggested_name: "app", suggested_id: "alice.app", description: "d", devices: [], env: [] }),
        ),
      );
      renderWithProviders(<AddAppPanel tabs={["github"]} />);
      await user.type(screen.getByLabelText("Repository URL"), "https://github.com/alice/app");
      await user.type(screen.getByLabelText("Branch or tag"), "main");
      await openInstallDialog(user);

      expect(await installDialog().findByText(message)).toBeInTheDocument();
      await waitFor(() => expect(installDialog().getByRole("button", { name: "Install" })).toBeEnabled());
    });
  });

  it("does not install when the public catalog confirmation is cancelled", async () => {
    const user = userEvent.setup();
    const install = vi.fn();
    server.use(getGetPublicCatalogApiV1CatalogPublicGetMockHandler(CATALOG), http.post("*/api/v1/apps/install-public", () => { install(); return HttpResponse.json(JOB_RESPONSE, { status: 202 }); }));
    renderWithProviders(<AddAppPanel />);
    await screen.findByRole("heading", { name: CATALOG.apps[0].name });
    await openInstallDialog(user);
    await user.click(installDialog().getByRole("button", { name: i18n.t("common.cancel") }));
    expect(install).not.toHaveBeenCalled();
  });

  it("shows the namespace as read-only and sends an edited device name part on install", async () => {
    const user = userEvent.setup();
    let installedName: string | undefined;
    server.use(
      getListSecretsApiV1SecretsGetMockHandler({ secrets: [] }),
      http.post("*/api/v1/apps/preview", () =>
        HttpResponse.json({ name: "my-app", namespace: "alice", suggested_name: "app", suggested_id: "alice.app", description: "A private app.", devices: [], env: [] }),
      ),
      http.post("*/api/v1/apps/install", async ({ request }) => {
        installedName = ((await request.json()) as { name?: string }).name;
        return HttpResponse.json(JOB_RESPONSE, { status: 202 });
      }),
    );
    renderWithProviders(<AddAppPanel />);

    await user.click(screen.getByRole("button", { name: "GitHub URL" }));
    await user.type(screen.getByLabelText("Repository URL"), "https://github.com/alice/app");
    await user.type(screen.getByLabelText("Branch or tag"), "main");
    await openInstallDialog(user);

    expect(await screen.findByText("alice.")).toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "alice." })).not.toBeInTheDocument();

    const nameInput = installDialog().getByLabelText("ID");
    await user.clear(nameInput);
    await user.type(nameInput, "my-fork");
    await user.click(installDialog().getByRole("button", { name: "Install" }));

    await waitFor(() => expect(installedName).toBe("my-fork"));
  });

  it("re-runs preview and shows a new suggested name when install returns app_exists", async () => {
    const user = userEvent.setup();
    let previewCount = 0;
    server.use(
      getListSecretsApiV1SecretsGetMockHandler({ secrets: [] }),
      http.post("*/api/v1/apps/preview", () => {
        previewCount += 1;
        const suggestedName = previewCount === 1 ? "app" : "app-2";
        return HttpResponse.json({ name: "my-app", namespace: "alice", suggested_name: suggestedName, suggested_id: `alice.${suggestedName}`, description: "d", devices: [], env: [] });
      }),
      http.post("*/api/v1/apps/install", () =>
        HttpResponse.json({ error: { code: "app_exists", params: {} } }, { status: 409 }),
      ),
    );
    renderWithProviders(<AddAppPanel />);

    await user.click(screen.getByRole("button", { name: "GitHub URL" }));
    await user.type(screen.getByLabelText("Repository URL"), "https://github.com/alice/app");
    await user.type(screen.getByLabelText("Branch or tag"), "main");
    await openInstallDialog(user);
    await waitFor(() => expect(installDialog().getByLabelText("ID")).toHaveValue("app"));

    await user.click(installDialog().getByRole("button", { name: "Install" }));

    await waitFor(() => expect(installDialog().getByLabelText("ID")).toHaveValue("app-2"));
    expect(previewCount).toBe(2);
  });

  it("shows the GitHub preview card once a preview succeeds, then allows install", async () => {
    const user = userEvent.setup();
    server.use(
      http.post("*/api/v1/apps/preview", () =>
        HttpResponse.json({ name: "my-app", namespace: "alice", suggested_name: "private-app", suggested_id: "alice.private-app", description: "A private app.", devices: [], env: [{ name: "TOKEN", required: true, description: "API token", help_url: null }] }),
      ),
      getListSecretsApiV1SecretsGetMockHandler({ secrets: [] }),
    );
    renderWithProviders(<AddAppPanel />);

    await user.click(screen.getByRole("button", { name: "GitHub URL" }));
    await user.type(screen.getByLabelText("Repository URL"), "https://github.com/org/private-app");
    await user.type(screen.getByLabelText("Branch or tag"), "main");
    await openInstallDialog(user);

    expect(await screen.findByText("my-app")).toBeInTheDocument();
    expect(screen.getByText("TOKEN")).toBeInTheDocument();
    expect(installDialog().getByRole("button", { name: "Install" })).toBeInTheDocument();
  });

  it("closes the confirmation dialog when its source changes", async () => {
    const user = userEvent.setup();
    server.use(
      http.post("*/api/v1/apps/preview", () =>
        HttpResponse.json({ name: "alice-app", namespace: "alice", suggested_name: "alice-app", suggested_id: "alice.alice-app", description: "d", devices: [], env: [] }),
      ),
      getListSecretsApiV1SecretsGetMockHandler({ secrets: [] }),
    );
    renderWithProviders(<AddAppPanel />);

    await user.click(screen.getByRole("button", { name: "GitHub URL" }));
    const url = screen.getByLabelText("Repository URL");
    await user.type(url, "https://github.com/alice/app");
    await user.type(screen.getByLabelText("Branch or tag"), "main");
    await openInstallDialog(user);
    await installDialog().findByRole("button", { name: "Install" });

    await user.clear(url);
    await user.type(url, "https://github.com/bob/other");

    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("does not restore a pending GitHub preview after its source changes", async () => {
    const user = userEvent.setup();
    let respond: ((response: Response) => void) | undefined;
    server.use(
      http.post(
        "*/api/v1/apps/preview",
        () =>
          new Promise((resolve) => {
            respond = resolve;
          }),
      ),
      getListSecretsApiV1SecretsGetMockHandler({ secrets: [] }),
    );
    renderWithProviders(<AddAppPanel />);

    await user.click(screen.getByRole("button", { name: "GitHub URL" }));
    const url = screen.getByLabelText("Repository URL");
    await user.type(url, "https://github.com/alice/app");
    await user.type(screen.getByLabelText("Branch or tag"), "main");
    await openInstallDialog(user);
    await waitFor(() => expect(respond).toBeDefined());

    await user.clear(url);
    await user.type(url, "https://github.com/bob/other");
    respond?.(HttpResponse.json({ name: "alice-app", namespace: "alice", suggested_name: "alice-app", suggested_id: "alice.alice-app", description: "d", devices: [], env: [] }));

    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument());
  });

  it("sends the chosen manifest file with a zip preview and install", async () => {
    const user = userEvent.setup();
    const manifests: (FormDataEntryValue | null)[] = [];
    server.use(
      http.post("*/api/v1/apps/preview", async ({ request }) => {
        manifests.push((await request.formData()).get("manifest"));
        return HttpResponse.json({ name: "my-realtime", namespace: "zip", suggested_name: "my-realtime", suggested_id: "zip.my-realtime", description: "d", devices: [], env: [] });
      }),
      http.post("*/api/v1/apps/install", async ({ request }) => {
        manifests.push((await request.formData()).get("manifest"));
        return HttpResponse.json({ job: { id: "job-1", app_id: null, kind: "install", state: "running", step: "fetch", error: null, started_at: 1, finished_at: null, dropped_bindings: [], dropped_params: [], lock_generated: false } }, { status: 202 });
      }),
      getListSecretsApiV1SecretsGetMockHandler({ secrets: [] }),
    );
    renderWithProviders(<AddAppPanel />);

    await user.click(screen.getByRole("button", { name: "Zip" }));
    await user.upload(screen.getByLabelText("Choose file"), new File(["z"], "app.zip", { type: "application/zip" }));
    await user.type(screen.getByLabelText("Manifest file (optional)"), "palmimo.realtime.toml");
    await openInstallDialog(user);
    await user.click((await installDialog().findByRole("button", { name: "Install" })));

    await waitFor(() => expect(manifests).toEqual(["palmimo.realtime.toml", "palmimo.realtime.toml"]));
  });

  it("only renders an env help_url as a link when its scheme is http(s)", async () => {
    server.use(
      getGetPublicCatalogApiV1CatalogPublicGetMockHandler({
        ...CATALOG,
        apps: [
          {
            ...CATALOG.apps[0],
            env: [
              { name: "WIFI_PASSWORD", required: true, description: "Wi-Fi password", help_url: "javascript:alert(1)" },
              { name: "LOG_LEVEL", required: false, description: "Verbosity", help_url: "https://example.com/docs" },
            ],
          },
        ],
      }),
    );
    renderWithProviders(<AddAppPanel />);

    await screen.findByText("palmimo-teleop");
    expect(screen.getAllByRole("link", { name: "Learn more" })).toHaveLength(1);
    expect(screen.queryByRole("link", { name: "Learn more" })?.getAttribute("href")).toBe("https://example.com/docs");
  });

  it("shows the offline-specific stale-catalog message distinct from the generic one", async () => {
    server.use(getGetPublicCatalogApiV1CatalogPublicGetMockHandler({ ...CATALOG, stale: true, reason: "offline" }));
    renderWithProviders(<AddAppPanel />);

    expect(await screen.findByText(/this device appears to be offline/)).toBeInTheDocument();
    expect(screen.queryByText("Showing the last known catalog — could not refresh it just now.")).not.toBeInTheDocument();
  });

  it("marks a required preview env var with no matching secret as not yet registered", async () => {
    const user = userEvent.setup();
    server.use(
      http.post("*/api/v1/apps/preview", () =>
        HttpResponse.json({
          name: "my-app",
          namespace: "alice",
          suggested_name: "my-app",
          suggested_id: "alice.my-app",
          description: "A private app.",
          devices: [],
          env: [
            { name: "TOKEN", required: true, description: "API token", help_url: null },
            { name: "WIFI_PASSWORD", required: true, description: "Wi-Fi password", help_url: null },
          ],
        }),
      ),
      getListSecretsApiV1SecretsGetMockHandler({ secrets: [{ name: "WIFI_PASSWORD", updated_at: 1, used_by: [] }] }),
    );
    renderWithProviders(<AddAppPanel />);

    await user.click(screen.getByRole("button", { name: "GitHub URL" }));
    await user.type(screen.getByLabelText("Repository URL"), "https://github.com/org/private-app");
    await user.type(screen.getByLabelText("Branch or tag"), "main");
    await openInstallDialog(user);

    await screen.findByText("TOKEN");
    const tokenRow = screen.getByText("TOKEN").closest("li");
    const wifiRow = screen.getByText("WIFI_PASSWORD").closest("li");
    expect(tokenRow && within(tokenRow).getByText("Not yet registered")).toBeInTheDocument();
    expect(wifiRow && within(wifiRow).queryByText("Not yet registered")).not.toBeInTheDocument();
  });

  it("disables Install and shows a hint when the device name part is invalid", async () => {
    const user = userEvent.setup();
    server.use(
      http.post("*/api/v1/apps/preview", () =>
        HttpResponse.json({ name: "my-app", namespace: "alice", suggested_name: "app", suggested_id: "alice.app", description: "d", devices: [], env: [] }),
      ),
      getListSecretsApiV1SecretsGetMockHandler({ secrets: [] }),
    );
    renderWithProviders(<AddAppPanel />);

    await user.click(screen.getByRole("button", { name: "GitHub URL" }));
    await user.type(screen.getByLabelText("Repository URL"), "https://github.com/alice/app");
    await user.type(screen.getByLabelText("Branch or tag"), "main");
    await openInstallDialog(user);
    const nameInput = await installDialog().findByLabelText("ID");

    await user.clear(nameInput);
    await user.type(nameInput, "Not Valid!");

    expect(installDialog().getByRole("button", { name: "Install" })).toBeDisabled();
    expect(screen.getByText(/lowercase letter/)).toBeInTheDocument();
  });
});


it("localizes catalog cards and confirmation while retaining untranslated fields", async () => {
  const user = userEvent.setup();
  const translations = { ja: { description: "Localized summary", "env.WIFI_PASSWORD": "Localized key" } };
  server.use(
    getGetPublicCatalogApiV1CatalogPublicGetMockHandler({ ...CATALOG, apps: CATALOG.apps.map((app) => ({ ...app, translations })) }),
  );
  renderWithProviders(<AddAppPanel />);
  await screen.findByText("Drive the robot from a browser.");
  try {
    await act(() => i18n.changeLanguage("ja"));
    expect(screen.getByText("Localized summary")).toBeInTheDocument();
    expect(screen.getByText("Localized key")).toBeInTheDocument();
    expect(screen.getByText("Verbosity")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: i18n.t("appAdd.installButton") }));
    expect(await installDialog().findByText("Localized summary")).toBeInTheDocument();
    expect(installDialog().getByText("Localized key")).toBeInTheDocument();
    await act(() => i18n.changeLanguage("en"));
    expect(installDialog().getByText("Drive the robot from a browser.")).toBeInTheDocument();
    expect(installDialog().getByText("Wi-Fi password for the base station")).toBeInTheDocument();
  } finally {
    await act(() => i18n.changeLanguage("en"));
  }
});
