from __future__ import annotations

import codecs
import logging
from contextlib import ExitStack
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Literal

from palmimo_portal.core.relative_paths import is_relative_path
from palmimo_portal.ports import AppsLockTimeoutError, AppsStateFileState


if TYPE_CHECKING:
    from palmimo_portal.core.apps_jobs import AppsJobContext


APP_DATA_PLATFORM_VERSION = 14

logger = logging.getLogger("palmimo_portal")


def app_data_supported(ctx: AppsJobContext) -> bool:
    if not ctx.app_data_roots_valid:
        return False
    installed = ctx.platform.read_installed() if ctx.platform is not None else None
    return installed is not None and installed.version >= APP_DATA_PLATFORM_VERSION


DEFAULT_APP_DATA_PREVIEW_BYTES = 64 * 1024
MAX_APP_DATA_PREVIEW_BYTES = 1024 * 1024
MAX_APP_DATA_IMAGE_BYTES = 16 * 1024 * 1024
APP_DATA_IMAGE_SIGNATURE_BYTES = 12
APP_DATA_SWEEP_RETRY_SECONDS = 2.0

AppDataImageType = Literal["image/png", "image/jpeg", "image/gif", "image/webp"]


def is_app_data_path(path: str) -> bool:
    return not path or (is_relative_path(path) and not {"", "."}.intersection(path.split("/")))


def decode_app_data_preview(data: bytes, *, limited: bool) -> str | None:
    if b"\0" in data:
        return None
    try:
        return codecs.getincrementaldecoder("utf-8")().decode(data, final=not limited)
    except UnicodeDecodeError:
        return None


def sniff_app_data_image(data: bytes) -> AppDataImageType | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def trash_app_data(ctx: AppsJobContext, source: Path) -> Path | None:
    target = ctx.app_data_trash_dir / ctx.new_id()
    return target if ctx.app_data_port.move(source, target) else None


def purge_trashed_app_data(ctx: AppsJobContext, path: Path) -> str | None:
    try:
        ctx.app_data_port.purge(path)
    except Exception as error:
        logger.warning("apps: app data purge failed path=%s: %s", path, error)
        return str(path)
    return None


def remove_app_data(ctx: AppsJobContext, source: Path) -> str | None:
    target = trash_app_data(ctx, source)
    return purge_trashed_app_data(ctx, target) if target is not None else None


def clean_app_data(ctx: AppsJobContext, *, orphan_only: bool = False, stopped: Event | None = None) -> list[str]:
    leftovers: list[str] = []
    for root in (ctx.app_data_trash_dir, ctx.app_data_dir):
        if stopped is not None and stopped.is_set():
            break
        try:
            children = ctx.app_data_port.children(root)
        except Exception as error:
            logger.warning("apps: could not list app data path=%s: %s", root, error)
            leftovers.append(str(root))
            continue
        for child in children:
            if stopped is not None and stopped.is_set():
                return leftovers
            try:
                if root == ctx.app_data_trash_dir:
                    leftover = purge_trashed_app_data(ctx, child)
                elif orphan_only:
                    leftover = _remove_orphan(ctx, child, stopped)
                else:
                    leftover = remove_app_data(ctx, child)
            except Exception as error:
                logger.warning("apps: could not move app data path=%s: %s", child, error)
                leftover = str(child)
            if leftover is not None:
                leftovers.append(leftover)
    return leftovers


def _remove_orphan(ctx: AppsJobContext, child: Path, stopped: Event | None) -> str | None:
    assert ctx.state is not None
    state, status = ctx.state.read_apps_state_with_status()
    if child.name in state.apps or status not in {AppsStateFileState.ABSENT, AppsStateFileState.PRESENT}:
        return None
    with ExitStack() as locks:
        deferred = False
        while stopped is None or not stopped.is_set():
            try:
                locks.enter_context(ctx.state.lock_apps())
                break
            except AppsLockTimeoutError:
                if stopped is None:
                    raise
                if not deferred:
                    logger.info("apps: app data sweep deferred by apps.lock path=%s", child)
                    deferred = True
                stopped.wait(APP_DATA_SWEEP_RETRY_SECONDS)
        else:
            return None
        state, status = ctx.state.read_apps_state_with_status()
        if child.name in state.apps or status not in {
            AppsStateFileState.ABSENT,
            AppsStateFileState.PRESENT,
        }:
            return None
        target = trash_app_data(ctx, child)
    return purge_trashed_app_data(ctx, target) if target is not None else None


def sweep_app_data(ctx: AppsJobContext, stopped: Event | None = None) -> None:
    stopped = stopped or Event()
    try:
        if not stopped.is_set() and app_data_supported(ctx):
            clean_app_data(ctx, orphan_only=True, stopped=stopped)
    except Exception:
        logger.exception("apps: app data sweep failed at startup")
