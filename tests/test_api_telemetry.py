from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO, Literal

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from palmimo_portal.adapters import telemetry_files
from palmimo_portal.adapters.telemetry_files import DirectoryTelemetryFilesPort
from palmimo_portal.core.telemetry import (
    default_settings,
    render_collector_config,
    settings_from_json,
    settings_to_json,
)
from palmimo_portal.ports import Identity, PlatformInstalled, PolkitDeniedError
from palmimo_portal.testing.fakes import FakeAdapterBundle


CSRF_HEADERS = {"X-Requested-With": "PalmimoPortal"}
URL = "/api/v1/telemetry"


def _login(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=CSRF_HEADERS)
    adapters.saved_networks.save("home", "", first=False)
    client.post("/api/v1/auth/login", json={"password": "hunter2"}, headers=CSRF_HEADERS)


def _settings(*, http: bool = False) -> dict[str, Any]:
    raw = json.loads(settings_to_json(default_settings()))
    raw.pop("schema")
    if http:
        raw["destinations"].append(
            {
                "kind": "otlp_http",
                "label": "Backend",
                "signals": ["metrics"],
                "otlp_http": {
                    "endpoint": "https://example.com",
                    "headers": [{"name": "Authorization", "value": "private-value"}],
                    "compression": "gzip",
                    "queue_megabytes": 16,
                },
            }
        )
    return raw


@pytest.mark.parametrize("available", [False, True])
@pytest.mark.parametrize("reason", ["missing", "validate_timeout"])
def test_telemetry_get_returns_defaults_and_availability(
    client: TestClient, adapters: FakeAdapterBundle, available: bool, reason: Literal["missing", "validate_timeout"]
) -> None:
    _login(client, adapters)
    adapters.telemetry_runtime.binary_present = available
    launcher = adapters.telemetry_runtime.launcher
    assert launcher is not None
    adapters.telemetry_runtime.launcher = replace(launcher, reason=reason)
    response = client.get(URL)
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is available
    assert body["settings"] == body["defaults"] == _settings()
    assert body["status"] == {
        "journald_readable": None,
        "unit": {"active_state": "active", "sub_state": "running"},
        "source": "default",
        "reason": reason,
        "applied": True,
        "healthy": available,
        "applying": False,
        "saved_unreadable": False,
    }


def test_telemetry_put_applies_and_never_exposes_header_values(client: TestClient, adapters: FakeAdapterBundle) -> None:
    _login(client, adapters)
    response = client.put(URL, json=_settings(http=True), headers=CSRF_HEADERS)
    assert response.status_code == 200
    assert response.json()["status"]["applied"] is True
    assert response.json()["status"]["healthy"] is True
    for result in (response, client.get(URL)):
        assert "private-value" not in result.text
        assert result.json()["settings"]["destinations"][1]["otlp_http"]["headers"] == [
            {"name": "Authorization", "has_value": True}
        ]
    assert adapters.telemetry_store.content is not None
    saved = settings_from_json(adapters.telemetry_store.content)
    assert saved.destinations[1].otlp_http is not None
    assert saved.destinations[1].otlp_http.headers[0].value == "private-value"
    assert adapters.telemetry_unit.restart_calls == [True]


@pytest.mark.parametrize("saved", [False, True])
def test_telemetry_validate_rejection_leaves_everything_unchanged(
    client: TestClient, adapters: FakeAdapterBundle, saved: bool
) -> None:
    _login(client, adapters)
    if saved:
        assert client.put(URL, json=_settings(), headers=CSRF_HEADERS).status_code == 200
    before = (
        adapters.telemetry_store.content,
        adapters.telemetry_config.content,
        list(adapters.telemetry_unit.restart_calls),
    )
    adapters.telemetry_config.reject = True
    response = client.put(URL, json=_settings(http=True), headers=CSRF_HEADERS)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "telemetry_config_rejected"
    assert (
        adapters.telemetry_store.content,
        adapters.telemetry_config.content,
        adapters.telemetry_unit.restart_calls,
    ) == before


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("failure", ["job", "job_timeout_result", "default", "restart"])
def test_telemetry_failed_start_restores_previous_files_and_queues_restart(
    client: TestClient, adapters: FakeAdapterBundle, saved: bool, failure: str
) -> None:
    _login(client, adapters)
    if saved:
        assert client.put(URL, json=_settings(), headers=CSRF_HEADERS).status_code == 200
    before = (adapters.telemetry_store.content, adapters.telemetry_config.content)
    if failure in {"job", "job_timeout_result"}:
        adapters.telemetry_unit.restart_result = "failed" if failure == "job" else "timeout"
    elif failure == "default":
        adapters.telemetry_runtime.source = "default"
    else:
        adapters.telemetry_runtime.healthy_value = False

        def restarted() -> None:
            adapters.telemetry_runtime.restarted()
            current = adapters.telemetry_unit.current
            adapters.telemetry_unit.statuses = [current, replace(current, invocation_id="f" * 32)]

        adapters.telemetry_unit.on_restart = restarted
    response = client.put(URL, json=_settings(http=True), headers=CSRF_HEADERS)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "telemetry_config_failed_to_start"
    assert (adapters.telemetry_store.content, adapters.telemetry_config.content) == before
    assert adapters.telemetry_unit.restart_calls[-2:] == [True, False]


@pytest.mark.parametrize("failure", ["health", "unknown", "stale", "wrong_hash", "job_timeout"])
def test_telemetry_timeout_restores_previous_files_without_real_waiting(
    client: TestClient, adapters: FakeAdapterBundle, failure: str
) -> None:
    _login(client, adapters)
    if failure == "health":
        adapters.telemetry_runtime.healthy_value = False
    elif failure == "unknown":
        adapters.telemetry_runtime.source = "unknown"
    elif failure == "stale":
        adapters.telemetry_unit.on_restart = lambda: None
    elif failure == "wrong_hash":

        def restarted() -> None:
            adapters.telemetry_runtime.restarted()
            launcher = adapters.telemetry_runtime.launcher
            assert launcher is not None
            adapters.telemetry_runtime.launcher = replace(launcher, sha256="0" * 64)

        adapters.telemetry_unit.on_restart = restarted
    else:
        adapters.telemetry_unit.restart_error = TimeoutError()
    response = client.put(URL, json=_settings(), headers=CSRF_HEADERS)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "telemetry_apply_timeout"
    assert adapters.clock.monotonic_value == 90
    assert adapters.telemetry_store.content is None
    assert adapters.telemetry_config.content is None
    assert adapters.telemetry_unit.restart_calls == [True, False]


def test_telemetry_same_applied_content_does_not_restart(client: TestClient, adapters: FakeAdapterBundle) -> None:
    _login(client, adapters)
    for _ in range(2):
        assert client.put(URL, json=_settings(), headers=CSRF_HEADERS).status_code == 200
    assert adapters.telemetry_unit.restart_calls == [True]
    adapters.telemetry_runtime.launcher = None
    assert client.put(URL, json=_settings(), headers=CSRF_HEADERS).status_code == 200
    assert adapters.telemetry_unit.restart_calls == [True, True]


def test_telemetry_polkit_refusal_restores_previous_files(client: TestClient, adapters: FakeAdapterBundle) -> None:
    _login(client, adapters)
    adapters.telemetry_unit.restart_error = PolkitDeniedError("palmimo-otelcol.service", "restart")
    response = client.put(URL, json=_settings(), headers=CSRF_HEADERS)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "polkit_denied"
    assert adapters.telemetry_store.content is None
    assert adapters.telemetry_config.content is None
    assert adapters.telemetry_store.read_pending() is None
    assert adapters.telemetry_unit.restart_calls == [True]


@pytest.mark.parametrize("missing", ["binary", "unit"])
def test_telemetry_unavailable_rejects_put_without_writes(
    client: TestClient, adapters: FakeAdapterBundle, missing: str
) -> None:
    _login(client, adapters)
    if missing == "binary":
        adapters.telemetry_runtime.binary_present = False
    else:
        adapters.telemetry_unit.current = replace(adapters.telemetry_unit.current, load_state="not-found")
    assert client.get(URL).json()["available"] is False
    response = client.put(URL, json=_settings(), headers=CSRF_HEADERS)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "telemetry_unavailable"
    assert adapters.telemetry_store.content is None
    assert adapters.telemetry_config.content is None
    assert adapters.telemetry_unit.restart_calls == []


@pytest.mark.parametrize("change_endpoint", [False, True])
def test_telemetry_keep_preserves_secret_or_requires_reentry_after_endpoint_change(
    client: TestClient, adapters: FakeAdapterBundle, change_endpoint: bool
) -> None:
    _login(client, adapters)
    first = client.put(URL, json=_settings(http=True), headers=CSRF_HEADERS)
    assert first.status_code == 200
    raw = _settings(http=True)
    raw["destinations"][1]["id"] = first.json()["settings"]["destinations"][1]["id"]
    raw["destinations"][1]["otlp_http"]["headers"] = [{"name": "authorization", "keep": True}]
    before = adapters.telemetry_store.content
    if change_endpoint:
        raw["destinations"][1]["otlp_http"]["endpoint"] = "https://other.example.com"
    response = client.put(URL, json=raw, headers=CSRF_HEADERS)
    if change_endpoint:
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "telemetry_header_reentry_required"
        assert adapters.telemetry_store.content == before
    else:
        assert response.status_code == 200
        assert adapters.telemetry_store.content is not None
        saved = settings_from_json(adapters.telemetry_store.content)
        assert saved.destinations[1].otlp_http is not None
        assert saved.destinations[1].otlp_http.headers[0].value == "private-value"
    assert "private-value" not in response.text


def test_telemetry_validation_reports_the_violating_field(client: TestClient, adapters: FakeAdapterBundle) -> None:
    _login(client, adapters)
    raw = _settings()
    raw["host_metrics"]["interval_seconds"] = 9
    response = client.put(URL, json=raw, headers=CSRF_HEADERS)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["params"]["location"] == "host_metrics.interval_seconds"
    assert adapters.telemetry_store.content is None


@pytest.mark.parametrize(
    ("endpoint", "status"),
    [
        ("https://h/v1/logs", 422),
        ("https://h/v1/traces/", 422),
        ("https://h/otlp/v1/metrics", 422),
        ("https://h/otlp", 200),
    ],
)
def test_telemetry_put_rejects_signal_paths_in_http_endpoints(
    client: TestClient, adapters: FakeAdapterBundle, endpoint: str, status: int
) -> None:
    _login(client, adapters)
    raw = _settings(http=True)
    raw["destinations"][1]["otlp_http"]["endpoint"] = endpoint
    response = client.put(URL, json=raw, headers=CSRF_HEADERS)
    assert response.status_code == status
    if status == 422:
        assert response.json()["error"] == {
            "code": "validation_error",
            "params": {"location": "destinations.1.otlp_http.endpoint", "reason": "signal_path_in_endpoint"},
        }
        assert adapters.telemetry_store.content is None


def test_telemetry_saved_signal_path_remains_readable_and_renders_as_base_url(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    _login(client, adapters)
    raw = _settings(http=True)
    raw["destinations"][1]["id"] = "backend1"
    raw["destinations"][1]["otlp_http"]["endpoint"] = "https://h/otlp/v1/logs/"
    adapters.telemetry_store.content = json.dumps({"schema": 1, **raw}).encode()
    response = client.get(URL)
    assert response.status_code == 200
    assert response.json()["status"]["saved_unreadable"] is False
    assert response.json()["settings"]["destinations"][1]["otlp_http"]["endpoint"] == "https://h/otlp/v1/logs/"
    config = json.loads(render_collector_config(settings_from_json(adapters.telemetry_store.content)))
    assert config["exporters"]["otlp_http/backend1"]["endpoint"] == "https://h/otlp"


@pytest.mark.parametrize("gate", ["provisioning", "authentication", "initial", "csrf"])
@pytest.mark.parametrize("method", ["GET", "PUT"])
def test_telemetry_routes_enforce_provisioning_authentication_full_session_and_csrf(
    client: TestClient, adapters: FakeAdapterBundle, gate: str, method: str
) -> None:
    if gate == "csrf" and method == "GET":
        _login(client, adapters)
        assert client.get(URL).status_code == 200
        return
    expected = 409
    if gate != "provisioning":
        adapters.saved_networks.save("home", "", first=False)
        expected = 401
    if gate == "initial":
        adapters.identity.identity = Identity("device-test", "sticker-secret")
        client.post("/api/v1/auth/login", json={"password": "sticker-secret"}, headers=CSRF_HEADERS)
        expected = 403
    if gate == "csrf":
        _login(client, adapters)
        expected = 403
    response = client.request(
        method, URL, json=_settings() if method == "PUT" else None, headers={} if gate == "csrf" else CSRF_HEADERS
    )
    assert response.status_code == expected


@pytest.mark.parametrize("state", ["different", "same", "missing", "invalid", "failed", "unavailable"])
def test_startup_reconciliation_restores_previous_config_when_confirmation_fails(
    app: FastAPI, adapters: FakeAdapterBundle, state: str
) -> None:
    service = app.state.telemetry_service
    saved = settings_to_json(default_settings())
    generated = render_collector_config(default_settings())
    adapters.telemetry_store.content = None if state == "missing" else saved
    adapters.telemetry_config.content = generated if state == "same" else b"old config"
    adapters.telemetry_config.reject = state == "invalid"
    adapters.telemetry_unit.restart_result = "failed" if state == "failed" else "done"
    adapters.telemetry_runtime.binary_present = state != "unavailable"
    service.reconcile()
    if state == "different":
        assert adapters.telemetry_config.content == generated
        assert adapters.telemetry_unit.restart_calls == [True]
    elif state == "failed":
        assert adapters.telemetry_config.content == b"old config"
        assert adapters.telemetry_unit.restart_calls == [True, False]
    else:
        assert adapters.telemetry_config.content == (generated if state == "same" else b"old config")
        assert adapters.telemetry_unit.restart_calls == []
    assert adapters.telemetry_store.content == (None if state == "missing" else saved)


@pytest.mark.parametrize("missing", ["host_metrics", "header_name"])
def test_telemetry_malformed_requests_never_echo_header_values(
    client: TestClient, adapters: FakeAdapterBundle, missing: str
) -> None:
    _login(client, adapters)
    raw = _settings(http=True)
    if missing == "host_metrics":
        raw.pop("host_metrics")
    else:
        raw["destinations"][1]["otlp_http"]["headers"][0].pop("name")
    response = client.put(URL, json=raw, headers=CSRF_HEADERS)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert "private-value" not in response.text
    assert adapters.telemetry_store.content is None


def test_telemetry_startup_reconciliation_runs_in_background(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def reconcile() -> None:
        entered.set()
        release.wait(2)
        finished.set()

    monkeypatch.setattr(app.state.telemetry_service, "reconcile", reconcile)
    try:
        with TestClient(app):
            assert entered.wait(1)
            assert not finished.is_set()
    finally:
        release.set()
    assert finished.wait(1)


def test_telemetry_concurrent_puts_commit_in_lock_order(
    client: TestClient, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    _login(client, adapters)
    staged, release, second_staged = threading.Event(), threading.Event(), threading.Event()
    stage = adapters.telemetry_config.stage
    calls = 0

    def blocked_stage(content: bytes) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            staged.set()
            assert release.wait(2)
        else:
            second_staged.set()
        return stage(content)

    monkeypatch.setattr(adapters.telemetry_config, "stage", blocked_stage)
    first, second = _settings(), _settings()
    second["destinations"][0]["label"] = "Second"
    with ThreadPoolExecutor(max_workers=2) as executor:
        first_request = executor.submit(client.put, URL, json=first, headers=CSRF_HEADERS)
        assert staged.wait(1)
        second_request = executor.submit(client.put, URL, json=second, headers=CSRF_HEADERS)
        try:
            assert not second_staged.wait(0.02)
        finally:
            release.set()
        assert first_request.result(timeout=2).status_code == 200
        assert second_request.result(timeout=2).status_code == 200
    assert client.get(URL).json()["settings"]["destinations"][0]["label"] == "Second"


def test_telemetry_job_wait_and_health_share_the_total_deadline(
    client: TestClient, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    _login(client, adapters)
    restart = adapters.telemetry_unit.restart

    def slow_restart(*, timeout_s: float = 45) -> str:
        assert timeout_s == 45
        adapters.clock.sleep(45)
        return restart(timeout_s=timeout_s)

    def slow_health(*, timeout_s: float = 2) -> bool:
        if adapters.telemetry_unit.restart_calls:
            adapters.clock.sleep(timeout_s)
        return False

    monkeypatch.setattr(adapters.telemetry_unit, "restart", slow_restart)
    monkeypatch.setattr(adapters.telemetry_runtime, "healthy", slow_health)
    started = adapters.clock.monotonic_value
    response = client.put(URL, json=_settings(), headers=CSRF_HEADERS)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "telemetry_apply_timeout"
    assert adapters.clock.monotonic_value - started == 90
    assert adapters.telemetry_store.content is None


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("matching_root", [False, True])
def test_record_listing_reports_newest_first_signals_and_current_exporters(
    app: FastAPI, client: TestClient, adapters: FakeAdapterBundle, configured: bool, matching_root: bool
) -> None:
    from pathlib import Path

    from palmimo_portal.core.telemetry import resolve_settings

    _login(client, adapters)
    if not matching_root:
        app.state.settings = replace(app.state.settings, telemetry_log_dir=Path("/other/logs"))
    if configured:
        raw = _settings()
        raw["destinations"][0]["signals"] = ["metrics"]
        raw["destinations"][0]["file"]["path_prefix"] = "expo/day1-"
        adapters.telemetry_store.content = settings_to_json(resolve_settings(raw, default_settings()))
    paths = [
        "metrics.jsonl",
        "expo/day1-metrics.jsonl",
        "expo/day1-metrics-2026-12-04T01-07-14.667-size.jsonl",
        "old-logs.jsonl",
        "traces.jsonl",
        "notes.txt",
        "trace.jsonl",
        "traces-logs.jsonl",
    ]
    adapters.telemetry_files.files = dict.fromkeys(paths, b"abc")
    adapters.telemetry_files.modified_at = {path: float(index) for index, path in enumerate(paths)}
    response = client.get(f"{URL}/files")
    assert response.status_code == 200
    assert response.json() == {
        "available": True,
        "files": [
            {"path": path, "size": 3, "modified_at": float(index), "signal": signal, "active": active and matching_root}
            for index, path, signal, active in [
                (7, "traces-logs.jsonl", "logs", False),
                (6, "trace.jsonl", None, False),
                (5, "notes.txt", None, False),
                (4, "traces.jsonl", "traces", not configured),
                (3, "old-logs.jsonl", "logs", False),
                (2, "expo/day1-metrics-2026-12-04T01-07-14.667-size.jsonl", "metrics", False),
                (1, "expo/day1-metrics.jsonl", "metrics", configured),
                (0, "metrics.jsonl", "metrics", not configured),
            ]
        ],
    }


def test_record_listing_is_unavailable_when_log_directory_is_missing(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    _login(client, adapters)
    adapters.telemetry_files.available = False
    assert client.get(f"{URL}/files").json() == {"available": False, "files": []}


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (
            b'{"n":1}\n[2]\ntrue\nnull\n"string"',
            [
                {"json": {"n": 1}, "text": None, "truncated": False},
                {"json": [2], "text": None, "truncated": False},
                {"json": True, "text": None, "truncated": False},
                {"json": None, "text": None, "truncated": False},
                {"json": "string", "text": None, "truncated": False},
            ],
        ),
        (b"[" * 300 + b"0" + b"]" * 300, [{"json": None, "text": "[" * 300 + "0" + "]" * 300, "truncated": False}]),
        (b"not json\n", [{"json": None, "text": "not json", "truncated": False}]),
        (b"\xff\n", [{"json": None, "text": "\ufffd", "truncated": False}]),
        (b"NaN\n", [{"json": None, "text": "NaN", "truncated": False}]),
        (b'"\\ud800"\n', [{"json": None, "text": '"\\ud800"', "truncated": False}]),
        (b"x" * (1024 * 1024 + 1), [{"json": None, "text": "x" * (1024 * 1024), "truncated": True}]),
    ],
    ids=["json_values", "deep_json", "text", "invalid_utf8", "non_finite", "surrogate", "oversized"],
)
def test_record_content_returns_json_or_text_and_truncation_marks(
    app: FastAPI,
    client: TestClient,
    adapters: FakeAdapterBundle,
    tmp_path: Path,
    content: bytes,
    expected: list[dict[str, Any]],
) -> None:
    _login(client, adapters)
    (tmp_path / "metrics.jsonl").write_bytes(content)
    app.state.adapters = replace(app.state.adapters, telemetry_files=DirectoryTelemetryFilesPort(tmp_path))
    response = client.get(f"{URL}/files/content", params={"path": "metrics.jsonl"})
    assert response.status_code == 200
    assert response.json() == {"path": "metrics.jsonl", "lines": expected, "limited": False}


@pytest.mark.parametrize("count", [None, 0, 1, 500, 501])
def test_record_content_limits_line_count_and_defaults_to_one_hundred(
    app: FastAPI, client: TestClient, adapters: FakeAdapterBundle, tmp_path: Path, count: int | None
) -> None:
    _login(client, adapters)
    (tmp_path / "logs.jsonl").write_bytes(b"".join(f"{i}\n".encode() for i in range(501)))
    app.state.adapters = replace(app.state.adapters, telemetry_files=DirectoryTelemetryFilesPort(tmp_path))
    params: dict[str, str | int] = {"path": "logs.jsonl"}
    if count is not None:
        params["lines"] = count
    response = client.get(f"{URL}/files/content", params=params)
    if count in (0, 501):
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation_error"
    else:
        assert response.status_code == 200
        lines = response.json()["lines"]
        assert len(lines) == (count or 100)
        assert lines[0]["json"] == 501 - (count or 100)
        assert lines[-1]["json"] == 500


@pytest.mark.parametrize("endpoint", ["content", "download"])
@pytest.mark.parametrize("path", ["", "../outside", "/etc/passwd", "a\x00b", "a\nb"])
def test_record_api_rejects_invalid_paths(
    client: TestClient, adapters: FakeAdapterBundle, endpoint: str, path: str
) -> None:
    _login(client, adapters)
    response = client.get(f"{URL}/files/{endpoint}", params={"path": path})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["params"]["location"] == "path"


@pytest.mark.parametrize("endpoint", ["content", "download"])
@pytest.mark.parametrize("available", [False, True])
def test_record_api_returns_not_found_for_missing_or_unreadable_files(
    client: TestClient, adapters: FakeAdapterBundle, endpoint: str, available: bool
) -> None:
    _login(client, adapters)
    adapters.telemetry_files.available = available
    response = client.get(f"{URL}/files/{endpoint}", params={"path": "missing.jsonl"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "telemetry_file_not_found"


@pytest.mark.parametrize(
    ("filename", "disposition"),
    [
        ("traces.jsonl", 'attachment; filename="traces.jsonl"'),
        ("記録.jsonl", "attachment; filename*=utf-8''%E8%A8%98%E9%8C%B2.jsonl"),
        ('a"b.jsonl', "attachment; filename*=utf-8''a%22b.jsonl"),
    ],
)
def test_record_download_streams_bytes_with_attachment_basename_and_closes_file(
    client: TestClient, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch, filename: str, disposition: str
) -> None:
    import io

    _login(client, adapters)
    content = b'{"data":"' + b"x" * (128 * 1024) + b'"}\n'
    handles = []

    class CheckedStream(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            assert size is not None and 0 < size <= 64 * 1024
            return super().read(size)

    def open_file(path: str) -> tuple[CheckedStream, int]:
        assert path == f"nested/{filename}"
        handle = CheckedStream(content)
        handles.append(handle)
        return handle, len(content)

    monkeypatch.setattr(adapters.telemetry_files, "open", open_file)
    response = client.get(f"{URL}/files/download", params={"path": f"nested/{filename}"})
    assert response.status_code == 200
    assert response.content == content
    assert response.headers["content-type"] == "application/x-ndjson"
    assert response.headers["content-disposition"] == disposition
    assert handles[0].closed


@pytest.mark.parametrize("endpoint", ["", "/content?path=logs.jsonl", "/download?path=logs.jsonl"])
def test_record_routes_require_authenticated_session(
    client: TestClient, adapters: FakeAdapterBundle, endpoint: str
) -> None:
    adapters.saved_networks.save("home", "", first=False)
    response = client.get(f"{URL}/files{endpoint}")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "not_authenticated"


@pytest.mark.parametrize("reason", ["invalid", "validate_timeout", "unknown"])
def test_failed_apply_reports_the_correlated_launcher_reason(
    client: TestClient, adapters: FakeAdapterBundle, reason: Literal["invalid", "validate_timeout", "unknown"]
) -> None:
    _login(client, adapters)

    def restarted() -> None:
        adapters.telemetry_runtime.source = "default"
        adapters.telemetry_runtime.restarted()
        launcher = adapters.telemetry_runtime.launcher
        assert launcher is not None
        adapters.telemetry_runtime.launcher = replace(launcher, reason=reason)

    adapters.telemetry_unit.on_restart = restarted
    response = client.put(URL, json=_settings(), headers=CSRF_HEADERS)
    assert response.status_code == 422
    assert response.json()["error"]["params"]["reason"] == reason


@pytest.mark.parametrize("payload", [b"broken", b"\xff", b'{"schema":5}'])
def test_corrupt_saved_settings_fall_back_to_defaults_and_can_be_replaced(
    client: TestClient, adapters: FakeAdapterBundle, payload: bytes
) -> None:
    _login(client, adapters)
    adapters.telemetry_store.content = payload
    response = client.get(URL)
    assert response.status_code == 200
    assert response.json()["settings"] == response.json()["defaults"]
    assert response.json()["status"]["saved_unreadable"] is True
    assert client.get(f"{URL}/files").status_code == 200
    response = client.put(URL, json=_settings(), headers=CSRF_HEADERS)
    assert response.status_code == 200
    assert response.json()["status"]["saved_unreadable"] is False
    assert adapters.telemetry_store.content == settings_to_json(default_settings())


def test_reads_finish_without_waiting_for_an_apply_lock(client: TestClient, adapters: FakeAdapterBundle) -> None:
    _login(client, adapters)
    adapters.telemetry_files.files["logs.jsonl"] = b"{}\n"
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=4) as executor, adapters.telemetry_store.lock():
        futures = [
            executor.submit(client.get, path, params={"path": "logs.jsonl"})
            for path in (URL, f"{URL}/files", f"{URL}/files/content", f"{URL}/files/download")
        ]
        responses = [future.result(timeout=2) for future in futures]
        assert all(response.status_code == 200 for response in responses)
        assert responses[0].json()["status"]["applying"] is True
        assert responses[3].content == b"{}\n"
    assert client.get(URL).json()["status"]["applying"] is False


@pytest.mark.parametrize("count", [1, 500])
@pytest.mark.parametrize("encoding", ["ascii", "invalid_utf8"])
def test_record_content_caps_total_bytes_and_keeps_newest_lines(
    app: FastAPI, client: TestClient, adapters: FakeAdapterBundle, tmp_path: Path, count: int, encoding: str
) -> None:
    _login(client, adapters)
    from palmimo_portal.core.telemetry_files import MAX_TAIL_BYTES

    line = (b"x" if encoding == "ascii" else b"\xff") * 700_000 + b"\n"
    path = tmp_path / "large.jsonl"
    with path.open("wb") as handle:
        for index in range(12):
            handle.write(f"{index}:".encode() + line)
        handle.write(b'{"newest":true}\n')
    app.state.adapters = replace(app.state.adapters, telemetry_files=DirectoryTelemetryFilesPort(tmp_path))
    response = client.get(f"{URL}/files/content", params={"path": path.name, "lines": count})
    assert response.status_code == 200
    body = response.json()
    assert body["limited"] is (count == 500)
    assert body["lines"][-1]["json"] == {"newest": True}
    assert len(response.content) <= MAX_TAIL_BYTES
    if count == 500:
        assert body["lines"][0]["text"].startswith("7:" if encoding == "ascii" else "11:")
    assert sum(len(line["text"].encode()) for line in body["lines"] if line["text"] is not None) <= MAX_TAIL_BYTES


@pytest.mark.parametrize("payload", [b'{"schema":2}', b'{"schema":1,"saved":"secret-value"}', b"not-json"])
def test_unreadable_journal_is_quarantined_and_does_not_prevent_put(
    app: FastAPI,
    client: TestClient,
    adapters: FakeAdapterBundle,
    tmp_path: Path,
    payload: bytes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from palmimo_portal.adapters.telemetry import FileTelemetryStore

    _login(client, adapters)
    journal = tmp_path / "telemetry.pending.json"
    journal.write_bytes(payload)
    app.state.telemetry_service.store = FileTelemetryStore(tmp_path / "telemetry.json", tmp_path / "telemetry.lock")
    response = client.put(URL, json=_settings(), headers=CSRF_HEADERS)
    assert response.status_code == 200
    assert (tmp_path / ".telemetry.pending.json.unreadable").read_bytes() == payload
    assert not journal.exists()
    assert "secret-value" not in caplog.text


@pytest.mark.parametrize("failure", ["restart_timeout", "write_pending"])
def test_recovery_failures_return_typed_errors(
    client: TestClient, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from palmimo_portal.ports import TelemetryPending

    _login(client, adapters)
    adapters.telemetry_store.pending = TelemetryPending(None, None)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise TimeoutError() if failure == "restart_timeout" else OSError("no space")

    if failure == "restart_timeout":
        monkeypatch.setattr(adapters.telemetry_unit, "request_restart", fail)
    else:
        monkeypatch.setattr(adapters.telemetry_store, "write_pending", fail)
    response = client.put(URL, json=_settings(), headers=CSRF_HEADERS)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == (
        "telemetry_apply_timeout" if failure == "restart_timeout" else "telemetry_storage_failed"
    )
    assert adapters.telemetry_store.pending is not None


@pytest.mark.parametrize("platform_version", [None, 12, 13, 14])
def test_power_capability_and_applied_config_follow_installed_platform(
    client: TestClient, adapters: FakeAdapterBundle, platform_version: int | None
) -> None:
    _login(client, adapters)
    adapters.platform.installed = (
        PlatformInstalled(platform_version, "2026-01-01T00:00:00Z", "0" * 64) if platform_version is not None else None
    )
    supported = platform_version is not None and platform_version >= 13
    assert client.get(URL).json()["power_available"] is supported
    raw = _settings()
    raw["host_metrics"].update(enabled=True, scrapers=["cpu", "power"])
    response = client.put(URL, json=raw, headers=CSRF_HEADERS)
    if not supported:
        assert response.status_code == 422
        assert response.json()["error"]["params"]["reason"] == "power_unavailable"
        assert adapters.telemetry_store.content is None
        return
    assert response.status_code == 200
    assert response.json()["status"]["applied"]
    config = json.loads(adapters.telemetry_config.content or b"{}")
    assert ("journald/power" in config["receivers"]) is supported


@pytest.mark.parametrize("scrapers", [["power"], ["cpu", "power"]])
def test_power_save_requires_a_log_destination(
    client: TestClient, adapters: FakeAdapterBundle, scrapers: list[str]
) -> None:
    _login(client, adapters)
    adapters.platform.installed = PlatformInstalled(13, "", "")
    raw = _settings()
    raw["host_metrics"].update(enabled=True, scrapers=scrapers)
    raw["destinations"][0]["signals"] = ["metrics"]
    response = client.put(URL, json=raw, headers=CSRF_HEADERS)
    assert response.status_code == 422
    assert response.json()["error"]["params"] == {
        "location": "host_metrics.scrapers",
        "reason": "logs_destination_required",
    }
    assert adapters.telemetry_store.content is None


@pytest.mark.parametrize("platform_version", [None, 12])
@pytest.mark.parametrize("enabled", [False, True])
def test_unsupported_power_is_rejected_before_requiring_logs(
    client: TestClient, adapters: FakeAdapterBundle, platform_version: int | None, enabled: bool
) -> None:
    _login(client, adapters)
    adapters.platform.installed = PlatformInstalled(platform_version, "", "") if platform_version is not None else None
    raw = _settings()
    raw["host_metrics"].update(enabled=enabled, scrapers=["cpu", "power"])
    raw["destinations"][0]["signals"] = ["metrics"]
    response = client.put(URL, json=raw, headers=CSRF_HEADERS)
    assert response.status_code == 422
    assert response.json()["error"]["params"]["reason"] == "power_unavailable"
    assert adapters.telemetry_store.content is None


@pytest.mark.parametrize(("readable", "current"), [(True, True), (False, True), (None, True), (False, False)])
def test_telemetry_reports_journal_readability_for_the_current_invocation(
    client: TestClient, adapters: FakeAdapterBundle, readable: bool | None, current: bool
) -> None:
    _login(client, adapters)
    launcher = adapters.telemetry_runtime.launcher
    assert launcher is not None
    adapters.telemetry_runtime.launcher = replace(
        launcher,
        journald_readable=readable,
        invocation_id=adapters.telemetry_unit.current.invocation_id if current else "f" * 32,
    )
    response = client.get(URL)
    assert response.status_code == 200
    assert response.json()["status"]["journald_readable"] is (readable if current else None)


def test_record_download_stops_at_the_size_observed_on_open(
    app: FastAPI, client: TestClient, adapters: FakeAdapterBundle, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _login(client, adapters)
    path = tmp_path / "logs.jsonl"
    original = b'{"original": true}\n'
    path.write_bytes(original)
    open_regular_file = telemetry_files.open_regular_file

    def open_and_append(directory: int, name: str) -> tuple[BinaryIO, int]:
        handle, size = open_regular_file(directory, name)
        with path.open("ab") as writer:
            writer.write(b'{"appended": true}\n')
        return handle, size

    monkeypatch.setattr(telemetry_files, "open_regular_file", open_and_append)
    app.state.adapters = replace(app.state.adapters, telemetry_files=DirectoryTelemetryFilesPort(tmp_path))

    response = client.get(f"{URL}/files/download", params={"path": path.name})

    assert response.status_code == 200
    assert response.content == original
