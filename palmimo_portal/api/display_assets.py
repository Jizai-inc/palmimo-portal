from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import PurePath
from typing import Literal

import anyio.to_thread
from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import BaseModel
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from palmimo_portal.api.deps import require_auth, require_full_session, require_provisioned
from palmimo_portal.api.errors import PortalError
from palmimo_portal.core.apps_assets import DisplayAssetConversionError
from palmimo_portal.core.display_assets import (
    DisplayAssetCapacity,
    DisplayAssetsService,
    DisplayPreviewExpiredError,
    UnknownDisplayAssetError,
)
from palmimo_portal.ports import (
    DISPLAY_ASSET_SOURCE_MAX_BYTES,
    DISPLAY_ASSET_SOURCE_MEDIA_TYPES,
    AppsLockTimeoutError,
    DisplayAssetMessage,
    DisplayBusyError,
    DisplaySyncPort,
    DisplaySyncResult,
    DisplayToolError,
    RunLockTimeoutError,
)


logger = logging.getLogger("palmimo_portal")


def require_platform_ready(request: Request) -> None:
    if not request.app.state.start_deps.platform_ready():
        raise PortalError(409, "platform_not_ready")


router = APIRouter(
    prefix="/api/v1/display-assets",
    tags=["display-assets"],
    dependencies=[
        Depends(require_provisioned),
        Depends(require_auth),
        Depends(require_full_session),
        Depends(require_platform_ready),
    ],
)
MAX_MULTIPART_BYTES = DISPLAY_ASSET_SOURCE_MAX_BYTES + 64 * 1024


class StandardAssetInfo(BaseModel):
    name: str
    description: str | None
    translations: dict[str, dict[str, str]]
    overridden: bool
    kind: Literal["vector", "image", "gif"]
    default_kind: Literal["vector", "image", "gif"]
    bytes: int
    default_bytes: int
    params: list[str]
    default_params: list[str]


class StandardAssetsResponse(BaseModel):
    standard: list[StandardAssetInfo]
    orphan_overrides: list[str]


class DisplayAssetPreviewResponse(BaseModel):
    token: str
    kind: Literal["vector", "image", "gif"]
    bytes: int
    crc32: str
    warnings: list[DisplayAssetMessage]
    params_lost: list[str]
    capacity: DisplayAssetCapacity


class DisplayAssetPutRequest(BaseModel):
    token: str


class DisplayAssetSavedResponse(BaseModel):
    sync: DisplaySyncResult


def get_display_assets(request: Request) -> DisplayAssetsService:
    state = request.app.state
    adapters = state.adapters

    def schedule_reconcile() -> None:
        state.display_reconcile.request()
        state.periodic_scheduler.trigger("display_reconcile")

    def capacity_changed() -> None:
        state.display_reconcile.retry_capacity_failures()
        state.periodic_scheduler.trigger("display_reconcile")

    return DisplayAssetsService(
        adapters.state,
        adapters.platform,
        adapters.standard_assets,
        adapters.display_previews,
        schedule_reconcile=schedule_reconcile,
        capacity_changed=capacity_changed,
    )


def get_display_sync(request: Request) -> DisplaySyncPort:
    service: DisplaySyncPort | None = getattr(request.app.state, "display_sync", None)
    if service is None:
        service = request.app.state.adapters.display_sync
    if service is None:
        raise PortalError(503, "system_backend_unavailable")
    return service


@contextmanager
def _translate_errors() -> Iterator[None]:
    try:
        yield
    except UnknownDisplayAssetError as error:
        raise PortalError(404, "display_asset_unknown") from error
    except DisplayPreviewExpiredError as error:
        raise PortalError(409, "display_asset_preview_expired") from error
    except DisplayAssetConversionError as error:
        raise PortalError(422, "display_asset_invalid", errors=[asdict(entry) for entry in error.errors]) from error
    except (AppsLockTimeoutError, RunLockTimeoutError) as error:
        raise PortalError(409, "app_busy") from error
    except DisplayBusyError as error:
        raise PortalError(409, "display_busy") from error
    except DisplayToolError as error:
        if error.short_by is not None:
            raise PortalError(409, "display_capacity_exceeded", short_by=error.short_by) from error
        logger.error("display asset tool failed: %s", error.reason)
        raise PortalError(500, "internal_error") from error
    except OSError as error:
        logger.error("display asset source storage failed: %s", error)
        raise PortalError(500, "internal_error") from error


@router.get("/standard")
def list_standard_assets(service: DisplayAssetsService = Depends(get_display_assets)) -> StandardAssetsResponse:
    """Include uncatalogued system assets and orphan overrides; translations are selected by the client."""
    with _translate_errors():
        status, catalog = service.listing()
    return StandardAssetsResponse(
        standard=[
            StandardAssetInfo(
                **asdict(row),
                description=catalog.get(row.name, {}).get("description"),
                translations=catalog.get(row.name, {}).get("translations", {}),
            )
            for row in status.standard
        ],
        orphan_overrides=list(status.orphan_overrides),
    )


class _PreviewMultipartParser(MultiPartParser):
    file_bytes = 0
    complete = False

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        self.file_bytes += end - start
        if self.file_bytes > DISPLAY_ASSET_SOURCE_MAX_BYTES:
            raise MultiPartException("Preview file is too large.")
        super().on_part_data(data, start, end)

    def on_end(self) -> None:
        self.complete = True


async def _bounded_preview_stream(request: Request) -> AsyncGenerator[bytes, None]:
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > MAX_MULTIPART_BYTES:
            raise MultiPartException("Preview multipart body is too large.")
        yield chunk


async def _read_preview_upload(request: Request) -> tuple[bytes, str]:
    content_type, _ = parse_options_header(request.headers.get("content-type"))
    if content_type != b"multipart/form-data":
        raise PortalError(422, "display_asset_invalid")
    parser = _PreviewMultipartParser(request.headers, _bounded_preview_stream(request), max_files=1, max_fields=0)
    try:
        form = await parser.parse()
    except (MultiPartException, MultipartParseError, LookupError) as error:
        raise PortalError(422, "display_asset_invalid") from error
    try:
        file = form.get("file")
        if not parser.complete or not isinstance(file, UploadFile):
            raise PortalError(422, "display_asset_invalid")
        suffix = PurePath(file.filename or "").suffix.lower()
        if suffix not in DISPLAY_ASSET_SOURCE_MEDIA_TYPES:
            raise PortalError(422, "display_asset_invalid")
        return await file.read(), suffix
    finally:
        await form.close()


@router.post(
    "/standard/{name}/preview",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {
                            "file": {"type": "string", "contentMediaType": "application/octet-stream"},
                        },
                    }
                }
            },
        }
    },
)
async def preview_standard_asset(
    name: str,
    request: Request,
    service: DisplayAssetsService = Depends(get_display_assets),
) -> DisplayAssetPreviewResponse:
    """Accept up to 16 MiB; preview tokens are bound to the asset name and expire after ten minutes."""
    with _translate_errors():
        service.require_standard(name)
        content, suffix = await _read_preview_upload(request)
        preview, lost, capacity = await anyio.to_thread.run_sync(service.preview, name, content, suffix)
    conversion = preview.conversion
    assert conversion.kind is not None and conversion.bytes is not None and conversion.crc32 is not None
    return DisplayAssetPreviewResponse(
        token=preview.token,
        kind=conversion.kind,
        bytes=conversion.bytes,
        crc32=conversion.crc32,
        warnings=list(conversion.warnings),
        params_lost=lost,
        capacity=capacity,
    )


@router.get(
    "/standard/{name}/source",
    response_class=Response,
    responses={200: {"content": {media: {} for media in ("image/png", "image/jpeg", "image/gif", "application/json")}}},
)
def get_standard_asset_source(
    name: str,
    variant: Literal["default", "override"],
    service: DisplayAssetsService = Depends(get_display_assets),
) -> Response:
    """Read the selected original up to 16 MiB, without privileged tools or locks; missing originals return 404."""
    with _translate_errors():
        content, media_type = service.source(name, variant)
    return Response(
        content, media_type=media_type, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    )


@router.put("/standard/{name}")
def put_standard_asset(
    name: str,
    body: DisplayAssetPutRequest,
    request: Request,
    service: DisplayAssetsService = Depends(get_display_assets),
) -> DisplayAssetSavedResponse:
    """Recheck capacity before saving; a busy sync leaves the override saved for a later retry."""
    with _translate_errors():
        service.require_standard(name)
        return DisplayAssetSavedResponse(sync=service.put(name, body.token, get_display_sync(request)))


@router.delete("/standard/{name}")
def delete_standard_asset(
    name: str,
    service: DisplayAssetsService = Depends(get_display_assets),
    sync: DisplaySyncPort = Depends(get_display_sync),
) -> DisplayAssetSavedResponse:
    """Reset standard overrides, including names removed from the current bundle."""
    with _translate_errors():
        return DisplayAssetSavedResponse(sync=service.delete(name, sync))


@router.post("/sync")
def sync_display_assets(
    service: DisplayAssetsService = Depends(get_display_assets),
    sync: DisplaySyncPort = Depends(get_display_sync),
) -> DisplaySyncResult:
    """Wait for synchronization, up to the tool's 300-second budget."""
    with _translate_errors():
        return service.sync(sync)
