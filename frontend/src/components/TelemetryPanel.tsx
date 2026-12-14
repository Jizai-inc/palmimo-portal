import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { Activity, Plus, X } from "lucide-react";
import {
  createContext,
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
  getGetTelemetryApiV1TelemetryGetQueryKey,
  getGetTelemetryFilesApiV1TelemetryFilesGetQueryKey,
  useGetTelemetryApiV1TelemetryGet,
  usePutTelemetryApiV1TelemetryPut,
} from "@/api/generated/telemetry/telemetry";
import { ApiErrorAlert } from "@/components/ApiErrorAlert";
import { PageHeader, SectionHeader } from "@/components/PageHeader";
import { TelemetryRecords } from "@/components/TelemetryRecords";
import { Alert, AlertDescription } from "@/components/ui/alert";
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
  httpEndpointHasSignalPath,
  httpSignalEndpoints,
  SIGNALS,
  SCRAPERS,
  SCRAPER_METRICS,
  abbreviatedMetricNames,
  diskBudget,
  formFromView,
  formToInput,
  toggleItem,
  type DestinationDraft,
  type TelemetryDraft,
} from "@/lib/telemetryForm";

import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/utils";

type EditSession = {
  mode: "metrics" | "destination" | "delete" | "reset";
  base: TelemetrySettingsView;
  draft: TelemetryDraft;
  key?: number;
};

const DESTINATION_GRID = "md:grid-cols-[1fr_1fr_1fr_1.6fr_130px] md:gap-3";

export function TelemetryPanel() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const query = useGetTelemetryApiV1TelemetryGet({
    query: {
      refetchOnMount: "always",
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
      refetchInterval: (query) =>
        query.state.data?.status.applying ? 1000 : false,
    },
  });
  const [loaded, setLoaded] = useState(false);
  useEffect(() => {
    if (query.isFetchedAfterMount && query.isSuccess) setLoaded(true);
  }, [query.isFetchedAfterMount, query.isSuccess]);
  const [session, setSession] = useState<EditSession | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const put = usePutTelemetryApiV1TelemetryPut();
  const wasApplying = useRef(false);
  const view = loaded ? query.data : undefined;
  useEffect(() => {
    if (!view || query.error || saving) return;
    if (view.status.applying) {
      wasApplying.current = true;
      return;
    }
    if (
      session &&
      (JSON.stringify(session.base) !== JSON.stringify(view.settings) ||
        (!view.power_available && session.draft.host_metrics.scrapers.includes("power")))
    ) {
      const draft =
        session.mode === "reset"
          ? formFromView(view.defaults, view.settings, view.power_available)
          : formFromView(view.settings, view.settings, view.power_available);
      const previous = session.draft.destinations.find(
        (item) => item.key === session.key,
      );
      const current = draft.destinations.find(
        (item) => item.id === previous?.id,
      );
      setSession(
        session.mode === "destination" || session.mode === "delete"
          ? current
            ? { ...session, base: view.settings, draft, key: current.key }
            : null
          : { ...session, base: view.settings, draft },
      );
      setNotice(t("telemetry.changedElsewhere"));
    }
    if (wasApplying.current && !view.status.applied)
      setNotice(t("telemetry.rolledBack"));
    wasApplying.current = false;
  }, [view, query.error, saving, session, t]);
  const busy = saving || !!view?.status.applying;
  const visibleScrapers =
    view?.settings.host_metrics.scrapers.filter(
      (scraper) => view.power_available || scraper !== "power",
    ) ?? [];
  const open = (
    mode: EditSession["mode"],
    key?: number,
    kind?: "file" | "otlp_http",
  ) => {
    if (!view) return;
    put.reset();
    const draft =
      mode === "reset"
        ? formFromView(view.defaults, view.settings, view.power_available)
        : formFromView(view.settings, view.settings, view.power_available);
    if (kind) {
      key = Math.max(-1, ...draft.destinations.map((item) => item.key)) + 1;
      const common = {
        key,
        label:
          kind === "file" ? t("telemetry.kindFile") : t("telemetry.kindHttp"),
        signals: [...SIGNALS],
      };
      draft.destinations.push(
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
            },
      );
    }
    setSession({ mode, base: view.settings, draft, key });
  };
  const save = async (draft: TelemetryDraft) => {
    setSaving(true);
    const succeeded = await put.mutateAsync({ data: formToInput(draft, view?.power_available ?? false) }).then(
      (saved) => {
        // The next edit is built from this cache, so it must hold the saved settings even if
        // the refresh below fails.
        queryClient.setQueryData(
          getGetTelemetryApiV1TelemetryGetQueryKey(),
          saved,
        );
        return true;
      },
      () => false,
    );
    if (succeeded) {
      setSession(null);
      setNotice(null);
    }
    await query.refetch();
    setSaving(false);
    void queryClient.invalidateQueries({
      queryKey: getGetTelemetryFilesApiV1TelemetryFilesGetQueryKey(),
    });
  };
  return (
    <div className="flex flex-col gap-8">
      <PageHeader
        title={t("nav.telemetry")}
        description={
          view?.available === false ? undefined : t("telemetry.description")
        }
      />
      <ApiErrorAlert error={query.error} />
      {query.error ? (
        <Button variant="outline" onClick={() => void query.refetch()}>
          {t("common.retry")}
        </Button>
      ) : null}
      {!view ? (
        query.error ? null : (
          <p className="text-sm text-muted-foreground">{t("common.loading")}</p>
        )
      ) : !view.available ? (
        <Alert>
          <AlertDescription>{t("telemetry.unavailable")}</AlertDescription>
          <Link
            to="/settings/update"
            className="text-sm font-semibold underline"
          >
            {t("telemetry.updatePlatform")}
          </Link>
        </Alert>
      ) : (
        <>
          <TelemetryStatus
            view={view}
            busy={busy}
            onReapply={() => {
              const draft = formFromView(
                view.settings,
                view.settings,
                view.power_available,
              );
              if (
                draft.host_metrics.enabled &&
                !draft.host_metrics.scrapers.length
              )
                open("metrics");
              else void save(draft);
            }}
          />
          {notice ? (
            <p role="status" className="text-sm text-muted-foreground">
              {notice}
            </p>
          ) : null}
          {view.status.saved_unreadable ? (
            <p role="status" className="text-sm text-warning-foreground">
              {t("telemetry.savedUnreadable")}
            </p>
          ) : null}
          {!session ? <ApiErrorAlert error={put.error} /> : null}
          <section className="flex flex-col gap-3.5">
            <SectionHeader
              title={t("telemetry.hostMetrics")}
              description={t("telemetry.metricsDescription")}
            />
            <div className="flex items-center justify-between gap-3 rounded-xl border border-border bg-card px-5 py-3.5 text-sm">
              <span>
                {view.settings.host_metrics.enabled
                  ? visibleScrapers.length
                    ? t("telemetry.metricsSummary", {
                        seconds: view.settings.host_metrics.interval_seconds,
                        items: visibleScrapers
                          .map((item) =>
                            scraperLabel(t, item as (typeof SCRAPERS)[number]),
                          )
                          .join(" · "),
                      })
                    : t("telemetry.noScrapers")
                  : t("telemetry.off")}
              </span>
              <Button
                variant="outline"
                size="sm"
                disabled={busy}
                onClick={() => open("metrics")}
              >
                {t("common.edit")}
              </Button>
            </div>
            {!view.power_available &&
            view.settings.host_metrics.scrapers.includes("power") ? (
              <p role="status" className="text-sm text-warning-foreground">
                {t("telemetry.powerRemovedOnSave")}
              </p>
            ) : null}
            {view.power_available &&
            view.settings.host_metrics.enabled &&
            view.settings.host_metrics.scrapers.includes("power") &&
            view.status.journald_readable === false ? (
              <p role="status" className="text-sm text-warning-foreground">
                {t("telemetry.powerUnreadable")}
              </p>
            ) : null}
          </section>
          <section className="flex min-w-0 flex-col gap-3.5">
            <SectionHeader
              title={t("telemetry.destinations")}
              description={t("telemetry.destinationsDescription", {
                used: diskBudget(
                  formFromView(
                    view.settings,
                    view.settings,
                    view.power_available,
                  ),
                ),
              })}
            />
            <div className="overflow-hidden rounded-xl border border-border text-[13px]">
              <div
                aria-hidden
                className={cn(
                  DESTINATION_GRID,
                  "hidden border-b border-border bg-subtle px-5 py-2.5 text-xs font-medium text-muted-foreground md:grid",
                )}
              >
                <span>{t("telemetry.destinationLabel")}</span>
                <span>{t("telemetry.destinationKind")}</span>
                <span>{t("telemetry.signals")}</span>
                <span>{t("telemetry.destinationTarget")}</span>
                <span />
              </div>
              <ul className="flex flex-col">
                {view.settings.destinations.map((destination, index) => (
                  <li
                    key={destination.id}
                    aria-label={destination.label}
                    className={cn(
                      DESTINATION_GRID,
                      "flex min-w-0 flex-col gap-2 px-5 py-3.5 md:grid md:items-center",
                      index > 0 && "border-t border-border",
                    )}
                  >
                    <span
                      className="min-w-0 truncate font-semibold"
                      title={destination.label}
                    >
                      {destination.label}
                    </span>
                    <div className="flex flex-wrap items-center gap-1 md:contents">
                      <span>
                        {destination.kind === "file"
                          ? t("telemetry.kindFile")
                          : t("telemetry.kindHttp")}
                      </span>
                      <span aria-hidden className="md:hidden">
                        ·
                      </span>
                      <span>
                        {SIGNALS.every((signal) =>
                          destination.signals.includes(signal),
                        )
                          ? t("telemetry.allSignals")
                          : destination.signals
                              .map((signal) =>
                                signalLabel(
                                  t,
                                  signal as (typeof SIGNALS)[number],
                                ),
                              )
                              .join(" · ")}
                      </span>
                    </div>
                    <code className="min-w-0 break-all font-mono text-xs">
                      {destination.kind === "file"
                        ? `${TELEMETRY_LOG_ROOT}${destination.file?.path_prefix}*.jsonl`
                        : destination.otlp_http?.endpoint}
                    </code>
                    <div className="flex gap-1 md:justify-end">
                      <Button
                        variant="outline"
                        size="sm"
                        disabled={busy}
                        onClick={() => open("destination", index)}
                      >
                        {t("common.edit")}
                      </Button>
                      <Button
                        variant="dangerGhost"
                        size="sm"
                        disabled={
                          busy || view.settings.destinations.length <= 1
                        }
                        title={
                          view.settings.destinations.length <= 1
                            ? t("telemetry.lastDestination")
                            : undefined
                        }
                        onClick={() => open("delete", index)}
                      >
                        {t("common.delete")}
                      </Button>
                    </div>
                  </li>
                ))}
              </ul>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <DropdownMenu modal={false}>
                <DropdownMenuTrigger asChild>
                  <Button
                    variant="outline"
                    disabled={busy || view.settings.destinations.length >= 8}
                  >
                    <Plus className="size-4" aria-hidden />
                    {t("telemetry.addDestination")}
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="start">
                  <DropdownMenuItem
                    onSelect={() => open("destination", undefined, "otlp_http")}
                  >
                    {t("telemetry.kindHttp")}
                  </DropdownMenuItem>
                  <DropdownMenuItem
                    onSelect={() => open("destination", undefined, "file")}
                  >
                    {t("telemetry.kindFile")}
                  </DropdownMenuItem>
                  <DropdownMenuItem disabled>
                    {t("telemetry.kindCloud")} · {t("telemetry.comingSoon")}
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
              <Button
                variant="ghost"
                size="sm"
                disabled={busy}
                onClick={() => open("reset")}
              >
                {t("telemetry.restoreDefaults")}
              </Button>
            </div>
          </section>
          <TelemetryRecords />
          {session ? (
            <TelemetryEditDialog
              session={session}
              powerAvailable={view.power_available}
              busy={busy}
              error={put.error}
              refreshError={query.error}
              notice={notice}
              onChange={(draft) => {
                put.reset();
                setSession({ ...session, draft });
              }}
              onClose={() => !busy && setSession(null)}
              onSave={(draft) => void save(draft)}
            />
          ) : null}
        </>
      )}
    </div>
  );
}

function TelemetryStatus({
  view,
  busy,
  onReapply,
}: {
  view: TelemetryView;
  busy: boolean;
  onReapply: () => void;
}) {
  const { t } = useTranslation();
  const { status } = view;
  const reason = launcherReason(t, status.reason);
  const ready = status.applied && status.healthy;
  return (
    <div
      role="status"
      className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-border bg-card p-5"
    >
      <div className="flex min-w-0 items-center gap-3.5">
        <div
          className={cn(
            "flex size-10 shrink-0 items-center justify-center rounded-lg",
            ready
              ? "bg-success-soft text-success"
              : "bg-warning-soft text-warning-foreground",
          )}
        >
          <Activity className="size-5" aria-hidden />
        </div>
        <div className="min-w-0">
          <p className="text-sm font-semibold">
            {status.source === "portal"
              ? t("telemetry.sourcePortal")
              : status.source === "default"
                ? t("telemetry.sourceDefault")
                : t("telemetry.sourceUnknown")}
          </p>
          <p
            className={cn("mt-1 text-xs", !ready && "text-warning-foreground")}
            style={
              ready
                ? {
                    color:
                      "color-mix(in srgb, var(--success), var(--foreground) 35%)",
                  }
                : undefined
            }
          >
            {status.applying
              ? t("telemetry.applying")
              : status.applied
                ? `${t("telemetry.applied")} · ${status.healthy ? t("telemetry.healthy") : t("telemetry.unhealthy")}`
                : t("telemetry.notApplied")}
          </p>
          {status.source === "default" && reason ? (
            <p className="mt-1 text-xs text-muted-foreground">{reason}</p>
          ) : null}
        </div>
      </div>
      {!status.applied && !status.applying ? (
        <Button variant="outline" size="sm" disabled={busy} onClick={onReapply}>
          {t("telemetry.reapply")}
        </Button>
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

type FieldAccessibility = {
  "aria-invalid"?: true;
  "aria-describedby"?: string;
};
const TelemetryValidation = createContext<(path: string) => FieldAccessibility>(
  () => ({}),
);

type EndpointError = { id: string; message: string };

function validationReason(
  t: ReturnType<typeof useTranslation>["t"],
  reason: unknown,
) {
  switch (reason) {
    case "signal_path_in_endpoint":
      return t("telemetry.validation.signal_path_in_endpoint");
    case "overlapping_path":
      return t("telemetry.validation.overlapping_path");
    case "scraper_required":
      return t("telemetry.validation.scraper_required");
    case "power_unavailable":
      return t("telemetry.powerUpdateRequired");
    case "logs_destination_required":
      return t("telemetry.validation.logs_destination_required");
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

function TelemetryEditDialog({
  session,
  powerAvailable,
  busy,
  error,
  refreshError,
  notice,
  onChange,
  onClose,
  onSave,
}: {
  session: EditSession;
  powerAvailable: boolean;
  busy: boolean;
  error: unknown;
  refreshError: unknown;
  notice: string | null;
  onChange: (draft: TelemetryDraft) => void;
  onClose: () => void;
  onSave: (draft: TelemetryDraft) => void;
}) {
  const { t } = useTranslation();
  const invalidId = useId();
  const blockedId = useId();
  const scraperDescriptionId = useId();
  const { draft, mode } = session;
  const removingPower = !powerAvailable && session.base.host_metrics.scrapers.includes("power");
  const destination = draft.destinations.find(
    (item) => item.key === session.key,
  );
  const previous = session.base.destinations.find(
    (item) => item.id === destination?.id,
  );
  const retained =
    mode === "delete"
      ? destination?.kind === "file"
      : destination?.kind === "file" &&
        previous?.file &&
        previous.file.path_prefix !== destination.file.path_prefix;
  const submitted =
    mode === "delete"
      ? {
          ...draft,
          destinations: draft.destinations.filter(
            (item) => item.key !== session.key,
          ),
        }
      : draft;
  const index = submitted.destinations.findIndex(
    (item) => item.key === session.key,
  );
  const dirty =
    JSON.stringify(formToInput(submitted, powerAvailable)) !==
    JSON.stringify(
      formToInput(
        formFromView(session.base, session.base, powerAvailable),
        powerAvailable,
      ),
    );
  const missingHeaders = submitted.destinations.some(
    (item) =>
      item.kind === "otlp_http" &&
      item.http.headers.some(
        (header) => !headerKept(item.http, header) && !header.value,
      ),
  );
  const blocked =
    submitted.host_metrics.enabled && !submitted.host_metrics.scrapers.length
      ? t("telemetry.validation.scraper_required")
      : diskBudget(submitted) > 2048
        ? t("telemetry.validation.disk_budget_exceeded")
        : !submitted.destinations.length
          ? t("telemetry.noDestinations")
          : missingHeaders
            ? t("telemetry.missingHeaderValue")
            : !submitted.destinations.some((item) => item.signals.length)
              ? t("telemetry.validation.signal_required")
              : submitted.host_metrics.enabled &&
                  submitted.host_metrics.scrapers.includes("power") &&
                  !submitted.destinations.some((item) =>
                    item.signals.includes("logs"),
                  )
                ? t("telemetry.validation.logs_destination_required")
                : submitted.host_metrics.enabled &&
                    submitted.host_metrics.scrapers.some(
                      (scraper) => scraper !== "power",
                    ) &&
                    !submitted.destinations.some((item) =>
                      item.signals.includes("metrics"),
                    )
                  ? t("telemetry.validation.metrics_destination_required")
                  : null;
  const location =
    error instanceof PortalApiError &&
    error.code === "validation_error" &&
    typeof error.params.location === "string"
      ? error.params.location.replace(/\[(\d+)\]/g, ".$1")
      : null;
  const invalid = (path: string): FieldAccessibility =>
    location &&
    (location === path ||
      location.startsWith(`${path}.`) ||
      path.startsWith(`${location}.`))
      ? { "aria-invalid": true, "aria-describedby": invalidId }
      : {};
  const endpointError =
    mode === "destination" &&
    destination?.kind === "otlp_http" &&
    location === `destinations.${index}.otlp_http.endpoint`
      ? {
          id: invalidId,
          message: validationReason(
            t,
            error instanceof PortalApiError ? error.params.reason : null,
          ),
        }
      : undefined;
  const title =
    mode === "metrics"
      ? t("telemetry.hostMetrics")
      : mode === "delete"
        ? t("telemetry.deleteDestination", { name: destination?.label })
        : mode === "reset"
          ? t("telemetry.restoreDefaults")
          : destination?.id
            ? t("telemetry.editDestination", { name: destination.label })
            : t("telemetry.addDestination");
  return (
    <AlertDialog open onOpenChange={(open) => !open && onClose()}>
      <AlertDialogContent className="max-h-[calc(100dvh_-_2rem)] w-[calc(100vw_-_2rem)] max-w-2xl overflow-y-auto">
        <AlertDialogHeader className="min-w-0">
          <AlertDialogTitle className="break-words">{title}</AlertDialogTitle>
          <AlertDialogDescription>
            {mode === "reset"
              ? t("telemetry.resetDescription")
              : mode === "delete"
                ? t("telemetry.deleteDescription")
                : mode === "metrics"
                  ? t("telemetry.metricsDescription")
                  : destination?.kind === "file"
                    ? t("telemetry.kindFile")
                    : t("telemetry.kindHttp")}
          </AlertDialogDescription>
        </AlertDialogHeader>
        <TelemetryValidation.Provider value={invalid}>
          <form
            className="flex min-w-0 flex-col gap-5"
            onSubmit={(event) => {
              event.preventDefault();
              if (!busy && !blocked && (dirty || mode === "reset"))
                onSave(submitted);
            }}
          >
            <fieldset disabled={busy} className="flex min-w-0 flex-col gap-4">
              {mode === "metrics" ? (
                <>
                  <label className="flex items-center gap-2 text-sm">
                    <input
                      type="checkbox"
                      className="size-4 accent-primary"
                      {...invalid("host_metrics.enabled")}
                      checked={draft.host_metrics.enabled}
                      onChange={(event) =>
                        onChange({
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
                  {draft.host_metrics.enabled ? (
                    <>
                      <NumberField
                        path="host_metrics.interval_seconds"
                        label={t("telemetry.interval")}
                        value={draft.host_metrics.interval_seconds}
                        min={10}
                        max={3600}
                        onChange={(interval_seconds) =>
                          onChange({
                            ...draft,
                            host_metrics: {
                              ...draft.host_metrics,
                              interval_seconds,
                            },
                          })
                        }
                      />
                      <fieldset className="min-w-0">
                        <legend className="mb-2 text-sm font-medium">
                          {t("telemetry.scrapers")}
                        </legend>
                        <div className="overflow-hidden rounded-xl border border-border bg-card">
                          {SCRAPERS.map((scraper) => (
                            <div
                              key={scraper}
                              className="flex flex-col gap-1 border-t border-border px-5 py-4.5 first:border-t-0 sm:flex-row sm:items-start sm:gap-4"
                            >
                              <label className="flex shrink-0 items-center gap-2 text-sm sm:w-40">
                                <input
                                  type="checkbox"
                                  className="size-4 accent-primary"
                                  disabled={
                                    scraper === "power" && !powerAvailable
                                  }
                                  {...invalid("host_metrics.scrapers")}
                                  aria-describedby={[
                                    invalid("host_metrics.scrapers")[
                                      "aria-describedby"
                                    ],
                                    `${scraperDescriptionId}-${scraper}`,
                                  ]
                                    .filter(Boolean)
                                    .join(" ")}
                                  checked={draft.host_metrics.scrapers.includes(
                                    scraper,
                                  )}
                                  onChange={(event) =>
                                    onChange({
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
                              <div
                                id={`${scraperDescriptionId}-${scraper}`}
                                className="flex min-w-0 flex-col gap-1 pl-6 text-[13px] text-muted-foreground sm:flex-1 sm:pl-0"
                              >
                                <p>{scraperDescription(t, scraper)}</p>
                                {scraper === "power" && !powerAvailable ? (
                                  <p role={removingPower ? "status" : undefined}>
                                    {t(removingPower
                                      ? "telemetry.powerRemovedOnSave"
                                      : "telemetry.powerUpdateRequired")}
                                  </p>
                                ) : null}
                                <p className="flex flex-wrap gap-1.5 font-mono text-xs">
                                  {abbreviatedMetricNames(
                                    SCRAPER_METRICS[scraper],
                                  ).map((name) => (
                                    <code
                                      key={name}
                                      className="rounded-md border border-input bg-muted px-1.5 py-0.5 text-foreground"
                                    >
                                      {name}
                                    </code>
                                  ))}
                                </p>
                              </div>
                            </div>
                          ))}
                        </div>
                      </fieldset>
                    </>
                  ) : null}
                </>
              ) : mode === "destination" && destination ? (
                <DestinationEditor
                  path={`destinations.${index}`}
                  destination={destination}
                  endpointError={endpointError}
                  onChange={(next) =>
                    onChange({
                      ...draft,
                      destinations: draft.destinations.map((item) =>
                        item.key === next.key ? next : item,
                      ),
                    })
                  }
                />
              ) : null}
            </fieldset>
            {retained ? (
              <p className="text-sm text-muted-foreground">
                {t("telemetry.recordsRetained")}
              </p>
            ) : null}
            {notice ? (
              <p role="status" className="text-sm text-muted-foreground">
                {notice}
              </p>
            ) : null}
            <ApiErrorAlert error={endpointError ? null : error} />
            <ApiErrorAlert error={refreshError} />
            {error instanceof PortalApiError &&
            error.code === "telemetry_config_failed_to_start" ? (
              <p className="text-sm text-destructive">
                {launcherReason(t, error.params.reason)}
              </p>
            ) : null}
            {location && !endpointError ? (
              <p id={invalidId} className="text-sm text-destructive">
                {t("telemetry.invalidField", { location })}{" "}
                {validationReason(
                  t,
                  error instanceof PortalApiError ? error.params.reason : null,
                )}
              </p>
            ) : null}
            <p id={blockedId} className="text-sm text-destructive">
              {blocked}
            </p>
            <AlertDialogFooter>
              <AlertDialogCancel disabled={busy}>
                {t("common.cancel")}
              </AlertDialogCancel>
              <Button
                type="submit"
                variant={mode === "delete" ? "destructive" : "default"}
                disabled={busy || !!blocked || (!dirty && mode !== "reset")}
                aria-describedby={blockedId}
              >
                {busy
                  ? t("telemetry.saving")
                  : mode === "delete"
                    ? t("common.delete")
                    : t("common.save")}
              </Button>
            </AlertDialogFooter>
          </form>
        </TelemetryValidation.Provider>
      </AlertDialogContent>
    </AlertDialog>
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
    power: t("telemetry.scraperPower"),
  };
  return labels[scraper];
}

function scraperDescription(
  t: ReturnType<typeof useTranslation>["t"],
  scraper: (typeof SCRAPERS)[number],
) {
  const descriptions = {
    cpu: t("telemetry.scraperCpuDescription"),
    memory: t("telemetry.scraperMemoryDescription"),
    load: t("telemetry.scraperLoadDescription"),
    filesystem: t("telemetry.scraperFilesystemDescription"),
    network: t("telemetry.scraperNetworkDescription"),
    paging: t("telemetry.scraperPagingDescription"),
    processes: t("telemetry.scraperProcessesDescription"),
    system: t("telemetry.scraperSystemDescription"),
    temperature: t("telemetry.scraperTemperatureDescription"),
    power: t("telemetry.scraperPowerDescription"),
  };
  return descriptions[scraper];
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
  hint,
}: {
  path: string;
  label: string;
  hint?: string;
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
        aria-describedby={
          [invalid(path)["aria-describedby"], hint ? `${id}-hint` : undefined]
            .filter(Boolean)
            .join(" ") || undefined
        }
        id={id}
        type="number"
        required
        min={min}
        max={max}
        step={1}
        value={Number.isNaN(value) ? "" : value}
        onChange={(event) => onChange(event.target.valueAsNumber)}
      />
      {hint ? (
        <p id={`${id}-hint`} className="text-xs text-muted-foreground">
          {hint}
        </p>
      ) : null}
    </div>
  );
}

function DestinationEditor({
  path,
  destination,
  endpointError,
  onChange,
}: {
  path: string;
  destination: DestinationDraft;
  endpointError?: EndpointError;
  onChange: (value: DestinationDraft) => void;
}) {
  const { t } = useTranslation();
  const id = useId();
  const invalid = useContext(TelemetryValidation);
  const budget = diskBudget({ destinations: [destination] });
  const summaryValues =
    destination.kind === "file"
      ? {
          size: Number.isFinite(destination.file.max_megabytes)
            ? destination.file.max_megabytes
            : "—",
          backups: Number.isFinite(destination.file.max_backups)
            ? destination.file.max_backups
            : "—",
          days: Number.isFinite(destination.file.max_days)
            ? destination.file.max_days
            : "—",
          budget: Number.isFinite(budget) ? budget : "—",
        }
      : {};
  return (
    <div className="flex min-w-0 flex-col gap-4">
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
            <div className="flex min-w-0 items-center overflow-x-auto rounded-md border border-input px-2 text-xs">
              <span className="shrink-0 font-mono text-muted-foreground">
                {TELEMETRY_LOG_ROOT}
              </span>
              <Input
                {...invalid(`${path}.file.path_prefix`)}
                aria-describedby={[
                  invalid(`${path}.file.path_prefix`)["aria-describedby"],
                  `${id}-path-hint`,
                ]
                  .filter(Boolean)
                  .join(" ")}
                id={`${id}-prefix`}
                className="min-w-20 flex-1 rounded-none border-0 px-1 shadow-none"
                placeholder="expo/day1-"
                value={destination.file.path_prefix}
                onChange={(event) =>
                  onChange({
                    ...destination,
                    file: {
                      ...destination.file,
                      path_prefix: event.target.value,
                    },
                  })
                }
              />
              <span className="shrink-0 font-mono text-muted-foreground">
                {destination.signals[0] ?? SIGNALS[0]}.jsonl
              </span>
            </div>
            <p id={`${id}-path-hint`} className="text-xs text-muted-foreground">
              {t("telemetry.pathHint", { root: TELEMETRY_LOG_ROOT })}
            </p>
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
              hint={t("telemetry.retentionHint")}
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
          <p role="status" className="text-sm text-muted-foreground">
            {destination.file.max_days === 0
              ? t("telemetry.rotationSummaryNoAge", summaryValues)
              : t("telemetry.rotationSummary", summaryValues)}
          </p>
        </>
      ) : (
        <HttpEditor
          path={`${path}.otlp_http`}
          destination={destination}
          endpointError={endpointError}
          onChange={onChange}
        />
      )}
    </div>
  );
}

function HttpEditor({
  path,
  destination,
  endpointError,
  onChange,
}: {
  path: string;
  destination: Extract<DestinationDraft, { kind: "otlp_http" }>;
  endpointError?: EndpointError;
  onChange: (value: DestinationDraft) => void;
}) {
  const { t } = useTranslation();
  const id = useId();
  const invalid = useContext(TelemetryValidation);
  const { http } = destination;
  const endpointMessage =
    endpointError?.message ??
    (httpEndpointHasSignalPath(http.endpoint)
      ? validationReason(t, "signal_path_in_endpoint")
      : undefined);
  const endpointErrorId = endpointError?.id ?? `${id}-endpoint-error`;
  const endpoints = httpSignalEndpoints(http.endpoint, destination.signals);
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
          aria-invalid={
            endpointMessage ? true : invalid(`${path}.endpoint`)["aria-invalid"]
          }
          aria-describedby={[
            endpointMessage
              ? endpointErrorId
              : invalid(`${path}.endpoint`)["aria-describedby"],
            `${id}-endpoint-hint`,
          ]
            .filter(Boolean)
            .join(" ")}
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
        {endpointMessage ? (
          <p id={endpointErrorId} role="alert" className="text-sm text-destructive">
            {endpointMessage}
          </p>
        ) : null}
        <p id={`${id}-endpoint-hint`} className="text-xs text-muted-foreground">
          {t("telemetry.endpointHint")}
        </p>
        {endpoints.length ? (
          <ul className="text-xs text-muted-foreground">
            {endpoints.map((endpoint) => (
              <li key={endpoint} className="break-all">
                {endpoint}
              </li>
            ))}
          </ul>
        ) : null}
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
        {!http.headers.length ? (
          <p className="text-sm text-muted-foreground">
            {t("telemetry.headersHint")}
          </p>
        ) : null}
        {http.headers.map((header, index) => (
          <div
            key={header.key}
            className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] items-end gap-2"
          >
            <div className="flex min-w-0 flex-1 flex-col gap-1">
              <Label
                htmlFor={`${id}-${header.key}-name`}
                className={index ? "sr-only" : undefined}
              >
                {t("telemetry.headerName")}
              </Label>
              <Input
                {...invalid(`${path}.headers.${index}.name`)}
                id={`${id}-${header.key}-name`}
                required
                maxLength={64}
                pattern="[A-Za-z0-9-]+"
                value={header.name}
                aria-describedby={
                  invalid(`${path}.headers.${index}.name`)[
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
                  <Label
                    htmlFor={`${id}-${header.key}-value`}
                    className={index ? "sr-only" : undefined}
                  >
                    {t("telemetry.headerValue")}
                  </Label>
                  <Input
                    {...invalid(`${path}.headers.${index}.value`)}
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
              size="icon"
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
              <X className="size-4" aria-hidden />
            </Button>
          </div>
        ))}
        <Button
          type="button"
          variant="outline"
          className="self-start"
          size="sm"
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
          <Plus className="size-4" aria-hidden />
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
