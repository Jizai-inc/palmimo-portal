from __future__ import annotations

import errno
import os
import stat
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, field

from palmimo_portal.adapters.relative_files import directory_at
from palmimo_portal.ports import AppDataUsage


_MAX_DEPTH = 64


@contextmanager
def scan_directory(directory: int) -> Iterator[Iterator[os.DirEntry[str]]]:
    if not os.access(".", os.X_OK, dir_fd=directory):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
    with os.scandir(directory) as entries:
        yield entries


@dataclass
class _Tally:
    max_entries: int
    seen: set[tuple[int, int]] = field(default_factory=set)
    entries: int = 0
    bytes: int = 0
    files: int = 0
    unreadable: int = 0
    truncated: bool = False


def directory_usage(roots: Iterable[AbstractContextManager[int]], *, max_entries: int) -> AppDataUsage:
    """Sum the blocks allocated below ``roots``, counting a file hardlinked between them once."""
    tally = _Tally(max_entries)
    for root in roots:
        try:
            with root as directory, scan_directory(directory) as entries:
                _count(directory, entries, tally)
        except FileNotFoundError:
            continue
        except PermissionError:
            tally.unreadable += 1
    return AppDataUsage(tally.bytes, tally.truncated or tally.entries == max_entries, tally.unreadable, tally.files)


def _count(root: int, entries: Iterator[os.DirEntry[str]], tally: _Tally) -> None:
    stack = [(root, entries, ExitStack())]
    try:
        while stack and tally.entries < tally.max_entries:
            directory, entries, resources = stack[-1]
            entry = next(entries, None)
            if entry is None:
                resources.close()
                stack.pop()
                continue
            tally.entries += 1
            try:
                info = os.stat(entry.name, dir_fd=directory, follow_symlinks=False)
                inode = (info.st_dev, info.st_ino)
                if inode not in tally.seen:
                    if stat.S_ISDIR(info.st_mode):
                        if len(stack) > _MAX_DEPTH:
                            tally.truncated = True
                            continue
                        with ExitStack() as child_resources:
                            child = child_resources.enter_context(directory_at(entry.name, dir_fd=directory))
                            info = os.fstat(child)
                            inode = (info.st_dev, info.st_ino)
                            if inode in tally.seen:
                                continue
                            children = child_resources.enter_context(scan_directory(child))
                            stack.append((child, children, child_resources.pop_all()))
                    tally.seen.add(inode)
                    tally.bytes += info.st_blocks * 512
                    if stat.S_ISREG(info.st_mode):
                        tally.files += 1
            except PermissionError:
                tally.unreadable += 1
            except OSError as error:
                if error.errno in {errno.EMFILE, errno.ENFILE}:
                    tally.truncated = True
                    return
                if error.errno not in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
                    raise
    finally:
        for _, _, resources in reversed(stack):
            resources.close()
