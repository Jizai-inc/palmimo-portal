import { useSyncExternalStore } from "react";

export interface BackgroundInstall {
  jobId: string;
  name: string;
}

let installs: readonly BackgroundInstall[] = [];
const listeners = new Set<() => void>();

function set(next: readonly BackgroundInstall[]) {
  installs = next;
  for (const listener of listeners) listener();
}

/** Hands a running install over to `BackgroundInstalls`, which reports its result once its progress dialog is closed. */
export function watchInstall(install: BackgroundInstall) {
  if (!installs.some(({ jobId }) => jobId === install.jobId)) set([...installs, install]);
}

export function unwatchInstall(jobId: string) {
  set(installs.filter((install) => install.jobId !== jobId));
}

export function useBackgroundInstalls(): readonly BackgroundInstall[] {
  return useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    () => installs,
  );
}
