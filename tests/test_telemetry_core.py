from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from palmimo_portal.core.telemetry import (
    StoredTelemetryError,
    TelemetryHeaderReentryRequiredError,
    TelemetrySettings,
    TelemetryValidationError,
    default_settings,
    render_collector_config,
    resolve_settings,
    settings_from_json,
    settings_to_json,
)


def request(*, http: bool = False) -> dict[str, Any]:
    raw = json.loads(settings_to_json(default_settings()))
    raw.pop("schema")
    if http:
        raw["destinations"] = [
            {
                "kind": "otlp_http",
                "label": "Backend",
                "signals": ["traces", "logs", "metrics"],
                "otlp_http": {
                    "endpoint": "https://example.com",
                    "headers": [],
                    "compression": "gzip",
                    "queue_megabytes": 16,
                },
            }
        ]
    return raw


def resolved(raw: object) -> TelemetrySettings:
    return resolve_settings(raw, default_settings(), id_factory=lambda: "1234abcd")


_FIELD_CASES: list[tuple[bool, str, list[Any], list[Any]]] = [
    (False, "destinations.0.label", ["a", "x" * 64], ["", "x" * 65, "a\n", "a\x7f"]),
    (False, "destinations.0.file.max_megabytes", [1, 256], [0, 257, True, 1.5]),
    (False, "destinations.0.file.max_backups", [1, 32], [0, 33]),
    (False, "destinations.0.file.max_days", [0, 365], [-1, 366]),
    (False, "host_metrics.interval_seconds", [10, 3600], [9, 3601]),
    (True, "destinations.0.otlp_http.queue_megabytes", [16, 1024], [15, 1025]),
    (True, "destinations.0.otlp_http.compression", ["gzip", "none"], ["zip", None]),
    (
        False,
        "destinations.0.file.path_prefix",
        ["", "a/", "a/b/" + "x" * 32, "a" * 32],
        ["../", "/a", "a/b/c/", "a" * 33, "A", "a.b", "a//"],
    ),
    (
        True,
        "destinations.0.otlp_http.endpoint",
        ["http://example.com", "https://example.com/" + "a" * 2028],
        [
            "https://example.com/" + "a" * 2029,
            "/relative",
            "ftp://example.com",
            "http://user:pass@host",
            "http://host?x",
            "http://host#x",
            "http://host/ ",
            "http://host/\n",
            "http://",
            "http://127.0.0.1:4318",
            "http://0.0.0.0:4318",
            "http://[::]:4318",
            "http://[::ffff:0.0.0.0]:4318",
            "http://127.0.0.1.:4318",
            "http://[::1]:4318",
            "http://[::ffff:127.0.0.1]:4318",
            "http://localhost:4318",
            "http://host:99999",
        ],
    ),
]


@pytest.mark.parametrize(
    ("http", "path", "value", "valid"),
    [
        (http, path, value, valid)
        for http, path, accepted, rejected in _FIELD_CASES
        for valid, values in [(True, accepted), (False, rejected)]
        for value in values
    ],
)
def test_field_ranges_accept_boundaries_and_reject_outside(http: bool, path: str, value: Any, valid: bool) -> None:
    raw = request(http=http)
    if path.endswith(("max_megabytes", "max_backups")):
        raw["destinations"][0]["signals"] = ["traces"]
    if path.endswith("max_megabytes"):
        raw["destinations"][0]["file"]["max_backups"] = 1
    target: Any = raw
    parts = path.split(".")
    for part in parts[:-1]:
        target = target[int(part)] if isinstance(target, list) else target[part]
    target[parts[-1]] = value
    if valid:
        resolved(raw)
    else:
        with pytest.raises(TelemetryValidationError) as exc:
            resolved(raw)
        assert exc.value.params["location"] == path


@pytest.mark.parametrize(("count", "valid"), [(0, False), (1, True), (8, True), (9, False)])
def test_destination_count_is_bounded(count: int, valid: bool) -> None:
    raw = request()
    base = raw["destinations"][0]
    raw["destinations"] = [
        dict(base, id=None, file=dict(base["file"], path_prefix=f"p{i}/", max_megabytes=4)) for i in range(count)
    ]
    for destination in raw["destinations"]:
        destination.pop("id")
    ids = iter(f"{i:08d}" for i in range(count))
    if valid:
        resolve_settings(raw, default_settings(), id_factory=lambda: next(ids))
    else:
        with pytest.raises(TelemetryValidationError) as exc:
            resolved(raw)
        assert exc.value.params["location"] == "destinations"


@pytest.mark.parametrize(
    ("headers", "valid"),
    [
        ([], True),
        ([{"name": f"X-{i}", "value": "v"} for i in range(16)], True),
        ([{"name": f"X-{i}", "value": "v"} for i in range(17)], False),
        ([{"name": "a" * 64, "value": " "}], True),
        ([{"name": "a", "value": "~" * 4096}], True),
        ([{"name": "", "value": "x"}], False),
        ([{"name": "a" * 65, "value": "x"}], False),
        ([{"name": "x_y", "value": "x"}], False),
        ([{"name": "x", "value": ""}], False),
        ([{"name": "x", "value": "x" * 4097}], False),
        ([{"name": "x", "value": "\t"}], False),
        ([{"name": "x", "value": "\x7f"}], False),
        ([{"name": "x", "value": "é"}], False),
        ([{"name": "X", "value": "a"}, {"name": "x", "value": "b"}], False),
        ([{"name": "x", "value": "v", "keep": True}], False),
    ],
)
def test_headers_enforce_count_names_values_and_uniqueness(headers: list[Any], valid: bool) -> None:
    raw = request(http=True)
    raw["destinations"][0]["otlp_http"]["headers"] = headers
    if valid:
        resolved(raw)
    else:
        with pytest.raises(TelemetryValidationError) as exc:
            resolved(raw)
        assert exc.value.params["location"].startswith("destinations.0.otlp_http.headers")


@pytest.mark.parametrize(
    ("enabled", "scrapers", "signals", "valid"),
    [
        (False, [], ["traces"], True),
        (True, ["cpu"], ["metrics"], True),
        (
            True,
            ["cpu", "memory", "load", "filesystem", "network", "paging", "processes", "system", "temperature"],
            ["metrics"],
            True,
        ),
        (True, [], ["metrics"], False),
        (True, ["cpu"], ["traces"], False),
        (False, ["unknown"], ["metrics"], False),
        (False, ["cpu", "cpu"], ["metrics"], False),
        (False, [], [], False),
        (False, [], ["unknown"], False),
        (False, [], ["metrics", "metrics"], False),
    ],
)
def test_host_metrics_and_signals_require_valid_subsets_and_a_destination(
    enabled: bool, scrapers: list[str], signals: list[str], valid: bool
) -> None:
    raw = request()
    raw["host_metrics"].update(enabled=enabled, scrapers=scrapers)
    raw["destinations"][0]["signals"] = signals
    if valid:
        resolved(raw)
    else:
        with pytest.raises(TelemetryValidationError):
            resolved(raw)


@pytest.mark.parametrize(("signals", "valid"), [(["logs"], True), (["traces"], False)])
def test_file_paths_cannot_overlap_for_selected_signals(signals: list[str], valid: bool) -> None:
    raw = request()
    raw["destinations"][0]["signals"] = ["traces"]
    raw["destinations"].append(dict(raw["destinations"][0], id=None, signals=signals))
    raw["destinations"][1].pop("id")
    if valid:
        resolved(raw)
    else:
        with pytest.raises(TelemetryValidationError) as exc:
            resolved(raw)
        assert exc.value.params["location"] == "destinations.1.file.path_prefix"


@pytest.mark.parametrize(("queue", "valid"), [(1008, True), (1009, False)])
def test_disk_budget_includes_rotations_signals_and_double_queue(queue: int, valid: bool) -> None:
    raw = request(http=True)
    raw["destinations"][0]["otlp_http"]["queue_megabytes"] = queue
    local = request()["destinations"][0]
    local.update(signals=["traces", "logs"])
    local["file"].update(max_megabytes=8, max_backups=1)
    raw["destinations"].append(local)
    if valid:
        resolved(raw)
    else:
        with pytest.raises(TelemetryValidationError) as exc:
            resolved(raw)
        assert exc.value.params["location"] == "destinations"


def test_keep_preserves_saved_value_case_insensitively() -> None:
    raw = request(http=True)
    raw["destinations"][0]["otlp_http"]["headers"] = [{"name": "Authorization", "value": "secret"}]
    saved = resolved(raw)
    raw["destinations"][0].update(id="1234abcd", label="Renamed")
    raw["destinations"][0]["otlp_http"]["headers"] = [{"name": "authorization", "keep": True}]
    updated = resolve_settings(raw, saved)
    assert updated.destinations[0].otlp_http is not None
    assert updated.destinations[0].otlp_http.headers[0].value == "secret"
    assert updated.destinations[0].id == "1234abcd"


@pytest.mark.parametrize("change", ["new", "missing", "unknown", "duplicate", "kind"])
def test_keep_and_ids_reject_unmatched_or_ambiguous_destinations(change: str) -> None:
    raw = request(http=True)
    saved = resolved(raw)
    if change != "new":
        raw["destinations"][0]["id"] = "1234abcd" if change != "unknown" else "unknown1"
    raw["destinations"][0]["otlp_http"]["headers"] = [{"name": "x", "keep": True}]
    if change == "duplicate":
        raw["destinations"][0]["otlp_http"]["headers"] = []
        raw["destinations"].append(raw["destinations"][0])
    if change == "kind":
        raw = request()
        raw["destinations"][0]["id"] = "1234abcd"
    with pytest.raises(TelemetryValidationError):
        resolve_settings(raw, saved)


@pytest.mark.parametrize("keep", [False, True])
def test_endpoint_change_rotates_id_and_requires_header_reentry(keep: bool) -> None:
    raw = request(http=True)
    raw["destinations"][0]["otlp_http"]["headers"] = [{"name": "x", "value": "secret"}]
    saved = resolved(raw)
    raw["destinations"][0]["id"] = "1234abcd"
    raw["destinations"][0]["otlp_http"]["endpoint"] = "https://other.example.com"
    if keep:
        raw["destinations"][0]["otlp_http"]["headers"] = [{"name": "x", "keep": True}]
        with pytest.raises(TelemetryHeaderReentryRequiredError) as exc:
            resolve_settings(raw, saved)
        assert exc.value.code == "telemetry_header_reentry_required"
    else:
        result = resolve_settings(raw, saved, id_factory=lambda: "abcd1234")
        assert result.destinations[0].id == "abcd1234"


def test_new_ids_avoid_saved_and_other_new_destinations() -> None:
    raw = request(http=True)
    saved = resolved(raw)
    raw["destinations"].append(raw["destinations"][0])
    ids: Iterator[str] = iter(["1234abcd", "aaaaaaaa", "aaaaaaaa", "bbbbbbbb"])
    result = resolve_settings(raw, saved, id_factory=lambda: next(ids))
    assert [d.id for d in result.destinations] == ["aaaaaaaa", "bbbbbbbb"]


@pytest.mark.parametrize("http", [False, True])
def test_saved_json_round_trip_preserves_settings(http: bool) -> None:
    raw = request(http=http)
    raw["host_metrics"]["enabled"] = True
    if http:
        raw["destinations"][0]["otlp_http"]["headers"] = [{"name": "Authorization", "value": "Bearer ${env:HOME}"}]
    settings = resolved(raw)
    assert settings_from_json(settings_to_json(settings)) == settings


@pytest.mark.parametrize("payload", [b"{", b"[]", b'{"schema":true}', b'{"schema":2}', b"{}"])
def test_corrupt_saved_json_raises_storage_error(payload: bytes) -> None:
    with pytest.raises(StoredTelemetryError):
        settings_from_json(payload)


@pytest.mark.parametrize("change", ["id", "reserved_id", "keep", "range", "extra", "host_type", "signals_type"])
def test_saved_json_validates_shape_and_ranges(change: str) -> None:
    raw = json.loads(settings_to_json(default_settings()))
    if change == "id":
        raw["destinations"][0]["id"] = "../escape"
    elif change == "reserved_id":
        raw["destinations"][0]["id"] = "journald"
    elif change == "keep":
        raw = request(http=True)
        raw["schema"] = 1
        raw["destinations"][0]["id"] = "1234abcd"
        raw["destinations"][0]["otlp_http"]["headers"] = [{"name": "x", "keep": True}]
    elif change == "range":
        raw["host_metrics"]["interval_seconds"] = 0
    elif change == "extra":
        raw["extra"] = 1
    elif change == "host_type":
        raw["host_metrics"]["enabled"] = 1
    else:
        raw["destinations"][0]["signals"] = "traces"
    with pytest.raises(StoredTelemetryError):
        settings_from_json(json.dumps(raw))


def test_default_render_matches_image_processing_and_local_outputs() -> None:
    settings = default_settings()
    config = json.loads(render_collector_config(settings))
    assert config["receivers"] == {"otlp": {"protocols": {"http": {"endpoint": "127.0.0.1:4318"}}}}
    assert config["extensions"] == {"health_check": {"endpoint": "127.0.0.1:13133"}}
    assert config["processors"] == {
        "memory_limiter": {"check_interval": "1s", "limit_mib": 96, "spike_limit_mib": 24},
        "resource_detection": {"detectors": ["system"], "system": {"hostname_sources": ["os"]}, "override": False},
        "batch": {"timeout": "5s", "send_batch_size": 512, "send_batch_max_size": 1024},
    }
    assert config["exporters"]["file/local_traces"] == {
        "path": "/var/log/palmimo/telemetry/traces.jsonl",
        "format": "json",
        "rotation": {"max_megabytes": 32, "max_backups": 8, "max_days": 14},
    }
    assert set(config["service"]["pipelines"]) == {"traces", "logs", "metrics"}
    assert config["service"]["pipelines"]["traces"] == {
        "receivers": ["otlp"],
        "processors": ["memory_limiter", "resource_detection", "batch"],
        "exporters": ["file/local_traces"],
    }
    assert config["service"]["telemetry"] == {"metrics": {"level": "none"}}
    assert render_collector_config(settings) == render_collector_config(settings)


def test_render_routes_selected_signals_host_metrics_and_persistent_queues() -> None:
    raw = request(http=True)
    raw["host_metrics"].update(enabled=True, scrapers=["temperature", "cpu"])
    raw["destinations"][0]["signals"] = ["metrics", "logs", "traces"]
    raw["destinations"][0]["otlp_http"].update(
        endpoint="https://example.com/${env:HOME}", headers=[{"name": "x", "value": "${env:HOME}"}]
    )
    local = request()["destinations"][0]
    local["signals"] = ["metrics"]
    raw["destinations"].append(local)
    config = json.loads(render_collector_config(resolved(raw)))
    exporter = config["exporters"]["otlp_http/1234abcd"]
    assert exporter["endpoint"] == "https://example.com/$${env:HOME}"
    assert exporter["headers"] == {"x": "$${env:HOME}"}
    assert exporter["sending_queue"] == {"storage": "file_storage/1234abcd", "sizer": "bytes", "queue_size": 5592405}
    assert exporter["retry_on_failure"] == {"max_elapsed_time": 0}
    assert config["extensions"]["file_storage/1234abcd"] == {
        "directory": "/var/lib/palmimo/otelcol-state/queue/1234abcd",
        "create_directory": True,
        "compaction": {"directory": "/var/lib/palmimo/otelcol-state/queue/1234abcd", "on_start": True},
    }
    assert config["receivers"]["host_metrics"] == {
        "collection_interval": "30s",
        "scrapers": {"hardware": {}, "cpu": {}},
    }
    pipelines = config["service"]["pipelines"]
    assert pipelines["metrics"]["receivers"] == ["otlp", "host_metrics"]
    assert pipelines["metrics"]["exporters"] == ["otlp_http/1234abcd", "file/local_metrics"]
    assert pipelines["traces"]["exporters"] == ["otlp_http/1234abcd"]
    raw["destinations"][0]["signals"] = []
    config = json.loads(render_collector_config(resolved(raw)))
    assert set(config["service"]["pipelines"]) == {"metrics"}
    assert "otlp_http/1234abcd" not in config["exporters"]
    assert "file_storage/1234abcd" in config["extensions"]


@pytest.mark.parametrize("platform_version", [13, 14])
@pytest.mark.parametrize("local_logs", [False, True])
def test_power_renders_canonical_journal_and_log_routes(platform_version: int, local_logs: bool) -> None:
    raw = request(http=True)
    raw["host_metrics"].update(enabled=True, scrapers=["cpu", "power"])
    local = request()["destinations"][0]
    local["signals"] = ["metrics", "logs"] if local_logs else ["metrics"]
    raw["destinations"].append(local)
    config = json.loads(render_collector_config(resolved(raw), platform_version=platform_version))
    assert config["receivers"]["journald/power"] == {
        "matches": [{"_TRANSPORT": "kernel"}],
        "grep": "Undervoltage detected|Voltage normalised",
        "start_at": "beginning",
        "storage": "file_storage/journald",
        "convert_to_semantic_conventions": True,
    }
    assert config["extensions"]["file_storage/journald"] == {
        "directory": "/var/lib/palmimo/otelcol-state/queue/journald",
        "create_directory": True,
    }
    assert "file_storage/journald" in config["service"]["extensions"]
    pipelines = config["service"]["pipelines"]
    assert pipelines["logs/power"] == {
        "receivers": ["journald/power"],
        "processors": pipelines["metrics"]["processors"],
        "exporters": pipelines["logs"]["exporters"],
    }
    assert pipelines["logs"]["exporters"] == ["otlp_http/1234abcd"] + (["file/local_logs"] if local_logs else [])
    assert config["receivers"]["host_metrics"]["scrapers"] == {"cpu": {}}


@pytest.mark.parametrize(
    ("enabled", "scrapers", "platform_version"),
    [
        (True, ["cpu", "power"], 12),
        (True, ["cpu", "power"], None),
        (False, ["cpu", "power"], 13),
        (True, ["cpu"], 13),
    ],
)
def test_power_is_omitted_when_unsupported_or_not_selected(
    enabled: bool, scrapers: list[str], platform_version: int | None
) -> None:
    raw = request()
    raw["host_metrics"].update(enabled=enabled, scrapers=scrapers)
    config = json.loads(render_collector_config(resolved(raw), platform_version=platform_version))
    assert "journald/power" not in config["receivers"]
    assert "file_storage/journald" not in config["extensions"]
    assert "logs/power" not in config["service"]["pipelines"]


@pytest.mark.parametrize("platform_version", [None, 12, 13])
def test_power_only_omits_empty_host_metrics_receiver(platform_version: int | None) -> None:
    raw = request()
    raw["host_metrics"].update(enabled=True, scrapers=["power"])
    raw["destinations"][0]["signals"] = ["logs"]
    config = json.loads(render_collector_config(resolved(raw), platform_version=platform_version))
    assert "host_metrics" not in config["receivers"]
    assert all("host_metrics" not in p["receivers"] for p in config["service"]["pipelines"].values())


def test_new_defaults_exclude_power_without_changing_saved_scrapers() -> None:
    assert "power" not in default_settings().host_metrics.scrapers
    raw = request()
    raw["host_metrics"]["scrapers"] = ["cpu", "temperature"]
    assert settings_from_json(settings_to_json(resolved(raw))).host_metrics.scrapers == ("cpu", "temperature")
