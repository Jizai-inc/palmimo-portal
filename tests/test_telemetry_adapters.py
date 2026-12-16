from __future__ import annotations

import json
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from palmimo_portal.adapters.telemetry import FileTelemetryConfigPort, FileTelemetryStore, LocalTelemetryRuntimePort
from palmimo_portal.core.telemetry import (
    default_settings,
    render_collector_config,
    settings_from_json,
    settings_to_json,
)
from palmimo_portal.ports import TelemetryConfigRejectedError, TelemetryLauncherStatus
from palmimo_portal.settings import get_settings


@pytest.mark.parametrize("present", [False, True])
def test_collector_config_validation_and_restore_preserve_bytes_and_0640_mode(tmp_path: Path, present: bool) -> None:
    binary = tmp_path / "otelcol"
    binary.write_text(
        f"#!{sys.executable}\nimport pathlib, stat, sys\np = pathlib.Path(sys.argv[2].split('=', 1)[1])\nassert stat.S_IMODE(p.stat().st_mode) == 0o640\nassert p.read_bytes()\n"
    )
    binary.chmod(0o700)
    path = tmp_path / "config.yaml"
    port = FileTelemetryConfigPort(path, otelcol_bin=str(binary))
    previous = b"previous" if present else None
    port.restore(previous)
    generated = render_collector_config(default_settings())
    token = port.stage(generated)
    assert port.read() == previous
    port.commit(token)
    port.discard(token)
    assert path.read_bytes() == generated
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    port.restore(previous)
    assert port.read() == previous
    if present:
        assert stat.S_IMODE(path.stat().st_mode) == 0o640


@pytest.mark.parametrize("timeout", [False, True])
def test_validation_failure_conceals_header_values_and_preserves_live_config(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, timeout: bool
) -> None:
    path = tmp_path / "config.yaml"
    path.write_bytes(b"previous")
    secret = 'Bearer sensitive$$"value'
    diagnostic = (secret + " " + json.dumps(secret)[1:-1] + " " + secret.replace("$$", "$")).encode()

    def runner(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert kwargs["timeout"] == 60
        if timeout:
            raise subprocess.TimeoutExpired(args[0], 60, stderr=diagnostic)
        return subprocess.CompletedProcess(args[0], 1, stderr=diagnostic)

    content = json.dumps({"exporters": {"otlp_http/id": {"headers": {"Authorization": secret}}}}).encode()
    port = FileTelemetryConfigPort(path, otelcol_bin="fake", runner=runner)
    with pytest.raises(TelemetryConfigRejectedError) as exc:
        port.stage(content)
    assert "sensitive" not in caplog.text
    assert "sensitive" not in str(exc.value)
    assert path.read_bytes() == b"previous"
    assert list(tmp_path.glob(".config.yaml.*")) == []


@pytest.mark.parametrize("name", ["config.yaml", "versions.env"])
def test_reconciliation_cleanup_removes_abandoned_candidates_only(tmp_path: Path, name: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_bytes(b"active")
    versions = tmp_path / "versions.env"
    versions.write_bytes(b"PALMIMO_PORTAL_VERSION=old\n")
    candidate = tmp_path / f".{name}.abandoned"
    candidate.write_bytes(b"candidate")
    other = tmp_path / "other"
    other.write_bytes(b"unrelated")
    FileTelemetryConfigPort(path, otelcol_bin="fake").cleanup()
    assert not candidate.exists()
    assert path.read_bytes() == b"active"
    assert versions.read_bytes() == b"PALMIMO_PORTAL_VERSION=old\n"
    assert other.read_bytes() == b"unrelated"


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "{",
        "[]",
        "{}",
        "[" * 2000 + "]" * 2000,
        '{"source":"other"}',
        json.dumps({"source": "portal", "reason": None, "sha256": "bad", "invocation_id": "b" * 32}),
        json.dumps({"source": "portal", "reason": None, "sha256": "a" * 64, "invocation_id": 3}),
    ],
)
def test_launcher_status_is_unknown_for_missing_or_corrupt_data(tmp_path: Path, payload: str | None) -> None:
    path = tmp_path / "status.json"
    if payload is not None:
        path.write_text(payload)
    runtime = LocalTelemetryRuntimePort(otelcol_bin="missing", status_path=path, health_url="http://127.0.0.1:13133")
    assert runtime.launcher_status() is None
    assert runtime.installed() is False


@pytest.mark.parametrize(
    ("source", "reason"), [("portal", None), ("default", "invalid"), ("default", "validate_timeout")]
)
def test_launcher_status_reads_hash_and_invocation_for_installed_collector(
    tmp_path: Path, source: str, reason: str | None
) -> None:
    binary = tmp_path / "otelcol"
    binary.touch(mode=0o700)
    path = tmp_path / "status.json"
    raw = {"source": source, "reason": reason, "sha256": "a" * 64, "invocation_id": "b" * 32}
    path.write_text(json.dumps(raw))
    runtime = LocalTelemetryRuntimePort(otelcol_bin=str(binary), status_path=path, health_url="http://127.0.0.1:13133")
    assert runtime.launcher_status() == TelemetryLauncherStatus(**raw)  # type: ignore[arg-type]
    assert runtime.installed() is True


def test_telemetry_store_round_trip_is_private_and_deletion_restores_absence(tmp_path: Path) -> None:
    path = tmp_path / "state" / "telemetry.json"
    store = FileTelemetryStore(path, path.with_suffix(".lock"))
    with store.lock():
        assert store.read() is None
        store.write(settings_to_json(default_settings()))
        content = store.read()
        assert content is not None
        assert settings_from_json(content) == default_settings()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        store.write(None)
        assert store.read() is None


def test_telemetry_store_lock_serializes_independent_store_instances(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.json"
    first = FileTelemetryStore(path, tmp_path / "telemetry.lock")
    second = FileTelemetryStore(path, tmp_path / "telemetry.lock")
    attempting, entered = threading.Event(), threading.Event()

    def write() -> None:
        attempting.set()
        with second.lock():
            entered.set()
            second.write(b"second")

    with first.lock():
        thread = threading.Thread(target=write)
        thread.start()
        assert attempting.wait(1)
        assert not entered.wait(0.02)
        first.write(b"first")
    thread.join(timeout=1)
    assert not thread.is_alive()
    assert first.read() == b"second"


@pytest.mark.parametrize(
    ("name", "value", "attribute"),
    [
        ("OTELCOL_BIN", "/test/otelcol", "otelcol_bin"),
        ("OTELCOL_UNIT", "custom.service", "otelcol_unit"),
        ("OTELCOL_CONFIG_PATH", "/test/config", "otelcol_config_path"),
        ("OTELCOL_STATUS_PATH", "/test/status", "otelcol_status_path"),
        ("OTELCOL_HEALTH_URL", "http://localhost:1234", "otelcol_health_url"),
        ("TELEMETRY_SETTINGS_PATH", "/test/settings", "telemetry_settings_path"),
        ("TELEMETRY_LOCK_PATH", "/test/lock", "telemetry_lock_path"),
        ("TELEMETRY_PENDING_PATH", "/test/pending", "telemetry_pending_path"),
        ("TELEMETRY_LOG_DIR", "/test/logs", "telemetry_log_dir"),
    ],
)
def test_telemetry_settings_paths_and_executable_are_environment_overridable(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, attribute: str
) -> None:
    monkeypatch.setenv(f"PALMIMO_{name}", value)
    assert str(getattr(get_settings(), attribute)) == value


@pytest.mark.parametrize("outcome", [200, 503, "timeout"])
def test_collector_health_reports_only_successful_local_responses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: int | str
) -> None:
    from types import SimpleNamespace

    runtime = LocalTelemetryRuntimePort(
        otelcol_bin="unused", status_path=tmp_path / "status.json", health_url="http://127.0.0.1:13133"
    )

    class Response:
        status = outcome

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

    def open_url(url: str, *, timeout: float) -> Response:
        assert url == "http://127.0.0.1:13133"
        assert timeout == 0.25
        if outcome == "timeout":
            raise TimeoutError()
        return Response()

    monkeypatch.setattr(runtime, "_http", SimpleNamespace(open=open_url))
    assert runtime.healthy(timeout_s=0.25) is (outcome == 200)


@pytest.mark.parametrize("extra", [False, True])
@pytest.mark.parametrize("reason", ["invalid", "future_reason"])
def test_launcher_status_preserves_source_and_hash_with_future_fields(tmp_path: Path, extra: bool, reason: str) -> None:
    path = tmp_path / "status.json"
    raw: dict[str, Any] = {"source": "default", "reason": reason, "sha256": "a" * 64, "invocation_id": "b" * 32}
    if extra:
        raw["future_field"] = {"ignored": True}
    path.write_text(json.dumps(raw))
    status = LocalTelemetryRuntimePort(
        otelcol_bin="unused", status_path=path, health_url="http://127.0.0.1:13133"
    ).launcher_status()
    assert status is not None
    assert status.source == "default"
    assert status.sha256 == "a" * 64
    assert status.reason == ("invalid" if reason == "invalid" else "unknown")


@pytest.mark.parametrize("saved", [None, b"\xfforiginal"])
def test_pending_journal_preserves_previous_bytes_and_absence_privately(tmp_path: Path, saved: bytes | None) -> None:
    from palmimo_portal.ports import TelemetryPending

    path = tmp_path / "telemetry.json"
    journal = tmp_path / "telemetry.pending.json"
    store = FileTelemetryStore(path, tmp_path / "telemetry.lock")
    pending = TelemetryPending(saved, b"old config", new_sha256="a" * 64)
    with store.lock():
        assert store.is_locked()
        store.write_pending(pending)
        assert stat.S_IMODE(journal.stat().st_mode) == 0o600
        assert FileTelemetryStore(path, tmp_path / "telemetry.lock").read_pending() == pending
        store.write(saved)
        assert store.read() == saved
        store.write_pending(None)
        assert not journal.exists()
    assert not store.is_locked()


@pytest.mark.parametrize("outcome", ["success", "failed", "interrupted"])
def test_unreadable_saved_file_can_be_replaced_without_losing_rollback_bytes(
    app: Any, adapters: Any, tmp_path: Path, outcome: str
) -> None:
    from palmimo_portal.core.telemetry import default_settings, settings_to_json

    original = b"unreadable original"
    path = tmp_path / "telemetry.json"
    path.write_bytes(original)
    path.chmod(0)
    store = FileTelemetryStore(path, tmp_path / "telemetry.lock")
    app.state.telemetry_service.store = store
    adapters.telemetry_unit.restart_result = "failed" if outcome == "failed" else "done"
    try:
        assert app.state.telemetry_service.view().saved_unreadable
        raw = json.loads(settings_to_json(default_settings()))
        raw.pop("schema")
        if outcome == "success":
            result = app.state.telemetry_service.apply(raw)
            assert not result.saved_unreadable
            assert store.read() == settings_to_json(default_settings())
        else:
            from palmimo_portal.core.telemetry_apply import TelemetryApplyError

            def crash() -> None:
                raise SystemExit()

            if outcome == "interrupted":
                adapters.telemetry_unit.on_restart = crash
            with pytest.raises(SystemExit if outcome == "interrupted" else TelemetryApplyError):
                app.state.telemetry_service.apply(raw)
            if outcome == "interrupted":
                adapters.telemetry_unit.on_restart = adapters.telemetry_runtime.restarted
                app.state.telemetry_service.reconcile()
                assert stat.S_IMODE(path.stat().st_mode) == 0
            path.chmod(0o600)
            assert store.read() == original
        assert store.read_pending() is None
    finally:
        path.chmod(0o600)


def test_shared_lock_probes_do_not_report_each_other_as_an_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl
    from concurrent.futures import ThreadPoolExecutor

    store = FileTelemetryStore(tmp_path / "telemetry.json", tmp_path / "telemetry.lock")
    store.is_locked()
    barrier = threading.Barrier(2)
    flock = fcntl.flock

    def overlapping_probe(fd: int, operation: int) -> None:
        flock(fd, operation)
        if operation != fcntl.LOCK_UN:
            barrier.wait(timeout=2)

    monkeypatch.setattr(fcntl, "flock", overlapping_probe)
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(store.is_locked) for _ in range(2)]
        assert [future.result(timeout=3) for future in futures] == [False, False]


@pytest.mark.parametrize(
    ("readable", "expected"), [(True, True), (False, False), (None, None), ("false", None), (0, None)]
)
def test_launcher_status_reports_journal_readability_without_rejecting_older_status(
    tmp_path: Path, readable: object, expected: bool | None
) -> None:
    path = tmp_path / "status.json"
    raw: dict[str, Any] = {"source": "portal", "reason": None, "sha256": "a" * 64, "invocation_id": "b" * 32}
    if readable is not None:
        raw["journald_readable"] = readable
    path.write_text(json.dumps(raw))
    status = LocalTelemetryRuntimePort(
        otelcol_bin="/nonexistent/otelcol", status_path=path, health_url="http://127.0.0.1:13133"
    ).launcher_status()
    assert status is not None
    assert status.journald_readable is expected
