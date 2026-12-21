import { useState } from "react";
import { RefreshCw } from "lucide-react";
import { useTranslation } from "react-i18next";

import {
  getDownloadTelemetryFileApiV1TelemetryFilesDownloadGetUrl,
  useGetTelemetryFileContentApiV1TelemetryFilesContentGet,
  useGetTelemetryFilesApiV1TelemetryFilesGet,
} from "@/api/generated/telemetry/telemetry";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { SectionHeader } from "@/components/PageHeader";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { formatBytes } from "@/lib/formatBytes";
import { formatUtcTimestamp } from "@/lib/formatTimestamp";
import { RECORD_PREVIEW_LINES } from "@/lib/telemetryForm";
import { useFileDownload } from "@/lib/useFileDownload";
import { cn } from "@/lib/utils";

const RECORD_GRID = "md:grid-cols-[1.6fr_.7fr_1.2fr_1fr_160px] md:gap-3";

export function TelemetryRecords() {
  const { t, i18n } = useTranslation();
  const query = useGetTelemetryFilesApiV1TelemetryFilesGet({
    query: { refetchOnWindowFocus: false },
  });
  const [selected, setSelected] = useState<string | null>(null);
  const download = useFileDownload();
  const files = query.data?.files ?? [];
  return (
    <section className="flex min-w-0 flex-col gap-3.5">
      <SectionHeader
        title={t("telemetry.records")}
        description={t("telemetry.recordsDescription")}
        actions={
          <Button
            variant="outline"
            disabled={query.isFetching}
            onClick={() => {
              download.cancel();
              setSelected(null);
              void query.refetch();
            }}
          >
            <RefreshCw className="size-4" aria-hidden />
            {t("telemetry.refreshRecords")}
          </Button>
        }
      />
      <ApiErrorAlert error={query.error} />
      {query.error ? null : !query.data ? (
        <p className="text-sm text-muted-foreground">{t("common.loading")}</p>
      ) : !query.data.available ? (
        <p className="text-sm text-muted-foreground">
          {t("telemetry.recordsUnavailable")}
        </p>
      ) : !files.length ? (
        <p className="rounded-xl border border-dashed border-border-strong p-5 text-[13px] text-muted-foreground">
          {t("telemetry.recordsEmpty")}
        </p>
      ) : (
        <div className="overflow-hidden rounded-xl border border-border text-[13px]">
          <div
            aria-hidden
            className={cn(
              RECORD_GRID,
              "hidden border-b border-border bg-subtle px-5 py-2.5 text-xs font-medium text-muted-foreground md:grid",
            )}
          >
            <span>{t("telemetry.recordFile")}</span>
            <span>{t("telemetry.recordSize")}</span>
            <span>{t("telemetry.recordUpdated")}</span>
            <span>{t("telemetry.status")}</span>
            <span />
          </div>
          <ul className="flex flex-col">
            {files.map((file, index) => (
              <li
                key={file.path}
                aria-label={file.path}
                className={cn(
                  RECORD_GRID,
                  "flex min-w-0 flex-col gap-2 px-5 py-3.5 md:grid md:items-center",
                  index > 0 && "border-t border-border",
                )}
              >
                <code className="min-w-0 break-all font-mono font-medium">
                  {file.path}
                </code>
                <div className="flex flex-wrap items-center gap-1 text-muted-foreground md:contents">
                  <span className="text-muted-foreground">
                    {formatBytes(file.size, i18n.language)}
                  </span>
                  <span aria-hidden className="md:hidden">
                    ·
                  </span>
                  <span className="text-muted-foreground">
                    {formatUtcTimestamp(file.modified_at)}
                  </span>
                </div>
                <div className="flex flex-wrap gap-1">
                  {file.active ? (
                    <Badge variant="outline">
                      {t("telemetry.recordActive")}
                    </Badge>
                  ) : null}
                  {file.signal ? (
                    <Badge variant="outline">
                      {file.signal === "traces"
                        ? t("telemetry.signalTraces")
                        : file.signal === "logs"
                          ? t("telemetry.signalLogs")
                          : t("telemetry.signalMetrics")}
                    </Badge>
                  ) : null}
                </div>
                <RecordActions path={file.path} onView={() => setSelected(file.path)} download={download} />
              </li>
            ))}
          </ul>
        </div>
      )}
      <AlertDialog
        open={selected !== null}
        onOpenChange={(open) => !open && setSelected(null)}
      >
        <AlertDialogContent className="max-h-[calc(100dvh_-_2rem)] w-[calc(100vw_-_2rem)] max-w-4xl overflow-y-auto">
          <AlertDialogHeader className="min-w-0">
            <AlertDialogTitle className="break-all">
              {t("telemetry.preview", {
                path: selected ?? "",
                count: RECORD_PREVIEW_LINES,
              })}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {t("telemetry.recordsDescription")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          {selected ? <RecordPreview key={selected} path={selected} /> : null}
          <AlertDialogFooter>
            <AlertDialogCancel>{t("common.close")}</AlertDialogCancel>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </section>
  );
}

function RecordActions({ path, onView, download }: {
  path: string;
  onView: () => void;
  download: ReturnType<typeof useFileDownload>;
}) {
  const { t } = useTranslation();
  const url = getDownloadTelemetryFileApiV1TelemetryFilesDownloadGetUrl({ path });
  const isPending = download.url === url && download.isPending;
  const error = download.url === url ? download.error : null;
  return (
    <>
      <div className="flex flex-wrap gap-1 md:justify-end">
        <Button type="button" variant="outline" size="sm" onClick={() => {
          if (download.url !== url) download.cancel();
          onView();
        }}>
          {t("telemetry.showRecord")}
        </Button>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={isPending}
          aria-busy={isPending}
          onClick={() => download.start(url, path.slice(path.lastIndexOf("/") + 1))}
        >
          {t(isPending ? "common.downloading" : "telemetry.download")}
        </Button>
      </div>
      {error ? <div className="md:col-span-full"><ApiErrorAlert error={error} /></div> : null}
    </>
  );
}

function RecordPreview({ path }: { path: string }) {
  const { t } = useTranslation();
  const query = useGetTelemetryFileContentApiV1TelemetryFilesContentGet(
    { path, lines: RECORD_PREVIEW_LINES },
    { query: { refetchOnWindowFocus: false } },
  );
  return (
    <div className="flex min-w-0 flex-col gap-3">
      <ApiErrorAlert error={query.error} />
      {query.data?.limited && !query.error ? (
        <p role="status" className="text-sm text-muted-foreground">
          {t("telemetry.recordsLimited")}
        </p>
      ) : null}
      {query.error ? null : !query.data ? (
        <p className="text-sm text-muted-foreground">{t("common.loading")}</p>
      ) : !query.data.lines.length ? (
        query.data.limited ? null : (
          <p className="text-sm text-muted-foreground">
            {t("telemetry.recordEmpty")}
          </p>
        )
      ) : (
        <ol className="max-h-[60dvh] overflow-auto rounded-xl border border-border bg-subtle">
          {query.data.lines.map((line, index) => (
            <li
              key={index}
              className="border-b border-border p-4 last:border-b-0"
            >
              {line.truncated ? (
                <Badge variant="outline">{t("telemetry.truncated")}</Badge>
              ) : null}
              <pre className="whitespace-pre-wrap break-all font-mono text-xs">
                {line.text === null
                  ? JSON.stringify(line.json, null, 2)
                  : line.text}
              </pre>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}
