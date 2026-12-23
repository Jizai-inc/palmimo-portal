import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { DisplayAssetPreviewResponse, StandardAssetInfo } from "@/api/generated/models";
import { DisplayAssetsPanel } from "@/components/DisplayAssetsPanel";
import i18n from "@/i18n";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

const asset: StandardAssetInfo = {
  name: "happy", description: "Catalog description", translations: {}, overridden: false,
  kind: "vector", default_kind: "vector", bytes: 4096, default_bytes: 4096,
  params: ["eye_color"], default_params: ["eye_color"],
};
const preview: DisplayAssetPreviewResponse = {
  token: "preview-token", kind: "gif", bytes: 8192, crc32: "12345678",
  warnings: [{ code: "approximation", message: "Fixture conversion warning" }], params_lost: ["eye_color"],
  capacity: { ok: true, short_by: 0, apps_no_longer_fit: [] },
};
const text = (key: string) => i18n.t(key);
const file = () => new File(["source"], "face.gif", { type: "image/gif" });

afterEach(() => localStorage.removeItem("palmimo.session"));

function stubList(rows = [asset], orphans: string[] = []) {
  server.use(http.get("*/api/v1/display-assets/standard", () => HttpResponse.json({ standard: rows, orphan_overrides: orphans })));
}

const happy = text("settings.display.names.happy");
const faceButton = (key: "replaceFace" | "changeFace") => ({ name: i18n.t(`settings.display.${key}`, { name: happy }) });

async function chooseFile(user: ReturnType<typeof userEvent.setup>, source = file()) {
  await user.click(await screen.findByRole("button", faceButton("replaceFace")));
  const dialog = await screen.findByRole("alertdialog");
  await user.upload(within(dialog).getByLabelText(new RegExp(text("settings.display.chooseFile"))), source);
  return dialog;
}

async function upload(user: ReturnType<typeof userEvent.setup>) {
  const dialog = await chooseFile(user);
  await within(dialog).findByRole("button", { name: text("settings.display.save") });
  return dialog;
}

describe("DisplayAssetsPanel", () => {
  it("shows preview warnings, lost slots and capacity blockers before saving", async () => {
    stubList();
    let saves = 0;
    server.use(
      http.post("*/api/v1/display-assets/standard/happy/preview", () => HttpResponse.json({
        ...preview, capacity: { ok: false, short_by: 4096, apps_no_longer_fit: ["zip.large"] },
      })),
      http.put("*/api/v1/display-assets/standard/happy", () => { saves++; return HttpResponse.json({}); }),
    );
    renderWithProviders(<DisplayAssetsPanel />);
    const dialog = await upload(userEvent.setup());

    expect(within(dialog).getByText(preview.warnings[0].message)).toBeVisible();
    expect(within(dialog).getByText("eye_color")).toBeVisible();
    expect(within(dialog).getByText("zip.large")).toBeVisible();
    expect(within(dialog).getByText(i18n.t("settings.display.capacityExceeded", { size: "4.1 KB" }))).toBeVisible();
    expect(within(dialog).getByRole("button", { name: text("settings.display.save") })).toBeDisabled();
    expect(saves).toBe(0);
  });

  it("saves only after confirmation, refetches the list and shows a busy sync result", async () => {
    let lists = 0;
    let saved: unknown;
    server.use(
      http.get("*/api/v1/display-assets/standard", () => {
        lists++;
        return HttpResponse.json({ standard: [{ ...asset, overridden: lists > 1 }], orphan_overrides: [] });
      }),
      http.post("*/api/v1/display-assets/standard/happy/preview", () => HttpResponse.json(preview)),
      http.put("*/api/v1/display-assets/standard/happy", async ({ request }) => {
        saved = await request.json();
        return HttpResponse.json({ sync: { result: "busy", put: [], deleted: [], reason: "occupied" } });
      }),
    );
    renderWithProviders(<DisplayAssetsPanel />);
    const user = userEvent.setup();
    const dialog = await upload(user);
    expect(saved).toBeUndefined();
    await user.click(within(dialog).getByRole("button", { name: text("settings.display.save") }));

    await waitFor(() => expect(saved).toEqual({ token: preview.token }));
    expect(await screen.findByText(text("settings.display.syncBusy"))).toBeVisible();
    expect(await screen.findByText(text("settings.display.overridden"))).toBeVisible();
    expect(lists).toBeGreaterThan(1);
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it.each(["happy", "retired"])("resets %s and refetches while orphan rows offer deletion only", async (name) => {
    let lists = 0;
    let deleted = false;
    server.use(
      http.get("*/api/v1/display-assets/standard", () => {
        lists++;
        return HttpResponse.json({ standard: [{ ...asset, overridden: !deleted }], orphan_overrides: deleted ? [] : ["retired"] });
      }),
      http.delete(`*/api/v1/display-assets/standard/${name}`, () => {
        deleted = true;
        return HttpResponse.json({ sync: { result: "synced", put: [], deleted: [], reason: null } });
      }),
    );
    renderWithProviders(<DisplayAssetsPanel />);
    const orphan = (await screen.findByText("retired")).closest("li")!;
    expect(within(orphan).getAllByRole("button")).toHaveLength(1);
    expect(orphan.querySelector('input[type="file"]')).toBeNull();
    const user = userEvent.setup();
    const confirm = text(name === "retired" ? "settings.display.deleteOrphan" : "settings.display.reset");
    await user.click(name === "retired" ? within(orphan).getByRole("button") : screen.getByRole("button", faceButton("changeFace")));
    const dialog = await screen.findByRole("alertdialog");
    if (name === "happy") {
      await user.click(within(dialog).getByRole("button", { name: confirm }));
      expect(within(dialog).getByText(text("settings.display.resetDescription"))).toBeVisible();
    }
    expect(deleted).toBe(false);
    await user.click(within(dialog).getByRole("button", { name: confirm }));
    await waitFor(() => expect(deleted).toBe(true));
    await waitFor(() => expect(lists).toBeGreaterThan(1));
  });

  it("discards a cancelled preview without saving", async () => {
    stubList();
    let saves = 0;
    server.use(
      http.post("*/api/v1/display-assets/standard/happy/preview", () => HttpResponse.json(preview)),
      http.put("*/api/v1/display-assets/standard/happy", () => { saves++; return HttpResponse.json({}); }),
    );
    renderWithProviders(<DisplayAssetsPanel />);
    const user = userEvent.setup();
    const dialog = await upload(user);
    await user.click(within(dialog).getByRole("button", { name: text("common.cancel") }));

    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(saves).toBe(0);
  });

  it("returns to choosing a file when the preview expired and accepts the same file again", async () => {
    stubList();
    let previews = 0;
    server.use(
      http.post("*/api/v1/display-assets/standard/happy/preview", () => { previews++; return HttpResponse.json(preview); }),
      http.put("*/api/v1/display-assets/standard/happy", () => HttpResponse.json({ error: { code: "display_asset_preview_expired", params: {} } }, { status: 409 })),
    );
    renderWithProviders(<DisplayAssetsPanel />);
    const user = userEvent.setup();
    const dialog = await upload(user);
    await user.click(within(dialog).getByRole("button", { name: text("settings.display.save") }));
    expect(await within(dialog).findByRole("alert")).toBeVisible();
    expect(within(dialog).queryByRole("button", { name: text("settings.display.save") })).not.toBeInTheDocument();
    await user.upload(within(dialog).getByLabelText(new RegExp(text("settings.display.chooseFile"))), file());
    expect(await within(dialog).findByRole("button", { name: text("settings.display.save") })).toBeVisible();
    expect(previews).toBe(2);
  });

  it("keeps save disabled until the in-flight request finishes", async () => {
    stubList();
    let release!: () => void;
    server.use(
      http.post("*/api/v1/display-assets/standard/happy/preview", () => HttpResponse.json(preview)),
      http.put("*/api/v1/display-assets/standard/happy", async () => {
        await new Promise<void>((resolve) => { release = resolve; });
        return HttpResponse.json({ sync: { result: "synced", put: [], deleted: [], reason: null } });
      }),
    );
    renderWithProviders(<DisplayAssetsPanel />);
    const user = userEvent.setup();
    const dialog = await upload(user);
    await user.click(within(dialog).getByRole("button", { name: text("settings.display.save") }));
    try {
      expect(within(dialog).getByRole("button", { name: text("settings.display.saving") })).toBeDisabled();
      expect(within(dialog).getByRole("button", { name: text("common.cancel") })).toBeDisabled();
    } finally {
      await waitFor(() => expect(release).toBeDefined());
      release();
    }
    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument());
  });
});

it("warns for image replacements even when the standard asset has no slots", async () => {
  stubList([{ ...asset, params: [], default_params: [] }]);
  server.use(http.post("*/api/v1/display-assets/standard/happy/preview", () => HttpResponse.json({ ...preview, params_lost: [] })));
  renderWithProviders(<DisplayAssetsPanel />);
  const dialog = await upload(userEvent.setup());
  expect(within(dialog).getByText(text("settings.display.rasterWarning"))).toBeVisible();
});

it("keeps the file picker open with diagnostics when conversion fails", async () => {
  stubList();
  server.use(http.post("*/api/v1/display-assets/standard/happy/preview", () => HttpResponse.json({
    error: { code: "display_asset_invalid", params: { errors: [{ code: "invalid", message: "Fixture layer error", path: "$.layers[0]" }] } },
  }, { status: 422 })));
  renderWithProviders(<DisplayAssetsPanel />);
  const user = userEvent.setup();
  const dialog = await chooseFile(user);
  expect(await within(dialog).findByText(/Fixture layer error/)).toBeVisible();
  expect(within(dialog).getByLabelText(new RegExp(text("settings.display.chooseFile")))).toBeEnabled();
  expect(within(dialog).queryByRole("button", { name: text("settings.display.save") })).not.toBeInTheDocument();
});

it("uses catalog translations and preserves unknown asset names", async () => {
  await i18n.changeLanguage("ja-JP");
  try {
    stubList([{ ...asset, name: "new-expression", translations: { ja: { description: "Translated fixture description" } } }]);
    renderWithProviders(<DisplayAssetsPanel />);
    expect(await screen.findByRole("heading", { name: "new-expression" })).toBeVisible();
    expect(screen.getByText("Translated fixture description")).toBeVisible();
    expect(screen.queryByText(asset.description!)).not.toBeInTheDocument();
  } finally {
    await i18n.changeLanguage("en");
  }
});

it("retains the loaded list with an error when the post-save refetch is busy", async () => {
  let lists = 0;
  server.use(
    http.get("*/api/v1/display-assets/standard", () => {
      lists++;
      return lists === 1
        ? HttpResponse.json({ standard: [asset], orphan_overrides: ["retired"] })
        : HttpResponse.json({ error: { code: "app_busy", params: {} } }, { status: 409 });
    }),
    http.post("*/api/v1/display-assets/standard/happy/preview", () => HttpResponse.json(preview)),
    http.put("*/api/v1/display-assets/standard/happy", () => HttpResponse.json({ sync: { result: "busy", put: [], deleted: [], reason: "occupied" } })),
  );
  renderWithProviders(<DisplayAssetsPanel />);
  const user = userEvent.setup();
  const dialog = await upload(user);
  await user.click(within(dialog).getByRole("button", { name: text("settings.display.save") }));

  expect(await screen.findByText(text("settings.display.syncBusy"))).toBeVisible();
  expect(await screen.findByRole("alert")).toBeVisible();
  expect(lists).toBe(2);
  expect(screen.getByRole("heading", { name: text("settings.display.names.happy") })).toBeVisible();
  expect(screen.getByRole("button", faceButton("replaceFace"))).toBeVisible();
  expect(screen.getByText("retired")).toBeVisible();
});

it("reloads the visual source after a replacement is saved", async () => {
  localStorage.setItem("palmimo.session", "preview-session");
  const user = userEvent.setup();
  stubList();
  const sources: string[] = [];
  server.use(
    http.get("*/api/v1/display-assets/standard/happy/source", ({ request }) => {
      if (request.headers.get("X-Palmimo-Session") !== "preview-session") {
        return new HttpResponse(null, { status: 401 });
      }
      sources.push(new URL(request.url).searchParams.get("v") ?? "");
      return new HttpResponse(null, { status: 404 });
    }),
    http.post("*/api/v1/display-assets/standard/happy/preview", ({ request }) =>
      previewWriteError(request) ?? HttpResponse.json(preview)),
    http.put("*/api/v1/display-assets/standard/happy", ({ request }) =>
      previewWriteError(request) ?? HttpResponse.json({ sync: { result: "synced", put: [], deleted: [], reason: null } })),
  );
  renderWithProviders(<DisplayAssetsPanel />);
  await waitFor(() => expect(sources).toEqual(["0"]));
  const dialog = await upload(user);
  await user.click(within(dialog).getByRole("button", { name: text("settings.display.save") }));
  await waitFor(() => expect(sources).toEqual(["0", "0", "1"]));
});

function previewWriteError(request: Request) {
  if (request.headers.get("X-Palmimo-Session") !== "preview-session") return new HttpResponse(null, { status: 401 });
  if (request.headers.get("X-Requested-With") !== "PalmimoPortal/2") return new HttpResponse(null, { status: 403 });
}

it("requests the variant selected by each standard asset row", async () => {
  localStorage.setItem("palmimo.session", "preview-session");
  stubList([asset, { ...asset, name: "sad", overridden: true }]);
  const requested: Record<string, string | null> = {};
  server.use(http.get("*/api/v1/display-assets/standard/:name/source", ({ request, params }) => {
    if (request.headers.get("X-Palmimo-Session") !== "preview-session") {
      return new HttpResponse(null, { status: 401 });
    }
    requested[String(params.name)] = new URL(request.url).searchParams.get("variant");
    return new HttpResponse(null, { status: 404 });
  }));
  renderWithProviders(<DisplayAssetsPanel />);
  await waitFor(() => expect(requested).toEqual({ happy: "default", sad: "override" }));
});

it("groups faces by when they are shown", async () => {
  stubList([asset, { ...asset, name: "maru" }, { ...asset, name: "system.idle" }, { ...asset, name: "new-expression" }]);
  renderWithProviders(<DisplayAssetsPanel />);
  await screen.findByRole("heading", { name: happy });
  const headings = screen.getAllByRole("heading").map((heading) => heading.textContent);
  expect(headings.slice(1)).toEqual([
    text("settings.display.groups.feelings.title"), happy, "new-expression",
    text("settings.display.groups.answers.title"), text("settings.display.names.maru"),
    text("settings.display.groups.system.title"), text("settings.display.names.systemIdle"),
  ]);
});

it("shows the chosen file next to the current face before saving", async () => {
  const createObjectURL = vi.fn(() => "blob:chosen");
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = createObjectURL;
    static revokeObjectURL = vi.fn();
  });
  try {
    stubList();
    server.use(
      http.get("*/api/v1/display-assets/standard/happy/source", () => new HttpResponse("current", { headers: { "Content-Type": "image/png" } })),
      http.post("*/api/v1/display-assets/standard/happy/preview", () => HttpResponse.json(preview)),
    );
    renderWithProviders(<DisplayAssetsPanel />);
    const dialog = await upload(userEvent.setup());
    expect(await within(dialog).findByRole("img", { name: text("settings.display.current") })).toBeInTheDocument();
    expect(await within(dialog).findByRole("img", { name: text("settings.display.new") })).toHaveAttribute("src", "blob:chosen");
  } finally {
    vi.unstubAllGlobals();
  }
});

it("rejects an oversized file without uploading it", async () => {
  stubList();
  renderWithProviders(<DisplayAssetsPanel />);
  const source = file();
  Object.defineProperty(source, "size", { value: 16 * 1024 * 1024 + 1 });
  const dialog = await chooseFile(userEvent.setup(), source);
  expect(await within(dialog).findByText(text("settings.display.fileTooLarge"))).toBeVisible();
});
