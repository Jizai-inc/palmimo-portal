from __future__ import annotations

from collections.abc import Iterator
from typing import BinaryIO
from urllib.parse import quote

from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask


def _file_chunks(handle: BinaryIO, size: int) -> Iterator[bytes]:
    try:
        remaining = size
        while remaining > 0 and (chunk := handle.read(min(remaining, 64 * 1024))):
            remaining -= len(chunk)
            yield chunk
    finally:
        handle.close()


def file_download(
    handle: BinaryIO, size: int, path: str, media_type: str, *, headers: dict[str, str] | None = None
) -> StreamingResponse:
    filename = path.rsplit("/", 1)[-1]
    encoded = quote(filename, safe="")
    disposition = (
        f"attachment; filename*=utf-8''{encoded}" if encoded != filename else f'attachment; filename="{filename}"'
    )
    return StreamingResponse(
        _file_chunks(handle, size),
        media_type=media_type,
        headers={**(headers or {}), "Content-Disposition": disposition},
        background=BackgroundTask(handle.close),
    )
