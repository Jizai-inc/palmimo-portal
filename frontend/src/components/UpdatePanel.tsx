import { useQueryClient } from "@tanstack/react-query";
import type { TFunction } from "i18next";
import { Loader2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import {
  getGetStatusApiV1UpdateStatusGetQueryKey,
  getStatusApiV1UpdateStatusGet,
  useApplyApiV1UpdateApplyPost,
  useCheckApiV1UpdateCheckPost,
  useGetStatusApiV1UpdateStatusGet,
  useRollbackApiV1UpdateRollbackPost,
} from "@/api/generated/update/update";
import type { UpdateJobInfo, UpdateStatusResponse } from "@/api/generated/models";
import { PortalApiError } from "@/api/client";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { JobLinkNotice } from "@/components/JobLinkNotice";
import { PlatformUpdateCard } from "@/components/PlatformUpdateCard";
import { UpdateCardFrame, UpdateFact } from "@/components/UpdateCardFrame";
import { ProgressBar } from "@/components/ProgressBar";
import { useRetryCountdown } from "@/lib/useRetryCountdown";
import { Alert, AlertDescription } from "@/components/ui/alert";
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
import { formatCheckedAt, formatReleaseDate } from "@/lib/updateFormat";
import { JOB_REQUEST_TIMEOUT_MS, type JobLink, useElapsed, useJobLink } from "@/lib/useJobWatch";
import { cn } from "@/lib/utils";

/** How often to re-poll `update/status` while a job is running or restarting, per the spec. */
const JOB_POLL_INTERVAL_MS = 2_000;

/** A check is considered stale (and auto-fired on mount) once it is this old. */
const STALE_CHECK_SECONDS = 60 * 60;

/**
 * How long the restarting screen waits for the Portal to come back before showing recovery
 * guidance instead of "Restarting…" forever -- covers a process that crash-loops after
 * `restart_portal()` succeeds.
 */
const DEFAULT_RESTART_MAX_WAIT_MS = 10 * 60 * 1000;

/**
 * When this browser first observed the restart currently being waited on (keyed by
 * `job.restarting_at`) -- module-scoped, not component state, so it survives an `UpdatePanel`
 * unmount/remount and a user bouncing between screens can't indefinitely postpone the timeout.
 * The server's own 600s expiry (core/update.py) only runs inside `GET /update/status` handling
 * and at boot, so in a crash-loop this client-side timeout is the only path to the guidance.
 */
let restartObservation: { key: number | null; observedAtMs: number } | null = null;

/**
 * The release tag of the last job this page load saw in progress. Module-scoped, so it lasts
 * exactly as long as the bundle does: once that job is done, this page is running the old UI.
 */
let watchedTarget: string | null = null;

/** Module state above is process-lifetime; tests must reset it between cases. */
export function __resetRestartObservationForTests() {
  restartObservation = null;
  watchedTarget = null;
}

/** Test-only: lets a test assert the observation was rekeyed on a new restart, not just inferred from timing. */
export function __getRestartObservationForTests() {
  return restartObservation;
}

type DialogKind = "update" | "rollback" | null;

/**
 * Resolves an `Updater.apply` step name to its translated label via explicit `t("update.step…")`
 * calls -- a table lookup would be invisible to the i18n-parity scan (`test_i18n_parity.py`),
 * which only recognizes literal `t(...)` calls; see `src/lib/navLabels.ts` for the same pattern.
 */
function stepLabel(t: TFunction, step: string | null): string {
  switch (step) {
    case "fetch":
      return t("update.stepFetch");
    case "assets":
      return t("update.stepAssets");
    case "checkout":
      return t("update.stepCheckout");
    case "sync":
      return t("update.stepSync");
    case "install-assets":
      return t("update.stepInstallAssets");
    case "restart":
      return t("update.stepRestart");
    case "start":
      return t("update.stepStart");
    default:
      return step ?? "";
  }
}

/** The automatic on-mount check's 429 is not something the operator asked for, so it stays silent. */
function isRateLimit(error: unknown): boolean {
  return error instanceof PortalApiError && error.status === 429;
}

/**
 * The update screen's logic (see routes/settings.update.tsx). Free of
 * router hooks -- `onReload` is the only reach-out to routing/reloading.
 */
export function UpdatePanel({
  onReload = () => window.location.reload(),
  restartMaxWaitMs = DEFAULT_RESTART_MAX_WAIT_MS,
}: {
  /** Loads the new bundle and re-runs the auth gate, which sends a signed-out browser to login and back here. */
  onReload?: () => void;
  /** Injectable so tests do not have to wait out the real 10-minute default. */
  restartMaxWaitMs?: number;
}) {
  const [dialogKind, setDialogKind] = useState<DialogKind>(null);
  const [restartTimedOut, setRestartTimedOut] = useState(false);
  const hasAutoCheckedRef = useRef(false);
  const [manualCheck, setManualCheck] = useState(false);
  const queryClient = useQueryClient();
  const statusQueryKey = getGetStatusApiV1UpdateStatusGetQueryKey();

  // Write each apply/rollback response straight into the status query's cache so a job
  // that just moved to "running"/"restarting" is visible immediately; `refetchType: "none"`
  // only marks the entry stale rather than forcing an immediate refetch that could race this
  // write and clobber it with a stale read.
  function adoptStatus(data: UpdateStatusResponse) {
    queryClient.setQueryData(statusQueryKey, data);
    void queryClient.invalidateQueries({ queryKey: statusQueryKey, refetchType: "none" });
  }

  const { data: status, error: statusError, dataUpdatedAt, isFetching, refetch } = useGetStatusApiV1UpdateStatusGet({
    query: {
      queryFn: () => getStatusApiV1UpdateStatusGet({ signal: AbortSignal.timeout(JOB_REQUEST_TIMEOUT_MS) }),
      refetchInterval: (query) => {
        const jobState = query.state.data?.job.state;
        return jobState === "running" || jobState === "restarting" ? JOB_POLL_INTERVAL_MS : false;
      },
      refetchIntervalInBackground: true,
      networkMode: "always",
    },
  });

  const check = useCheckApiV1UpdateCheckPost({
    mutation: {
      onSuccess: adoptStatus,
    },
  });
  const apply = useApplyApiV1UpdateApplyPost({
    mutation: {
      onSuccess: (data) => {
        adoptStatus(data);
        setDialogKind(null);
      },
      onError: () => setDialogKind(null),
    },
  });
  const rollback = useRollbackApiV1UpdateRollbackPost({
    mutation: {
      onSuccess: (data) => {
        adoptStatus(data);
        setDialogKind(null);
      },
      onError: () => setDialogKind(null),
    },
  });

  // Auto-check once on mount when the last check is missing or stale; never
  // again even if this first check fails or is rate-limited.
  useEffect(() => {
    if (hasAutoCheckedRef.current || status === undefined) {
      return;
    }
    hasAutoCheckedRef.current = true;
    const stale = status.checked_at === null || Date.now() / 1000 - status.checked_at > STALE_CHECK_SECONDS;
    if (stale) {
      setManualCheck(false);
      check.mutate(undefined, { onError: () => undefined });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [status]);

  const job = status?.job;

  const jobActive = job?.state === "running" || job?.state === "restarting";
  const link = useJobLink({ running: jobActive, dataUpdatedAt, error: statusError });
  const elapsed = useElapsed(jobActive ? `update:${job.started_at}` : null);

  const activeTarget = jobActive ? job.target : null;
  useEffect(() => {
    if (activeTarget !== null) watchedTarget = activeTarget;
  }, [activeTarget]);

  // Restart-wait timeout, covering a crash-loop where the Portal never comes back to
  // report the job done. Anchored to *this browser's* clock (`restartObservation`),
  // not `job.restarting_at` (a device epoch timestamp): the Pi has no RTC, so right after boot,
  // before NTP settles, its clock can be minutes off from the browser's -- a device clock
  // behind the browser would fire this guidance immediately on a healthy restart, one ahead
  // would silently extend the wait. The budget only resets when `job.restarting_at` changes
  // (a genuinely new restart), and leaves `restartObservation` untouched while `job` is
  // undefined rather than treating "unknown" as "not restarting".
  useEffect(() => {
    if (job === undefined) {
      return undefined;
    }
    if (job.state !== "restarting") {
      restartObservation = null;
      setRestartTimedOut(false);
      return undefined;
    }
    const key = job.restarting_at ?? null;
    if (restartObservation === null || restartObservation.key !== key) {
      restartObservation = { key, observedAtMs: Date.now() };
      // Reset in lockstep with rekeying, not just when leaving "restarting": two restarting
      // polls with no intermediate state would otherwise re-arm while showing stale guidance.
      setRestartTimedOut(false);
    }
    const remainingMs = restartObservation.observedAtMs + restartMaxWaitMs - Date.now();
    if (remainingMs <= 0) {
      setRestartTimedOut(true);
      return undefined;
    }
    const timeoutId = setTimeout(() => setRestartTimedOut(true), remainingMs);
    return () => clearTimeout(timeoutId);
    // `job` is deliberately not a dep: it's a fresh object on every poll even when
    // `state`/`restarting_at` are unchanged, which would needlessly re-arm the timer.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [job?.state, job?.restarting_at, restartMaxWaitMs]);

  if (!status) {
    return <ApiErrorAlert error={statusError} />;
  }

  return (
    <div className="flex flex-col gap-4">
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2 md:items-stretch">
        <PlatformUpdateCard
          installedPortalVersion={status.installed.tag ?? undefined}
          portalUpdateRunning={jobActive}
        />
        <UpdateCard
          status={status}
          job={job as UpdateJobInfo}
          dialogKind={dialogKind}
          setDialogKind={setDialogKind}
          checkPending={check.isPending}
          checkError={!manualCheck && isRateLimit(check.error) ? null : check.error}
          onCheckNow={() => {
            setManualCheck(true);
            check.mutate(undefined, { onError: () => undefined });
          }}
          onConfirmUpdate={() => status.latest && apply.mutate({ data: { tag: status.latest.tag } })}
          onRetry={() => job?.target && apply.mutate({ data: { tag: job.target } })}
          applyPending={apply.isPending}
          applyError={apply.error}
          restartTimedOut={restartTimedOut}
          link={link}
          elapsed={elapsed}
          checkingLink={isFetching}
          onCheckLink={() => void refetch()}
          onReload={onReload}
        />
      </div>
      {/* previous_tag can coincide with installed.tag after a retry; hide rather than show a no-op rollback. */}
      {status.previous_tag && status.previous_tag !== status.installed.tag ? (
        <RollbackCard
          previousTag={status.previous_tag}
          dialogKind={dialogKind}
          setDialogKind={setDialogKind}
          onConfirmRollback={() => rollback.mutate(undefined)}
          rollbackPending={rollback.isPending}
          rollbackError={rollback.error}
        />
      ) : null}
    </div>
  );
}

function UpdateCard({
  status,
  job,
  dialogKind,
  setDialogKind,
  checkPending,
  checkError,
  onCheckNow,
  onConfirmUpdate,
  onRetry,
  applyPending,
  applyError,
  restartTimedOut,
  link,
  elapsed,
  checkingLink,
  onCheckLink,
  onReload,
}: {
  status: UpdateStatusResponse;
  job: UpdateJobInfo;
  dialogKind: DialogKind;
  setDialogKind: (kind: DialogKind) => void;
  checkPending: boolean;
  checkError: unknown;
  onCheckNow: () => void;
  onConfirmUpdate: () => void;
  onRetry: () => void;
  applyPending: boolean;
  applyError: unknown;
  restartTimedOut: boolean;
  link: JobLink;
  elapsed: string;
  checkingLink: boolean;
  onCheckLink: () => void;
  onReload: () => void;
}) {
  const checkErrorShown = useRetryCountdown(checkError);
  const { t } = useTranslation();

  const jobActive = job.state === "running" || job.state === "restarting";
  // The checkout step already moves `installed` to the new tag, so `update_available` turns false mid-update.
  const title =
    jobActive && job.target
      ? t("update.installingTitle", { tag: job.target })
      : status.update_available
        ? t("update.newVersionAvailable")
        : status.latest !== null
          ? t("update.upToDate")
          : checkPending
            ? t("update.checkingTitle")
            : t("update.checkFailedTitle");
  // While restarting, silence is expected; the restart timeout below covers it.
  const showLinkNotice = link === "session-ended" || (job.state === "running" && link !== "ok");

  return (
    <>
      <UpdateCardFrame
      eyebrow={t("dashboard.portalLabel")}
      title={
        <span className="flex items-center gap-2">
          {checkPending && status.latest === null ? <Loader2 className="size-4 animate-spin text-muted-foreground" aria-hidden /> : null}
          {title}
        </span>
      }
      description={t("update.portalDescription")}
      badge={status.latest ? <Badge variant="outline">{status.latest.tag}</Badge> : null}
      facts={
        <>
          <UpdateFact label={t("update.installedVersionLabel")}>
            <span className="font-mono">{status.installed.tag ?? status.installed.commit ?? "—"}</span>
          </UpdateFact>
          <UpdateFact label={t("update.latestReleaseLabel")}>
            {status.latest ? `${status.latest.tag} (${formatReleaseDate(status.latest.published_at)})` : "—"}
          </UpdateFact>
          <UpdateFact label={t("update.lastCheckedLabel")}>{formatCheckedAt(status.checked_at)}</UpdateFact>
        </>
      }
      status={
        <>
          {showLinkNotice ? (
            <JobLinkNotice link={link} checking={checkingLink} onCheckAgain={onCheckLink} onLogIn={onReload} />
          ) : job.state === "running" ? (
            <div className="flex flex-col gap-2 rounded-lg bg-muted p-3">
              <p className="text-sm">{t("update.progressLabel", { step: stepLabel(t, job.step) })}</p>
              <ProgressBar label={t("common.inProgress")} />
              <p className="text-xs text-muted-foreground">{t("common.elapsed", { time: elapsed })}</p>
            </div>
          ) : job.state === "restarting" && restartTimedOut ? (
            <div className="flex flex-col gap-2">
              <Alert variant="destructive">
                <AlertDescription>{t("update.restartTimedOut")}</AlertDescription>
              </Alert>
              <Button variant="outline" className="w-fit" onClick={onReload}>
                {t("update.reopenPortalButton")}
              </Button>
            </div>
          ) : job.state === "restarting" ? (
            <div className="flex flex-col gap-2 rounded-lg bg-muted p-3">
              <p className="text-sm font-medium">{t("update.restartingTitle")}</p>
              <p className="text-sm text-muted-foreground">{t("update.restartingBody")}</p>
              <ProgressBar label={t("common.inProgress")} />
              <p className="text-xs text-muted-foreground">{t("common.elapsed", { time: elapsed })}</p>
            </div>
          ) : job.state === "failed" ? (
            <div className="flex flex-col gap-2">
              <Alert variant="destructive">
                <AlertDescription>
                  {t("update.failedTitle")}
                  {job.step ? ` (${stepLabel(t, job.step)})` : ""}
                  {job.error ? `: ${job.error}` : ""}
                </AlertDescription>
              </Alert>
              {status.retry_available ? (
                <Button variant="outline" className="w-fit" onClick={onRetry} disabled={applyPending}>
                  {t("update.retryButton")}
                </Button>
              ) : null}
            </div>
          ) : job.state === "done" ? (
            <div className="flex flex-col gap-3">
              <Alert>
                <AlertDescription>
                  <p>{t("update.doneMessage", { target: job.target ?? "" })}</p>
                  {job.target !== null && job.target === watchedTarget ? <p>{t("update.reloadHint")}</p> : null}
                </AlertDescription>
              </Alert>
              {job.target !== null && job.target === watchedTarget ? (
                <Button className="w-fit" onClick={onReload}>
                  {t("update.reloadButton")}
                </Button>
              ) : null}
            </div>
          ) : null}

          {/* A manual "Check now" failure must be visible; 429 stays silent, matching auto-check. */}
          <ApiErrorAlert error={checkErrorShown} />
          <ApiErrorAlert error={applyError} />
        </>
      }
      footer={
        <>
          {status.latest ? (
            <Button
              className={cn("flex-1 md:flex-initial")}
              disabled={
                (!status.update_available && !status.retry_available) || applyPending || jobActive
              }
              onClick={() => setDialogKind("update")}
            >
              {t("update.updateButton", { tag: status.latest.tag })}
            </Button>
          ) : null}
          {status.latest ? (
            <Button variant="outline" asChild>
              <a href={status.latest.html_url} target="_blank" rel="noreferrer">
                {t("update.releaseNotesButton")}
              </a>
            </Button>
          ) : null}
          <Button variant="ghost" onClick={onCheckNow} disabled={checkPending}>
            {t("update.checkNowButton")}
          </Button>
        </>
      }
    />
      <AlertDialog open={dialogKind === "update"} onOpenChange={(open) => !open && setDialogKind(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("update.updateDialogTitle", { tag: status.latest?.tag ?? "" })}</AlertDialogTitle>
            <AlertDialogDescription>{t("update.notes")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={applyPending}>{t("common.cancel")}</AlertDialogCancel>
            <Button disabled={applyPending} onClick={onConfirmUpdate}>
              {t("update.updateDialogConfirm")}
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}

function RollbackCard({
  previousTag,
  dialogKind,
  setDialogKind,
  onConfirmRollback,
  rollbackPending,
  rollbackError,
}: {
  previousTag: string;
  dialogKind: DialogKind;
  setDialogKind: (kind: DialogKind) => void;
  onConfirmRollback: () => void;
  rollbackPending: boolean;
  rollbackError: unknown;
}) {
  const { t } = useTranslation();

  return (
    <section className="flex flex-col gap-3 rounded-xl border border-border bg-card p-5">
      <h2 className="text-[15px] font-semibold">{t("update.rollbackTitle")}</h2>
      <dl className="flex flex-col gap-2 text-sm">
        <KvRow label={t("update.previousVersionLabel")} value={previousTag} />
      </dl>
      <p className="text-xs text-muted-foreground">{t("update.rollbackNote")}</p>
      <ApiErrorAlert error={rollbackError} />
      <Button variant="outline" className="w-fit" disabled={rollbackPending} onClick={() => setDialogKind("rollback")}>
        {t("update.rollbackButton", { tag: previousTag })}
      </Button>

      <AlertDialog open={dialogKind === "rollback"} onOpenChange={(open) => !open && setDialogKind(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("update.rollbackDialogTitle", { tag: previousTag })}</AlertDialogTitle>
            <AlertDialogDescription>{t("update.rollbackNote")}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={rollbackPending}>{t("common.cancel")}</AlertDialogCancel>
            <Button disabled={rollbackPending} onClick={onConfirmRollback}>
              {t("update.rollbackDialogConfirm")}
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </section>
  );
}

function KvRow({ label, value }: { label: string; value: string | null | undefined }) {
  return (
    <div className="flex items-center justify-between gap-2">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="font-medium">{value ?? "—"}</dd>
    </div>
  );
}
