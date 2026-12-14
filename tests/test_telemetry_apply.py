from __future__ import annotations

import json
import stat
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI

from palmimo_portal.adapters.telemetry import FileTelemetryConfigPort
from palmimo_portal.core.telemetry import default_settings, render_collector_config, resolve_settings, settings_to_json
from palmimo_portal.core.telemetry_apply import TelemetryApplyError
from palmimo_portal.ports import AdapterUnavailableError, PlatformInstalled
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


@pytest.mark.parametrize("previous", [None, b"PALMIMO_PORTAL_VERSION=old\n", b"PALMIMO_PORTAL_VERSION=0.3.4-rc5\n"])
@pytest.mark.parametrize("saved", [None, b"broken", settings_to_json(default_settings())])
def test_startup_updates_portal_version_and_restarts_only_when_changed(
    app: FastAPI,
    adapters: FakeAdapterBundle,
    tmp_path: Path,
    previous: bytes | None,
    saved: bytes | None,
) -> None:
    import stat

    app.state.telemetry_service.version = lambda: "0.3.4-rc5"
    path = tmp_path / "versions.env"
    if previous is not None:
        path.write_bytes(previous)
        path.chmod(0o640)
    config = FileTelemetryConfigPort(tmp_path / "config.yaml", otelcol_bin="unused")
    config.restore(render_collector_config(default_settings()))
    app.state.telemetry_service.config = config
    adapters.telemetry_store.content = saved
    expected = b"PALMIMO_PORTAL_VERSION=0.3.4-rc5\n"

    def restarted() -> None:
        assert adapters.telemetry_store.is_locked()
        assert path.read_bytes() == expected

    adapters.telemetry_unit.on_restart = restarted
    app.state.telemetry_service.reconcile()
    assert path.read_bytes() == expected
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert len(adapters.telemetry_unit.restart_calls) == int(previous != expected)
    app.state.telemetry_service.reconcile()
    assert len(adapters.telemetry_unit.restart_calls) == int(previous != expected)


@pytest.mark.parametrize("unavailable", ["binary", "unit"])
def test_startup_leaves_portal_version_untouched_when_collector_is_unavailable(
    app: FastAPI,
    adapters: FakeAdapterBundle,
    unavailable: str,
) -> None:
    adapters.telemetry_config.portal_version = b"old"
    if unavailable == "binary":
        adapters.telemetry_runtime.binary_present = False
    else:
        adapters.telemetry_unit.current = replace(adapters.telemetry_unit.current, load_state="not-found")
    app.state.telemetry_service.reconcile()
    assert adapters.telemetry_config.portal_version == b"old"
    assert adapters.telemetry_unit.restart_calls == []


@pytest.mark.parametrize("failure", ["write", "restart", "job"])
@pytest.mark.parametrize("previous", [None, b"PALMIMO_PORTAL_VERSION=old\n", b"original\xffbytes\n"])
def test_startup_version_failure_restores_previous_bytes_and_continues_config_reconciliation(
    app: FastAPI,
    adapters: FakeAdapterBundle,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    failure: str,
    previous: bytes | None,
) -> None:
    path = tmp_path / "versions.env"
    if previous is not None:
        path.write_bytes(previous)
    config = FileTelemetryConfigPort(
        tmp_path / "config.yaml",
        otelcol_bin="unused",
        runner=lambda *args, **kwargs: subprocess.CompletedProcess([], 0),
    )
    app.state.telemetry_service.config = config
    app.state.telemetry_service.version = lambda: "0.3.4-rc5"
    adapters.telemetry_store.content = settings_to_json(default_settings())

    def restarted() -> None:
        adapters.telemetry_config.content = config.read()
        adapters.telemetry_runtime.restarted()

    adapters.telemetry_unit.on_restart = restarted
    if failure == "write":

        def fail(version: str) -> bool:
            raise PermissionError()

        monkeypatch.setattr(config, "sync_portal_version", fail)
    else:
        restart = adapters.telemetry_unit.restart
        attempted = False

        def fail_restart(*, timeout_s: float = 45) -> str:
            nonlocal attempted
            if not attempted:
                attempted = True
                if failure == "restart":
                    raise TimeoutError()
                return "failed"
            return restart(timeout_s=timeout_s)

        monkeypatch.setattr(adapters.telemetry_unit, "restart", fail_restart)
    app.state.telemetry_service.reconcile()
    assert any(record.levelname == "WARNING" for record in caplog.records)
    assert config.read() == render_collector_config(default_settings())
    assert (path.read_bytes() if path.exists() else None) == previous
    if failure != "write":
        if previous is not None:
            assert stat.S_IMODE(path.stat().st_mode) == 0o640
        restarts = len(adapters.telemetry_unit.restart_calls)
        app.state.telemetry_service.reconcile()
        assert path.read_bytes() == b"PALMIMO_PORTAL_VERSION=0.3.4-rc5\n"
        assert len(adapters.telemetry_unit.restart_calls) == restarts + 1


@pytest.mark.parametrize(("before", "after"), [(12, 13), (13, 12), (None, 13), (13, None)])
def test_startup_reconciles_power_receiver_after_platform_changes(
    app: FastAPI, adapters: FakeAdapterBundle, before: int | None, after: int | None
) -> None:
    adapters.platform.installed = PlatformInstalled(before, "", "") if before is not None else None
    raw = changed_settings()
    raw["host_metrics"].update(enabled=True, scrapers=["power"])
    settings = resolve_settings(raw, default_settings())
    saved = settings_to_json(settings)
    adapters.telemetry_store.content = saved
    adapters.telemetry_config.content = render_collector_config(settings, platform_version=before)
    adapters.telemetry_runtime.restarted()
    adapters.platform.installed = PlatformInstalled(after, "", "") if after is not None else None
    app.state.telemetry_service.reconcile()
    config = json.loads(adapters.telemetry_config.content or b"{}")
    assert ("journald/power" in config["receivers"]) is (after is not None and after >= 13)
    assert adapters.telemetry_store.content == saved
    assert app.state.telemetry_service.view().applied
