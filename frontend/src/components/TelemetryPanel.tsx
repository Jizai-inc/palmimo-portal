import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { Plus } from "lucide-react";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useId,
  useRef,
  useState,
} from "react";
import { useTranslation } from "react-i18next";

import { PortalApiError } from "@/api/client";
import type {
  TelemetrySettingsView,
  TelemetryView,
} from "@/api/generated/models";
import {
  getGetTelemetryFilesApiV1TelemetryFilesGetQueryKey,
  useGetTelemetryApiV1TelemetryGet,
  usePutTelemetryApiV1TelemetryPut,
} from "@/api/generated/telemetry/telemetry";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { PageHeader, SectionHeader } from "@/components/PageHeader";
import { TelemetryRecords } from "@/components/TelemetryRecords";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  TELEMETRY_LOG_ROOT,
  headerKept,
  SIGNALS,
  SCRAPERS,
  diskBudget,
  formFromView,
  formToInput,
  toggleItem,
  type DestinationDraft,
  type TelemetryDraft,
} from "@/lib/telemetryForm";

export function TelemetryPanel() {
  const { t } = useTranslation();
  const query = useGetTelemetryApiV1TelemetryGet({
    query: {
      refetchOnMount: "always",
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
      refetchInterval: (query) =>
        query.state.data?.status.applying ? 1000 : false,
    },
  });
  const [session, setSession] = useState<{
    base: TelemetrySettingsView;
    draft: TelemetryDraft;
  } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [refreshError, setRefreshError] = useState<unknown>(null);
  const [saving, setSaving] = useState(false);
  const put = usePutTelemetryApiV1TelemetryPut();
  const wasApplying = useRef(false);
  const accept = useCallback(
    (fresh: TelemetryView, succeeded = false) => {
      if (!session || succeeded) {
        setSession({
          base: fresh.settings,
          draft: formFromView(fresh.settings),
        });
      } else if (
        JSON.stringify(session.base) !== JSON.stringify(fresh.settings)
      ) {
        setNotice(t("telemetry.changedElsewhere"));
        setSession({
          base: fresh.settings,
          draft: formFromView(fresh.settings),
        });
      }
    },
    [session, t],
  );
  useEffect(() => {
    if (!query.isFetchedAfterMount || !query.data || query.error || saving)
      return;
    if (query.data.status.applying) {
      wasApplying.current = true;
      if (!session) accept(query.data);
      return;
    }
    const rolledBack = wasApplying.current && !query.data.status.applied;
    wasApplying.current = false;
    accept(query.data);
    if (rolledBack) setNotice(t("telemetry.rolledBack"));
    setRefreshError(null);
  }, [
    query.data,
    query.error,
    query.isFetchedAfterMount,
    saving,
    accept,
    session,
    t,
  ]);
  const reload = async () => {
    const result = await query.refetch({ throwOnError: true });
    if (!result.data) throw new Error("Missing telemetry response");
    return result.data;
  };
  return (
    <div className="flex flex-col gap-8">
      <PageHeader
        title={t("nav.telemetry")}
        description={
          query.data?.available === false
            ? undefined
            : t("telemetry.description")
        }
      />
      <ApiErrorAlert error={query.error} />
      {query.error ? (
        <Button variant="outline" onClick={() => void query.refetch()}>
          {t("common.retry")}
        </Button>
      ) : null}
      {!query.isFetchedAfterMount || (!session && !query.data) ? (
        <p className="text-sm text-muted-foreground">{t("common.loading")}</p>
      ) : query.data?.available === false ? (
        <Alert>
          <AlertDescription>{t("telemetry.unavailable")}</AlertDescription>
          <Link
            to="/settings/update"
            className="text-sm font-semibold underline"
          >
            {t("telemetry.updatePlatform")}
          </Link>
        </Alert>
      ) : query.data && session ? (
        <>
          {notice ? (
            <Alert role="status">
              <AlertDescription>{notice}</AlertDescription>
            </Alert>
          ) : null}
          <TelemetryStatus view={query.data} />
          <TelemetryEditor
            view={query.data}
            onRefresh={reload}
            draft={session.draft}
            base={session.base}
            setDraft={(draft) => setSession({ ...session, draft })}
            put={put}
            saving={saving}
            setSaving={setSaving}
            refreshError={query.error ? null : refreshError}
            setRefreshError={setRefreshError}
            onAccept={(fresh, succeeded) => {
              accept(fresh, succeeded);
              if (succeeded) setNotice(null);
            }}
          />
          <TelemetryRecords />
        </>
      ) : null}
    </div>
  );
}

function launcherReason(
  t: ReturnType<typeof useTranslation>["t"],
  reason: unknown,
) {
  switch (reason) {
    case "missing":
      return t("telemetry.reasons.missing");
    case "unreadable":
      return t("telemetry.reasons.unreadable");
    case "invalid":
      return t("telemetry.reasons.invalid");
    case "validate_timeout":
      return t("telemetry.reasons.validate_timeout");
    case "unknown":
      return t("telemetry.reasons.unknown");
    default:
      return null;
  }
}

function TelemetryStatus({ view }: { view: TelemetryView }) {
  const { t } = useTranslation();
  const { status } = view;
  const source =
    status.source === "portal"
      ? t("telemetry.sourcePortal")
      : status.source === "default"
        ? t("telemetry.sourceDefault")
        : t("telemetry.sourceUnknown");
  const reason = launcherReason(t, status.reason);
  return (
    <section className="flex flex-col gap-3.5">
      <SectionHeader title={t("telemetry.status")} />
      {status.applying ? (
        <Alert role="status">
          <AlertDescription>{t("telemetry.applying")}</AlertDescription>
        </Alert>
      ) : null}
      {status.saved_unreadable ? (
        <Alert role="status" variant="destructive">
          <AlertDescription>{t("telemetry.savedUnreadable")}</AlertDescription>
        </Alert>
      ) : null}
      <Alert role="status" variant={status.applied ? "default" : "destructive"}>
        <AlertDescription>
          {source}
          {status.source === "default" && reason ? ` · ${reason}` : ""}
        </AlertDescription>
        <div className="flex flex-wrap gap-2">
          <Badge variant={status.applied ? "outline" : "destructive"}>
            {status.applied
              ? t("telemetry.applied")
              : t("telemetry.notApplied")}
          </Badge>
          <Badge variant={status.healthy ? "outline" : "destructive"}>
            {status.healthy ? t("telemetry.healthy") : t("telemetry.unhealthy")}
          </Badge>
        </div>
      </Alert>
    </section>
  );
}

type FieldAccessibility = {
  "aria-invalid"?: true;
  "aria-describedby"?: string;
};
const TelemetryValidation = createContext<(path: string) => FieldAccessibility>(
  () => ({}),
);

function validationReason(
  t: ReturnType<typeof useTranslation>["t"],
  reason: unknown,
) {
  switch (reason) {
    case "overlapping_path":
      return t("telemetry.validation.overlapping_path");
    case "metrics_destination_required":
      return t("telemetry.validation.metrics_destination_required");
    case "signal_required":
      return t("telemetry.validation.signal_required");
    case "disk_budget_exceeded":
      return t("telemetry.validation.disk_budget_exceeded");
    case "integer_out_of_range":
    case "invalid_array_length":
    case "invalid_string_length":
      return t("telemetry.validation.out_of_range");
    default:
      return t("telemetry.validation.invalid_format");
  }
}

function TelemetryEditor({
  view,
  onRefresh,
  draft,
  base,
  setDraft,
  put,
  saving,
  setSaving,
  refreshError,
  setRefreshError,
  onAccept,
}: {
  view: TelemetryView;
  onRefresh: () => Promise<TelemetryView>;
  draft: TelemetryDraft;
  base: TelemetrySettingsView;
  setDraft: (draft: TelemetryDraft) => void;
  put: ReturnType<typeof usePutTelemetryApiV1TelemetryPut>;
  saving: boolean;
  setSaving: (saving: boolean) => void;
  refreshError: unknown;
  setRefreshError: (error: unknown) => void;
  onAccept: (fresh: TelemetryView, succeeded: boolean) => void;
}) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [adding, setAdding] = useState(false);
  const messageId = useId();
  const invalidId = useId();
  const retained = base.destinations.some(
    (previous) =>
      previous.kind === "file" &&
      !draft.destinations.some(
        (next) =>
          next.kind === "file" &&
          next.id === previous.id &&
          next.file.path_prefix === previous.file?.path_prefix,
      ),
  );
  const initial = JSON.stringify(formToInput(formFromView(base)));
  const dirty = JSON.stringify(formToInput(draft)) !== initial;
  const budget = diskBudget(draft);
  const missingHeaders = draft.destinations.some(
    (destination) =>
      destination.kind === "otlp_http" &&
      destination.http.headers.some(
        (header) => !headerKept(destination.http, header) && !header.value,
      ),
  );
  const noSignals = !draft.destinations.some(
    (destination) => destination.signals.length > 0,
  );
  const missingMetrics =
    draft.host_metrics.enabled &&
    !draft.destinations.some((destination) =>
      destination.signals.includes("metrics"),
    );
  const blockedReason =
    budget > 2048
      ? t("telemetry.validation.disk_budget_exceeded")
      : !draft.destinations.length
        ? t("telemetry.noDestinations")
        : missingHeaders
          ? t("telemetry.missingHeaderValue")
          : noSignals
            ? t("telemetry.validation.signal_required")
            : missingMetrics
              ? t("telemetry.validation.metrics_destination_required")
              : null;
  const canSave =
    (dirty || view.status.saved_unreadable || !view.status.applied) &&
    !view.status.applying &&
    !saving &&
    !blockedReason &&
    !missingHeaders &&
    budget <= 2048 &&
    draft.destinations.length > 0 &&
    draft.destinations.some((destination) => destination.signals.length > 0);
  const update = (next: TelemetryDraft) => {
    put.reset();
    setDraft(next);
  };
  const updateDestination = (key: number, next: DestinationDraft) =>
    update({
      ...draft,
      destinations: draft.destinations.map((destination) =>
        destination.key === key ? next : destination,
      ),
    });
  const add = (kind: "file" | "otlp_http") => {
    const common = {
      key:
        Math.max(
          -1,
          ...draft.destinations.map((destination) => destination.key),
        ) + 1,
      label:
        kind === "file" ? t("telemetry.kindFile") : t("telemetry.kindHttp"),
      signals: [...SIGNALS],
    };
    const destination: DestinationDraft =
      kind === "file"
        ? {
            ...common,
            kind,
            file: {
              path_prefix: "",
              max_megabytes: 32,
              max_backups: 8,
              max_days: 14,
            },
          }
        : {
            ...common,
            kind,
            http: {
              endpoint: "",
              headers: [],
              compression: "gzip",
              queue_megabytes: 256,
            },
          };
    update({ ...draft, destinations: [...draft.destinations, destination] });
    setAdding(false);
  };
  const save = async () => {
    setSaving(true);
    setRefreshError(null);
    const succeeded = await put.mutateAsync({ data: formToInput(draft) }).then(
      () => true,
      () => false,
    );
    try {
      const fresh = await onRefresh();
      if (!fresh.status.applying) onAccept(fresh, succeeded);
    } catch (error) {
      setRefreshError(error);
    } finally {
      setSaving(false);
    }
    void queryClient.invalidateQueries({
      queryKey: getGetTelemetryFilesApiV1TelemetryFilesGetQueryKey(),
    });
  };
  const failureReason =
    put.error instanceof PortalApiError &&
    put.error.code === "telemetry_config_failed_to_start"
      ? launcherReason(t, put.error.params.reason)
      : null;
  const location =
    put.error instanceof PortalApiError &&
    put.error.code === "validation_error" &&
    typeof put.error.params.location === "string"
      ? put.error.params.location
      : null;
  const fieldAccessibility = (path: string): FieldAccessibility =>
    location &&
    (location === path ||
      location.startsWith(`${path}.`) ||
      path.startsWith(`${location}.`) ||
      path.startsWith(`${location}[`))
      ? { "aria-invalid": true, "aria-describedby": invalidId }
      : {};
  return (
    <TelemetryValidation.Provider value={fieldAccessibility}>
      <form
        className="flex flex-col gap-8"
        onSubmit={(event) => {
          event.preventDefault();
          if (canSave) void save();
        }}
      >
        <fieldset
          disabled={saving || view.status.applying}
          className="flex min-w-0 flex-col gap-8"
        >
          <section className="flex flex-col gap-3.5">
            <SectionHeader title={t("telemetry.hostMetrics")} />
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                className="size-4 accent-primary"
                {...fieldAccessibility("host_metrics.enabled")}
                checked={draft.host_metrics.enabled}
                onChange={(event) =>
                  update({
                    ...draft,
                    host_metrics: {
                      ...draft.host_metrics,
                      enabled: event.target.checked,
                    },
                  })
                }
              />
              {t("telemetry.collectHost")}
            </label>
            <NumberField
              path="host_metrics.interval_seconds"
              label={t("telemetry.interval")}
              value={draft.host_metrics.interval_seconds}
              min={10}
              max={3600}
              onChange={(interval_seconds) =>
                update({
                  ...draft,
                  host_metrics: { ...draft.host_metrics, interval_seconds },
                })
              }
            />
            <fieldset className="flex flex-wrap gap-x-5 gap-y-2">
              <legend className="mb-2 text-sm font-medium">
                {t("telemetry.scrapers")}
              </legend>
              {SCRAPERS.map((scraper) => (
                <label
                  key={scraper}
                  className="flex items-center gap-2 text-sm"
                >
                  <input
                    type="checkbox"
                    className="size-4 accent-primary"
                    {...fieldAccessibility("host_metrics.scrapers")}
                    checked={draft.host_metrics.scrapers.includes(scraper)}
                    onChange={(event) =>
                      update({
                        ...draft,
                        host_metrics: {
                          ...draft.host_metrics,
                          scrapers: toggleItem(
                            draft.host_metrics.scrapers,
                            scraper,
                            event.target.checked,
                          ),
                        },
                      })
                    }
                  />
                  {scraperLabel(t, scraper)}
                </label>
              ))}
            </fieldset>
          </section>
          <section className="flex flex-col gap-3.5">
            <SectionHeader
              title={t("telemetry.destinations")}
              actions={
                <Button
                  type="button"
                  variant="outline"
                  aria-expanded={adding}
                  disabled={draft.destinations.length >= 8}
                  onClick={() => setAdding(!adding)}
                >
                  <Plus className="size-4" aria-hidden />
                  {t("telemetry.addDestination")}
                </Button>
              }
            />
            {adding ? (
              <div
                className="flex flex-wrap gap-2 rounded-xl border border-border p-5"
                role="group"
                aria-label={t("telemetry.chooseKind")}
              >
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => add("otlp_http")}
                >
                  {t("telemetry.kindHttp")}
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => add("file")}
                >
                  {t("telemetry.kindFile")}
                </Button>
                <Button type="button" variant="outline" disabled>
                  {t("telemetry.kindCloud")} · {t("telemetry.comingSoon")}
                </Button>
              </div>
            ) : null}
            {draft.destinations.map((destination, index) => (
              <DestinationEditor
                path={`destinations[${index}]`}
                key={destination.key}
                destination={destination}
                onChange={(next) => updateDestination(destination.key, next)}
                onDelete={() => {
                  update({
                    ...draft,
                    destinations: draft.destinations.filter(
                      (value) => value.key !== destination.key,
                    ),
                  });
                }}
              />
            ))}
            {retained ? (
              <p className="text-sm text-muted-foreground">
                {t("telemetry.recordsRetained")}
              </p>
            ) : null}
          </section>
          <div className="flex flex-col gap-3">
            <p
              className={
                budget > 2048
                  ? "text-sm text-destructive"
                  : "text-sm text-muted-foreground"
              }
            >
              {t("telemetry.diskBudget", {
                used: Number.isFinite(budget) ? budget : "—",
              })}
            </p>
            <ApiErrorAlert error={put.error} />
            <ApiErrorAlert error={refreshError} />
            {failureReason ? (
              <p className="text-sm text-destructive">{failureReason}</p>
            ) : null}
            {location ? (
              <p id={invalidId} className="text-sm text-destructive">
                {t("telemetry.invalidField", { location })}{" "}
                {validationReason(
                  t,
                  put.error instanceof PortalApiError
                    ? put.error.params.reason
                    : null,
                )}
              </p>
            ) : null}
            <p id={messageId} className="text-sm text-destructive">
              {blockedReason}
            </p>
            <div className="flex flex-wrap gap-2">
              <Button
                type="submit"
                disabled={!canSave}
                aria-describedby={messageId}
              >
                {saving
                  ? t("telemetry.saving")
                  : !view.status.applied && !view.status.applying && !dirty
                    ? t("telemetry.reapply")
                    : t("common.save")}
              </Button>
              <Button
                type="button"
                variant="outline"
                onClick={() => {
                  update(formFromView(view.defaults, view.settings));
                }}
              >
                {t("telemetry.restoreDefaults")}
              </Button>
            </div>
          </div>
        </fieldset>
      </form>
    </TelemetryValidation.Provider>
  );
}

function scraperLabel(
  t: ReturnType<typeof useTranslation>["t"],
  scraper: (typeof SCRAPERS)[number],
) {
  const labels = {
    cpu: t("telemetry.scraperCpu"),
    memory: t("telemetry.scraperMemory"),
    load: t("telemetry.scraperLoad"),
    filesystem: t("telemetry.scraperFilesystem"),
    network: t("telemetry.scraperNetwork"),
    paging: t("telemetry.scraperPaging"),
    processes: t("telemetry.scraperProcesses"),
    system: t("telemetry.scraperSystem"),
    temperature: t("telemetry.scraperTemperature"),
  };
  return labels[scraper];
}

function signalLabel(
  t: ReturnType<typeof useTranslation>["t"],
  signal: (typeof SIGNALS)[number],
) {
  return signal === "traces"
    ? t("telemetry.signalTraces")
    : signal === "logs"
      ? t("telemetry.signalLogs")
      : t("telemetry.signalMetrics");
}

function NumberField({
  path,
  label,
  value,
  min,
  max,
  onChange,
}: {
  path: string;
  label: string;
  value: number;
  min: number;
  max: number;
  onChange: (value: number) => void;
}) {
  const id = useId();
  const invalid = useContext(TelemetryValidation);
  return (
    <div className="flex max-w-xs flex-col gap-1">
      <Label htmlFor={id}>{label}</Label>
      <Input
        {...invalid(path)}
        id={id}
        type="number"
        required
        min={min}
        max={max}
        step={1}
        value={Number.isNaN(value) ? "" : value}
        onChange={(event) => onChange(event.target.valueAsNumber)}
      />
    </div>
  );
}

function DestinationEditor({
  path,
  destination,
  onChange,
  onDelete,
}: {
  path: string;
  destination: DestinationDraft;
  onChange: (value: DestinationDraft) => void;
  onDelete: () => void;
}) {
  const { t } = useTranslation();
  const id = useId();
  const invalid = useContext(TelemetryValidation);
  return (
    <fieldset className="flex min-w-0 flex-col gap-4 rounded-xl border border-border p-5">
      <legend className="px-1 text-sm font-semibold">
        {destination.label ||
          (destination.kind === "file"
            ? t("telemetry.kindFile")
            : t("telemetry.kindHttp"))}
      </legend>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <Badge variant="outline">
          {destination.kind === "file"
            ? t("telemetry.kindFile")
            : t("telemetry.kindHttp")}
        </Badge>
        <Button
          type="button"
          variant="dangerGhost"
          size="sm"
          onClick={onDelete}
        >
          {t("common.delete")}
        </Button>
      </div>
      <div className="flex flex-col gap-1">
        <Label htmlFor={`${id}-label`}>{t("telemetry.destinationLabel")}</Label>
        <Input
          {...invalid(`${path}.label`)}
          id={`${id}-label`}
          required
          maxLength={64}
          value={destination.label}
          onChange={(event) =>
            onChange({ ...destination, label: event.target.value })
          }
        />
      </div>
      <fieldset className="flex flex-wrap gap-4">
        <legend className="mb-2 text-sm font-medium">
          {t("telemetry.signals")}
        </legend>
        {SIGNALS.map((signal) => (
          <label key={signal} className="flex items-center gap-2 text-sm">
            <input
              type="checkbox"
              className="size-4 accent-primary"
              {...invalid(`${path}.signals`)}
              checked={destination.signals.includes(signal)}
              onChange={(event) =>
                onChange({
                  ...destination,
                  signals: toggleItem(
                    destination.signals,
                    signal,
                    event.target.checked,
                  ),
                })
              }
            />
            {signalLabel(t, signal)}
          </label>
        ))}
      </fieldset>
      {destination.kind === "file" ? (
        <>
          <div className="flex flex-col gap-1">
            <Label htmlFor={`${id}-prefix`}>{t("telemetry.pathPrefix")}</Label>
            <span className="break-all font-mono text-xs text-muted-foreground">
              {TELEMETRY_LOG_ROOT}
            </span>
            <Input
              {...invalid(`${path}.file.path_prefix`)}
              id={`${id}-prefix`}
              placeholder="expo/day1-"
              value={destination.file.path_prefix}
              onChange={(event) => {
                onChange({
                  ...destination,
                  file: {
                    ...destination.file,
                    path_prefix: event.target.value,
                  },
                });
              }}
            />
          </div>
          <div className="grid gap-4 sm:grid-cols-3">
            <NumberField
              path={`${path}.file.max_megabytes`}
              label={t("telemetry.fileSize")}
              value={destination.file.max_megabytes}
              min={1}
              max={256}
              onChange={(max_megabytes) =>
                onChange({
                  ...destination,
                  file: { ...destination.file, max_megabytes },
                })
              }
            />
            <NumberField
              path={`${path}.file.max_backups`}
              label={t("telemetry.backups")}
              value={destination.file.max_backups}
              min={1}
              max={32}
              onChange={(max_backups) =>
                onChange({
                  ...destination,
                  file: { ...destination.file, max_backups },
                })
              }
            />
            <NumberField
              path={`${path}.file.max_days`}
              label={t("telemetry.retention")}
              value={destination.file.max_days}
              min={0}
              max={365}
              onChange={(max_days) =>
                onChange({
                  ...destination,
                  file: { ...destination.file, max_days },
                })
              }
            />
          </div>
          <p className="text-xs text-muted-foreground">
            {t("telemetry.retentionHint")}
          </p>
        </>
      ) : (
        <HttpEditor
          path={`${path}.otlp_http`}
          destination={destination}
          onChange={onChange}
        />
      )}
    </fieldset>
  );
}

function HttpEditor({
  path,
  destination,
  onChange,
}: {
  path: string;
  destination: Extract<DestinationDraft, { kind: "otlp_http" }>;
  onChange: (value: DestinationDraft) => void;
}) {
  const { t } = useTranslation();
  const id = useId();
  const invalid = useContext(TelemetryValidation);
  const { http } = destination;
  const changeHeaders = (headers: typeof http.headers) =>
    onChange({ ...destination, http: { ...http, headers } });
  const needsReentry =
    http.savedEndpoint !== undefined &&
    http.endpoint !== http.savedEndpoint &&
    http.headers.some(
      (header) =>
        header.savedName !== undefined &&
        !headerKept(http, header) &&
        !header.value,
    );
  return (
    <>
      <div className="flex flex-col gap-1">
        <Label htmlFor={`${id}-endpoint`}>{t("telemetry.endpoint")}</Label>
        <Input
          {...invalid(`${path}.endpoint`)}
          id={`${id}-endpoint`}
          type="url"
          required
          maxLength={2048}
          placeholder="https://otlp.example.com"
          value={http.endpoint}
          onChange={(event) =>
            onChange({
              ...destination,
              http: {
                ...http,
                endpoint: event.target.value,
              },
            })
          }
        />
      </div>
      <fieldset className="flex min-w-0 flex-col gap-3">
        <legend className="mb-2 text-sm font-medium">
          {t("telemetry.headers")}
        </legend>
        {needsReentry ? (
          <Alert>
            <AlertDescription>{t("telemetry.reenterHeaders")}</AlertDescription>
          </Alert>
        ) : null}
        {http.headers.map((header, index) => (
          <div
            key={header.key}
            className="grid gap-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] sm:items-end"
          >
            <div className="flex min-w-0 flex-1 flex-col gap-1">
              <Label htmlFor={`${id}-${header.key}-name`}>
                {t("telemetry.headerName")}
              </Label>
              <Input
                {...invalid(`${path}.headers[${index}].name`)}
                id={`${id}-${header.key}-name`}
                required
                maxLength={64}
                pattern="[A-Za-z0-9-]+"
                value={header.name}
                aria-describedby={
                  invalid(`${path}.headers[${index}].name`)[
                    "aria-describedby"
                  ] ??
                  (headerKept(http, header) && !header.editing
                    ? `${id}-${header.key}-configured`
                    : undefined)
                }
                onChange={(event) =>
                  changeHeaders(
                    http.headers.map((value) =>
                      value.key !== header.key
                        ? value
                        : {
                            ...value,
                            name: event.target.value,
                          },
                    ),
                  )
                }
              />
            </div>
            <div className="flex min-w-0 flex-1 flex-col gap-1">
              {headerKept(http, header) && !header.editing ? (
                <>
                  <span
                    id={`${id}-${header.key}-configured`}
                    className="text-sm text-muted-foreground"
                  >
                    {t("telemetry.headerConfigured")}
                  </span>
                  <Button
                    type="button"
                    variant="outline"
                    aria-label={t("telemetry.changeHeaderValue", {
                      name:
                        header.name ||
                        t("telemetry.unnamedHeader", { number: index + 1 }),
                    })}
                    aria-describedby={`${id}-${header.key}-configured`}
                    onClick={() =>
                      changeHeaders(
                        http.headers.map((value) =>
                          value.key === header.key
                            ? { ...value, editing: true }
                            : value,
                        ),
                      )
                    }
                  >
                    {t("telemetry.changeValue")}
                  </Button>
                </>
              ) : (
                <>
                  <Label htmlFor={`${id}-${header.key}-value`}>
                    {t("telemetry.headerValue")}
                  </Label>
                  <Input
                    {...invalid(`${path}.headers[${index}].value`)}
                    id={`${id}-${header.key}-value`}
                    type="password"
                    autoComplete="new-password"
                    required={!headerKept(http, header)}
                    maxLength={4096}
                    value={header.value}
                    onChange={(event) =>
                      changeHeaders(
                        http.headers.map((value) =>
                          value.key === header.key
                            ? { ...value, value: event.target.value }
                            : value,
                        ),
                      )
                    }
                  />
                </>
              )}
            </div>
            <Button
              type="button"
              variant="dangerGhost"
              aria-label={t("telemetry.removeNamedHeader", {
                name:
                  header.name ||
                  t("telemetry.unnamedHeader", { number: index + 1 }),
              })}
              onClick={() =>
                changeHeaders(
                  http.headers.filter((value) => value.key !== header.key),
                )
              }
            >
              {t("telemetry.removeHeader")}
            </Button>
          </div>
        ))}
        <Button
          type="button"
          variant="outline"
          disabled={http.headers.length >= 16}
          onClick={() =>
            changeHeaders([
              ...http.headers,
              {
                key:
                  Math.max(-1, ...http.headers.map((header) => header.key)) + 1,
                name: "",
                value: "",
                keep: false,
              },
            ])
          }
        >
          {t("telemetry.addHeader")}
        </Button>
      </fieldset>
      <div className="grid gap-4 sm:grid-cols-2">
        <div className="flex max-w-xs flex-col gap-1">
          <Label htmlFor={`${id}-compression`}>
            {t("telemetry.compression")}
          </Label>
          <Select
            value={http.compression}
            onValueChange={(compression) =>
              onChange({ ...destination, http: { ...http, compression } })
            }
          >
            <SelectTrigger
              {...invalid(`${path}.compression`)}
              id={`${id}-compression`}
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="gzip">gzip</SelectItem>
              <SelectItem value="none">
                {t("telemetry.noCompression")}
              </SelectItem>
            </SelectContent>
          </Select>
        </div>
        <NumberField
          path={`${path}.queue_megabytes`}
          label={t("telemetry.queueSize")}
          value={http.queue_megabytes}
          min={16}
          max={1024}
          onChange={(queue_megabytes) =>
            onChange({ ...destination, http: { ...http, queue_megabytes } })
          }
        />
      </div>
    </>
  );
}
