import { Fragment, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";

import { PortalApiError } from "@/api/client";
import {
  getDownloadAppDataApiV1AppsIdDataDownloadGetUrl,
  useGetAppDataContentApiV1AppsIdDataContentGet,
  useGetAppDataEntriesApiV1AppsIdDataEntriesGet,
  useGetAppDataUsageApiV1AppsIdDataUsageGet,
} from "@/api/generated/apps/apps";
import { useGetPlatformApiV1PlatformGet } from "@/api/generated/platform/platform";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { Button } from "@/components/ui/button";
import { supportsAppData } from "@/lib/appData";
import { formatBytes } from "@/lib/formatBytes";
import { formatLocalTimestamp } from "@/lib/formatTimestamp";

export function AppDataBrowser({ id, onMissing }: { id: string; onMissing?: (id: string) => void }) {
  const { t, i18n } = useTranslation();
  const [directory, setDirectory] = useState("");
  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  const platform = useGetPlatformApiV1PlatformGet();
  const needsPlatform = platform.data !== undefined && !supportsAppData(platform.data.installed_version);
  const enabled = platform.data !== undefined && !platform.error && !needsPlatform;
  const usage = useGetAppDataUsageApiV1AppsIdDataUsageGet(id, { query: { enabled } });
  const listing = useGetAppDataEntriesApiV1AppsIdDataEntriesGet(id, { path: directory }, { query: { enabled } });
  const listError = listing.error ?? usage.error;
  const selectedEntry = selectedFile === null ? undefined : listing.data?.entries.find(
    (entry) => entry.name === selectedFile && entry.kind === "file" && entry.readable && entry.openable,
  );
  const selectedPath = selectedEntry ? (directory ? `${directory}/${selectedEntry.name}` : selectedEntry.name) : null;
  const content = useGetAppDataContentApiV1AppsIdDataContentGet(
    id, { path: selectedPath ?? "" }, { query: { enabled: enabled && selectedPath !== null && !listError } },
  );
  const appMissing = enabled && [usage.error, listing.error, selectedPath ? content.error : null].some(
    (error) => error instanceof PortalApiError && error.status === 404 && error.code === "app_not_found",
  );

  useEffect(() => {
    if (appMissing) onMissing?.(id);
  }, [appMissing, id, onMissing]);

  if (platform.error) return <ApiErrorAlert error={platform.error} />;
  if (needsPlatform || (!listError && (usage.data?.available === false || listing.data?.available === false))) {
    return <p className="text-sm text-muted-foreground">{t("appData.needsPlatform")}</p>;
  }

  const parts = directory ? directory.split("/") : [];
  const crumbs = [t("appData.root"), ...parts];

  function openDirectory(path: string) {
    setSelectedFile(null);
    setDirectory(path);
  }

  const breadcrumb = (
    <nav aria-label={t("appData.breadcrumb")}>
      <ol className="flex flex-wrap items-center gap-2 text-sm">
        {crumbs.map((name, index) => (
          <li key={index} className="flex min-w-0 items-center gap-2 [overflow-wrap:anywhere]">
            {index > 0 ? <span aria-hidden="true">/</span> : null}
            {index === crumbs.length - 1 ? <span aria-current="location">{name}</span> : (
              <button type="button" className="cursor-pointer text-primary underline" onClick={() => openDirectory(parts.slice(0, index).join("/"))}>
                {name}
              </button>
            )}
          </li>
        ))}
      </ol>
    </nav>
  );

  if (listError || !platform.data || !usage.data || !listing.data) {
    return (
      <>
        {directory ? breadcrumb : null}
        {listError ? <ApiErrorAlert error={listError} /> : <p className="text-sm text-muted-foreground">{t("common.loading")}</p>}
      </>
    );
  }

  const used = formatBytes(usage.data.bytes, i18n.language);
  const kindLabels = {
    dir: t("appData.kinds.dir"),
    file: t("appData.kinds.file"),
    symlink: t("appData.kinds.symlink"),
    other: t("appData.kinds.other"),
  };

  return (
    <>
      <p className="flex flex-wrap gap-x-2 text-sm text-muted-foreground">
        <span>{usage.data.truncated ? t("appData.usageAtLeast", { size: used }) : t("appData.usage", { size: used })}</span>
        {usage.data.unreadable_dirs > 0 ? <span>{t("appData.unreadableDirectories", { count: usage.data.unreadable_dirs })}</span> : null}
      </p>
      <p role="note" className="text-sm text-muted-foreground">{t("appData.writeNote")}</p>
      {breadcrumb}
      {!listing.data.entries.length ? <p className="text-sm text-muted-foreground">{t("appData.empty")}</p> : (
        <div className="overflow-x-auto rounded-lg border border-border">
          <table className="w-full min-w-[30rem] table-fixed text-left text-sm">
            <thead className="bg-subtle text-xs text-muted-foreground">
              <tr>
                <th scope="col" className="w-[40%] px-3 py-2">{t("appData.name")}</th>
                <th scope="col" className="w-[20%] px-3 py-2">{t("appData.kind")}</th>
                <th scope="col" className="w-[15%] px-3 py-2">{t("appData.size")}</th>
                <th scope="col" className="w-[25%] px-3 py-2">{t("appData.modified")}</th>
              </tr>
            </thead>
            <tbody>
              {listing.data.entries.map((entry, index) => {
                const path = directory ? `${directory}/${entry.name}` : entry.name;
                const browsable = entry.kind === "dir" || entry.kind === "file";
                const canOpen = browsable && entry.readable && entry.openable;
                const expanded = canOpen && entry.kind === "file" && selectedPath === path;
                return (
                  <Fragment key={`${entry.name}:${index}`}>
                    <tr className="border-t border-border align-top">
                      <td className="px-3 py-2 [overflow-wrap:anywhere]">
                        {canOpen ? (
                          <button
                            type="button"
                            className="cursor-pointer text-left text-primary underline"
                            aria-expanded={entry.kind === "file" ? expanded : undefined}
                            onClick={() => entry.kind === "dir" ? openDirectory(path) : setSelectedFile(expanded ? null : entry.name)}
                          >
                            {entry.name}
                          </button>
                        ) : entry.name}
                        {browsable ? (
                          <>
                            {!entry.readable ? <p className="text-sm text-muted-foreground">{t("appData.unreadable")}</p> : null}
                            {!entry.openable && entry.name.includes("\ufffd") ? (
                              <p className="text-sm text-muted-foreground">{t("appData.unopenable")}</p>
                            ) : null}
                          </>
                        ) : (
                          <p className="text-sm text-muted-foreground">
                            {entry.kind === "symlink" ? t("appData.symlinkNotShown") : t("appData.otherNotShown")}
                          </p>
                        )}
                      </td>
                      <td className="px-3 py-2 text-muted-foreground">{kindLabels[entry.kind]}</td>
                      <td className="px-3 py-2 text-muted-foreground [overflow-wrap:anywhere]">
                        {entry.kind === "dir" ? "—" : formatBytes(entry.size, i18n.language)}
                      </td>
                      <td className="px-3 py-2 text-muted-foreground">{formatLocalTimestamp(entry.modified_at, { locale: i18n.language })}</td>
                    </tr>
                    {expanded ? (
                      <tr className="border-t border-border bg-subtle">
                        <td colSpan={4} className="px-3 py-3">
                          {content.error ? <ApiErrorAlert error={content.error} /> : !content.data ? (
                            <p className="text-sm text-muted-foreground">{t("common.loading")}</p>
                          ) : (
                            <div className="flex flex-col gap-2">
                              {!content.data.binary ? (
                                <>
                                  {content.data.limited ? <p className="text-sm text-muted-foreground">{t("appData.previewLimited")}</p> : null}
                                  <pre className="max-h-64 overflow-auto rounded-lg border border-border bg-card p-3 font-mono text-xs whitespace-pre-wrap [overflow-wrap:anywhere]">
                                    {content.data.text}
                                  </pre>
                                </>
                              ) : null}
                              <Button variant="outline" size="sm" className="w-fit" asChild>
                                <a href={getDownloadAppDataApiV1AppsIdDataDownloadGetUrl(id, { path })} download>{t("appData.download")}</a>
                              </Button>
                            </div>
                          )}
                        </td>
                      </tr>
                    ) : null}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {listing.data.truncated ? <p className="text-sm text-muted-foreground">{t("appData.entriesLimited")}</p> : null}
    </>
  );
}
