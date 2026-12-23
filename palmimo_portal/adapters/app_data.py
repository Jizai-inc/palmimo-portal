from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from os import getuid
from pathlib import Path
from typing import BinaryIO, Literal

from palmimo_portal.adapters.directory_usage import directory_usage, scan_directory
from palmimo_portal.adapters.relative_files import descend_directory, directory_at, open_regular_file
from palmimo_portal.core.os_group import apps_gid
from palmimo_portal.core.relative_paths import display_filename
from palmimo_portal.ports import AppDataEntry, AppDataUsage, InvalidAppDataRootError, NotRegularFileError
from palmimo_portal.settings import DEFAULT_APP_DATA_TRASH_DIR


_MAX_ENTRIES = 1000
_MAX_USAGE_ENTRIES = 10_000


class DirectoryAppDataPort:
    def __init__(self, purge_unit: Callable[[str], None] | None = None) -> None:
        self._purge_unit = purge_unit

    def prepare(self, path: Path, *, repair: bool) -> None:
        root = path.parent
        with _data_root(root) as base, ExitStack() as resources:
            try:
                directory = resources.enter_context(directory_at(path.name, dir_fd=base))
            except FileNotFoundError as error:
                if not repair:
                    if not os.access(".", os.W_OK | os.X_OK, dir_fd=base):
                        raise OSError(f"{root} must be a writable directory") from error
                    return
                with suppress(FileExistsError):
                    os.mkdir(path.name, mode=0o770, dir_fd=base)
                directory = resources.enter_context(directory_at(path.name, dir_fd=base))
            info = os.fstat(directory)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != getuid():
                raise OSError(f"{path} must be a directory owned by the Portal")
            if not repair:
                return
            gid = apps_gid()
            if gid is not None and info.st_gid != gid:
                os.fchown(directory, -1, gid)
            elif stat.S_IMODE(info.st_mode) == 0o2770:
                return
            os.fchmod(directory, 0o2770)

    def children(self, root: Path) -> list[Path]:
        try:
            with _data_root(root) as directory:
                return [root / name for name in os.listdir(directory)]
        except FileNotFoundError:
            return []

    def move(self, source: Path, target: Path) -> bool:
        with ExitStack() as resources:
            try:
                source_dir = resources.enter_context(_data_root(source.parent))
            except FileNotFoundError:
                return False
            if not self._exists(source_dir, source.name):
                return False
            target_dir = resources.enter_context(_data_root(target.parent))
            try:
                os.rename(source.name, target.name, src_dir_fd=source_dir, dst_dir_fd=target_dir)
            except FileNotFoundError:
                if not self._exists(source_dir, source.name):
                    return False
                raise
        return True

    def purge(self, path: Path) -> None:
        with ExitStack() as resources:
            try:
                directory = resources.enter_context(_data_root(path.parent))
            except FileNotFoundError:
                return
            self._purge_child(directory, path)

    def _purge_child(self, directory: int, path: Path) -> None:
        failure: Exception | None = None
        try:
            mode = os.stat(path.name, dir_fd=directory, follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                if not shutil.rmtree.avoids_symlink_attacks:
                    raise OSError("safe recursive removal is unavailable")
                shutil.rmtree(path.name, dir_fd=directory)
            else:
                os.unlink(path.name, dir_fd=directory)
        except Exception as error:
            failure = error
        if not self._exists(directory, path.name):
            return
        if self._purge_unit is not None and path.parent == DEFAULT_APP_DATA_TRASH_DIR:
            _require_data_root(path.parent)
            try:
                self._purge_unit(path.name)
            except Exception as error:
                failure = error
            if not self._exists(directory, path.name):
                return
        reason = f": {failure}" if failure is not None else ""
        raise OSError(f"could not purge {path}{reason}") from failure

    def entries(self, root: Path, app_id: str, path: str) -> tuple[list[AppDataEntry], bool]:
        components = path.split("/") if path else ()
        result: list[AppDataEntry] = []
        try:
            with (
                _app_directory(root, app_id) as app_dir,
                descend_directory(app_dir, components) as directory,
                scan_directory(directory) as entries,
            ):
                for index, entry in enumerate(entries):
                    if index == _MAX_ENTRIES:
                        return result, True
                    try:
                        result.append(_entry_info(directory, entry.name))
                    except FileNotFoundError:
                        continue
        except FileNotFoundError:
            if path:
                raise
        return result, False

    def usage(self, root: Path, app_id: str) -> AppDataUsage:
        return directory_usage([_app_directory(root, app_id)], max_entries=_MAX_USAGE_ENTRIES)

    def open_file(self, root: Path, app_id: str, path: str) -> tuple[BinaryIO, int]:
        components = path.split("/")
        with _app_directory(root, app_id) as app_dir, descend_directory(app_dir, components[:-1]) as directory:
            if not path:
                raise NotRegularFileError()
            return open_regular_file(directory, components[-1])

    @staticmethod
    def _exists(directory: int, name: str) -> bool:
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True


def _require_data_root(root: Path) -> None:
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise InvalidAppDataRootError(root)


@contextmanager
def _data_root(root: Path) -> Iterator[int]:
    _require_data_root(root)
    with directory_at(root) as directory:
        yield directory


@contextmanager
def _app_directory(root: Path, app_id: str) -> Iterator[int]:
    with directory_at(root) as base, directory_at(app_id, dir_fd=base) as directory:
        yield directory


def _entry_info(directory: int, name: str) -> AppDataEntry:
    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    shown_name = display_filename(name)
    kind: Literal["file", "dir", "symlink", "other"]
    if stat.S_ISREG(info.st_mode):
        kind = "file"
    elif stat.S_ISDIR(info.st_mode):
        kind = "dir"
    elif stat.S_ISLNK(info.st_mode):
        kind = "symlink"
    else:
        kind = "other"
    browsable = kind in {"file", "dir"}
    access_mode = os.R_OK | os.X_OK if kind == "dir" else os.R_OK
    readable = browsable and os.access(name, access_mode, dir_fd=directory, follow_symlinks=False)
    return AppDataEntry(shown_name, kind, info.st_size, info.st_mtime, readable, browsable and name == shown_name)
