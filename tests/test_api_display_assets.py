from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from starlette.datastructures import UploadFile
from starlette.testclient import TestClient

from palmimo_portal.adapters.display_previews import DisplayAssetPreviews
from palmimo_portal.api.app import create_app
from palmimo_portal.ports import (
    AppAssetsStatus,
    DisplayAssetConversion,
    DisplayAssetMessage,
    DisplayAssetsStatus,
    DisplayFirmwareSelection,
    DisplaySyncPending,
    DisplaySyncResult,
    DisplayToolError,
    PlatformCommandError,
    StandardAssetStatus,
)
from palmimo_portal.settings import Settings
from palmimo_portal.testing.fakes import (
    FakeAdapterBundle,
    FakeDisplayAssetPreviews,
    FakeDisplaySyncService,
    FakePlatformPort,
)
from tests.conftest import CSRF_HEADERS as HEADERS
from tests.conftest import login_session


BASE = "/api/v1/display-assets"
STANDARD = StandardAssetStatus("happy", 4096, "vector", ("color",), False, 4096, "vector", ("color",))


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    platform_dir = tmp_path / "platform"
    current = platform_dir / "current"
    current.mkdir(parents=True)
    (current / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    return Settings(
        allowed_hosts=frozenset({"testserver"}),
        state_dir=tmp_path / "state",
        static_dir=tmp_path / "static",
        platform_dir=platform_dir,
        periodic_enabled=False,
        start_run_in_thread=False,
        startup_run_in_thread=False,
    )


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI, adapters: FakeAdapterBundle) -> Iterator[TestClient]:
    adapters.platform.display_firmware_selection = DisplayFirmwareSelection(2, "initial")
    with TestClient(app) as client:
        client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=HEADERS)
        adapters.saved_networks.save("home", "", first=False)
        login_session(client, "hunter2")
        adapters.standard_assets.names = ("happy", "system.idle")
        adapters.platform.display_assets = DisplayAssetsStatus(
            32768,
            (STANDARD, replace(STANDARD, name="system.idle")),
            {"zip.small": AppAssetsStatus(4096, 4096, ("wave",))},
            ("retired",),
        )
        adapters.asset_converter.result = DisplayAssetConversion(True, "gif", 8192, "12345678", {}, (), ())
        adapters.asset_converter.content = b"converted"
        yield client


def _preview(client: TestClient, name: str = "happy") -> dict:
    response = client.post(f"{BASE}/standard/{name}/preview", files={"file": ("face.gif", b"source")}, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def test_disk_preview_can_be_created_on_a_second_lifespan(
    app: FastAPI, adapters: FakeAdapterBundle, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = DisplayAssetPreviews(tmp_path / "previews", adapters.asset_converter)
    monkeypatch.setattr(app.state, "adapters", replace(adapters, display_previews=store))
    adapters.platform.display_firmware_selection = DisplayFirmwareSelection(2, "initial")
    adapters.platform.display_assets = DisplayAssetsStatus(32768, (STANDARD,), {}, ())
    with TestClient(app) as client:
        client.post("/api/v1/auth/setup", json={"password": "hunter2"}, headers=HEADERS)
        adapters.saved_networks.save("home", "", first=False)
        login_session(client, "hunter2")
        first = _preview(client)

    with TestClient(app) as client:
        login_session(client, "hunter2")
        second = _preview(client)

    assert first["token"] != second["token"]


def test_put_reports_evicted_preview_as_expired(client: TestClient) -> None:
    oldest = _preview(client)["token"]
    for _ in range(8):
        _preview(client)

    response = client.put(f"{BASE}/standard/happy", json={"token": oldest}, headers=HEADERS)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "display_asset_preview_expired"


def test_fake_preview_leaves_existing_preview_directory_untouched(client: TestClient, settings: Settings) -> None:
    directory = settings.state_dir / "display-assets"
    directory.mkdir(parents=True)
    existing = directory / "existing.bin"
    existing.write_bytes(b"existing preview")

    token = _preview(client)["token"]
    assert client.put(f"{BASE}/standard/happy", json={"token": token}, headers=HEADERS).status_code == 200
    source = client.get(f"{BASE}/standard/happy/source", params={"variant": "override"})

    assert source.status_code == 200
    assert source.content == b"source"
    assert list(directory.iterdir()) == [existing]
    assert existing.read_bytes() == b"existing preview"


@pytest.mark.parametrize("operation", ["put", "delete"])
@pytest.mark.parametrize(
    "failure", [PlatformCommandError("display-assets", "timeout"), DisplayToolError("invalid output")]
)
def test_saved_override_reports_sync_exception_and_leaves_pending_retry(
    client: TestClient, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch, operation: str, failure: Exception
) -> None:
    token = _preview(client)["token"] if operation == "put" else None

    def fail_sync(app_id: str | None) -> DisplaySyncResult:
        raise failure

    monkeypatch.setattr(adapters.platform, "sync_display_assets", fail_sync)
    if operation == "put":
        response = client.put(f"{BASE}/standard/happy", json={"token": token}, headers=HEADERS)
    else:
        response = client.delete(f"{BASE}/standard/happy", headers=HEADERS)

    assert response.status_code == 200
    assert response.json()["sync"]["result"] == "failed"
    assert len(adapters.platform.override_display_asset_calls) == 1
    status = client.get("/api/v1/system/status").json()["display_sync"]
    assert status["pending"] is True
    assert status["reason"] == response.json()["sync"]["reason"]
    assert status["running"] is False
    if operation == "put":
        repeated = client.put(f"{BASE}/standard/happy", json={"token": token}, headers=HEADERS)
        assert repeated.status_code == 409
        assert repeated.json()["error"]["code"] == "display_asset_preview_expired"
        assert len(adapters.platform.override_display_asset_calls) == 1


def test_standard_list_preserves_catalog_translations_and_includes_uncatalogued_assets(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    response = client.get(f"{BASE}/standard")

    assert response.status_code == 200
    rows = {row["name"]: row for row in response.json()["standard"]}
    entry = next(entry for entry in adapters.standard_assets.catalog["assets"] if entry["id"] == "palmimo/happy")
    assert rows["happy"]["description"] == entry["description"]
    assert rows["happy"]["translations"] == entry["translations"]
    assert "display_name" not in rows["happy"]
    assert rows["system.idle"]["description"] is None
    assert rows["system.idle"]["translations"] == {}
    assert rows["happy"]["default_params"] == ["color"]
    assert response.json()["orphan_overrides"] == ["retired"]


def test_preview_put_roundtrip_uses_converted_asset_and_consumes_token(
    client: TestClient, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    preview = _preview(client)
    assert preview["params_lost"] == ["color"]
    assert preview["kind"] == "gif"
    assert preview["bytes"] == 8192
    assert preview["crc32"] == "12345678"
    assert preview["capacity"]["ok"] is True
    captured = []
    previews = adapters.display_previews
    assert isinstance(previews, FakeDisplayAssetPreviews)

    def save(name: str, path: Path | None) -> None:
        assert name == "happy" and path is not None
        captured.append(previews.read_bytes(path))

    monkeypatch.setattr(adapters.platform, "override_display_asset", save)
    response = client.put(f"{BASE}/standard/happy", json={"token": preview["token"]}, headers=HEADERS)

    assert response.status_code == 200
    assert response.json()["sync"]["result"] == "synced"
    assert captured == [b"converted"]
    assert adapters.platform.sync_display_assets_calls == [None]
    reused = client.put(f"{BASE}/standard/happy", json={"token": preview["token"]}, headers=HEADERS)
    assert reused.status_code == 409
    assert reused.json()["error"]["code"] == "display_asset_preview_expired"


@pytest.mark.parametrize("token_state", ["missing", "expired", "other-name", "traversal"])
def test_put_refuses_unusable_preview_without_override(
    client: TestClient, adapters: FakeAdapterBundle, token_state: str
) -> None:
    preview = _preview(client)
    token = preview["token"]
    name = "happy"
    if token_state == "expired":
        adapters.clock.monotonic_value += 600
    elif token_state == "missing":
        token = "0" * 32
    elif token_state == "other-name":
        name = "system.idle"
    else:
        token = "../../outside"
    response = client.put(f"{BASE}/standard/{name}", json={"token": token}, headers=HEADERS)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "display_asset_preview_expired"
    assert adapters.platform.override_display_asset_calls == []


def test_put_rechecks_capacity_against_apps_added_after_preview(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    token = _preview(client)["token"]
    status = adapters.platform.display_assets
    adapters.platform.display_assets = replace(status, apps={"zip.large": AppAssetsStatus(24576, 8192, ("large",))})

    response = client.put(f"{BASE}/standard/happy", json={"token": token}, headers=HEADERS)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "display_capacity_exceeded"
    assert response.json()["error"]["params"]["short_by"] == 12288
    assert adapters.platform.override_display_asset_calls == []


def test_preview_reports_apps_that_would_no_longer_fit(client: TestClient, adapters: FakeAdapterBundle) -> None:
    status = adapters.platform.display_assets
    adapters.platform.display_assets = replace(
        status, apps={"zip.large": AppAssetsStatus(24576, 8192, ("large",)), **status.apps}
    )

    preview = _preview(client)

    assert preview["capacity"] == {"ok": False, "short_by": 12288, "apps_no_longer_fit": ["zip.large"]}


@pytest.mark.parametrize("name", ["happy", "retired"])
def test_delete_resets_standard_or_orphan_override(client: TestClient, adapters: FakeAdapterBundle, name: str) -> None:
    response = client.delete(f"{BASE}/standard/{name}", headers=HEADERS)

    assert response.status_code == 200
    assert adapters.platform.override_display_asset_calls == [(name, None)]
    assert adapters.platform.sync_display_assets_calls == [None]


@pytest.mark.parametrize("method", ["preview", "put"])
def test_unknown_standard_name_never_calls_privileged_tool(
    client: TestClient, adapters: FakeAdapterBundle, method: str
) -> None:
    path = f"{BASE}/standard/unknown"
    if method == "preview":
        response = client.post(f"{path}/preview", files={"file": ("face.gif", b"source")}, headers=HEADERS)
    else:
        response = client.put(path, json={"token": "unused"}, headers=HEADERS)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "display_asset_unknown"
    assert adapters.platform.display_assets_status_calls == 0
    assert adapters.platform.override_display_asset_calls == []
    assert adapters.asset_converter.convert_calls == []


def test_delete_rejects_name_absent_from_standards_and_orphans(client: TestClient, adapters: FakeAdapterBundle) -> None:
    response = client.delete(f"{BASE}/standard/unknown", headers=HEADERS)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "display_asset_unknown"
    assert adapters.platform.override_display_asset_calls == []


@pytest.mark.parametrize("lock", ["apps", "run"])
def test_put_refuses_lock_contention_without_override(
    client: TestClient, adapters: FakeAdapterBundle, lock: str
) -> None:
    token = _preview(client)["token"]
    guard = adapters.state.lock_apps if lock == "apps" else adapters.state.lock_run
    with guard():
        response = client.put(f"{BASE}/standard/happy", json={"token": token}, headers=HEADERS)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "app_busy"
    assert adapters.platform.override_display_asset_calls == []


def test_preview_conversion_errors_are_all_returned(client: TestClient, adapters: FakeAdapterBundle) -> None:
    errors = (
        DisplayAssetMessage("unsupported", "unsupported", "$.a"),
        DisplayAssetMessage("invalid", "invalid", "$.b"),
    )
    adapters.asset_converter.result = DisplayAssetConversion(False, None, None, None, {}, (), errors)

    response = client.post(f"{BASE}/standard/happy/preview", files={"file": ("bad.json", b"bad")}, headers=HEADERS)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "display_asset_invalid"
    assert [error["code"] for error in response.json()["error"]["params"]["errors"]] == ["unsupported", "invalid"]
    assert adapters.platform.display_assets_status_calls == 0


def test_oversized_upload_is_rejected_before_conversion(client: TestClient, adapters: FakeAdapterBundle) -> None:
    response = client.post(
        f"{BASE}/standard/happy/preview", files={"file": ("face.gif", b"x" * (16 * 1024 * 1024 + 1))}, headers=HEADERS
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "display_asset_invalid"
    assert adapters.asset_converter.convert_calls == []


@pytest.mark.parametrize("multiple", [False, True])
async def test_preview_bounds_temporary_uploads_without_content_length(
    client: TestClient, app: FastAPI, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch, multiple: bool
) -> None:
    limit = 16 * 1024 * 1024
    first_size = 2 * 1024 * 1024 if multiple else limit + 1
    files = [("file", ("one.gif", b"x" * first_size))]
    if multiple:
        files.append(("file", ("two.gif", b"x" * first_size)))
    encoded = client.build_request("POST", f"{BASE}/standard/happy/preview", files=files, headers=HEADERS)
    headers = encoded.headers.copy()
    del headers["content-length"]
    written = 0
    write = UploadFile.write

    async def track_write(file: UploadFile, data: bytes) -> None:
        nonlocal written
        before = file.file.tell()
        await write(file, data)
        written += file.file.tell() - before

    async def chunks() -> AsyncIterator[bytes]:
        assert isinstance(encoded.stream, httpx.SyncByteStream)
        for part in encoded.stream:
            for offset in range(0, len(part), 64 * 1024):
                yield part[offset : offset + 64 * 1024]

    monkeypatch.setattr(UploadFile, "write", track_write)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as streaming:
        response = await streaming.post(encoded.url, headers=headers, content=chunks())

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "display_asset_invalid"
    assert written <= (first_size if multiple else limit)
    assert adapters.asset_converter.convert_calls == []


@pytest.mark.parametrize("stage", ["status", "override"])
def test_tool_failure_after_name_validation_returns_500(
    client: TestClient, adapters: FakeAdapterBundle, stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _preview(client)["token"]
    if stage == "status":
        adapters.platform.display_error = DisplayToolError("private reason")
    else:

        def fail(name: str, path: Path | None) -> None:
            raise DisplayToolError("private reason")

        monkeypatch.setattr(adapters.platform, "override_display_asset", fail)

    response = client.put(f"{BASE}/standard/happy", json={"token": token}, headers=HEADERS)

    assert response.status_code == 500
    assert "private reason" not in response.text


@pytest.mark.parametrize("result", ["synced", "busy", "skipped", "failed"])
def test_manual_sync_returns_result_and_exposes_pending_status(
    client: TestClient, adapters: FakeAdapterBundle, result: str
) -> None:
    adapters.state.write_display_sync(DisplaySyncPending(True, "previous", "boot"))
    adapters.platform.display_sync_result = DisplaySyncResult.from_payload({"result": result, "reason": result})

    response = client.post(f"{BASE}/sync", headers=HEADERS)

    assert response.status_code == 200
    assert response.json()["result"] == result
    assert adapters.platform.sync_display_assets_calls == [None]
    status = client.get("/api/v1/system/status").json()["display_sync"]
    assert status["running"] is False
    assert status["pending"] is (result != "synced")


@pytest.mark.parametrize(("size", "ok", "short_by"), [(8192, True, 0), (8193, False, 8192)])
def test_preview_capacity_rounds_assets_and_reserves_largest(
    client: TestClient, adapters: FakeAdapterBundle, size: int, ok: bool, short_by: int
) -> None:
    adapters.asset_converter.result = replace(adapters.asset_converter.result, bytes=size)
    adapters.platform.display_assets = replace(adapters.platform.display_assets, capacity=24576)

    result = _preview(client)["capacity"]

    assert result["ok"] is ok
    assert result["short_by"] == short_by


def test_preview_preserves_warning_codes_and_retained_slots(client: TestClient, adapters: FakeAdapterBundle) -> None:
    adapters.asset_converter.result = replace(
        adapters.asset_converter.result,
        kind="vector",
        params={"color": 3},
        warnings=(DisplayAssetMessage("approximation", "approximation"),),
    )

    preview = _preview(client)

    assert preview["params_lost"] == []
    assert [warning["code"] for warning in preview["warnings"]] == ["approximation"]


def test_saved_override_with_busy_sync_sets_pending_and_returns_success(
    client: TestClient, adapters: FakeAdapterBundle
) -> None:
    token = _preview(client)["token"]
    adapters.platform.display_sync_result = DisplaySyncResult("busy", (), (), "occupied")

    response = client.put(f"{BASE}/standard/happy", json={"token": token}, headers=HEADERS)

    assert response.status_code == 200
    assert response.json()["sync"]["result"] == "busy"
    assert len(adapters.platform.override_display_asset_calls) == 1
    status = client.get("/api/v1/system/status").json()["display_sync"]
    assert status == {"pending": True, "running": False, "reason": "occupied"}


@pytest.mark.parametrize("operation", ["list", "preview", "delete", "sync"])
def test_asset_operations_refuse_run_lock_contention(
    client: TestClient, adapters: FakeAdapterBundle, operation: str
) -> None:
    with adapters.state.lock_run():
        if operation == "list":
            response = client.get(f"{BASE}/standard")
        elif operation == "preview":
            response = client.post(f"{BASE}/standard/happy/preview", files={"file": ("a.gif", b"a")}, headers=HEADERS)
        elif operation == "delete":
            response = client.delete(f"{BASE}/standard/happy", headers=HEADERS)
        else:
            response = client.post(f"{BASE}/sync", headers=HEADERS)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "app_busy"
    assert adapters.platform.display_assets_status_calls == 0
    assert adapters.platform.override_display_asset_calls == []
    assert adapters.platform.sync_display_assets_calls == []


def test_status_reports_running_only_while_sync_is_active(
    client: TestClient, adapters: FakeAdapterBundle, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    entered, release = threading.Event(), threading.Event()
    platform = FakePlatformPort()
    app.state.display_sync = FakeDisplaySyncService(platform, adapters.state)

    def sync(app_id: str | None) -> DisplaySyncResult:
        entered.set()
        assert release.wait(5)
        return DisplaySyncResult("synced", (), (), None)

    monkeypatch.setattr(platform, "sync_display_assets", sync)
    with ThreadPoolExecutor() as pool:
        response = pool.submit(client.post, f"{BASE}/sync", headers=HEADERS)
        try:
            assert entered.wait(5)
            assert client.get("/api/v1/system/status").json()["display_sync"]["running"] is True
        finally:
            release.set()
        assert response.result(timeout=5).status_code == 200
    assert client.get("/api/v1/system/status").json()["display_sync"]["running"] is False


@pytest.mark.parametrize("operation", ["put", "delete", "sync"])
def test_asset_mutations_use_shared_sync_without_reacquiring_locks(
    client: TestClient, adapters: FakeAdapterBundle, app: FastAPI, operation: str
) -> None:
    platform = FakePlatformPort(display_sync_result=DisplaySyncResult("busy", (), (), "occupied"))
    app.state.display_sync = FakeDisplaySyncService(platform, adapters.state)
    if operation == "put":
        token = _preview(client)["token"]
        response = client.put(f"{BASE}/standard/happy", json={"token": token}, headers=HEADERS)
    elif operation == "delete":
        response = client.delete(f"{BASE}/standard/happy", headers=HEADERS)
    else:
        response = client.post(f"{BASE}/sync", headers=HEADERS)

    assert response.status_code == 200
    payload = response.json() if operation == "sync" else response.json()["sync"]
    assert payload["result"] == "busy"
    assert platform.sync_display_assets_calls == [None]
    assert adapters.platform.sync_display_assets_calls == []


def test_missing_sync_service_refuses_save_before_mutation(
    client: TestClient, adapters: FakeAdapterBundle, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _preview(client)["token"]
    monkeypatch.setattr(app.state, "display_sync", None, raising=False)
    app.state.adapters = replace(adapters, display_sync=None)

    response = client.put(f"{BASE}/standard/happy", json={"token": token}, headers=HEADERS)

    assert response.status_code == 503
    assert adapters.platform.override_display_asset_calls == []


def test_preview_rejects_multiple_files_before_conversion(client: TestClient, adapters: FakeAdapterBundle) -> None:
    response = client.post(
        f"{BASE}/standard/happy/preview",
        files=[("file", ("one.gif", b"one")), ("file", ("two.gif", b"two"))],
        headers=HEADERS,
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "display_asset_invalid"
    assert adapters.asset_converter.convert_calls == []


@pytest.mark.parametrize("operation", ["list", "preview", "put", "delete", "sync"])
@pytest.mark.parametrize("version", [None, 10])
def test_asset_operations_require_ready_platform_before_calling_tools(
    client: TestClient, adapters: FakeAdapterBundle, operation: str, version: int | None
) -> None:
    assert adapters.platform.installed is not None
    adapters.platform.installed = replace(adapters.platform.installed, version=version) if version is not None else None
    adapters.platform.display_error = PlatformCommandError("display_assets", "unsupported command")
    path = f"{BASE}/standard/happy"
    if operation == "list":
        response = client.get(f"{BASE}/standard")
    elif operation == "preview":
        response = client.post(f"{path}/preview", files={"file": ("face.gif", b"source")}, headers=HEADERS)
    elif operation == "put":
        response = client.put(path, json={"token": "unused"}, headers=HEADERS)
    elif operation == "delete":
        response = client.delete(path, headers=HEADERS)
    else:
        response = client.post(f"{BASE}/sync", headers=HEADERS)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "platform_not_ready"
    assert adapters.platform.display_assets_status_calls == 0
    assert adapters.platform.override_display_asset_calls == []
    assert adapters.platform.sync_display_assets_calls == []
    assert adapters.asset_converter.convert_calls == []


@pytest.mark.parametrize(
    "variant, overridden, original",
    [
        ("default", False, False),
        ("default", True, True),
        ("override", True, True),
        ("override", False, True),
        ("override", True, False),
        ("override", False, False),
    ],
)
def test_standard_source_reads_requested_variant_without_tools_or_locks(
    client: TestClient, adapters: FakeAdapterBundle, variant: str, overridden: bool, original: bool
) -> None:
    adapters.standard_assets.sources["happy"] = b'{"v":"default"}'
    if original:
        token = _preview(client)["token"]
        assert client.put(f"{BASE}/standard/happy", json={"token": token}, headers=HEADERS).status_code == 200
    adapters.platform.display_assets = replace(
        adapters.platform.display_assets, standard=(replace(STANDARD, overridden=overridden),)
    )
    adapters.platform.display_assets_status_calls = 0
    adapters.platform.display_error = DisplayToolError("preview must not call the tool")

    with adapters.state.lock_apps(), adapters.state.lock_run():
        response = client.get(f"{BASE}/standard/happy/source", params={"variant": variant})

    assert response.status_code == (404 if variant == "override" and not original else 200)
    assert adapters.platform.display_assets_status_calls == 0
    if response.status_code == 200:
        assert response.content == (b"source" if variant == "override" else b'{"v":"default"}')
        assert response.headers["content-type"] == ("image/gif" if variant == "override" else "application/json")
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("variant", ["default", "override"])
@pytest.mark.parametrize("name", ["unknown", "include", "UPPER", "a" * 41, "happy%2Fother"])
def test_standard_source_rejects_invalid_or_unknown_names(client: TestClient, name: str, variant: str) -> None:
    assert client.get(f"{BASE}/standard/{name}/source", params={"variant": variant}).status_code == 404


def test_standard_source_returns_not_found_without_bundled_original(client: TestClient) -> None:
    assert client.get(f"{BASE}/standard/happy/source", params={"variant": "default"}).status_code == 404


@pytest.mark.parametrize("variant", [None, "other"])
def test_standard_source_requires_an_explicit_supported_variant(client: TestClient, variant: str | None) -> None:
    params = {} if variant is None else {"variant": variant}
    assert client.get(f"{BASE}/standard/happy/source", params=params).status_code == 422


@pytest.mark.parametrize(
    "path",
    [f"{BASE}/standard/happy/source?variant=default", "/api/v1/apps/zip.small/assets/wave/source"],
)
def test_asset_sources_require_session_header_even_with_cookie(client: TestClient, path: str) -> None:
    assert client.cookies
    del client.headers["X-Palmimo-Session"]

    response = client.get(path)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "not_authenticated"


@pytest.fixture
def disk_previews(
    app: FastAPI, adapters: FakeAdapterBundle, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[DisplayAssetPreviews]:
    store = DisplayAssetPreviews(tmp_path / "previews", adapters.asset_converter, adapters.clock.monotonic)
    monkeypatch.setattr(app.state, "adapters", replace(app.state.adapters, display_previews=store))
    try:
        yield store
    finally:
        store.shutdown()


@pytest.mark.parametrize("name", ["happy", "retired"])
def test_reset_and_orphan_deletion_remove_saved_original(
    client: TestClient, disk_previews: DisplayAssetPreviews, name: str
) -> None:
    token = _preview(client)["token"]
    assert client.put(f"{BASE}/standard/happy", json={"token": token}, headers=HEADERS).status_code == 200
    originals = disk_previews.originals
    if name == "retired":
        (originals / "happy.gif").rename(originals / "retired.gif")
    assert (originals / f"{name}.gif").read_bytes() == b"source"

    assert client.delete(f"{BASE}/standard/{name}", headers=HEADERS).status_code == 200

    assert not (originals / f"{name}.gif").exists()


def test_replacement_updates_original_and_removes_previous_extension(
    client: TestClient, disk_previews: DisplayAssetPreviews
) -> None:
    for filename, content in [("a.gif", b"first"), ("a.png", b"second")]:
        response = client.post(f"{BASE}/standard/happy/preview", files={"file": (filename, content)}, headers=HEADERS)
        assert response.status_code == 200
        assert (
            client.put(f"{BASE}/standard/happy", json={"token": response.json()["token"]}, headers=HEADERS).status_code
            == 200
        )
    originals = disk_previews.originals
    assert sorted(path.name for path in originals.iterdir()) == ["happy.png"]
    assert (originals / "happy.png").read_bytes() == b"second"


def test_failed_override_preserves_previous_original(
    client: TestClient,
    adapters: FakeAdapterBundle,
    disk_previews: DisplayAssetPreviews,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _preview(client)["token"]
    assert client.put(f"{BASE}/standard/happy", json={"token": first}, headers=HEADERS).status_code == 200
    replacement = client.post(
        f"{BASE}/standard/happy/preview", files={"file": ("new.png", b"new")}, headers=HEADERS
    ).json()["token"]

    def fail(name: str, path: Path | None) -> None:
        raise DisplayToolError("failed override")

    monkeypatch.setattr(adapters.platform, "override_display_asset", fail)
    assert client.put(f"{BASE}/standard/happy", json={"token": replacement}, headers=HEADERS).status_code == 500
    assert disk_previews.read_original("happy") == (b"source", "image/gif")


@pytest.mark.parametrize("stage", ["prepare", "commit"])
def test_original_storage_failure_preserves_saved_state_or_schedules_sync(
    client: TestClient,
    adapters: FakeAdapterBundle,
    disk_previews: DisplayAssetPreviews,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    from contextlib import contextmanager

    first = _preview(client)["token"]
    assert client.put(f"{BASE}/standard/happy", json={"token": first}, headers=HEADERS).status_code == 200
    replacement = client.post(
        f"{BASE}/standard/happy/preview", files={"file": ("new.png", b"new")}, headers=HEADERS
    ).json()["token"]
    adapters.platform.override_display_asset_calls.clear()
    adapters.platform.sync_display_assets_calls.clear()

    @contextmanager
    def fail(name: str, preview: object) -> Iterator[None]:
        if stage == "prepare":
            raise OSError("disk full")
        yield
        raise OSError("rename failed")

    monkeypatch.setattr(disk_previews, "save_original", fail)
    response = client.put(f"{BASE}/standard/happy", json={"token": replacement}, headers=HEADERS)
    assert response.status_code == 500
    assert len(adapters.platform.override_display_asset_calls) == (0 if stage == "prepare" else 1)
    assert adapters.platform.sync_display_assets_calls == ([] if stage == "prepare" else [None])
    assert disk_previews.read_original("happy") == ((b"source", "image/gif") if stage == "prepare" else None)


@pytest.mark.parametrize("uninstall_fails", [False, True])
def test_manual_sync_queues_orphan_cleanup_and_runs_only_flash_sync_in_request(
    client: TestClient,
    app: FastAPI,
    adapters: FakeAdapterBundle,
    monkeypatch: pytest.MonkeyPatch,
    uninstall_fails: bool,
) -> None:
    actions: list[str] = []
    original_uninstall = adapters.platform.uninstall_display_assets

    def uninstall(app_id: str) -> None:
        actions.append(app_id)
        if uninstall_fails:
            raise DisplayToolError("busy orphan")
        original_uninstall(app_id)

    def sync(app_id: str | None) -> DisplaySyncResult:
        assert app_id is None
        actions.append("sync")
        return DisplaySyncResult("synced", (), (), None)

    monkeypatch.setattr(adapters.platform, "uninstall_display_assets", uninstall)
    monkeypatch.setattr(adapters.platform, "sync_display_assets", sync)
    result = client.post(f"{BASE}/sync", headers=HEADERS)
    assert result.status_code == 200
    assert actions == ["sync"]
    app.state.periodic_scheduler.tick()
    assert actions == ["sync", "zip.small"]
    assert ("zip.small" in adapters.platform.display_assets.apps) is uninstall_fails
    assert adapters.state.read_display_sync() is None


def test_put_reports_capacity_conflict_from_the_tool(
    client: TestClient, adapters: FakeAdapterBundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    def capacity_error(name: str, path: Path | None) -> None:
        raise DisplayToolError("store filled after preview", short_by=4096)

    first = _preview(client)["token"]
    assert client.put(f"{BASE}/standard/happy", json={"token": first}, headers=HEADERS).status_code == 200
    replacement = client.post(
        f"{BASE}/standard/happy/preview", files={"file": ("new.png", b"new")}, headers=HEADERS
    ).json()["token"]
    monkeypatch.setattr(adapters.platform, "override_display_asset", capacity_error)
    response = client.put(f"{BASE}/standard/happy", json={"token": replacement}, headers=HEADERS)
    assert response.status_code == 409
    assert response.json()["error"] == {"code": "display_capacity_exceeded", "params": {"short_by": 4096}}
    original = client.get(f"{BASE}/standard/happy/source", params={"variant": "override"})
    assert original.status_code == 200
    assert original.content == b"source"


def test_display_sync_reason_requires_full_session(
    client: TestClient, app: FastAPI, adapters: FakeAdapterBundle
) -> None:
    adapters.state.write_display_sync(DisplaySyncPending(True, "/private/tool/details", None))
    assert client.get("/api/v1/system/status").json()["display_sync"]["reason"] == "/private/tool/details"
    with TestClient(app) as anonymous:
        assert anonymous.get("/api/v1/system/status").json()["display_sync"] == {
            "pending": True,
            "running": False,
            "reason": None,
        }
