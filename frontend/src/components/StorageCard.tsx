import { useTranslation } from "react-i18next";

import { useGetStatusApiV1SystemStatusGet } from "@/api/generated/system/system";
import { formatFreeStorage, LOW_DISK_BYTES } from "@/lib/storage";
import { cn } from "@/lib/utils";

export function StorageCard() {
  const { t, i18n } = useTranslation();
  const { data: status } = useGetStatusApiV1SystemStatusGet();
  const low = status !== undefined && status.disk_free_bytes < LOW_DISK_BYTES;
  const summary = status ? formatFreeStorage(t, i18n.language, status) : "—";
  const usedPercent = status ? Math.round((1 - status.disk_free_bytes / status.disk_total_bytes) * 100) : 0;

  return (
    <section
      aria-labelledby="device-storage"
      className={cn("flex flex-col gap-3 rounded-xl border px-5 py-4.5", low ? "border-warning-border bg-warning-soft" : "border-border bg-card")}
    >
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h2 id="device-storage" className="text-sm font-semibold">{t("storage.title")}</h2>
        <p className={cn("text-[13px]", low ? "text-warning-foreground" : "text-muted-foreground")}>{summary}</p>
      </div>
      {status ? (
        <div
          role="meter"
          aria-label={t("storage.usedLabel")}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={usedPercent}
          aria-valuetext={summary}
          className="h-2 overflow-hidden rounded-full bg-muted"
        >
          <div className={cn("h-full rounded-full", low ? "bg-warning-foreground" : "bg-primary")} style={{ width: `${usedPercent}%` }} />
        </div>
      ) : null}
      {low ? <p className="text-[13px] text-warning-foreground">{t("storage.lowHint")}</p> : null}
    </section>
  );
}
