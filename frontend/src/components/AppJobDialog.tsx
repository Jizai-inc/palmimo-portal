import { useEffect } from "react";
import { useTranslation } from "react-i18next";

import { getJobApiV1AppsJobsJobIdGet, useGetJobApiV1AppsJobsJobIdGet } from "@/api/generated/apps/apps";
import { PortalApiError } from "@/api/client";
import type { AppJobInfo } from "@/api/generated/models";
import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { JobLinkNotice } from "@/components/JobLinkNotice";
import { ProgressBar } from "@/components/ProgressBar";
import { appJobStepLabel } from "@/lib/appStatus";
import { JOB_REQUEST_TIMEOUT_MS, useElapsed, useJobLink } from "@/lib/useJobWatch";

/** How often to re-poll a running app job (design doc 3.7's log-poll cadence applies to jobs too). */
const JOB_POLL_INTERVAL_MS = 1_000;

function isJobUnknown(error: unknown): boolean {
  return error instanceof PortalApiError && error.code === "job_not_found";
}

/**
 * The app job-progress modal (design doc 3.7): polls `GET /apps/jobs/{id}`
 * while the job is running, shows the current step, and calls {@link onDone}/{@link onFailed}
 * once it settles. Closing the dialog (via {@link onClose}) does not cancel the job -- the note
 * under the progress bar says so explicitly, since there is no cancel endpoint.
 */
export function AppJobDialog({
  jobId,
  open = true,
  title,
  completedMessage,
  visible = true,
  onClose,
  onDone,
  onFailed,
}: {
  jobId: string | null;
  open?: boolean;
  title: string;
  completedMessage?: string;
  visible?: boolean;
  onClose: (completed?: AppJobInfo) => void;
  /** Called once, the first render the job is observed `done`. */
  onDone: (job: AppJobInfo) => void;
  /** Called once, the first render the job is observed `failed`. */
  onFailed?: (job: AppJobInfo) => void;
}) {
  const { t } = useTranslation();
  const { data: job, error, dataUpdatedAt, isFetching, refetch } = useGetJobApiV1AppsJobsJobIdGet(jobId ?? "", {
    query: {
      enabled: jobId !== null,
      queryFn: () => getJobApiV1AppsJobsJobIdGet(jobId ?? "", { signal: AbortSignal.timeout(JOB_REQUEST_TIMEOUT_MS) }),
      // A 404 is terminal, but any other failed poll must not stop the next one: the job runs on
      // regardless, and react-query keeps its last "running" data around.
      refetchInterval: (query) => {
        if (isJobUnknown(query.state.error)) return false;
        const state = query.state.data?.state;
        return state === undefined || state === "running" ? JOB_POLL_INTERVAL_MS : false;
      },
      refetchIntervalInBackground: true,
      networkMode: "always",
    },
  });
  const jobUnknown = isJobUnknown(error);
  const running = jobId !== null && !jobUnknown && (job === undefined || job.state === "running");
  const link = useJobLink({ running, dataUpdatedAt, error });
  const elapsed = useElapsed(running ? jobId : null);

  // Fires once per job reaching "done"/"failed" (keyed on the job's own id, not just `state`, so
  // a second job reusing this same dialog instance fires again).
  useEffect(() => {
    if (job?.state === "done") {
      onDone(job);
    } else if (job?.state === "failed") {
      onFailed?.(job);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [job?.id, job?.state]);

  const close = () => onClose(job?.state === "done" ? job : undefined);
  return (
    <AlertDialog open={jobId !== null && open && visible} onOpenChange={(open) => !open && close()}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>{title}</AlertDialogTitle>
        </AlertDialogHeader>
        {jobUnknown ? (
          <Alert variant="destructive">
            <AlertDescription>{t("apps.jobUnknown")}</AlertDescription>
          </Alert>
        ) : job?.state === "failed" ? (
          <Alert variant="destructive">
            <AlertDescription>
              {job.step ? `${appJobStepLabel(t, job.step)}: ` : ""}
              {job.error_code
                ? t(`errors.${job.error_code}`, { detail: job.error, defaultValue: job.error ?? t("errors.install_failed") })
                : (job.error ?? t("errors.install_failed"))}
            </AlertDescription>
          </Alert>
        ) : job?.state === "done" ? (
          <div className="flex flex-col gap-3">
            <p role="status" className="text-sm">{completedMessage ?? t("apps.jobCompleted")}</p>
            {job.warning ? <Alert><AlertDescription>{t("display.firmware.unavailable")}</AlertDescription></Alert> : null}
            {job.error ? (
              <Alert className="border-warning-border bg-warning-soft text-warning-foreground">
                <AlertTitle>{t("apps.jobCleanupWarning")}</AlertTitle>
                <AlertDescription className="[overflow-wrap:anywhere]">{job.error}</AlertDescription>
              </Alert>
            ) : null}
          </div>
        ) : link !== "ok" ? (
          <JobLinkNotice
            link={link}
            checking={isFetching}
            onCheckAgain={() => void refetch()}
            onLogIn={() => window.location.reload()}
          />
        ) : (
          <div className="flex flex-col gap-2">
            <p role="status" className="text-sm">{appJobStepLabel(t, job?.step ?? null)}</p>
            <ProgressBar label={t("common.inProgress")} />
            <p className="text-xs text-muted-foreground">{t("common.elapsed", { time: elapsed })}</p>
            {job?.kind === "install" || job?.kind === "update" ? (
              <p className="text-xs text-muted-foreground">{t("apps.jobLargeAppHint")}</p>
            ) : null}
          </div>
        )}
        {/* Nothing left to cancel once the job has settled (or was never found) -- the note only
            applies while it is still running. */}
        {!jobUnknown && job?.state !== "done" && job?.state !== "failed" ? (
          <p className="text-xs text-muted-foreground">{t("apps.jobDialogCloseNote")}</p>
        ) : null}
        <AlertDialogFooter>
          <Button variant="outline" onClick={close}>
            {t("apps.jobClose")}
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
