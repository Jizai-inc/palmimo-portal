import { useState } from "react";
import { useTranslation } from "react-i18next";

import {
  getDownloadTelemetryFileApiV1TelemetryFilesDownloadGetUrl,
  useGetTelemetryFileContentApiV1TelemetryFilesContentGet,
  useGetTelemetryFilesApiV1TelemetryFilesGet,
} from "@/api/generated/telemetry/telemetry";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { SectionHeader } from "@/components/PageHeader";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { RECORD_PREVIEW_LINES } from "@/lib/telemetryForm";
import { formatUtcTimestamp } from "@/lib/formatTimestamp";

export function TelemetryRecords() {
  const { t, i18n } = useTranslation();
  const query = useGetTelemetryFilesApiV1TelemetryFilesGet({
    query: { refetchOnWindowFocus: false },
  });
  const [selected, setSelected] = useState<string | null>(null);
  const files = query.data?.files ?? [];
  const selectedFile = files.find((file) => file.path === selected);
  return (
    <section className="flex min-w-0 flex-col gap-3.5">
      <SectionHeader
        title={t("telemetry.records")}
        actions={
          <Button
            variant="outline"
            disabled={query.isFetching}
            onClick={() => {
              setSelected(null);
              void query.refetch();
            }}
          >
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
      ) : files.length === 0 ? (
        <p className="rounded-xl border border-dashed border-border-strong p-5 text-sm text-muted-foreground">
          {t("telemetry.recordsEmpty")}
        </p>
      ) : (
        <>
          <ul className="overflow-hidden rounded-xl border border-border">
            {files.map((file, index) => (
              <li
                key={file.path}
                className={index > 0 ? "border-t border-border" : ""}
              >
                <Button
                  type="button"
                  variant="ghost"
                  aria-pressed={selected === file.path}
                  onClick={() => setSelected(file.path)}
                  className="h-auto w-full justify-start whitespace-normal px-5 py-3.5 text-left"
                >
                  <span className="flex min-w-0 flex-col gap-1">
                    <code className="break-all font-mono text-sm">
                      {file.path}
                    </code>
                    <span className="flex flex-wrap items-center gap-2 text-xs font-normal text-muted-foreground">
                      <span>
                        {t("telemetry.recordSize", {
                          size: file.size.toLocaleString(i18n.language),
                        })}
                      </span>
                      <span>{formatUtcTimestamp(file.modified_at)}</span>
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
                    </span>
                  </span>
                </Button>
              </li>
            ))}
          </ul>
          {selectedFile ? (
            <RecordPreview key={selectedFile.path} path={selectedFile.path} />
          ) : null}
        </>
      )}
    </section>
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
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="break-all text-sm font-semibold">
          {t("telemetry.preview", { path, count: RECORD_PREVIEW_LINES })}
        </h3>
        <Button asChild variant="outline">
          <a
            href={getDownloadTelemetryFileApiV1TelemetryFilesDownloadGetUrl({
              path,
            })}
            download
          >
            {t("telemetry.download")}
          </a>
        </Button>
      </div>
      <ApiErrorAlert error={query.error} />
      {query.data?.limited && !query.error ? (
        <p role="status" className="text-sm text-muted-foreground">
          {t("telemetry.recordsLimited")}
        </p>
      ) : null}
      {query.error ? null : !query.data ? (
        <p className="text-sm text-muted-foreground">{t("common.loading")}</p>
      ) : query.data.lines.length === 0 ? (
        query.data.limited ? null : (
          <p className="text-sm text-muted-foreground">
            {t("telemetry.recordEmpty")}
          </p>
        )
      ) : (
        <ol className="max-h-[32rem] overflow-auto rounded-xl border border-border bg-subtle">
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
