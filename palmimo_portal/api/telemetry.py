from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any, BinaryIO, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask

from palmimo_portal.api.deps import require_auth, require_full_session, require_provisioned
from palmimo_portal.api.errors import PortalError
from palmimo_portal.core.telemetry import (
    TelemetryHeaderReentryRequiredError,
    TelemetrySettings,
    TelemetryValidationError,
    default_settings,
    settings_to_json,
)
from palmimo_portal.core.telemetry_apply import TelemetryApplyError, TelemetryService, TelemetrySnapshot
from palmimo_portal.core.telemetry_files import MAX_TAIL_BYTES, active_record_paths, parse_record_line, record_signal
from palmimo_portal.ports import (
    PolkitDeniedError,
    TelemetryConfigRejectedError,
    TelemetryFileNotFoundError,
    TelemetryFilesPort,
)


router = APIRouter(
    prefix="/api/v1/telemetry",
    tags=["telemetry"],
    dependencies=[Depends(require_provisioned), Depends(require_auth), Depends(require_full_session)],
)


class TelemetryModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class HostMetricsSettings(TelemetryModel):
    enabled: bool
    interval_seconds: int
    scrapers: list[str]


class FileDestinationSettings(TelemetryModel):
    path_prefix: str
    max_megabytes: int
    max_backups: int
    max_days: int


class TelemetryHeaderInput(TelemetryModel):
    name: str
    value: str | None = None
    keep: bool | None = None


class OtlpHttpSettingsInput(TelemetryModel):
    endpoint: str
    headers: list[TelemetryHeaderInput]
    compression: str
    queue_megabytes: int


class TelemetryDestinationInput(TelemetryModel):
    id: str | None = None
    kind: Literal["file", "otlp_http"]
    label: str
    signals: list[str]
    file: FileDestinationSettings | None = None
    otlp_http: OtlpHttpSettingsInput | None = None


class TelemetrySettingsInput(TelemetryModel):
    host_metrics: HostMetricsSettings
    destinations: list[TelemetryDestinationInput]


class TelemetryHeaderView(TelemetryModel):
    name: str
    has_value: bool


class OtlpHttpSettingsView(TelemetryModel):
    endpoint: str
    headers: list[TelemetryHeaderView]
    compression: str
    queue_megabytes: int


class TelemetryDestinationView(TelemetryModel):
    id: str
    kind: Literal["file", "otlp_http"]
    label: str
    signals: list[str]
    file: FileDestinationSettings | None = Field(default=None, exclude_if=lambda value: value is None)
    otlp_http: OtlpHttpSettingsView | None = Field(default=None, exclude_if=lambda value: value is None)


class TelemetrySettingsView(TelemetryModel):
    host_metrics: HostMetricsSettings
    destinations: list[TelemetryDestinationView]


class TelemetryUnitView(TelemetryModel):
    active_state: str
    sub_state: str


class TelemetryStatusView(TelemetryModel):
    journald_readable: bool | None
    unit: TelemetryUnitView
    source: Literal["portal", "default", "unknown"]
    reason: Literal["missing", "unreadable", "invalid", "validate_timeout", "unknown"] | None
    applied: bool
    healthy: bool
    applying: bool
    saved_unreadable: bool


class TelemetryView(TelemetryModel):
    available: bool
    power_available: bool
    settings: TelemetrySettingsView
    defaults: TelemetrySettingsView
    status: TelemetryStatusView


class TelemetryFileView(TelemetryModel):
    path: str
    size: int
    modified_at: float
    signal: Literal["traces", "logs", "metrics"] | None
    active: bool


class TelemetryFilesView(TelemetryModel):
    available: bool
    files: list[TelemetryFileView]


class TelemetryRecordLine(TelemetryModel):
    json_value: Any = Field(alias="json")
    text: str | None
    truncated: bool


class TelemetryFileContent(TelemetryModel):
    path: str
    lines: list[TelemetryRecordLine]
    limited: bool


def get_telemetry_service(request: Request) -> TelemetryService:
    return request.app.state.telemetry_service


def get_telemetry_files_port(request: Request) -> TelemetryFilesPort:
    return request.app.state.adapters.telemetry_files


def _public_settings(settings: TelemetrySettings) -> TelemetrySettingsView:
    raw = json.loads(settings_to_json(settings))
    raw.pop("schema")
    for destination in raw["destinations"]:
        if destination["kind"] == "otlp_http":
            destination["otlp_http"]["headers"] = [
                {"name": header["name"], "has_value": True} for header in destination["otlp_http"]["headers"]
            ]
    return TelemetrySettingsView.model_validate(raw)


def _view(snapshot: TelemetrySnapshot) -> TelemetryView:
    return TelemetryView(
        available=snapshot.available,
        power_available=snapshot.power_available,
        settings=_public_settings(snapshot.settings),
        defaults=_public_settings(default_settings()),
        status=TelemetryStatusView(
            journald_readable=(
                snapshot.launcher.journald_readable
                if snapshot.launcher and snapshot.launcher.invocation_id == snapshot.unit.invocation_id
                else None
            ),
            unit=TelemetryUnitView(active_state=snapshot.unit.active_state, sub_state=snapshot.unit.sub_state),
            source=snapshot.launcher.source if snapshot.launcher else "unknown",
            reason=snapshot.launcher.reason if snapshot.launcher else None,
            applied=snapshot.applied,
            healthy=snapshot.healthy,
            applying=snapshot.applying,
            saved_unreadable=snapshot.saved_unreadable,
        ),
    )


@router.get("", response_model=TelemetryView)
def get_telemetry(service: TelemetryService = Depends(get_telemetry_service)) -> TelemetryView:
    """Return saved telemetry settings with header values concealed."""
    return _view(service.view())


@router.put("", response_model=TelemetryView)
def put_telemetry(
    settings: TelemetrySettingsInput, service: TelemetryService = Depends(get_telemetry_service)
) -> TelemetryView:
    """Apply settings; failed starts restore the previous configuration."""
    try:
        return _view(service.apply(settings.model_dump(exclude_unset=True)))
    except TelemetryHeaderReentryRequiredError as error:
        raise PortalError(422, "telemetry_header_reentry_required", **error.params) from None
    except TelemetryValidationError as error:
        raise PortalError(422, "validation_error", **error.params) from None
    except TelemetryConfigRejectedError:
        raise PortalError(422, "telemetry_config_rejected") from None
    except PolkitDeniedError:
        raise PortalError(503, "polkit_denied") from None
    except TelemetryApplyError as error:
        if error.code == "telemetry_unavailable":
            raise PortalError(503, "telemetry_unavailable") from None
        if error.code == "telemetry_apply_timeout":
            raise PortalError(503, "telemetry_apply_timeout") from None
        if error.code == "telemetry_storage_failed":
            raise PortalError(503, "telemetry_storage_failed") from None
        raise PortalError(422, "telemetry_config_failed_to_start", **error.params) from None


@router.get("/files", response_model=TelemetryFilesView)
def get_telemetry_files(
    request: Request,
    files: TelemetryFilesPort = Depends(get_telemetry_files_port),
    service: TelemetryService = Depends(get_telemetry_service),
) -> TelemetryFilesView:
    records = files.list_files()
    if records is None:
        return TelemetryFilesView(available=False, files=[])
    settings, _ = service.saved_settings()
    active = active_record_paths(settings, str(request.app.state.settings.telemetry_log_dir))
    return TelemetryFilesView(
        available=True,
        files=[
            TelemetryFileView(
                path=record.path,
                size=record.size,
                modified_at=record.modified_at,
                signal=record_signal(record.path),
                active=record.path in active,
            )
            for record in sorted(records, key=lambda record: (-record.modified_at, record.path))
        ],
    )


@router.get("/files/content", response_model=TelemetryFileContent)
def get_telemetry_file_content(
    path: str,
    lines: int = Query(default=100, ge=1, le=500),
    files: TelemetryFilesPort = Depends(get_telemetry_files_port),
) -> TelemetryFileContent:
    """Return the last lines oldest first; oversized lines contain only their first MiB."""
    try:
        records = files.tail(path, lines)
    except TelemetryValidationError as error:
        raise PortalError(422, "validation_error", **error.params) from None
    except TelemetryFileNotFoundError:
        raise PortalError(404, "telemetry_file_not_found") from None
    parsed: list[TelemetryRecordLine] = []
    size = len(TelemetryFileContent(path=path, lines=[], limited=False).model_dump_json().encode("utf-8"))
    limited = records.limited
    for record in reversed(records.lines):
        line = parse_record_line(record)
        value = TelemetryRecordLine(json=line.json_value, text=line.text, truncated=line.truncated)
        line_size = len(value.model_dump_json(by_alias=True).encode("utf-8")) + bool(parsed)
        if size + line_size > MAX_TAIL_BYTES:
            limited = True
            break
        parsed.append(value)
        size += line_size
    return TelemetryFileContent(path=path, lines=parsed[::-1], limited=limited)


def _record_chunks(handle: BinaryIO) -> Iterator[bytes]:
    try:
        while chunk := handle.read(64 * 1024):
            yield chunk
    finally:
        handle.close()


@router.get(
    "/files/download", response_class=StreamingResponse, responses={200: {"content": {"application/x-ndjson": {}}}}
)
def download_telemetry_file(
    path: str, files: TelemetryFilesPort = Depends(get_telemetry_files_port)
) -> StreamingResponse:
    try:
        handle = files.open(path)
    except TelemetryValidationError as error:
        raise PortalError(422, "validation_error", **error.params) from None
    except TelemetryFileNotFoundError:
        raise PortalError(404, "telemetry_file_not_found") from None
    filename = path.rsplit("/", 1)[-1]
    encoded = quote(filename, safe="")
    disposition = (
        f"attachment; filename*=utf-8''{encoded}" if encoded != filename else f'attachment; filename="{filename}"'
    )
    return StreamingResponse(
        _record_chunks(handle),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": disposition},
        background=BackgroundTask(handle.close),
    )
