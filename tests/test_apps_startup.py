import shutil
import threading
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from palmimo_portal.adapters.display_assets import AppEnvironment
from palmimo_portal.api.app import create_app
from palmimo_portal.ports import AppJob, AppRecord, AppSource, AppsState, DisplayFirmwareResult, PreemptedApp
from palmimo_portal.settings import Settings
from palmimo_portal.testing.fakes import FakeAdapterBundle, FakeAppDataPort
from tests.conftest import CSRF_HEADERS, login_session


@pytest.fixture
def startup_app(tmp_path: Path) -> FastAPI:
    platform = tmp_path / "platform"
    (platform / "current").mkdir(parents=True)
    (platform / "current" / "install.sh").touch()
    app = create_app(
        Settings(
            allowed_hosts=frozenset({"testserver"}),
            apps_dir=tmp_path / "apps",
            platform_dir=platform,
            periodic_enabled=False,
            start_run_in_thread=False,
            startup_run_in_thread=False,
        )
    )

    app.state.adapters.app_environment.display_firmware_need = "2"
    return app


def install(app: FastAPI, name: str, *, auto: bool = False, display: bool = True) -> None:
    project = app.state.apps_job_context.app_dir(name)
    (project / ".venv" / "bin").mkdir(parents=True)
    (project / ".venv" / "bin" / "python").touch()
    (project / "palmimo.toml").write_text(
        f'schema=1\nname="{name}"\ndescription="d"\ncommand=["run"]\ndevices={["motor_display"] if display else []!s}\n'
    )
    record = AppRecord(name, AppSource("zip"), 0, {}, auto, None, id=name)
    app.state.adapters.state.update_apps_state(lambda state: replace(state, apps={**state.apps, name: record}))


@pytest.mark.parametrize(
    ("saved", "current", "step", "expected"),
    [
        ("a", "a", "firmware", "resume"),
        ("a", "a", "assets", "resume"),
        ("a", "a", "launch", "auto"),
        ("a", "b", "firmware", "auto"),
        (None, "a", "firmware", "auto"),
        ("a", None, "firmware", "auto"),
        (None, None, "firmware", "auto"),
    ],
)
def test_startup_resumes_prelaunch_starts_only_on_same_known_boot(
    startup_app: FastAPI, saved: str | None, current: str | None, step: str, expected: str
) -> None:
    install(startup_app, "resume")
    install(startup_app, "auto", auto=True)
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.platform.boot_id = current
    job = AppJob("interrupted", "start", "running", step, None, 0, None, boot_id=saved)
    adapters.state.update_apps_state(lambda state: replace(state, current_job=job, current_job_app="resume"))
    with TestClient(startup_app):
        assert adapters.app_unit.start_calls == [expected]
        state = adapters.state.read_apps_state()
        assert state.current_job is None
        last_job = state.apps[expected].last_job
        assert last_job is not None
        assert last_job.state == "done"
        if expected != "resume":
            interrupted = state.apps["resume"].last_job
            assert interrupted is not None
            assert interrupted.state == "failed" and interrupted.error == "interrupted"


@pytest.mark.parametrize(("failed_step", "expected"), [("assets", "done"), ("launch", "failed")])
def test_autostart_requires_launch_progress_write_only(
    startup_app: FastAPI, monkeypatch: pytest.MonkeyPatch, failed_step: str, expected: str
) -> None:
    install(startup_app, "auto", auto=True)
    adapters: FakeAdapterBundle = startup_app.state.adapters
    original_write = adapters.state.write_apps_state

    def write(state: AppsState) -> None:
        job = state.current_job
        if job is not None and job.kind == "start" and job.state == "running" and job.step == failed_step:
            raise OSError("ledger unavailable")
        original_write(state)

    monkeypatch.setattr(adapters.state, "write_apps_state", write)
    with TestClient(startup_app):
        assert adapters.app_unit.start_calls == (["auto"] if expected == "done" else [])
        state = adapters.state.read_apps_state()
        assert state.current_job is None
        last_job = state.apps["auto"].last_job
        assert last_job is not None and last_job.state == expected


def test_startup_backfills_only_unknown_requirements_with_existing_venvs(startup_app: FastAPI) -> None:
    install(startup_app, "unknown")
    install(startup_app, "known")
    install(startup_app, "missing")
    adapters: FakeAdapterBundle = startup_app.state.adapters
    shutil.rmtree(startup_app.state.apps_job_context.app_dir("missing") / ".venv")
    adapters.state.update_apps_state(
        lambda state: replace(state, apps={**state.apps, "known": replace(state.apps["known"], display_firmware="1")})
    )
    adapters.app_environment.display_firmware_need = "2"
    with TestClient(startup_app):
        apps = adapters.state.read_apps_state().apps
        assert apps["unknown"].display_firmware == "2"
        assert apps["known"].display_firmware == "1"
        assert apps["missing"].display_firmware is None


@pytest.mark.parametrize("blocked", ["venv", "project_component"])
def test_startup_backfill_waits_until_a_venv_directory_can_be_opened(startup_app: FastAPI, blocked: str) -> None:
    install(startup_app, "blocked")
    adapters: FakeAdapterBundle = startup_app.state.adapters
    ctx = startup_app.state.apps_job_context
    ctx.app_environment = AppEnvironment()
    project = ctx.app_dir("blocked")
    shutil.rmtree(project / ".venv")
    if blocked == "project_component":
        obstruction = project / "nested"
        project = obstruction / "project"
        state = adapters.state.read_apps_state()
        record = state.apps["blocked"]
        adapters.state.write_apps_state(
            replace(state, apps={"blocked": replace(record, source=replace(record.source, subdir="nested/project"))})
        )
    else:
        obstruction = project / ".venv"
    obstruction.write_bytes(b"file")

    with TestClient(startup_app):
        assert adapters.state.read_apps_state().apps["blocked"].display_firmware is None

    obstruction.unlink()
    site = project / ".venv/lib/python3.12/site-packages"
    dist = site / "palmimo_sdk-2.dist-info"
    dist.mkdir(parents=True)
    (dist / "RECORD").write_text("palmimo_sdk/display_firmware.json,,\n")
    package = site / "palmimo_sdk"
    package.mkdir()
    (package / "display_firmware.json").write_text('{"schema":1,"protocol":2}')

    with TestClient(startup_app):
        assert adapters.state.read_apps_state().apps["blocked"].display_firmware == "2"


def test_startup_retries_orphan_app_data_after_apps_lock_is_released(startup_app: FastAPI) -> None:
    adapters: FakeAdapterBundle = startup_app.state.adapters
    ctx = startup_app.state.apps_job_context
    orphan = ctx.app_data_dir / "orphan"
    app_data = FakeAppDataPort(paths={orphan: None})
    ctx.app_data = app_data
    with ExitStack() as lifespan:
        with adapters.state.lock_apps():
            lifespan.enter_context(TestClient(startup_app))
            sweep = next((thread for thread in threading.enumerate() if thread.name == "palmimo-app-data-sweep"), None)
            if sweep is not None:
                sweep.join(timeout=0.2)
            assert orphan in app_data.paths
        if sweep is not None:
            sweep.join(timeout=5)
        assert orphan not in app_data.paths


def test_startup_skips_display_desire_when_platform_not_ready(startup_app: FastAPI) -> None:
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.platform.installed = None
    with TestClient(startup_app):
        assert adapters.platform.desire_display_firmware_calls == []
        assert adapters.platform.display_firmware_calls == 0


def test_startup_falls_back_to_maintenance_when_autostart_precheck_fails(startup_app: FastAPI) -> None:
    install(startup_app, "auto", auto=True)
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.app_environment.display_firmware_need = "1"
    (startup_app.state.apps_job_context.app_dir("auto") / "palmimo.toml").write_text(
        'schema=1\nname="auto"\ndescription="d"\ncommand=["run"]\ndevices=["motor_display"]\n[env.KEY]\ndescription="required"\n'
    )
    with TestClient(startup_app):
        assert adapters.app_unit.start_calls == []
        assert adapters.platform.display_firmware_calls == 1
        assert adapters.platform.desire_display_firmware_calls == [(1, "initial")]


def test_startup_serves_http_during_ensure_and_keeps_monitor_stopped_after_shutdown(
    startup_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(startup_app, "auto", auto=True)
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.app_environment.display_firmware_need = "2"
    startup_app.state.settings = replace(
        startup_app.state.settings, startup_run_in_thread=True, wifi_setup_enabled=True
    )
    entered = threading.Event()
    release = threading.Event()
    monitor_started = threading.Event()
    monkeypatch.setattr(startup_app.state.wifi_setup, "run_forever", monitor_started.set)

    def ensure() -> DisplayFirmwareResult:
        entered.set()
        assert release.wait(5)
        return DisplayFirmwareResult("current")

    monkeypatch.setattr(adapters.platform, "ensure_display_firmware", ensure)
    try:
        with TestClient(startup_app) as client:
            assert entered.wait(3)
            assert client.get("/api/v1/nonexistent").status_code == 404
    finally:
        release.set()
        startup_app.state.startup_thread.join(3)
    assert not startup_app.state.startup_thread.is_alive()
    assert not monitor_started.is_set()
    last_job = adapters.state.read_apps_state().apps["auto"].last_job
    assert last_job is not None and last_job.state == "done"


def test_wifi_monitor_starts_after_preempted_app_recovery(
    startup_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(startup_app, "face")
    startup_app.state.settings = replace(startup_app.state.settings, wifi_setup_enabled=True)
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.state.write_preempted_app(PreemptedApp("face", "display-firmware"))
    observed: list[list[str]] = []
    monitor = threading.Event()

    def run() -> None:
        observed.append(list(adapters.app_unit.start_calls))
        monitor.set()

    monkeypatch.setattr(startup_app.state.wifi_setup, "run_forever", run)
    with TestClient(startup_app):
        assert monitor.wait(3)
        assert observed == [["face"]]


def test_preempt_recovery_suppresses_interrupted_resume_and_autostart(startup_app: FastAPI) -> None:
    for name in ("face", "resume", "auto"):
        install(startup_app, name, auto=name == "auto")
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.platform.boot_id = "boot"
    job = AppJob("interrupted", "start", "running", "firmware", None, 0, None, boot_id="boot")
    adapters.state.update_apps_state(lambda state: replace(state, current_job=job, current_job_app="resume"))
    adapters.state.write_preempted_app(PreemptedApp("face", "display-firmware"))
    with TestClient(startup_app):
        assert adapters.app_unit.start_calls == ["face"]
        assert adapters.state.read_preempted_app() is None
        interrupted = adapters.state.read_apps_state().apps["resume"].last_job
        assert interrupted is not None
        assert interrupted.error == "interrupted"


def test_wifi_monitor_starts_when_autostart_inspection_fails(
    startup_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(startup_app, "auto", auto=True)
    startup_app.state.settings = replace(startup_app.state.settings, wifi_setup_enabled=True)
    monitor = threading.Event()
    monkeypatch.setattr(startup_app.state.wifi_setup, "run_forever", monitor.set)

    def unavailable(name: str) -> None:
        raise RuntimeError("unit service unavailable")

    monkeypatch.setattr(startup_app.state.adapters.app_unit, "status", unavailable)
    with TestClient(startup_app):
        assert monitor.wait(3)


def test_initial_maintenance_waits_for_non_display_autostart_to_release_locks(
    startup_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    from palmimo_portal.core.apps_start_job import StartJobRunner

    install(startup_app, "auto", auto=True, display=False)
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.app_environment.display_firmware_need = "none"
    startup_app.state.settings = replace(startup_app.state.settings, startup_run_in_thread=True)
    startup_app.state.start_job_runner = StartJobRunner(startup_app.state.start_deps, run_in_thread=True)
    entered = threading.Event()
    release = threading.Event()
    ensured = threading.Event()
    original_start = adapters.app_unit.start
    original_ensure = adapters.platform.ensure_display_firmware

    def start(name: str) -> None:
        entered.set()
        assert release.wait(5)
        original_start(name)

    def ensure() -> DisplayFirmwareResult:
        result = original_ensure()
        ensured.set()
        return result

    monkeypatch.setattr(adapters.app_unit, "start", start)
    monkeypatch.setattr(adapters.platform, "ensure_display_firmware", ensure)
    try:
        with TestClient(startup_app):
            assert entered.wait(3)
            startup_app.state.startup_thread.join(timeout=0.2)
            assert startup_app.state.startup_thread.is_alive()
            assert not ensured.is_set()
            release.set()
            assert ensured.wait(3)
            assert adapters.platform.display_firmware_calls == 1
    finally:
        release.set()
        startup_app.state.startup_thread.join(3)


@pytest.mark.parametrize("by", ["display-firmware", "wifi-setup"])
@pytest.mark.parametrize("tool_unavailable", [False, True])
def test_startup_recovers_preempted_app_when_platform_not_ready(
    startup_app: FastAPI, by: str, tool_unavailable: bool
) -> None:
    from palmimo_portal.ports import PlatformCommandError

    install(startup_app, "face")
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.platform.installed = None
    if tool_unavailable:
        adapters.platform.display_error = PlatformCommandError("display_firmware", "tool unavailable")
    adapters.state.write_preempted_app(PreemptedApp("face", by))
    with TestClient(startup_app):
        assert adapters.app_unit.start_calls == ["face"]
        assert adapters.state.read_preempted_app() is None
        assert all(owner != "initial" for _, owner in adapters.platform.desire_display_firmware_calls)


def test_startup_clears_wifi_hold_when_platform_not_ready(startup_app: FastAPI) -> None:
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.platform.installed = None
    adapters.state.write_preempted_app(PreemptedApp(None, "wifi-setup", hold=True))
    with TestClient(startup_app):
        assert adapters.state.read_preempted_app() is None
        assert adapters.platform.desire_display_firmware_calls == []
        assert adapters.platform.display_firmware_calls == 0


@pytest.mark.parametrize("busy_stage", ["firmware", "assets"])
def test_periodic_recovery_retries_busy_preempt_without_ntp(startup_app: FastAPI, busy_stage: str) -> None:
    from palmimo_portal.ports import DisplayFirmwareSelection, DisplaySyncResult

    install(startup_app, "face")
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.clock.synchronized = False
    adapters.platform.display_firmware_selection = DisplayFirmwareSelection(2, "initial")
    pending = PreemptedApp("face", "display-firmware")
    adapters.state.write_preempted_app(pending)
    if busy_stage == "firmware":
        adapters.platform.display_firmware_result = DisplayFirmwareResult("busy")
    else:
        adapters.platform.display_sync_result = DisplaySyncResult("busy", (), (), "in use")
    with TestClient(startup_app):
        assert adapters.app_unit.start_calls == []
        assert adapters.state.read_preempted_app() == pending
        adapters.platform.display_firmware_result = DisplayFirmwareResult("current")
        adapters.platform.display_sync_result = DisplaySyncResult("synced", (), (), None)
        adapters.clock.monotonic_value += 5
        startup_app.state.periodic_scheduler.tick()
        assert adapters.app_unit.start_calls == ["face"]
        assert adapters.state.read_preempted_app() is None
        adapters.clock.monotonic_value += 5
        startup_app.state.periodic_scheduler.tick()
        assert adapters.app_unit.start_calls == ["face"]


@pytest.mark.parametrize("held_lock", ["apps", "run"])
def test_periodic_recovery_skips_contended_locks_and_resumes_after_release(
    startup_app: FastAPI, monkeypatch: pytest.MonkeyPatch, held_lock: str
) -> None:
    from contextlib import AbstractContextManager

    install(startup_app, "face")
    adapters: FakeAdapterBundle = startup_app.state.adapters
    with TestClient(startup_app):
        adapters.state.write_preempted_app(PreemptedApp("face", "display-firmware"))
        run_lock = adapters.state.lock_run
        budgets: list[float] = []

        def observed_run_lock(timeout_s: float = 0) -> AbstractContextManager[None]:
            budgets.append(timeout_s)
            return run_lock(timeout_s=0)

        monkeypatch.setattr(adapters.state, "lock_run", observed_run_lock)
        with adapters.state.lock_apps() if held_lock == "apps" else run_lock():
            adapters.clock.monotonic_value += 5
            startup_app.state.periodic_scheduler.tick()
            assert adapters.app_unit.start_calls == []
            assert adapters.state.read_preempted_app() is not None
            assert budgets == ([] if held_lock == "apps" else [0, 0])
        adapters.clock.monotonic_value += 5
        startup_app.state.periodic_scheduler.tick()
        assert adapters.app_unit.start_calls == ["face"]
        assert adapters.state.read_preempted_app() is None
        assert all(budget == 0 for budget in budgets)


def test_periodic_recovery_cannot_consume_startup_preempt_before_autostart_decision(
    startup_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    from palmimo_portal.api import app as app_module
    from palmimo_portal.ports import DisplayFirmwareSelection, UnitStatus

    install(startup_app, "face")
    install(startup_app, "auto", auto=True)
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.platform.display_firmware_selection = DisplayFirmwareSelection(2, "initial")
    adapters.state.write_preempted_app(PreemptedApp("face", "display-firmware"))
    original_restore = app_module.restore_preempted_app
    original_start = adapters.app_unit.start

    def start(name: str) -> None:
        original_start(name)
        if name == "face":
            adapters.app_unit.statuses[name] = UnitStatus("inactive", "dead", "success", 0)

    def restore(deps: object) -> bool:
        adapters.clock.monotonic_value += 5
        startup_app.state.periodic_scheduler.tick()
        return original_restore(startup_app.state.start_deps)

    monkeypatch.setattr(adapters.app_unit, "start", start)
    monkeypatch.setattr(app_module, "restore_preempted_app", restore)
    with TestClient(startup_app):
        assert adapters.app_unit.start_calls == ["face"]
        assert adapters.state.read_preempted_app() is None


def test_periodic_recovery_defers_stopping_unit_without_waiting(
    startup_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from palmimo_portal.core import display_firmware
    from palmimo_portal.ports import UnitStatus

    install(startup_app, "face")
    adapters: FakeAdapterBundle = startup_app.state.adapters
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        adapters.clock.monotonic_value += seconds

    with TestClient(startup_app):
        adapters.state.write_preempted_app(PreemptedApp("face", "display-firmware"))
        adapters.app_unit.statuses["face"] = UnitStatus("deactivating", "stop", "success", 0)
        monkeypatch.setattr(display_firmware, "time", SimpleNamespace(monotonic=adapters.clock.monotonic, sleep=sleep))
        adapters.clock.monotonic_value += 5
        startup_app.state.periodic_scheduler.tick()
        assert waits == []
        assert adapters.state.read_preempted_app() is not None
        assert adapters.app_unit.start_calls == []
        adapters.app_unit.statuses["face"] = UnitStatus("inactive", "dead", "success", 0)
        adapters.clock.monotonic_value += 5
        startup_app.state.periodic_scheduler.tick()
        assert adapters.app_unit.start_calls == ["face"]
        assert adapters.state.read_preempted_app() is None


@pytest.mark.parametrize("operation", ["reboot", "shutdown"])
@pytest.mark.parametrize(("phase", "fail"), [("firmware", False), ("firmware", True), ("assets", False)])
def test_initial_firmware_maintenance_blocks_power_only_while_writing(
    startup_app: FastAPI, monkeypatch: pytest.MonkeyPatch, operation: str, phase: str, fail: bool
) -> None:
    from palmimo_portal.ports import DisplayFirmwareResult, DisplaySyncResult

    startup_app.state.settings = replace(startup_app.state.settings, startup_run_in_thread=True)
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.saved_networks.save("home", "", first=False)
    entered, release = threading.Event(), threading.Event()

    def ensure() -> DisplayFirmwareResult:
        if phase == "firmware":
            entered.set()
            assert release.wait(5)
        if fail:
            raise RuntimeError("write failed")
        return DisplayFirmwareResult("current")

    def sync(app_id: str | None) -> DisplaySyncResult:
        if phase == "assets":
            entered.set()
            assert release.wait(5)
        return DisplaySyncResult("synced", (), (), None)

    monkeypatch.setattr(adapters.platform, "ensure_display_firmware", ensure)
    monkeypatch.setattr(adapters.platform, "sync_display_assets", sync)
    with TestClient(startup_app) as client:
        try:
            assert entered.wait(3)
            client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=CSRF_HEADERS)
            login_session(client, "hunter2")
            response = client.post(f"/api/v1/system/{operation}", headers=CSRF_HEADERS)
            assert response.status_code == (409 if phase == "firmware" else 200)
            if phase == "firmware":
                assert response.json()["error"]["code"] == "platform_update_in_progress"
            assert getattr(adapters.system, f"{operation}_calls") == (0 if phase == "firmware" else 1)
        finally:
            release.set()
            startup_app.state.startup_thread.join(3)
        assert not startup_app.state.startup_thread.is_alive()
        assert client.post(f"/api/v1/system/{operation}", headers=CSRF_HEADERS).status_code == 200
        assert getattr(adapters.system, f"{operation}_calls") == (1 if phase == "firmware" else 2)


@pytest.mark.parametrize("owner", ["wifi-setup", "display-firmware"])
@pytest.mark.parametrize("operation", ["reboot", "shutdown"])
@pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
def test_recovery_firmware_writes_block_power_and_release_on_every_exit(
    startup_app: FastAPI, monkeypatch: pytest.MonkeyPatch, owner: str, operation: str, outcome: str
) -> None:
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from palmimo_portal.core.display_firmware import restore_preempted_app
    from palmimo_portal.ports import DisplayFirmwareSelection

    install(startup_app, "face")
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.platform.display_firmware_selection = DisplayFirmwareSelection(2, "initial")
    entered, release = threading.Event(), threading.Event()

    def ensure() -> DisplayFirmwareResult:
        entered.set()
        assert release.wait(5)
        if outcome == "error":
            raise RuntimeError("write failed")
        if outcome == "cancel":
            raise asyncio.CancelledError
        return DisplayFirmwareResult("current")

    monkeypatch.setattr(adapters.platform, "ensure_display_firmware", ensure)
    with TestClient(startup_app) as client:
        client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=CSRF_HEADERS)
        adapters.saved_networks.save("home", "", first=False)
        login_session(client, "hunter2")
        adapters.state.write_preempted_app(PreemptedApp("face", owner))

        def restore() -> None:
            try:
                if owner == "wifi-setup":
                    startup_app.state.wifi_setup.apps.restore(hold=False)
                else:
                    restore_preempted_app(startup_app.state.start_deps)
            except asyncio.CancelledError:
                pass

        with ThreadPoolExecutor() as pool:
            work = pool.submit(restore)
            try:
                assert entered.wait(3)
                response = client.post(f"/api/v1/system/{operation}", headers=CSRF_HEADERS)
                assert response.status_code == 409
                assert response.json()["error"]["code"] == "platform_update_in_progress"
                assert getattr(adapters.system, f"{operation}_calls") == 0
            finally:
                release.set()
                work.result(timeout=5)
        assert client.post(f"/api/v1/system/{operation}", headers=CSRF_HEADERS).status_code == 200


@pytest.mark.parametrize("candidate", ["autostart", "preempted"])
def test_camera_only_app_does_not_choose_initial_display_protocol(startup_app: FastAPI, candidate: str) -> None:
    adapters: FakeAdapterBundle = startup_app.state.adapters
    adapters.app_environment.display_firmware_need = "1"
    install(startup_app, "camera", auto=candidate == "autostart", display=False)
    project = startup_app.state.apps_job_context.app_dir("camera")
    manifest = project / "palmimo.toml"
    manifest.write_text(manifest.read_text().replace("devices=[]", 'devices=["camera"]'))
    if candidate == "preempted":
        adapters.state.write_preempted_app(PreemptedApp("camera", "wifi-setup"))
    with TestClient(startup_app):
        assert adapters.platform.desire_display_firmware_calls[0] == (2, "initial")


def test_manual_stop_during_initial_selection_cancels_startup(
    startup_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapters: FakeAdapterBundle = startup_app.state.adapters
    install(startup_app, "auto", auto=True)
    startup_app.state.settings = replace(startup_app.state.settings, startup_run_in_thread=True)
    entered, release = threading.Event(), threading.Event()

    def preempted() -> None:
        if threading.current_thread().name == "palmimo-portal-startup" and not entered.is_set():
            entered.set()
            assert release.wait(5)
        return None

    monkeypatch.setattr(adapters.state, "read_preempted_app", preempted)
    with TestClient(startup_app) as client:
        try:
            assert entered.wait(3)
            client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=CSRF_HEADERS)
            adapters.saved_networks.save("home", "", first=False)
            login_session(client, "hunter2")
            result = client.post("/api/v1/apps/auto/stop", headers=CSRF_HEADERS)
            assert result.status_code == 202
        finally:
            release.set()
        startup_app.state.startup_thread.join(3)
        assert not startup_app.state.startup_thread.is_alive()
        assert not adapters.app_unit.start_calls
