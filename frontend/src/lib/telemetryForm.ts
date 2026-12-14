import type {
  FileDestinationSettings,
  HostMetricsSettings,
  TelemetrySettingsInput,
  TelemetrySettingsView,
} from "@/api/generated/models";

export const RECORD_PREVIEW_LINES = 100;
export const TELEMETRY_LOG_ROOT = "/var/log/palmimo/telemetry/";

export const SIGNALS = ["traces", "logs", "metrics"] as const;
export const SCRAPERS = [
  "cpu",
  "memory",
  "load",
  "filesystem",
  "network",
  "paging",
  "processes",
  "system",
  "temperature",
  "power",
] as const;

/** Metric names each scraper emits with the bundled Collector (palmimo-image platform/otelcol-inventory.json). */
export const SCRAPER_METRICS: Record<
  (typeof SCRAPERS)[number],
  readonly string[]
> = {
  cpu: ["system.cpu.time", "system.cpu.logical.count"],
  memory: ["system.memory.usage"],
  load: [
    "system.cpu.load_average.1m",
    "system.cpu.load_average.5m",
    "system.cpu.load_average.15m",
  ],
  filesystem: ["system.filesystem.usage", "system.filesystem.inodes.usage"],
  network: [
    "system.network.io",
    "system.network.packets",
    "system.network.errors",
    "system.network.dropped",
    "system.network.connections",
  ],
  paging: [
    "system.paging.usage",
    "system.paging.operations",
    "system.paging.faults",
  ],
  processes: ["system.processes.count", "system.processes.created"],
  system: ["system.uptime"],
  temperature: ["hw.temperature"],
  power: [],
};

/** The first name in full, the rest without the first name's parent prefix when they share it. */
export function abbreviatedMetricNames(names: readonly string[]): string[] {
  const [first, ...rest] = names;
  if (first === undefined) return [];
  const parent = first.slice(0, first.lastIndexOf("."));
  return [
    first,
    ...rest.map((name) =>
      name.startsWith(`${parent}.`) ? name.slice(parent.length) : name,
    ),
  ];
}

export interface HeaderDraft {
  key: number;
  name: string;
  value: string;
  keep: boolean;
  editing?: boolean;
  savedName?: string;
}

type DestinationBase = {
  key: number;
  id?: string;
  label: string;
  signals: string[];
};
export type DestinationDraft = DestinationBase &
  (
    | { kind: "file"; file: FileDestinationSettings }
    | {
        kind: "otlp_http";
        http: {
          endpoint: string;
          savedEndpoint?: string;
          headers: HeaderDraft[];
          compression: string;
          queue_megabytes: number;
        };
      }
  );
export interface TelemetryDraft {
  host_metrics: HostMetricsSettings;
  destinations: DestinationDraft[];
}

export function formFromView(
  settings: TelemetrySettingsView,
  saved: TelemetrySettingsView = settings,
  powerAvailable = true,
): TelemetryDraft {
  return {
    host_metrics: {
      ...settings.host_metrics,
      scrapers: settings.host_metrics.scrapers.filter(
        (scraper) => powerAvailable || scraper !== "power",
      ),
    },
    destinations: settings.destinations.map((destination, key) => {
      const existing =
        saved.destinations.find(
          (previous) =>
            previous.id === destination.id &&
            previous.kind === destination.kind,
        ) ??
        (destination.kind === "file"
          ? saved.destinations.find(
              (previous) =>
                previous.kind === "file" &&
                previous.file?.path_prefix === destination.file?.path_prefix,
            )
          : undefined);
      const common = {
        key,
        ...(existing ? { id: existing.id } : {}),
        label: destination.label,
        signals: [...destination.signals],
      };
      if (destination.kind === "file" && destination.file) {
        return { ...common, kind: "file", file: { ...destination.file } };
      }
      if (!destination.otlp_http)
        throw new Error("Missing HTTP destination settings");
      return {
        ...common,
        kind: "otlp_http",
        http: {
          ...destination.otlp_http,
          savedEndpoint: destination.otlp_http.endpoint,
          headers: destination.otlp_http.headers.map((header, headerKey) => ({
            key: headerKey,
            name: header.name,
            value: "",
            keep: header.has_value,
            savedName: header.name,
          })),
        },
      };
    }),
  };
}

export function headerKept(
  http: Extract<DestinationDraft, { kind: "otlp_http" }>["http"],
  header: HeaderDraft,
): boolean {
  return (
    header.keep &&
    !header.value &&
    http.endpoint === http.savedEndpoint &&
    header.name.toLowerCase() === header.savedName?.toLowerCase()
  );
}

export function formToInput(
  draft: TelemetryDraft,
  powerAvailable = true,
): TelemetrySettingsInput {
  return {
    host_metrics: {
      ...draft.host_metrics,
      scrapers: draft.host_metrics.scrapers.filter((scraper) => powerAvailable || scraper !== "power").sort(),
    },
    destinations: draft.destinations.map((destination) => ({
      ...(destination.id ? { id: destination.id } : {}),
      label: destination.label,
      kind: destination.kind,
      signals: [...destination.signals].sort(),
      ...(destination.kind === "file"
        ? { file: destination.file }
        : {
            otlp_http: {
              endpoint: destination.http.endpoint,
              compression: destination.http.compression,
              queue_megabytes: destination.http.queue_megabytes,
              headers: destination.http.headers.map((header) =>
                headerKept(destination.http, header)
                  ? { name: header.name, keep: true }
                  : { name: header.name, value: header.value },
              ),
            },
          }),
    })),
  };
}

export function diskBudget(
  draft: Pick<TelemetryDraft, "destinations">,
): number {
  return draft.destinations.reduce(
    (total, destination) =>
      total +
      (destination.kind === "file"
        ? destination.file.max_megabytes *
          (destination.file.max_backups + 1) *
          destination.signals.length
        : destination.http.queue_megabytes * 2),
    0,
  );
}

export function httpEndpointHasSignalPath(endpoint: string): boolean {
  try {
    return /\/v1\/(traces|metrics|logs)\/*$/.test(new URL(endpoint).pathname);
  } catch {
    return false;
  }
}

export function httpSignalEndpoints(
  endpoint: string,
  signals: string[],
): string[] {
  try {
    const url = new URL(endpoint);
    if (
      !/^https?:\/\/[^/]/i.test(endpoint) ||
      !url.hostname ||
      url.username ||
      url.password ||
      httpEndpointHasSignalPath(endpoint) ||
      /[\s?#]/.test(endpoint)
    ) {
      return [];
    }
    const base = endpoint.replace(/\/+$/, "");
    return signals.map((signal) => `${base}/v1/${signal}`);
  } catch {
    return [];
  }
}

export function toggleItem(
  items: string[],
  item: string,
  checked: boolean,
): string[] {
  return checked ? [...items, item] : items.filter((value) => value !== item);
}
