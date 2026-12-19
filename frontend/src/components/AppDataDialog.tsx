import { CatchBoundary } from "@tanstack/react-router";
import { X } from "lucide-react";
import { lazy, Suspense, useState } from "react";
import { useTranslation } from "react-i18next";

import type { PortalApiError } from "@/api/client";
import {
  useGetAppApiV1AppsNameGet,
  useGetAppDataEntriesApiV1AppsIdDataEntriesGet,
  useGetAppDataUsageApiV1AppsIdDataUsageGet,
} from "@/api/generated/apps/apps";
import { useGetPlatformApiV1PlatformGet } from "@/api/generated/platform/platform";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { formatAppDataUsage, isAppDataAppMissing, supportsAppData } from "@/lib/appData";

const AppDataWorkspace = lazy(() => import("@/components/AppDataWorkspace"));

export function AppDataDialog({ id, path, onSelect, onClose }: {
  id: string;
  path: string;
  onSelect: (path: string) => void;
  onClose: () => void;
}) {
  const { t, i18n } = useTranslation();
  const [missing, setMissing] = useState<PortalApiError | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const platform = useGetPlatformApiV1PlatformGet();
  const app = useGetAppApiV1AppsNameGet(id);
  const supported = platform.data !== undefined && supportsAppData(platform.data.installed_version);
  const enabled = supported && !platform.error && !isAppDataAppMissing(app.error);
  const usage = useGetAppDataUsageApiV1AppsIdDataUsageGet(id, { query: { enabled } });
  const listing = useGetAppDataEntriesApiV1AppsIdDataEntriesGet(id, { path: "" }, {
    query: {
      enabled: enabled && usage.data?.available === true && !usage.error,
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
    },
  });
  const error = missing ?? app.error ?? platform.error ?? usage.error ?? listing.error;
  const needsPlatform = unavailable || (platform.data && !supported) ||
    usage.data?.available === false || listing.data?.available === false;
  const loading = !app.data || !usage.data || !listing.data || listing.isFetching;

  function refresh() {
    setMissing(null);
    setUnavailable(false);
    void usage.refetch();
    if (listing.data || listing.error) void listing.refetch();
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open) onClose(); }}>
      <DialogContent className="inset-[16px] flex min-h-0 flex-col overflow-hidden">
        <header className="flex shrink-0 flex-wrap items-center gap-x-3.5 gap-y-2 border-b border-border px-4 py-2">
          <DialogTitle className="min-w-0 text-base font-bold [overflow-wrap:anywhere]">
            {t("appData.dialogTitle", { name: app.data?.name ?? id })}
          </DialogTitle>
          {!error && !needsPlatform && usage.data ? (
            <p className="text-sm text-muted-foreground">{formatAppDataUsage(t, i18n.language, usage.data)}</p>
          ) : null}
          <div className="ml-auto flex gap-2">
            {enabled && !isAppDataAppMissing(error) ? (
              <Button variant="outline" size="sm" className="border-muted-foreground focus-visible:ring-foreground" disabled={usage.isFetching || listing.isFetching} onClick={refresh}>
                {t("appData.refresh")}
              </Button>
            ) : null}
            <DialogClose asChild>
              <Button variant="ghost" size="icon" aria-label={t("common.close")}><X aria-hidden="true" /></Button>
            </DialogClose>
          </div>
        </header>
        <DialogDescription className="shrink-0 px-4 py-2">{t("appData.writeNote")}</DialogDescription>
        {error ? <div className="p-4"><ApiErrorAlert error={error} /></div> : needsPlatform ? (
          <p className="p-4 text-sm text-muted-foreground">{t("appData.needsPlatform")}</p>
        ) : loading ? (
          <p role="status" className="p-4 text-sm text-muted-foreground">{t("common.loading")}</p>
        ) : (
          <CatchBoundary getResetKey={() => id} errorComponent={AppDataLoadError}>
            <Suspense fallback={<p role="status" className="p-4 text-sm text-muted-foreground">{t("common.loading")}</p>}>
              <AppDataWorkspace
                key={listing.dataUpdatedAt}
                id={id}
                listing={listing.data}
                path={path}
                onSelect={onSelect}
                onMissing={setMissing}
                onUnavailable={setUnavailable}
              />
            </Suspense>
          </CatchBoundary>
        )}
      </DialogContent>
    </Dialog>
  );
}

function AppDataLoadError() {
  const { t } = useTranslation();
  return (
    <div className="space-y-3 p-4">
      <Alert variant="destructive"><AlertDescription>{t("appData.loadFailed")}</AlertDescription></Alert>
      <Button variant="outline" onClick={() => window.location.reload()}>{t("common.reloadPage")}</Button>
    </div>
  );
}
