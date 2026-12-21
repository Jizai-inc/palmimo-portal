import type { useFileTree } from "@pierre/trees/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { delay, http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getGetAppApiV1AppsNameGetQueryKey } from "@/api/generated/apps/apps";
import {
  getGetAppApiV1AppsNameGetMockHandler,
  getGetAppApiV1AppsNameGetResponseMock,
  getGetAppDataContentApiV1AppsIdDataContentGetMockHandler,
  getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler,
  getGetAppDataUsageApiV1AppsIdDataUsageGetMockHandler,
  getGetLogsApiV1AppsNameLogsGetMockHandler,
  getListAppsApiV1AppsGetMockHandler,
} from "@/api/generated/apps/apps.msw";
import { getChangePasswordEndpointApiV1AuthChangePasswordPostMockHandler, getLoginApiV1AuthLoginPostMockHandler } from "@/api/generated/auth/auth.msw";
import type { AppDataContentResponse, AppDataEntry } from "@/api/generated/models";
import { getGetPlatformApiV1PlatformGetQueryKey } from "@/api/generated/platform/platform";
import { getGetPlatformApiV1PlatformGetMockHandler } from "@/api/generated/platform/platform.msw";
import { getListSecretsApiV1SecretsGetMockHandler } from "@/api/generated/secrets/secrets.msw";
import { getGetStatusApiV1SystemStatusGetMockHandler } from "@/api/generated/system/system.msw";
import { getGetStatusApiV1UpdateStatusGetMockHandler } from "@/api/generated/update/update.msw";
import { getGetStatusApiV1WifiStatusGetMockHandler } from "@/api/generated/wifi/wifi.msw";
import i18n from "@/i18n";
import { routeTree } from "@/routeTree.gen";
import { server } from "@/test/server";

let tree: ReturnType<typeof useFileTree>["model"] | undefined;
type TreeOptions = Parameters<typeof useFileTree>[0];
let decorate: TreeOptions["renderRowDecoration"];
let treeRenderError = false;

vi.mock(import("@pierre/trees/react"), async (importOriginal) => {
  const primitives = await importOriginal();
  return {
    ...primitives,
    useFileTree: (options) => {
      decorate = options.renderRowDecoration;
      return primitives.useFileTree(options);
    },
    FileTree: ({ model, ...hostProps }) => {
      if (treeRenderError) throw new Error("Tree rendering failed");
      tree = model;
      return <div {...hostProps} role="tree" />;
    },
  };
});

vi.mock(import("@pierre/diffs/react"), () => ({
  File: ({ file }) => <pre>{file.contents}</pre>,
}));

const ID = "palmimo.teleop";
const FILE: AppDataEntry = {
  name: "state.json", kind: "file", size: 20, modified_at: 1_700_000_000, readable: true, openable: true,
};
const FOLDER: AppDataEntry = { ...FILE, name: "profiles #1", kind: "dir" };
const TEXT = '{"mode":"ready"}';
const EXACT_JSON = '{"id":12345678901234567890,"x":1.0,"a":1,"a":2,"10":0,"2":0}';
URL.createObjectURL = vi.fn(() => "blob:app-data");
URL.revokeObjectURL = vi.fn();

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.removeItem("palmimo.session");
});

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

function renderAt(search = "?data=", {
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } }),
  strictMode = false,
  pathname = `/apps/${ID}`,
}: { queryClient?: QueryClient; strictMode?: boolean; pathname?: string } = {}) {
  const history = createMemoryHistory({ initialEntries: [pathname + search] });
  const router = createRouter({ routeTree, history });
  render(<QueryClientProvider client={queryClient}><RouterProvider router={router} /></QueryClientProvider>, { reactStrictMode: strictMode });
  return history;
}

async function shadowSearch(value: string) {
  const host = await screen.findByRole("tree");
  const input = document.createElement("input");
  input.setAttribute("data-file-tree-search-input", "");
  input.value = value;
  host.attachShadow({ mode: "open" }).append(input);
  input.focus();
  return input;
}

function stubLogin(mode: "full" | "initial" = "full") {
  let session: "none" | "initial" | "full" = "none";
  let token: string | null = null;
  server.use(
    http.get("*/api/v1/wifi/status", ({ request }) => {
      if (request.headers.get("X-Palmimo-Session") !== token) {
        return HttpResponse.json({ error: { code: "not_authenticated", params: {} } }, { status: 401 });
      }
      if (session === "full") return HttpResponse.json({ ssid: "Home", ip_address: null, state: "connected" });
      const code = session === "initial" ? "initial_password_must_be_changed" : "not_authenticated";
      return HttpResponse.json({ error: { code, params: {} } }, { status: session === "initial" ? 403 : 401 });
    }),
    getLoginApiV1AuthLoginPostMockHandler(() => {
      session = mode;
      token = "login-session";
      return { mode, session_token: token };
    }),
    getChangePasswordEndpointApiV1AuthChangePasswordPostMockHandler(() => {
      session = "full";
      token = "changed-session";
      return { mode: "full", session_token: token };
    }),
  );
}

async function logIn() {
  const user = userEvent.setup();
  await user.type(await screen.findByLabelText("Password"), "password");
  await user.click(screen.getByRole("button", { name: "Log in" }));
}

describe("app data dialog", () => {
  beforeEach(() => {
    vi.mocked(URL.createObjectURL).mockClear();
    vi.mocked(URL.revokeObjectURL).mockClear();
    tree = undefined;
    decorate = undefined;
    treeRenderError = false;
    server.use(
      getGetStatusApiV1SystemStatusGetMockHandler({
        state: "connected", hostname: "palmimo-1234", auth_state: "set",
        versions: { portal: "0.1.0", sdk: null }, last_wifi_attempt: null,
        adapters: "fake", state_dir: "/tmp", disk_free_bytes: 5_000_000_000,
        ntp_synchronized: true, device_id: "1234",
      }),
      getGetStatusApiV1WifiStatusGetMockHandler({ ssid: "Home", ip_address: null, state: "connected" }),
      getListAppsApiV1AppsGetMockHandler({ apps: [] }),
      getListSecretsApiV1SecretsGetMockHandler({ secrets: [] }),
      getGetStatusApiV1UpdateStatusGetMockHandler(),
      getGetLogsApiV1AppsNameLogsGetMockHandler({ entries: [], invocations: [], next_cursor: null }),
      getGetAppApiV1AppsNameGetMockHandler(getGetAppApiV1AppsNameGetResponseMock({
        id: ID, name: "Teleop", status: "stopped", env: [],
      })),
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

  it("opens from the data link and pushes a history entry", async () => {
    const history = renderAt("");
    await userEvent.setup().click(await screen.findByRole("link", { name: "Open data" }));

    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(history.location.href).toBe(`/apps/${ID}?data=`);
    act(() => history.back());
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("applies inert to the background only while the data dialog is open", async () => {
    const user = userEvent.setup();
    renderAt("");
    const link = await screen.findByRole("link", { name: "Open data" });
    expect(link.closest("[inert]")).toBeNull();

    await user.click(link);

    const dialog = await screen.findByRole("dialog");
    expect(link.closest("[inert]")).toBeInTheDocument();
    expect(dialog.closest("[inert]")).toBeNull();

    await user.click(within(dialog).getByRole("button", { name: "Close" }));

    expect(await screen.findByRole("link", { name: "Open data" })).toBe(link);
    expect(link.closest("[inert]")).toBeNull();
  });

  it("tabs from Close into the first tabbable control in the tree shadow root", async () => {
    renderAt();
    const input = await shadowSearch("");
    const shadow = input.getRootNode() as ShadowRoot;
    const disabled = document.createElement("button");
    disabled.disabled = true;
    input.before(disabled);
    const close = screen.getByRole("button", { name: "Close" });
    close.focus();

    fireEvent.keyDown(close, { key: "Tab", composed: true });

    expect(shadow.activeElement).toBe(input);
  });

  it("wraps Tab forward and backward between the tree and header", async () => {
    renderAt();
    const input = await shadowSearch("");
    const refresh = screen.getByRole("button", { name: "Refresh" });

    fireEvent.keyDown(input, { key: "Tab", composed: true });
    expect(refresh).toHaveFocus();

    fireEvent.keyDown(refresh, { key: "Tab", shiftKey: true, composed: true });
    expect((input.getRootNode() as ShadowRoot).activeElement).toBe(input);
  });

  it.each(["appDetail.deleteAppButton", "appDetail.updateButton"] as const)(
    "dismisses the %s confirmation when history moves forward to app data", async (trigger) => {
      const app = getGetAppApiV1AppsNameGetResponseMock({ id: ID, name: "Teleop", status: "stopped", env: [] });
      const source = {
        ...app.source, type: "git", public_app_id: "public-id", official: true,
        url: "https://github.com/owner/repo", commit: "old",
      };
      server.use(getGetAppApiV1AppsNameGetMockHandler({
        ...app, source, update_available: true, public_app_available: true, broken_reason: null,
        latest_source: { ...source, commit: "new", devices: [], env: [] },
      }));
      const user = userEvent.setup();
      const history = renderAt("");
      await user.click(await screen.findByRole("link", { name: "Open data" }));
      await screen.findByRole("dialog");
      act(() => history.back());
      await screen.findByRole("link", { name: "Open data" });
      await user.click(screen.getByRole("button", { name: i18n.t(trigger) }));
      await screen.findByRole("alertdialog");

      act(() => history.forward());

      const dialog = await screen.findByRole("dialog");
      expect(screen.queryByRole("alertdialog", { hidden: true })).not.toBeInTheDocument();
      await user.click(within(dialog).getByRole("button", { name: "Close" }));
      await screen.findByRole("link", { name: "Open data" });
      expect(screen.queryByRole("alertdialog", { hidden: true })).not.toBeInTheDocument();
    },
  );

  it.each(["", "?data=state.json"])("returns focus to Open data after closing from %j", async (search) => {
    renderAt(search);
    const user = userEvent.setup();
    if (!search) await user.click(await screen.findByRole("link", { name: "Open data" }));

    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Close" }));

    const link = await screen.findByRole("link", { name: "Open data" });
    await waitFor(() => expect(link).toHaveFocus());
    expect(link.closest("[inert]")).toBeNull();
  });

  it("goes back when closing data opened from the app after selecting a file", async () => {
    const user = userEvent.setup();
    const history = renderAt("");
    await user.click(await screen.findByRole("link", { name: "Open data" }));
    await select(FILE.name);
    await waitFor(() => expect(history.location.search).toBe(`?data=${FILE.name}`));

    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Close" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(history.location.search).toBe("");
    expect(history.canGoBack()).toBe(false);
  });

  it("requests only one Back while two close clicks precede navigation", async () => {
    const user = userEvent.setup();
    const history = renderAt("");
    await user.click(await screen.findByRole("link", { name: "Open data" }));
    const close = within(await screen.findByRole("dialog")).getByRole("button", { name: "Close" });
    const back = vi.spyOn(history, "back").mockImplementation(() => {});

    act(() => {
      fireEvent.click(close);
      fireEvent.click(close);
    });

    expect(back).toHaveBeenCalledTimes(1);
    back.mockRestore();
    act(() => history.back());
    await screen.findByRole("link", { name: "Open data" });
    await user.click(screen.getByRole("link", { name: "Open data" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(history.canGoBack()).toBe(false);
  });

  it.each(["123", "null", "true", "%7B%22a%22%3A1%7D"])("leaves the dialog closed for non-string data %s", async (data) => {
    renderAt(`?data=${data}`);

    expect(await screen.findByRole("link", { name: "Open data" })).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it.each([
    { value: "state", isComposing: false },
    { value: "", isComposing: true },
    { value: "", isComposing: false },
  ])("handles Escape from the shadow search with value $value and composing $isComposing", async ({ value, isComposing }) => {
    const history = renderAt();
    const input = await shadowSearch(value);
    const replace = vi.spyOn(history, "replace");

    await act(async () => { fireEvent.keyDown(input, { key: "Escape", composed: true, isComposing }); });

    if (value || isComposing) {
      expect(replace).not.toHaveBeenCalled();
      expect(screen.getByRole("dialog")).toBeInTheDocument();
    } else {
      await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    }
  });

  it("offers to close when the tree fails to render", async () => {
    treeRenderError = true;
    const user = userEvent.setup();
    renderAt();
    const dialog = within(await screen.findByRole("dialog"));
    await dialog.findByRole("alert");

    expect(dialog.queryByRole("button", { name: "Reload page" })).not.toBeInTheDocument();
    expect(dialog.getAllByRole("button", { name: "Close" })).toHaveLength(2);
    await user.click(dialog.getAllByRole("button", { name: "Close" })[1]!);
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("opens the linked file by loading its ancestors in order", async () => {
    const path = "profiles/nested/a.json";
    const requests: string[] = [];
    const requestContent = vi.fn(({ request }: { request: Request }) =>
      content(new URL(request.url).searchParams.get("path")!, { text: "linked preview" }));
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(({ request }) => {
        const dir = new URL(request.url).searchParams.get("path") ?? "";
        requests.push(dir);
        const entry = dir === "" ? { ...FOLDER, name: "profiles" }
          : dir === "profiles" ? { ...FOLDER, name: "nested" } : { ...FILE, name: "a.json" };
        return listing([entry], dir);
      }),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(requestContent),
    );

    renderAt(`?data=${path}`);

    await screen.findByText("linked preview");
    expect(requests).toEqual(["", "profiles", "profiles/nested"]);
    expect(requestContent.mock.results[0]?.value.path).toBe(path);
    expect(tree?.getSelectedPaths()).toEqual([path]);
  });

  it("replaces the URL when selecting a file", async () => {
    const history = renderAt();
    await select(FILE.name);

    await waitFor(() => expect(history.location.search).toBe(`?data=${FILE.name}`));
    expect(history.canGoBack()).toBe(false);
  });

  it("preserves the selected file when the tree selects a folder", async () => {
    server.use(getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([FILE, FOLDER])));
    const history = renderAt();
    await select(FILE.name);
    await screen.findByText(TEXT);
    await waitFor(() => expect(history.location.search).toBe(`?data=${FILE.name}`));

    await select(`${FOLDER.name}/`);

    expect(tree?.getSelectedPaths()).toContain(`${FOLDER.name}/`);
    expect(screen.getByText(TEXT)).toBeInTheDocument();
    expect(history.location.search).toBe(`?data=${FILE.name}`);
  });

  it("opens a linked folder without selecting a file", async () => {
    const path = "profiles/nested";
    const requests: string[] = [];
    const requestContent = vi.fn(() => content(FILE.name));
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(({ request }) => {
        const dir = new URL(request.url).searchParams.get("path") ?? "";
        requests.push(dir);
        const entry = dir === "" ? { ...FOLDER, name: "profiles" }
          : dir === "profiles" ? { ...FOLDER, name: "nested" } : FILE;
        return listing([entry], dir);
      }),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(requestContent),
    );

    const history = renderAt(`?data=${path}`);

    await waitFor(() => expect(tree?.getItem(`${path}/${FILE.name}`)).toBeTruthy());
    expect(requests).toEqual(["", "profiles", path]);
    expect(tree?.getExpandedPaths()).toEqual(["profiles/", `${path}/`]);
    expect(tree?.getSelectedPaths()).toEqual([]);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(requestContent).not.toHaveBeenCalled();
    expect(new URLSearchParams(history.location.search).get("data")).toBe(path);
  });

  it.each(["button", "Escape"] as const)("removes data with replace when closed via %s", async (method) => {
    const history = renderAt(`?data=${FILE.name}`);
    const dialog = await screen.findByRole("dialog");
    const user = userEvent.setup();

    if (method === "button") await user.click(within(dialog).getByRole("button", { name: "Close" }));
    else await user.keyboard("{Escape}");

    await waitFor(() => expect(history.location.search).toBe(""));
    expect(history.canGoBack()).toBe(false);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it.each(["../state.json", "/state.json", "profiles//state.json", "./state.json", "profiles/", "state\u0000.json"])(
    "opens the root for invalid data path %j", async (path) => {
      const requests: string[] = [];
      const requestContent = vi.fn(() => content(FILE.name));
      server.use(
        getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(({ request }) => {
          requests.push(new URL(request.url).searchParams.get("path") ?? "");
          return listing([FILE]);
        }),
        getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(requestContent),
      );

      renderAt(`?data=${encodeURIComponent(path)}`);

      await screen.findByRole("tree");
      expect(requests).toEqual([""]);
      expect(tree?.getSelectedPaths()).toEqual([]);
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(requestContent).not.toHaveBeenCalled();
    },
  );

  it("keeps the reached folder expanded when its linked listing fails", async () => {
    server.use(http.get(`*/api/v1/apps/${ID}/data/entries`, ({ request }) => {
      if (!new URL(request.url).searchParams.get("path")) return HttpResponse.json(listing([FOLDER]));
      return HttpResponse.json({ error: { code: "app_data_not_found", params: {} } }, { status: 404 });
    }));

    renderAt(`?data=${encodeURIComponent(`${FOLDER.name}/a.json`)}`);

    const dialog = within(await screen.findByRole("dialog"));
    await dialog.findByRole("alert");
    expect(dialog.getByRole("tree")).toBeInTheDocument();
    expect(tree?.getExpandedPaths()).toEqual([`${FOLDER.name}/`]);
  });

  it("keeps the folder expanded if the linked file disappears after listing", async () => {
    const path = `${FOLDER.name}/${FILE.name}`;
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(({ request }) => {
        const dir = new URL(request.url).searchParams.get("path") ?? "";
        return listing(dir ? [FILE] : [FOLDER], dir);
      }),
      http.get(`*/api/v1/apps/${ID}/data/content`, () => HttpResponse.json(
        { error: { code: "app_data_not_found", params: {} } }, { status: 404 },
      )),
    );

    renderAt(`?data=${encodeURIComponent(path)}`);

    const dialog = within(await screen.findByRole("dialog"));
    await dialog.findByRole("alert");
    expect(dialog.getByRole("tree")).toBeInTheDocument();
    expect(tree?.getExpandedPaths()).toEqual([`${FOLDER.name}/`]);
  });

  it("keeps reached ancestors expanded when a linked file is absent from the listing", async () => {
    server.use(getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(({ request }) => {
      const path = new URL(request.url).searchParams.get("path") ?? "";
      return listing(path ? [] : [FOLDER], path);
    }));
    renderAt(`?data=${encodeURIComponent(`${FOLDER.name}/missing.json`)}`);

    const dialog = within(await screen.findByRole("dialog"));
    await dialog.findByRole("alert");
    expect(tree?.getExpandedPaths()).toEqual([`${FOLDER.name}/`]);
  });

  it.each([FILE.name, "literal\ufffd.json"])("puts %s in the tree and shows its content when selected", async (name) => {
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([{ ...FILE, name }])),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(content(name)),
    );
    renderAt();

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
    renderAt();

    await screen.findByRole("tree");
    expect(requests).toEqual([""]);
    act(() => {
      const folder = tree?.getItem(`${FOLDER.name}/`);
      if (folder && "expand" in folder) folder.expand();
    });
    await waitFor(() => expect(tree?.getItem(`${FOLDER.name}/${FILE.name}`)).toBeTruthy());
    expect(requests).toEqual(["", FOLDER.name]);
  });

  it("displays an image fetched with the session header and releases it when the selection changes", async () => {
    const name = "camera #1.png";
    localStorage.setItem("palmimo.session", "preview-session");
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([{ ...FILE, name }, FILE])),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(({ request }) => {
        const path = new URL(request.url).searchParams.get("path")!;
        return content(path, path === name ? { text: null, binary: true, image_type: "image/png" } : {});
      }),
      http.get("*/api/v1/apps/:id/data/image", ({ request }) => {
        if (request.headers.get("X-Palmimo-Session") !== "preview-session") return new HttpResponse(null, { status: 401 });
        expect(new URL(request.url).searchParams.get("path")).toBe(name);
        return new HttpResponse("image", { headers: { "Content-Type": "image/png" } });
      }),
    );
    renderAt();

    await select(name);
    expect(await screen.findByRole("img", { name })).toHaveAttribute("src");
    expect(URL.createObjectURL).toHaveBeenCalledWith(expect.objectContaining({ type: "image/png" }));

    await select(FILE.name);
    expect(await screen.findByText(TEXT)).toBeInTheDocument();
    expect(screen.queryByRole("img", { name })).not.toBeInTheDocument();
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(1);
  });

  it("discards an image response that arrives after selecting another file", async () => {
    const name = "camera.png";
    let finish = () => {};
    const pending = new Promise<void>((resolve) => { finish = resolve; });
    const requested = vi.fn();
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([{ ...FILE, name }, FILE])),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(({ request }) => {
        const path = new URL(request.url).searchParams.get("path")!;
        return content(path, path === name ? { text: null, binary: true, image_type: "image/png" } : {});
      }),
      http.get("*/api/v1/apps/:id/data/image", async () => {
        requested();
        await pending;
        return new HttpResponse("image", { headers: { "Content-Type": "image/png" } });
      }),
    );
    renderAt();
    await select(name);
    try {
      await waitFor(() => expect(requested).toHaveBeenCalledTimes(1));
      await select(FILE.name);
      expect(await screen.findByText(TEXT)).toBeInTheDocument();
    } finally {
      await act(async () => finish());
    }
    expect(screen.queryByRole("img", { name })).not.toBeInTheDocument();
    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });

  it.each([false, true])("fetches the app download with the session header and recovers when it fails: %s", async (fails) => {
    localStorage.setItem("palmimo.session", "download-session");
    const save = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    let finish = () => {};
    const pending = new Promise<void>((resolve) => { finish = resolve; });
    server.use(http.get("*/api/v1/apps/:id/data/download", async ({ request }) => {
      if (request.headers.get("X-Palmimo-Session") !== "download-session") return new HttpResponse(null, { status: 401 });
      expect(new URL(request.url).searchParams.get("path")).toBe(FILE.name);
      await pending;
      return fails ? new HttpResponse(null, { status: 500 })
        : new HttpResponse("file", { headers: { "Content-Type": "application/octet-stream" } });
    }));
    renderAt();
    await select(FILE.name);

    const button = await screen.findByRole("button", { name: "Download" });
    try {
      await userEvent.click(button);
      expect(button).toBeDisabled();
      expect(button).toHaveAttribute("aria-busy", "true");
    } finally {
      await act(async () => finish());
    }
    if (fails) {
      expect(await screen.findByRole("alert")).toBeInTheDocument();
      expect(save).not.toHaveBeenCalled();
    } else {
      await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
      expect(save.mock.contexts[0]).toHaveAttribute("download", FILE.name);
    }
    await waitFor(() => expect(button).toBeEnabled());
  });

  it.each(["file switch", "dialog close"])("aborts an app download without saving on %s", async (action) => {
    const other = { ...FILE, name: "other.json" };
    let signal: AbortSignal | undefined;
    let finish = () => {};
    const pending = new Promise<void>((resolve) => { finish = resolve; });
    const save = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([FILE, other])),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(({ request }) =>
        content(new URL(request.url).searchParams.get("path")!),
      ),
      http.get("*/api/v1/apps/:id/data/download", async ({ request }) => {
        signal = request.signal;
        await pending;
        return new HttpResponse("file", { headers: { "Content-Type": "application/octet-stream" } });
      }),
    );
    const user = userEvent.setup();
    renderAt();
    await select(FILE.name);
    try {
      await user.click(await screen.findByRole("button", { name: "Download" }));
      await waitFor(() => expect(signal).toBeDefined());
      if (action === "file switch") {
        await select(other.name);
        await screen.findByRole("heading", { name: other.name });
      } else {
        await user.click(screen.getByRole("button", { name: "Close" }));
        await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
      }
      await waitFor(() => expect(signal?.aborted).toBe(true));
    } finally {
      await act(async () => finish());
    }
    expect(save).not.toHaveBeenCalled();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it.each([
    { failure: "request", hasText: true },
    { failure: "request", hasText: false },
    { failure: "decoding", hasText: true },
    { failure: "decoding", hasText: false },
    { failure: "media type", hasText: false },
  ])("handles image $failure failure with text available: $hasText", async ({ failure, hasText }) => {
    const text = "GIF89a broken image";
    server.use(
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(content(FILE.name, {
        text: hasText ? text : null, binary: !hasText, image_type: "image/gif",
      })),
      http.get("*/api/v1/apps/:id/data/image", () => failure === "request"
        ? new HttpResponse(null, { status: 404 })
        : new HttpResponse("image", { headers: { "Content-Type": failure === "decoding" ? "image/gif" : "application/octet-stream" } })),
    );
    renderAt();

    await select(FILE.name);
    if (failure === "decoding") fireEvent.error(await screen.findByRole("img", { name: FILE.name }));
    if (hasText) expect(await screen.findByText(text)).toBeInTheDocument();
    else expect(await screen.findByText(i18n.t("appData.imageFailed"))).toBeInTheDocument();
    if (failure !== "decoding") expect(URL.createObjectURL).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Download" })).toBeEnabled();
  });

  it("offers a download and explains why an oversized image has no preview", async () => {
    server.use(getGetAppDataContentApiV1AppsIdDataContentGetMockHandler({
      ...content(FILE.name, { size: 16 * 1024 * 1024 + 1, text: null, binary: true }),
      image_too_large: true,
    }));
    renderAt();

    await select(FILE.name);

    expect(await screen.findByText(i18n.t("errors.app_data_too_large"))).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Download" })).toBeEnabled();
  });

  it("uses the content response size in the preview header", async () => {
    server.use(getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(content(FILE.name, {
      size: 2400,
    })));
    renderAt();

    await select(FILE.name);

    await waitFor(() => {
      const preview = within(screen.getByRole("region", { name: FILE.name }));
      expect(preview.getByText(/^2\.4 KB/)).toBeInTheDocument();
    });
  });

  it.each([
    { kind: "dir", readable: false, openable: true, label: "Unreadable" },
    { kind: "symlink", readable: false, openable: false, label: "Link" },
    { kind: "file", readable: true, openable: false, label: "Blocked" },
  ] as const)("communicates the $label row status in text", async ({ kind, readable, openable, label }) => {
    server.use(getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([{ ...FILE, kind, readable, openable }])));
    renderAt();

    await screen.findByRole("tree");

    const row = tree!.getVisibleRows(0, 0)[0]!;
    const decoration = decorate?.({ row, item: { kind: kind === "dir" ? "directory" : "file", name: FILE.name, path: row.path } });
    expect(decoration).toMatchObject({
      text: expect.stringContaining(label),
      parts: expect.arrayContaining([expect.objectContaining({ text: label })]),
    });
  });

  it("shows why a file is unreadable without requesting content", async () => {
    const requestContent = vi.fn(() => content(FILE.name));
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([{ ...FILE, readable: false }])),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(requestContent),
    );
    renderAt();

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
    renderAt();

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
    renderAt();

    await select(FILE.name);
    await user.click(await screen.findByRole("button", { name: "Load more" }));
    expect(await screen.findByText("longer preview")).toBeInTheDocument();
    expect(bytes).toHaveLength(2);
    expect(bytes[1]).toBe("1048576");
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });

  it("switches between formatted and original JSON", async () => {
    const user = userEvent.setup();
    renderAt();

    await select(FILE.name);
    await user.click(await screen.findByRole("button", { name: "Formatted" }));
    const preview = within(screen.getByRole("region", { name: FILE.name }));
    expect(preview.getByText(/"mode"/).textContent).toBe('{\n  "mode": "ready"\n}');
    await user.click(preview.getByRole("button", { name: "Original" }));
    expect(preview.getByText(TEXT)).toBeInTheDocument();
  });

  it("formats JSON without changing number tokens, duplicate keys, or key order", async () => {
    server.use(getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(content(FILE.name, { text: EXACT_JSON })));
    renderAt();

    await select(FILE.name);
    await userEvent.setup().click(await screen.findByRole("button", { name: "Formatted" }));

    const preview = within(screen.getByRole("region", { name: FILE.name }));
    expect(preview.getByText(/"id"/).textContent).toBe(`{
  "id": 12345678901234567890,
  "x": 1.0,
  "a": 1,
  "a": 2,
  "10": 0,
  "2": 0
}`);
  });

  it("displays the exact source by default for JSON", async () => {
    server.use(getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(content(FILE.name, { text: EXACT_JSON })));
    renderAt();

    await select(FILE.name);

    expect(await screen.findByText(EXACT_JSON)).toBeInTheDocument();
  });

  it("copies the exact JSON source even while displaying formatted JSON", async () => {
    const user = userEvent.setup();
    server.use(getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(content(FILE.name, { text: EXACT_JSON })));
    renderAt();

    await select(FILE.name);
    await user.click(await screen.findByRole("button", { name: "Formatted" }));
    await user.click(screen.getByRole("button", { name: "Copy" }));

    expect(await navigator.clipboard.readText()).toBe(EXACT_JSON);
  });

  it("keeps the first preview alongside a failed load-more request", async () => {
    const user = userEvent.setup();
    const first = "x".repeat(64 * 1024);
    server.use(http.get(`*/api/v1/apps/${ID}/data/content`, ({ request }) => {
      if (new URL(request.url).searchParams.has("bytes")) {
        return HttpResponse.json({ error: { code: "http_error", params: {} } }, { status: 500 });
      }
      return HttpResponse.json(content(FILE.name, { text: first, limited: true, size: first.length + 1 }));
    }));
    renderAt();

    await select(FILE.name);
    await user.click(await screen.findByRole("button", { name: "Load more" }));

    const preview = within(screen.getByRole("region", { name: FILE.name }));
    await preview.findByRole("alert");
    expect(preview.getByText(first)).toBeInTheDocument();
  });

  it("does not offer JSON formatting for JSONL", async () => {
    const name = "events.jsonl";
    server.use(
      getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([{ ...FILE, name }])),
      getGetAppDataContentApiV1AppsIdDataContentGetMockHandler(content(name)),
    );
    renderAt();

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
    renderAt();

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
    renderAt();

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

  it("keeps the preview and restores the name after a temporary app error", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderAt(`?data=${FILE.name}`, { queryClient, strictMode: true });
    const dialog = within(await screen.findByRole("dialog"));
    await dialog.findByText(/"mode":\s*"ready"/);
    server.use(http.get(`*/api/v1/apps/${ID}`, () => HttpResponse.json({}, { status: 500 }), { once: true }));

    await act(() => queryClient.invalidateQueries({ queryKey: getGetAppApiV1AppsNameGetQueryKey(ID) }));

    expect(await dialog.findByRole("heading", { name: `${ID} data` })).toBeInTheDocument();
    expect(dialog.getByRole("tree")).toBeInTheDocument();
    expect(dialog.getByText(/"mode":\s*"ready"/)).toBeInTheDocument();
    await userEvent.setup().click(dialog.getByRole("button", { name: "Refresh" }));
    expect(await dialog.findByRole("heading", { name: "Teleop data" })).toBeInTheDocument();
  });

  it("keeps the preview and retries platform status on refresh", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderAt(`?data=${FILE.name}`, { queryClient, strictMode: true });
    const dialog = within(await screen.findByRole("dialog"));
    await dialog.findByText(/"mode":\s*"ready"/);
    server.use(http.get("*/api/v1/platform", () => HttpResponse.json({}, { status: 500 })));

    const queryKey = getGetPlatformApiV1PlatformGetQueryKey();
    await act(() => queryClient.invalidateQueries({ queryKey }));

    expect(dialog.getByRole("tree")).toBeInTheDocument();
    expect(dialog.getByText(/"mode":\s*"ready"/)).toBeInTheDocument();
    await dialog.findByRole("alert");
    server.use(getGetPlatformApiV1PlatformGetMockHandler({
      installed_at: null, installed_version: 14, latest: null, latest_error: null,
      ready: true, reason: null, required_version: 1, verify_diffs: [],
    }));
    await userEvent.setup().click(dialog.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(dialog.queryByRole("alert")).not.toBeInTheDocument());
  });

  it("keeps the refresh button focused while retrying an initial platform error", async () => {
    const user = userEvent.setup();
    server.use(http.get("*/api/v1/platform", () => HttpResponse.json({}, { status: 500 })));
    renderAt();
    const dialog = within(await screen.findByRole("dialog"));
    await dialog.findByRole("alert");
    const refresh = dialog.getByRole("button", { name: "Refresh" });

    let finish!: () => void;
    const pending = new Promise<void>((resolve) => { finish = resolve; });
    server.use(getGetPlatformApiV1PlatformGetMockHandler(async () => {
      await pending;
      return {
        installed_at: null, installed_version: 14, latest: null, latest_error: null,
        ready: true, reason: null, required_version: 1, verify_diffs: [],
      };
    }));

    try {
      await user.click(refresh);
      expect(refresh).toHaveFocus();
      expect(refresh).toHaveAttribute("aria-busy", "true");
      expect(dialog.getByRole("status")).toBeInTheDocument();
    } finally {
      finish();
    }
    expect(await dialog.findByRole("tree")).toBeInTheDocument();
  });

  it("reopens expanded folders with no selected file after refresh", async () => {
    const nested = { ...FOLDER, name: "nested" };
    const requests: string[] = [];
    server.use(getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(({ request }) => {
      const dir = new URL(request.url).searchParams.get("path") ?? "";
      requests.push(dir);
      return listing(dir === "" ? [FOLDER] : dir === FOLDER.name ? [nested] : [FILE], dir);
    }));
    renderAt("?data=", { strictMode: true });
    await screen.findByRole("tree");
    const child = `${FOLDER.name}/${nested.name}/`;
    act(() => tree?.setExpandedPaths([`${FOLDER.name}/`, child]));
    await waitFor(() => expect(tree?.getItem(child + FILE.name)).toBeTruthy());

    await userEvent.setup().click(screen.getByRole("button", { name: "Refresh" }));

    await waitFor(() => expect(requests).toEqual([
      "", FOLDER.name, child.slice(0, -1), "", FOLDER.name, child.slice(0, -1),
    ]));
    expect(tree?.getExpandedPaths()).toEqual([`${FOLDER.name}/`, child]);
  });

  it("keeps refresh focused and ignores a second activation while fetching", async () => {
    const user = userEvent.setup();
    renderAt();
    await screen.findByRole("tree");
    let finish!: () => void;
    const pending = new Promise<void>((resolve) => { finish = resolve; });
    const requestEntries = vi.fn(async () => {
      await pending;
      return listing([FILE]);
    });
    server.use(getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(requestEntries));
    const refresh = screen.getByRole("button", { name: "Refresh" });
    refresh.focus();

    try {
      await user.keyboard("{Enter}");
      await waitFor(() => expect(requestEntries).toHaveBeenCalledTimes(1));
      expect(refresh).toHaveAttribute("aria-busy", "true");
      expect(refresh).toBeEnabled();
      expect(refresh).toHaveFocus();
      await user.keyboard("{Enter}");
    } finally {
      finish();
    }

    await waitFor(() => expect(refresh).not.toHaveAttribute("aria-busy", "true"));
    expect(refresh).toHaveFocus();
    expect(requestEntries).toHaveBeenCalledTimes(1);
  });

  it.each(["missing", "unavailable"] as const)("reports a child listing as %s", async (failure) => {
    server.use(http.get(`*/api/v1/apps/${ID}/data/entries`, ({ request }) => {
      const path = new URL(request.url).searchParams.get("path");
      if (!path) return HttpResponse.json(listing([FOLDER]));
      if (failure === "unavailable") return HttpResponse.json({ ...listing([], path), available: false });
      return HttpResponse.json({ error: { code: "app_not_found", params: {} } }, { status: 404 });
    }));
    renderAt();
    const dialog = within(await screen.findByRole("dialog"));
    await dialog.findByRole("tree");

    act(() => tree?.setExpandedPaths([`${FOLDER.name}/`]));

    if (failure === "unavailable") await dialog.findByText(i18n.t("appData.needsPlatform"));
    else await dialog.findByRole("alert");
    expect(dialog.queryByRole("tree")).not.toBeInTheDocument();
  });

  it("keeps the openable entry when duplicate names are listed", async () => {
    server.use(getGetAppDataEntriesApiV1AppsIdDataEntriesGetMockHandler(listing([
      FILE, { ...FILE, openable: false },
    ])));
    renderAt();

    await select(FILE.name);

    expect(await screen.findByText(/"mode":\s*"ready"/)).toBeInTheDocument();
    expect(tree?.getVisibleCount()).toBe(1);
  });

  it("returns to Apps when a deleted app reports 404 for both usage and entries", async () => {
    const history = renderAt();
    const dialog = within(await screen.findByRole("dialog"));
    await dialog.findByRole("tree");
    const missingApp = () => HttpResponse.json({ error: { code: "app_not_found", params: {} } }, { status: 404 });
    const usage = vi.fn(missingApp);
    const entries = vi.fn(missingApp);
    server.use(
      http.get(`*/api/v1/apps/${ID}/data/usage`, usage),
      http.get(`*/api/v1/apps/${ID}/data/entries`, entries),
    );

    await userEvent.setup().click(dialog.getByRole("button", { name: "Refresh" }));

    await waitFor(() => expect(history.location.pathname).toBe("/apps"));
    expect(await screen.findByRole("link", { name: "Add app" })).toBeInTheDocument();
    expect(usage).toHaveBeenCalled();
    expect(entries).toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("reports the app missing if the restored file request returns app_not_found after refresh", async () => {
    const user = userEvent.setup();
    renderAt(`?data=${FILE.name}`);
    const dialog = within(await screen.findByRole("dialog"));
    await dialog.findByText(TEXT);
    server.use(http.get(`*/api/v1/apps/${ID}/data/content`, () => HttpResponse.json(
      { error: { code: "app_not_found", params: {} } }, { status: 404 },
    )));

    await user.click(dialog.getByRole("button", { name: "Refresh" }));

    await dialog.findByRole("alert");
    expect(dialog.queryByRole("tree")).not.toBeInTheDocument();
  });

  it("returns an unauthenticated shared link to the same selected file after login", async () => {
    stubLogin();
    const path = `/apps/${ID}?data=${FILE.name}`;
    const history = renderAt(`?data=${FILE.name}`);

    await screen.findByRole("button", { name: "Log in" });
    expect(history.location.pathname).toBe("/login");
    expect(new URLSearchParams(history.location.search).get("redirect")).toBe(path);

    await logIn();

    expect(await screen.findByText(TEXT)).toBeInTheDocument();
    expect(history.location.href).toBe(path);
  });

  it("preserves the shared link through a required password change", async () => {
    stubLogin("initial");
    const history = renderAt(`?data=${FILE.name}`);

    await logIn();
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("New password"), "new-password");
    await user.type(screen.getByLabelText("Confirm new password"), "new-password");
    await user.click(screen.getByRole("button", { name: "Change password" }));

    expect(await screen.findByText(TEXT)).toBeInTheDocument();
    expect(history.location.href).toBe(`/apps/${ID}?data=${FILE.name}`);
  });

  it("replaces the tree with an alert when refreshing the root fails", async () => {
    const user = userEvent.setup();
    renderAt();
    await screen.findByRole("tree");
    server.use(http.get(`*/api/v1/apps/${ID}/data/entries`, () => HttpResponse.json(
      { error: { code: "app_data_unreadable", params: {} } }, { status: 403 },
    )));

    await user.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByRole("tree")).not.toBeInTheDocument();
  });
});
