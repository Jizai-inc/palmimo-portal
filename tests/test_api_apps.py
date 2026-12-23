"""Tests for ``/api/v1/apps``."""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import io
import json
import os
import re
import shutil
import stat
import sys
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO, Literal

import httpx
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from palmimo_portal.adapters import app_data, directory_usage
from palmimo_portal.adapters.app_data import DirectoryAppDataPort
from palmimo_portal.adapters.state import JsonFileStateStore
from palmimo_portal.api.apps import _read_upload_bounded
from palmimo_portal.api.errors import PortalError
from palmimo_portal.core.app_data import APP_DATA_PLATFORM_VERSION, sweep_app_data
from palmimo_portal.core.manifest import manifest_snapshot, parse_manifest
from palmimo_portal.core.periodic import run_git_check_sweep
from palmimo_portal.ports import (
    AppDataUsage,
    AppJob,
    AppRecord,
    AppSource,
    AppsState,
    DisplayFirmwareNeed,
    DisplayFirmwareSelection,
    GitCommandError,
    PreemptedApp,
    UnitStatus,
    UpdateJob,
    UpdateState,
)
from palmimo_portal.settings import DEFAULT_REQUIRED_PLATFORM_VERSION, Settings
from palmimo_portal.testing.fakes import FakeAdapterBundle
from tests.conftest import CSRF_HEADERS, login_session


#: `_install_zip()`'s default name is `zip`-namespaced (design doc 3.9); the
#: git-sourced constants below install from `https://example.com/repo`
#: (no owner segment, so normalization fails and the namespace falls back to
#: `git`) or `https://example.com/acme/...` (an owner but a non-GitHub host,
#: whose namespace is the normalized host, owner unused).
ZIP_TELEOP_ID = "zip.palmimo-teleop"
GIT_TELEOP_ID = "git.palmimo-teleop"
GIT_APP_ID = "git.palmimo-git-app"
EXAMPLE_COM_TELEOP_ID = "example-com.palmimo-teleop"
EXAMPLE_COM_OTHER_ID = "example-com.other-app"


class _StubUpload:
    """Stands in for Starlette's `UploadFile`: a declared `.size` plus a call-counted `.read`."""

    def __init__(self, size: int | None, chunks: list[bytes]) -> None:
        self.size = size
        self._chunks = list(chunks)
        self.read_calls = 0

    async def read(self, n: int = -1) -> bytes:
        self.read_calls += 1
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


async def test_read_upload_bounded_rejects_an_oversized_declared_size_before_reading() -> None:
    upload = _StubUpload(size=201 * 1024 * 1024, chunks=[b"x" * 1024])

    with pytest.raises(PortalError) as excinfo:
        await _read_upload_bounded(upload, max_bytes=200 * 1024 * 1024)

    assert isinstance(excinfo.value.detail, dict)
    assert excinfo.value.detail["code"] == "zip_too_large"
    assert upload.read_calls == 0


async def test_read_upload_bounded_aborts_mid_stream_once_the_cap_is_exceeded() -> None:
    # A declared size that undercounts the real body (or none at all) must not let the read
    # loop run unbounded -- this is the fallback the declared-size check above cannot catch.
    upload = _StubUpload(size=None, chunks=[b"x" * 5, b"x" * 5, b"x" * 5])

    with pytest.raises(PortalError) as excinfo:
        await _read_upload_bounded(upload, max_bytes=8)

    assert isinstance(excinfo.value.detail, dict)
    assert excinfo.value.detail["code"] == "zip_too_large"


async def test_read_upload_bounded_streams_the_body_to_a_file_on_disk_instead_of_memory() -> None:
    upload = _StubUpload(size=10, chunks=[b"abcde", b"fghij"])

    path = await _read_upload_bounded(upload, max_bytes=1024)
    try:
        assert path.read_bytes() == b"abcdefghij"
    finally:
        path.unlink(missing_ok=True)


@pytest.fixture
def required_platform_version() -> int:
    return DEFAULT_REQUIRED_PLATFORM_VERSION


@pytest.fixture
def settings(tmp_path: Path, required_platform_version: int) -> Settings:
    # apps_run_in_thread=False: runs install/update/delete jobs inline, so
    # assertions below can inspect the result deterministically without
    # waiting on (or racing) a background thread -- see AppsJobRunner.
    platform_dir = tmp_path / "platform"
    current = platform_dir / "current"
    current.mkdir(parents=True)
    (current / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    return Settings(
        allowed_hosts=frozenset({"testserver"}),
        portal_dir=tmp_path / "portal",
        static_dir=tmp_path / "static-not-built",
        apps_dir=tmp_path / "apps",
        uv_cache_dir=tmp_path / "uv-cache",
        app_data_dir=tmp_path / "app-data",
        app_data_trash_dir=tmp_path / "app-data-trash",
        secrets_dir=tmp_path / "secrets",
        run_dir=tmp_path / "run",
        platform_dir=platform_dir,
        required_platform_version=required_platform_version,
        apps_run_in_thread=False,
        start_run_in_thread=False,
        startup_run_in_thread=False,
    )


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    from palmimo_portal.api.app import create_app

    return create_app(settings)


@pytest.fixture
def directory_app_data(app: FastAPI) -> None:
    app.state.apps_job_context.app_data = DirectoryAppDataPort()


def _authenticated_client(client: TestClient, adapters: FakeAdapterBundle) -> TestClient:
    client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=CSRF_HEADERS)
    adapters.saved_networks.save("home", "", first=False)
    login_session(client, "hunter2")
    return client


def _zip_bytes(name: str = "palmimo-teleop") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("palmimo.toml", f'schema = 1\nname = "{name}"\ndescription = "d"\ncommand = ["run"]\n')
        archive.writestr("pyproject.toml", "[project]\nname='app'\nversion='0'\n")
    return buffer.getvalue()


def _install_zip(client: TestClient, name: str = "palmimo-teleop") -> httpx.Response:
    return client.post(
        "/api/v1/apps/install", files={"file": ("app.zip", _zip_bytes(name), "application/zip")}, headers=CSRF_HEADERS
    )


@pytest.mark.parametrize("need", [None, "none", "1", "2"])
@pytest.mark.parametrize("motor_display", [False, True])
def test_app_list_and_detail_report_display_requirements(
    client: TestClient, adapters: FakeAdapterBundle, need: DisplayFirmwareNeed | None, motor_display: bool
) -> None:
    client = _authenticated_client(client, adapters)
    assert _install_zip(client).status_code == 202
    state = adapters.state.read_apps_state()
    source = 'schema = 2\nname = "palmimo-teleop"\ndescription = "d"\ncommand = ["run"]\n'
    if motor_display:
        source += 'devices = ["motor_display"]\n'
    if need == "2":
        source += (
            '[assets.wave]\nfile = "wave.json"\ndescription = "Wave"\n'
            '[assets.blink]\nfile = "blink.gif"\ndescription = "Blink"\n'
        )
    manifest = parse_manifest(source)
    record = replace(state.apps[ZIP_TELEOP_ID], display_firmware=need, manifest=manifest_snapshot(manifest))
    adapters.state.write_apps_state(replace(state, apps={ZIP_TELEOP_ID: record}))

    listed = client.get("/api/v1/apps")
    detail = client.get(f"/api/v1/apps/{ZIP_TELEOP_ID}")

    assert listed.status_code == detail.status_code == 200
    for payload in (listed.json()["apps"][0], detail.json()):
        assert payload["display_firmware"] == need
        assert payload["display_firmware_managed"] is (motor_display and need in {"1", "2"})
        assert payload["display_assets"] == (
            {"state": "verified", "kind": None, "reason": None} if need == "2" else None
        )
        assert payload["display_asset_names"] == (["blink", "wave"] if need == "2" else [])


def _zip_bytes_with_two_manifests() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("palmimo.toml", 'schema = 1\nname = "palmimo-default"\ndescription = "d"\ncommand = ["run"]\n')
        archive.writestr(
            "palmimo.realtime.toml", 'schema = 1\nname = "palmimo-realtime"\ndescription = "d"\ncommand = ["run"]\n'
        )
        archive.writestr("pyproject.toml", "[project]\nname='app'\nversion='0'\n")
    return buffer.getvalue()


def test_install_zip_with_a_manifest_field_installs_the_app_it_declares(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    # palmimo.toml declares, no matter which manifest the 'manifest' form field named.
    client = _authenticated_client(client, adapters)

    response = client.post(
        "/api/v1/apps/install",
        files={"file": ("app.zip", _zip_bytes_with_two_manifests(), "application/zip")},
        data={"manifest": "palmimo.realtime.toml"},
        headers=CSRF_HEADERS,
    )

    assert response.status_code == 202
    assert response.json()["job"]["app_id"] == "zip.palmimo-realtime"
    detail = client.get("/api/v1/apps/zip.palmimo-realtime")
    assert detail.status_code == 200
    assert detail.json()["source"]["manifest"] == "palmimo.realtime.toml"


def test_install_zip_then_list_shows_the_app(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    install_response = _install_zip(client)
    assert install_response.status_code == 202
    assert install_response.json()["job"]["state"] == "done"

    list_response = client.get("/api/v1/apps")
    assert list_response.status_code == 200
    [app] = list_response.json()["apps"]
    assert app["name"] == "palmimo-teleop"
    assert app["id"] == "zip.palmimo-teleop"
    assert app["status"] == "stopped"


def test_list_apps_removes_a_stopped_apps_leftover_run_directory(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    # A run dir left by a start whose unit already exited carries a secrets-bearing env file --
    # it must not wait for the next Portal restart to be cleaned up.
    client = _authenticated_client(client, adapters)
    _install_zip(client)
    adapters.run_dir.write(
        ZIP_TELEOP_ID, env={"API_KEY": "sekrit"}, argv=["run"], cwd="/apps/palmimo-teleop", project="p"
    )

    response = client.get("/api/v1/apps")

    assert response.status_code == 200
    assert ZIP_TELEOP_ID not in adapters.run_dir.written


def test_list_apps_shows_a_deleting_row_after_the_ledger_entry_is_removed(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)
    job = AppJob(
        id="j-delete",
        kind="delete",
        state="running",
        step="cleanup",
        error=None,
        started_at=1,
        finished_at=None,
        display_name="teleop",
    )
    adapters.state.write_apps_state(AppsState(apps={}, current_job=job, current_job_app=ZIP_TELEOP_ID))

    response = client.get("/api/v1/apps")

    assert response.status_code == 200
    assert response.json()["apps"] == [
        {
            "name": "teleop",
            "id": ZIP_TELEOP_ID,
            "label": None,
            "status": "deleting",
            "autostart": False,
            "installed_at": None,
            "broken_reason": None,
            "credential_rejected": False,
            "update_available": False,
            "latest_commit": None,
            "last_job": {
                "id": "j-delete",
                "kind": "delete",
                "state": "running",
                "step": "cleanup",
                "error": None,
                "error_code": None,
                "warning": None,
                "started_at": 1,
                "finished_at": None,
                "lock_generated": False,
                "dropped_bindings": [],
                "dropped_params": [],
                "app_id": ZIP_TELEOP_ID,
            },
            "source": {
                "type": "unknown",
                "url": None,
                "ref": None,
                "ref_kind": None,
                "subdir": None,
                "commit": None,
                "manifest": None,
                "official": False,
            },
            "exit_code": None,
            "reason": None,
            "url": None,
            "missing_env": [],
            "display_firmware": None,
            "display_firmware_managed": False,
            "display_assets": None,
            "display_asset_names": [],
        }
    ]


def test_list_apps_keeps_a_run_directory_while_start_holds_the_run_lock(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)
    adapters.run_dir.write(
        ZIP_TELEOP_ID, env={"API_KEY": "sekrit"}, argv=["run"], cwd="/apps/palmimo-teleop", project="p"
    )

    with adapters.state.lock_run():
        response = client.get("/api/v1/apps")

    assert response.status_code == 200
    assert ZIP_TELEOP_ID in adapters.run_dir.written


def test_start_waits_for_list_cleanup_holding_the_run_lock(
    client: TestClient, adapters: FakeAdapterBundle, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)
    _touch_venv(settings, ZIP_TELEOP_ID)
    adapters.run_dir.write(
        ZIP_TELEOP_ID, env={"API_KEY": "sekrit"}, argv=["run"], cwd="/apps/palmimo-teleop", project="p"
    )
    cleanup_started = threading.Event()
    allow_cleanup = threading.Event()
    original_remove = adapters.run_dir.remove

    def block_cleanup(name: str) -> None:
        cleanup_started.set()
        allow_cleanup.wait(timeout=1)
        original_remove(name)

    monkeypatch.setattr(adapters.run_dir, "remove", block_cleanup)
    list_thread = threading.Thread(target=lambda: client.get("/api/v1/apps"))
    list_thread.start()
    assert cleanup_started.wait(timeout=1)
    threading.Timer(0.01, allow_cleanup.set).start()

    response = client.post(f"/api/v1/apps/{ZIP_TELEOP_ID}/start", headers=CSRF_HEADERS)

    list_thread.join(timeout=1)
    assert response.status_code == 202


def test_install_zip_over_existing_name_uses_a_suffix(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)

    response = _install_zip(client)

    assert response.status_code == 202
    assert response.json()["job"]["app_id"] == "zip.palmimo-teleop-2"


def test_install_refuses_while_an_app_unit_is_active(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    adapters.app_unit.simulate_active_state(
        "palmimo.other", UnitStatus(active_state="active", sub_state="running", result="success", exec_main_status=0)
    )

    response = _install_zip(client)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "app_running"


def test_install_over_capacity_disk_returns_507(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    adapters.disk.free_bytes_value = 0

    response = _install_zip(client)

    assert response.status_code == 507
    assert response.json()["error"]["code"] == "disk_full"


def test_install_returns_503_platform_not_ready_when_apps_dir_is_missing(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    # apps_dir not existing (not yet mounted) is a different failure than the volume being full --
    # os.statvfs raises OSError rather than returning a free-byte count, and that must not surface
    # as a generic 500.
    client = _authenticated_client(client, adapters)
    adapters.disk.raise_on_free_bytes = FileNotFoundError("apps_dir does not exist")

    response = _install_zip(client)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "platform_not_ready"


def test_install_returns_409_platform_not_ready_when_the_platform_bundle_is_not_ready(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)
    adapters.platform.installed = None

    response = _install_zip(client)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "platform_not_ready"
    assert client.get("/api/v1/apps").json()["apps"] == []


def test_install_git_source_records_source_and_commit(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    def seed(dest: Path, url: str, ref: str, ref_kind: str) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "palmimo.toml").write_text('schema = 1\nname = "palmimo-git-app"\ndescription = "d"\ncommand=["run"]\n')
        (dest / "pyproject.toml").write_text("[project]\nname='app'\nversion='0'\n")

    adapters.git.on_clone = seed
    adapters.git.next_commit = "abc123"

    response = client.post(
        "/api/v1/apps/install",
        json={"source": {"type": "git", "url": "https://example.com/repo", "ref": "main", "ref_kind": "branch"}},
        headers=CSRF_HEADERS,
    )

    assert response.status_code == 202
    assert response.json()["job"]["state"] == "done"

    detail = client.get(f"/api/v1/apps/{GIT_APP_ID}")
    assert detail.status_code == 200
    assert detail.json()["source"]["commit"] == "abc123"


@pytest.mark.parametrize(
    "path",
    ["/api/v1/apps/preview", "/api/v1/apps/install"],
    ids=["preview", "install"],
)
def test_git_source_endpoint_does_not_block_other_requests_while_cloning(
    app: FastAPI, adapters: FakeAdapterBundle, path: str
) -> None:
    # TestClient serializes requests through its own portal, so it cannot show a blocked
    # event loop; this drives the ASGI app directly, the same way a real deployment's
    # single event loop serves every request.
    def slow_clone(dest: Path, url: str, ref: str, ref_kind: str) -> None:
        time.sleep(0.5)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "palmimo.toml").write_text('schema = 1\nname = "palmimo-git-app"\ndescription = "d"\ncommand=["run"]\n')
        (dest / "pyproject.toml").write_text("[project]\nname='app'\nversion='0'\n")

    adapters.git.on_clone = slow_clone

    async def _run() -> tuple[bool, int, int]:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
                await ac.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=CSRF_HEADERS)
                adapters.saved_networks.save("home", "", first=False)
                login = await ac.post("/api/v1/auth/login", json={"password": "hunter2"}, headers=CSRF_HEADERS)
                assert login.status_code == 200
                ac.headers["X-Palmimo-Session"] = login.json()["session_token"]

                slow_task = asyncio.ensure_future(
                    ac.post(
                        path,
                        json={
                            "source": {
                                "type": "git",
                                "url": "https://example.com/repo",
                                "ref": "main",
                                "ref_kind": "branch",
                            }
                        },
                        headers=CSRF_HEADERS,
                    )
                )
                await asyncio.sleep(0.05)
                list_response = await ac.get("/api/v1/apps")
                still_cloning = not slow_task.done()
                slow_response = await slow_task
        return still_cloning, slow_response.status_code, list_response.status_code

    still_cloning, slow_status, list_status = asyncio.run(_run())

    assert still_cloning
    assert list_status == 200
    assert slow_status in (200, 202)


@pytest.mark.parametrize(
    "source",
    [
        {"type": "git", "url": "--upload-pack=touch /tmp/pwned", "ref": "main", "ref_kind": "branch"},
        {"type": "git", "url": "http://example.com/repo", "ref": "main", "ref_kind": "branch"},
        {"type": "git", "url": "https://user:pw@example.com/repo", "ref": "main", "ref_kind": "branch"},
        {"type": "git", "url": "https:///no-host", "ref": "main", "ref_kind": "branch"},
        {"type": "git", "url": "https://example.com/repo", "ref": "-x", "ref_kind": "branch"},
        {"type": "git", "url": "https://example.com/repo", "ref": "main; rm -rf /", "ref_kind": "branch"},
        {"type": "git", "url": "https://example.com/repo", "ref": "main", "ref_kind": "branch", "subdir": "../etc"},
        {"type": "git", "url": "https://example.com/repo", "ref": "main", "ref_kind": "branch", "subdir": "/etc"},
    ],
    ids=[
        "url-leading-dash",
        "url-not-https",
        "url-userinfo",
        "url-no-host",
        "ref-leading-dash",
        "ref-shell-metacharacters",
        "subdir-parent-escape",
        "subdir-absolute",
    ],
)
def test_install_git_rejects_unsafe_source_before_any_git_call(
    client: TestClient, adapters: FakeAdapterBundle, source: dict[str, str]
) -> None:
    client = _authenticated_client(client, adapters)

    response = client.post("/api/v1/apps/install", json={"source": source}, headers=CSRF_HEADERS)

    assert response.status_code == 422
    assert adapters.git.clone_calls == []


def test_preview_does_not_install(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    response = client.post(
        "/api/v1/apps/preview", files={"file": ("app.zip", _zip_bytes(), "application/zip")}, headers=CSRF_HEADERS
    )

    assert response.status_code == 200
    assert response.json()["name"] == "palmimo-teleop"
    assert response.json()["namespace"] == "zip"
    assert response.json()["suggested_id"] == "zip.palmimo-teleop"
    assert client.get("/api/v1/apps").json()["apps"] == []


def test_install_zip_rejects_an_invalid_requested_name(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    response = client.post(
        "/api/v1/apps/install",
        files={"file": ("app.zip", _zip_bytes(), "application/zip")},
        data={"name": "not_valid"},
        headers=CSRF_HEADERS,
    )

    assert response.status_code == 422


def test_install_zip_rejects_an_occupied_requested_name(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)

    response = client.post(
        "/api/v1/apps/install",
        files={"file": ("app.zip", _zip_bytes(), "application/zip")},
        data={"name": "palmimo-teleop"},
        headers=CSRF_HEADERS,
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "app_exists"


def test_get_app_returns_404_for_unknown_name(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    response = client.get("/api/v1/apps/does-not-exist")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "app_not_found"


def test_delete_app_removes_it_from_the_list(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)

    response = client.delete(f"/api/v1/apps/{ZIP_TELEOP_ID}", headers=CSRF_HEADERS)

    assert response.status_code == 202
    assert client.get("/api/v1/apps").json()["apps"] == []


def test_delete_unknown_app_returns_404(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    response = client.delete("/api/v1/apps/does-not-exist", headers=CSRF_HEADERS)

    assert response.status_code == 404


def test_put_params_rejects_value_outside_declared_range(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    def seed(dest: Path, url: str, ref: str, ref_kind: str) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "palmimo.toml").write_text(
            'schema = 1\nname = "palmimo-teleop"\ndescription = "d"\ncommand = ["run", "{port}"]\n'
            '\n[params.port]\ntype = "int"\nmin = 1024\nmax = 65535\n'
        )
        (dest / "pyproject.toml").write_text("[project]\nname='app'\nversion='0'\n")

    adapters.git.on_clone = seed
    client.post(
        "/api/v1/apps/install",
        json={"source": {"type": "git", "url": "https://example.com/repo", "ref": "main", "ref_kind": "branch"}},
        headers=CSRF_HEADERS,
    )

    response = client.put(f"/api/v1/apps/{GIT_TELEOP_ID}/params", json={"params": {"port": 1}}, headers=CSRF_HEADERS)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "params_invalid"


# namespace segment instead of the source field the design explicitly calls for, silently
# breaking the moment id-derivation and the official check diverge.


def test_put_bindings_to_unregistered_secret_returns_422(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)

    response = client.put(
        f"/api/v1/apps/{ZIP_TELEOP_ID}/bindings", json={"bindings": {"API_KEY": "NOT_REGISTERED"}}, headers=CSRF_HEADERS
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "unknown_secret_name"


def test_update_check_reports_update_available_for_branch_pinned_app(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)

    def seed(dest: Path, url: str, ref: str, ref_kind: str) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "palmimo.toml").write_text('schema = 1\nname = "palmimo-teleop"\ndescription = "d"\ncommand=["run"]\n')
        (dest / "pyproject.toml").write_text("[project]\nname='app'\nversion='0'\n")

    adapters.git.on_clone = seed
    adapters.git.next_commit = "v1"
    client.post(
        "/api/v1/apps/install",
        json={"source": {"type": "git", "url": "https://example.com/repo", "ref": "main", "ref_kind": "branch"}},
        headers=CSRF_HEADERS,
    )
    adapters.git.remote_commits[("https://example.com/repo", "main", "branch")] = "v2"

    response = client.post(f"/api/v1/apps/{GIT_TELEOP_ID}/update/check", headers=CSRF_HEADERS)

    assert response.status_code == 200
    assert response.json() == {"update_available": True, "remote_commit": "v2"}


def test_update_check_clears_credential_rejected_for_every_app_sharing_the_host_owner(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)

    def seed(dest: Path, url: str, ref: str, ref_kind: str) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "palmimo.toml").write_text('schema = 1\nname = "palmimo-teleop"\ndescription = "d"\ncommand=["run"]\n')
        (dest / "pyproject.toml").write_text("[project]\nname='app'\nversion='0'\n")

    adapters.git.on_clone = seed
    adapters.git.next_commit = "v1"
    client.post(
        "/api/v1/apps/install",
        json={"source": {"type": "git", "url": "https://example.com/acme/repo-a", "ref": "main", "ref_kind": "branch"}},
        headers=CSRF_HEADERS,
    )
    adapters.git.remote_commits[("https://example.com/acme/repo-a", "main", "branch")] = "v2"

    state = adapters.state.read_apps_state()
    sibling = AppRecord(
        name="other-app",
        source=AppSource(type="git", url="https://example.com/acme/repo-b", ref="main", ref_kind="branch"),
        installed_at=1.0,
        params={},
        autostart=False,
        last_job=None,
        credential_rejected=True,
        id=EXAMPLE_COM_OTHER_ID,
    )
    adapters.state.write_apps_state(
        AppsState(
            apps={
                EXAMPLE_COM_TELEOP_ID: replace(state.apps[EXAMPLE_COM_TELEOP_ID], credential_rejected=True),
                EXAMPLE_COM_OTHER_ID: sibling,
            }
        )
    )

    response = client.post(f"/api/v1/apps/{EXAMPLE_COM_TELEOP_ID}/update/check", headers=CSRF_HEADERS)

    assert response.status_code == 200
    apps = adapters.state.read_apps_state().apps
    assert apps[EXAMPLE_COM_TELEOP_ID].credential_rejected is False
    assert apps[EXAMPLE_COM_OTHER_ID].credential_rejected is False, "same host/owner credential must also be cleared"


def test_update_app_returns_409_platform_not_ready_when_the_platform_bundle_is_not_ready(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)

    def seed(dest: Path, url: str, ref: str, ref_kind: str) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "palmimo.toml").write_text('schema = 1\nname = "palmimo-teleop"\ndescription = "d"\ncommand=["run"]\n')
        (dest / "pyproject.toml").write_text("[project]\nname='app'\nversion='0'\n")

    adapters.git.on_clone = seed
    client.post(
        "/api/v1/apps/install",
        json={"source": {"type": "git", "url": "https://example.com/repo", "ref": "main", "ref_kind": "branch"}},
        headers=CSRF_HEADERS,
    )
    adapters.platform.installed = None

    response = client.post("/api/v1/apps/palmimo-teleop/update", headers=CSRF_HEADERS)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "platform_not_ready"


def test_update_job_exposes_the_git_failure_reason_code(client: TestClient, adapters: FakeAdapterBundle) -> None:
    # tail for a background update failure and gets none of the "check your PAT's scope"
    # guidance a synchronous preview/install 403 already gets (see `_raise_for_git_error`).
    client = _authenticated_client(client, adapters)

    def seed(dest: Path, url: str, ref: str, ref_kind: str) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "palmimo.toml").write_text('schema = 1\nname = "palmimo-teleop"\ndescription = "d"\ncommand=["run"]\n')
        (dest / "pyproject.toml").write_text("[project]\nname='app'\nversion='0'\n")

    adapters.git.on_clone = seed
    client.post(
        "/api/v1/apps/install",
        json={"source": {"type": "git", "url": "https://example.com/repo", "ref": "main", "ref_kind": "branch"}},
        headers=CSRF_HEADERS,
    )
    adapters.git.raise_on_clone = GitCommandError("403", status_code=403, reason="git_credential_rejected")

    response = client.post(f"/api/v1/apps/{GIT_TELEOP_ID}/update", headers=CSRF_HEADERS)

    assert response.status_code == 202
    job_id = response.json()["job"]["id"]
    assert response.json()["job"]["error_code"] == "git_credential_rejected"

    job_response = client.get(f"/api/v1/apps/jobs/{job_id}")
    assert job_response.json()["error_code"] == "git_credential_rejected"


def test_get_apps_reflects_a_periodic_sweep_result(
    app: FastAPI, client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)

    def seed(dest: Path, url: str, ref: str, ref_kind: str) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "palmimo.toml").write_text('schema = 1\nname = "palmimo-teleop"\ndescription = "d"\ncommand=["run"]\n')
        (dest / "pyproject.toml").write_text("[project]\nname='app'\nversion='0'\n")

    adapters.git.on_clone = seed
    adapters.git.next_commit = "v1"
    client.post(
        "/api/v1/apps/install",
        json={"source": {"type": "git", "url": "https://example.com/repo", "ref": "main", "ref_kind": "branch"}},
        headers=CSRF_HEADERS,
    )
    adapters.git.remote_commits[("https://example.com/repo", "main", "branch")] = "v2"

    run_git_check_sweep(app.state.apps_job_context, adapters.state)

    response = client.get("/api/v1/apps")

    entry = next(a for a in response.json()["apps"] if a["name"] == "palmimo-teleop")
    assert entry["update_available"] is True
    assert entry["latest_commit"] == "v2"


def test_apps_endpoints_reject_when_portal_update_is_in_progress(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)
    running_job = UpdateJob(
        state="running", kind="update", target="v2", step="sync", error=None, started_at=1.0, finished_at=None
    )
    adapters.state.write_update_state(UpdateState(latest=None, checked_at=None, previous_tag=None, job=running_job))

    response = _install_zip(client)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "update_in_progress"


def test_apps_state_corrupt_returns_409_for_list(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    adapters.state.apps_state_corrupt = True

    response = client.get("/api/v1/apps")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "platform_state_corrupt"


def test_apps_state_legacy_returns_a_resettable_error_for_list(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    adapters.state.apps_state_legacy = True

    response = client.get("/api/v1/apps")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ledger_legacy"

    response = client.post("/api/v1/apps/reset", headers=CSRF_HEADERS)

    assert response.status_code == 202
    assert adapters.state.read_apps_state().apps == {}


def test_get_job_returns_the_recorded_install_job(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    install_response = _install_zip(client)
    job_id = install_response.json()["job"]["id"]

    response = client.get(f"/api/v1/apps/jobs/{job_id}")

    assert response.status_code == 200
    assert response.json()["state"] == "done"


def test_get_job_returns_a_completed_delete_job(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)

    delete_response = client.delete("/api/v1/apps/zip.palmimo-teleop", headers=CSRF_HEADERS)

    assert delete_response.status_code == 202
    job_id = delete_response.json()["job"]["id"]
    response = client.get(f"/api/v1/apps/jobs/{job_id}")
    assert response.status_code == 200
    assert response.json()["state"] == "done"


def test_get_job_returns_404_for_unknown_id(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    response = client.get("/api/v1/apps/jobs/does-not-exist")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "job_not_found"


def test_get_job_returns_the_failed_job_when_a_new_apps_dependency_sync_fails(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    # A fresh install has no app record yet (the manifest name is only added to the ledger on
    # success), so the failed job has nowhere to attach -- without an orphan slot it would vanish
    # from state entirely and this same GET would 404 even right after the failure.
    client = _authenticated_client(client, adapters)
    adapters.sync_unit.default_status = UnitStatus(
        active_state="failed", sub_state="failed", result="exit-code", exec_main_status=2
    )

    install_response = _install_zip(client)
    job_id = install_response.json()["job"]["id"]

    response = client.get(f"/api/v1/apps/jobs/{job_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "failed"
    assert "exec_main_status=2" in body["error"]


def test_get_job_reports_the_target_app_and_kind_for_an_install(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)
    install_response = _install_zip(client)
    job_id = install_response.json()["job"]["id"]

    response = client.get(f"/api/v1/apps/jobs/{job_id}")

    assert response.status_code == 200
    assert response.json()["app_id"] == ZIP_TELEOP_ID
    assert response.json()["kind"] == "install"


def test_get_app_exposes_manifest_param_specs_for_an_enum_and_a_bounded_numeric_param(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "palmimo.toml",
            'schema = 1\nname = "palmimo-teleop"\ndescription = "d"\ncommand = ["run", "{mode}", "{port}"]\n'
            '\n[params.mode]\ntype = "enum"\nchoices = ["walk", "trot"]\ndefault = "walk"\n'
            '\n[params.port]\ntype = "int"\nmin = 1\nmax = 65535\ndefault = 8080\n',
        )
        archive.writestr("pyproject.toml", "[project]\nname='app'\nversion='0'\n")
    client.post(
        "/api/v1/apps/install", files={"file": ("app.zip", buffer.getvalue(), "application/zip")}, headers=CSRF_HEADERS
    )

    response = client.get(f"/api/v1/apps/{ZIP_TELEOP_ID}")

    assert response.status_code == 200
    params_by_name = {p["name"]: p for p in response.json()["manifest"]["params"]}
    assert params_by_name["mode"]["choices"] == ["walk", "trot"]
    assert params_by_name["port"]["min"] == 1
    assert params_by_name["port"]["max"] == 65535


def test_get_app_exposes_a_manifest_params_description(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "palmimo.toml",
            'schema = 1\nname = "palmimo-teleop"\ndescription = "d"\ncommand = ["run", "{port}"]\n'
            '\n[params.port]\ntype = "int"\nmin = 1\nmax = 65535\ndefault = 8080\n'
            'description = "TCP port the control server listens on"\n',
        )
        archive.writestr("pyproject.toml", "[project]\nname='app'\nversion='0'\n")
    client.post(
        "/api/v1/apps/install", files={"file": ("app.zip", buffer.getvalue(), "application/zip")}, headers=CSRF_HEADERS
    )

    response = client.get(f"/api/v1/apps/{ZIP_TELEOP_ID}")

    params_by_name = {p["name"]: p for p in response.json()["manifest"]["params"]}
    assert params_by_name["port"]["description"] == "TCP port the control server listens on"


def test_install_rejects_while_another_apps_job_holds_the_lock(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    with adapters.state.lock_apps():
        response = _install_zip(client)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "app_job_in_progress"


def _touch_venv(settings: Settings, name: str) -> None:
    venv_bin = settings.apps_dir / name / ".venv" / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    (venv_bin / "python").write_text("", encoding="utf-8")


@pytest.mark.parametrize("subdir", ["/unexpected", "../unexpected"])
@pytest.mark.parametrize(("has_snapshot", "running"), [(True, False), (False, False), (True, True)])
def test_app_detail_handles_an_invalid_stored_subdir(
    client: TestClient, adapters: FakeAdapterBundle, subdir: str, has_snapshot: bool, running: bool
) -> None:
    client = _authenticated_client(client, adapters)
    assert _install_zip(client).status_code == 202
    state = adapters.state.read_apps_state()
    record = state.apps[ZIP_TELEOP_ID]
    adapters.state.write_apps_state(
        replace(
            state,
            apps={
                **state.apps,
                ZIP_TELEOP_ID: replace(
                    record,
                    source=replace(record.source, subdir=subdir),
                    manifest=record.manifest if has_snapshot else None,
                ),
            },
        )
    )

    if running:
        adapters.app_unit.simulate_active_state(ZIP_TELEOP_ID, UnitStatus("active", "running", "success", 0))

    response = client.get(f"/api/v1/apps/{ZIP_TELEOP_ID}")

    assert response.status_code == 200
    assert (response.json()["manifest"] is not None) == has_snapshot
    assert response.json()["description"] == ("d" if has_snapshot else "")
    assert response.json()["translations"] == {}
    assert response.json()["status"] == ("running" if running else "stopped")
    assert response.json()["url"] is None


def test_start_returns_404_for_an_unknown_app(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    response = client.post("/api/v1/apps/does-not-exist/start", headers=CSRF_HEADERS)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "app_not_found"


def test_start_returns_409_venv_missing_when_the_venv_was_never_synced(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)

    response = client.post(f"/api/v1/apps/{ZIP_TELEOP_ID}/start", headers=CSRF_HEADERS)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "venv_missing"


def test_start_returns_202_and_starts_the_unit_once_prechecks_pass(
    client: TestClient, adapters: FakeAdapterBundle, settings: Settings
) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)
    _touch_venv(settings, ZIP_TELEOP_ID)

    response = client.post(f"/api/v1/apps/{ZIP_TELEOP_ID}/start", headers=CSRF_HEADERS)

    assert response.status_code == 202
    assert response.json()["job"]["kind"] == "start"
    assert response.json()["job"]["state"] == "done"
    assert adapters.app_unit.start_calls == [ZIP_TELEOP_ID]


def test_start_returns_409_app_running_naming_the_already_active_app(
    client: TestClient, adapters: FakeAdapterBundle, settings: Settings
) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client, "palmimo-teleop")
    _install_zip(client, "palmimo-other")
    _touch_venv(settings, ZIP_TELEOP_ID)
    _touch_venv(settings, "zip.palmimo-other")
    client.post("/api/v1/apps/zip.palmimo-other/start", headers=CSRF_HEADERS)

    response = client.post(f"/api/v1/apps/{ZIP_TELEOP_ID}/start", headers=CSRF_HEADERS)

    assert response.status_code == 409
    body = response.json()["error"]
    assert body["code"] == "app_running"
    assert body["params"]["running"] == "zip.palmimo-other"


def test_start_job_records_polkit_denied_when_systemd_refuses(
    client: TestClient, adapters: FakeAdapterBundle, settings: Settings
) -> None:
    from palmimo_portal.ports import PolkitDeniedError

    client = _authenticated_client(client, adapters)
    _install_zip(client)
    _touch_venv(settings, ZIP_TELEOP_ID)
    adapters.app_unit.raise_on_start = PolkitDeniedError(f"palmimo-app@{ZIP_TELEOP_ID}.service", "start")

    response = client.post("/api/v1/apps/zip.palmimo-teleop/start", headers=CSRF_HEADERS)

    assert response.status_code == 202
    assert response.json()["job"]["state"] == "failed"
    assert response.json()["job"]["error_code"] == "polkit_denied"


def test_start_job_records_start_failed_with_journal_on_unexpected_unit_error(
    client: TestClient, adapters: FakeAdapterBundle, settings: Settings
) -> None:
    from palmimo_portal.ports import JournalEntry

    client = _authenticated_client(client, adapters)
    _install_zip(client)
    _touch_venv(settings, "zip.palmimo-teleop")
    adapters.app_unit.raise_on_start = RuntimeError("dbus exploded")
    adapters.journal.entries_by_unit["palmimo-app@zip.palmimo-teleop.service"] = [
        JournalEntry(message="boom", timestamp=1.0, invocation_id="inv-1")
    ]

    response = client.post("/api/v1/apps/zip.palmimo-teleop/start", headers=CSRF_HEADERS)

    assert response.status_code == 202
    body = response.json()["job"]
    assert body["state"] == "failed"
    assert body["error_code"] == "start_failed"
    assert "boom" in body["error"]


def test_start_failed_journal_tail_masks_a_registered_secret_value(
    client: TestClient, adapters: FakeAdapterBundle, settings: Settings
) -> None:
    from palmimo_portal.ports import JournalEntry

    client = _authenticated_client(client, adapters)
    _install_zip(client)
    _touch_venv(settings, "zip.palmimo-teleop")
    adapters.app_unit.raise_on_start = RuntimeError("dbus exploded")
    adapters.secrets.set_secret("API_KEY", "sk-supersecret")
    adapters.journal.entries_by_unit["palmimo-app@zip.palmimo-teleop.service"] = [
        JournalEntry(message="using key sk-supersecret to authenticate", timestamp=1.0, invocation_id="inv-1")
    ]

    response = client.post("/api/v1/apps/zip.palmimo-teleop/start", headers=CSRF_HEADERS)

    assert response.status_code == 202
    assert response.json()["job"]["error_code"] == "start_failed"
    line = response.json()["job"]["error"]
    assert "sk-supersecret" not in line
    assert "***" in line


def test_logs_masks_a_registered_secret_value(client: TestClient, adapters: FakeAdapterBundle) -> None:
    from palmimo_portal.ports import JournalEntry

    client = _authenticated_client(client, adapters)
    _install_zip(client)
    adapters.secrets.set_secret("API_KEY", "sk-supersecret")
    adapters.journal.entries_by_unit["palmimo-app@zip.palmimo-teleop.service"] = [
        JournalEntry(message="using key sk-supersecret to authenticate", timestamp=1.0, invocation_id="inv-1")
    ]

    response = client.get("/api/v1/apps/zip.palmimo-teleop/logs")

    [entry] = response.json()["entries"]
    assert "sk-supersecret" not in entry["message"]
    assert "***" in entry["message"]


def test_logs_rejects_a_lines_value_above_the_bound(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)

    response = client.get("/api/v1/apps/zip.palmimo-teleop/logs", params={"lines": 5000})

    assert response.status_code == 422


def test_stop_returns_202_and_stops_the_unit(
    client: TestClient, adapters: FakeAdapterBundle, settings: Settings
) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)
    _touch_venv(settings, "zip.palmimo-teleop")
    client.post("/api/v1/apps/zip.palmimo-teleop/start", headers=CSRF_HEADERS)

    response = client.post("/api/v1/apps/zip.palmimo-teleop/stop", headers=CSRF_HEADERS)

    assert response.status_code == 202
    assert response.json() == {"status": "stopping"}
    assert adapters.app_unit.stop_calls == ["zip.palmimo-teleop"]


def test_stop_returns_404_for_an_unknown_app(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    response = client.post("/api/v1/apps/does-not-exist/stop", headers=CSRF_HEADERS)

    assert response.status_code == 404


def test_put_autostart_persists_the_flag(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)

    response = client.put("/api/v1/apps/zip.palmimo-teleop/autostart", json={"enabled": True}, headers=CSRF_HEADERS)

    assert response.status_code == 200
    assert response.json()["autostart"] is True
    assert adapters.state.read_apps_state().apps["zip.palmimo-teleop"].autostart is True


def test_put_label_sets_the_title_and_keeps_the_id(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)

    response = client.put(f"/api/v1/apps/{ZIP_TELEOP_ID}/label", json={"label": "  Teleop  "}, headers=CSRF_HEADERS)

    assert response.status_code == 200
    assert response.json()["label"] == "Teleop"
    assert response.json()["id"] == ZIP_TELEOP_ID
    assert client.get("/api/v1/apps").json()["apps"][0]["label"] == "Teleop"


def test_put_label_blank_clears_the_label(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)
    client.put(f"/api/v1/apps/{ZIP_TELEOP_ID}/label", json={"label": "Teleop"}, headers=CSRF_HEADERS)

    response = client.put(f"/api/v1/apps/{ZIP_TELEOP_ID}/label", json={"label": "   "}, headers=CSRF_HEADERS)

    assert response.status_code == 200
    assert response.json()["label"] is None
    assert adapters.state.read_apps_state().apps[ZIP_TELEOP_ID].label is None


def test_put_label_is_422_when_too_long(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)

    response = client.put(f"/api/v1/apps/{ZIP_TELEOP_ID}/label", json={"label": "x" * 65}, headers=CSRF_HEADERS)

    assert response.status_code == 422


def test_put_label_is_404_for_an_unknown_app(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    response = client.put("/api/v1/apps/zip.nope/label", json={"label": "x"}, headers=CSRF_HEADERS)

    assert response.status_code == 404


def test_put_autostart_keeps_a_concurrent_job_completion(
    client: TestClient, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)
    _install_zip(client, "other-app")
    target = ZIP_TELEOP_ID
    other = "zip.other-app"
    state = adapters.state.read_apps_state()
    other_record = state.apps[other]
    assert other_record.last_job is not None
    adapters.state.write_apps_state(
        replace(
            state,
            apps={**state.apps, other: replace(other_record, last_job=replace(other_record.last_job, state="failed"))},
        )
    )
    original_read = adapters.state.read_apps_state
    completion_done = threading.Event()
    completion_thread: threading.Thread | None = None

    def complete_job(current: AppsState) -> AppsState:
        record = current.apps[other]
        assert record.last_job is not None
        return replace(
            current, apps={**current.apps, other: replace(record, last_job=replace(record.last_job, state="done"))}
        )

    def read_with_completion() -> AppsState:
        nonlocal completion_thread
        snapshot = original_read()
        if completion_thread is None:

            def complete() -> None:
                try:
                    adapters.state.update_apps_state(complete_job)
                finally:
                    completion_done.set()

            completion_thread = threading.Thread(target=complete)
            completion_thread.start()
            completion_done.wait(timeout=0.5)
        return snapshot

    monkeypatch.setattr(adapters.state, "read_apps_state", read_with_completion)

    response = client.put(f"/api/v1/apps/{target}/autostart", json={"enabled": True}, headers=CSRF_HEADERS)

    assert response.status_code == 200
    assert completion_thread is not None
    completion_thread.join(timeout=5)
    assert not completion_thread.is_alive()
    final = original_read()
    assert final.apps[target].autostart is True
    completed_job = final.apps[other].last_job
    assert completed_job is not None
    assert completed_job.state == "done"


def test_put_source_rejects_a_zip_sourced_app(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)

    response = client.put(
        "/api/v1/apps/zip.palmimo-teleop/source", json={"ref": "v2", "ref_kind": "tag"}, headers=CSRF_HEADERS
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "source_update_git_only"


def test_put_source_updates_ref_for_a_git_sourced_app(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    def seed(dest: Path, url: str, ref: str, ref_kind: str) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "palmimo.toml").write_text('schema = 1\nname = "palmimo-git-app"\ndescription = "d"\ncommand=["run"]\n')
        (dest / "pyproject.toml").write_text("[project]\nname='app'\nversion='0'\n")

    adapters.git.on_clone = seed
    client.post(
        "/api/v1/apps/install",
        json={"source": {"type": "git", "url": "https://example.com/repo", "ref": "main", "ref_kind": "branch"}},
        headers=CSRF_HEADERS,
    )

    response = client.put(
        "/api/v1/apps/git.palmimo-git-app/source", json={"ref": "v2", "ref_kind": "tag"}, headers=CSRF_HEADERS
    )

    assert response.status_code == 200
    record = adapters.state.read_apps_state().apps["git.palmimo-git-app"]
    assert record.source.ref == "v2"
    assert record.source.ref_kind == "tag"


def test_put_source_rejects_a_ref_that_looks_like_a_git_option(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)

    response = client.put(
        "/api/v1/apps/zip.palmimo-teleop/source", json={"ref": "-x", "ref_kind": "tag"}, headers=CSRF_HEADERS
    )

    assert response.status_code == 422


def _mark_job_in_progress(adapters: FakeAdapterBundle, name: str) -> None:
    state = adapters.state.read_apps_state()
    job = AppJob(id="j1", kind="update", state="running", step="fetch", error=None, started_at=0.0, finished_at=None)
    adapters.state.write_apps_state(replace(state, current_job=job, current_job_app=name))


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/v1/apps/zip.palmimo-teleop/params", {"params": {}}),
        ("/api/v1/apps/zip.palmimo-teleop/autostart", {"enabled": True}),
        ("/api/v1/apps/zip.palmimo-teleop/source", {"ref": "v2", "ref_kind": "tag"}),
    ],
)
def test_settings_write_refused_while_a_job_targets_the_app(
    client: TestClient, adapters: FakeAdapterBundle, path: str, body: dict
) -> None:
    # stale snapshot (params/autostart), or a stale write during a delete could resurrect the
    # app entirely.
    client = _authenticated_client(client, adapters)
    _install_zip(client)
    _mark_job_in_progress(adapters, "zip.palmimo-teleop")

    response = client.put(path, json=body, headers=CSRF_HEADERS)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "app_job_in_progress"


def test_logs_returns_journal_permission_when_unreadable(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client)
    adapters.journal.readable = False

    response = client.get("/api/v1/apps/zip.palmimo-teleop/logs")

    assert response.status_code == 200
    assert response.json()["unavailable"] == "journal_permission"


def test_logs_returns_404_for_an_unknown_app(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    response = client.get("/api/v1/apps/does-not-exist/logs")

    assert response.status_code == 404


def test_logs_pages_with_a_cursor(client: TestClient, adapters: FakeAdapterBundle) -> None:
    from palmimo_portal.ports import JournalEntry

    client = _authenticated_client(client, adapters)
    _install_zip(client)
    unit = "palmimo-app@zip.palmimo-teleop.service"
    adapters.journal.entries_by_unit[unit] = [
        JournalEntry(message=f"line {i}", timestamp=float(i), invocation_id="inv-1") for i in range(5)
    ]

    first = client.get("/api/v1/apps/zip.palmimo-teleop/logs", params={"lines": 2})
    assert [entry["message"] for entry in first.json()["entries"]] == ["line 0", "line 1"]
    cursor = first.json()["next_cursor"]
    assert cursor is not None

    second = client.get("/api/v1/apps/zip.palmimo-teleop/logs", params={"lines": 2, "cursor": cursor})
    assert [entry["message"] for entry in second.json()["entries"]] == ["line 2", "line 3"]


_INV_1 = "1" * 32
_INV_2 = "2" * 32


def test_logs_filters_by_invocation(client: TestClient, adapters: FakeAdapterBundle) -> None:
    from palmimo_portal.ports import JournalEntry

    client = _authenticated_client(client, adapters)
    _install_zip(client)
    unit = "palmimo-app@zip.palmimo-teleop.service"
    adapters.journal.entries_by_unit[unit] = [
        JournalEntry(message="old", timestamp=1.0, invocation_id=_INV_1),
        JournalEntry(message="new", timestamp=2.0, invocation_id=_INV_2),
    ]

    response = client.get("/api/v1/apps/zip.palmimo-teleop/logs", params={"invocation": _INV_2})

    assert [entry["message"] for entry in response.json()["entries"]] == ["new"]
    assert response.json()["invocations"] == [
        {"id": _INV_2, "started_at": 2.0},
        {"id": _INV_1, "started_at": 1.0},
    ]


def test_logs_rejects_a_malformed_invocation_id(client: TestClient, adapters: FakeAdapterBundle) -> None:
    # journal.py builds a journalctl match expression directly from this value -- a shape check
    # here is the only guard against a hand-crafted, non-invocation-id string reaching it.
    client = _authenticated_client(client, adapters)
    _install_zip(client)

    response = client.get("/api/v1/apps/zip.palmimo-teleop/logs", params={"invocation": "not-an-invocation-id"})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_invocation"


def test_logs_lists_a_previous_invocation_once_the_current_run_exceeds_the_page(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    from palmimo_portal.ports import JournalEntry

    client = _authenticated_client(client, adapters)
    _install_zip(client)
    unit = "palmimo-app@zip.palmimo-teleop.service"
    adapters.journal.entries_by_unit[unit] = [
        JournalEntry(message="old", timestamp=1.0, invocation_id=_INV_1),
        *(JournalEntry(message=f"new-{i}", timestamp=float(i + 2), invocation_id=_INV_2) for i in range(5)),
    ]

    # A page starting past the old run's one entry returns only current-run lines --
    # `invocations` must still surface the old run, not just whatever this page's own entries carry.
    response = client.get("/api/v1/apps/zip.palmimo-teleop/logs", params={"lines": 3, "cursor": "1"})

    assert [entry["message"] for entry in response.json()["entries"]] == ["new-0", "new-1", "new-2"]
    assert response.json()["invocations"] == [
        {"id": _INV_2, "started_at": 2.0},
        {"id": _INV_1, "started_at": 1.0},
    ]


def test_app_translations_survive_zip_preview_install_and_detail(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)
    translations = {
        "ja": {"description": "Translated app", "env.TOKEN": "Translated key", "params.port": "Translated port"}
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "palmimo.toml",
            'schema=1\nname="localized"\ndescription="Original"\ncommand=["run"]\n[env.TOKEN]\ndescription="Key"\n[params.port]\ntype="int"\ndefault=8000\ndescription="Port"\n',
        )
        archive.writestr("palmimo.toml.i18n.json", json.dumps({"schema": 1, "translations": translations}))
        archive.writestr("pyproject.toml", "[project]\nname='app'\nversion='0'\n")
    files = {"file": ("app.zip", buffer.getvalue(), "application/zip")}
    preview = client.post("/api/v1/apps/preview", files=files, headers=CSRF_HEADERS)
    assert preview.status_code == 200
    assert preview.json()["translations"] == translations
    installed = client.post("/api/v1/apps/install", files=files, headers=CSRF_HEADERS)
    assert installed.status_code == 202
    detail = client.get("/api/v1/apps/zip.localized")
    assert detail.status_code == 200
    assert detail.json()["translations"] == translations
    assert detail.json()["description"] == "Original"
    assert detail.json()["params"] == {}
    assert detail.json()["manifest"]["params"][0]["default"] == 8000


def _install_zip_with_required_key(client: TestClient, name: str = "keyed") -> httpx.Response:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "palmimo.toml",
            f'schema = 1\nname = "{name}"\ndescription = "d"\ncommand = ["run"]\n'
            '[env.API_KEY]\ndescription = "key"\n[env.LOG_LEVEL]\ndescription = "level"\nrequired = false\n',
        )
        archive.writestr("pyproject.toml", "[project]\nname='app'\nversion='0'\n")
    return client.post(
        "/api/v1/apps/install", files={"file": ("app.zip", buffer.getvalue(), "application/zip")}, headers=CSRF_HEADERS
    )


def test_list_apps_reports_a_required_key_with_no_binding_as_missing(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip_with_required_key(client)

    apps = client.get("/api/v1/apps").json()["apps"]

    assert apps[0]["missing_env"] == ["API_KEY"]


def test_missing_env_clears_once_the_required_key_is_bound(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip_with_required_key(client)
    adapters.secrets.set_secret("MY_KEY", "value")
    adapters.secrets.write_bindings("zip.keyed", {"API_KEY": "MY_KEY"})

    assert client.get("/api/v1/apps").json()["apps"][0]["missing_env"] == []
    assert client.get("/api/v1/apps/zip.keyed").json()["missing_env"] == []


def test_put_default_app_turns_autostart_on_for_that_app_only(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client, "app-a")
    _install_zip(client, "app-b")
    client.put("/api/v1/apps/zip.app-a/autostart", json={"enabled": True}, headers=CSRF_HEADERS)

    response = client.put("/api/v1/apps/default", json={"id": "zip.app-b"}, headers=CSRF_HEADERS)

    assert response.json() == {"default_app": "zip.app-b"}
    apps = adapters.state.read_apps_state().apps
    assert (apps["zip.app-a"].autostart, apps["zip.app-b"].autostart) == (False, True)
    assert client.get("/api/v1/apps").json()["default_app"] == "zip.app-b"


def test_put_default_app_null_clears_every_autostart_flag(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client, "app-a")
    client.put("/api/v1/apps/default", json={"id": "zip.app-a"}, headers=CSRF_HEADERS)

    response = client.put("/api/v1/apps/default", json={"id": None}, headers=CSRF_HEADERS)

    assert response.json() == {"default_app": None}
    assert adapters.state.read_apps_state().apps["zip.app-a"].autostart is False


def test_put_default_app_is_404_for_an_unknown_app(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)

    response = client.put("/api/v1/apps/default", json={"id": "zip.nope"}, headers=CSRF_HEADERS)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "app_not_found"


def _mark_broken(adapters: FakeAdapterBundle, app_id: str) -> None:
    state = adapters.state.read_apps_state()
    adapters.state.write_apps_state(
        dataclasses.replace(
            state,
            apps={**state.apps, app_id: dataclasses.replace(state.apps[app_id], broken_reason="venv_missing")},
        )
    )


def test_put_default_app_is_409_for_a_broken_app_and_keeps_the_current_default(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client, "app-a")
    _install_zip(client, "app-b")
    client.put("/api/v1/apps/default", json={"id": "zip.app-a"}, headers=CSRF_HEADERS)
    _mark_broken(adapters, "zip.app-b")

    response = client.put("/api/v1/apps/default", json={"id": "zip.app-b"}, headers=CSRF_HEADERS)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "app_broken"
    apps = adapters.state.read_apps_state().apps
    assert (apps["zip.app-a"].autostart, apps["zip.app-b"].autostart) == (True, False)


def test_deprecated_autostart_enable_is_409_for_a_broken_app(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client, "app-a")
    _mark_broken(adapters, "zip.app-a")

    response = client.put("/api/v1/apps/zip.app-a/autostart", json={"enabled": True}, headers=CSRF_HEADERS)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "app_broken"
    assert adapters.state.read_apps_state().apps["zip.app-a"].autostart is False


def test_list_apps_reports_no_conflict_when_the_other_autostart_app_is_broken(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client, "app-a")
    _install_zip(client, "app-b")
    state = adapters.state.read_apps_state()
    adapters.state.write_apps_state(
        dataclasses.replace(
            state, apps={name: dataclasses.replace(record, autostart=True) for name, record in state.apps.items()}
        )
    )
    _mark_broken(adapters, "zip.app-a")

    body = client.get("/api/v1/apps").json()

    assert body["default_app"] == "zip.app-b"
    assert body["autostart_conflict"] == []


def test_list_apps_reports_an_autostart_conflict_when_several_apps_auto_start(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client, "app-a")
    _install_zip(client, "app-b")
    state = adapters.state.read_apps_state()
    adapters.state.write_apps_state(
        dataclasses.replace(
            state, apps={name: dataclasses.replace(record, autostart=True) for name, record in state.apps.items()}
        )
    )

    body = client.get("/api/v1/apps").json()

    assert body["default_app"] is None
    assert body["autostart_conflict"] == ["zip.app-a", "zip.app-b"]


def test_deprecated_autostart_enable_keeps_at_most_one_app_on(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    _install_zip(client, "app-a")
    _install_zip(client, "app-b")

    client.put("/api/v1/apps/zip.app-a/autostart", json={"enabled": True}, headers=CSRF_HEADERS)
    client.put("/api/v1/apps/zip.app-b/autostart", json={"enabled": True}, headers=CSRF_HEADERS)

    apps = adapters.state.read_apps_state().apps
    assert (apps["zip.app-a"].autostart, apps["zip.app-b"].autostart) == (False, True)


@pytest.mark.parametrize(
    ("need", "desired", "body", "accepted"),
    [
        ("2", 1, None, False),
        ("2", 1, {}, False),
        ("2", 1, {"confirm_display_firmware_switch": False}, False),
        ("2", 1, {"confirm_display_firmware_switch": True}, True),
        ("2", 2, None, True),
        ("2", None, None, False),
        ("none", 1, None, True),
    ],
)
def test_start_requires_confirmation_when_the_firmware_stage_can_write(
    client: TestClient,
    app: FastAPI,
    adapters: FakeAdapterBundle,
    settings: Settings,
    need: DisplayFirmwareNeed,
    desired: Literal[1, 2] | None,
    body: dict[str, bool] | None,
    accepted: bool,
) -> None:
    client = _authenticated_client(client, adapters)
    assert _install_zip(client).status_code == 202
    _touch_venv(settings, ZIP_TELEOP_ID)
    state = adapters.state.read_apps_state()
    record = state.apps[ZIP_TELEOP_ID]
    assert record.manifest is not None
    record = replace(record, manifest={**record.manifest, "devices": ["motor_display"]})
    before = replace(state, apps={**state.apps, ZIP_TELEOP_ID: record})
    adapters.state.write_apps_state(before)
    adapters.app_environment.display_firmware_need = need
    selection = DisplayFirmwareSelection(desired, "app-start") if desired is not None else None
    adapters.platform.display_firmware_selection = selection
    generation = app.state.deferred_startup.generation()
    firmware_calls = adapters.platform.display_firmware_calls
    desire_calls = list(adapters.platform.desire_display_firmware_calls)

    response = client.post(f"/api/v1/apps/{ZIP_TELEOP_ID}/start", json=body, headers=CSRF_HEADERS)

    if accepted:
        assert response.status_code == 202
        assert response.json()["job"]["state"] == "done"
        assert adapters.app_unit.start_calls == [ZIP_TELEOP_ID]
    else:
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "display_firmware_switch_unconfirmed"
        assert adapters.platform.read_display_firmware_selection() == selection
        assert adapters.platform.desire_display_firmware_calls == desire_calls
        assert adapters.platform.display_firmware_calls == firmware_calls
        assert adapters.state.read_apps_state() == before
        assert app.state.deferred_startup.generation() == generation
        assert not adapters.app_unit.start_calls
        with adapters.state.lock_apps(), adapters.state.lock_run():
            pass


@pytest.mark.parametrize("outcome", ["done", "failed", "interrupted"])
def test_start_reads_terminal_job_and_repairs_a_stale_running_entry(
    client: TestClient,
    app: FastAPI,
    adapters: FakeAdapterBundle,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    client = _authenticated_client(client, adapters)
    assert _install_zip(client).status_code == 202
    assert _install_zip(client, "next").status_code == 202
    _touch_venv(settings, ZIP_TELEOP_ID)
    _touch_venv(settings, "zip.next")
    url = f"/api/v1/apps/{ZIP_TELEOP_ID}"
    if outcome == "interrupted":
        from palmimo_portal.core.apps_start_job import StartJobRunner

        app.state.start_job_runner = StartJobRunner(
            replace(app.state.start_deps, now=adapters.clock.monotonic), run_in_thread=False
        )
        adapters.clock.monotonic_value = 100
        job_id = "abandoned-start"
        adapters.state.update_apps_state(
            lambda state: replace(
                state,
                current_job=AppJob(job_id, "start", "running", "launch", None, 0, None),
                current_job_app=ZIP_TELEOP_ID,
            )
        )
    else:
        original_update = adapters.state.update_apps_state

        def update(fn: Callable[[AppsState], AppsState]) -> AppsState:
            def apply(state: AppsState) -> AppsState:
                updated = fn(state)
                if state.current_job is not None and updated.current_job is None:
                    raise OSError("ledger unavailable")
                return updated

            return original_update(apply)

        with monkeypatch.context() as patch:
            patch.setattr(adapters.state, "update_apps_state", update)
            if outcome == "failed":
                patch.setattr(adapters.app_unit, "raise_on_start", RuntimeError("launch failed"))
            response = client.post(f"{url}/start", headers=CSRF_HEADERS)
            assert response.status_code == 202
            job_id = response.json()["job"]["id"]

    assert adapters.state.read_apps_state().current_job is not None
    if outcome == "done":
        adapters.app_unit.simulate_active_state(ZIP_TELEOP_ID, UnitStatus("active", "running", "success", 0))
    result = client.get(f"/api/v1/apps/jobs/{job_id}")
    assert result.status_code == 200
    assert result.json()["state"] == ("done" if outcome == "done" else "failed")
    assert (
        result.json()["error_code"] == {"done": None, "failed": "start_failed", "interrupted": "interrupted"}[outcome]
    )
    if outcome == "interrupted":
        adapters.clock.monotonic_value = 150
        assert result.json()["finished_at"] == 100
        assert client.get(f"/api/v1/apps/jobs/{job_id}").json()["finished_at"] == 100

    summary = next(app for app in client.get("/api/v1/apps").json()["apps"] if app["id"] == ZIP_TELEOP_ID)
    assert summary["status"] == ("running" if outcome == "done" else "stopped")
    assert summary["last_job"]["id"] == job_id
    assert summary["last_job"]["state"] == result.json()["state"]
    autostart = client.put(f"{url}/autostart", json={"enabled": False}, headers=CSRF_HEADERS)
    assert autostart.status_code == 200
    assert autostart.json()["last_job"]["id"] == job_id
    assert autostart.json()["last_job"]["state"] == result.json()["state"]

    if outcome == "done":
        assert client.post(f"{url}/stop", headers=CSRF_HEADERS).status_code == 202
    next_start = "/api/v1/apps/zip.next/start"
    with monkeypatch.context() as patch:

        def fail_write(fn: Callable[[AppsState], AppsState]) -> AppsState:
            raise OSError("ledger still unavailable")

        patch.setattr(adapters.state, "update_apps_state", fail_write)
        assert client.post(next_start, headers=CSRF_HEADERS).json()["error"]["code"] == "start_failed"
        assert client.get(f"/api/v1/apps/jobs/{job_id}").json()["state"] == result.json()["state"]

    follow_up = client.post(next_start, headers=CSRF_HEADERS)
    assert follow_up.status_code == 202
    assert follow_up.json()["job"]["state"] == "done"
    repaired = adapters.state.read_apps_state().apps[ZIP_TELEOP_ID].last_job
    assert repaired is not None and repaired.id == job_id and repaired.state == result.json()["state"]
    assert repaired.finished_at == result.json()["finished_at"]


@pytest.mark.parametrize("operation", ["display-firmware", "wifi-setup", "update", "install", "delete"])
def test_failed_start_job_write_is_repaired_before_other_app_operations(
    client: TestClient,
    app: FastAPI,
    adapters: FakeAdapterBundle,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    operation: Literal["display-firmware", "wifi-setup", "update", "install", "delete"],
) -> None:
    from palmimo_portal.core.display_firmware import restore_preempted_app
    from palmimo_portal.core.wifi_setup import WifiSetupApps

    client = _authenticated_client(client, adapters)
    assert _install_zip(client).status_code == 202
    _touch_venv(settings, ZIP_TELEOP_ID)
    if operation == "update":

        def seed(dest: Path, url: str, ref: str, ref_kind: str) -> None:
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "palmimo.toml").write_text('schema=1\nname="next"\ndescription="d"\ncommand=["run"]\n')
            (dest / "pyproject.toml").write_text('[project]\nname="next"\nversion="0"\n')

        adapters.git.on_clone = seed
        installed = client.post(
            "/api/v1/apps/install",
            json={"source": {"type": "git", "url": "https://example.com/repo", "ref": "main", "ref_kind": "branch"}},
            headers=CSRF_HEADERS,
        )
        assert installed.json()["job"]["state"] == "done"
    elif operation == "delete":
        assert _install_zip(client, "next").status_code == 202

    original_update = adapters.state.update_apps_state

    def update(fn: Callable[[AppsState], AppsState]) -> AppsState:
        def apply(state: AppsState) -> AppsState:
            updated = fn(state)
            if state.current_job is not None and updated.current_job is None:
                raise OSError("ledger unavailable")
            return updated

        return original_update(apply)

    with monkeypatch.context() as patch:
        patch.setattr(adapters.state, "update_apps_state", update)
        patch.setattr(adapters.app_unit, "raise_on_start", RuntimeError("launch failed"))
        response = client.post(f"/api/v1/apps/{ZIP_TELEOP_ID}/start", headers=CSRF_HEADERS)
        assert response.status_code == 202
        job_id = response.json()["job"]["id"]

    if operation in {"display-firmware", "wifi-setup"}:
        adapters.state.write_preempted_app(PreemptedApp(ZIP_TELEOP_ID, operation))
        adapters.app_unit.start_calls.clear()
        if operation == "display-firmware":
            restore_preempted_app(app.state.start_deps)
        else:
            assert WifiSetupApps(app.state.start_deps, hostname="robot").restore(hold=False)
        assert adapters.state.read_preempted_app() is None
        assert adapters.app_unit.start_calls == [ZIP_TELEOP_ID]
    elif operation == "update":
        response = client.post("/api/v1/apps/git.next/update", headers=CSRF_HEADERS)
        assert response.status_code == 202
        assert response.json()["job"]["state"] == "done"
    elif operation == "install":
        assert _install_zip(client, "next").json()["job"]["state"] == "done"
    else:
        response = client.delete("/api/v1/apps/zip.next", headers=CSRF_HEADERS)
        assert response.status_code == 202
        assert response.json()["job"]["state"] == "done"

    state = adapters.state.read_apps_state()
    assert state.current_job is None
    terminal = state.apps[ZIP_TELEOP_ID].last_job
    assert terminal is not None and terminal.id == job_id and terminal.error_code == "start_failed"


@pytest.mark.usefixtures("directory_app_data")
@pytest.mark.parametrize("data_becomes_unavailable", [False, True])
def test_start_job_exposes_firmware_progress_and_blocks_power_until_finished(
    client: TestClient,
    app: FastAPI,
    adapters: FakeAdapterBundle,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    data_becomes_unavailable: bool,
) -> None:
    from palmimo_portal.core.apps_start_job import StartJobRunner
    from palmimo_portal.ports import DisplayFirmwareResult

    _join_app_data_sweep()
    client = _authenticated_client(client, adapters)
    _install_zip(client)
    _touch_venv(settings, ZIP_TELEOP_ID)
    data = settings.app_data_dir / ZIP_TELEOP_ID
    data.parent.mkdir()
    record = adapters.state.read_apps_state().apps[ZIP_TELEOP_ID]
    assert record.manifest is not None
    record = replace(record, manifest={**record.manifest, "devices": ["motor_display"]})
    adapters.state.write_apps_state(AppsState(apps={ZIP_TELEOP_ID: record}))
    adapters.app_environment.display_firmware_need = "2"
    entered, release = threading.Event(), threading.Event()

    def ensure() -> DisplayFirmwareResult:
        entered.set()
        assert release.wait(5)
        return DisplayFirmwareResult("absent")

    monkeypatch.setattr(adapters.platform, "ensure_display_firmware", ensure)
    runner = StartJobRunner(app.state.start_deps)
    app.state.start_job_runner = runner
    response = client.post(f"/api/v1/apps/{ZIP_TELEOP_ID}/start", headers=CSRF_HEADERS)
    try:
        assert response.status_code == 202
        assert entered.wait(2)
        assert data.is_dir()
        if data_becomes_unavailable:
            data.rmdir()
            data.touch()
        job_id = response.json()["job"]["id"]
        job = client.get(f"/api/v1/apps/jobs/{job_id}").json()
        assert job["kind"] == "start" and job["step"] == "firmware" and job["state"] == "running"
        assert client.get("/api/v1/apps").json()["apps"][0]["status"] == "starting"
        for operation in ("reboot", "shutdown"):
            result = client.post(f"/api/v1/system/{operation}", headers=CSRF_HEADERS)
            assert result.status_code == 409
            assert result.json()["error"]["code"] == "platform_update_in_progress"
        assert client.post(f"/api/v1/apps/{ZIP_TELEOP_ID}/stop", headers=CSRF_HEADERS).status_code == 409
    finally:
        release.set()
        deadline = time.monotonic() + 3
        while runner.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
    assert not runner.is_alive()
    job = client.get(f"/api/v1/apps/jobs/{job_id}").json()
    if data_becomes_unavailable:
        assert job["state"] == "failed" and job["error_code"] == "app_data_unavailable"
        assert not adapters.app_unit.start_calls
    else:
        assert job["state"] == "done" and job["warning"] == "absent"
        assert data.is_dir()
    assert client.post("/api/v1/system/reboot", headers=CSRF_HEADERS).status_code == 200


def test_start_refuses_data_repair_failure_before_releasing_display(
    client: TestClient, app: FastAPI, adapters: FakeAdapterBundle, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from palmimo_portal.core.apps_start_job import StartJobRunner

    _join_app_data_sweep()
    client = _authenticated_client(client, adapters)
    _install_zip(client)
    _touch_venv(settings, ZIP_TELEOP_ID)
    record = adapters.state.read_apps_state().apps[ZIP_TELEOP_ID]
    assert record.manifest is not None
    record = replace(record, manifest={**record.manifest, "devices": ["motor_display"]})
    adapters.state.write_apps_state(AppsState(apps={ZIP_TELEOP_ID: record}))
    adapters.app_environment.display_firmware_need = "1"
    released: list[list[str]] = []
    app.state.start_job_runner = StartJobRunner(
        replace(app.state.start_deps, before_start=released.append), run_in_thread=False
    )
    firmware_requests = list(adapters.platform.desire_display_firmware_calls)
    firmware_checks = adapters.platform.display_firmware_calls

    def prepare(path: Path, *, repair: bool) -> None:
        if repair:
            raise PermissionError(errno.EPERM, "permission denied", path)

    monkeypatch.setattr(app.state.apps_job_context.app_data_port, "prepare", prepare)
    response = client.post(
        f"/api/v1/apps/{ZIP_TELEOP_ID}/start",
        json={"confirm_display_firmware_switch": True},
        headers=CSRF_HEADERS,
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "app_data_unavailable"
    assert not released
    assert adapters.platform.desire_display_firmware_calls == firmware_requests
    assert adapters.platform.display_firmware_calls == firmware_checks
    assert not adapters.app_unit.start_calls
    assert adapters.state.read_apps_state().apps[ZIP_TELEOP_ID].last_job == record.last_job


@pytest.mark.parametrize("endpoint", ["preview", "install"])
def test_unsupported_manifest_schema_is_reported_to_api_clients(
    client: TestClient, adapters: FakeAdapterBundle, endpoint: str
) -> None:
    client = _authenticated_client(client, adapters)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("palmimo.toml", 'schema = 3\nname = "palmimo-teleop"\ndescription = "d"\ncommand = ["run"]\n')
        archive.writestr("pyproject.toml", "[project]\nname='app'\nversion='0'\n")

    response = client.post(
        f"/api/v1/apps/{endpoint}", files={"file": ("app.zip", buffer.getvalue())}, headers=CSRF_HEADERS
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "manifest_schema_unsupported"


def test_update_job_reports_unsupported_manifest_schema(client: TestClient, adapters: FakeAdapterBundle) -> None:
    client = _authenticated_client(client, adapters)
    assert _install_zip(client).status_code == 202
    state = adapters.state.read_apps_state()
    record = state.apps[ZIP_TELEOP_ID]
    record = replace(
        record, source=replace(record.source, type="git", url="https://example.com/repo", ref="main", ref_kind="branch")
    )
    adapters.state.write_apps_state(replace(state, apps={ZIP_TELEOP_ID: record}))

    def seed(dest: Path, url: str, ref: str, ref_kind: str) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "palmimo.toml").write_text('schema=3\nname="palmimo-teleop"\ndescription="d"\ncommand=["run"]\n')
        (dest / "pyproject.toml").write_text("[project]\nname='app'\nversion='0'\n")

    adapters.git.on_clone = seed
    response = client.post(f"/api/v1/apps/{ZIP_TELEOP_ID}/update", headers=CSRF_HEADERS)

    assert response.status_code == 202
    assert response.json()["job"]["state"] == "failed"
    assert response.json()["job"]["error_code"] == "manifest_schema_unsupported"


@pytest.mark.parametrize("suffix", ["json", "png", "jpg", "gif"])
@pytest.mark.parametrize("condition", ["valid", "missing", "symlink", "parent-symlink", "oversized", "undeclared"])
def test_app_asset_source_serves_only_bounded_declared_regular_files(
    client: TestClient, app: FastAPI, adapters: FakeAdapterBundle, settings: Settings, suffix: str, condition: str
) -> None:
    from palmimo_portal.adapters.display_assets import AppEnvironment

    client = _authenticated_client(client, adapters)
    assert _install_zip(client).status_code == 202
    state = adapters.state.read_apps_state()
    manifest = parse_manifest(
        'schema = 2\nname = "palmimo-teleop"\ndescription = "d"\ncommand = ["run"]\n'
        f'[assets.wave]\nfile = "faces/wave.{suffix}"\ndescription = "Wave"\n'
    )
    record = replace(state.apps[ZIP_TELEOP_ID], manifest=manifest_snapshot(manifest))
    adapters.state.write_apps_state(replace(state, apps={ZIP_TELEOP_ID: record}))
    project = settings.apps_dir / ZIP_TELEOP_ID
    faces = project / "faces"
    faces.mkdir()
    asset = faces / f"wave.{suffix}"
    content = b'{"v":"test"}' if suffix == "json" else b"image"
    outside = settings.apps_dir / f"outside.{suffix}"
    outside.write_bytes(content)
    if condition == "parent-symlink":
        faces.rmdir()
        faces.symlink_to(settings.apps_dir, target_is_directory=True)
        (settings.apps_dir / asset.name).write_bytes(content)
    elif condition == "symlink":
        asset.symlink_to(outside)
    elif condition != "missing":
        asset.write_bytes(b"x" * (16 * 1024 * 1024 + 1) if condition == "oversized" else content)
    app.state.apps_job_context.app_environment = AppEnvironment()
    name = "unknown" if condition == "undeclared" else "wave"

    response = client.get(f"/api/v1/apps/{ZIP_TELEOP_ID}/assets/{name}/source")

    assert response.status_code == (200 if condition == "valid" else 404)
    if condition == "valid":
        assert response.content == content
        assert (
            response.headers["content-type"]
            == {"json": "application/json", "png": "image/png", "jpg": "image/jpeg", "gif": "image/gif"}[suffix]
        )


def _set_platform_version(adapters: FakeAdapterBundle, version: int) -> None:
    installed = adapters.platform.installed
    assert installed is not None
    adapters.platform.installed = replace(installed, version=version)


@pytest.mark.usefixtures("directory_app_data")
@pytest.mark.parametrize("required_platform_version", [APP_DATA_PLATFORM_VERSION - 1])
@pytest.mark.parametrize("initial", ["missing", "wrong_mode", "old_platform", "symlink", "wrong_owner", "file"])
def test_start_prepares_app_data_on_supported_platforms(
    client: TestClient, adapters: FakeAdapterBundle, settings: Settings, monkeypatch: pytest.MonkeyPatch, initial: str
) -> None:
    _join_app_data_sweep()
    client = _authenticated_client(client, adapters)
    assert _install_zip(client).json()["job"]["state"] == "done"
    _touch_venv(settings, ZIP_TELEOP_ID)
    data = settings.app_data_dir / ZIP_TELEOP_ID
    _set_platform_version(adapters, 13 if initial == "old_platform" else 14)
    if initial != "old_platform":
        data.parent.mkdir()
    if initial in {"wrong_mode", "wrong_owner"}:
        data.mkdir(mode=0o700)
    if initial == "symlink":
        data.symlink_to(settings.apps_dir / ZIP_TELEOP_ID, target_is_directory=True)
    if initial == "wrong_owner":
        monkeypatch.setattr("palmimo_portal.adapters.app_data.getuid", lambda: data.lstat().st_uid + 1)
    if initial == "file":
        data.touch()

    response = client.post(f"/api/v1/apps/{ZIP_TELEOP_ID}/start", headers=CSRF_HEADERS)

    if initial in {"symlink", "wrong_owner", "file"}:
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "app_data_unavailable"
        assert not adapters.app_unit.start_calls
        assert ZIP_TELEOP_ID not in adapters.run_dir.written
    else:
        assert response.status_code == 202
        assert adapters.app_unit.start_calls == [ZIP_TELEOP_ID]
        if initial == "old_platform":
            assert not settings.app_data_dir.exists()
            assert not settings.app_data_trash_dir.exists()
        else:
            assert data.is_dir()
            mode = stat.S_IMODE(data.stat().st_mode)
            assert mode & 0o777 == 0o770
            if sys.platform == "linux":
                assert mode & stat.S_ISGID
            assert data.stat().st_uid == os.getuid()


def _join_app_data_sweep() -> None:
    for thread in threading.enumerate():
        if thread.name == "palmimo-app-data-sweep":
            thread.join(timeout=5)
            assert not thread.is_alive()


@pytest.mark.parametrize("cleanup_still_fails", [True, False])
def test_reinstall_does_not_inherit_bindings_after_delete_cleanup_fails(
    client: TestClient,
    adapters: FakeAdapterBundle,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_still_fails: bool,
) -> None:
    client = _authenticated_client(client, adapters)
    assert _install_zip_with_required_key(client).json()["job"]["state"] == "done"
    app_id = "zip.keyed"
    adapters.secrets.set_secret("MY_KEY", "old-value")
    adapters.secrets.write_bindings(app_id, {"API_KEY": "MY_KEY"})

    def fail(app: str) -> None:
        raise OSError("bindings cleanup failed")

    with monkeypatch.context() as patch:
        patch.setattr(adapters.secrets, "delete_bindings", fail)
        deleted = client.delete(f"/api/v1/apps/{app_id}", headers=CSRF_HEADERS).json()["job"]
        assert deleted["state"] == "done"
        assert deleted["error"]
        assert app_id not in adapters.state.read_apps_state().apps
        if cleanup_still_fails:
            assert _install_zip_with_required_key(client).json()["job"]["state"] == "failed"
            assert app_id not in adapters.state.read_apps_state().apps
            return

    assert _install_zip_with_required_key(client).json()["job"]["state"] == "done"
    _touch_venv(settings, app_id)
    response = client.post(f"/api/v1/apps/{app_id}/start", headers=CSRF_HEADERS)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "env_unbound"
    assert app_id not in adapters.run_dir.written


@pytest.mark.usefixtures("directory_app_data")
@pytest.mark.parametrize("sweep", ["app_data", "app_code"])
def test_startup_sweeps_preserve_installed_apps_when_the_first_ledger_read_fails(
    app: FastAPI,
    adapters: FakeAdapterBundle,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sweep: str,
) -> None:
    with TestClient(app) as client:
        _join_app_data_sweep()
        _authenticated_client(client, adapters)
        assert _install_zip(client).json()["job"]["state"] == "done"
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    store = JsonFileStateStore(state_dir)
    store.write_apps_state(adapters.state.read_apps_state())
    ctx = replace(app.state.apps_job_context, state=store)
    _set_platform_version(adapters, APP_DATA_PLATFORM_VERSION)
    data = settings.app_data_dir / ZIP_TELEOP_ID
    data.mkdir(parents=True)
    settings.app_data_trash_dir.mkdir()
    read_text = Path.read_text
    ledger_reads = 0

    def read_once_unavailable(path: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal ledger_reads
        if path == state_dir / "apps.json":
            ledger_reads += 1
            if ledger_reads == 1:
                raise PermissionError(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_once_unavailable)
    if sweep == "app_data":
        sweep_app_data(ctx)
        assert data.is_dir()
    else:
        monkeypatch.setattr(app.state, "adapters", replace(app.state.adapters, state=store))
        with TestClient(app):
            _join_app_data_sweep()
        assert (settings.apps_dir / ZIP_TELEOP_ID).is_dir()

    assert ZIP_TELEOP_ID in store.read_apps_state().apps


@pytest.mark.usefixtures("directory_app_data")
def test_asset_data_sweep_skips_registered_apps_without_locking(
    app: FastAPI, client: TestClient, adapters: FakeAdapterBundle, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _join_app_data_sweep()
    _authenticated_client(client, adapters)
    assert _install_zip(client).json()["job"]["state"] == "done"
    data = settings.app_data_dir / ZIP_TELEOP_ID
    data.mkdir(parents=True)

    def unexpected_lock() -> AbstractContextManager[None]:
        pytest.fail("Registered app data must not acquire apps.lock")

    monkeypatch.setattr(adapters.state, "lock_apps", unexpected_lock)
    sweep_app_data(app.state.apps_job_context)
    assert data.is_dir()


def test_fake_reset_preserves_files_at_configured_app_data_paths(
    client: TestClient, adapters: FakeAdapterBundle, settings: Settings
) -> None:
    _join_app_data_sweep()
    client = _authenticated_client(client, adapters)
    assert _install_zip(client).json()["job"]["state"] == "done"
    _set_platform_version(adapters, APP_DATA_PLATFORM_VERSION)
    data = settings.app_data_dir / ZIP_TELEOP_ID / "keep"
    trash = settings.app_data_trash_dir / "old" / "keep"
    for path in (data, trash):
        path.parent.mkdir(parents=True)
        path.write_text("keep")

    response = client.post("/api/v1/apps/reset", headers=CSRF_HEADERS)

    assert response.status_code == 202
    assert data.is_file()
    assert trash.is_file()


@pytest.mark.usefixtures("directory_app_data")
@pytest.mark.parametrize("root", ["missing", "read_only", "writable"])
def test_app_data_precheck_requires_a_writable_root_when_app_directory_is_missing(
    client: TestClient, adapters: FakeAdapterBundle, settings: Settings, root: str
) -> None:
    _join_app_data_sweep()
    client = _authenticated_client(client, adapters)
    assert _install_zip(client).json()["job"]["state"] == "done"
    _touch_venv(settings, ZIP_TELEOP_ID)
    if root != "missing":
        settings.app_data_dir.mkdir(mode=0o555 if root == "read_only" else 0o755)
    try:
        response = client.get(f"/api/v1/apps/{ZIP_TELEOP_ID}/diagnostics")

        assert response.status_code == 200
        expected = "ok" if root == "writable" else "code=app_data_unavailable"
        assert f"[precheck]\n{expected}\n" in response.text
        assert not (settings.app_data_dir / ZIP_TELEOP_ID).exists()
    finally:
        if root == "read_only":
            settings.app_data_dir.chmod(0o755)


@pytest.mark.usefixtures("directory_app_data")
@pytest.mark.parametrize("operation", ["delete", "reset", "startup", "reinstall"])
@pytest.mark.parametrize("required_platform_version", [APP_DATA_PLATFORM_VERSION - 1])
@pytest.mark.parametrize("version, provisioned", [(14, True), (13, True), (13, False)])
def test_app_data_cleanup_respects_platform_version(
    app: FastAPI, adapters: FakeAdapterBundle, settings: Settings, operation: str, version: int, provisioned: bool
) -> None:
    data = settings.app_data_dir / ZIP_TELEOP_ID
    trash = settings.app_data_trash_dir
    _set_platform_version(adapters, version)
    if operation == "startup" and provisioned:
        data.mkdir(parents=True)
        (trash / "jold").mkdir(parents=True)

    with TestClient(app) as client:
        _join_app_data_sweep()
        if operation != "startup":
            client = _authenticated_client(client, adapters)
            if operation == "delete":
                assert _install_zip(client).json()["job"]["state"] == "done"
            if provisioned:
                data.mkdir(parents=True)
                trash.mkdir()
                if operation == "reset":
                    (trash / "jold").mkdir()
            if operation == "reinstall":
                assert _install_zip(client).json()["job"]["state"] == "done"
            elif operation == "reset":
                response = client.post("/api/v1/apps/reset", headers=CSRF_HEADERS)
                assert response.status_code == 202
                for root in (data.parent, trash):
                    assert (str(root) in response.json()["paths"]) == (version == 14)
            else:
                response = client.delete(f"/api/v1/apps/{ZIP_TELEOP_ID}", headers=CSRF_HEADERS)
                assert response.status_code == 202
                assert response.json()["job"]["error"] is None

    assert data.exists() == (provisioned and version < 14)
    assert settings.app_data_dir.exists() == provisioned
    assert trash.exists() == provisioned
    if provisioned:
        expected = ["jold"] if version < 14 and operation in {"startup", "reset"} else []
        assert sorted(child.name for child in trash.iterdir()) == expected


@pytest.mark.usefixtures("directory_app_data")
@pytest.mark.parametrize("ledger", ["present", "legacy", "corrupt"])
def test_startup_sweeps_app_data_in_background_and_preserves_data_with_an_untrusted_ledger(
    app: FastAPI, adapters: FakeAdapterBundle, settings: Settings, monkeypatch: pytest.MonkeyPatch, ledger: str
) -> None:
    with TestClient(app) as client:
        _join_app_data_sweep()
        _authenticated_client(client, adapters)
        assert _install_zip(client).json()["job"]["state"] == "done"

    _set_platform_version(adapters, 14)
    adapters.state.apps_state_legacy = ledger == "legacy"
    adapters.state.apps_state_corrupt = ledger == "corrupt"
    installed = settings.app_data_dir / ZIP_TELEOP_ID
    installed.mkdir(parents=True)
    orphan = settings.app_data_dir / "zip.orphan"
    orphan.mkdir()
    stale = settings.app_data_trash_dir / "jstale"
    stale.mkdir(parents=True)
    entered = threading.Event()
    release = threading.Event()
    port = app.state.apps_job_context.app_data_port
    purge = port.purge

    def pause_purge(path: Path) -> None:
        if path == stale:
            entered.set()
            if not release.wait(timeout=5):
                raise TimeoutError("startup blocked on app data purge")
        purge(path)

    monkeypatch.setattr(port, "purge", pause_purge)
    try:
        with TestClient(app):
            assert entered.wait(timeout=5)
            assert stale.is_dir()
            assert orphan.is_dir()
            release.set()
            _join_app_data_sweep()
    finally:
        release.set()

    assert not stale.exists()
    assert installed.is_dir()
    assert orphan.exists() == (ledger != "present")


@pytest.mark.parametrize("overlap", ["same", "trash_in_data", "data_in_trash", "symlink"])
def test_startup_preserves_installed_data_when_data_and_trash_roots_overlap(settings: Settings, overlap: str) -> None:
    from palmimo_portal.api.app import create_app

    data_root = settings.app_data_dir
    trash_root = settings.app_data_trash_dir
    if overlap == "same":
        trash_root = data_root
    elif overlap == "trash_in_data":
        trash_root = data_root / ZIP_TELEOP_ID
    elif overlap == "data_in_trash":
        data_root = trash_root / "data"
    elif overlap == "symlink":
        trash_root.parent.joinpath("alias").symlink_to(data_root.parent, target_is_directory=True)
        trash_root = trash_root.parent / "alias" / data_root.name
    app = create_app(replace(settings, app_data_dir=data_root, app_data_trash_dir=trash_root))
    app.state.apps_job_context.app_data = DirectoryAppDataPort()
    adapters: FakeAdapterBundle = app.state.adapters
    client = TestClient(app)
    with client:
        _join_app_data_sweep()
        _authenticated_client(client, adapters)
        assert _install_zip(client).json()["job"]["state"] == "done"

    data = data_root / ZIP_TELEOP_ID / "keep"
    data.parent.mkdir(parents=True)
    data.write_text("saved")
    _set_platform_version(adapters, APP_DATA_PLATFORM_VERSION)
    with client:
        _join_app_data_sweep()
        assert data.is_file()
        assert client.get(f"/api/v1/apps/{ZIP_TELEOP_ID}/data/entries").json()["available"] is False


@pytest.mark.usefixtures("directory_app_data")
@pytest.mark.parametrize("stage", ["rename", "purge"])
def test_delete_keeps_app_unregistered_and_reports_all_leftovers(
    app: FastAPI,
    client: TestClient,
    adapters: FakeAdapterBundle,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    _join_app_data_sweep()
    client = _authenticated_client(client, adapters)
    assert _install_zip(client).json()["job"]["state"] == "done"
    _set_platform_version(adapters, 14)
    source = settings.app_data_dir / ZIP_TELEOP_ID
    source.mkdir(parents=True)
    settings.app_data_trash_dir.mkdir()

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(adapters.secrets, "delete_bindings", fail)
    monkeypatch.setattr(adapters.run_dir, "remove", fail)
    ctx = app.state.apps_job_context
    monkeypatch.setattr(ctx.app_data_port, "move" if stage == "rename" else "purge", fail)

    response = client.delete(f"/api/v1/apps/{ZIP_TELEOP_ID}", headers=CSRF_HEADERS)

    assert response.status_code == 202
    assert ZIP_TELEOP_ID not in adapters.state.read_apps_state().apps
    assert not (settings.apps_dir / ZIP_TELEOP_ID).exists()
    data_leftover = source if stage == "rename" else next(settings.app_data_trash_dir.iterdir())
    assert data_leftover.is_dir()
    assert source.exists() == (stage == "rename")
    error = response.json()["job"]["error"]
    assert str(data_leftover) in error
    assert str(settings.secrets_dir / "bindings.json") in error
    assert str(settings.run_dir / ZIP_TELEOP_ID) in error


@pytest.mark.usefixtures("directory_app_data")
def test_delete_does_not_change_permissions_on_a_symlink_target(
    client: TestClient, adapters: FakeAdapterBundle, settings: Settings, tmp_path: Path
) -> None:
    _join_app_data_sweep()
    client = _authenticated_client(client, adapters)
    assert _install_zip(client).json()["job"]["state"] == "done"
    _set_platform_version(adapters, 14)
    target = tmp_path / "private"
    target.mkdir(mode=0o700)
    readonly = settings.app_data_dir / ZIP_TELEOP_ID / "readonly"
    readonly.mkdir(parents=True)
    (readonly / "link").symlink_to(target, target_is_directory=True)
    readonly.chmod(0o555)
    settings.app_data_trash_dir.mkdir()

    try:
        response = client.delete(f"/api/v1/apps/{ZIP_TELEOP_ID}", headers=CSRF_HEADERS)
        assert response.status_code == 202
        assert stat.S_IMODE(target.stat().st_mode) == 0o700
    finally:
        for entry in settings.app_data_trash_dir.iterdir():
            (entry / "readonly").chmod(0o755)


@pytest.mark.usefixtures("directory_app_data")
@pytest.mark.parametrize("outcome", ["removed", "removed_with_error", "remains", "custom_trash"])
def test_delete_uses_purge_unit_and_reports_only_data_that_remains(
    app: FastAPI,
    client: TestClient,
    adapters: FakeAdapterBundle,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    _join_app_data_sweep()
    client = _authenticated_client(client, adapters)
    assert _install_zip(client).json()["job"]["state"] == "done"
    _set_platform_version(adapters, 14)
    data = settings.app_data_dir / ZIP_TELEOP_ID
    data.mkdir(parents=True)
    trash = settings.app_data_trash_dir
    trash.mkdir()
    if outcome != "custom_trash":
        monkeypatch.setattr(app_data, "DEFAULT_APP_DATA_TRASH_DIR", trash)
    unit_calls: list[str] = []
    rmtree = shutil.rmtree

    def refuse_local_purge(path: Path, *args: Any, **kwargs: Any) -> None:
        directory = kwargs.get("dir_fd")
        in_trash = (
            Path(path).parent == trash if directory is None else os.path.samestat(os.fstat(directory), trash.stat())
        )
        if in_trash:
            if outcome == "removed":
                return
            raise PermissionError(path)
        rmtree(path, *args, **kwargs)

    def purge_unit(token: str) -> None:
        unit_calls.append(token)
        if outcome != "remains":
            rmtree(trash / token)
        if outcome == "removed_with_error":
            raise RuntimeError("unit result unavailable")

    monkeypatch.setattr(shutil, "rmtree", refuse_local_purge)
    monkeypatch.setattr(refuse_local_purge, "avoids_symlink_attacks", True, raising=False)
    monkeypatch.setattr(app.state.apps_job_context.app_data_port, "_purge_unit", purge_unit)
    response = client.delete(f"/api/v1/apps/{ZIP_TELEOP_ID}", headers=CSRF_HEADERS)

    assert response.status_code == 202
    if outcome == "custom_trash":
        assert not unit_calls
        assert not data.exists()
        (leftover,) = trash.iterdir()
        assert leftover.is_dir()
        assert str(leftover) in response.json()["job"]["error"]
        return
    (token,) = unit_calls
    assert re.fullmatch(r"[a-z][a-z0-9-]{0,39}", token)
    assert not data.exists()
    leftover = trash / token
    if outcome == "remains":
        assert leftover.is_dir()
        assert str(leftover) in response.json()["job"]["error"]
    else:
        assert not leftover.exists()
        assert response.json()["job"]["error"] is None


@pytest.mark.usefixtures("directory_app_data")
def test_reset_reports_the_actual_paths_of_all_undeleted_app_data(
    app: FastAPI, client: TestClient, adapters: FakeAdapterBundle, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _join_app_data_sweep()
    client = _authenticated_client(client, adapters)
    _set_platform_version(adapters, 14)
    data = settings.app_data_dir / ZIP_TELEOP_ID
    data.mkdir(parents=True)
    stale = settings.app_data_trash_dir / "jstale"
    stale.mkdir(parents=True)

    def fail(path: Path) -> None:
        raise RuntimeError("purge failed")

    monkeypatch.setattr(app.state.apps_job_context.app_data_port, "purge", fail)
    response = client.post("/api/v1/apps/reset", headers=CSRF_HEADERS)

    assert response.status_code == 202
    assert not data.exists()
    leftovers = list(settings.app_data_trash_dir.iterdir())
    assert len(leftovers) == 2
    assert stale in leftovers
    assert set(response.json()["leftover_paths"]) == {str(path) for path in leftovers}


@pytest.mark.usefixtures("directory_app_data")
@pytest.mark.parametrize("stage", ["rename", "purge"])
def test_reinstall_requires_stale_data_to_be_moved_out_of_the_app_data_root(
    app: FastAPI,
    client: TestClient,
    adapters: FakeAdapterBundle,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    _join_app_data_sweep()
    client = _authenticated_client(client, adapters)
    data = settings.app_data_dir / ZIP_TELEOP_ID
    data.mkdir(parents=True)
    if stage == "purge":
        settings.app_data_trash_dir.mkdir()

        def fail(path: Path) -> None:
            raise RuntimeError("purge failed")

        monkeypatch.setattr(app.state.apps_job_context.app_data_port, "purge", fail)

    response = _install_zip(client)

    if stage == "rename":
        assert response.json()["job"]["state"] == "failed"
        assert ZIP_TELEOP_ID not in adapters.state.read_apps_state().apps
        assert data.is_dir()
        assert not settings.app_data_trash_dir.exists()
    else:
        assert response.json()["job"]["state"] == "done"
        assert ZIP_TELEOP_ID in adapters.state.read_apps_state().apps
        assert not data.exists()
        assert len(list(settings.app_data_trash_dir.iterdir())) == 1


@pytest.fixture
def app_data_path(
    directory_app_data: None, client: TestClient, adapters: FakeAdapterBundle, settings: Settings
) -> Path:
    _join_app_data_sweep()
    _authenticated_client(client, adapters)
    assert _install_zip(client).json()["job"]["state"] == "done"
    _set_platform_version(adapters, APP_DATA_PLATFORM_VERSION)
    return settings.app_data_dir / ZIP_TELEOP_ID


APP_DATA_URL = f"/api/v1/apps/{ZIP_TELEOP_ID}/data"


@pytest.mark.parametrize("path", ["../outside", "/outside", ".", "a/./b", "a//b", "a/", "link/file", "bad\nname"])
@pytest.mark.parametrize("endpoint", ["entries", "content", "download", "image"])
def test_app_data_rejects_invalid_paths(client: TestClient, app_data_path: Path, path: str, endpoint: str) -> None:
    app_data_path.mkdir(parents=True)
    (app_data_path / "link").symlink_to(app_data_path.parent, target_is_directory=True)

    response = client.get(f"{APP_DATA_URL}/{endpoint}", params={"path": path})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.parametrize("name", [b"invalid-\xff", b"invalid-\n"])
def test_app_data_lists_invalid_names_as_unopenable(client: TestClient, app_data_path: Path, name: bytes) -> None:
    app_data_path.mkdir(parents=True)
    try:
        with open(os.fsencode(app_data_path) + b"/" + name, "wb") as handle:
            handle.write(b"abc")
    except OSError as error:
        if sys.platform == "darwin" and not name.isascii() and error.errno in {errno.EPERM, errno.EILSEQ}:
            pytest.skip("filesystem requires UTF-8 filenames")
        raise

    response = client.get(f"{APP_DATA_URL}/entries")

    assert response.status_code == 200
    [entry] = response.json()["entries"]
    assert entry["name"] == "invalid-\ufffd"
    assert entry["kind"] == "file"
    assert entry["size"] == 3
    assert entry["openable"] is False


@pytest.mark.parametrize(
    "data,limit,expected_text,binary,limited",
    [
        (b"a\xe3\x81\x82", 3, "a", False, True),
        (b"a\0b", 3, None, True, False),
        (b"a\xffb", 3, None, True, False),
        pytest.param(b"\xe3", None, None, True, False, id="incomplete-utf8-at-eof"),
        (b"a" * (64 * 1024 + 1), None, "a" * (64 * 1024), False, True),
    ],
)
def test_app_data_content_detects_binary_in_the_preview(
    client: TestClient,
    app_data_path: Path,
    data: bytes,
    limit: int | None,
    expected_text: str | None,
    binary: bool,
    limited: bool,
) -> None:
    app_data_path.mkdir(parents=True)
    (app_data_path / "data").write_bytes(data)
    params: dict[str, str | int] = {"path": "data"}
    if limit is not None:
        params["bytes"] = limit

    response = client.get(f"{APP_DATA_URL}/content", params=params)

    assert response.status_code == 200
    expected = {"path": "data", "size": len(data), "binary": binary, "limited": limited}
    assert response.json() == (expected if expected_text is None else {**expected, "text": expected_text})


@pytest.mark.parametrize("limit", [0, 1024 * 1024 + 1])
def test_app_data_content_rejects_out_of_range_limits(client: TestClient, app_data_path: Path, limit: int) -> None:
    app_data_path.mkdir(parents=True)
    (app_data_path / "data").touch()

    response = client.get(f"{APP_DATA_URL}/content", params={"path": "data", "bytes": limit})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


APP_DATA_IMAGES = [
    pytest.param(b"\x89PNG\r\n\x1a\n", "image/png", id="png"),
    pytest.param(b"\xff\xd8\xff", "image/jpeg", id="jpeg"),
    pytest.param(b"GIF87a", "image/gif", id="gif87a"),
    pytest.param(b"GIF89a", "image/gif", id="gif89a"),
    pytest.param(b"RIFF\x01\x02\x03\x04WEBP", "image/webp", id="webp"),
]


@pytest.mark.parametrize("data,image_type", APP_DATA_IMAGES)
def test_app_data_content_detects_images_from_the_file_header(
    client: TestClient, app_data_path: Path, data: bytes, image_type: str
) -> None:
    app_data_path.mkdir(parents=True)
    (app_data_path / "data.txt").write_bytes(data)

    response = client.get(f"{APP_DATA_URL}/content", params={"path": "data.txt", "bytes": 1})

    assert response.status_code == 200
    assert response.json()["image_type"] == image_type


@pytest.mark.parametrize("extra_bytes", [0, 1])
def test_app_data_content_only_advertises_images_within_the_size_limit(
    client: TestClient, app_data_path: Path, extra_bytes: int
) -> None:
    app_data_path.mkdir(parents=True)
    with (app_data_path / "data").open("wb") as handle:
        handle.write(b"\x89PNG\r\n\x1a\n")
        handle.truncate(16 * 1024 * 1024 + extra_bytes)

    response = client.get(f"{APP_DATA_URL}/content", params={"path": "data"})

    assert response.status_code == 200
    payload = response.json()
    if extra_bytes:
        assert "image_type" not in payload
        assert payload["image_too_large"] is True
    else:
        assert payload["image_type"] == "image/png"
        assert "image_too_large" not in payload


@pytest.mark.parametrize(
    "data", [b"plain text", b"RIFF\x00\x00\x00\x00WAVE", b'<svg xmlns="http://www.w3.org/2000/svg"/>']
)
def test_app_data_does_not_treat_other_files_as_images(client: TestClient, app_data_path: Path, data: bytes) -> None:
    app_data_path.mkdir(parents=True)
    (app_data_path / "data.png").write_bytes(data)

    content = client.get(f"{APP_DATA_URL}/content", params={"path": "data.png"})
    image = client.get(f"{APP_DATA_URL}/image", params={"path": "data.png"})

    assert content.status_code == 200
    assert content.json().get("image_type") is None
    assert image.status_code == 422
    assert image.json()["error"]["code"] == "app_data_not_an_image"


@pytest.mark.parametrize("signature,image_type", APP_DATA_IMAGES)
def test_app_data_image_streams_the_file_inline_with_restrictive_headers(
    client: TestClient, app_data_path: Path, signature: bytes, image_type: str
) -> None:
    app_data_path.mkdir(parents=True)
    data = signature + bytes(range(256)) * 300
    (app_data_path / "data").write_bytes(data)

    response = client.get(f"{APP_DATA_URL}/image", params={"path": "data"})

    assert response.status_code == 200
    assert response.headers["Content-Type"] == image_type
    assert response.headers["Content-Disposition"].split(";", 1)[0] == "inline"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Content-Security-Policy"] == "default-src 'none'; sandbox; frame-ancestors 'none'"
    assert response.headers["Cross-Origin-Resource-Policy"] == "same-origin"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.content == data


def test_app_data_image_returns_not_found_when_platform_is_unsupported(
    client: TestClient, adapters: FakeAdapterBundle, app_data_path: Path
) -> None:
    _set_platform_version(adapters, APP_DATA_PLATFORM_VERSION - 1)
    app_data_path.mkdir(parents=True)
    (app_data_path / "data").write_bytes(b"\x89PNG\r\n\x1a\n")

    response = client.get(f"{APP_DATA_URL}/image", params={"path": "data"})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "app_data_not_found"


def test_app_data_image_rejects_files_over_the_size_limit(client: TestClient, app_data_path: Path) -> None:
    app_data_path.mkdir(parents=True)
    with (app_data_path / "data").open("wb") as handle:
        handle.write(b"\x89PNG\r\n\x1a\n")
        handle.truncate(16 * 1024 * 1024 + 1)

    response = client.get(f"{APP_DATA_URL}/image", params={"path": "data"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "app_data_too_large"


def test_app_data_reports_unreadable_files(client: TestClient, app_data_path: Path) -> None:
    app_data_path.mkdir(parents=True)
    path = app_data_path / "private"
    path.touch(mode=0)
    if os.access(path, os.R_OK):
        pytest.skip("process bypasses file permissions")

    response = client.get(f"{APP_DATA_URL}/entries")

    assert response.status_code == 200
    [entry] = response.json()["entries"]
    assert entry["readable"] is False
    for endpoint in ("content", "download", "image"):
        response = client.get(f"{APP_DATA_URL}/{endpoint}", params={"path": "private"})
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "app_data_unreadable"


@pytest.mark.parametrize(
    "endpoint,limit,count",
    [
        ("entries", 1000, 1000),
        ("entries", 1000, 1001),
        ("usage", 10000, 9999),
        ("usage", 10000, 10000),
        ("usage", 10000, 10001),
    ],
)
def test_app_data_truncates_at_the_entry_limit(
    client: TestClient, app_data_path: Path, endpoint: str, limit: int, count: int
) -> None:
    app_data_path.mkdir(parents=True)
    for i in range(count):
        (app_data_path / f"file-{i}").touch()

    response = client.get(f"{APP_DATA_URL}/{endpoint}")

    assert response.status_code == 200
    result = response.json()
    assert result["truncated"] is (count > limit if endpoint == "entries" else count >= limit)
    if endpoint == "entries":
        with os.scandir(app_data_path) as entries:
            assert [entry["name"] for entry in result["entries"]] == [entry.name for entry in islice(entries, limit)]
    else:
        assert result["files"] == min(count, limit)


@pytest.mark.parametrize("version_offset,available", [(-1, False), (0, True)])
def test_app_data_availability_uses_the_platform_version(
    client: TestClient, adapters: FakeAdapterBundle, app_data_path: Path, version_offset: int, available: bool
) -> None:
    _set_platform_version(adapters, APP_DATA_PLATFORM_VERSION + version_offset)
    app_data_path.parent.mkdir()
    if not available:
        app_data_path.mkdir()
        (app_data_path / "file").write_text("old platform data")

    entries = client.get(f"{APP_DATA_URL}/entries")
    usage = client.get(f"{APP_DATA_URL}/usage")

    assert entries.status_code == usage.status_code == 200
    assert entries.json() == {"available": available, "path": "", "entries": [], "truncated": False}
    assert usage.json() == {"available": available, "bytes": 0, "truncated": False, "unreadable_dirs": 0, "files": 0}


def test_app_data_usage_counts_allocated_blocks_and_skips_unreadable_directories(
    client: TestClient, app_data_path: Path
) -> None:
    nested = app_data_path / "nested"
    nested.mkdir(parents=True)
    sparse = nested / "sparse"
    with sparse.open("wb") as handle:
        handle.seek(1024 * 1024)
        handle.write(b"x")
    (app_data_path / "hardlink").hardlink_to(sparse)
    unreadable = app_data_path / "private"
    unreadable.mkdir()
    (unreadable / "hidden").write_bytes(b"hidden")
    unreadable.chmod(0)
    try:
        if os.access(unreadable, os.R_OK):
            pytest.skip("process bypasses directory permissions")
        response = client.get(f"{APP_DATA_URL}/usage")

        assert response.status_code == 200
        assert response.json() == {
            "available": True,
            "bytes": (nested.stat().st_blocks + sparse.stat().st_blocks) * 512,
            "truncated": False,
            "unreadable_dirs": 1,
            "files": 1,
        }
    finally:
        unreadable.chmod(0o700)


@pytest.mark.parametrize(
    "endpoint,path,status,code",
    [
        ("entries", "file", 422, "app_data_not_a_dir"),
        ("entries", "missing", 404, "app_data_not_found"),
        ("content", "missing", 404, "app_data_not_found"),
        ("content", "dir", 422, "app_data_not_a_file"),
        ("download", "fifo", 422, "app_data_not_a_file"),
        ("download", "link", 422, "validation_error"),
        ("image", "missing", 404, "app_data_not_found"),
    ],
)
def test_app_data_reports_missing_paths_and_wrong_types(
    client: TestClient, app_data_path: Path, endpoint: str, path: str, status: int, code: str
) -> None:
    app_data_path.mkdir(parents=True)
    (app_data_path / "file").touch()
    (app_data_path / "dir").mkdir()
    (app_data_path / "link").symlink_to("file")
    os.mkfifo(app_data_path / "fifo")

    response = client.get(f"{APP_DATA_URL}/{endpoint}", params={"path": path})

    assert response.status_code == status
    assert response.json()["error"]["code"] == code


def test_app_storage_measures_the_install_and_its_dependency_cache(
    client: TestClient, adapters: FakeAdapterBundle, settings: Settings
) -> None:
    _authenticated_client(client, adapters)
    assert _install_zip(client).json()["job"]["state"] == "done"
    adapters.disk.usage_value = AppDataUsage(bytes=3_300_000_000, files=5)

    response = client.get(f"/api/v1/apps/{ZIP_TELEOP_ID}/storage")

    assert response.status_code == 200
    assert response.json() == {"bytes": 3_300_000_000, "incomplete": False}
    assert adapters.disk.usage_calls == [[settings.apps_dir / ZIP_TELEOP_ID, settings.uv_cache_dir / ZIP_TELEOP_ID]]


@pytest.mark.parametrize("usage", [AppDataUsage(1, truncated=True), AppDataUsage(1, unreadable_dirs=1)])
def test_app_storage_is_incomplete_when_part_of_the_app_was_not_measured(
    client: TestClient, adapters: FakeAdapterBundle, usage: AppDataUsage
) -> None:
    _authenticated_client(client, adapters)
    assert _install_zip(client).json()["job"]["state"] == "done"
    adapters.disk.usage_value = usage

    assert client.get(f"/api/v1/apps/{ZIP_TELEOP_ID}/storage").json() == {"bytes": 1, "incomplete": True}


def test_app_storage_returns_not_found_for_an_unknown_app(client: TestClient, adapters: FakeAdapterBundle) -> None:
    _authenticated_client(client, adapters)

    response = client.get("/api/v1/apps/zip.unknown/storage")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "app_not_found"
    assert adapters.disk.usage_calls == []


def test_app_storage_requires_auth(client: TestClient, adapters: FakeAdapterBundle) -> None:
    adapters.saved_networks.save("home", "", first=False)

    assert client.get(f"/api/v1/apps/{ZIP_TELEOP_ID}/storage").status_code == 401


def test_app_data_requires_an_app_ledger_entry(client: TestClient, app_data_path: Path) -> None:
    orphan = app_data_path.with_name("zip.orphan")
    orphan.mkdir(parents=True)

    response = client.get("/api/v1/apps/zip.orphan/data/entries", params={"path": "../invalid"})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "app_not_found"


@pytest.mark.parametrize(
    "filename,disposition", [("page.html", 'filename="page.html"'), ("a b.html", "filename*=utf-8''a%20b.html")]
)
def test_app_data_download_serves_an_octet_stream_attachment(
    client: TestClient, app_data_path: Path, filename: str, disposition: str
) -> None:
    directory = app_data_path / "nested"
    directory.mkdir(parents=True)
    data = b"<script></script>" + bytes(range(256))
    (directory / filename).write_bytes(data)

    response = client.get(f"{APP_DATA_URL}/download", params={"path": f"nested/{filename}"})

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/octet-stream"
    assert response.headers["Content-Disposition"] == f"attachment; {disposition}"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.content == data


@pytest.mark.usefixtures("directory_app_data")
@pytest.mark.parametrize("operation", ["startup", "reset", "delete", "reinstall"])
@pytest.mark.parametrize("root_name", ["app_data_dir", "app_data_trash_dir"])
def test_app_data_cleanup_preserves_symlink_root_targets(
    app: FastAPI,
    adapters: FakeAdapterBundle,
    settings: Settings,
    tmp_path: Path,
    operation: str,
    root_name: str,
) -> None:
    external = tmp_path / "external"
    external.mkdir()
    root = getattr(settings, root_name)
    entry = external / (ZIP_TELEOP_ID if root_name == "app_data_dir" else "jstale")
    entry.mkdir()
    payload = entry / "keep"
    payload.write_bytes(b"keep")

    def link_root() -> None:
        root.symlink_to(external, target_is_directory=True)
        other = settings.app_data_trash_dir if root == settings.app_data_dir else settings.app_data_dir
        other.mkdir(exist_ok=True)
        if other == settings.app_data_dir:
            (other / ZIP_TELEOP_ID).mkdir()

    if operation == "startup":
        _set_platform_version(adapters, 14)
        link_root()

    with TestClient(app) as client:
        _join_app_data_sweep()
        if operation != "startup":
            _authenticated_client(client, adapters)
            if operation == "delete":
                assert _install_zip(client).json()["job"]["state"] == "done"
            link_root()
            if operation == "reset":
                response = client.post("/api/v1/apps/reset", headers=CSRF_HEADERS)
                assert response.status_code == 202
                assert str(root) in response.json()["leftover_paths"]
            elif operation == "delete":
                response = client.delete(f"/api/v1/apps/{ZIP_TELEOP_ID}", headers=CSRF_HEADERS)
                assert response.status_code == 202
                assert str(root) in (response.json()["job"]["error"] or "")
            else:
                job = _install_zip(client).json()["job"]
                assert job["state"] == "failed"
                assert str(root) in job["error"]

    assert root.is_symlink()
    assert payload.read_bytes() == b"keep"
    assert list(external.iterdir()) == [entry]


def test_app_data_usage_truncates_deep_subtrees(
    client: TestClient, app_data_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_data_path.mkdir(parents=True)
    shallow = app_data_path / "shallow"
    shallow.write_bytes(b"x")
    deep = app_data_path.joinpath(*("d" for _ in range(100)))
    deep.mkdir(parents=True)
    before = client.get(f"{APP_DATA_URL}/usage")
    (deep / "omitted").write_bytes(b"x" * 65536)
    scan = directory_usage.scan_directory
    active_scans = peak_scans = 0

    @contextmanager
    def measure_scans(directory: int) -> Iterator[Iterator[os.DirEntry[str]]]:
        nonlocal active_scans, peak_scans
        with scan(directory) as entries:
            active_scans += 1
            peak_scans = max(peak_scans, active_scans)
            try:
                yield entries
            finally:
                active_scans -= 1

    monkeypatch.setattr(directory_usage, "scan_directory", measure_scans)

    response = client.get(f"{APP_DATA_URL}/usage")

    assert response.status_code == 200
    assert response.json()["truncated"]
    assert response.json()["bytes"] == before.json()["bytes"] >= shallow.stat().st_blocks * 512
    assert peak_scans <= 65
    assert active_scans == 0


def test_app_data_download_stops_at_the_size_observed_on_open(
    app: FastAPI, client: TestClient, app_data_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_data_path.mkdir(parents=True)
    path = app_data_path / "data"
    original = b"x" * (64 * 1024 + 1)
    path.write_bytes(original)
    port = app.state.apps_job_context.app_data_port
    open_file = port.open_file

    def open_and_append(root: Path, app_id: str, relative_path: str) -> tuple[BinaryIO, int]:
        handle, size = open_file(root, app_id, relative_path)
        with path.open("ab") as writer:
            writer.write(b"appended")
        return handle, size

    monkeypatch.setattr(port, "open_file", open_and_append)

    response = client.get(f"{APP_DATA_URL}/download", params={"path": path.name})

    assert response.status_code == 200
    assert response.content == original


@pytest.mark.usefixtures("directory_app_data")
def test_start_does_not_prepare_app_data_through_a_symlink_root(
    client: TestClient, adapters: FakeAdapterBundle, settings: Settings, tmp_path: Path
) -> None:
    _join_app_data_sweep()
    _authenticated_client(client, adapters)
    assert _install_zip(client).json()["job"]["state"] == "done"
    _touch_venv(settings, ZIP_TELEOP_ID)
    external = tmp_path / "external"
    external.mkdir()
    settings.app_data_dir.symlink_to(external, target_is_directory=True)

    response = client.post(f"/api/v1/apps/{ZIP_TELEOP_ID}/start", headers=CSRF_HEADERS)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "app_data_unavailable"
    assert not list(external.iterdir())
    assert not adapters.app_unit.start_calls
