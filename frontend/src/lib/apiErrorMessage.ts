import type { TFunction } from "i18next";

import { PortalApiError } from "@/api/client";

export function displayAssetsUnavailableMessage(
  t: TFunction, kind: unknown, reason: unknown, source: unknown,
): string {
  const recovery = kind === "capacity"
    ? t("display.assets.recoverCapacity")
    : source === "git" ? t("display.assets.recoverGit") : t("display.assets.recoverZip");
  return [t("errors.display_assets_unavailable"), typeof reason === "string" ? reason : null, recovery]
    .filter(Boolean).join(" ");
}

/**
 * Resolves a {@link PortalApiError}'s machine-readable `code` through `errors.<code>` in the
 * active locale -- the backend returns only the code, never a sentence. Any other error is a
 * request that never reached the backend (AP torn down mid-request, a plain `TypeError` from
 * `fetch`) and gets the generic network-error message.
 */
export function apiErrorMessage(t: TFunction, error: unknown): string {
  if (error instanceof PortalApiError && error.code === "display_assets_unavailable") {
    const { kind, reason, source_type } = error.params;
    return displayAssetsUnavailableMessage(t, kind, reason, source_type);
  }
  return error instanceof PortalApiError
    ? t(`errors.${error.code}`, { ...error.params, defaultValue: t("errors.http_error") })
    : t("common.networkError");
}
