import { Loader2 } from "lucide-react";
import { useTranslation } from "react-i18next";

import { AppSummaryStatus } from "@/api/generated/models";
import { appStatusLabel, appStatusTone, isAppStatusBusy, type AppStatusTone } from "@/lib/appStatus";
import { cn } from "@/lib/utils";

const TEXT_CLASS: Record<AppStatusTone, string> = {
  green: "text-success-foreground",
  outline: "text-foreground",
  muted: "text-muted-foreground",
  red: "text-danger-foreground",
};

const DOT_CLASS: Record<AppStatusTone, string> = {
  green: "bg-success",
  outline: "border border-muted-foreground",
  muted: "bg-muted-foreground",
  red: "bg-destructive",
};

/** A failed app reads as stopped here; `AppFailedNotice` carries the reason. */
export function AppStatus({ status, className }: { status: AppSummaryStatus; className?: string }) {
  const { t } = useTranslation();
  const shown = status === AppSummaryStatus.failed ? AppSummaryStatus.stopped : status;
  const tone = appStatusTone(shown);
  return (
    <span className={cn("inline-flex items-center gap-2 text-sm font-medium whitespace-nowrap", TEXT_CLASS[tone], className)}>
      {isAppStatusBusy(shown) ? (
        <Loader2 className="size-3 animate-spin" aria-hidden />
      ) : (
        <span className={cn("size-2 shrink-0 rounded-full", DOT_CLASS[tone])} aria-hidden />
      )}
      <span>{appStatusLabel(t, shown, null)}</span>
    </span>
  );
}
