import { PortalApiError } from "@/api/client";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { getGetAppApiV1AppsNameGetQueryKey, getListAppsApiV1AppsGetQueryKey, useStartAppEndpointApiV1AppsNameStartPost } from "@/api/generated/apps/apps";
import type { AppJobInfo, AppSummary } from "@/api/generated/models";
import { getGetPlatformApiV1PlatformGetQueryKey, useGetPlatformApiV1PlatformGet } from "@/api/generated/platform/platform";
import { getGetStatusApiV1SystemStatusGetQueryKey } from "@/api/generated/system/system";

export type StartableApp = Pick<AppSummary, "id" | "name" | "display_firmware" | "display_firmware_managed" | "display_assets">;

function isUnconfirmedSwitch(error: unknown) {
  return error instanceof PortalApiError && error.status === 409 && error.code === "display_firmware_switch_unconfirmed";
}

export function useAppStart(apps: StartableApp[]) {
  const client = useQueryClient();
  const { data: platform, error: platformError, refetch: refetchPlatform } = useGetPlatformApiV1PlatformGet(undefined, {
    query: { enabled: apps.some((app) => app.display_firmware_managed) },
  });
  const [confirmation, setConfirmation] = useState<{ app: StartableApp; unknown: boolean } | null>(null);
  const [confirmationVisible, setConfirmationVisible] = useState(false);
  const [jobVisible, setJobVisible] = useState(false);
  const [job, setJob] = useState<{ id: string; app: StartableApp } | null>(null);
  const inFlight = useRef(false);
  const requestedApp = useRef<StartableApp | null>(null);
  const refresh = (id: string) => {
    for (const queryKey of [
      getListAppsApiV1AppsGetQueryKey(), getGetAppApiV1AppsNameGetQueryKey(id),
      getGetStatusApiV1SystemStatusGetQueryKey(), getGetPlatformApiV1PlatformGetQueryKey(),
    ]) {
      void client.invalidateQueries({ queryKey });
    }
  };
  const mutation = useStartAppEndpointApiV1AppsNameStartPost({ mutation: {
    onSuccess: (data, { name }) => {
      setConfirmationVisible(false);
      setJob({ id: data.job.id, app: requestedApp.current ?? { id: name, name } });
      setJobVisible(true);
      refresh(name);
    },
    onError: async (error, { name }) => {
      if (isUnconfirmedSwitch(error)) {
        const app = requestedApp.current;
        const latest = await refetchPlatform();
        if (app) {
          const desired = latest.isError ? null : latest.data?.display_firmware_desired;
          setConfirmation({ app, unknown: desired == null || Number(app.display_firmware) === desired });
          setConfirmationVisible(true);
        }
        return;
      }
      if (error instanceof PortalApiError && (error.code === "display_assets_pending" || error.code === "display_assets_unavailable")) {
        refresh(name);
      }
    },
    onSettled: () => { inFlight.current = false; },
  } });
  const { error, reset, variables } = mutation;
  const assetState = apps.find((app) => app.id === variables?.name)?.display_assets?.state;
  useEffect(() => {
    if (error instanceof PortalApiError && error.code.startsWith("display_assets_")
      && assetState !== requestedApp.current?.display_assets?.state) reset();
  }, [assetState, error, reset]);

  const launch = (app: StartableApp, confirmed = false) => {
    if (inFlight.current) return;
    inFlight.current = true;
    requestedApp.current = apps.find((current) => current.id === app.id) ?? app;
    mutation.mutate({ name: app.id, data: confirmed ? { confirm_display_firmware_switch: true } : undefined });
  };
  return {
    ...mutation,
    error: isUnconfirmedSwitch(error) ? null : error,
    job,
    jobVisible,
    confirmation,
    confirmationVisible,
    request: (app: StartableApp) => {
      if (inFlight.current) return;
      mutation.reset();
      const need = app.display_firmware;
      const desired = platformError ? null : platform?.display_firmware_desired;
      if (app.display_firmware_managed && Number(need) !== desired) {
        setConfirmation({ app, unknown: desired == null });
        setConfirmationVisible(true);
      } else {
        launch(app);
      }
    },
    confirm: () => { if (confirmation && confirmationVisible) launch(confirmation.app, true); },
    cancel: () => setConfirmationVisible(false),
    closeJob: () => setJobVisible(false),
    finish: (result: AppJobInfo) => {
      const appId = result.app_id ?? job?.app.id;
      if (appId) refresh(appId);
      if (result.id === job?.id && (result.warning || result.state === "failed")) setJobVisible(true);
    },
  };
}
