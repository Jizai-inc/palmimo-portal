import { getJobApiV1AppsJobsJobIdGet, useGetJobApiV1AppsJobsJobIdGet } from "@/api/generated/apps/apps";
import { PortalApiError } from "@/api/client";
import { JOB_REQUEST_TIMEOUT_MS } from "@/lib/useJobWatch";

/** How often to re-poll a running app job (design doc 3.7's log-poll cadence applies to jobs too). */
const JOB_POLL_INTERVAL_MS = 1_000;

function isJobUnknown(error: unknown): boolean {
  return error instanceof PortalApiError && error.code === "job_not_found";
}

/** Polls `GET /apps/jobs/{id}` until the job settles or the Portal no longer knows it. */
export function useAppJob(jobId: string | null) {
  const query = useGetJobApiV1AppsJobsJobIdGet(jobId ?? "", {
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
  const jobUnknown = isJobUnknown(query.error);
  const running = jobId !== null && !jobUnknown && (query.data === undefined || query.data.state === "running");
  return { ...query, jobUnknown, running };
}
