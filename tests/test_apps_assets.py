import contextlib
import io
import threading
import zipfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from palmimo_portal.api.app import create_app
from palmimo_portal.core.apps_job_runner import AppsJobRunner
from palmimo_portal.core.apps_jobs import AppsJobContext, commit_install, prepare_install_git, prepare_install_zip
from palmimo_portal.core.apps_start import AppStartError, start_app
from palmimo_portal.ports import (
    AppAssetsStatus,
    DisplayAssetConversion,
    DisplayAssetMessage,
    DisplayAssetsStatus,
    DisplayBusyError,
    DisplaySyncResult,
    DisplayToolError,
    RunLockTimeoutError,
    StandardAssetStatus,
)
from palmimo_portal.settings import Settings
from palmimo_portal.testing.fakes import FakeAdapterBundle


APP_ID = "zip.face"


def archive(names: tuple[str, ...] = ("welcome",), *, device: bool = True, slot: bool = False) -> bytes:
    text = 'schema=2\nname="face"\ndescription="Face"\ncommand=["run"]\n'
    if device:
        text += 'devices=["motor_display"]\n'
    for name in names:
        text += f'[assets.{name}]\nfile="{name}.json"\ndescription="{name}"\n'
        if slot:
            text += f'[assets.{name}.params.eye]\ndescription="Eye"\n'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as target:
        target.writestr("palmimo.toml", text)
        target.writestr("pyproject.toml", '[project]\nname="face"\nversion="0"\n')
        for name in names:
            target.writestr(f"{name}.json", "{}")
    return buffer.getvalue()


@pytest.fixture
def asset_app(tmp_path: Path) -> FastAPI:
    platform_dir = tmp_path / "platform"
    (platform_dir / "current").mkdir(parents=True)
    (platform_dir / "current" / "install.sh").touch()
    app = create_app(
        Settings(
            allowed_hosts=frozenset({"testserver"}),
            apps_dir=tmp_path / "apps",
            platform_dir=platform_dir,
            uv_cache_dir=tmp_path / "cache",
            apps_run_in_thread=False,
            periodic_enabled=False,
        )
    )
    adapters: FakeAdapterBundle = app.state.adapters
    adapters.app_environment.display_firmware_need = "2"
    app.state.platform_verify_diffs = []
    return app


@pytest.fixture
def env(asset_app: FastAPI) -> tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner]:
    return asset_app.state.apps_job_context, asset_app.state.adapters, asset_app.state.apps_job_runner


@pytest.mark.parametrize("failure", ["conversion", "firmware", "device", "slot", "kind", "replace", "tool-capacity"])
def test_asset_install_failure_keeps_ledger_and_tree_unchanged(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner], failure: str
) -> None:
    ctx, adapters, runner = env
    if failure == "conversion":
        adapters.asset_converter.result = replace(
            adapters.asset_converter.result,
            ok=False,
            errors=(DisplayAssetMessage("bad", "Invalid layer", "layers[0]"),),
        )
    elif failure == "firmware":
        adapters.app_environment.display_firmware_need = "1"
    elif failure == "slot":
        adapters.asset_converter.result = replace(adapters.asset_converter.result, params={})
    elif failure == "kind":
        adapters.asset_converter.result = replace(adapters.asset_converter.result, kind="image", params={"eye": 4})
    elif failure in {"replace", "tool-capacity"}:

        def busy(app_id: str, directory: Path) -> None:
            if failure == "tool-capacity":
                raise DisplayToolError("capacity", short_by=7)
            raise DisplayBusyError()

        adapters.platform.replace_display_assets = busy  # type: ignore[method-assign]
    prepared = prepare_install_zip(ctx, archive(device=failure != "device", slot=failure in {"slot", "kind"}))
    job = runner.start_install(prepared)
    assert job.state == "failed"
    assert (
        job.error_code
        == {
            "conversion": "display_asset_invalid",
            "firmware": "display_assets_require_v2",
            "device": "display_assets_require_v2",
            "slot": "manifest_invalid",
            "kind": "manifest_invalid",
            "replace": "display_busy",
            "tool-capacity": "display_capacity_exceeded",
        }[failure]
    )
    assert APP_ID not in adapters.state.read_apps_state().apps
    assert not ctx.app_dir(APP_ID).exists()
    assert not adapters.platform.replace_display_assets_calls
    if failure == "conversion":
        assert job.error is not None and "welcome" in job.error and "layers[0]" in job.error


@pytest.mark.parametrize(("capacity", "outcome"), [(20480, "done"), (20479, "failed")])
def test_asset_capacity_reserves_rounded_space_for_largest_asset(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner], capacity: int, outcome: str
) -> None:
    ctx, adapters, runner = env
    adapters.asset_converter.result = replace(adapters.asset_converter.result, bytes=4097)
    adapters.platform.display_assets = DisplayAssetsStatus(
        capacity,
        (StandardAssetStatus("happy", 1, "vector", (), True, 999999, "image", ()),),
        {"other.app": AppAssetsStatus(999999, 999999, ("old",))},
        (),
    )
    job = runner.start_install(prepare_install_zip(ctx, archive()))
    assert job.state == outcome
    if outcome == "failed":
        assert job.error_code == "display_capacity_exceeded"
        assert job.error is not None and "1" in job.error
        assert not adapters.platform.replace_display_assets_calls
    else:
        assert adapters.state.read_apps_state().apps[APP_ID].display_firmware == "2"
        assert not (ctx.app_dir(APP_ID) / ".display-assets").exists()


@pytest.mark.parametrize("update", [False, True])
def test_git_assets_preserve_app_owned_display_assets_directory(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner], monkeypatch: pytest.MonkeyPatch, update: bool
) -> None:
    ctx, adapters, runner = env
    url = "https://example.com/repo"

    def clone(url: str, ref: str, ref_kind: str, dest: Path, **kwargs: Any) -> str:
        dest.mkdir(parents=True)
        with zipfile.ZipFile(io.BytesIO(archive())) as zipped:
            zipped.extractall(dest)
        owned = dest / ".display-assets"
        owned.mkdir()
        (owned / "owned.bin").write_bytes(b"app data")
        return "next-commit"

    monkeypatch.setattr(adapters.git, "clone_shallow", clone)
    if update:
        assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
        original = adapters.state.read_apps_state().apps[APP_ID]
        source = replace(original.source, type="git", url=url, ref="main", ref_kind="branch")
        adapters.state.update_apps_state(lambda state: replace(state, apps={APP_ID: replace(original, source=source)}))
        job = runner.start_update(APP_ID)
    else:
        prepared = prepare_install_git(ctx, url=url, ref="main", ref_kind="branch")
        job = runner.start_install(prepared)

    assert job.state == "done", job.error
    [app_id] = adapters.state.read_apps_state().apps
    assert (ctx.app_dir(app_id) / ".display-assets" / "owned.bin").read_bytes() == b"app data"
    assert not adapters.platform.replace_display_assets_calls[-1][1].exists()


@pytest.mark.parametrize("busy", [False, True])
@pytest.mark.parametrize("new_names", [("a", "c"), ()])
def test_asset_update_replaces_whole_set_before_swap(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner], tmp_path: Path, new_names: tuple[str, ...], busy: bool
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive(("a", "b")))).state == "done"
    record = adapters.state.read_apps_state().apps[APP_ID]
    source = replace(record.source, type="git", url="https://example.com/repo", ref="main", ref_kind="branch")
    adapters.state.update_apps_state(lambda state: replace(state, apps={APP_ID: replace(record, source=source)}))

    def clone(url: str, ref: str, ref_kind: str, dest: Path, **kwargs: Any) -> str:
        dest.mkdir(parents=True)
        with zipfile.ZipFile(io.BytesIO(archive(new_names))) as zipped:
            zipped.extractall(dest)
        return "new-commit"

    adapters.git.clone_shallow = clone  # type: ignore[method-assign]
    seen: list[set[str]] = []

    def replace_assets(app_id: str, directory: Path) -> None:
        assert app_id == APP_ID
        seen.append({path.stem for path in directory.glob("*.bin")})
        assert (ctx.app_dir(APP_ID) / "b.json").exists()
        if busy:
            raise DisplayBusyError()

    adapters.platform.replace_display_assets = replace_assets  # type: ignore[method-assign]
    job = runner.start_update(APP_ID)
    assert job.state == ("failed" if busy else "done")
    assert seen == [set(new_names)]
    assert not adapters.platform.uninstall_display_assets_calls
    updated = adapters.state.read_apps_state().apps[APP_ID]
    assert updated.manifest is not None
    assert set(updated.manifest["assets"]) == ({"a", "b"} if busy else set(new_names))
    if busy:
        assert job.error_code == "display_busy"
        assert (ctx.app_dir(APP_ID) / "b.json").exists()
        assert not (ctx.app_dir(APP_ID) / "c.json").exists()
    assert updated.display_firmware == "2"


def test_asset_stage_only_locks_status_and_replace(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner],
) -> None:
    ctx, adapters, _ = env
    events: list[str] = []
    convert = adapters.asset_converter.convert

    def convert_asset(src: Path, dst: Path) -> DisplayAssetConversion:
        with adapters.state.lock_run():
            events.append("convert")
        return convert(src, dst)

    adapters.asset_converter.convert = convert_asset  # type: ignore[method-assign]

    def status() -> DisplayAssetsStatus:
        with pytest.raises(RunLockTimeoutError), adapters.state.lock_run():
            pass
        events.append("status")
        return adapters.platform.display_assets

    adapters.platform.display_assets_status = status  # type: ignore[method-assign]

    def replace_assets(app_id: str, directory: Path) -> None:
        with pytest.raises(RunLockTimeoutError), adapters.state.lock_run():
            pass
        events.append("replace")

    adapters.platform.replace_display_assets = replace_assets  # type: ignore[method-assign]

    def step(name: str) -> None:
        if name == "swap":
            with adapters.state.lock_run():
                events.append("swap")

    prepared = prepare_install_zip(ctx, archive())
    commit_install(ctx, adapters.state.read_apps_state(), prepared, 0, on_step=step)
    assert events == ["convert", "status", "replace", "swap"]


@pytest.mark.parametrize("release", [False, True])
def test_asset_stage_waits_for_run_lock_or_fails_without_swap(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner], monkeypatch: pytest.MonkeyPatch, release: bool
) -> None:
    ctx, adapters, runner = env
    attempted = threading.Event()
    original = adapters.state.lock_run

    @contextlib.contextmanager
    def lock_run(timeout_s: float = 0) -> Iterator[None]:
        if timeout_s:
            assert timeout_s == 300
            attempted.set()
        with original(timeout_s=1 if release else 0.01):
            yield

    monkeypatch.setattr(adapters.state, "lock_run", lock_run)
    prepared = prepare_install_zip(ctx, archive())
    results = []
    with original():
        thread = threading.Thread(target=lambda: results.append(runner.start_install(prepared)))
        thread.start()
        assert attempted.wait(2)
        assert not adapters.platform.replace_display_assets_calls
        if not release:
            thread.join(2)
    thread.join(2)
    assert not thread.is_alive()
    assert results[0].state == ("done" if release else "failed")
    if not release:
        assert results[0].error_code == "display_busy"
        assert not ctx.app_dir(APP_ID).exists()


def test_asset_job_error_survives_state_reload(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner], tmp_path: Path
) -> None:
    from palmimo_portal.adapters.state import JsonFileStateStore

    ctx, adapters, _ = env
    store = JsonFileStateStore(tmp_path / "state")
    ctx = replace(ctx, state=store)
    runner = AppsJobRunner(store, ctx, adapters.app_unit, run_in_thread=False)
    adapters.asset_converter.result = replace(adapters.asset_converter.result, ok=False)
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "failed"
    job = JsonFileStateStore(tmp_path / "state").read_apps_state().last_orphan_job
    assert job is not None and job.error_code == "display_asset_invalid"


@pytest.mark.parametrize("failure", [None, "busy", "lock"])
def test_asset_delete_uninstalls_after_unregister_and_tolerates_failure(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner],
    asset_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    stored_assets = {APP_ID: AppAssetsStatus(4096, 4096, ("welcome",))}
    adapters.platform.display_assets = replace(adapters.platform.display_assets, apps=stored_assets)
    calls = []

    def uninstall(app_id: str) -> None:
        assert app_id not in adapters.state.read_apps_state().apps
        with pytest.raises(RunLockTimeoutError), adapters.state.lock_run():
            pass
        calls.append(app_id)
        if failure == "busy" and len(calls) == 1:
            raise DisplayBusyError()
        del stored_assets[app_id]

    monkeypatch.setattr(adapters.platform, "uninstall_display_assets", uninstall)
    original = adapters.state.lock_run

    @contextlib.contextmanager
    def lock_run(timeout_s: float = 0) -> Iterator[None]:
        if timeout_s == 300:
            raise RunLockTimeoutError()
        with original(timeout_s=timeout_s):
            yield

    if failure == "lock":
        monkeypatch.setattr(adapters.state, "lock_run", lock_run)
    job = runner.start_delete(APP_ID)
    assert job.state == "done"
    assert calls == ([] if failure == "lock" else [APP_ID])
    assert APP_ID not in adapters.state.read_apps_state().apps
    assert not ctx.app_dir(APP_ID).exists()
    if failure is None:
        assert job.error is None
    else:
        assert job.error and APP_ID in job.error
        assert APP_ID in adapters.platform.display_assets_status().apps
        monkeypatch.setattr(adapters.state, "lock_run", original)
        with TestClient(asset_app):
            asset_app.state.periodic_scheduler.tick()
        assert calls == ([APP_ID] if failure == "lock" else [APP_ID, APP_ID])
    assert APP_ID not in adapters.platform.display_assets_status().apps


@pytest.mark.parametrize(
    "has_tool, declared, stored", [(True, False, False), (False, True, False), (True, False, True)]
)
def test_delete_attempts_to_remove_only_known_display_assets_with_a_tool(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner], has_tool: bool, declared: bool, stored: bool
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive(("welcome",) if declared else ()))).state == "done"
    adapters.platform.display_firmware_available = has_tool
    if stored:
        adapters.platform.display_assets = replace(
            adapters.platform.display_assets, apps={APP_ID: AppAssetsStatus(4096, 4096, ("welcome",))}
        )
    job = runner.start_delete(APP_ID)

    assert job.state == "done" and job.error is None
    assert adapters.platform.uninstall_display_assets_calls == ([APP_ID] if stored else [])
    assert not adapters.state.read_display_asset_repairs()


@pytest.mark.parametrize("fail", [False, True])
def test_start_repairs_its_asset_set_before_syncing(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner],
    asset_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    fail: bool,
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    python = ctx.app_dir(APP_ID) / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()
    adapters.state.write_display_asset_repairs({APP_ID})
    calls: list[str] = []

    def repair(app_id: str, directory: Path) -> None:
        calls.append(f"repair {app_id}")
        if fail:
            raise DisplayToolError("asset replacement unavailable")

    def sync(app_id: str | None) -> DisplaySyncResult:
        calls.append(f"sync {app_id}")
        return adapters.platform.display_sync_result

    monkeypatch.setattr(adapters.platform, "replace_display_assets", repair)
    monkeypatch.setattr(adapters.platform, "sync_display_assets", sync)
    if fail:
        with pytest.raises(AppStartError) as error:
            start_app(asset_app.state.start_deps, APP_ID, host="testserver")
        assert error.value.code == "display_sync_failed"
        assert calls == [f"repair {APP_ID}"]
        assert adapters.state.read_display_asset_repairs() == {APP_ID}
        assert adapters.app_unit.start_calls == []
    else:
        start_app(asset_app.state.start_deps, APP_ID, host="testserver")
        assert calls == [f"repair {APP_ID}", f"sync {APP_ID}"]
        assert not adapters.state.read_display_asset_repairs()


@pytest.mark.parametrize("operation", ["install", "update", "delete"])
def test_successful_app_asset_change_clears_only_its_repair(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner], monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    ctx, adapters, runner = env
    if operation != "install":
        assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.state.write_display_asset_repairs({APP_ID, "zip.other"})
    if operation == "update":
        record = adapters.state.read_apps_state().apps[APP_ID]
        source = replace(record.source, type="git", url="https://example.com/repo", ref="main", ref_kind="branch")
        adapters.state.update_apps_state(lambda state: replace(state, apps={APP_ID: replace(record, source=source)}))

        def clone(url: str, ref: str, ref_kind: str, dest: Path, **kwargs: Any) -> str:
            dest.mkdir(parents=True)
            with zipfile.ZipFile(io.BytesIO(archive())) as zipped:
                zipped.extractall(dest)
            return "new-commit"

        monkeypatch.setattr(adapters.git, "clone_shallow", clone)
        job = runner.start_update(APP_ID)
    elif operation == "delete":
        job = runner.start_delete(APP_ID)
    else:
        job = runner.start_install(prepare_install_zip(ctx, archive(())))

    assert job.state == "done"
    assert adapters.state.read_display_asset_repairs() == {"zip.other"}


def test_asset_stage_is_skipped_without_old_or_new_assets(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner],
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive(()))).state == "done"
    assert adapters.platform.display_assets_status_calls == 0
    assert not adapters.platform.replace_display_assets_calls
    assert adapters.state.read_apps_state().apps[APP_ID].display_firmware == "2"


def test_asset_install_preserves_declared_slots_and_converted_content(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner], monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, adapters, runner = env
    adapters.asset_converter.result = replace(adapters.asset_converter.result, params={"eye": 4})
    adapters.asset_converter.content = b"converted asset"
    copied = []

    def replace_assets(app_id: str, directory: Path) -> None:
        copied.append((app_id, (directory / "welcome.bin").read_bytes()))

    monkeypatch.setattr(adapters.platform, "replace_display_assets", replace_assets)
    assert runner.start_install(prepare_install_zip(ctx, archive(slot=True))).state == "done"
    record = adapters.state.read_apps_state().apps[APP_ID]
    assert record.manifest is not None
    assert record.manifest["assets"]["welcome"]["params"] == {"eye": {"description": "Eye"}}
    assert copied == [(APP_ID, b"converted asset")]
    assert adapters.platform.display_firmware_calls == 0
    assert not adapters.platform.sync_display_assets_calls


@pytest.mark.parametrize("replacement", ["symlink", "fifo"])
def test_asset_sources_changed_by_sync_are_rejected_before_conversion(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement: str,
) -> None:
    import os

    from palmimo_portal.ports import UnitStatus

    ctx, adapters, runner = env
    prepared = prepare_install_zip(ctx, archive())
    original = adapters.sync_unit.wait

    def wait(instance: str, timeout_s: float) -> UnitStatus:
        status = original(instance, timeout_s)
        source = prepared.project_dir / "welcome.json"
        source.unlink()
        if replacement == "symlink":
            target = tmp_path / "outside.json"
            target.write_text("{}")
            source.symlink_to(target)
        else:
            os.mkfifo(source)
        return status

    monkeypatch.setattr(adapters.sync_unit, "wait", wait)
    job = runner.start_install(prepared)
    assert job.state == "failed" and job.error_code == "manifest_invalid"
    assert not adapters.asset_converter.convert_calls
    assert not adapters.platform.replace_display_assets_calls
    assert APP_ID not in adapters.state.read_apps_state().apps


@pytest.mark.parametrize("old_names", [("old",), ()])
@pytest.mark.parametrize("failure", ["old-rename", "new-rename", "lock", "rollback"])
def test_failed_update_restores_old_asset_set(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner],
    asset_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    old_names: tuple[str, ...],
    failure: str,
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive(old_names))).state == "done"
    record = adapters.state.read_apps_state().apps[APP_ID]
    source = replace(record.source, type="git", url="https://example.com/repo", ref="main", ref_kind="branch")
    adapters.state.update_apps_state(lambda state: replace(state, apps={APP_ID: replace(record, source=source)}))
    if old_names:
        (ctx.app_dir(APP_ID) / "old.json").write_text('{"old":true}')

    def clone(url: str, ref: str, ref_kind: str, dest: Path, **kwargs: Any) -> str:
        dest.mkdir(parents=True)
        with zipfile.ZipFile(io.BytesIO(archive(("new",)))) as zipped:
            zipped.extractall(dest)
        return "new-commit"

    monkeypatch.setattr(adapters.git, "clone_shallow", clone)
    sets = []

    def replace_assets(app_id: str, directory: Path) -> None:
        sets.append({path.stem for path in directory.glob("*.bin")})
        if len(sets) == 2 and failure == "rollback":
            raise DisplayToolError("restore failed")

    monkeypatch.setattr(adapters.platform, "replace_display_assets", replace_assets)
    rename = Path.rename

    def fail_rename(path: Path, target: Path) -> Path:
        if path == ctx.app_dir(APP_ID) and failure in {"old-rename", "rollback"}:
            raise OSError("swap failed")
        if path.parent == ctx.staging_dir and failure == "new-rename":
            raise OSError("swap failed")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", fail_rename)
    status = adapters.app_unit.status

    def occupied_at_swap(name: str) -> Any:
        if failure == "lock" and sets:
            from palmimo_portal.ports import UnitStatus

            return UnitStatus("active", "running", "success", 0)
        return status(name)

    monkeypatch.setattr(adapters.app_unit, "status", occupied_at_swap)
    conversions_before = len(adapters.asset_converter.convert_calls)
    job = runner.start_update(APP_ID)
    assert job.state == "failed"
    if failure != "lock":
        assert job.error is not None and "swap failed" in job.error
    assert sets == [{"new"}, set(old_names)]
    assert adapters.state.read_apps_state().apps[APP_ID].manifest == record.manifest
    assert (ctx.app_dir(APP_ID) / "palmimo.toml").exists()
    if old_names:
        assert (ctx.app_dir(APP_ID) / "old.json").read_text() == '{"old":true}'
        assert any(src.name == "old.json" for src, _ in adapters.asset_converter.convert_calls[conversions_before:])
    sync = asset_app.state.display_sync
    with TestClient(asset_app) as client:
        assert client.get("/api/v1/system/status").json()["display_sync"]["pending"] == (failure == "rollback")
        if failure == "rollback":
            with adapters.state.lock_run():
                assert sync.sync_locked().result == "synced"
            assert client.get("/api/v1/system/status").json()["display_sync"]["pending"]
            assert sets == [{"new"}, set(old_names)]
            sync.retry_pending()
            assert sets == [{"new"}, set(old_names), set(old_names)]
            assert not client.get("/api/v1/system/status").json()["display_sync"]["pending"]


@pytest.mark.parametrize("phase", ["swap", "register"])
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_failed_install_removes_assets_from_replacement_capacity(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner],
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    cleanup_fails: bool,
) -> None:
    from palmimo_portal.core.display_assets import replacement_capacity

    ctx, adapters, runner = env
    adapters.platform.display_assets = DisplayAssetsStatus(
        16384, (StandardAssetStatus("happy", 4096, "vector", (), False, 4096, "vector", ()),), {}, ()
    )
    adapters.asset_converter.result = replace(adapters.asset_converter.result, bytes=4096)
    registered = []

    def replace_assets(app_id: str, directory: Path) -> None:
        registered.append(app_id)
        adapters.platform.display_assets = replace(
            adapters.platform.display_assets, apps={app_id: AppAssetsStatus(4096, 4096, ("welcome",))}
        )

    def uninstall(app_id: str) -> None:
        if cleanup_fails:
            raise DisplayToolError("cleanup failed")
        adapters.platform.display_assets = replace(adapters.platform.display_assets, apps={})

    monkeypatch.setattr(adapters.platform, "replace_display_assets", replace_assets)
    monkeypatch.setattr(adapters.platform, "uninstall_display_assets", uninstall)
    rename = Path.rename

    def fail_swap(path: Path, target: Path) -> Path:
        if phase == "swap" and target == ctx.app_dir(APP_ID):
            raise OSError("swap failed")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", fail_swap)
    update = adapters.state.update_apps_state

    def fail_registration(change: Any) -> Any:
        candidate = change(adapters.state.read_apps_state())
        if phase == "register" and APP_ID in candidate.apps:
            raise OSError("registration failed")
        return update(change)

    monkeypatch.setattr(adapters.state, "update_apps_state", fail_registration)
    job = runner.start_install(prepare_install_zip(ctx, archive()))
    assert job.state == "failed"
    assert registered == [APP_ID]
    assert APP_ID not in adapters.state.read_apps_state().apps
    assert (APP_ID in adapters.platform.display_assets.apps) == cleanup_fails
    capacity = replacement_capacity(adapters.platform.display_assets, "happy", 8192)
    assert capacity.ok == (not cleanup_fails)
    assert capacity.apps_no_longer_fit == ((APP_ID,) if cleanup_fails else ())
