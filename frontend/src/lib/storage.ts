import type { TFunction } from "i18next";

import type { SystemStatus } from "@/api/generated/models";
import { formatBytes } from "@/lib/formatBytes";

/** The device is almost full: updates and installs may start failing. */
export const LOW_DISK_BYTES = 1_000_000_000;

/** An app with machine-learning dependencies can take over 3 GB, so warn before installing below this. */
export const INSTALL_LOW_DISK_BYTES = 4_000_000_000;

export function formatFreeStorage(t: TFunction, locale: string, status: Pick<SystemStatus, "disk_free_bytes" | "disk_total_bytes">): string {
  return t("storage.freeOfTotal", {
    free: formatBytes(status.disk_free_bytes, locale),
    total: formatBytes(status.disk_total_bytes, locale),
  });
}
