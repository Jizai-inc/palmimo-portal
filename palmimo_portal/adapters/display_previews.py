from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from palmimo_portal.adapters.display_assets import _read_regular, valid_asset_name
from palmimo_portal.ports import (
    DISPLAY_ASSET_SOURCE_MAX_BYTES,
    DISPLAY_ASSET_SOURCE_MEDIA_TYPES,
    PREVIEW_MAX_BYTES,
    PREVIEW_MAX_COUNT,
    PREVIEW_TTL_SECONDS,
    DisplayAssetConversion,
    DisplayAssetConverterPort,
    DisplayAssetPreview,
    DisplayBusyError,
)


logger = logging.getLogger("palmimo_portal")

_CLEANUP_RETRY_SECONDS = 30.0


@dataclass(frozen=True)
class _PreviewEntry:
    preview: DisplayAssetPreview
    deadline: float
    converted_size: int
    source_size: int

    @property
    def size(self) -> int:
        return self.converted_size + self.source_size


@dataclass
class DisplayAssetPreviews:
    directory: Path
    converter: DisplayAssetConverterPort
    monotonic: Callable[[], float] = time.monotonic
    initialize: bool = True
    _entries: dict[str, _PreviewEntry] = field(default_factory=dict, init=False)
    _pending_cleanup: dict[str, dict[Path, int]] = field(default_factory=dict, init=False)
    _cleanup_retry_at: float | None = field(default=None, init=False)
    _reservations: dict[str, int] = field(default_factory=dict, init=False)
    _timer: threading.Timer | None = field(default=None, init=False)
    _timer_deadline: float | None = field(default=None, init=False)
    _closed: bool = field(default=False, init=False)
    _lock: threading.Condition = field(default_factory=threading.Condition, init=False)
    _conversion_slots: threading.BoundedSemaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(2), init=False
    )
    _initialized: bool = field(default=False, init=False)
    _leased: dict[str, int] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        if self.initialize:
            self._prepare()

    def _prepare(self) -> None:
        if self._initialized:
            return
        if self.directory.is_symlink():
            raise ValueError("preview directory cannot be a symlink")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path in self.directory.iterdir():
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        for path in self.directory.parent.iterdir():
            if re.fullmatch(r"[0-9a-f]{32}\.bin", path.name):
                path.unlink()
        if self.originals.is_dir() and not self.originals.is_symlink():
            for path in self.originals.iterdir():
                if re.match(r"\.[0-9a-f]{32}(?:-|\.)", path.name):
                    path.unlink()
        self._initialized = True

    def startup(self) -> None:
        with self._lock:
            self._closed = False
            self._sweep(self.monotonic())
            self._schedule_sweep()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._schedule_sweep()
            self._lock.notify_all()

    def _schedule_sweep(self) -> None:
        deadline = None
        if not self._closed:
            deadlines = [entry.deadline for token, entry in self._entries.items() if token not in self._leased]
            if self._cleanup_retry_at is not None:
                deadlines.append(self._cleanup_retry_at)
            deadline = min(deadlines, default=None)
        if deadline == self._timer_deadline:
            return
        if self._timer is not None:
            self._timer.cancel()
        self._timer = None
        self._timer_deadline = deadline
        if deadline is None:
            return

        def sweep() -> None:
            with self._lock:
                if self._timer is not timer:
                    return
                self._timer = None
                self._timer_deadline = None
                now = self.monotonic()
                retry_due = self._cleanup_retry_at is not None and now >= self._cleanup_retry_at
                self._sweep(now, retry_cleanup=retry_due)
                self._schedule_sweep()

        timer = threading.Timer(max(0.0, deadline - self.monotonic()), sweep)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _reserve(self, token: str, source_size: int) -> int:
        with self._lock:
            self._prepare()
            self._sweep(self.monotonic())
            try:
                if self._closed or source_size >= PREVIEW_MAX_BYTES:
                    raise DisplayBusyError()
                # A conversion can leave files behind even when no token is published.
                while (
                    len(self._entries) + len(self._pending_cleanup) + len(self._reservations) >= PREVIEW_MAX_COUNT
                    or self._available_bytes() <= source_size
                ):
                    if not self._evict_oldest():
                        raise DisplayBusyError()
                # Leave room for a second conversion when the cache is empty.
                output_limit = min(self._available_bytes() - source_size, max(1, PREVIEW_MAX_BYTES // 2 - source_size))
                self._reservations[token] = source_size + output_limit
                return output_limit
            finally:
                self._schedule_sweep()

    def _grow_reservation(self, token: str, output_limit: int) -> int:
        with self._lock:
            try:
                if self._closed:
                    raise DisplayBusyError()
                while (additional_bytes := self._available_bytes()) <= 0:
                    if not self._evict_oldest():
                        raise DisplayBusyError()
                self._reservations[token] += additional_bytes
                return output_limit + additional_bytes
            finally:
                self._schedule_sweep()

    def _evict_oldest(self) -> bool:
        oldest = next((token for token in self._entries if token not in self._leased), None)
        if oldest is None:
            return False
        self._delete(oldest)
        return True

    def create(self, name: str, content: bytes, suffix: str) -> DisplayAssetPreview:
        suffix = suffix.lower()
        if suffix not in DISPLAY_ASSET_SOURCE_MEDIA_TYPES:
            raise ValueError("unsupported source extension")
        if not self._conversion_slots.acquire(blocking=False):
            raise DisplayBusyError()
        try:
            return self._create(name, content, suffix)
        finally:
            self._conversion_slots.release()

    def _create(self, name: str, content: bytes, suffix: str) -> DisplayAssetPreview:
        token = secrets.token_hex(16)
        destination = self.directory / f"{token}.bin"
        original = self.directory / f"{token}{suffix}"
        limit = self._reserve(token, len(content))
        try:
            original.write_bytes(content)
            conversion = self._convert(token, original, destination, limit)
            preview = DisplayAssetPreview(token, name, destination, conversion, original)
            if conversion.ok:
                converted_size = destination.stat().st_size
                source_size = original.stat().st_size
                with self._lock:
                    if self._closed or converted_size + source_size > self._reservations[token]:
                        raise DisplayBusyError()
                    self._entries[token] = _PreviewEntry(
                        preview, self.monotonic() + PREVIEW_TTL_SECONDS, converted_size, source_size
                    )
                    del self._reservations[token]
                    self._schedule_sweep()
            else:
                self._discard_unpublished(token, destination, original)
            return preview
        except BaseException:
            self._discard_unpublished(token, destination, original)
            raise

    def _convert(self, token: str, original: Path, destination: Path, limit: int) -> DisplayAssetConversion:
        # Bound retries even when concurrent conversions repeatedly free space.
        retries_left = PREVIEW_MAX_COUNT + 1
        while True:
            try:
                return self.converter.convert(original, destination, max_output_bytes=limit)
            except DisplayBusyError:
                if not retries_left:
                    raise
                retries_left -= 1
                try:
                    destination.unlink(missing_ok=True)
                except OSError as error:
                    raise DisplayBusyError() from error
                limit = self._grow_reservation(token, limit)

    def _discard_unpublished(self, token: str, destination: Path, original: Path) -> None:
        with self._lock:
            self._entries.pop(token, None)
            self._reservations.pop(token, None)
            self._unlink(token, destination)
            self._unlink(token, original)
            self._schedule_sweep()

    def _available_bytes(self) -> int:
        return (
            PREVIEW_MAX_BYTES
            - sum(sum(files.values()) for files in self._pending_cleanup.values())
            - sum(entry.size for entry in self._entries.values())
            - sum(self._reservations.values())
        )

    def _sweep(self, now: float, *, retry_cleanup: bool = True) -> None:
        if retry_cleanup:
            if self._cleanup_retry_at is not None and now >= self._cleanup_retry_at:
                self._cleanup_retry_at = None
            for token, files in tuple(self._pending_cleanup.items()):
                for path, size in tuple(files.items()):
                    self._unlink(token, path, size)
        for token, entry in tuple(self._entries.items()):
            if now >= entry.deadline:
                self._delete(token)

    @property
    def originals(self) -> Path:
        return self.directory.parent / "originals"

    def read_original(self, name: str) -> tuple[bytes, str] | None:
        if not valid_asset_name(name):
            return None
        for suffix, media_type in DISPLAY_ASSET_SOURCE_MEDIA_TYPES.items():
            try:
                return _read_regular(self.originals / f"{name}{suffix}", DISPLAY_ASSET_SOURCE_MAX_BYTES), media_type
            except (OSError, ValueError):
                continue
        return None

    def delete_original(self, name: str) -> None:
        if not valid_asset_name(name):
            raise ValueError("invalid asset name")
        for suffix in DISPLAY_ASSET_SOURCE_MEDIA_TYPES:
            (self.originals / f"{name}{suffix}").unlink(missing_ok=True)

    @contextmanager
    def save_original(self, name: str, preview: DisplayAssetPreview) -> Iterator[None]:
        if not valid_asset_name(name):
            raise ValueError("invalid asset name")
        if self.originals.is_symlink():
            raise ValueError("originals directory cannot be a symlink")
        self.originals.mkdir(mode=0o700, parents=True, exist_ok=True)
        suffix = preview.source_path.suffix
        destination = self.originals / f"{name}{suffix}"
        temporary = self.originals / f".{preview.token}{suffix}"
        backups: list[tuple[Path, Path]] = []
        overridden = False
        try:
            temporary.write_bytes(_read_regular(preview.source_path, DISPLAY_ASSET_SOURCE_MAX_BYTES))
            # A process death during the override must not expose a stale original.
            for extension in DISPLAY_ASSET_SOURCE_MEDIA_TYPES:
                current = self.originals / f"{name}{extension}"
                if current.exists() or current.is_symlink():
                    backup = self.originals / f".{preview.token}-{name}{extension}"
                    os.replace(current, backup)
                    backups.append((current, backup))
            yield
            overridden = True
            os.replace(temporary, destination)
        finally:
            for current, backup in backups:
                if overridden:
                    backup.unlink(missing_ok=True)
                else:
                    os.replace(backup, current)
            temporary.unlink(missing_ok=True)

    def _read(self, name: str, token: str, now: float) -> DisplayAssetPreview | None:
        if re.fullmatch(r"[0-9a-f]{32}", token) is None:
            return None
        entry = self._entries.get(token)
        if entry is None:
            return None
        preview = entry.preview
        if now >= entry.deadline or not preview.path.is_file() or preview.path.is_symlink():
            self._delete(token)
            return None
        return preview if preview.name == name else None

    @contextmanager
    def open(self, name: str, token: str) -> Iterator[DisplayAssetPreview | None]:
        with self._lock:
            now = self.monotonic()
            self._sweep(now)
            preview = self._read(name, token, now)
            if preview is not None:
                self._leased[token] = self._leased.get(token, 0) + 1
            self._schedule_sweep()
        try:
            yield preview
        finally:
            if preview is not None:
                with self._lock:
                    self._leased[token] -= 1
                    if self._leased[token] == 0:
                        del self._leased[token]
                        self._lock.notify_all()
                        if self.monotonic() >= self._entries[token].deadline:
                            self._delete(token)
                        self._schedule_sweep()

    def delete(self, token: str) -> None:
        with self._lock:
            self._delete(token)
            self._schedule_sweep()

    def _delete(self, token: str) -> None:
        if token in self._leased:
            return
        entry = self._entries.pop(token, None)
        if entry is not None:
            self._unlink(token, entry.preview.path, entry.converted_size)
            self._unlink(token, entry.preview.source_path, entry.source_size)

    def _unlink(self, token: str, path: Path, size: int | None = None) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            if size is None:
                try:
                    size = path.stat().st_size
                except OSError:
                    size = PREVIEW_MAX_BYTES
            self._pending_cleanup.setdefault(token, {})[path] = size
            if self._cleanup_retry_at is None:
                self._cleanup_retry_at = self.monotonic() + _CLEANUP_RETRY_SECONDS
            logger.exception("could not remove preview file %s", path)
        else:
            files = self._pending_cleanup.get(token)
            if files is not None:
                files.pop(path, None)
                if not files:
                    del self._pending_cleanup[token]
                    if not self._pending_cleanup:
                        self._cleanup_retry_at = None
