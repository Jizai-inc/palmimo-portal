"""Real :class:`~palmimo_portal.ports.DiskPort`: ``os.statvfs``."""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from palmimo_portal.adapters.atomic_write import fsync_dir
from palmimo_portal.adapters.directory_usage import directory_usage
from palmimo_portal.adapters.relative_files import directory_at
from palmimo_portal.ports import AppDataUsage, DiskPort


#: An app's virtual environment alone can hold tens of thousands of files.
_MAX_USAGE_ENTRIES = 200_000


class OsDiskPort(DiskPort):
    def free_bytes(self, path: Path) -> int:
        # statvfs needs an existing path; an app job's disk precheck runs
        # against `apps_dir`, which the deploy contract guarantees exists
        # (StateDirectory=palmimo -- see design doc 2.1).
        stats = os.statvfs(path)
        return stats.f_bavail * stats.f_frsize

    def total_bytes(self, path: Path) -> int:
        stats = os.statvfs(path)
        return stats.f_blocks * stats.f_frsize

    def usage(self, paths: Sequence[Path]) -> AppDataUsage:
        return directory_usage([directory_at(path) for path in paths], max_entries=_MAX_USAGE_ENTRIES)

    @contextmanager
    def temporary_directory(self, parent: Path) -> Iterator[Path]:
        parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=parent) as work:
            yield Path(work)

    def sync_directory(self, path: Path) -> None:
        fsync_dir(path)
