import { refreshAppQueries } from "@/lib/refreshAppQueries";
import { useQueryClient } from "@tanstack/react-query";
import { Link, useLocation } from "@tanstack/react-router";
import { useEffect, useRef, useState, type Ref } from "react";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";

import { PortalApiError } from "@/api/client";
import {
  getGetAppApiV1AppsNameGetQueryKey,
  getGetAppStorageApiV1AppsNameStorageGetQueryKey,
  getListAppsApiV1AppsGetQueryKey,
  useDeleteAppApiV1AppsNameDelete,
  useGetAppApiV1AppsNameGet,
  useGetAppStorageApiV1AppsNameStorageGet,
  useListAppsApiV1AppsGet,
  usePutDefaultAppApiV1AppsDefaultPut,
  usePutBindingsApiV1AppsNameBindingsPut,
  usePutParamsApiV1AppsNameParamsPut,
  usePutSourceApiV1AppsNameSourcePut,
  useStopAppEndpointApiV1AppsNameStopPost,
  useUpdateAppApiV1AppsNameUpdatePost,
  useUpdateCheckApiV1AppsNameUpdateCheckPost,
} from "@/api/generated/apps/apps";
import { useGetPlatformApiV1PlatformGet } from "@/api/generated/platform/platform";
import { useListSecretsApiV1SecretsGet } from "@/api/generated/secrets/secrets";
import { getGetStatusApiV1SystemStatusGetQueryKey } from "@/api/generated/system/system";
import type { PublicUpdateSourceInfo, AppDetailResponse, ParamSpecInfo, SourceUpdateRequestRefKind } from "@/api/generated/models";
import { displayAssetsUnavailableMessage } from "@/lib/apiErrorMessage";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { appIdNamePart } from "@/components/AppIdLabel";
import { AppStartDialogs } from "@/components/AppStartDialogs";
import { DisplayAssetPreview, DisplayPreviewNote } from "@/components/DisplayAssetPreview";
import { DisplayFirmwareAlert } from "@/components/DisplayFirmwareAlert";
import { useAppStart } from "@/lib/useAppStart";
import { AppDataBrowser } from "@/components/AppDataBrowser";
import { AppJobDialog } from "@/components/AppJobDialog";
import { AppMetaLine } from "@/components/AppMetaLine";
import { AppFailedNotice, AppUpdateNotice } from "@/components/AppNotice";
import { AppStatus } from "@/components/AppStatus";
import { AppTitleEditor } from "@/components/AppTitle";
import { LogViewer } from "@/components/LogViewer";
import { OpenAppButton } from "@/components/OpenAppButton";
import { SectionHeader } from "@/components/PageHeader";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { supportsAppData } from "@/lib/appData";
import { isAppJobStatus, isAppProcessActive, shouldPollAppStatus } from "@/lib/appStatus";
import { appText } from "@/lib/appText";
import { deviceLabel } from "@/lib/deviceLabel";
import { formatBytes } from "@/lib/formatBytes";
import { formatUtcTimestamp } from "@/lib/formatTimestamp";
import { useAppLogs } from "@/lib/useAppLogs";

export function AppDetailPanel({ id, onDeleted = () => undefined, openDataLinkRef, dataDialogOpen = false }: {
  id: string;
  onDeleted?: () => void;
  openDataLinkRef?: Ref<HTMLAnchorElement>;
  dataDialogOpen?: boolean;
}) {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const invalidate = () => void queryClient.invalidateQueries({ queryKey: getGetAppApiV1AppsNameGetQueryKey(id) });

  const [job, setJob] = useState<{ id: string; kind: "update" | "delete" } | null>(null);
  const [deleteOpen, setDeleteOpen] = useState(false);
  if (dataDialogOpen && deleteOpen) setDeleteOpen(false);
  const { data: platform, isError: platformError } = useGetPlatformApiV1PlatformGet();
  const installedVersion = platformError ? undefined : platform?.installed_version;
  const [deleteRequestedFor, setDeleteRequestedFor] = useState<string | null>(null);
  const deleteRequested = deleteRequestedFor === id;
  const [deleteOutcome, setDeleteOutcome] = useState<"done" | "failed" | null>(null);
  const [redirectedAfterDelete, setRedirectedAfterDelete] = useState(false);
  const [missingDataAppId, setMissingDataAppId] = useState<string | null>(null);
  const [updateCompleted, setUpdateCompleted] = useState(0);
  const deleteApp = useDeleteAppApiV1AppsNameDelete({
    mutation: {
      onMutate: () => {
        setDeleteRequestedFor(id);
        return queryClient.cancelQueries({ queryKey: getGetAppApiV1AppsNameGetQueryKey(id) });
      },
      onSuccess: (data) => {
        setDeleteOpen(false);
        setDeleteOutcome(null);
        setJob({ id: data.job.id, kind: "delete" });
      },
      onError: () => {
        setDeleteOutcome("failed");
        invalidate();
      },
    },
  });
  const waitingForDelete = deleteApp.isPending || job?.kind === "delete";

  const { data: app, error } = useGetAppApiV1AppsNameGet(id, {
    query: {
      enabled: !waitingForDelete,
      refetchInterval: (query) => {
        // The job can outlive its dialog and finish while the cached detail is still fresh.
        if (deleteRequested && !waitingForDelete && deleteOutcome === null) return 3_000;
        const app = query.state.data;
        if (app && shouldPollAppStatus(app.status)) return 3_000;
        if (app?.display_assets?.state === "pending") return app.display_assets.reason ? 15_000 : 3_000;
        return app?.display_assets?.state === "unfixable" ? 10_000 : false;
      },
    },
  });

  const detailMissing = error instanceof PortalApiError && error.status === 404 && error.code === "app_not_found";
  const appMissing = !waitingForDelete && (
    (!deleteRequested && missingDataAppId === id) || (detailMissing && (deleteRequested || app !== undefined))
  );

  useEffect(() => {
    if (appMissing && !redirectedAfterDelete) {
      setRedirectedAfterDelete(true);
      onDeleted();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [appMissing, redirectedAfterDelete]);

  const invalidateWithStatus = () => {
    invalidate();
    void queryClient.invalidateQueries({ queryKey: getGetStatusApiV1SystemStatusGetQueryKey() });
  };
  const startApp = useAppStart(app ? [app] : []);
  const stopApp = useStopAppEndpointApiV1AppsNameStopPost({ mutation: { onSuccess: invalidateWithStatus } });
  const updateApp = useUpdateAppApiV1AppsNameUpdatePost({
    mutation: { onSuccess: (data) => setJob({ id: data.job.id, kind: "update" }),
      onError: (failure) => { if (failure instanceof PortalApiError && failure.code === "public_app_changed") void refreshAppQueries(queryClient, id); } },
  });
  const { data: appsResponse, error: appsError } = useListAppsApiV1AppsGet();
  const appsData = appsError ? undefined : appsResponse;
  if (appMissing) {
    return null;
  }
  if (error && !(waitingForDelete && app && detailMissing)) {
    return <ApiErrorAlert error={error} />;
  }
  if (!app) {
    return <p className="text-sm text-muted-foreground">{t("common.loading")}</p>;
  }

  const startErrorCode = startApp.error instanceof PortalApiError ? startApp.error.code : null;
  const pendingAssets = app.display_assets?.state === "pending" ? app.display_assets : null;
  const pendingMessage = pendingAssets?.reason === "display_unavailable" ? t("display.assets.platformPending")
    : pendingAssets?.reason === "verification_failed" ? t("display.assets.verificationFailed")
    : t("display.assets.preparing");
  // This app's own status comes from the detail query, not the list: nothing on this page refetches
  // the list, so its entry for this app is stale right after a start here or an exit on its own.
  const appRunning = [app, ...(appsData?.apps ?? []).filter((candidate) => candidate.id !== app.id)].some((candidate) =>
    isAppProcessActive(candidate.status),
  );

  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-col gap-1">
        <div className="flex flex-wrap items-center gap-2">
          <AppTitleEditor app={app} />
          <div className="ml-auto flex flex-wrap items-center gap-2">
            <AppStatus status={app.status} className="mr-3" />
            {app.status === "running" && app.url ? <OpenAppButton url={app.url} /> : null}
            {app.status === "running" ? (
              <Button variant="outline" onClick={() => stopApp.mutate({ name: id })} disabled={stopApp.isPending}>{t("apps.stopButton")}</Button>
            ) : app.status === "stopped" || app.status === "failed" ? (
              <Button onClick={() => startApp.request(app)} disabled={startApp.isPending}>{t("apps.startButton")}</Button>
            ) : null}
          </div>
        </div>
        <AppMetaLine app={app} isDefault={appsData?.default_app === app.id} />
        {app.description ? (
          <p className="text-sm text-muted-foreground">
            {appText(app.translations, i18n.language, "description", app.description)}
          </p>
        ) : null}
        <AppFailedNotice app={app} />
        <AppUpdateNotice app={app} />
      </div>
      {app.source.public_app_id && app.public_app_available === true && app.source.official === false ? (
        <p className="text-sm text-destructive">{t("appDetail.communityNotice")}</p>
      ) : null}
      <AppStartDialogs start={startApp} visible={!dataDialogOpen} />
      <DisplayFirmwareAlert firmware={app.display_firmware_managed ? app.display_firmware : null} />
      {(app.display_asset_names?.length ?? 0) > 0 && <section className="flex flex-col gap-3">
        <h2 className="font-semibold">{t("displayPreview.assets")}</h2>
        <DisplayPreviewNote />
        <ul className="flex flex-wrap gap-4">
          {app.display_asset_names?.map((name) => <li key={name} className="flex flex-col items-center gap-1">
            <DisplayAssetPreview src={`/api/v1/apps/${encodeURIComponent(id)}/assets/${encodeURIComponent(name)}/source?v=${encodeURIComponent(app.source.commit ?? app.installed_at ?? "")}-${updateCompleted}`} label={name} />
            <span className="text-xs">{name}</span>
          </li>)}
        </ul>
      </section>}
      <ApiErrorAlert error={pendingAssets?.reason && startErrorCode === "display_assets_pending" ? null : startApp.error} />
      <ApiErrorAlert error={stopApp.error} />

      {app.broken_reason ? (
        <Alert variant="destructive">
          <AlertTitle>{t("appDetail.brokenReasonTitle")}</AlertTitle>
          <AlertDescription>{app.broken_reason}</AlertDescription>
        </Alert>
      ) : null}

      {app.display_assets?.state === "unfixable" && !app.broken_reason && startErrorCode !== "display_assets_unavailable" ? (
        <Alert className="border-warning-border bg-warning-soft text-warning-foreground">
          <AlertDescription className="[overflow-wrap:anywhere]">
            <p>{displayAssetsUnavailableMessage(t, app.display_assets.kind, app.source.type)}</p>
            {app.display_assets.reason ? <p className="text-xs">{app.display_assets.reason}</p> : null}
          </AlertDescription>
        </Alert>
      ) : pendingAssets && (pendingAssets.reason || startErrorCode !== "display_assets_pending") ? (
        <p role="status" aria-label={pendingMessage} className="text-sm text-muted-foreground">
          {pendingMessage}
        </p>
      ) : null}

      <ApiErrorAlert error={updateApp.error} />

      <SectionGroup title={t("appDetail.setupTitle")}>
        <BindingsSection app={app} onSaved={invalidate} />
        <ParamsSection app={app} onSaved={invalidate} />
        <DefaultAppSection app={app} onSaved={invalidate} />
      </SectionGroup>

      <SectionGroup title={t("appDetail.activityTitle")}>
        <LogsSection id={id} status={app.status} />
        <section aria-label={t("appData.title")}>
          <SectionRow title={t("appData.title")}>
            <AppDataBrowser key={id} id={id} onMissing={deleteRequested ? undefined : setMissingDataAppId} openDataLinkRef={openDataLinkRef} />
          </SectionRow>
        </section>
      </SectionGroup>

      <AboutSection
        app={app}
        onUpdate={(commit) => updateApp.mutate({ name: id, data: commit ? { commit } : undefined })}
        updatePending={updateApp.isPending}
        updateCompleted={updateCompleted}
        appRunning={appRunning}
        dataDialogOpen={dataDialogOpen}
      />

      <div className="flex flex-wrap items-center justify-between gap-3">
        {supportsAppData(installedVersion) ? (
          <p className="text-sm text-muted-foreground [overflow-wrap:anywhere]">{t("appDetail.deleteNote", { name: app.name })}</p>
        ) : null}
        <Button variant="dangerOutline" className="ml-auto" onClick={() => setDeleteOpen(true)}>
          {t("appDetail.deleteAppButton")}
        </Button>
      </div>

      <AlertDialog open={deleteOpen} onOpenChange={setDeleteOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("appDetail.deleteDialogTitle", { name: app.name })}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("appDetail.deleteDialogBody")}
              {installedVersion == null ? (
                <span className="mt-2 block">{t("appData.deleteWarningUnknown")}</span>
              ) : supportsAppData(installedVersion) ? (
                <span className="mt-2 block">{t("appData.deleteWarning")}</span>
              ) : null}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <ApiErrorAlert error={deleteApp.error} />
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deleteApp.isPending}>{t("common.cancel")}</AlertDialogCancel>
            <Button variant="destructive" disabled={deleteApp.isPending} onClick={() => deleteApp.mutate({ name: id })}>
              {t("appDetail.deleteDialogConfirm")}
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AppJobDialog
        jobId={job?.id ?? null}
        visible={!dataDialogOpen}
        title={job?.kind === "delete" && deleteOutcome === null ? t("appDetail.deleteProgressTitle", { name: app.name }) : t("apps.jobDialogTitle", { name: app.name })}
        completedMessage={job?.kind === "delete" ? t("appDetail.deleteCompleted", { name: app.name }) : undefined}
        onClose={() => {
          setJob(null);
          if (deleteOutcome === "done") onDeleted();
          if (job?.kind === "delete" && deleteOutcome === "failed") invalidate();
        }}
        onDone={(result) => {
          const wasDelete = job?.kind === "delete";
          if (wasDelete) {
            setDeleteOutcome("done");
          } else {
            if (!result.error) setJob(null);
            void refreshAppQueries(queryClient, id);
            setUpdateCompleted((value) => value + 1);
          }
        }}
        onFailed={() => {
          if (job?.kind === "delete") setDeleteOutcome("failed");
        }}
      />
    </div>
  );
}

function SectionGroup({ title, id, ref, children }: { title: string; id?: string; ref?: Ref<HTMLDivElement>; children: React.ReactNode }) {
  return (
    <div id={id} ref={ref} className="flex scroll-mt-20 flex-col gap-3">
      <SectionHeader title={title} />
      <div className="divide-y divide-border rounded-xl border border-border bg-card">{children}</div>
    </div>
  );
}

function SectionRow({ title, description, action, children }: {
  title: string;
  description?: string;
  action?: React.ReactNode;
  children?: React.ReactNode;
}) {
  return (
    <div className="flex flex-col gap-3 p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <h3 className="text-sm font-semibold">{title}</h3>
          {description ? <p className="text-sm text-muted-foreground [overflow-wrap:anywhere]">{description}</p> : null}
        </div>
        {action}
      </div>
      {children}
    </div>
  );
}

// Secret names are uppercase-only, so this cannot collide; Radix Select forbids "" as an item value.
const UNBOUND = "unbound";

function BindingsSection({ app, onSaved }: { app: AppDetailResponse; onSaved: () => void }) {
  const { t, i18n } = useTranslation();
  const { data: secretsData } = useListSecretsApiV1SecretsGet();
  const [bindings, setBindings] = useState<Record<string, string>>(app.bindings);
  useEffect(() => setBindings(app.bindings), [app.bindings]);

  const putBindings = usePutBindingsApiV1AppsNameBindingsPut({
    mutation: {
      onSuccess: () => {
        onSaved();
        toast.success(t("appDetail.bindingsSaved"));
      },
    },
  });
  const secretNames = (secretsData?.secrets ?? []).map((secret) => secret.name);

  if (app.env.length === 0) return null;

  function handleSave() {
    // Only names, never values: the binding maps a required var to a *registered secret name*.
    const payload: Record<string, string> = {};
    for (const [key, value] of Object.entries(bindings)) {
      if (value) payload[key] = value;
    }
    putBindings.mutate({ name: app.id, data: { bindings: payload } });
  }

  return (
    <SectionRow title={t("appDetail.bindingsTitle")}>
      <div className="flex flex-col gap-2">
        {app.env.map((envVar) => {
          const savedMissing = bindings[envVar.name] === app.bindings[envVar.name] && (app.missing_env ?? []).includes(envVar.name);
          const unbound = envVar.required && (!bindings[envVar.name] || savedMissing);
          return (
            <div key={envVar.name} className={`flex flex-wrap items-center gap-2 rounded-md p-2 ${unbound ? "bg-destructive/10" : ""}`}>
              <div className="flex min-w-0 flex-1 flex-col">
                <div className="flex items-center gap-2">
                  <code className="font-mono text-sm">{envVar.name}</code>
                  <Badge variant={envVar.required ? "destructive" : "outline"}>
                    {envVar.required ? t("appAdd.envRequiredBadge") : t("appAdd.envOptionalBadge")}
                  </Badge>
                </div>
                <p className="text-xs text-muted-foreground">
                  {appText(app.translations, i18n.language, `env.${envVar.name}`, envVar.description)}
                </p>
                {unbound ? <p className="text-xs text-destructive">{t("appDetail.bindingsUnboundRequiredWarning")}</p> : null}
              </div>
              <Select
                value={bindings[envVar.name] || UNBOUND}
                onValueChange={(next) => setBindings((current) => ({ ...current, [envVar.name]: next === UNBOUND ? "" : next }))}
              >
                <SelectTrigger aria-label={envVar.name} className="sm:w-72">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={UNBOUND}>{t("appDetail.bindingsNotBound")}</SelectItem>
                  {secretNames.map((secretName) => (
                    <SelectItem key={secretName} value={secretName}>{secretName}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          );
        })}
      </div>
      <ApiErrorAlert error={putBindings.error} />
      <Button className="w-fit" onClick={handleSave} disabled={putBindings.isPending}>{t("appDetail.bindingsSaveButton")}</Button>
    </SectionRow>
  );
}

/**
 * Renders one input per declared `[params.*]` spec (design doc 1.2), typed on `spec.type`:
 * an enum renders a `<select>` of `spec.choices`, a bool a checkbox switch, int/float a bounded
 * number input, string a text input. Falls back to the current-value keys when a manifest could
 * not be read (`app.manifest` is `null`), so a broken app's stored params are still visible.
 */
function ParamsSection({ app, onSaved }: { app: AppDetailResponse; onSaved: () => void }) {
  const { t, i18n } = useTranslation();
  const [values, setValues] = useState<Record<string, unknown>>(app.params);
  useEffect(() => setValues(app.params), [app.params]);
  const putParams = usePutParamsApiV1AppsNameParamsPut({
    mutation: {
      onSuccess: () => {
        onSaved();
        toast.success(t("appDetail.paramsSaved"));
      },
    },
  });

  const specs: ParamSpecInfo[] = app.manifest?.params ?? Object.keys(app.params).map((name) => ({ name, type: "string" }));

  if (specs.length === 0) return null;

  return (
    <SectionRow title={t("appDetail.paramsTitle")}>
      <div className="flex flex-col gap-2">
        {specs.map((spec) => {
          const value = values[spec.name] ?? spec.default;
          const id = `param-${spec.name}`;
          return (
            <div key={spec.name} className="flex flex-col gap-1">
              <div className="flex items-center gap-2">
                <Label htmlFor={id} className="w-40 shrink-0 font-mono text-xs">{spec.name}</Label>
                {spec.type === "enum" ? (
                  <Select
                    value={typeof value === "string" ? value : ""}
                    onValueChange={(next) => setValues((current) => ({ ...current, [spec.name]: next }))}
                  >
                    <SelectTrigger id={id}>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {(spec.choices ?? []).map((choice) => (
                        <SelectItem key={choice} value={choice}>
                          {choice}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                ) : spec.type === "bool" ? (
                  <input
                    id={id}
                    type="checkbox"
                    role="switch"
                    checked={Boolean(value)}
                    onChange={(event) => setValues((current) => ({ ...current, [spec.name]: event.target.checked }))}
                  />
                ) : spec.type === "int" || spec.type === "float" ? (
                  <Input
                    id={id}
                    type="number"
                    min={spec.min ?? undefined}
                    max={spec.max ?? undefined}
                    value={typeof value === "number" ? value : ""}
                    onChange={(event) => setValues((current) => ({ ...current, [spec.name]: Number(event.target.value) }))}
                  />
                ) : (
                  <Input
                    id={id}
                    value={String(value ?? "")}
                    onChange={(event) => setValues((current) => ({ ...current, [spec.name]: event.target.value }))}
                  />
                )}
              </div>
              {spec.description ? (
                <p className="pl-40 text-xs text-muted-foreground">
                  {appText(app.translations, i18n.language, `params.${spec.name}`, spec.description)}
                </p>
              ) : null}
            </div>
          );
        })}
      </div>
      <ApiErrorAlert error={putParams.error} />
      <Button
        className="w-fit"
        onClick={() => putParams.mutate({ name: app.id, data: { params: values } })}
        disabled={putParams.isPending}
      >
        {t("appDetail.paramsSaveButton")}
      </Button>
    </SectionRow>
  );
}

function LogsSection({ id, status }: { id: string; status: string }) {
  const { t } = useTranslation();
  const logs = useAppLogs(id, status);
  return (
    <SectionRow title={t("appDetail.logsTitle")}>
      {logs.unavailable ? <p className="text-sm text-muted-foreground">{t("appDetail.logsUnavailable")}</p> : (
        <>
          <p className="text-xs text-muted-foreground">{t("appDetail.logsReusedIdNote")}</p>
          <LogViewer
            droppedCount={logs.droppedCount}
            entries={logs.accumulated}
            text={logs.text}
            invocations={logs.invocations}
            invocation={logs.invocation}
            setInvocation={logs.setInvocation}
            toolbar={<>
              <Button type="button" variant="ghost" size="sm" asChild>
                <Link to="/apps/$id/logs" params={{ id }}>{t("appDetail.logsExpandButton")}</Link>
              </Button>
              {status !== "running" ? <Button type="button" variant="ghost" size="sm" onClick={logs.refetch}>{t("appDetail.logsLoadMoreButton")}</Button> : null}
            </>}
          />
        </>
      )}
    </SectionRow>
  );
}

function DefaultAppSection({ app, onSaved }: { app: AppDetailResponse; onSaved: () => void }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const { data: appsResponse, error: appsError } = useListAppsApiV1AppsGet();
  const appsData = appsError ? undefined : appsResponse;
  const isDefault = appsData?.default_app === app.id;
  const putDefault = usePutDefaultAppApiV1AppsDefaultPut({
    mutation: {
      onSuccess: () => {
        onSaved();
        void queryClient.invalidateQueries({ queryKey: getListAppsApiV1AppsGetQueryKey() });
      },
    },
  });
  const defaultApp = appsData?.apps.find((candidate) => candidate.id === appsData.default_app);
  return (
    <SectionRow
      title={t("appDetail.autostartTitle")}
      description={defaultApp && !isDefault
        ? t("appDetail.autostartOtherApp", { name: defaultApp.label ?? appIdNamePart(defaultApp.id) })
        : t("appDetail.autostartOneApp")}
      action={
        <Switch
          aria-label={t("appDetail.autostartTitle")}
          checked={isDefault}
          disabled={putDefault.isPending || appsData === undefined || (!isDefault && app.broken_reason != null)}
          onCheckedChange={(checked) => putDefault.mutate({ data: { id: checked ? app.id : null } })}
        />
      }
    >
      <ApiErrorAlert error={putDefault.error} />
    </SectionRow>
  );
}

function AboutSection({
  app,
  onUpdate,
  updatePending,
  updateCompleted,
  appRunning,
  dataDialogOpen,
}: {
  app: AppDetailResponse;
  onUpdate: (commit?: string) => void;
  updatePending: boolean;
  updateCompleted: number;
  appRunning: boolean;
  dataDialogOpen: boolean;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  // The router scrolls to a hash on navigation, before this section has loaded.
  const linkedHere = useLocation({ select: (location) => location.hash === "about" });
  const sectionRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (linkedHere) sectionRef.current?.scrollIntoView();
  }, [linkedHere]);
  const [target, setTarget] = useState<PublicUpdateSourceInfo | null>(null);
  const [repairing, setRepairing] = useState(false);
  if (dataDialogOpen && target !== null) {
    setTarget(null);
    setRepairing(false);
  }
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [editingRef, setEditingRef] = useState(false);
  const [refKind, setRefKind] = useState<SourceUpdateRequestRefKind>("branch");
  const [ref, setRef] = useState("");
  const putSource = usePutSourceApiV1AppsNameSourcePut();
  const refresh = () => { void queryClient.invalidateQueries({ queryKey: getGetAppApiV1AppsNameGetQueryKey(app.id) }); void queryClient.invalidateQueries({ queryKey: getListAppsApiV1AppsGetQueryKey() }); };
  const updateCheck = useUpdateCheckApiV1AppsNameUpdateCheckPost({ mutation: { onSuccess: refresh } });
  const { reset: resetUpdateCheck } = updateCheck;

  useEffect(() => {
    resetUpdateCheck();
  }, [resetUpdateCheck, updateCompleted]);

  const storage = useAppStorage(app);
  const isGit = app.source.type === "git";
  const isPublic = Boolean(app.source.public_app_id || app.source.legacy_official);
  const unavailable = app.public_app_available === false;
  const isOfficialTag = isPublic && app.source.official !== false;
  const retired = app.source.legacy_official === "retired";
  const needsRepair = app.status === "broken" || app.status === "needs_repair";
  const needsPublicRepair = isPublic && !unavailable && needsRepair;
  const repairWouldUpdate = Boolean(app.latest_source?.commit && app.latest_source.commit !== app.source.commit);
  const repairChangesVersion = repairing && target !== null && target.commit !== app.source.commit;
  const addedDevices = target?.devices.filter((device) => !app.devices.includes(device)) ?? [];
  const currentRequired = new Set(app.env.filter((entry) => entry.required).map((entry) => entry.name));
  const addedRequiredEnv = target?.env.filter((entry) => entry.required && !currentRequired.has(entry.name)) ?? [];
  const updateAvailable = !unavailable && (isPublic ? app.update_available === true : updateCheck.data?.update_available === true);

  const installedAt = app.installed_at ? formatUtcTimestamp(app.installed_at) : "—";

  return (
    <SectionGroup title={t("appDetail.aboutTitle")} id="about" ref={sectionRef}>
      <SectionRow
        title={app.source.official ? t("appDetail.madeByPalmimo") : t("appDetail.sourceInstalledAtLabel")}
        description={app.source.official ? t("appDetail.installedOn", { date: installedAt }) : installedAt}
        action={isGit ? (
          <div className="flex flex-wrap items-center gap-2">
            {retired && needsRepair ? <Button disabled={updatePending || appRunning || !app.source.commit} onClick={() => onUpdate()}>{t("apps.repairButton")}</Button> : null}
            {needsPublicRepair ? <Button disabled={updatePending || appRunning || !app.latest_source?.commit} onClick={() => { if (app.latest_source) { setRepairing(true); setTarget(app.latest_source); } }}>{repairWouldUpdate ? t("appDetail.updateAndRepair") : t("apps.repairButton")}</Button> : null}
            {unavailable || (needsPublicRepair && app.latest_source?.commit) ? null : updateAvailable ? (
              <Button size="sm" onClick={() => {
                if (!isPublic) onUpdate();
                else if (app.latest_source) { setRepairing(false); setTarget(app.latest_source); }
              }} disabled={updatePending || appRunning || (isPublic && !app.latest_source?.commit)} title={appRunning ? t("appDetail.updateDisabledAppRunning") : undefined}>
                {t("appDetail.updateButton")}
              </Button>
            ) : (
              <Button
                variant="outline"
                size="sm"
                onClick={() => updateCheck.mutate({ name: app.id })}
                disabled={updateCheck.isPending}
              >
                {t("appDetail.checkForUpdatesButton")}
              </Button>
            )}
          </div>
        ) : null}
      >
        {isGit && updateAvailable ? (
          <p className="text-sm">{appRunning ? t("appDetail.updateDisabledAppRunning") : t("apps.updateAvailableChip")}</p>
        ) : isGit && !unavailable && updateCheck.data ? (
          <p className="text-sm text-muted-foreground">{t("appDetail.checkForUpdatesUpToDate")}</p>
        ) : null}
        {unavailable ? <p role="status" className="text-sm text-muted-foreground">{retired ? t("apps.officialRetired") : t("apps.publicAppUnavailable")}</p> : null}
        <ApiErrorAlert error={updateCheck.error} />
        {app.source.public_page_url ? <a href={app.source.public_page_url} target="_blank" rel="noreferrer" className="w-fit text-sm underline">{t("appAdd.publicPageLink")}</a> : null}
      </SectionRow>
      <SectionRow title={t("appDetail.storageLabel")} description={storage} />
      {app.devices.length > 0 ? (
        <SectionRow title={t("appDetail.devicesTitle")}>
          <div className="flex flex-wrap gap-1">
            {app.devices.map((device) => (
              <Badge key={device} variant="outline">{deviceLabel(t, device)}</Badge>
            ))}
          </div>
        </SectionRow>
      ) : null}
      <div className="flex flex-col gap-3 p-4">
        <button
          type="button"
          aria-expanded={detailsOpen}
          onClick={() => setDetailsOpen((open) => !open)}
          className="w-fit rounded-sm text-sm font-semibold underline underline-offset-4 outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {detailsOpen ? t("appDetail.hideTechnicalDetails") : t("appDetail.showTechnicalDetails")}
        </button>
        {detailsOpen ? (
          <>
            <dl className="flex flex-col gap-1 text-sm">
              <KvRow label={t("appDetail.sourceTypeLabel")} value={app.source.type} />
              {app.source.url ? <KvRow label={t("appDetail.sourceRepoLabel")} value={app.source.url} /> : null}
              {app.source.subdir ? <KvRow label={t("appDetail.sourceSubdirLabel")} value={app.source.subdir} /> : null}
              {app.source.manifest ? <KvRow label={t("appDetail.sourceManifestLabel")} value={app.source.manifest} /> : null}
              {app.source.ref ? <KvRow label={t("appDetail.sourceRefLabel")} value={app.source.ref} /> : null}
              {app.source.commit ? <KvRow label={t("appDetail.sourceCommitLabel")} value={app.source.commit} /> : null}
            </dl>
            {isGit && !isOfficialTag ? <Button variant="outline" size="sm" className="w-fit" onClick={() => setEditingRef((value) => !value)}>{t("appDetail.sourceEditRefButton")}</Button> : null}
            {isPublic && app.source.official === null ? <p role="note" className="text-sm text-muted-foreground">{t("appDetail.sourceCatalogUnknown")}</p> : isOfficialTag ? <p className="text-sm text-muted-foreground">{t("appDetail.sourceOfficialTagManaged")}</p> : null}
            {editingRef && !isOfficialTag ? (
              <div className="flex flex-col gap-2">
                <p className="text-sm font-medium">{t("appDetail.sourceEditRefTitle")}</p>
                {isPublic ? <p role="note" className="text-sm">{t("appDetail.publicRefOptOut")}</p> : null}
                <div className="flex flex-wrap items-end gap-2">
                <div className="flex flex-col gap-1">
                  <Label htmlFor="source-ref-kind">{t("appAdd.githubRefKindLabel")}</Label>
                  <Select value={refKind} onValueChange={(next) => setRefKind(next as SourceUpdateRequestRefKind)}>
                    <SelectTrigger id="source-ref-kind" className="w-32">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="branch">{t("appAdd.githubRefKindBranch")}</SelectItem>
                      <SelectItem value="tag">{t("appAdd.githubRefKindTag")}</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
                <div className="flex flex-col gap-1">
                  <Label htmlFor="source-ref">{t("appDetail.sourceRefLabel")}</Label>
                  <Input id="source-ref" value={ref} onChange={(event) => setRef(event.target.value)} />
                </div>
                <Button
                  onClick={() => putSource.mutate({ name: app.id, data: { ref, ref_kind: refKind } }, { onSuccess: () => { setEditingRef(false); refresh(); } })}
                  disabled={putSource.isPending || !ref}
                >
                  {t("appDetail.sourceSaveButton")}
                </Button>
                </div>
              </div>
            ) : null}
            <ApiErrorAlert error={putSource.error} />
          </>
        ) : null}
      </div>
      <AlertDialog open={target !== null} onOpenChange={(open) => { if (!open) setTarget(null); }}>
        <AlertDialogContent>
          <AlertDialogHeader><AlertDialogTitle>{repairChangesVersion ? t("appDetail.updateAndRepair") : repairing ? t("appDetail.confirmPublicRepair") : t("appDetail.confirmPublicUpdate")}</AlertDialogTitle></AlertDialogHeader>
          {repairChangesVersion ? <p role="note" className="text-sm [overflow-wrap:anywhere]">{t("appDetail.repairVersionChange", { current: app.source.commit, target: target.commit })}</p> : null}
          {target?.url && target.url !== app.source.url ? <p>{t("appDetail.publicUpdateSource")} <a className="underline [overflow-wrap:anywhere]" href={target.url} target="_blank" rel="noreferrer">{target.url}</a></p> : null}
          {target?.ref ? <p>{target.ref}</p> : null}
          {target ? <div className="flex flex-col gap-2 text-sm">
            <p className="font-medium">{t("appDetail.targetDevices")}</p>
            <ul aria-label={t("appDetail.targetDevices")}>{target.devices.map((device) => <li key={device}>{deviceLabel(t, device)}</li>)}</ul>
            <p className="font-medium">{t("appDetail.targetEnv")}</p>
            <ul aria-label={t("appDetail.targetEnv")}>{target.env.map((entry) => <li key={entry.name}><code>{entry.name}</code> <Badge variant={entry.required ? "destructive" : "outline"}>{entry.required ? t("appAdd.envRequiredBadge") : t("appAdd.envOptionalBadge")}</Badge></li>)}</ul>
            {addedDevices.length ? <><p className="font-medium">{t("appDetail.addedDevices")}</p><ul aria-label={t("appDetail.addedDevices")}>{addedDevices.map((device) => <li key={device}>{deviceLabel(t, device)}</li>)}</ul></> : null}
            {addedRequiredEnv.length ? <><p className="font-medium">{t("appDetail.addedRequiredEnv")}</p><ul aria-label={t("appDetail.addedRequiredEnv")}>{addedRequiredEnv.map((entry) => <li key={entry.name}><code>{entry.name}</code></li>)}</ul></> : null}
          </div> : null}
          <AlertDialogFooter>
            <AlertDialogCancel>{t("common.cancel")}</AlertDialogCancel>
            <Button onClick={() => { const commit = target?.commit; setTarget(null); if (commit) onUpdate(commit); }}>{repairChangesVersion ? t("appDetail.updateAndRepair") : repairing ? t("apps.repairButton") : t("appDetail.updateButton")}</Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </SectionGroup>
  );
}

function useAppStorage(app: AppDetailResponse): string {
  const { t, i18n } = useTranslation();
  const { data, isError } = useGetAppStorageApiV1AppsNameStorageGet(app.id, {
    query: {
      // An update replaces the files, so its new install time asks for a new measurement.
      queryKey: [...getGetAppStorageApiV1AppsNameStorageGetQueryKey(app.id), app.installed_at],
      // A job moves the dependency cache while it runs.
      enabled: !isAppJobStatus(app.status),
      // Each measurement walks every installed file on the SD card.
      staleTime: Infinity,
      retry: false,
    },
  });
  if (isError) return "—";
  if (!data) return t("appDetail.storageCalculating");
  const size = formatBytes(data.bytes, i18n.language);
  return data.incomplete ? t("appDetail.storageAtLeast", { size }) : size;
}

function KvRow({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-center justify-between gap-2">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="max-w-[60%] truncate text-right font-medium">{value}</dd>
    </div>
  );
}
