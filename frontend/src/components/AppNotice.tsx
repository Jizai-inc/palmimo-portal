import { Link } from "@tanstack/react-router";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { AppSummaryStatus, type AppSummary } from "@/api/generated/models";

const TONE_CLASS = {
  warning: "text-warning-foreground",
  danger: "text-danger-foreground",
  muted: "text-muted-foreground",
};

export function AppNotice({ tone, action, children }: { tone: keyof typeof TONE_CLASS; action?: ReactNode; children: ReactNode }) {
  return (
    <p className="flex flex-wrap items-center gap-x-2.5 text-[13px] font-medium [&_a]:relative [&_a]:z-10 [&_a]:text-foreground [&_a]:underline [&_a]:underline-offset-4">
      <span className={TONE_CLASS[tone]}>{children}</span>
      {action}
    </p>
  );
}

export function AppFailedNotice({ app }: { app: Pick<AppSummary, "id" | "status" | "exit_code"> }) {
  const { t } = useTranslation();
  if (app.status !== AppSummaryStatus.failed) return null;
  return (
    <AppNotice tone="danger" action={<Link to="/apps/$id/logs" params={{ id: app.id }}>{t("apps.viewLogs")}</Link>}>
      {app.exit_code != null ? t("apps.failedNoticeWithExitCode", { exitCode: app.exit_code }) : t("apps.failedNotice")}
    </AppNotice>
  );
}

/** Links to the app page's own Update button, which confirms the new version's devices and keys. */
export function AppUpdateNotice({ app }: { app: Pick<AppSummary, "id" | "public_app_available"> & Partial<Pick<AppSummary, "update_available">> }) {
  const { t } = useTranslation();
  if (app.public_app_available === false || !app.update_available) return null;
  return (
    <AppNotice tone="warning" action={<Link to="/apps/$id" params={{ id: app.id }} hash="about">{t("appDetail.updateButton")}</Link>}>
      {t("apps.updateAvailableChip")}
    </AppNotice>
  );
}
