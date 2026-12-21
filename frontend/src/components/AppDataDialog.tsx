import { CatchBoundary } from "@tanstack/react-router";
import { X } from "lucide-react";
import { lazy, Suspense, useRef, useState, type KeyboardEvent } from "react";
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

class AppDataChunkLoadError extends Error {}

const AppDataWorkspace = lazy(() => import("@/components/AppDataWorkspace").catch((cause: unknown) => {
  throw new AppDataChunkLoadError("Could not load the app data workspace", { cause });
}));

const focusable = "a[href], button, input, select, textarea, [tabindex]";
const treeHost = "[data-app-data-tree]";

function isTabStop(element: HTMLElement) {
  if (element.tabIndex < 0 || element.matches(':disabled, input[type="hidden"]') || element.closest("[hidden], [inert]")) {
    return false;
  }
  if (element.checkVisibility) return element.checkVisibility({ visibilityProperty: true });
  const style = getComputedStyle(element);
  return style.display !== "none" && style.visibility === "visible";
}

function cycleTabFocus(event: KeyboardEvent<HTMLDivElement>) {
  if (event.key !== "Tab" || event.altKey || event.ctrlKey || event.metaKey || event.defaultPrevented) return;

  const elements = Array.from(event.currentTarget.querySelectorAll<HTMLElement>(`${focusable}, ${treeHost}`)).flatMap((element) => {
    if (!element.matches(treeHost) || !element.shadowRoot) return [element];
    if (element.closest("[hidden], [inert]")) return [];
    return [element, ...element.shadowRoot.querySelectorAll<HTMLElement>(focusable)];
  });
  if (event.shiftKey) elements.reverse();

  const target = event.nativeEvent.composedPath()[0];
  const position = elements.findIndex((element) => element === target);
  const next = elements.slice(position + 1).find(isTabStop) ?? elements.find(isTabStop);
  event.preventDefault();
  // Radix's FocusScope reads document.activeElement after this handler and would wrap it again.
  event.stopPropagation();
  (next ?? event.currentTarget).focus();
}

export function AppDataDialog({ id, path, onSelect, onClose, restoreFocus }: {
  id: string;
  path: string;
  onSelect: (path: string) => void;
  onClose: () => void;
  restoreFocus: () => void;
}) {
  const { t, i18n } = useTranslation();
  const [missing, setMissing] = useState<PortalApiError | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const refreshing = useRef(false);
  const closing = useRef(false);
  const expandedPaths = useRef<readonly string[]>([]);
  const platform = useGetPlatformApiV1PlatformGet();
  const app = useGetAppApiV1AppsNameGet(id);
  const supported = platform.data !== undefined && supportsAppData(platform.data.installed_version);
  const appMissing = isAppDataAppMissing(app.error) ? app.error : null;
  const enabled = supported && !appMissing;
  const usage = useGetAppDataUsageApiV1AppsIdDataUsageGet(id, { query: { enabled } });
  const listing = useGetAppDataEntriesApiV1AppsIdDataEntriesGet(id, { path: "" }, {
    query: {
      enabled: enabled && usage.data?.available === true,
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
    },
  });
  const error = missing ?? appMissing ?? usage.error ?? listing.error ?? (listing.data ? null : platform.error);
  const canRefresh = !isAppDataAppMissing(error) && (supported || !platform.data || platform.isError);
  const fetching = app.isFetching || platform.isFetching || usage.isFetching || listing.isFetching;
  const needsPlatform = unavailable || (platform.data && !supported) ||
    usage.data?.available === false || listing.data?.available === false;
  const loading = !usage.data || !listing.data;

  async function refresh() {
    if (fetching || refreshing.current) return;
    refreshing.current = true;
    try {
      setMissing(null);
      setUnavailable(false);
      await Promise.all([
        app.error && app.refetch(),
        platform.error && platform.refetch(),
        (supported || usage.error) && usage.refetch(),
        (listing.data || listing.error) && listing.refetch(),
      ]);
    } finally {
      refreshing.current = false;
    }
  }

  return (
    <Dialog open onOpenChange={(open) => {
      if (open || closing.current) return;
      closing.current = true;
      onClose();
    }}>
      <DialogContent
        className="inset-[16px] flex min-h-0 flex-col overflow-hidden"
        onKeyDownCapture={cycleTabFocus}
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          restoreFocus();
        }}
        onEscapeKeyDown={(event) => {
          if (event.isComposing || event.composedPath().some((target) =>
            target instanceof HTMLInputElement &&
            target.hasAttribute("data-file-tree-search-input") &&
            target.value !== ""
          )) event.preventDefault();
        }}
      >
        <header className="flex shrink-0 flex-wrap items-center gap-x-3.5 gap-y-2 border-b border-border px-4 py-2">
          <DialogTitle className="min-w-0 text-base font-bold [overflow-wrap:anywhere]">
            {t("appData.dialogTitle", { name: (app.error ? undefined : app.data?.name) ?? id })}
          </DialogTitle>
          {!error && !needsPlatform && usage.data ? (
            <p className="text-sm text-muted-foreground">{formatAppDataUsage(t, i18n.language, usage.data)}</p>
          ) : null}
          <div className="ml-auto flex gap-2">
            {canRefresh ? (
              <Button variant="outline" size="sm" className="border-muted-foreground focus-visible:ring-foreground" aria-busy={fetching} onClick={refresh}>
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
          <>
            {platform.error ? <div className="px-4 pb-2"><ApiErrorAlert error={platform.error} /></div> : null}
            {fetching ? <p role="status" className="sr-only">{t("common.loading")}</p> : null}
            <CatchBoundary getResetKey={() => id} errorComponent={AppDataLoadError}>
              <Suspense fallback={<p role="status" className="p-4 text-sm text-muted-foreground">{t("common.loading")}</p>}>
                <AppDataWorkspace
                  id={id}
                  listing={listing.data}
                  listingUpdatedAt={listing.dataUpdatedAt}
                  expandedPaths={expandedPaths}
                  path={path}
                  onSelect={onSelect}
                  onMissing={setMissing}
                  onUnavailable={setUnavailable}
                />
              </Suspense>
            </CatchBoundary>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}

function AppDataLoadError({ error }: { error: unknown }) {
  const { t } = useTranslation();
  const chunkFailed = error instanceof AppDataChunkLoadError;
  return (
    <div className="space-y-3 p-4">
      <Alert variant="destructive">
        <AlertDescription>{chunkFailed ? t("appData.loadFailed") : t("app.unexpectedErrorTitle")}</AlertDescription>
      </Alert>
      {chunkFailed ? (
        <Button variant="outline" onClick={() => window.location.reload()}>{t("common.reloadPage")}</Button>
      ) : (
        <DialogClose asChild><Button variant="outline">{t("common.close")}</Button></DialogClose>
      )}
    </div>
  );
}
