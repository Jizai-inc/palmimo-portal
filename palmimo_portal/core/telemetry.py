from __future__ import annotations

import ipaddress
import json
import re
import secrets
import string
import unicodedata
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, NoReturn
from urllib.parse import urlsplit


SIGNALS = ("traces", "logs", "metrics")
# Older launchers discard the entire configuration when they encounter journald.
POWER_MIN_PLATFORM_VERSION = 13
TELEMETRY_LOG_ROOT = "/var/log/palmimo/telemetry"
SCRAPERS = ("cpu", "memory", "load", "filesystem", "network", "paging", "processes", "system", "temperature", "power")
_PREFIX = re.compile(r"(?:[a-z0-9][a-z0-9_-]{0,31}/){0,2}(?:[a-z0-9][a-z0-9_-]{0,31})?")
_RESERVED_IDS = frozenset({"journald"})
_ID = re.compile(r"(?:local|[a-z0-9]{8})")
_SIGNAL_PATH = re.compile(r"/v1/(?:traces|metrics|logs)/*$")


class TelemetryValidationError(ValueError):
    code = "validation_error"

    def __init__(self, location: str, reason: str) -> None:
        self.params = {"location": location, "reason": reason}
        super().__init__(f"{location}: {reason}")


class TelemetryHeaderReentryRequiredError(TelemetryValidationError):
    code = "telemetry_header_reentry_required"


class StoredTelemetryError(ValueError):
    pass


@dataclass(frozen=True)
class TelemetryHeader:
    name: str
    value: str


@dataclass(frozen=True)
class HostMetrics:
    enabled: bool = False
    interval_seconds: int = 30
    scrapers: tuple[str, ...] = ("cpu", "memory", "load", "filesystem", "network", "temperature")


@dataclass(frozen=True)
class FileDestination:
    path_prefix: str = ""
    max_megabytes: int = 32
    max_backups: int = 8
    max_days: int = 14


@dataclass(frozen=True)
class OtlpHttpDestination:
    endpoint: str
    headers: tuple[TelemetryHeader, ...] = ()
    compression: str = "gzip"
    queue_megabytes: int = 256


@dataclass(frozen=True)
class TelemetryDestination:
    id: str
    kind: str
    label: str
    signals: tuple[str, ...]
    file: FileDestination | None = None
    otlp_http: OtlpHttpDestination | None = None


@dataclass(frozen=True)
class TelemetrySettings:
    host_metrics: HostMetrics
    destinations: tuple[TelemetryDestination, ...]


def default_settings() -> TelemetrySettings:
    return TelemetrySettings(
        HostMetrics(), (TelemetryDestination("local", "file", "Local", SIGNALS, FileDestination()),)
    )


def _fail(location: str, reason: str) -> NoReturn:
    raise TelemetryValidationError(location, reason)


def _object(raw: Any, location: str, required: set[str], optional: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        _fail(location, "expected_object")
    if required - raw.keys() or raw.keys() - required - (optional or set()):
        _fail(location, "invalid_fields")
    return raw


def _array(raw: Any, location: str, minimum: int, maximum: int) -> list[Any]:
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        _fail(location, "invalid_array_length")
    return raw


def _integer(raw: Any, location: str, minimum: int, maximum: int) -> int:
    if type(raw) is not int or not minimum <= raw <= maximum:
        _fail(location, "integer_out_of_range")
    return raw


def _text(raw: Any, location: str, minimum: int, maximum: int) -> str:
    if not isinstance(raw, str) or not minimum <= len(raw) <= maximum:
        _fail(location, "invalid_string_length")
    return raw


def _subset(raw: Any, location: str, choices: tuple[str, ...]) -> tuple[str, ...]:
    values = _array(raw, location, 0, len(choices))
    if any(not isinstance(item, str) or item not in choices for item in values) or len(set(values)) != len(values):
        _fail(location, "invalid_subset")
    return tuple(values)


def _endpoint(raw: Any, location: str) -> str:
    value = _text(raw, location, 1, 2048)
    if any(c.isspace() or unicodedata.category(c) == "Cc" for c in value) or "?" in value or "#" in value:
        _fail(location, "invalid_url")
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
    except ValueError:
        _fail(location, "invalid_url")
    if url.scheme not in ("http", "https") or not host or url.username is not None or url.password is not None:
        _fail(location, "invalid_url")
    loopback = host.lower().rstrip(".") == "localhost"
    try:
        address = ipaddress.ip_address(host.rstrip("."))
        loopback |= address.is_loopback or address.is_unspecified
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            loopback |= address.ipv4_mapped.is_loopback or address.ipv4_mapped.is_unspecified
    except ValueError:
        pass
    if loopback and port == 4318:
        _fail(location, "collector_loopback")
    return value


def _random_id() -> str:
    return "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(8))


def _headers(
    raw: Any, location: str, previous: OtlpHttpDestination | None, *, stored: bool, endpoint_changed: bool
) -> tuple[TelemetryHeader, ...]:
    result = []
    names: set[str] = set()
    old = {h.name.lower(): h.value for h in previous.headers} if previous else {}
    for index, item in enumerate(_array(raw, location, 0, 16)):
        path = f"{location}.{index}"
        header = _object(item, path, {"name"}, {"value"} if stored else {"value", "keep"})
        name = _text(header["name"], f"{path}.name", 1, 64)
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", name) or name.lower() in names:
            _fail(f"{path}.name", "invalid_or_duplicate_header_name")
        names.add(name.lower())
        if "value" in header and "keep" not in header:
            value = _text(header["value"], f"{path}.value", 1, 4096)
            if any(not 32 <= ord(c) <= 126 for c in value):
                _fail(f"{path}.value", "expected_visible_ascii")
        elif not stored and header.get("keep") is True and "value" not in header:
            if endpoint_changed:
                raise TelemetryHeaderReentryRequiredError(path, "endpoint_changed")
            if name.lower() not in old:
                _fail(path, "header_not_found")
            value = old[name.lower()]
        else:
            _fail(path, "expected_value_or_keep")
        result.append(TelemetryHeader(name, value))
    return tuple(result)


def _parse(
    raw: object,
    previous: TelemetrySettings | None,
    *,
    stored: bool,
    id_factory: Callable[[], str],
    power_available: bool = True,
) -> TelemetrySettings:
    root = _object(raw, "settings", {"host_metrics", "destinations"})
    host = _object(root["host_metrics"], "host_metrics", {"enabled", "interval_seconds", "scrapers"})
    if type(host["enabled"]) is not bool:
        _fail("host_metrics.enabled", "expected_boolean")
    host_metrics = HostMetrics(
        host["enabled"],
        _integer(host["interval_seconds"], "host_metrics.interval_seconds", 10, 3600),
        _subset(host["scrapers"], "host_metrics.scrapers", SCRAPERS),
    )
    if not stored and not power_available and "power" in host_metrics.scrapers:
        _fail("host_metrics.scrapers", "power_unavailable")
    old = {d.id: d for d in previous.destinations} if previous else {}
    reserved = set(old) | _RESERVED_IDS
    seen: set[str] = set()
    paths: set[str] = set()
    destinations = []
    disk_mb = 0
    for index, item in enumerate(_array(root["destinations"], "destinations", 1, 8)):
        path = f"destinations.{index}"
        common = _object(item, path, {"kind", "label", "signals"}, {"id", "file", "otlp_http"})
        kind = common["kind"]
        if kind not in ("file", "otlp_http"):
            _fail(f"{path}.kind", "unknown_kind")
        _object(common, path, {"kind", "label", "signals", kind} | ({"id"} if stored else set()), {"id"})
        label = _text(common["label"], f"{path}.label", 1, 64)
        if any(unicodedata.category(c) == "Cc" for c in label):
            _fail(f"{path}.label", "control_character")
        signals = _subset(common["signals"], f"{path}.signals", SIGNALS)
        destination_id = common.get("id")
        prior = None
        if "id" in common:
            if (
                not isinstance(destination_id, str)
                or not _ID.fullmatch(destination_id)
                or destination_id in _RESERVED_IDS
            ):
                _fail(f"{path}.id", "invalid_id")
            if destination_id in seen:
                _fail(f"{path}.id", "duplicate_id")
            seen.add(destination_id)
            if not stored:
                prior = old.get(destination_id)
                if prior is None:
                    _fail(f"{path}.id", "unknown_id")
                if prior.kind != kind:
                    _fail(f"{path}.kind", "id_kind_mismatch")
            if destination_id == "local" and kind != "file":
                _fail(f"{path}.id", "local_requires_file")
            reserved.add(destination_id)
        file = None
        http = None
        changed = False
        if kind == "file":
            spec = _object(common[kind], f"{path}.file", {"path_prefix", "max_megabytes", "max_backups", "max_days"})
            prefix = _text(spec["path_prefix"], f"{path}.file.path_prefix", 0, 98)
            if not _PREFIX.fullmatch(prefix):
                _fail(f"{path}.file.path_prefix", "invalid_prefix")
            file = FileDestination(
                prefix,
                _integer(spec["max_megabytes"], f"{path}.file.max_megabytes", 1, 256),
                _integer(spec["max_backups"], f"{path}.file.max_backups", 1, 32),
                _integer(spec["max_days"], f"{path}.file.max_days", 0, 365),
            )
            for signal in signals:
                filename = f"{prefix}{signal}.jsonl"
                if filename in paths:
                    _fail(f"{path}.file.path_prefix", "overlapping_path")
                paths.add(filename)
            disk_mb += file.max_megabytes * (file.max_backups + 1) * len(signals)
        else:
            spec = _object(common[kind], f"{path}.otlp_http", {"endpoint", "headers", "compression", "queue_megabytes"})
            endpoint = _endpoint(spec["endpoint"], f"{path}.otlp_http.endpoint")
            if not stored and _SIGNAL_PATH.search(urlsplit(endpoint).path):
                _fail(f"{path}.otlp_http.endpoint", "signal_path_in_endpoint")
            prior_http = prior.otlp_http if prior else None
            changed = prior_http is not None and prior_http.endpoint != endpoint
            headers = _headers(
                spec["headers"], f"{path}.otlp_http.headers", prior_http, stored=stored, endpoint_changed=changed
            )
            if spec["compression"] not in ("gzip", "none"):
                _fail(f"{path}.otlp_http.compression", "invalid_compression")
            queue = _integer(spec["queue_megabytes"], f"{path}.otlp_http.queue_megabytes", 16, 1024)
            http = OtlpHttpDestination(endpoint, headers, spec["compression"], queue)
            disk_mb += queue * 2
        destinations.append(
            TelemetryDestination("" if changed else (destination_id or ""), kind, label, signals, file, http)
        )
    if not any(d.signals for d in destinations):
        _fail("destinations", "signal_required")
    if host_metrics.enabled:
        if not host_metrics.scrapers:
            _fail("host_metrics.scrapers", "scraper_required")
        if any(s != "power" for s in host_metrics.scrapers) and not any("metrics" in d.signals for d in destinations):
            _fail("host_metrics.enabled", "metrics_destination_required")
        if "power" in host_metrics.scrapers and not any("logs" in d.signals for d in destinations):
            _fail("host_metrics.scrapers", "logs_destination_required")
    if disk_mb > 2048:
        _fail("destinations", "disk_budget_exceeded")
    assigned = []
    for destination in destinations:
        if not destination.id:
            while True:
                generated = id_factory()
                if not isinstance(generated, str) or not re.fullmatch(r"[a-z0-9]{8}", generated):
                    raise ValueError("id_factory must return eight lowercase letters or digits")
                if generated not in reserved:
                    break
            reserved.add(generated)
            destination = TelemetryDestination(
                generated,
                destination.kind,
                destination.label,
                destination.signals,
                destination.file,
                destination.otlp_http,
            )
        assigned.append(destination)
    return TelemetrySettings(host_metrics, tuple(assigned))


def resolve_settings(
    raw: object,
    previous: TelemetrySettings,
    *,
    id_factory: Callable[[], str] = _random_id,
    power_available: bool = True,
) -> TelemetrySettings:
    """Resolve request IDs and header keeps against the saved settings."""
    return _parse(raw, previous, stored=False, id_factory=id_factory, power_available=power_available)


def _settings_dict(settings: TelemetrySettings) -> dict[str, Any]:
    destinations = []
    for destination in settings.destinations:
        item = asdict(destination)
        item.pop("otlp_http" if destination.kind == "file" else "file")
        item["signals"] = list(destination.signals)
        if destination.otlp_http is not None:
            item["otlp_http"]["headers"] = [asdict(header) for header in destination.otlp_http.headers]
        destinations.append(item)
    host = asdict(settings.host_metrics)
    host["scrapers"] = list(settings.host_metrics.scrapers)
    return {"host_metrics": host, "destinations": destinations}


def validate_settings(settings: TelemetrySettings) -> None:
    _parse(_settings_dict(settings), None, stored=True, id_factory=_random_id)


def settings_to_json(settings: TelemetrySettings) -> bytes:
    validate_settings(settings)
    return json.dumps({"schema": 1, **_settings_dict(settings)}, sort_keys=True, indent=2).encode("utf-8")


def settings_from_json(payload: str | bytes) -> TelemetrySettings:
    try:
        root = _object(json.loads(payload), "settings", {"schema", "host_metrics", "destinations"})
        if type(root["schema"]) is not int or root["schema"] != 1:
            _fail("schema", "unsupported_schema")
        return _parse({k: v for k, v in root.items() if k != "schema"}, None, stored=True, id_factory=_random_id)
    except (ValueError, UnicodeError) as exc:
        raise StoredTelemetryError("Invalid saved telemetry settings") from exc


def render_collector_config(settings: TelemetrySettings, *, platform_version: int | None = None) -> bytes:
    validate_settings(settings)
    receivers: dict[str, Any] = {"otlp": {"protocols": {"http": {"endpoint": "127.0.0.1:4318"}}}}
    scrapers = [s for s in settings.host_metrics.scrapers if s != "power"] if settings.host_metrics.enabled else []
    power = (
        settings.host_metrics.enabled
        and "power" in settings.host_metrics.scrapers
        and platform_version is not None
        and platform_version >= POWER_MIN_PLATFORM_VERSION
    )
    if scrapers:
        receivers["host_metrics"] = {
            "collection_interval": f"{settings.host_metrics.interval_seconds}s",
            "scrapers": {"hardware" if scraper == "temperature" else scraper: {} for scraper in scrapers},
        }
    processors = {
        "memory_limiter": {"check_interval": "1s", "limit_mib": 96, "spike_limit_mib": 24},
        "resource_detection": {"detectors": ["system"], "system": {"hostname_sources": ["os"]}, "override": False},
        # The file exporter refuses a write larger than its file size, so a batch is capped in items too.
        "batch": {"timeout": "5s", "send_batch_size": 512, "send_batch_max_size": 1024},
    }
    extensions: dict[str, Any] = {"health_check": {"endpoint": "127.0.0.1:13133"}}
    if power:
        receivers["journald/power"] = {
            "matches": [{"_TRANSPORT": "kernel"}],
            "grep": "Undervoltage detected|Voltage normalised",
            "start_at": "beginning",
            "storage": "file_storage/journald",
            "convert_to_semantic_conventions": True,
        }
        extensions["file_storage/journald"] = {
            "directory": "/var/lib/palmimo/otelcol-state/queue/journald",
            "create_directory": True,
        }
    exporters: dict[str, Any] = {}
    routes: dict[str, list[str]] = {signal: [] for signal in SIGNALS}
    for destination in settings.destinations:
        if destination.file is not None:
            for signal in destination.signals:
                name = f"file/{destination.id}_{signal}"
                spec = asdict(destination.file)
                prefix = spec.pop("path_prefix")
                exporters[name] = {
                    "path": f"{TELEMETRY_LOG_ROOT}/{prefix}{signal}.jsonl",
                    "format": "json",
                    "rotation": spec,
                }
                routes[signal].append(name)
        elif destination.otlp_http is not None:
            http = destination.otlp_http
            storage = f"file_storage/{destination.id}"
            directory = f"/var/lib/palmimo/otelcol-state/queue/{destination.id}"
            extensions[storage] = {
                "directory": directory,
                "create_directory": True,
                "compaction": {"directory": directory, "on_start": True},
            }
            if not destination.signals:
                continue
            name = f"otlp_http/{destination.id}"
            endpoint = urlsplit(http.endpoint)
            exporters[name] = {
                "endpoint": endpoint._replace(path=_SIGNAL_PATH.sub("", endpoint.path)).geturl(),
                "headers": {h.name: h.value for h in http.headers},
                "compression": http.compression,
                "retry_on_failure": {"max_elapsed_time": 0},
                "sending_queue": {
                    "storage": storage,
                    "sizer": "bytes",
                    "queue_size": http.queue_megabytes * 1024 * 1024 // len(destination.signals),
                },
            }
            for signal in destination.signals:
                routes[signal].append(name)
    pipelines = {
        signal: {
            "receivers": ["otlp"] + (["host_metrics"] if signal == "metrics" and scrapers else []),
            "processors": list(processors),
            "exporters": names,
        }
        for signal, names in routes.items()
        if names
    }
    if power:
        pipelines["logs/power"] = {
            "receivers": ["journald/power"],
            "processors": list(processors),
            "exporters": routes["logs"],
        }
    config = {
        "receivers": receivers,
        "processors": processors,
        "extensions": extensions,
        "exporters": exporters,
        "service": {
            "extensions": list(extensions),
            "telemetry": {"metrics": {"level": "none"}},
            "pipelines": pipelines,
        },
    }
    return json.dumps(_escape(config), sort_keys=True, indent=2).encode("utf-8")


def _escape(value: Any) -> Any:
    if isinstance(value, str):
        return value.replace("$", "$$")
    if isinstance(value, dict):
        return {_escape(k): _escape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_escape(item) for item in value]
    return value
