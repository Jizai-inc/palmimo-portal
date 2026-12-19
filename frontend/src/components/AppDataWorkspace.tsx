import { FileTree, useFileTree } from "@pierre/trees/react";
import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import { useTranslation } from "react-i18next";

import { PortalApiError } from "@/api/client";
import { getAppDataEntriesApiV1AppsIdDataEntriesGet } from "@/api/generated/apps/apps";
import type { AppDataEntriesResponse, AppDataEntry } from "@/api/generated/models";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { AppDataPreview } from "@/components/AppDataPreview";
import { isAppDataAppMissing } from "@/lib/appData";
import { formatBytes } from "@/lib/formatBytes";
import { formatLocalTimestamp } from "@/lib/formatTimestamp";

const treeCSS = `
  :host {
    --trees-bg-override: var(--card);
    --trees-fg-override: var(--card-foreground);
    --trees-fg-muted-override: var(--muted-foreground);
    --trees-bg-muted-override: var(--accent);
    --trees-selected-bg-override: var(--accent);
    --trees-focus-ring-color-override: var(--foreground);
    --trees-selected-focused-border-color-override: var(--foreground);
    --trees-search-bg-override: var(--background);
    --trees-search-fg-override: var(--foreground);
  }
  [data-file-tree-search-input] {
    border: 1px solid var(--muted-foreground);
  }
  [data-file-tree-search-input]::placeholder {
    color: var(--muted-foreground);
  }
  [data-item-selected="true"] {
    box-shadow: inset 2px 0 var(--foreground);
  }
  [data-app-data-unreadable] {
    color: var(--muted-foreground);
  }
  [data-item-section="decoration"] {
    flex: 0 0 11rem;
    margin-inline-start: auto;
    font-variant-numeric: tabular-nums;
    font-size: 0.75rem;
  }
  [data-item-section="decoration"] > span {
    display: grid;
    grid-template-columns: 4.5rem minmax(0, 6rem);
    gap: 0.5rem;
  }
  [data-item-section="decoration"] > span > span {
    text-align: end;
    overflow: hidden;
    text-overflow: ellipsis;
  }
`;

function indexEntries(listing: AppDataEntriesResponse, entries: Map<string, AppDataEntry>) {
  const byName = new Map<string, AppDataEntry>();
  for (const entry of listing.entries) {
    if (!byName.has(entry.name) || entry.openable) byName.set(entry.name, entry);
  }

  const paths: string[] = [];
  const unloadedDirectories: string[] = [];
  const parent = listing.path ? `${listing.path}/` : "";
  for (const entry of byName.values()) {
    const directory = entry.kind === "dir";
    const path = `${parent}${entry.name}${directory ? "/" : ""}`;
    paths.push(path);
    entries.set(path, entry);
    if (directory && entry.readable && entry.openable) unloadedDirectories.push(path);
  }
  return { paths, unloadedDirectories };
}

export default function AppDataWorkspace({
  id, listing, listingUpdatedAt, expandedPaths, path, onSelect, onMissing, onUnavailable,
}: {
  id: string;
  listing: AppDataEntriesResponse;
  listingUpdatedAt: number;
  expandedPaths: RefObject<readonly string[]>;
  path: string;
  onSelect: (path: string) => void;
  onMissing: (error: PortalApiError) => void;
  onUnavailable: (unavailable: boolean) => void;
}) {
  const { t, i18n } = useTranslation();
  const locale = useRef(i18n.language);
  const entries = useRef(new Map<string, AppDataEntry>());
  const folderErrors = useRef(new Map<string, unknown>());
  const initialExpansion = useRef<{ updatedAt: number; paths: readonly string[] } | null>(null);
  const pendingExpansion = useRef<readonly string[] | null>(null);
  const syncingSelection = useRef(false);
  const [pathError, setPathError] = useState<{ path: string; error: unknown; updatedAt: number } | null>(null);
  const [selectedFile, setSelectedFile] = useState<{
    path: string;
    entry: AppDataEntry;
    restored: boolean;
    updatedAt: number;
  } | null>(null);
  const [truncatedAt, setTruncatedAt] = useState<number>();
  const selection = selectedFile?.updatedAt === listingUpdatedAt ? selectedFile : null;
  const truncated = listing.truncated || truncatedAt === listingUpdatedAt;
  const { model } = useFileTree({
    paths: [],
    initialExpansion: "closed",
    icons: "standard",
    search: true,
    searchFakeFocus: true,
    searchBlurBehavior: "keep",
    fileTreeSearchMode: "hide-non-matches",
    unsafeCSS: treeCSS,
    getRowAttributes: ({ path }) => entries.current.get(path)?.readable === false ? { "data-app-data-unreadable": "" } : undefined,
    renderRowDecoration: ({ row }) => {
      const entry = entries.current.get(row.path);
      if (!entry) return null;
      const size = entry.kind === "dir" ? "—" : formatBytes(entry.size, locale.current);
      const date = formatLocalTimestamp(entry.modified_at, { withYear: false, locale: locale.current });
      const status = entry.kind === "symlink" ? i18n.t("appData.rowLink")
        : !entry.readable ? i18n.t("appData.rowUnreadable")
        : !entry.openable ? i18n.t("appData.rowUnopenable") : null;
      return {
        text: status ? `${status} · ${size} · ${date}` : `${size} · ${date}`,
        parts: [{ text: status ?? size }, { text: date }],
      };
    },
    onSelectionChange: (paths) => {
      const path = paths.at(-1);
      const entry = path ? entries.current.get(path) : undefined;
      const updatedAt = initialExpansion.current?.updatedAt;
      const file = path && entry && entry.kind !== "dir" && updatedAt !== undefined
        ? { path, entry, restored: syncingSelection.current, updatedAt }
        : null;
      setSelectedFile(file);
      if (!syncingSelection.current) {
        setPathError(null);
        onSelect(file?.path ?? "");
      }
    },
  });

  useEffect(() => {
    locale.current = i18n.language;
    model.setLabels({
      searchPlaceholder: t("appData.search"),
      searchAriaLabel: t("appData.search"),
      folderLoading: t("appData.folderLoading"),
      folderLoadError: t("appData.folderLoadError"),
    });
  }, [i18n.language, model, t]);

  useEffect(() => {
    const previousExpansion = initialExpansion.current;
    if (previousExpansion?.updatedAt !== listingUpdatedAt) {
      initialExpansion.current = { updatedAt: listingUpdatedAt, paths: expandedPaths.current };
    }
    pendingExpansion.current = initialExpansion.current?.paths ?? [];
    entries.current.clear();
    folderErrors.current.clear();
    syncingSelection.current = true;
    model.resetPaths([]);
    syncingSelection.current = false;
    model.replaceChildren(null, indexEntries(listing, entries.current));
    const connection = model.loadOnExpand(async (directory, { signal }) => {
      try {
        const children = await getAppDataEntriesApiV1AppsIdDataEntriesGet(id, { path: directory.slice(0, -1) }, { signal });
        signal.throwIfAborted();
        folderErrors.current.delete(directory);
        if (!children.available) onUnavailable(true);
        if (children.truncated) setTruncatedAt(listingUpdatedAt);
        return indexEntries(children, entries.current);
      } catch (error) {
        if (!signal.aborted) {
          folderErrors.current.set(directory, error);
          if (isAppDataAppMissing(error)) onMissing(error);
        }
        throw error;
      }
    });
    if (!previousExpansion || model.isSearchOpen()) model.openSearch();
    return () => {
      expandedPaths.current = model.getExpandedPaths();
      connection.dispose();
    };
  }, [expandedPaths, id, listing, listingUpdatedAt, model, onMissing, onUnavailable]);

  useEffect(() => {
    const savedExpansion = pendingExpansion.current;
    pendingExpansion.current = null;
    const selectedPaths = model.getSelectedPaths();
    if (selectedPaths.at(-1) === path) return;

    syncingSelection.current = true;
    for (const selected of selectedPaths) model.getItem(selected)?.deselect();
    syncingSelection.current = false;
    const ancestors = [...path.matchAll(/\//g)].map(({ index }) => path.slice(0, index + 1));
    if (savedExpansion || path) {
      model.setExpandedPaths([...new Set([...(savedExpansion ?? model.getExpandedPaths()), ...ancestors])]);
    }
    if (!path) return;

    function fail(error: unknown) {
      stopRestoring();
      model.setExpandedPaths([]);
      setPathError({ path, error, updatedAt: listingUpdatedAt });
    }

    const notFound = new PortalApiError(404, "app_data_not_found", {});
    function restoreSelection() {
      if (model.getSelectedPaths().length) {
        stopRestoring();
        return;
      }
      const item = model.getItem(path);
      if (item && !item.isDirectory()) {
        stopRestoring();
        syncingSelection.current = true;
        item.select();
        syncingSelection.current = false;
        setPathError(null);
        const entry = entries.current.get(path);
        if (entry && (!entry.openable || !entry.readable)) model.setExpandedPaths([]);
        return;
      }
      for (const ancestor of ancestors) {
        const folder = entries.current.get(ancestor);
        if (!folder) break;
        if (!folder.readable || !folder.openable) {
          fail(new PortalApiError(403, "app_data_unreadable", {}));
          return;
        }
        const state = model.getDirectoryLoadState(ancestor);
        if (state === "error") {
          fail(folderErrors.current.get(ancestor) ?? notFound);
          return;
        }
        if (state !== "loaded") return;
      }
      fail(notFound);
    }
    const stopRestoring = model.subscribe(restoreSelection);
    restoreSelection();
    return stopRestoring;
  }, [listing, listingUpdatedAt, model, path]);

  const restored = selection?.restored;
  const onPreviewError = useCallback((error: unknown) => {
    if (restored) model.setExpandedPaths([]);
    else if (isAppDataAppMissing(error)) onMissing(error);
  }, [model, onMissing, restored]);

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-y-auto">
      <div className="grid min-h-0 flex-1 grid-rows-[minmax(10rem,2fr)_minmax(10rem,3fr)] md:grid-cols-[minmax(16rem,clamp(22rem,32%,30rem))_minmax(0,1fr)] md:grid-rows-1">
        <div className="flex min-h-0 min-w-0 flex-col border-b border-border md:border-r md:border-b-0">
          <div className="grid shrink-0 grid-cols-[minmax(0,1fr)_4.5rem_6rem] gap-2 border-b border-border bg-subtle px-3 py-2 text-xs text-muted-foreground">
            <span>{t("appData.name")}</span>
            <span className="text-right">{t("appData.size")}</span>
            <span className="text-right">{t("appData.modified")}</span>
          </div>
          <FileTree model={model} className="block h-0 min-w-0 flex-1" />
          {!listing.entries.length ? <p className="px-3 py-2 text-sm text-muted-foreground">{t("appData.empty")}</p> : null}
          {truncated ? (
            <p role="note" className="shrink-0 border-t border-border px-3 py-2 text-xs text-muted-foreground">{t("appData.entriesLimited")}</p>
          ) : null}
        </div>
        {pathError?.path === path && pathError.updatedAt === listingUpdatedAt ? (
          <div className="p-4"><ApiErrorAlert error={pathError.error} /></div>
        ) : selection ? (
          <AppDataPreview
            key={selection.path}
            id={id}
            path={selection.path}
            entry={selection.entry}
            onError={onPreviewError}
          />
        ) : (
          <p className="p-4 text-sm text-muted-foreground">{t("appData.selectFile")}</p>
        )}
      </div>
    </div>
  );
}
