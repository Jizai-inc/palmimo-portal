import type { useFileTree } from "@pierre/trees/react";
import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { delay, http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  getGetAppApiV1AppsNameGetMockHandler,
  getGetAppApiV1AppsNameGetResponseMock,
  getGetAppDataContentApiV1AppsIdDataContentGetMockHandler,
  getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler,
  getGetAppDataUsageApiV1AppsIdDataUsageGetMockHandler,
} from "@/api/generated/apps/apps.msw";
import type { AppDataContentResponse, AppDataEntry } from "@/api/generated/models";
import { getGetPlatformApiV1PlatformGetMockHandler } from "@/api/generated/platform/platform.msw";
import { AppDataPage } from "@/components/AppDataPage";
import i18n from "@/i18n";
import { renderWithRouter } from "@/test/render";
import { server } from "@/test/server";

let tree: ReturnType<typeof useFileTree>["model"] | undefined;

vi.mock(import("@pierre/trees/react"), async (importOriginal) => ({
  ...await importOriginal(),
  FileTree: ({ model }) => {
    tree = model;
    return <div role="tree" />;
  },
}));

vi.mock(import("@pierre/diffs/react"), () => ({
  File: ({ file }) => <pre>{file.contents}</pre>,
}));

const ID = "palmimo.teleop";
const FILE: AppDataEntry = {
  name: "state.json", kind: "file", size: 20, modified_at: 1_700_000_000, readable: true, openable: true,
};
const FOLDER: AppDataEntry = { ...FILE, name: "profiles #1", kind: "dir" };
const TEXT = '{"mode":"ready"}';

function content(path: string, overrides: Partial<AppDataContentResponse> = {}): AppDataContentResponse {
  return { path, size: FILE.size, text: TEXT, binary: false, limited: false, ...overrides };
}

function listing(entries: AppDataEntry[], path = "") {
  return { available: true, entries, path, truncated: false };
}

async function select(path: string) {
  const item = await waitFor(() => {
    const item = tree?.getItem(path);
    expect(item).toBeTruthy();
    return item!;
  });
  act(() => item.select());
}

describe("AppDataPage", () => {
  beforeEach(() => {
    tree = undefined;
    server.use(
      getGetAppApiV1AppsNameGetMockHandler(getGetAppApiV1AppsNameGetResponseMock({ id: ID, name: "Teleop" })),
      getGetPlatformApiV1PlatformGetMockHandler({
        installed_at: null, installed_version: 14, latest: null, latest_error: null,
        ready: true, reason: null, required_version: 1, verify_diffs: [],
      }),
      getGetAppDataUsageApiV1AppsIdDataUsageGetMockHandler({
        available: true, bytes: 20, files: 1, truncated: false, unreadable_dirs: 0,
      }),
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([FILE])),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(content(FILE.name)),
    );
  });

  it.each([FILE.name, "literal\ufffd.json"])("puts %s in the tree and shows its content when selected", async (name) => {
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([{ ...FILE, name }])),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(content(name)),
    );
    renderWithRouter(<AppDataPage id={ID} />);

    await screen.findByRole("tree");
    await select(name);
    expect(await screen.findByText(/"mode":\s*"ready"/)).toBeInTheDocument();
  });

  it("requests a folder's entries when it is expanded", async () => {
    const requests: string[] = [];
    server.use(getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(({ request }) => {
      const path = new URL(request.url).searchParams.get("path") ?? "";
      requests.push(path);
      return listing(path ? [FILE] : [FOLDER], path);
    }));
    renderWithRouter(<AppDataPage id={ID} />);

    await screen.findByRole("tree");
    expect(requests).toEqual([""]);
    act(() => {
      const folder = tree?.getItem(`${FOLDER.name}/`);
      if (folder && "expand" in folder) folder.expand();
    });
    await waitFor(() => expect(tree?.getItem(`${FOLDER.name}/${FILE.name}`)).toBeTruthy());
    expect(requests).toEqual(["", FOLDER.name]);
  });

  it("displays an image preview for image content", async () => {
    const name = "camera #1.png";
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([{ ...FILE, name }])),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(content(name, {
        text: null, binary: true, image_type: "image/png",
      })),
    );
    renderWithRouter(<AppDataPage id={ID} />);

    await select(name);
    const preview = await screen.findByRole("img", { name });
    const url = new URL((preview as HTMLImageElement).src);
    expect(url.pathname).toBe(`/api/v1/apps/${ID}/data/image`);
    expect(url.searchParams.get("path")).toBe(name);
    expect(screen.getByRole("link", { name: "Download" })).toHaveAttribute("download");
  });

  it("shows why a file is unreadable without requesting content", async () => {
    const requestContent = vi.fn(() => content(FILE.name));
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([{ ...FILE, readable: false }])),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(requestContent),
    );
    renderWithRouter(<AppDataPage id={ID} />);

    await select(FILE.name);
    await screen.findByText(i18n.t("appData.unreadable"));
    expect(requestContent).not.toHaveBeenCalled();
  });

  it.each([
    { kind: "symlink", name: "state-link\ufffd", message: "symlinkNotShown" },
    { kind: "other", name: "state-pipe", message: "otherNotShown" },
    { kind: "file", name: "state\ufffd.json", message: "unopenable" },
  ] as const)("does not request the contents of a blocked $kind entry", async ({ kind, name, message }) => {
    const requestContent = vi.fn(() => content(name));
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([
        { ...FILE, kind, name, openable: false },
      ])),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(requestContent),
    );
    renderWithRouter(<AppDataPage id={ID} />);

    await select(name);
    await screen.findByText(i18n.t(`appData.${message}`));
    expect(requestContent).not.toHaveBeenCalled();
  });

  it("requests up to one MiB when continuing a limited preview", async () => {
    const user = userEvent.setup();
    const bytes: (string | null)[] = [];
    server.use(getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(({ request }) => {
      const limit = new URL(request.url).searchParams.get("bytes");
      bytes.push(limit);
      return content(FILE.name, { limited: true, text: limit === "1048576" ? "longer preview" : "short preview" });
    }));
    renderWithRouter(<AppDataPage id={ID} />);

    await select(FILE.name);
    await user.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText("longer preview")).toBeInTheDocument();
    expect(bytes).toHaveLength(2);
    expect(bytes[1]).toBe("1048576");
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });

  it("switches between formatted and original JSON", async () => {
    const user = userEvent.setup();
    renderWithRouter(<AppDataPage id={ID} />);

    await select(FILE.name);
    await user.click(await screen.findByRole("button", { name: "Original" }));
    const preview = screen.getByText(TEXT);
    expect(preview.textContent).toBe(TEXT);
    await user.click(screen.getByRole("button", { name: "Formatted" }));
    expect(preview.textContent).toBe(JSON.stringify(JSON.parse(TEXT), null, 2));
  });

  it("does not offer JSON formatting for JSONL", async () => {
    const name = "events.jsonl";
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([{ ...FILE, name }])),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(content(name)),
    );
    renderWithRouter(<AppDataPage id={ID} />);

    await select(name);
    await screen.findByText(TEXT);
    expect(screen.queryByRole("group", { name: "Display" })).not.toBeInTheDocument();
  });

  it("clears the old preview while another file is loading", async () => {
    const second = "pending.txt";
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([FILE, { ...FILE, name: second }])),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(async ({ request }) => {
        const path = new URL(request.url).searchParams.get("path")!;
        if (path === second) await delay("infinite");
        return content(path);
      }),
    );
    renderWithRouter(<AppDataPage id={ID} />);

    await select(FILE.name);
    await screen.findByText(/"mode":\s*"ready"/);
    await select(second);
    expect(screen.queryByText(/"mode":\s*"ready"/)).not.toBeInTheDocument();
  });

  it("reloads the root and the selected nested file on refresh", async () => {
    const user = userEvent.setup();
    const path = `${FOLDER.name}/${FILE.name}`;
    const requests: string[] = [];
    const requestContent = vi.fn(() => content(path, { text: "nested preview" }));
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(({ request }) => {
        const dir = new URL(request.url).searchParams.get("path") ?? "";
        requests.push(dir);
        return listing(dir ? [FILE] : [FOLDER], dir);
      }),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(requestContent),
    );
    renderWithRouter(<AppDataPage id={ID} />);

    await screen.findByRole("tree");
    act(() => {
      const folder = tree?.getItem(`${FOLDER.name}/`);
      if (folder && "expand" in folder) folder.expand();
    });
    await select(path);
    await screen.findByText("nested preview");
    await user.click(screen.getByRole("button", { name: "Refresh" }));

    await waitFor(() => expect(requestContent).toHaveBeenCalledTimes(2));
    expect(requests).toEqual(["", FOLDER.name, "", FOLDER.name]);
    expect(await screen.findByText("nested preview")).toBeInTheDocument();
  });

  it("keeps a link back to details if the data API reports a deleted app", async () => {
    server.use(http.get(`*/api/v1/apps/${ID}/data/entries`, () => HttpResponse.json(
      { error: { code: "app_not_found", params: {} } }, { status: 404 },
    )));
    renderWithRouter(<AppDataPage id={ID} />);

    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to details" })).toHaveAttribute("href", `/apps/${ID}`);
    expect(screen.queryByRole("tree")).not.toBeInTheDocument();
  });

  it("replaces the tree with an alert when refreshing the root fails", async () => {
    const user = userEvent.setup();
    renderWithRouter(<AppDataPage id={ID} />);
    await screen.findByRole("tree");
    server.use(http.get(`*/api/v1/apps/${ID}/data/entries`, () => HttpResponse.json(
      { error: { code: "app_data_unreadable", params: {} } }, { status: 403 },
    )));

    await user.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByRole("tree")).not.toBeInTheDocument();
  });
});
