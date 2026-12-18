from __future__ import annotations

import shutil
import stat
from collections.abc import Callable
from os import chown, getuid
from pathlib import Path

from palmimo_portal.core.os_group import apps_gid


class DirectoryAppDataPort:
    def __init__(self, purge_unit: Callable[[str], None] | None = None) -> None:
        self._purge_unit = purge_unit

    def prepare(self, path: Path, *, repair: bool) -> None:
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not repair:
                return
            path.mkdir(mode=0o770, exist_ok=True)
            info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != getuid():
            raise OSError(f"{path} must be a directory owned by the Portal")
        if not repair:
            return
        gid = apps_gid()
        if gid is not None and info.st_gid != gid:
            chown(path, -1, gid)
        elif stat.S_IMODE(info.st_mode) == 0o2770:
            return
        path.chmod(0o2770)

    def children(self, root: Path) -> list[Path]:
        try:
            return list(root.iterdir())
        except FileNotFoundError:
            return []

    def move(self, source: Path, target: Path) -> bool:
        try:
            source.rename(target)
        except FileNotFoundError:
            try:
                source.lstat()
            except FileNotFoundError:
                return False
            raise
        return True

    def purge(self, path: Path) -> None:
        failure: Exception | None = None
        try:
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                if not shutil.rmtree.avoids_symlink_attacks:
                    raise OSError("safe recursive removal is unavailable")
                shutil.rmtree(path)
            else:
                path.unlink()
        except Exception as error:
            failure = error
        if not self._exists(path):
            return
        if self._purge_unit is not None:
            try:
                self._purge_unit(path.name)
            except Exception as error:
                failure = error
            if not self._exists(path):
                return
        reason = f": {failure}" if failure is not None else ""
        raise OSError(f"could not purge {path}{reason}") from failure

    @staticmethod
    def _exists(path: Path) -> bool:
        try:
            path.lstat()
        except FileNotFoundError:
            return False
        return True
