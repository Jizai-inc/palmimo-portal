from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from palmimo_portal.core.telemetry import (
    default_settings,
    render_collector_config,
    settings_from_json,
    settings_to_json,
)
from palmimo_portal.ports import Identity, PolkitDeniedError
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
def test_telemetry_get_returns_defaults_and_availability(
    client: TestClient, adapters: FakeAdapterBundle, available: bool
) -> None:
    _login(client, adapters)
    adapters.telemetry_runtime.binary_present = available
    response = client.get(URL)
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is available
    assert body["settings"] == body["defaults"] == _settings()
    assert body["status"] == {
        "unit": {"active_state": "active", "sub_state": "running"},
        "source": "default",
        "reason": "missing",
        "applied": True,
        "healthy": available,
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
    assert adapters.clock.monotonic_value == 60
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


def test_telemetry_polkit_refusal_keeps_new_settings_unapplied(client: TestClient, adapters: FakeAdapterBundle) -> None:
    _login(client, adapters)
    adapters.telemetry_unit.restart_error = PolkitDeniedError("palmimo-otelcol.service", "restart")
    response = client.put(URL, json=_settings(), headers=CSRF_HEADERS)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "polkit_denied"
    assert adapters.telemetry_store.content is not None
    assert adapters.telemetry_config.content is not None
    assert client.get(URL).json()["status"]["applied"] is False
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
def test_startup_reconciliation_repairs_only_different_saved_config_and_never_rolls_back(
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
    if state in {"different", "failed"}:
        assert adapters.telemetry_config.content == generated
        assert adapters.telemetry_unit.restart_calls == [True]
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

    def slow_restart(*, timeout_s: float = 30) -> str:
        assert timeout_s == 30
        adapters.clock.sleep(30)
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
    assert adapters.clock.monotonic_value - started == 60
    assert adapters.telemetry_store.content is None
