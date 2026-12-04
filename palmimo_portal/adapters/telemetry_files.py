from __future__ import annotations

import heapq
import os
import stat
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

from palmimo_portal.core.telemetry import TelemetryValidationError
from palmimo_portal.core.telemetry_files import (
    MAX_LINE_BYTES,
    MAX_RECORD_DEPTH,
    MAX_RECORD_FILES,
    MAX_TAIL_BYTES,
    validate_record_path,
)
from palmimo_portal.ports import TelemetryFileInfo, TelemetryFileLine, TelemetryFileNotFoundError, TelemetryFileTail


_READ_SIZE = 64 * 1024
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class DirectoryTelemetryFilesPort:
    def __init__(self, root: Path) -> None:
        self.root = root

    def open(self, path: str) -> BinaryIO:
        validate_record_path(path)
        directory = None
        fd = None
        try:
            directory = os.open(self.root, _DIRECTORY_FLAGS)
            components = path.split("/")
            for component in components[:-1]:
                child = os.open(component, _DIRECTORY_FLAGS, dir_fd=directory)
                os.close(directory)
                directory = child
            fd = os.open(components[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise TelemetryFileNotFoundError()
            handle = os.fdopen(fd, "rb")
            fd = None
            return handle
        except OSError:
            raise TelemetryFileNotFoundError() from None
        finally:
            if fd is not None:
                os.close(fd)
            if directory is not None:
                os.close(directory)

    def list_files(self) -> list[TelemetryFileInfo] | None:
        try:
            directory = os.open(self.root, _DIRECTORY_FLAGS)
            try:
                files = heapq.nsmallest(
                    MAX_RECORD_FILES, self._list(directory, "", 0), key=lambda info: (-info.modified_at, info.path)
                )
            finally:
                os.close(directory)
        except OSError:
            return None
        return files

    def _list(self, directory: int, prefix: str, depth: int) -> Iterator[TelemetryFileInfo]:
        with os.scandir(directory) as entries:
            for entry in entries:
                path = f"{prefix}{entry.name}"
                try:
                    validate_record_path(path)
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode):
                        yield TelemetryFileInfo(path, info.st_size, info.st_mtime)
                    elif stat.S_ISDIR(info.st_mode) and depth + 1 < MAX_RECORD_DEPTH:
                        child = os.open(entry.name, _DIRECTORY_FLAGS, dir_fd=directory)
                        try:
                            yield from self._list(child, f"{path}/", depth + 1)
                        finally:
                            os.close(child)
                except (OSError, TelemetryValidationError):
                    continue

    def tail(self, path: str, lines: int) -> TelemetryFileTail:
        if not 1 <= lines <= 500:
            raise TelemetryValidationError("lines", "integer_out_of_range")
        result: list[TelemetryFileLine] = []
        parts: deque[bytes] = deque()
        kept = total = 0
        returned_bytes = 0
        try:
            with self.open(path) as handle:
                position = handle.seek(0, os.SEEK_END)
                if not position:
                    return TelemetryFileTail(())
                first = True
                while position > 0:
                    size = min(position, _READ_SIZE)
                    position -= size
                    handle.seek(position)
                    block = handle.read(size)
                    sections = block.split(b"\n")
                    for index, part in enumerate(reversed(sections)):
                        if first and not part:
                            first = False
                            continue
                        first = False
                        parts.appendleft(part)
                        total += len(part)
                        if returned_bytes + min(total, MAX_LINE_BYTES) > MAX_TAIL_BYTES:
                            return TelemetryFileTail(tuple(result[::-1]), limited=True)
                        kept += len(part)
                        while kept > MAX_LINE_BYTES:
                            removed = parts.pop()
                            excess = kept - MAX_LINE_BYTES
                            if len(removed) > excess:
                                parts.append(removed[:-excess])
                                kept -= excess
                            else:
                                kept -= len(removed)
                        if index < len(sections) - 1:
                            result.append(TelemetryFileLine(b"".join(parts), total > MAX_LINE_BYTES))
                            returned_bytes += kept
                            if len(result) == lines:
                                return TelemetryFileTail(tuple(result[::-1]))
                            parts.clear()
                            kept = total = 0
                result.append(TelemetryFileLine(b"".join(parts), total > MAX_LINE_BYTES))
        except OSError:
            raise TelemetryFileNotFoundError() from None
        return TelemetryFileTail(tuple(result[::-1]))
