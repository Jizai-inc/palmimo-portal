import contextlib
import io
import shutil
import threading
import zipfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from palmimo_portal.adapters.secrets import JsonSecretsStore
from palmimo_portal.api.app import create_app
from palmimo_portal.core.apps_job_runner import AppsJobRunner
from palmimo_portal.core.apps_jobs import AppsJobContext, commit_install, prepare_install_git, prepare_install_zip
from palmimo_portal.core.apps_reset import reset_platform
from palmimo_portal.ports import (
    AppAssetsStatus,
    AppJob,
    AppsLockTimeoutError,
    AppsState,
    DisplayAssetConversion,
    DisplayAssetMessage,
    DisplayAssetsStatus,
    DisplayBusyError,
    DisplayToolError,
    RunLockTimeoutError,
    StandardAssetStatus,
)
from palmimo_portal.settings import Settings
from palmimo_portal.testing.fakes import FakeAdapterBundle


APP_ID = "zip.face"
AssetEnv = tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner]


def archive(
    names: tuple[str, ...] = ("welcome",),
    *,
    device: bool = True,
    slot: bool = False,
    env: str | None = None,
    asset_prefix: str = "",
) -> bytes:
    text = 'schema=2\nname="face"\ndescription="Face"\ncommand=["run"]\n'
    if device:
        text += 'devices=["motor_display"]\n'
    if env is not None:
        text += f'[env.{env}]\ndescription="Token"\n'
    for name in names:
        text += f'[assets.{name}]\nfile="{asset_prefix}{name}.json"\ndescription="{name}"\n'
        if slot:
            text += f'[assets.{name}.params.eye]\ndescription="Eye"\n'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as target:
        target.writestr("palmimo.toml", text)
        target.writestr("pyproject.toml", '[project]\nname="face"\nversion="0"\n')
        for name in names:
            target.writestr(f"{asset_prefix}{name}.json", "{}")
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
            startup_run_in_thread=False,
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


@pytest.mark.parametrize("failure", ["conversion", "firmware", "device", "slot", "kind"])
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
def test_asset_update_replaces_whole_set_after_registration(
    asset_app: FastAPI,
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner],
    new_names: tuple[str, ...],
    busy: bool,
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive(("a", "b"), env="OLD_TOKEN"))).state == "done"
    adapters.secrets.set_secret("API_TOKEN", "value")
    adapters.secrets.write_bindings(APP_ID, {"OLD_TOKEN": "API_TOKEN"})
    record = adapters.state.read_apps_state().apps[APP_ID]
    source = replace(record.source, type="git", url="https://example.com/repo", ref="main", ref_kind="branch")
    adapters.state.update_apps_state(lambda state: replace(state, apps={APP_ID: replace(record, source=source)}))

    def clone(url: str, ref: str, ref_kind: str, dest: Path, **kwargs: Any) -> str:
        dest.mkdir(parents=True)
        with zipfile.ZipFile(io.BytesIO(archive(new_names, env="NEW_TOKEN"))) as zipped:
            zipped.extractall(dest)
        return "new-commit"

    adapters.git.clone_shallow = clone  # type: ignore[method-assign]
    seen: list[set[str]] = []
    original = adapters.platform.replace_display_assets

    def replace_assets(app_id: str, directory: Path) -> str:
        assert app_id == APP_ID
        seen.append({path.stem for path in directory.glob("*.bin")})
        assert not (ctx.app_dir(APP_ID) / "b.json").exists()
        current = adapters.state.read_apps_state().apps[APP_ID]
        assert current.source.commit == "new-commit" and current.display_assets_digest is None
        adapters.secrets.write_bindings(APP_ID, {"NEW_TOKEN": "API_TOKEN"})
        if busy and len(seen) == 1:
            raise DisplayBusyError()
        return original(app_id, directory)

    adapters.platform.replace_display_assets = replace_assets  # type: ignore[method-assign]
    job = runner.start_update(APP_ID)
    assert job.state == "done"
    assert job.dropped_bindings == ("OLD_TOKEN",)
    assert adapters.secrets.read_bindings(APP_ID) == {"NEW_TOKEN": "API_TOKEN"}
    assert seen == [set(new_names)]
    assert not adapters.platform.uninstall_display_assets_calls
    updated = adapters.state.read_apps_state().apps[APP_ID]
    assert updated.manifest is not None
    assert set(updated.manifest["assets"]) == set(new_names)
    assert updated.display_firmware == "2"
    if busy:
        assert job.error == "Face assets have not been installed yet"
        assert adapters.platform.display_assets.apps[APP_ID].names == ("a", "b")
        (ctx.app_dir(APP_ID) / "palmimo.toml").write_text("mutable manifest")
        asset_app.state.display_reconcile.tick(ctx)
    else:
        assert job.error is None
    stored = adapters.platform.display_assets.apps.get(APP_ID)
    assert (stored.names if stored else ()) == new_names
    assert adapters.state.read_apps_state().apps[APP_ID].display_assets_digest == (stored.digest if stored else None)


def test_asset_stage_only_locks_status_and_replace(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner],
) -> None:
    ctx, adapters, _ = env
    events: list[str] = []
    convert = adapters.asset_converter.convert

    def convert_asset(src: Path, dst: Path, *, max_output_bytes: int | None = None) -> DisplayAssetConversion:
        with adapters.state.lock_run():
            events.append("convert")
        return convert(src, dst, max_output_bytes=max_output_bytes)

    adapters.asset_converter.convert = convert_asset  # type: ignore[method-assign]

    def status() -> DisplayAssetsStatus:
        with pytest.raises(RunLockTimeoutError), adapters.state.lock_run():
            pass
        events.append("status")
        return adapters.platform.display_assets

    adapters.platform.display_assets_status = status  # type: ignore[method-assign]

    def replace_assets(app_id: str, directory: Path) -> str:
        with pytest.raises(RunLockTimeoutError), adapters.state.lock_run():
            pass
        events.append("replace")
        return "received-digest"

    adapters.platform.replace_display_assets = replace_assets  # type: ignore[method-assign]

    def step(name: str) -> None:
        if name == "swap":
            with adapters.state.lock_run():
                events.append("swap")

    prepared = prepare_install_zip(ctx, archive())
    commit_install(ctx, adapters.state.read_apps_state(), prepared, 0, on_step=step)
    assert events == ["convert", "status", "swap", "replace"]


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


def test_asset_stage_is_skipped_without_old_or_new_assets(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner],
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive(()))).state == "done"
    assert not adapters.asset_converter.convert_calls
    assert not adapters.platform.replace_display_assets_calls
    assert adapters.state.read_apps_state().apps[APP_ID].display_firmware == "2"


def test_asset_install_preserves_declared_slots_and_converted_content(
    env: tuple[AppsJobContext, FakeAdapterBundle, AppsJobRunner], monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, adapters, runner = env
    adapters.asset_converter.result = replace(adapters.asset_converter.result, params={"eye": 4})
    adapters.asset_converter.content = b"converted asset"
    copied = []

    def replace_assets(app_id: str, directory: Path) -> str:
        copied.append((app_id, (directory / "welcome.bin").read_bytes()))
        return "received-digest"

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


def test_reconcile_converts_the_original_when_the_asset_directory_changes(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive(asset_prefix="faces/"))).state == "done"
    adapters.platform.display_assets.apps.clear()
    project = ctx.app_dir(APP_ID)
    faces = project / "faces"
    observed = []
    original = adapters.asset_converter.convert

    def convert(path: Path, target: Path) -> DisplayAssetConversion:
        faces.rename(project / "old-faces")
        faces.mkdir()
        (faces / "welcome.json").write_bytes(b'{"replacement": true}')
        observed.append(path.read_bytes())
        return original(path, target)

    monkeypatch.setattr(adapters.asset_converter, "convert", convert)
    asset_app.state.display_reconcile.reconcile(ctx, {APP_ID})

    assert observed == [b"{}"]


@pytest.mark.parametrize(
    "declared, installed, stored, digest, replaced, removed",
    [
        (True, True, "same", "same", False, False),
        (True, True, "old", "new", True, False),
        (True, True, "same", None, True, False),
        (True, True, None, "same", True, False),
        (True, True, "invalid", "same", True, False),
        (False, True, "old", "old", False, True),
        (False, True, "invalid", "old", False, True),
        (False, False, "invalid", None, False, True),
        (False, False, None, None, False, False),
        (False, True, None, None, False, False),
    ],
)
def test_reconcile_converges_to_ledger(
    asset_app: FastAPI,
    env: AssetEnv,
    declared: bool,
    installed: bool,
    stored: str | None,
    digest: str | None,
    replaced: bool,
    removed: bool,
) -> None:
    ctx, adapters, runner = env
    if installed:
        assert runner.start_install(prepare_install_zip(ctx, archive(("welcome",) if declared else ()))).state == "done"
        adapters.state.update_apps_state(
            lambda state: replace(state, apps={APP_ID: replace(state.apps[APP_ID], display_assets_digest=digest)})
        )
    entries = {}
    if stored:
        entries[APP_ID] = AppAssetsStatus(4096, 4096, ("welcome",), stored, stored == "invalid")
    adapters.platform.display_assets = replace(adapters.platform.display_assets, apps=entries)
    adapters.platform.replace_display_assets_calls.clear()
    asset_app.state.display_reconcile.reconcile(ctx, {APP_ID})
    assert bool(adapters.platform.replace_display_assets_calls) is replaced
    assert bool(adapters.platform.uninstall_display_assets_calls) is removed
    assert asset_app.state.display_reconcile.state_of(APP_ID).state == ("verified" if installed else "pending")
    if installed:
        entry = adapters.platform.display_assets.apps.get(APP_ID)
        assert adapters.state.read_apps_state().apps[APP_ID].display_assets_digest == (entry.digest if entry else None)
    assert adapters.state.read_display_sync() is None


@pytest.mark.parametrize("ledger_problem", ["apps_state_corrupt", "apps_state_legacy"])
def test_reconcile_leaves_store_alone_with_untrusted_ledger(
    asset_app: FastAPI, env: AssetEnv, ledger_problem: str
) -> None:
    ctx, adapters, _ = env
    setattr(adapters.state, ledger_problem, True)
    adapters.platform.display_assets.apps[APP_ID] = AppAssetsStatus(0, 0, (), invalid=True)
    reconciler = asset_app.state.display_reconcile
    reconciler.reconcile(ctx)
    assert not adapters.platform.uninstall_display_assets_calls
    assert not adapters.platform.display_assets_status_calls
    assert not reconciler.failures()


@pytest.mark.parametrize("deterministic", [True, False])
def test_reconcile_retries_only_changed_deterministic_failures(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch, deterministic: bool
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.platform.display_assets.apps.pop(APP_ID)
    reconciler = asset_app.state.display_reconcile
    attempts = 0
    original = adapters.asset_converter.convert

    def convert(source: Path, target: Path) -> DisplayAssetConversion:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if not deterministic:
                raise DisplayBusyError()
            return replace(adapters.asset_converter.result, ok=False)
        return original(source, target)

    monkeypatch.setattr(adapters.asset_converter, "convert", convert)
    reconciler.reconcile(ctx, {APP_ID})
    assert reconciler.state_of(APP_ID).state == ("unfixable" if deterministic else "pending")
    reconciler.reconcile(ctx, {APP_ID})
    assert attempts == (1 if deterministic else 2)
    adapters.platform.display_assets.apps[APP_ID] = AppAssetsStatus(4096, 4096, ("welcome",), "external")
    reconciler.reconcile(ctx, {APP_ID})
    assert reconciler.state_of(APP_ID).state == "verified"


def test_reconcile_continues_after_invalid_orphan_cannot_be_removed(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.platform.display_assets.apps.update(
        {"bad name": AppAssetsStatus(0, 0, (), invalid=True), APP_ID: AppAssetsStatus(0, 0, (), invalid=True)}
    )

    def uninstall(app_id: str) -> None:
        assert app_id == "bad name"
        raise DisplayToolError("cannot remove directory")

    monkeypatch.setattr(adapters.platform, "uninstall_display_assets", uninstall)
    reconciler = asset_app.state.display_reconcile
    reconciler.reconcile(ctx)
    assert reconciler.state_of(APP_ID).state == "verified"
    assert not reconciler.failures()


@pytest.mark.parametrize("failure", ["replace", "persist", "tool-capacity"])
def test_install_checkpoints_before_replace_and_reconciles_warning(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    ctx, adapters, runner = env
    original_replace = adapters.platform.replace_display_assets
    original_write = adapters.state.write_apps_state
    pending = True

    def save(app_id: str, directory: Path) -> str:
        assert (ctx.app_dir(app_id) / "welcome.json").is_file()
        assert adapters.state.read_apps_state().apps[app_id].display_assets_digest is None
        if pending and failure == "replace":
            raise DisplayBusyError()
        if pending and failure == "tool-capacity":
            raise DisplayToolError("out of room", short_by=4096)
        return original_replace(app_id, directory)

    def write(state: AppsState) -> None:
        record = state.apps.get(APP_ID)
        if pending and failure == "persist" and record is not None and record.display_assets_digest is not None:
            raise OSError("cannot persist digest")
        original_write(state)

    monkeypatch.setattr(adapters.platform, "replace_display_assets", save)
    monkeypatch.setattr(adapters.state, "write_apps_state", write)
    job = runner.start_install(prepare_install_zip(ctx, archive()))
    assert job.state == "done"
    assert job.error == "Face assets have not been installed yet"
    assert adapters.state.read_apps_state().apps[APP_ID].last_job == job
    reconciler = asset_app.state.display_reconcile
    assert reconciler.state_of(APP_ID).state == "pending"
    pending = False
    reconciler.tick(ctx)
    assert reconciler.state_of(APP_ID).state == "verified"
    assert adapters.state.read_apps_state().apps[APP_ID].display_assets_digest == (
        adapters.platform.display_assets.apps[APP_ID].digest
    )


@pytest.mark.parametrize("contended", [False, True])
def test_startup_reconciles_autostart_before_launch_and_defers_other_apps(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch, contended: bool
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    assert runner.start_install(prepare_install_zip(ctx, archive()), requested_name="other").state == "done"
    other = "zip.other"
    for app_id in (APP_ID, other):
        python = ctx.app_dir(app_id) / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True, exist_ok=True)
        python.touch()
    adapters.state.update_apps_state(
        lambda state: replace(state, apps={**state.apps, APP_ID: replace(state.apps[APP_ID], autostart=True)})
    )
    adapters.platform.display_assets.apps.clear()
    launched = []

    def start(app_id: str, **kwargs: Any) -> AppJob:
        assert asset_app.state.display_reconcile.state_of(app_id).state == "verified"
        assert app_id == APP_ID
        assert APP_ID in adapters.platform.display_assets.apps
        assert other not in adapters.platform.display_assets.apps
        launched.append(app_id)
        job = adapters.state.read_apps_state().apps[app_id].last_job
        assert job is not None
        return job

    lock_apps = adapters.state.lock_apps
    blocked = False

    @contextlib.contextmanager
    def contend_once() -> Iterator[None]:
        nonlocal blocked
        if contended and not blocked and asset_app.state.display_reconcile.running:
            blocked = True
            raise AppsLockTimeoutError()
        with lock_apps():
            yield

    monkeypatch.setattr(adapters.state, "lock_apps", contend_once)
    monkeypatch.setattr(asset_app.state.start_job_runner, "start", start)
    with TestClient(asset_app):
        assert launched == [APP_ID]
        asset_app.state.periodic_scheduler.tick()
    assert other in adapters.platform.display_assets.apps
    assert blocked is contended


def test_job_request_during_conversion_supersedes_in_flight_result(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from palmimo_portal.core.apps_jobs import _reserve_display_reconcile

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.platform.display_assets.apps.clear()
    reconciler = asset_app.state.display_reconcile
    original = adapters.asset_converter.convert

    def convert(source: Path, directory: Path) -> DisplayAssetConversion:
        _reserve_display_reconcile(ctx, APP_ID)
        return original(source, directory)

    with monkeypatch.context() as patch:
        patch.setattr(adapters.asset_converter, "convert", convert)
        reconciler.reconcile(ctx, {APP_ID})
    assert APP_ID not in adapters.platform.display_assets.apps
    assert reconciler.state_of(APP_ID).state == "pending"
    reconciler.tick(ctx)
    assert reconciler.state_of(APP_ID).state == "verified"


@pytest.mark.parametrize("unavailable", ["platform", "tool"])
def test_tick_checks_all_apps_after_display_becomes_available(
    asset_app: FastAPI, env: AssetEnv, unavailable: str
) -> None:
    ctx, adapters, _ = env
    adapters.platform.display_assets.apps["zip.stale"] = AppAssetsStatus(4096, 4096, ("wave",), "old")
    reconciler = asset_app.state.display_reconcile
    if unavailable == "platform":
        asset_app.state.platform_verify_diffs = None
    else:
        adapters.platform.display_firmware_available = False
    reconciler.tick(ctx)
    assert not adapters.platform.display_assets_status_calls
    assert not adapters.platform.uninstall_display_assets_calls
    asset_app.state.platform_verify_diffs = []
    adapters.platform.display_firmware_available = True
    reconciler.tick(ctx)
    assert adapters.platform.uninstall_display_assets_calls == ["zip.stale"]


def test_tick_processes_next_app_when_only_one_app_commit_is_contended(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, adapters, _ = env
    ids = {APP_ID, "zip.other"}
    for app_id in ids:
        adapters.platform.display_assets.apps[app_id] = AppAssetsStatus(0, 0, (), invalid=True)
    reconciler = asset_app.state.display_reconcile
    reconciler.request(ids)
    original = adapters.state.lock_run
    attempts = 0

    @contextlib.contextmanager
    def lock_run(timeout_s: float = 0) -> Iterator[None]:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise RunLockTimeoutError()
        with original(timeout_s=timeout_s):
            yield

    monkeypatch.setattr(adapters.state, "lock_run", lock_run)
    reconciler.tick(ctx)
    assert not adapters.platform.uninstall_display_assets_calls
    reconciler.tick(ctx)
    assert adapters.platform.uninstall_display_assets_calls == ["zip.other"]
    adapters.clock.monotonic_value = 5
    reconciler.tick(ctx)
    assert adapters.platform.uninstall_display_assets_calls == ["zip.other", APP_ID]


@pytest.mark.parametrize("failure", ["broken", "missing", "capacity"])
def test_reconcile_classifies_deterministic_failure(asset_app: FastAPI, env: AssetEnv, failure: str) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.platform.display_assets.apps.clear()
    if failure == "broken":
        adapters.state.update_apps_state(
            lambda state: replace(state, apps={APP_ID: replace(state.apps[APP_ID], broken_reason="venv_missing")})
        )
    elif failure == "missing":
        (ctx.app_dir(APP_ID) / "welcome.json").unlink()
    else:
        adapters.asset_converter.result = replace(adapters.asset_converter.result, bytes=4096)
        adapters.platform.display_assets = replace(adapters.platform.display_assets, capacity=0)
    reconciler = asset_app.state.display_reconcile
    reconciler.reconcile(ctx, {APP_ID})
    state = reconciler.state_of(APP_ID)
    assert state.state == "unfixable"
    assert state.kind == ("capacity" if failure == "capacity" else "missing")
    assert state.reason
    assert reconciler.failures() == {APP_ID: state}
    assert len(adapters.platform.replace_display_assets_calls) == 1


@pytest.mark.parametrize("registered", [False, True])
def test_startup_recovers_tree_of_interrupted_update(asset_app: FastAPI, env: AssetEnv, registered: bool) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    live = ctx.app_dir(APP_ID)
    python = live / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()
    (live / "welcome.json").write_text("old for ledger")
    job = AppJob(ctx.new_id(), "update", "running", "register", None, 1.0, None)
    old_tree = ctx.trash_dir / job.id
    old_tree.parent.mkdir(parents=True)
    live.rename(old_tree)
    live.mkdir()
    (live / "welcome.json").write_text("new for ledger")
    (live / "palmimo.toml").write_text((old_tree / "palmimo.toml").read_text())
    python.parent.mkdir(parents=True)
    python.touch()
    record = adapters.state.read_apps_state().apps[APP_ID]
    if registered:
        record = replace(record, display_assets_digest=None, last_job=replace(job, state="done"))
    adapters.state.write_apps_state(AppsState(apps={APP_ID: record}, current_job=job, current_job_app=APP_ID))

    with TestClient(asset_app):
        assert (live / "welcome.json").read_text() == ("new for ledger" if registered else "old for ledger")
        assert not old_tree.exists()
        asset_app.state.periodic_scheduler.tick()
    saved = adapters.state.read_apps_state().apps[APP_ID]
    assert saved.display_assets_digest == adapters.platform.display_assets.apps[APP_ID].digest
    assert len(adapters.platform.replace_display_assets_calls) == (2 if registered else 1)


@pytest.mark.parametrize("store", ["fake", "json"])
def test_startup_drops_bindings_removed_by_a_registered_interrupted_update(
    asset_app: FastAPI, env: AssetEnv, tmp_path: Path, store: str
) -> None:
    ctx, adapters, runner = env
    if store == "json":
        ctx.secrets = JsonSecretsStore(tmp_path / "secrets")
    assert runner.start_install(prepare_install_zip(ctx, archive(env="KEPT_TOKEN"))).state == "done"
    ctx.secrets.set_secret("TOKEN", "stored value")
    ctx.secrets.write_bindings(APP_ID, {"KEPT_TOKEN": "TOKEN", "OLD_TOKEN": "TOKEN"})

    ledger = adapters.state.read_apps_state()
    job = AppJob(ctx.new_id(), "update", "running", "register", None, 1.0, None)
    record = replace(ledger.apps[APP_ID], last_job=replace(job, state="done", dropped_bindings=("OLD_TOKEN",)))
    adapters.state.write_apps_state(replace(ledger, apps={APP_ID: record}, current_job=job, current_job_app=APP_ID))
    manifest_path = ctx.app_dir(APP_ID) / "palmimo.toml"
    with manifest_path.open("a") as manifest:
        manifest.write('[env.OLD_TOKEN]\ndescription="Reintroduced in the working tree"\n')

    for _ in range(2):
        with TestClient(asset_app):
            assert ctx.secrets.read_bindings(APP_ID) == {"KEPT_TOKEN": "TOKEN"}


def test_status_failure_is_pending_without_forgetting_deterministic_failure(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.platform.display_assets.apps.clear()
    adapters.asset_converter.result = replace(adapters.asset_converter.result, ok=False)
    reconciler = asset_app.state.display_reconcile
    reconciler.reconcile(ctx, {APP_ID})
    assert reconciler.state_of(APP_ID).state == "unfixable"
    original = adapters.platform.display_assets_status

    def failed_status() -> DisplayAssetsStatus:
        raise DisplayBusyError()

    monkeypatch.setattr(adapters.platform, "display_assets_status", failed_status)
    reconciler.reconcile(ctx, {APP_ID})
    assert reconciler.state_of(APP_ID).state == "pending"
    assert not reconciler.failures()
    monkeypatch.setattr(adapters.platform, "display_assets_status", original)
    reconciler.reconcile(ctx, {APP_ID})
    assert reconciler.state_of(APP_ID).state == "unfixable"
    assert len(adapters.asset_converter.convert_calls) == 2


def test_reset_schedules_orphan_asset_cleanup(asset_app: FastAPI, env: AssetEnv) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    assert runner.start_install(prepare_install_zip(ctx, archive()), requested_name="other").state == "done"

    with adapters.state.lock_apps(), adapters.state.lock_run():
        reset_platform(adapters.state, ctx, adapters.app_unit, adapters.run_dir, adapters.secrets)
    assert set(adapters.platform.display_assets.apps) == {APP_ID, "zip.other"}
    assert not adapters.state.read_apps_state().apps
    reconciler = asset_app.state.display_reconcile
    reconciler.tick(ctx)
    assert len(adapters.platform.display_assets.apps) == 1
    reconciler.tick(ctx)
    assert not adapters.platform.display_assets.apps
    assert adapters.state.read_display_sync() is None


@pytest.mark.parametrize("outcome", ["pending", "transient", "unfixable"])
def test_start_refuses_unverified_assets_before_display_release(
    asset_app: FastAPI, env: AssetEnv, outcome: str
) -> None:
    from palmimo_portal.core.apps_start_job import StartJobRunner
    from tests.conftest import CSRF_HEADERS, login_session

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    python = ctx.app_dir(APP_ID) / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()
    reconciler = asset_app.state.display_reconcile
    released: list[list[str]] = []
    asset_app.state.start_deps = replace(asset_app.state.start_deps, before_start=released.append)
    asset_app.state.start_job_runner = StartJobRunner(asset_app.state.start_deps, run_in_thread=False)

    with TestClient(asset_app) as client:
        client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=CSRF_HEADERS)
        adapters.saved_networks.save("home", "", first=False)
        login_session(client, "hunter2")
        asset_app.state.periodic_scheduler.tick()
        adapters.platform.display_assets.apps.clear()
        if outcome == "unfixable":
            adapters.asset_converter.result = replace(adapters.asset_converter.result, ok=False)
            reconciler.reconcile(ctx, {APP_ID})
        elif outcome == "transient":
            adapters.asset_converter.error = DisplayBusyError()
            reconciler.reconcile(ctx, {APP_ID})
        else:
            adapters.asset_converter.error = OSError("temporarily unreadable")
            reconciler.reconcile(ctx, {APP_ID})
        status_count = adapters.platform.display_assets_status_calls
        desires = list(adapters.platform.desire_display_firmware_calls)
        reset_firmware_calls = adapters.platform.display_firmware_calls
        path = f"/api/v1/apps/{APP_ID}"
        response = client.post(f"{path}/start", headers=CSRF_HEADERS)
        assert response.status_code == 409
        code = "display_assets_unavailable" if outcome == "unfixable" else "display_assets_pending"
        assert response.json()["error"]["code"] == code
        if outcome == "unfixable":
            assert response.json()["error"]["params"]["kind"] == "conversion"
            assert response.json()["error"]["params"]["reason"]
        detail = client.get(path).json()["display_assets"]
        summary = client.get("/api/v1/apps").json()["apps"][0]["display_assets"]
        assert summary == detail
        assert detail["state"] == ("unfixable" if outcome == "unfixable" else "pending")
        if outcome == "unfixable":
            assert detail["kind"] == response.json()["error"]["params"]["kind"]
            assert detail["reason"] == response.json()["error"]["params"]["reason"]
        diagnostics = client.get(f"{path}/diagnostics")
        assert f"code={code}" in diagnostics.text
        if outcome == "unfixable":
            assert "kind=conversion" in diagnostics.text
        assert adapters.platform.display_assets_status_calls == status_count
        assert adapters.platform.desire_display_firmware_calls == desires
        assert adapters.platform.display_firmware_calls == reset_firmware_calls
        assert released == []
        assert not adapters.app_unit.start_calls
        if outcome != "unfixable":
            adapters.asset_converter.error = None
            reconciler.tick(ctx)
            assert reconciler.state_of(APP_ID).state == "verified"


@pytest.mark.parametrize("unfixable", [False, True])
@pytest.mark.parametrize("display_busy", [False, True])
def test_restore_with_unverified_assets_retains_preemption_through_launch(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch, unfixable: bool, display_busy: bool
) -> None:
    from palmimo_portal.core.display_firmware import restore_preempted_app
    from palmimo_portal.ports import DisplayFirmwareResult, PreemptedApp

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    python = ctx.app_dir(APP_ID) / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()
    reconciler = asset_app.state.display_reconcile
    adapters.platform.display_assets.apps.clear()
    if unfixable:
        adapters.asset_converter.result = replace(adapters.asset_converter.result, ok=False)
        reconciler.reconcile(ctx, {APP_ID})
    else:
        reconciler.request({APP_ID})
    if display_busy:
        adapters.platform.display_firmware_result = DisplayFirmwareResult("busy")
    preemption = PreemptedApp(APP_ID, "display-firmware")
    adapters.state.write_preempted_app(preemption)
    start = adapters.app_unit.start

    def launch(app_id: str) -> None:
        assert adapters.state.read_preempted_app() == preemption
        start(app_id)

    monkeypatch.setattr(adapters.app_unit, "start", launch)
    assert restore_preempted_app(asset_app.state.start_deps)
    assert adapters.app_unit.start_calls == ([] if display_busy else [APP_ID])
    assert adapters.state.read_preempted_app() == (preemption if display_busy else None)


@pytest.mark.parametrize("availability", ["ready", "tool_missing", "platform_unready"])
def test_system_status_hides_reconcile_app_identity_without_full_session(
    asset_app: FastAPI, env: AssetEnv, availability: str
) -> None:
    from tests.conftest import CSRF_HEADERS, login_session

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    with TestClient(asset_app) as client:
        client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=CSRF_HEADERS)
        adapters.saved_networks.save("home", "", first=False)
        adapters.platform.display_assets.apps.clear()
        adapters.asset_converter.result = replace(adapters.asset_converter.result, ok=False)
        asset_app.state.display_reconcile.reconcile(ctx, {APP_ID})
        if availability == "tool_missing":
            adapters.platform.display_firmware_available = False
        elif availability == "platform_unready":
            asset_app.state.platform_verify_diffs = None
        status = client.get("/api/v1/system/status").json()["display_reconcile"]
        count = int(availability == "ready")
        assert status == {"running": False, "failure_count": count, "failed_apps": None}
        login_session(client, "hunter2")
        status = client.get("/api/v1/system/status").json()["display_reconcile"]
        assert status == {
            "running": False,
            "failure_count": count,
            "failed_apps": [{"id": APP_ID, "name": "face"}] if count else [],
        }


@pytest.mark.parametrize("display_stage", [False, True])
def test_start_allows_verified_assets_or_skips_verification_without_display_stage(
    asset_app: FastAPI, env: AssetEnv, display_stage: bool
) -> None:
    from palmimo_portal.core.apps_start_job import StartJobRunner
    from tests.conftest import CSRF_HEADERS, login_session

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    python = ctx.app_dir(APP_ID) / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()
    asset_app.state.start_job_runner = StartJobRunner(asset_app.state.start_deps, run_in_thread=False)
    if not display_stage:
        adapters.app_environment.display_firmware_need = "none"
        asset_app.state.display_reconcile.request({APP_ID})

    with TestClient(asset_app) as client:
        client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=CSRF_HEADERS)
        adapters.saved_networks.save("home", "", first=False)
        login_session(client, "hunter2")
        assert client.post(f"/api/v1/apps/{APP_ID}/start", headers=CSRF_HEADERS).status_code == 202

    assert adapters.app_unit.start_calls == [APP_ID]


def test_system_status_reports_reconciliation_while_it_runs(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    reconciler = asset_app.state.display_reconcile
    original = adapters.platform.display_assets_status
    observed: list[bool] = []
    with TestClient(asset_app) as client:

        def read_status() -> DisplayAssetsStatus:
            observed.append(client.get("/api/v1/system/status").json()["display_reconcile"]["running"])
            adapters.clock.monotonic_value += 1
            observed.append(client.get("/api/v1/system/status").json()["display_reconcile"]["running"])
            return original()

        monkeypatch.setattr(adapters.platform, "display_assets_status", read_status)
        reconciler.reconcile(ctx, {APP_ID})
        assert observed == [False, True]
        assert not client.get("/api/v1/system/status").json()["display_reconcile"]["running"]


@pytest.mark.parametrize("change", ["reset", "put", "app_delete"])
def test_capacity_change_retries_unchanged_capacity_failure(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from tests.conftest import CSRF_HEADERS, login_session

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    if change == "app_delete":
        assert runner.start_install(prepare_install_zip(ctx, archive()), requested_name="other").state == "done"
    python = ctx.app_dir(APP_ID) / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()
    reconciler = asset_app.state.display_reconcile
    adapters.platform.display_assets.apps.pop(APP_ID)
    adapters.asset_converter.result = replace(adapters.asset_converter.result, bytes=4096)
    large = StandardAssetStatus("happy", 12288, "vector", (), True, 4096, "vector", ())
    adapters.platform.display_assets = DisplayAssetsStatus(16384, (large,), adapters.platform.display_assets.apps, ())
    adapters.standard_assets.names = ("happy",)

    def free_capacity() -> None:
        restored = replace(large, bytes=large.default_bytes, overridden=False)
        adapters.platform.display_assets = replace(adapters.platform.display_assets, standard=(restored,))

    def modify_standard(name: str, path: Path | None) -> None:
        assert name == "happy" and (path is None) == (change == "reset")
        free_capacity()

    uninstall = adapters.platform.uninstall_display_assets

    def remove_app(app_id: str) -> None:
        assert app_id == "zip.other"
        uninstall(app_id)
        free_capacity()

    monkeypatch.setattr(adapters.platform, "override_display_asset", modify_standard)
    monkeypatch.setattr(adapters.platform, "uninstall_display_assets", remove_app)
    with TestClient(asset_app) as client:
        client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=CSRF_HEADERS)
        adapters.saved_networks.save("home", "", first=False)
        login_session(client, "hunter2")
        reconciler.reconcile(ctx, {APP_ID})
        assert reconciler.state_of(APP_ID).kind == "capacity"
        endpoint = "/api/v1/display-assets/standard/happy"
        if change == "reset":
            response = client.delete(endpoint, headers=CSRF_HEADERS)
            assert response.status_code == 200, response.text
        elif change == "put":
            preview = client.post(f"{endpoint}/preview", files={"file": ("face.gif", b"source")}, headers=CSRF_HEADERS)
            assert preview.status_code == 200, preview.text
            response = client.put(endpoint, json={"token": preview.json()["token"]}, headers=CSRF_HEADERS)
            assert response.status_code == 200, response.text
        else:
            assert runner.start_delete("zip.other").state == "done"
        assert reconciler.state_of(APP_ID).state == "unfixable"
        asset_app.state.periodic_scheduler.tick()
    assert reconciler.state_of(APP_ID).state == "verified"
    assert APP_ID in adapters.platform.display_assets.apps


def test_reconcile_checks_matching_apps_with_one_status_call(asset_app: FastAPI, env: AssetEnv) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    assert runner.start_install(prepare_install_zip(ctx, archive()), requested_name="other").state == "done"
    reconciler = asset_app.state.display_reconcile
    reconciler.request()
    count = adapters.platform.display_assets_status_calls
    reconciler.tick(ctx)
    assert adapters.platform.display_assets_status_calls == count + 1
    assert reconciler.state_of(APP_ID).state == reconciler.state_of("zip.other").state == "verified"
    assert len(adapters.platform.replace_display_assets_calls) == 2


@pytest.mark.parametrize("changed", ["ledger", "store"])
def test_reconcile_discards_conversion_when_inputs_change(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.platform.display_assets.apps.clear()
    original = adapters.asset_converter.convert

    def convert(source: Path, target: Path) -> DisplayAssetConversion:
        with adapters.state.lock_apps(), adapters.state.lock_run():
            if changed == "ledger":
                adapters.state.update_apps_state(
                    lambda state: replace(state, apps={APP_ID: replace(state.apps[APP_ID], installed_at=123)})
                )
            else:
                adapters.platform.display_assets.apps[APP_ID] = AppAssetsStatus(4096, 4096, ("external",), "other")
        return original(source, target)

    monkeypatch.setattr(adapters.asset_converter, "convert", convert)
    reconciler = asset_app.state.display_reconcile
    reconciler.reconcile(ctx, {APP_ID})
    assert reconciler.state_of(APP_ID).state == "pending"
    assert len(adapters.platform.replace_display_assets_calls) == 1
    if changed == "ledger":
        assert adapters.state.read_apps_state().apps[APP_ID].installed_at == 123
    else:
        assert adapters.platform.display_assets.apps[APP_ID].digest == "other"
    monkeypatch.setattr(adapters.asset_converter, "convert", original)
    adapters.clock.monotonic_value += 5
    reconciler.tick(ctx)
    assert reconciler.state_of(APP_ID).state == "verified"


@pytest.mark.parametrize("lock", ["apps", "run"])
def test_lock_contention_retries_without_increasing_failure_backoff(
    asset_app: FastAPI, env: AssetEnv, lock: str
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.platform.display_assets.apps.clear()
    reconciler = asset_app.state.display_reconcile
    reconciler.request({APP_ID})
    lock_cm = adapters.state.lock_apps if lock == "apps" else adapters.state.lock_run
    with lock_cm():
        reconciler.tick(ctx)
    count = adapters.platform.display_assets_status_calls
    adapters.clock.monotonic_value = 4
    reconciler.tick(ctx)
    assert adapters.platform.display_assets_status_calls == count
    adapters.clock.monotonic_value = 5
    adapters.asset_converter.error = OSError("asset unreadable")
    reconciler.tick(ctx)
    assert reconciler.state_of(APP_ID).state == "pending"
    adapters.asset_converter.error = None
    adapters.clock.monotonic_value = 64
    reconciler.tick(ctx)
    assert APP_ID not in adapters.platform.display_assets.apps
    adapters.clock.monotonic_value = 65
    reconciler.tick(ctx)
    assert reconciler.state_of(APP_ID).state == "verified"


def test_reconcile_does_not_poll_deterministic_failures_or_keep_deleted_apps(asset_app: FastAPI, env: AssetEnv) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.platform.display_assets.apps.clear()
    adapters.asset_converter.result = replace(adapters.asset_converter.result, ok=False)
    reconciler = asset_app.state.display_reconcile
    reconciler.reconcile(ctx, {APP_ID})
    count = adapters.platform.display_assets_status_calls
    adapters.clock.monotonic_value += 900
    reconciler.tick(ctx)
    assert adapters.platform.display_assets_status_calls == count
    assert reconciler.state_of(APP_ID).state == "unfixable"
    assert runner.start_delete(APP_ID).state == "done"
    assert reconciler.state_of(APP_ID).state == "pending"
    assert not reconciler.failures()


@pytest.mark.parametrize("with_warning", [False, True])
def test_completion_write_failure_marks_install_failed_and_clears_running_job(
    env: AssetEnv, monkeypatch: pytest.MonkeyPatch, with_warning: bool
) -> None:
    ctx, adapters, runner = env
    original = adapters.state.write_apps_state
    failed_once = False

    def write(state: AppsState) -> None:
        nonlocal failed_once
        if APP_ID in state.apps and state.current_job is None and not failed_once:
            failed_once = True
            raise OSError("cannot record completion")
        original(state)

    def busy(app_id: str, path: Path) -> str:
        raise DisplayBusyError()

    monkeypatch.setattr(adapters.state, "write_apps_state", write)
    if with_warning:
        monkeypatch.setattr(adapters.platform, "replace_display_assets", busy)
    job = runner.start_install(prepare_install_zip(ctx, archive()))
    assert job.state == "failed"
    assert job.error and "app is installed" in job.error
    assert adapters.state.read_apps_state().current_job is None


@pytest.mark.parametrize(
    "old_tree_exists, live_exists, orphan_stopped",
    [
        (False, True, True),
        (True, False, True),
        (True, True, False),
    ],
)
def test_startup_restores_interrupted_swap_before_clearing_job(
    asset_app: FastAPI, env: AssetEnv, old_tree_exists: bool, live_exists: bool, orphan_stopped: bool
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    job = AppJob(ctx.new_id(), "update", "running", "swap", None, 1.0, None)
    live = ctx.app_dir(APP_ID)
    backup = ctx.trash_dir / job.id
    backup.parent.mkdir(parents=True)
    if old_tree_exists:
        live.rename(backup)
        (backup / "old-marker").touch()
    else:
        shutil.rmtree(live)
        backup.mkdir()
    if live_exists:
        live.mkdir()
        (live / "new-marker").touch()
    if not orphan_stopped:
        adapters.sync_unit.active_instances.add("junrelated")
        adapters.sync_unit.raise_on_stop = OSError("dbus unavailable")
    adapters.state.update_apps_state(lambda state: replace(state, current_job=job, current_job_app=APP_ID))
    with TestClient(asset_app):
        assert adapters.state.read_apps_state().current_job is None
        assert live.exists() is old_tree_exists
        if old_tree_exists:
            assert (live / "old-marker").exists()
            assert not (live / "new-marker").exists()


@pytest.mark.parametrize("problem", ["apps_state_legacy", "apps_state_corrupt"])
def test_startup_cleans_staging_without_trusting_the_ledger(asset_app: FastAPI, env: AssetEnv, problem: str) -> None:
    ctx, adapters, _ = env
    setattr(adapters.state, problem, True)
    staged = ctx.staging_dir / "jleftover"
    staged.mkdir(parents=True)
    trash = ctx.trash_dir / "jleftover"
    trash.mkdir(parents=True)
    with TestClient(asset_app):
        assert not staged.exists()
        assert not trash.exists()
        assert adapters.platform.display_assets_status_calls == 0


@pytest.mark.parametrize("origin", ["autostart", "resume"])
@pytest.mark.parametrize("manual_action", ["none", "stop", "start", "unknown_stop"])
def test_startup_waits_for_assets_and_honors_manual_stop(
    asset_app: FastAPI, env: AssetEnv, origin: str, manual_action: str
) -> None:
    from palmimo_portal.core.apps_start_job import StartJobRunner
    from tests.conftest import CSRF_HEADERS, login_session

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    python = ctx.app_dir(APP_ID) / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()
    adapters.platform.boot_id = "boot"
    ledger = adapters.state.read_apps_state()
    if origin == "resume":
        adapters.state.write_apps_state(
            replace(
                ledger,
                current_job=AppJob("jresume", "start", "running", "firmware", None, 1, None, boot_id="boot"),
                current_job_app=APP_ID,
            )
        )
    else:
        adapters.state.write_apps_state(replace(ledger, apps={APP_ID: replace(ledger.apps[APP_ID], autostart=True)}))
    adapters.platform.display_assets.apps.clear()
    adapters.asset_converter.error = DisplayBusyError()
    asset_app.state.start_job_runner = StartJobRunner(asset_app.state.start_deps, run_in_thread=False)
    with TestClient(asset_app) as client:
        assert not adapters.app_unit.start_calls
        if manual_action != "none":
            client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=CSRF_HEADERS)
            adapters.saved_networks.save("home", "", first=False)
            login_session(client, "hunter2")
            if manual_action == "unknown_stop":
                response = client.post("/api/v1/apps/zip.unknown/stop", headers=CSRF_HEADERS)
                assert response.status_code == 404
            else:
                response = client.post(f"/api/v1/apps/{APP_ID}/{manual_action}", headers=CSRF_HEADERS)
                assert response.status_code == (202 if manual_action == "stop" else 409)
        adapters.asset_converter.error = None
        for _ in range(3):
            adapters.clock.monotonic_value += 60
            asset_app.state.periodic_scheduler.tick()
        assert asset_app.state.display_reconcile.state_of(APP_ID).state == "verified"
        assert adapters.app_unit.start_calls == ([] if manual_action == "stop" else [APP_ID])


def test_start_refusal_during_conversion_keeps_the_result(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.conftest import CSRF_HEADERS, login_session

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    python = ctx.app_dir(APP_ID) / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()
    with TestClient(asset_app) as client:
        client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=CSRF_HEADERS)
        adapters.saved_networks.save("home", "", first=False)
        login_session(client, "hunter2")
        adapters.platform.display_assets.apps.clear()
        original = adapters.asset_converter.convert
        refusals = []

        def convert(source: Path, target: Path) -> DisplayAssetConversion:
            refusals.append(client.post(f"/api/v1/apps/{APP_ID}/start", headers=CSRF_HEADERS))
            return original(source, target)

        monkeypatch.setattr(adapters.asset_converter, "convert", convert)
        asset_app.state.display_reconcile.reconcile(ctx, {APP_ID})
        assert [response.json()["error"]["code"] for response in refusals] == ["display_assets_pending"]
        assert asset_app.state.display_reconcile.state_of(APP_ID).state == "verified"
        assert APP_ID in adapters.platform.display_assets.apps


@pytest.mark.parametrize("unreadable", ["source", "venv"])
def test_reconcile_leaves_unreadable_inputs_pending(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    import errno
    import os

    from palmimo_portal.adapters.display_assets import AppEnvironment

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.platform.display_assets.apps.clear()
    source = ctx.app_dir(APP_ID) / "welcome.json"
    venv = ctx.app_dir(APP_ID) / ".venv"
    original_open = os.open

    def open_asset(path: str | Path, flags: int, *args: Any, **kwargs: Any) -> int:
        if path == (source.name if unreadable == "source" else venv.name) and kwargs.get("dir_fd") is not None:
            raise OSError(errno.EIO, "read error")
        return original_open(path, flags, *args, **kwargs)

    environment = AppEnvironment()
    monkeypatch.setattr(os, "open", open_asset)
    if unreadable == "source":
        monkeypatch.setattr(
            environment, "read_display_firmware_need", adapters.app_environment.read_display_firmware_need
        )
    ctx = replace(ctx, app_environment=environment)
    reconciler = asset_app.state.display_reconcile
    reconciler.reconcile(ctx, {APP_ID})
    assert reconciler.state_of(APP_ID).state == "pending"


@pytest.mark.parametrize("changed", ["capacity", "standard"])
def test_discovery_retries_when_capacity_inputs_change(asset_app: FastAPI, env: AssetEnv, changed: str) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    standard = StandardAssetStatus("happy", 8192, "vector", (), True, 4096, "vector", ())
    adapters.platform.display_assets = DisplayAssetsStatus(16384, (standard,), {}, ())
    adapters.asset_converter.result = replace(adapters.asset_converter.result, bytes=4096)
    reconciler = asset_app.state.display_reconcile
    reconciler.reconcile(ctx, {APP_ID})
    assert reconciler.state_of(APP_ID).kind == "capacity"
    if changed == "capacity":
        adapters.platform.display_assets = replace(adapters.platform.display_assets, capacity=20480)
    else:
        adapters.platform.display_assets = replace(
            adapters.platform.display_assets, standard=(replace(standard, bytes=4096),)
        )
    reconciler.request()
    reconciler.tick(ctx)
    assert reconciler.state_of(APP_ID).state == "verified"


@pytest.mark.parametrize("unavailable", [False, True])
def test_pending_api_reports_unavailable_display_or_repeated_failure(
    asset_app: FastAPI, env: AssetEnv, unavailable: bool
) -> None:
    from tests.conftest import CSRF_HEADERS, login_session

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    python = ctx.app_dir(APP_ID) / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()
    with TestClient(asset_app) as client:
        client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=CSRF_HEADERS)
        adapters.saved_networks.save("home", "", first=False)
        login_session(client, "hunter2")
        adapters.platform.display_assets.apps.clear()
        reconciler = asset_app.state.display_reconcile
        if unavailable:
            reconciler.request({APP_ID})
            adapters.platform.display_firmware_available = False
        else:
            adapters.asset_converter.error = OSError("read failed")
            for _ in range(3):
                reconciler.reconcile(ctx, {APP_ID})
        data = client.get(f"/api/v1/apps/{APP_ID}").json()["display_assets"]
        assert data["state"] == "pending"
        assert data["reason"] == ("display_unavailable" if unavailable else "verification_failed")


@pytest.mark.parametrize("stage", ["status", "replace"])
def test_display_busy_retries_on_the_next_tick(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.platform.display_assets.apps.clear()
    reconciler = asset_app.state.display_reconcile

    def busy(*args: Any) -> Any:
        raise DisplayBusyError()

    name = "display_assets_status" if stage == "status" else "replace_display_assets"
    with monkeypatch.context() as patch:
        patch.setattr(adapters.platform, name, busy)
        reconciler.reconcile(ctx, {APP_ID})
    assert reconciler.state_of(APP_ID).state == "pending"
    adapters.clock.monotonic_value += 5
    reconciler.tick(ctx)
    assert reconciler.state_of(APP_ID).state == "verified"


def test_discovery_counts_status_failures_before_the_first_asset_inventory(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from palmimo_portal.core.display_reconcile import DisplayReconciler

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    reconciler = DisplayReconciler(platform_ready=lambda: True, monotonic=adapters.clock.monotonic)

    def fail_status() -> DisplayAssetsStatus:
        raise OSError("status unavailable")

    monkeypatch.setattr(adapters.platform, "display_assets_status", fail_status)
    reconciler.request()
    for _ in range(3):
        reconciler.tick(ctx)
        adapters.clock.monotonic_value += 240
    assert reconciler.state_of(APP_ID).reason == "verification_failed"


@pytest.mark.parametrize("blocker", ["readiness", "wifi", "preempted", "other_running", "apps_lock", "run_lock"])
def test_deferred_start_retries_after_temporary_blocker(
    asset_app: FastAPI, env: AssetEnv, monkeypatch: pytest.MonkeyPatch, blocker: str
) -> None:
    from palmimo_portal.core.apps_start_job import StartJobRunner
    from palmimo_portal.ports import PreemptedApp, UnitStatus

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    assert runner.start_install(prepare_install_zip(ctx, archive()), requested_name="other").state == "done"
    for app_id in (APP_ID, "zip.other"):
        python = ctx.app_dir(app_id) / ".venv/bin/python"
        python.parent.mkdir(parents=True, exist_ok=True)
        python.touch()
    adapters.state.update_apps_state(
        lambda state: replace(state, apps={**state.apps, APP_ID: replace(state.apps[APP_ID], autostart=True)})
    )
    adapters.platform.display_assets.apps.pop(APP_ID)
    adapters.asset_converter.error = DisplayBusyError()
    asset_app.state.start_job_runner = StartJobRunner(asset_app.state.start_deps, run_in_thread=False)
    with TestClient(asset_app):
        adapters.asset_converter.error = None
        reconciler = asset_app.state.display_reconcile
        reconciler.reconcile(ctx, {APP_ID})
        assert reconciler.state_of(APP_ID).state == "verified"
        with monkeypatch.context() as patch, contextlib.ExitStack() as locks:
            if blocker in {"apps_lock", "run_lock"}:
                lock = adapters.state.lock_apps if blocker == "apps_lock" else adapters.state.lock_run
                locks.enter_context(lock())
            elif blocker == "readiness":
                deps = replace(asset_app.state.start_deps, platform_ready=lambda: False)
                patch.setattr(asset_app.state.start_job_runner, "_deps", deps)
            elif blocker == "wifi":
                deps = replace(asset_app.state.start_deps, wifi_setup_active=lambda: True)
                patch.setattr(asset_app.state.start_job_runner, "_deps", deps)
            elif blocker == "preempted":
                adapters.state.write_preempted_app(PreemptedApp("zip.other", "wifi-setup"))
            else:
                patch.setitem(adapters.app_unit.statuses, "zip.other", UnitStatus("active", "running", "success", 0))
            asset_app.state.periodic_scheduler.tick()
            assert adapters.app_unit.start_calls == []
        adapters.state.write_preempted_app(None)
        adapters.clock.monotonic_value += 10
        asset_app.state.periodic_scheduler.tick()
        assert adapters.app_unit.start_calls == [APP_ID]


@pytest.mark.parametrize("change", ["reinstall", "default"])
def test_deferred_start_drops_replaced_or_no_longer_default_app(asset_app: FastAPI, env: AssetEnv, change: str) -> None:
    from palmimo_portal.core.apps_start_job import StartJobRunner

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    python = ctx.app_dir(APP_ID) / ".venv/bin/python"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()
    adapters.state.update_apps_state(
        lambda state: replace(state, apps={APP_ID: replace(state.apps[APP_ID], autostart=True)})
    )
    adapters.platform.display_assets.apps.pop(APP_ID)
    adapters.asset_converter.error = DisplayBusyError()
    asset_app.state.start_job_runner = StartJobRunner(asset_app.state.start_deps, run_in_thread=False)
    with TestClient(asset_app):
        adapters.asset_converter.error = None
        if change == "reinstall":
            assert runner.start_delete(APP_ID).state == "done"
            assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
            python.parent.mkdir(parents=True, exist_ok=True)
            python.touch()
        else:
            adapters.state.update_apps_state(
                lambda state: replace(state, apps={APP_ID: replace(state.apps[APP_ID], autostart=False)})
            )
            asset_app.state.display_reconcile.reconcile(ctx, {APP_ID})
        adapters.clock.monotonic_value += 10
        asset_app.state.periodic_scheduler.tick()
        assert adapters.app_unit.start_calls == []


@pytest.mark.parametrize("broken", ["venv_missing", "missing_record", "bad_declaration", "path_through_file"])
def test_reconcile_classifies_broken_inputs_as_unfixable(asset_app: FastAPI, env: AssetEnv, broken: str) -> None:
    from palmimo_portal.adapters.display_assets import AppEnvironment

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.platform.display_assets.apps.clear()
    kind = "conversion"
    project = ctx.app_dir(APP_ID)
    if broken == "path_through_file":
        kind = "missing"
        ledger = adapters.state.read_apps_state()
        record = ledger.apps[APP_ID]
        assert record.manifest is not None
        manifest = {
            **record.manifest,
            "assets": {"welcome": {"file": "welcome.json/nested.json", "description": "Welcome"}},
        }
        adapters.state.write_apps_state(replace(ledger, apps={APP_ID: replace(record, manifest=manifest)}))
    else:
        ctx = replace(ctx, app_environment=AppEnvironment())
        if broken != "venv_missing":
            site = project / ".venv/lib/python3.12/site-packages"
            dist = site / "palmimo_sdk-2.dist-info"
            dist.mkdir(parents=True)
            if broken == "bad_declaration":
                (dist / "RECORD").write_text("palmimo_sdk/display_firmware.json,,\n")
                (site / "palmimo_sdk").mkdir()
                (site / "palmimo_sdk/display_firmware.json").write_text("invalid")
    reconciler = asset_app.state.display_reconcile
    reconciler.reconcile(ctx, {APP_ID})
    assert reconciler.state_of(APP_ID).state == "unfixable"
    assert reconciler.state_of(APP_ID).kind == kind


def test_manifest_validation_reports_an_unreadable_asset_source(env: AssetEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    import errno
    import os

    from palmimo_portal.adapters.display_assets import AppEnvironment
    from palmimo_portal.core.manifest import ManifestValidationError

    ctx, _, _ = env
    original = os.open

    def unreadable(path: str | Path, flags: int, *args: Any, **kwargs: Any) -> int:
        if path == "welcome.json" and kwargs.get("dir_fd") is not None:
            raise OSError(errno.EIO, "cannot read asset")
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", unreadable)
    with pytest.raises(ManifestValidationError, match="cannot read asset"):
        prepare_install_zip(replace(ctx, app_environment=AppEnvironment()), archive())


@pytest.mark.parametrize("problem", ["oversized", "subdir_symlink"])
@pytest.mark.parametrize("operation", ["install", "update"])
def test_git_asset_source_is_rejected_during_manifest_validation(
    env: AssetEnv, monkeypatch: pytest.MonkeyPatch, problem: str, operation: str
) -> None:
    from palmimo_portal.adapters.display_assets import AppEnvironment
    from palmimo_portal.core.manifest import ManifestValidationError

    ctx, adapters, _ = env
    environment = AppEnvironment()
    monkeypatch.setattr(environment, "read_display_firmware_need", adapters.app_environment.read_display_firmware_need)
    ctx = replace(ctx, app_environment=environment)
    runner = AppsJobRunner(adapters.state, ctx, adapters.app_unit, run_in_thread=False)
    url = "https://example.com/repo"
    invalid = operation == "install"

    def seed(dest: Path, _: str, ref: str, ref_kind: str) -> None:
        project = dest / ("real" if invalid and problem == "subdir_symlink" else "project")
        project.mkdir(parents=True)
        with zipfile.ZipFile(io.BytesIO(archive())) as zipped:
            zipped.extractall(project)
        if invalid and problem == "subdir_symlink":
            (dest / "project").symlink_to(project, target_is_directory=True)
        if invalid and problem == "oversized":
            with (project / "welcome.json").open("wb") as source:
                source.truncate(16 * 1024 * 1024 + 1)

    adapters.git.on_clone = seed
    reason = "file exceeds size limit" if problem == "oversized" else "asset paths cannot follow symlinks"
    if operation == "install":
        with pytest.raises(ManifestValidationError, match=reason):
            prepare_install_git(ctx, url=url, ref="main", ref_kind="branch", subdir="project")
    else:
        prepared = prepare_install_git(ctx, url=url, ref="main", ref_kind="branch", subdir="project")
        assert runner.start_install(prepared).state == "done"
        [app_id] = adapters.state.read_apps_state().apps
        invalid = True
        job = runner.start_update(app_id)
        assert job.state == "failed" and job.error_code == "manifest_invalid"
        assert job.step == "validate"
        assert job.error is not None and reason in job.error


@pytest.mark.parametrize("operation", ["install", "update"])
def test_git_project_symlink_created_during_sync_is_rejected_before_asset_conversion(
    env: AssetEnv, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from palmimo_portal.adapters.display_assets import AppEnvironment
    from palmimo_portal.ports import UnitStatus

    ctx, adapters, _ = env
    environment = AppEnvironment()
    monkeypatch.setattr(environment, "read_display_firmware_need", adapters.app_environment.read_display_firmware_need)
    ctx = replace(ctx, app_environment=environment)
    runner = AppsJobRunner(adapters.state, ctx, adapters.app_unit, run_in_thread=False)

    def seed(dest: Path, url: str, ref: str, ref_kind: str) -> None:
        project = dest / "project"
        project.mkdir(parents=True)
        with zipfile.ZipFile(io.BytesIO(archive())) as zipped:
            zipped.extractall(project)

    adapters.git.on_clone = seed
    prepared = prepare_install_git(ctx, url="https://example.com/repo", ref="main", ref_kind="branch", subdir="project")
    if operation == "update":
        assert runner.start_install(prepared).state == "done"
        [app_id] = adapters.state.read_apps_state().apps
        before = adapters.state.read_apps_state().apps[app_id]

    wait_for_sync = adapters.sync_unit.wait

    def replace_project(instance: str, timeout_s: float) -> UnitStatus:
        status = wait_for_sync(instance, timeout_s)
        project = ctx.staging_dir / instance / "project"
        moved = project.with_name("moved")
        project.rename(moved)
        project.symlink_to(moved.name, target_is_directory=True)
        return status

    adapters.asset_converter.convert_calls.clear()
    monkeypatch.setattr(adapters.sync_unit, "wait", replace_project)
    job = runner.start_install(prepared) if operation == "install" else runner.start_update(app_id)

    assert job.state == "failed" and job.error_code == "manifest_invalid"
    assert not adapters.asset_converter.convert_calls
    if operation == "update":
        assert (ctx.app_dir(app_id) / "project").is_dir()
        assert not (ctx.app_dir(app_id) / "project").is_symlink()
        assert adapters.state.read_apps_state().apps[app_id].source == before.source
    else:
        assert not adapters.state.read_apps_state().apps


def test_git_install_rejects_a_pyproject_symlink(env: AssetEnv) -> None:
    from palmimo_portal.adapters.display_assets import AppEnvironment
    from palmimo_portal.ports import InvalidManifestSourceError

    ctx, adapters, _ = env

    def seed(dest: Path, url: str, ref: str, ref_kind: str) -> None:
        dest.mkdir(parents=True)
        with zipfile.ZipFile(io.BytesIO(archive())) as zipped:
            zipped.extractall(dest)
        pyproject = dest / "pyproject.toml"
        pyproject.rename(dest / "other.toml")
        pyproject.symlink_to("other.toml")

    adapters.git.on_clone = seed
    ctx = replace(ctx, app_environment=AppEnvironment())
    with pytest.raises(InvalidManifestSourceError, match=r"pyproject\.toml not found"):
        prepare_install_git(ctx, url="https://example.com/repo", ref="main", ref_kind="branch")


def test_reconcile_does_not_use_a_venv_symlink(asset_app: FastAPI, env: AssetEnv, tmp_path: Path) -> None:
    from palmimo_portal.adapters.display_assets import AppEnvironment

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.platform.display_assets.apps.clear()
    outside = tmp_path / "other-venv"
    site = outside / "lib/python3.12/site-packages"
    dist = site / "palmimo_sdk-2.dist-info"
    dist.mkdir(parents=True)
    (dist / "RECORD").write_text("palmimo_sdk/display_firmware.json,,\n")
    package = site / "palmimo_sdk"
    package.mkdir()
    (package / "display_firmware.json").write_text('{"schema":1,"protocol":2}')
    (ctx.app_dir(APP_ID) / ".venv").symlink_to(outside, target_is_directory=True)

    reconciler = asset_app.state.display_reconcile
    reconciler.reconcile(replace(ctx, app_environment=AppEnvironment()), {APP_ID})
    assert reconciler.state_of(APP_ID).state == "unfixable"
    assert APP_ID not in adapters.platform.display_assets.apps


def test_manifest_snapshot_ignores_translations_through_a_project_symlink(env: AssetEnv, tmp_path: Path) -> None:
    from palmimo_portal.adapters.display_assets import AppEnvironment
    from palmimo_portal.core.apps_jobs import read_manifest_for_app

    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    record = adapters.state.read_apps_state().apps[APP_ID]
    tree = ctx.app_dir(APP_ID)
    moved = tmp_path / "other-tree"
    tree.rename(moved)
    (moved / "palmimo.toml.i18n.json").write_text('{"schema":1,"translations":{"ja":{"description":"Other"}}}')
    tree.symlink_to(moved, target_is_directory=True)

    assert read_manifest_for_app(replace(ctx, app_environment=AppEnvironment()), record).translations == {}


@pytest.mark.parametrize("subdir", ["/unexpected", "../unexpected"])
def test_reconcile_marks_an_invalid_stored_subdir_unfixable(asset_app: FastAPI, env: AssetEnv, subdir: str) -> None:
    ctx, adapters, runner = env
    assert runner.start_install(prepare_install_zip(ctx, archive())).state == "done"
    adapters.platform.display_assets.apps.clear()
    state = adapters.state.read_apps_state()
    record = state.apps[APP_ID]
    adapters.state.write_apps_state(
        replace(state, apps={APP_ID: replace(record, source=replace(record.source, subdir=subdir))})
    )

    reconciler = asset_app.state.display_reconcile
    reconciler.reconcile(ctx, {APP_ID})

    result = reconciler.state_of(APP_ID)
    assert (result.state, result.kind) == ("unfixable", "missing")
