import { refreshAppQueries } from "@/lib/refreshAppQueries";
import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { Info, Package } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import {
  getListAppsApiV1AppsGetQueryKey,
  useListAppsApiV1AppsGet,
  useResetAppsApiV1AppsResetPost,
  useStopAppEndpointApiV1AppsNameStopPost,
  useUpdateAppApiV1AppsNameUpdatePost,
} from "@/api/generated/apps/apps";
import type { AppSummary, PalmimoPortalApiAppsResetResponse } from "@/api/generated/models";
import { getGetStatusApiV1SystemStatusGetQueryKey } from "@/api/generated/system/system";
import { PortalApiError } from "@/api/client";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { appIdNamePart } from "@/components/AppIdLabel";
import { AppMetaLine } from "@/components/AppMetaLine";
import { AppFailedNotice, AppNotice, AppUpdateNotice } from "@/components/AppNotice";
import { AppStatus } from "@/components/AppStatus";
import { AppTitle } from "@/components/AppTitle";
import { AppStartDialogs } from "@/components/AppStartDialogs";
import { DisplayFirmwareAlert } from "@/components/DisplayFirmwareAlert";
import { useAppStart } from "@/lib/useAppStart";
import { AppJobDialog } from "@/components/AppJobDialog";
import { OpenAppButton } from "@/components/OpenAppButton";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { supportsAppData } from "@/lib/appData";
import { isAppJobStatus, isAppProcessActive, shouldPollAppStatus } from "@/lib/appStatus";
import { usePlatformUpdate } from "@/lib/usePlatformUpdate";

/** Poll cadence while any app is mid-transition (design doc 3.7) or running (see `shouldPollAppStatus`). */
const ACTIVE_POLL_INTERVAL_MS = 5_000;

export function AppsListPanel() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { data, error, isLoading } = useListAppsApiV1AppsGet({
    query: {
      refetchInterval: (query) => {
        const apps = query.state.data?.apps ?? [];
        return apps.some((app) => shouldPollAppStatus(app.status)) ? ACTIVE_POLL_INTERVAL_MS : false;
      },
    },
  });
  const { platform, platformError, startUpdate, starting, startError, job: platformJob } = usePlatformUpdate();
  const installedVersion = platformError ? undefined : platform?.installed_version;
  const [repairJob, setRepairJob] = useState<{ jobId: string; name: string } | null>(null);
  const [resetDialogOpen, setResetDialogOpen] = useState(false);
  const [resetLeftovers, setResetLeftovers] = useState<string[]>([]);

  const invalidateList = () => void queryClient.invalidateQueries({ queryKey: getListAppsApiV1AppsGetQueryKey() });
  const invalidateListAndStatus = () => {
    invalidateList();
    void queryClient.invalidateQueries({ queryKey: getGetStatusApiV1SystemStatusGetQueryKey() });
  };

  const startApp = useAppStart(data?.apps ?? []);
  const stopApp = useStopAppEndpointApiV1AppsNameStopPost({ mutation: { onSuccess: invalidateListAndStatus } });
  const repairApp = useUpdateAppApiV1AppsNameUpdatePost();
  const resetApps = useResetAppsApiV1AppsResetPost({
    mutation: {
      onSuccess: (data: PalmimoPortalApiAppsResetResponse) => {
        setResetLeftovers(data.leftover_paths);
        if (data.leftover_paths.length === 0) {
          setResetDialogOpen(false);
        }
        void queryClient.invalidateQueries({ queryKey: getListAppsApiV1AppsGetQueryKey() });
      },
    },
  });

  const ready = platform?.ready ?? true;
  const apps = data?.apps ?? [];
  const activeApp = apps.find((app) => isAppProcessActive(app.status));
  const orderedApps = activeApp ? [activeApp, ...apps.filter((app) => app !== activeApp)] : apps;
  const oneAppHint = activeApp ? t("apps.oneAppHint", { name: activeApp.label ?? appIdNamePart(activeApp.id) }) : undefined;
  const jobInProgress = apps.some((app) => isAppJobStatus(app.status));
  const ledgerRecovery =
    error instanceof PortalApiError && (error.code === "ledger_legacy" || error.code === "platform_state_corrupt")
      ? error.code
      : null;
  const isCorruptLedger = ledgerRecovery === "platform_state_corrupt";
  const ledgerTitle = isCorruptLedger ? t("apps.corruptLedgerTitle") : t("apps.legacyLedgerTitle");
  const ledgerBody = isCorruptLedger ? t("apps.corruptLedgerBody") : t("apps.legacyLedgerBody");
  const ledgerResetButton = isCorruptLedger ? t("apps.corruptLedgerResetButton") : t("apps.legacyLedgerResetButton");
  const ledgerDialogTitle = isCorruptLedger ? t("apps.corruptLedgerDialogTitle") : t("apps.legacyLedgerDialogTitle");
  const ledgerDialogBody = isCorruptLedger ? t("apps.corruptLedgerDialogBody") : t("apps.legacyLedgerDialogBody");
  const ledgerDialogConfirm = isCorruptLedger ? t("apps.corruptLedgerDialogConfirm") : t("apps.legacyLedgerDialogConfirm");

  return (
    <div className="flex flex-col gap-4">
      {platformJob?.state === "running" && platformJob.step === "display_firmware" ? (
        <Alert><AlertDescription>{t("update.displayFirmwareWriting")}</AlertDescription></Alert>
      ) : null}
      {platform && !ready ? (
        <div className="flex flex-col gap-3 rounded-xl border border-warning-border bg-warning-soft p-4 text-sm text-warning-foreground sm:flex-row sm:items-center">
          <Info className="hidden size-4 shrink-0 sm:block" aria-hidden />
          <div className="flex min-w-0 flex-1 flex-col gap-0.5">
            <p className="font-semibold">{t("apps.platformBannerTitle")}</p>
            <p className="text-[13px]">
              {platform.latest?.summary
                ? t("apps.platformBannerBodyWithSummary", { summary: platform.latest.summary })
                : t("apps.platformBannerBody")}
            </p>
            <ApiErrorAlert error={startError} />
          </div>
          <Button size="sm" className="w-fit shrink-0" onClick={startUpdate} disabled={starting || platformJob?.state === "running"}>
            {t("apps.platformUpdateButton")}
          </Button>
        </div>
      ) : null}

      {ledgerRecovery ? null : <ApiErrorAlert error={error} />}

      {ledgerRecovery ? (
        <Alert>
          <AlertTitle>{ledgerTitle}</AlertTitle>
          <AlertDescription className="flex flex-col gap-3">
            <span>{ledgerBody}</span>
            <Button className="w-fit" variant="destructive" onClick={() => setResetDialogOpen(true)}>
              {ledgerResetButton}
            </Button>
          </AlertDescription>
        </Alert>
      ) : null}

      {error ? null : isLoading ? (
        <p className="text-sm text-muted-foreground">{t("common.loading")}</p>
      ) : apps.length === 0 ? (
        <div className="flex flex-col items-center gap-3.5 rounded-[14px] border border-dashed border-border-strong px-6 py-16 text-center">
          <span className="flex size-12 items-center justify-center rounded-xl bg-secondary" aria-hidden>
            <Package className="size-[22px] text-muted-foreground" />
          </span>
          <p className="text-[17px] font-semibold">{t("apps.emptyState")}</p>
          <p className="max-w-[420px] text-sm leading-normal text-muted-foreground">{t("apps.emptyStateBody")}</p>
          <Button asChild className="mt-1.5">
            <Link to="/apps" search={{ tab: "discover" }}>
              {t("apps.browseOfficialApps")}
            </Link>
          </Button>
        </div>
      ) : (
        <>
          {oneAppHint ? <p className="text-[13px] text-muted-foreground [overflow-wrap:anywhere]">{oneAppHint}</p> : null}
          <ul className="flex flex-col gap-2">
            {orderedApps.map((app) => (
              <AppRow
                key={app.id}
                app={app}
                isDefault={data?.default_app === app.id}
                disabledForPlatform={!ready}
                disabledForJob={jobInProgress || startApp.isPending}
                activeAppHint={oneAppHint}
                onStart={() => startApp.request(app)}
                onStop={() => stopApp.mutate({ name: app.id })}
                onRepair={() =>
                  app.source.type === "git"
                    ? repairApp.mutate({ name: app.id }, { onSuccess: (data) => setRepairJob({ jobId: data.job.id, name: app.name }) })
                    : undefined
                }
                startPending={startApp.isPending && startApp.variables?.name === app.id}
                stopPending={stopApp.isPending && stopApp.variables?.name === app.id}
                rowError={
                  startApp.variables?.name === app.id
                    ? startApp.error
                    : stopApp.variables?.name === app.id
                      ? stopApp.error
                      : undefined
                }
              />
            ))}
          </ul>
        </>
      )}

      <AppStartDialogs start={startApp} />
      <AppJobDialog
        jobId={repairJob?.jobId ?? null}
        title={t("apps.jobDialogTitle", { name: repairJob?.name ?? "" })}
        onClose={() => setRepairJob(null)}
        onDone={() => { void refreshAppQueries(queryClient); }}
      />
      <AlertDialog
        open={resetDialogOpen}
        onOpenChange={(open) => {
          setResetDialogOpen(open);
          if (open) setResetLeftovers([]);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{ledgerDialogTitle}</AlertDialogTitle>
            <AlertDialogDescription>
              {ledgerDialogBody}
              {installedVersion == null ? (
                <span className="mt-2 block">{t("appData.resetWarningUnknown")}</span>
              ) : supportsAppData(installedVersion) ? (
                <span className="mt-2 block">{t("appData.resetWarning")}</span>
              ) : null}
            </AlertDialogDescription>
          </AlertDialogHeader>
          {resetLeftovers.length > 0 ? (
            <Alert variant="destructive">
              <AlertTitle>{t("apps.resetLeftoversTitle")}</AlertTitle>
              <AlertDescription className="flex flex-col gap-2">
                <span>{t("apps.resetLeftoversBody")}</span>
                <ul className="list-inside list-disc">{resetLeftovers.map((path) => <li key={path}>{path}</li>)}</ul>
              </AlertDescription>
            </Alert>
          ) : null}
          <ApiErrorAlert error={resetApps.error} />
          <AlertDialogFooter>
            <AlertDialogCancel disabled={resetApps.isPending}>{t("common.cancel")}</AlertDialogCancel>
            <Button variant="destructive" disabled={resetApps.isPending} onClick={() => resetApps.mutate()}>
              {ledgerDialogConfirm}
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}

function AppRow({
  app,
  isDefault,
  disabledForPlatform,
  disabledForJob,
  activeAppHint,
  onStart,
  onStop,
  onRepair,
  startPending,
  stopPending,
  rowError,
}: {
  app: AppSummary;
  isDefault: boolean;
  disabledForPlatform: boolean;
  disabledForJob: boolean;
  activeAppHint: string | undefined;
  onStart: () => void;
  onStop: () => void;
  onRepair: () => void;
  startPending: boolean;
  stopPending: boolean;
  rowError: unknown;
}) {
  const { t } = useTranslation();
  const canStart = app.status === "stopped" || app.status === "failed";
  const needsRepair = app.status === "needs_repair" || app.status === "broken";
  const startDisabledTitle = disabledForPlatform
    ? t("apps.platformActionDisabledTooltip")
    : disabledForJob
      ? t("apps.jobInProgressDisabledTooltip")
      : activeAppHint;

  return (
    <li className="relative flex flex-col gap-3 rounded-xl border border-border bg-card p-4 transition-colors hover:border-border-strong hover:bg-secondary/50 md:flex-row md:items-center md:gap-4">
      <span className="flex size-10 shrink-0 items-center justify-center rounded-lg bg-muted" aria-hidden>
        <Package className="size-5" />
      </span>
      <div className="flex min-w-0 flex-1 flex-col gap-1">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <Link
            to="/apps/$id"
            params={{ id: app.id }}
            className="min-w-0 truncate outline-none after:absolute after:inset-0 after:rounded-xl focus-visible:after:ring-2 focus-visible:after:ring-ring"
          >
            <AppTitle app={app} />
          </Link>
          <AppStatus status={app.status} />
        </div>
        <AppMetaLine app={app} isDefault={isDefault} />
        <AppFailedNotice app={app} />
        {app.missing_env && app.missing_env.length > 0 ? (
          <AppNotice tone="danger" action={<Link to="/apps/$id" params={{ id: app.id }}>{t("apps.addKey")}</Link>}>
            {t("apps.missingKeysBadge")}
          </AppNotice>
        ) : null}
        {app.credential_rejected ? <AppNotice tone="danger">{t("apps.credentialRejectedBadge")}</AppNotice> : null}
        {app.public_app_available === false ? (
          <AppNotice tone="muted">
            {app.source.legacy_official === "retired" ? t("apps.officialRetired") : t("apps.publicAppUnavailable")}
          </AppNotice>
        ) : null}
        <AppUpdateNotice app={app} />
        <DisplayFirmwareAlert firmware={app.display_firmware_managed ? app.display_firmware : null} />
        <ApiErrorAlert error={rowError} />
      </div>
      <div className="relative z-10 flex shrink-0 flex-wrap gap-2" title={canStart ? startDisabledTitle : undefined}>
        {app.status === "running" ? (
          <>
            {app.url ? <OpenAppButton url={app.url} /> : null}
            <Button variant="outline" onClick={onStop} disabled={stopPending}>
              {t("apps.stopButton")}
            </Button>
          </>
        ) : canStart ? (
          <Button variant="outline" onClick={onStart} disabled={startPending || disabledForPlatform || disabledForJob || activeAppHint !== undefined}>
            {t("apps.startButton")}
          </Button>
        ) : needsRepair ? (
          app.source.type === "git" && app.public_app_available !== false ? (
            (app.source.public_app_id || app.source.legacy_official) ? <Button variant="outline" asChild><Link to="/apps/$id" params={{ id: app.id }}>{t("apps.repairButton")}</Link></Button> : <Button variant="outline" onClick={onRepair} disabled={disabledForPlatform}>
              {t("apps.repairButton")}
            </Button>
          ) : (
            <Button variant="outline" asChild>
              <Link to="/apps/$id" params={{ id: app.id }}>
                {t("apps.repairButton")}
              </Link>
            </Button>
          )
        ) : null}
      </div>
    </li>
  );
}
