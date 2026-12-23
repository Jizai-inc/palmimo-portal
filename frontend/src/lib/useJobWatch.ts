import { useEffect, useState } from "react";

import { PortalApiError } from "@/api/client";

/** Bounds each job poll: a request to a device that dropped off the network can otherwise hang and block every later poll. */
export const JOB_REQUEST_TIMEOUT_MS = 10_000;

const TICK_MS = 1_000;
const RECONNECTING_AFTER_MS = 8_000;
const LOST_AFTER_MS = 2 * 60 * 1000;

export type JobLink = "ok" | "reconnecting" | "lost" | "session-ended";

/**
 * Whether this page still hears from a running job. Silence is counted in ticks since the last
 * successful poll, not wall-clock time, so a throttled background tab or a sleeping laptop does
 * not come back to a false "lost".
 */
export function useJobLink({
  running,
  dataUpdatedAt,
  error,
}: {
  running: boolean;
  dataUpdatedAt: number;
  error: unknown;
}): JobLink {
  const [silence, setSilence] = useState({ since: dataUpdatedAt, ms: 0 });

  useEffect(() => {
    if (!running) return undefined;
    const intervalId = setInterval(
      () => setSilence((last) => ({ since: dataUpdatedAt, ms: (last.since === dataUpdatedAt ? last.ms : 0) + TICK_MS })),
      TICK_MS,
    );
    return () => clearInterval(intervalId);
  }, [running, dataUpdatedAt]);

  if (!running) return "ok";
  if (error instanceof PortalApiError && error.code === "not_authenticated") return "session-ended";
  const silentMs = silence.since === dataUpdatedAt ? silence.ms : 0;
  if (silentMs >= LOST_AFTER_MS) return "lost";
  return silentMs >= RECONNECTING_AFTER_MS ? "reconnecting" : "ok";
}

const firstSeenMs = new Map<string, number>();

/**
 * How long this page has watched the job named by `key`, as `m:ss`. Uses the browser's clock, not
 * the job's `started_at`: the Pi has no RTC. Module-scoped so leaving the screen does not reset it.
 */
export function useElapsed(key: string | null): string {
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    if (key === null) return undefined;
    if (!firstSeenMs.has(key)) firstSeenMs.set(key, Date.now());
    const intervalId = setInterval(() => setNowMs(Date.now()), TICK_MS);
    return () => clearInterval(intervalId);
  }, [key]);

  const startMs = key === null ? undefined : firstSeenMs.get(key);
  const seconds = startMs === undefined ? 0 : Math.max(0, Math.floor((nowMs - startMs) / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}
