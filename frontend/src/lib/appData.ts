import type { TFunction } from "i18next";

import { PortalApiError } from "@/api/client";
import type { AppDataUsageResponse } from "@/api/generated/models";
import { formatBytes } from "@/lib/formatBytes";

const APP_DATA_PLATFORM_VERSION = 14;

/** Match the path components and Unicode categories accepted by is_app_data_path. */
export function isAppDataPath(path: string): boolean {
  return path === "" || (!/[\p{Cc}\p{Cs}]/u.test(path) &&
    path.split("/").every((part) => part !== "" && part !== "." && part !== ".."));
}

export function supportsAppData(installedVersion: number | null | undefined): boolean {
  return (installedVersion ?? 0) >= APP_DATA_PLATFORM_VERSION;
}

export function isAppDataAppMissing(error: unknown): error is PortalApiError {
  return error instanceof PortalApiError && error.status === 404 && error.code === "app_not_found";
}

export function formatAppDataUsage(t: TFunction, locale: string, usage: AppDataUsageResponse) {
  const size = formatBytes(usage.bytes, locale);
  const incomplete = usage.truncated || usage.unreadable_dirs > 0;
  const used = incomplete ? t("appData.usageAtLeast", { size }) : t("appData.usage", { size });
  const files = incomplete ? t("appData.filesAtLeast", { count: usage.files }) : t("appData.files", { count: usage.files });
  return t("appData.usageSummary", { used, files });
}
