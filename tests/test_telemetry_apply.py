from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
from fastapi import FastAPI

from palmimo_portal.core.telemetry import default_settings, render_collector_config, settings_to_json
from palmimo_portal.core.telemetry_apply import TelemetryApplyError
from palmimo_portal.ports import AdapterUnavailableError
from palmimo_portal.testing.fakes import FakeAdapterBundle


def changed_settings() -> dict[str, Any]:
    raw = json.loads(settings_to_json(default_settings()))
    raw.pop("schema")
    raw["destinations"][0]["file"]["path_prefix"] = "next/"
    return raw


@pytest.mark.parametrize("previous", [None, "valid", "corrupt"])
def test_interrupted_apply_recovers_previous_bytes_on_startup(
    app: FastAPI, adapters: FakeAdapterBundle, previous: str | None
) -> None:
    saved = None if previous is None else settings_to_json(default_settings()) if previous == "valid" else b"\xffbroken"
    config = None if previous is None else render_collector_config(default_settings())
    adapters.telemetry_store.content = saved
    adapters.telemetry_config.content = config

    def crash() -> None:
        raise SystemExit("interrupted")

    adapters.telemetry_unit.on_restart = crash
    with pytest.raises(SystemExit):
        app.state.telemetry_service.apply(changed_settings())
    assert adapters.telemetry_store.read_pending() is not None
    adapters.telemetry_unit.on_restart = adapters.telemetry_runtime.restarted
    app.state.telemetry_service.reconcile()
    assert adapters.telemetry_store.content == saved
    assert adapters.telemetry_config.content == config
    assert adapters.telemetry_store.read_pending() is None


@pytest.mark.parametrize("failure", ["config", "saved", "restart"])
def test_failed_recovery_keeps_pending_until_restore_and_restart_finish(
    app: FastAPI, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    saved = settings_to_json(default_settings())
    config = render_collector_config(default_settings())
    adapters.telemetry_store.content = saved
    adapters.telemetry_config.content = config

    def crash() -> None:
        raise SystemExit()

    adapters.telemetry_unit.on_restart = crash
    with pytest.raises(SystemExit):
        app.state.telemetry_service.apply(changed_settings())
    adapters.telemetry_unit.on_restart = adapters.telemetry_runtime.restarted
    restore = adapters.telemetry_config.restore
    write = adapters.telemetry_store.write
    restart = adapters.telemetry_unit.request_restart

    def fail(*args: Any, **kwargs: Any) -> None:
        if failure == "saved":
            assert adapters.telemetry_config.content == config
        raise OSError("no space")

    if failure == "config":
        monkeypatch.setattr(adapters.telemetry_config, "restore", fail)
    elif failure == "saved":
        monkeypatch.setattr(adapters.telemetry_store, "write", fail)
    else:
        monkeypatch.setattr(adapters.telemetry_unit, "request_restart", fail)
    app.state.telemetry_service.reconcile()
    assert adapters.telemetry_store.read_pending() is not None
    if failure == "config":
        assert adapters.telemetry_store.content != saved
    monkeypatch.setattr(adapters.telemetry_config, "restore", restore)
    monkeypatch.setattr(adapters.telemetry_store, "write", write)
    monkeypatch.setattr(adapters.telemetry_unit, "request_restart", restart)
    app.state.telemetry_service.reconcile()
    assert adapters.telemetry_store.content == saved
    assert adapters.telemetry_config.content == config
    assert adapters.telemetry_store.read_pending() is None


def test_job_wait_timeout_can_succeed_during_confirmation_polling(
    app: FastAPI, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    def late_restart(*, timeout_s: float = 45) -> str:
        adapters.clock.sleep(timeout_s)
        adapters.telemetry_unit.request_restart()
        raise TimeoutError()

    monkeypatch.setattr(adapters.telemetry_unit, "restart", late_restart)
    result = app.state.telemetry_service.apply(changed_settings())
    assert result.applied and result.healthy
    assert adapters.clock.monotonic_value == 45
    assert adapters.telemetry_store.read_pending() is None


def test_missing_initial_status_does_not_treat_inactive_old_invocation_as_a_restart(
    app: FastAPI, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = adapters.telemetry_unit.status
    calls = 0

    def scripted_status(*, timeout_s: float = 5) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise AdapterUnavailableError("system_backend_unavailable", "unavailable")
        if calls == 3:
            return replace(adapters.telemetry_unit.current, active_state="inactive", invocation_id="0" * 32)
        return status(timeout_s=timeout_s)

    monkeypatch.setattr(adapters.telemetry_unit, "status", scripted_status)
    result = app.state.telemetry_service.apply(changed_settings())
    assert result.applied and result.healthy


def test_pending_write_failure_leaves_live_files_unchanged(
    app: FastAPI, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = settings_to_json(default_settings())
    config = render_collector_config(default_settings())
    adapters.telemetry_store.content = saved
    adapters.telemetry_config.content = config

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("no space")

    monkeypatch.setattr(adapters.telemetry_store, "write_pending", fail)
    with pytest.raises(TelemetryApplyError) as error:
        app.state.telemetry_service.apply(changed_settings())
    assert error.value.code == "telemetry_storage_failed"
    assert adapters.telemetry_store.content == saved
    assert adapters.telemetry_config.content == config
    assert not adapters.telemetry_unit.restart_calls
    assert not adapters.telemetry_config.candidates


@pytest.mark.parametrize("state", ["confirmed", "unhealthy", "partial_rollback"])
def test_recovery_keeps_confirmed_new_settings_when_journal_cleanup_was_interrupted(
    app: FastAPI, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    clear = adapters.telemetry_store.write_pending

    def interrupted_clear(pending: Any) -> None:
        if pending is None:
            raise SystemExit()
        clear(pending)

    monkeypatch.setattr(adapters.telemetry_store, "write_pending", interrupted_clear)
    with pytest.raises(SystemExit):
        app.state.telemetry_service.apply(changed_settings())
    saved = adapters.telemetry_store.content
    config = adapters.telemetry_config.content
    monkeypatch.setattr(adapters.telemetry_store, "write_pending", clear)
    adapters.telemetry_runtime.healthy_value = state != "unhealthy"
    if state == "partial_rollback":
        adapters.telemetry_config.restore(None)
    app.state.telemetry_service.reconcile()
    assert adapters.telemetry_store.content == (saved if state == "confirmed" else None)
    assert adapters.telemetry_config.content == (config if state == "confirmed" else None)
    assert adapters.telemetry_store.read_pending() is None
