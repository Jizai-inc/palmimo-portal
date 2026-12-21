"""Tests for startup autostart (design doc 2.5): the `_lifespan` step in `api/app.py` after finalize."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from palmimo_portal.api.app import create_app
from palmimo_portal.ports import AppRecord, AppSource, AppsState, PlatformVerifyDiff, UnitStatus
from palmimo_portal.settings import Settings
from palmimo_portal.testing.fakes import FakeAdapterBundle


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    platform_dir = overrides.get("platform_dir", tmp_path / "platform")
    assert isinstance(platform_dir, Path)
    current = platform_dir / "current"
    current.mkdir(parents=True, exist_ok=True)
    (current / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    values = {"platform_dir": platform_dir, "startup_run_in_thread": False, "start_run_in_thread": False, **overrides}
    return Settings(
        allowed_hosts=frozenset({"testserver"}),
        static_dir=tmp_path / "static-not-built",
        apps_dir=tmp_path / "apps",
        uv_cache_dir=tmp_path / "uv-cache",
        **values,  # type: ignore[arg-type]
    )


def _record(name: str, *, autostart: bool) -> AppRecord:
    return AppRecord(
        name=name,
        source=AppSource(type="zip"),
        installed_at=0.0,
        params={},
        autostart=autostart,
        last_job=None,
        id=name,
    )


_MANIFEST = """
schema = 1
name = "{name}"
description = "d"
command = ["run"]

[env.API_KEY]
description = "required key"
"""


def _write_app(settings: Settings, name: str) -> None:
    # A manifest + venv present on disk (so startup finalize does not mark this app `broken`
    # and exclude it from autostart selection before _run_autostart ever sees it), but no
    # bound secret for its required env var -- start_app fails at that precheck.
    project_dir = settings.apps_dir / name
    project_dir.mkdir(parents=True)
    (project_dir / "palmimo.toml").write_text(_MANIFEST.format(name=name), encoding="utf-8")
    venv_bin = project_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("", encoding="utf-8")


def _messages(caplog: pytest.LogCaptureFixture, substring: str) -> list[str]:
    return [record.getMessage() for record in caplog.records if substring in record.getMessage()]


def test_autostart_selects_no_app_when_none_are_flagged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    app = create_app(_settings(tmp_path))
    caplog.set_level(logging.INFO, logger="palmimo_portal")

    with TestClient(app):
        pass

    assert _messages(caplog, "autostart: no app selected")


def test_autostart_starts_at_most_one_app_and_logs_the_rest_skipped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _settings(tmp_path)
    _write_app(settings, "app-a")
    _write_app(settings, "app-b")
    app = create_app(settings)
    adapters: FakeAdapterBundle = app.state.adapters
    adapters.state.write_apps_state(
        AppsState(apps={"app-a": _record("app-a", autostart=True), "app-b": _record("app-b", autostart=True)})
    )
    caplog.set_level(logging.INFO, logger="palmimo_portal")

    with TestClient(app):
        pass

    assert _messages(caplog, "autostart: selected name=app-a") == ["autostart: selected name=app-a"]
    assert _messages(caplog, "autostart: skipped name=app-b") == ["autostart: skipped name=app-b"]
    assert not _messages(caplog, "autostart: skipped name=app-a")


def test_autostart_never_selects_an_app_that_is_not_flagged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    app = create_app(_settings(tmp_path))
    adapters: FakeAdapterBundle = app.state.adapters
    adapters.state.write_apps_state(AppsState(apps={"app-a": _record("app-a", autostart=False)}))
    caplog.set_level(logging.INFO, logger="palmimo_portal")

    with TestClient(app):
        pass

    assert _messages(caplog, "autostart: no app selected")


def test_autostart_skips_a_broken_app_and_starts_the_next_flagged_one(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _settings(tmp_path)
    _write_app(settings, "app-b")
    app = create_app(settings)
    adapters: FakeAdapterBundle = app.state.adapters
    adapters.state.write_apps_state(
        AppsState(apps={"app-a": _record("app-a", autostart=True), "app-b": _record("app-b", autostart=True)})
    )
    caplog.set_level(logging.INFO, logger="palmimo_portal")

    with TestClient(app):
        pass

    assert _messages(caplog, "autostart: selected name=app-b") == ["autostart: selected name=app-b"]
    assert not _messages(caplog, "autostart: skipped")


def test_startup_stops_an_orphan_sync_unit_before_cleaning_staging_and_trash(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # A process that died mid-job can leave its palmimo-app-sync@ unit running against the
    # `.staging/<id>/` tree cleanup is about to purge -- it must be stopped first.
    from palmimo_portal.core.apps_jobs import AppsJobContext
    from palmimo_portal.testing.fakes import FakeSyncUnitPort

    app = create_app(_settings(tmp_path))
    ctx: AppsJobContext = app.state.apps_job_context
    sync_unit = ctx.sync_unit
    assert isinstance(sync_unit, FakeSyncUnitPort)
    sync_unit.active_instances.add("jstuck")
    caplog.set_level(logging.WARNING, logger="palmimo_portal")

    with TestClient(app):
        pass

    assert "jstuck" in sync_unit.stop_calls
    assert _messages(caplog, "apps: stopped orphan sync unit instance=jstuck")


def test_startup_does_not_sweep_orphan_app_dirs_when_the_ledger_is_corrupt(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # A legacy (pre-3.9) name-keyed ledger reads as corrupt (design doc 3.9); running the
    # orphan sweep against it anyway would read as "nothing is installed" and delete every
    # app's directory before the operator ever gets a chance to reset or recover the ledger.
    settings = _settings(tmp_path)
    orphan = settings.apps_dir / "not-an-id"
    orphan.mkdir(parents=True)
    app = create_app(settings)
    adapters: FakeAdapterBundle = app.state.adapters
    adapters.state.apps_state_corrupt = True
    caplog.set_level(logging.ERROR, logger="palmimo_portal")

    with TestClient(app):
        pass

    assert orphan.exists()
    assert _messages(caplog, "apps: ledger corrupt; skipping the orphan app directory sweep")


def test_startup_sweeps_orphan_app_dirs_when_the_ledger_is_absent(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    orphan = settings.apps_dir / "not-an-id"
    orphan.mkdir(parents=True)
    app = create_app(settings)

    with TestClient(app):
        pass

    assert not orphan.exists()


def test_autostart_runs_after_startup_finalize(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    app = create_app(_settings(tmp_path))
    caplog.set_level(logging.INFO, logger="palmimo_portal")

    with TestClient(app):
        pass

    finalize_index = next(
        i for i, record in enumerate(caplog.records) if "apps: startup finalize" in record.getMessage()
    )
    autostart_index = next(i for i, record in enumerate(caplog.records) if "autostart:" in record.getMessage())
    assert finalize_index < autostart_index


def test_autostart_failure_does_not_prevent_the_app_from_starting(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # app-a's required env var has no bound secret -- start_app fails at that precheck.
    # The point of this test: that failure must not propagate out of the lifespan handler.
    settings = _settings(tmp_path)
    _write_app(settings, "app-a")
    app = create_app(settings)
    adapters: FakeAdapterBundle = app.state.adapters
    adapters.state.write_apps_state(AppsState(apps={"app-a": _record("app-a", autostart=True)}))
    caplog.set_level(logging.INFO, logger="palmimo_portal")

    with TestClient(app) as client:
        response = client.get("/api/v1/system/status")

    assert response.status_code == 200
    assert _messages(caplog, "autostart: failed reason=env_unbound")


def test_autostart_disabled_by_settings_never_attempts_a_start(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    app = create_app(_settings(tmp_path, autostart_enabled=False))
    adapters: FakeAdapterBundle = app.state.adapters
    adapters.state.write_apps_state(AppsState(apps={"app-a": _record("app-a", autostart=True)}))
    caplog.set_level(logging.INFO, logger="palmimo_portal")

    with TestClient(app):
        pass

    assert not _messages(caplog, "autostart:")
    assert adapters.app_unit.start_calls == []


def test_autostart_skips_an_app_whose_unit_is_already_active(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    # The unit can already be running on its own systemd lifecycle (surviving a Portal
    # restart) -- starting it again would reset DeviceAllow out from under it.
    settings = _settings(tmp_path)
    _write_app(settings, "app-a")
    app = create_app(settings)
    adapters: FakeAdapterBundle = app.state.adapters
    adapters.state.write_apps_state(AppsState(apps={"app-a": _record("app-a", autostart=True)}))
    adapters.app_unit.statuses["app-a"] = UnitStatus(
        active_state="active", sub_state="running", result="success", exec_main_status=0
    )
    caplog.set_level(logging.INFO, logger="palmimo_portal")

    with TestClient(app):
        pass

    assert _messages(caplog, "autostart: already running name=app-a")
    assert adapters.app_unit.device_allow_calls == []
    assert adapters.app_unit.start_calls == []


def test_startup_verify_logs_begin_and_end(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    app = create_app(_settings(tmp_path))
    caplog.set_level(logging.INFO, logger="palmimo_portal")

    with TestClient(app):
        pass

    assert _messages(caplog, "app-platform: startup verify begin")
    assert _messages(caplog, "app-platform: startup verify end")


@pytest.mark.parametrize("repairs_pending", [False, True])
def test_startup_readiness_refresh_failure_does_not_prevent_the_app_from_serving(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, repairs_pending: bool
) -> None:
    app = create_app(_settings(tmp_path))
    adapters: FakeAdapterBundle = app.state.adapters
    if repairs_pending:
        adapters.state.write_display_asset_repairs({"zip.face"})

    def _boom() -> None:
        raise RuntimeError("verify crashed")

    adapters.platform.read_installed = _boom  # type: ignore[method-assign]
    caplog.set_level(logging.INFO, logger="palmimo_portal")

    with TestClient(app) as client:
        response = client.get("/api/v1/system/status")

    assert response.status_code == 200
    assert not response.json()["display_sync"]["pending"]
    assert _messages(caplog, "app-platform: startup verify failed")


def test_startup_not_ready_log_includes_missing_paths_and_journal_readable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    platform_dir = tmp_path / "platform"
    bundle_dir = platform_dir / "current"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    app = create_app(_settings(tmp_path, platform_dir=platform_dir))
    adapters: FakeAdapterBundle = app.state.adapters
    adapters.platform.verify_diffs = [PlatformVerifyDiff(path="/usr/lib/palmimo/app-launch", kind="missing")]
    adapters.journal.readable = False
    caplog.set_level(logging.WARNING, logger="palmimo_portal")

    with TestClient(app):
        pass

    [message] = _messages(caplog, "app-platform: not ready")
    assert "diffs=[('missing', '/usr/lib/palmimo/app-launch')]" in message
    assert "journal_readable=False" in message


def test_create_app_wires_a_working_start_deps(tmp_path: Path) -> None:
    # Sanity: app.state.start_deps exists and start/stop endpoints (api/apps.py) can use it --
    # without this wiring, every request to those routes 500s with an AttributeError.
    app: FastAPI = create_app(_settings(tmp_path))

    assert app.state.start_deps is not None


def test_startup_keeps_app_directories_when_the_ledger_is_corrupt(tmp_path: Path) -> None:
    # A corrupt apps.json reads as an empty ledger; the orphan sweep must not take that
    # as "no apps are installed" and trash every installed app.
    from palmimo_portal.core.apps_jobs import AppsJobContext
    from palmimo_portal.testing.fakes import FakeStateStore

    app = create_app(_settings(tmp_path))
    ctx: AppsJobContext = app.state.apps_job_context
    installed = ctx.apps_dir / "palmimo-teleop"
    installed.mkdir(parents=True)
    (installed / "palmimo.toml").write_text("schema = 1")
    state_store = app.state.adapters.state
    assert isinstance(state_store, FakeStateStore)
    state_store.apps_state_corrupt = True

    with TestClient(app):
        pass

    assert (installed / "palmimo.toml").is_file()


@pytest.mark.parametrize("failure", ["stop-raises", "still-active"])
def test_startup_blocks_app_jobs_but_still_finalizes_when_an_orphan_sync_unit_cannot_be_stopped(
    tmp_path: Path, failure: str
) -> None:
    from dataclasses import replace

    from palmimo_portal.core.apps_jobs import AppsJobContext
    from palmimo_portal.ports import AppJob, AppsLockTimeoutError
    from palmimo_portal.testing.fakes import FakeSyncUnitPort

    settings = _settings(tmp_path)
    app = create_app(settings)
    adapters: FakeAdapterBundle = app.state.adapters
    ctx: AppsJobContext = app.state.apps_job_context
    sync_unit = ctx.sync_unit
    assert isinstance(sync_unit, FakeSyncUnitPort)
    sync_unit.active_instances.add("jstuck")
    if failure == "stop-raises":
        sync_unit.raise_on_stop = OSError("dbus unavailable")
    else:
        sync_unit.stop_keeps_active = True
    staged = ctx.staging_dir / "jstuck"
    staged.mkdir(parents=True)
    running = AppJob(
        id="jrunning", kind="update", state="running", step="sync", started_at=1.0, error=None, finished_at=None
    )
    adapters.state.write_apps_state(
        replace(
            AppsState(apps={"app-a": _record("app-a", autostart=False)}), current_job=running, current_job_app="app-a"
        )
    )

    with TestClient(app):
        pass

    assert staged.exists()
    assert adapters.state.read_apps_state().current_job is None
    with pytest.raises(AppsLockTimeoutError), adapters.state.lock_apps():
        pass


@pytest.mark.parametrize("connected", [True, False])
def test_startup_recovers_preempted_app_before_autostart(tmp_path: Path, connected: bool) -> None:
    from palmimo_portal.core.platform_update import IDLE_PLATFORM_STATE, advance, start_update
    from palmimo_portal.ports import ConnectionState, PreemptedApp, WifiStatus

    settings = _settings(tmp_path)
    for name in ("selected", "preempted"):
        _write_app(settings, name)
        (settings.apps_dir / name / "palmimo.toml").write_text(
            f'schema = 1\nname = "{name}"\ndescription = "d"\ncommand = ["run"]\n'
        )
    app = create_app(settings)
    adapters: FakeAdapterBundle = app.state.adapters
    adapters.state.write_apps_state(
        AppsState(
            apps={
                "selected": _record("selected", autostart=True),
                "preempted": _record("preempted", autostart=False),
            }
        )
    )
    record = PreemptedApp("preempted", "display-firmware")
    adapters.state.write_preempted_app(record)
    adapters.network.status = WifiStatus(
        state=ConnectionState.CONNECTED if connected else ConnectionState.UNPROVISIONED,
        ssid="home" if connected else None,
        ip_address="192.0.2.1" if connected else None,
    )
    adapters.state.write_platform_update_state(advance(start_update(IDLE_PLATFORM_STATE, 2, 1), "display_firmware"))
    with TestClient(app):
        assert adapters.app_unit.start_calls == ["preempted"]
        assert adapters.state.read_preempted_app() is None
        state = adapters.state.read_platform_update_state()
        assert state.job.state == "done"
        assert state.display_firmware is not None
        assert state.display_firmware.result == "interrupted"


@pytest.mark.parametrize(
    ("result", "recorded_boot", "current_boot", "expected"),
    [
        ("updated", None, None, "updated"),
        ("current", None, None, "current"),
        (None, None, None, "interrupted"),
        ("updated", "boot-a", "boot-a", "busy"),
        ("updated", "boot-a", "boot-b", "updated"),
        (None, "boot-a", None, "interrupted"),
    ],
)
def test_startup_prefers_boot_firmware_result_to_interruption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result: str | None,
    recorded_boot: str | None,
    current_boot: str | None,
    expected: str,
) -> None:
    import json
    from dataclasses import replace

    from palmimo_portal.adapters.platform import SudoPlatformPort
    from palmimo_portal.core.platform_update import IDLE_PLATFORM_STATE, advance, start_update
    from palmimo_portal.ports import DisplayFirmwareResult

    app = create_app(_settings(tmp_path))
    adapters: FakeAdapterBundle = app.state.adapters
    adapters.platform.boot_id = current_boot
    path = tmp_path / "firmware.json"
    if result is not None:
        path.write_text(json.dumps({"last_result": result, "last_reason": None}))
    port = SudoPlatformPort(installed_path=tmp_path / "installed.json", display_firmware_state_path=path)
    monkeypatch.setattr(adapters.platform, "read_display_firmware_state", port.read_display_firmware_state)
    state = advance(start_update(IDLE_PLATFORM_STATE, 2, 1), "display_firmware")
    if recorded_boot is not None:
        state = replace(state, display_firmware=DisplayFirmwareResult(result="busy", boot_id=recorded_boot))
    adapters.state.write_platform_update_state(state)
    with TestClient(app):
        state = adapters.state.read_platform_update_state()
        assert state.job.state == "done"
        assert state.display_firmware is not None
        assert state.display_firmware.result == expected


@pytest.mark.parametrize("preempted", [False, True])
def test_startup_starts_app_without_network_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preempted: bool,
) -> None:
    from palmimo_portal.ports import PreemptedApp

    settings = _settings(tmp_path)
    _write_app(settings, "app-a")
    (settings.apps_dir / "app-a" / "palmimo.toml").write_text(
        'schema = 1\nname = "app-a"\ndescription = "d"\ncommand = ["run"]\n'
    )
    app = create_app(settings)
    adapters: FakeAdapterBundle = app.state.adapters
    adapters.state.write_apps_state(AppsState(apps={"app-a": _record("app-a", autostart=True)}))
    if preempted:
        adapters.state.write_preempted_app(PreemptedApp("app-a", "display-firmware"))

    def unavailable() -> None:
        raise RuntimeError("comitup unavailable")

    monkeypatch.setattr(adapters.network, "get_status", unavailable)
    with TestClient(app):
        assert adapters.app_unit.start_calls == ["app-a"]
        assert adapters.state.read_preempted_app() is None


@pytest.mark.parametrize(
    ("failure", "preempted"),
    [
        ("none", True),
        ("wifi-start", True),
        ("wifi-cleanup", True),
        ("app-restore", True),
        ("wifi-start", False),
        ("wifi-cleanup", False),
    ],
)
def test_startup_recovers_wifi_marks_and_preempted_apps_independently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    preempted: bool,
) -> None:
    import threading
    from collections.abc import Callable
    from dataclasses import replace

    from palmimo_portal.core.wifi_attempt_manager import WifiAttemptManager
    from palmimo_portal.ports import PreemptedApp, WifiAttempt, WifiDeviceStatus

    settings = _settings(tmp_path)
    for name in ("selected", "preempted"):
        _write_app(settings, name)
        (settings.apps_dir / name / "palmimo.toml").write_text(
            f'schema = 1\nname = "{name}"\ndescription = "d"\ncommand = ["run"]\n'
        )
    app = create_app(settings)
    adapters: FakeAdapterBundle = app.state.adapters
    adapters.state.write_apps_state(
        AppsState(
            apps={
                "selected": _record("selected", autostart=True),
                "preempted": _record("preempted", autostart=False),
            }
        )
    )
    record = PreemptedApp("preempted", "display-firmware") if preempted else None
    adapters.state.write_preempted_app(record)
    uid = adapters.wifi_profiles.add_profile(
        b"home",
        "test-password",
        name="palmimo-try-abandoned",
        priority=10,
        user_data={
            "palmimo.attempt.id": "abandoned",
            "palmimo.attempt.phase": "pending",
            "palmimo.attempt.role": "try",
        },
    )
    adapters.wifi_profiles.device = WifiDeviceStatus(100, uid)
    adapters.state.write_last_wifi_attempt(WifiAttempt("home", "attempting", 1.0))
    pending: list[Callable[[], None]] = []
    events: list[str] = []

    def spawn(work: Callable[[], None]) -> None:
        events.append("wifi")
        if failure == "wifi-start":
            raise RuntimeError("recovery thread unavailable")
        pending.append(work)

    manager = WifiAttemptManager(
        adapters.wifi_profiles,
        adapters.comitup_service,
        adapters.state,
        edit_lock=threading.RLock(),
        legacy_connect=lambda *args: None,
        legacy_status=adapters.network.get_status,
        spawn_recovery=spawn,
    )
    app.state.adapters = replace(adapters, wifi_attempts=manager)
    original_start = adapters.app_unit.start

    def start(name: str) -> None:
        events.append("app")
        original_start(name)

    monkeypatch.setattr(adapters.app_unit, "start", start)
    if failure == "app-restore":
        adapters.app_unit.raise_on_start = RuntimeError("app unit unavailable")
    if failure == "wifi-cleanup":
        adapters.wifi_profiles.raise_on_call = RuntimeError("profile backend unavailable")

    with TestClient(app):
        attempts = 2 if failure == "app-restore" else 1
        assert events == ["wifi", *(["app"] * attempts)]
        assert adapters.app_unit.start_calls == (["preempted"] * attempts if preempted else ["selected"])
        assert adapters.state.read_preempted_app() == (record if failure == "app-restore" else None)
        assert len(pending) == (0 if failure == "wifi-start" else 1)
        for work in pending:
            work()
        adapters.wifi_profiles.raise_on_call = None
        cleaned = failure not in {"wifi-start", "wifi-cleanup"}
        assert adapters.wifi_profiles.list_profiles()[0].user_data == (
            {}
            if cleaned
            else {
                "palmimo.attempt.id": "abandoned",
                "palmimo.attempt.phase": "pending",
                "palmimo.attempt.role": "try",
            }
        )
        attempt = adapters.state.read_last_wifi_attempt()
        assert attempt is not None
        assert attempt.result == ("connected" if cleaned else "attempting")
