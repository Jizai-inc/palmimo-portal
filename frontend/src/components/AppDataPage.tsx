import { FileTree, useFileTree } from "@pierre/trees/react";
import { Link } from "@tanstack/react-router";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import type { PortalApiError } from "@/api/client";
import {
  getAppDataEntriesApiV1AppsIdDataEntriesGet,
  useGetAppApiV1AppsNameGet,
  useGetAppDataEntriesApiV1AppsIdDataEntriesGet,
  useGetAppDataUsageApiV1AppsIdDataUsageGet,
} from "@/api/generated/apps/apps";
import type { AppDataEntriesResponse, AppDataEntry } from "@/api/generated/models";
import { useGetPlatformApiV1PlatformGet } from "@/api/generated/platform/platform";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { AppDataPreview } from "@/components/AppDataPreview";
import { Button } from "@/components/ui/button";
import { formatAppDataUsage, isAppDataAppMissing, supportsAppData } from "@/lib/appData";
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
    flex: 0 0 10rem;
    margin-inline-start: auto;
    font-variant-numeric: tabular-nums;
    font-size: 0.75rem;
  }
  [data-item-section="decoration"] > span {
    display: grid;
    grid-template-columns: 3.5rem minmax(0, 6rem);
    gap: 0.5rem;
  }
  [data-item-section="decoration"] > span > span {
    text-align: end;
    overflow: hidden;
    text-overflow: ellipsis;
  }
`;

export function AppDataPage({ id }: { id: string }) {
  const { t, i18n } = useTranslation();
  const [lastPath, setLastPath] = useState<string | null>(null);
  const [missing, setMissing] = useState<PortalApiError | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const platform = useGetPlatformApiV1PlatformGet();
  const app = useGetAppApiV1AppsNameGet(id);
  const supported = platform.data !== undefined && supportsAppData(platform.data.installed_version);
  const enabled = supported && !platform.error && !isAppDataAppMissing(app.error);
  const usage = useGetAppDataUsageApiV1AppsIdDataUsageGet(id, { query: { enabled } });
  const listing = useGetAppDataEntriesApiV1AppsIdDataEntriesGet(id, { path: "" }, {
    query: {
      enabled: enabled && usage.data?.available === true && !usage.error,
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
    },
  });
  const error = missing ?? app.error ?? platform.error ?? usage.error ?? listing.error;
  const needsPlatform = unavailable || (platform.data && !supported) ||
    usage.data?.available === false || listing.data?.available === false;
  const loading = !app.data || !usage.data || !listing.data || listing.isFetching;

  function refresh() {
    setMissing(null);
    setUnavailable(false);
    void usage.refetch();
    if (listing.data || listing.error) void listing.refetch();
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      <header className="flex shrink-0 flex-wrap items-center gap-x-4 gap-y-2">
        <h2 className="text-xl font-semibold [overflow-wrap:anywhere]">
          {t("appData.pageTitle", { name: app.data?.name ?? id })}
        </h2>
        {!error && !needsPlatform && usage.data ? (
          <p className="text-sm text-muted-foreground">{formatAppDataUsage(t, i18n.language, usage.data)}</p>
        ) : null}
        <div className="ml-auto flex gap-2">
          {enabled && !isAppDataAppMissing(error) ? (
            <Button variant="outline" size="sm" className="border-muted-foreground focus-visible:ring-foreground" disabled={usage.isFetching || listing.isFetching} onClick={refresh}>
              {t("appData.refresh")}
            </Button>
          ) : null}
          <Button variant="outline" size="sm" className="border-muted-foreground focus-visible:ring-foreground" asChild>
            <Link to="/apps/$id" params={{ id }}>{t("appData.backToDetails")}</Link>
          </Button>
        </div>
      </header>
      {error ? <ApiErrorAlert error={error} /> : needsPlatform ? (
        <p className="text-sm text-muted-foreground">{t("appData.needsPlatform")}</p>
      ) : loading ? (
        <p className="text-sm text-muted-foreground">{t("common.loading")}</p>
      ) : (
        <>
          <p role="note" className="shrink-0 text-sm text-muted-foreground">{t("appData.writeNote")}</p>
          <AppDataWorkspace
            key={listing.dataUpdatedAt}
            id={id}
            listing={listing.data}
            restorePath={lastPath}
            onSelect={setLastPath}
            onMissing={setMissing}
            onUnavailable={setUnavailable}
          />
        </>
      )}
    </div>
  );
}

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

function AppDataWorkspace({
  id, listing, restorePath, onSelect, onMissing, onUnavailable,
}: {
  id: string;
  listing: AppDataEntriesResponse;
  restorePath: string | null;
  onSelect: (path: string | null) => void;
  onMissing: (error: PortalApiError) => void;
  onUnavailable: (unavailable: boolean) => void;
}) {
  const { t, i18n } = useTranslation();
  const locale = useRef(i18n.language);
  const entries = useRef(new Map<string, AppDataEntry>());
  const [targetPath] = useState(restorePath);
  const [selection, setSelection] = useState<{ path: string; entry: AppDataEntry } | null>(null);
  const [truncated, setTruncated] = useState(listing.truncated);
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
      return { text: `${size} · ${date}`, parts: [{ text: size }, { text: date }] };
    },
    onSelectionChange: (paths) => {
      const path = paths.at(-1);
      const entry = path ? entries.current.get(path) : undefined;
      onSelect(path ?? null);
      setSelection(path && entry ? { path, entry } : null);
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
    entries.current.clear();
    model.resetPaths([]);
    model.replaceChildren(null, indexEntries(listing, entries.current));
    const connection = model.loadOnExpand(async (directory, { signal }) => {
      try {
        const children = await getAppDataEntriesApiV1AppsIdDataEntriesGet(id, { path: directory.slice(0, -1) }, { signal });
        signal.throwIfAborted();
        if (!children.available) onUnavailable(true);
        if (children.truncated) setTruncated(true);
        return indexEntries(children, entries.current);
      } catch (error) {
        if (!signal.aborted && isAppDataAppMissing(error)) onMissing(error);
        throw error;
      }
    });
    let stopRestoring: (() => void) | undefined;
    if (targetPath) {
      const restoreSelection = () => {
        if (model.getSelectedPaths().length > 0) {
          stopRestoring?.();
          return;
        }
        const item = model.getItem(targetPath);
        if (item) {
          stopRestoring?.();
          item.select();
        }
      };
      stopRestoring = model.subscribe(restoreSelection);
      const ancestors = [...targetPath.slice(0, -1).matchAll(/\//g)].map(({ index }) => targetPath.slice(0, index + 1));
      model.setExpandedPaths(ancestors);
      restoreSelection();
    }
    model.openSearch();
    return () => {
      stopRestoring?.();
      connection.dispose();
    };
  }, [id, listing, model, onMissing, onUnavailable, targetPath]);

  const folders = selection?.path.split("/").slice(0, -1) ?? [];

  return (
    <div className="flex min-h-[24rem] flex-1 flex-col overflow-hidden rounded-lg border border-border bg-card md:min-h-0">
      <nav aria-label={t("appData.breadcrumb")} className="flex shrink-0 flex-wrap items-center gap-2 border-b border-border px-3 py-2 text-sm">
        {folders.length > 0 ? (
          <button type="button" className="cursor-pointer underline focus-visible:outline-2" onClick={() => {
            for (const path of model.getSelectedPaths()) model.getItem(path)?.deselect();
          }}>
            {t("appData.root")}
          </button>
        ) : <span aria-current="location">{t("appData.root")}</span>}
        {folders.map((folder, index) => (
          <span key={index} className="flex min-w-0 items-center gap-2 [overflow-wrap:anywhere]">
            <span aria-hidden="true">/</span>
            <span aria-current={index === folders.length - 1 ? "location" : undefined}>{folder}</span>
          </span>
        ))}
      </nav>
      <div className="grid min-h-0 flex-1 grid-rows-[minmax(10rem,2fr)_minmax(10rem,3fr)] md:grid-cols-[minmax(14rem,21rem)_minmax(0,1fr)] md:grid-rows-1">
        <div className="flex min-h-0 min-w-0 flex-col border-b border-border md:border-r md:border-b-0">
          <div className="grid shrink-0 grid-cols-[minmax(0,1fr)_3.5rem_6rem] gap-2 border-b border-border bg-subtle px-3 py-2 text-xs text-muted-foreground">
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
        {selection ? (
          <AppDataPreview key={selection.path} id={id} path={selection.path} entry={selection.entry} onMissing={onMissing} />
        ) : (
          <p className="p-4 text-sm text-muted-foreground">{t("appData.selectFile")}</p>
        )}
      </div>
    </div>
  );
}
