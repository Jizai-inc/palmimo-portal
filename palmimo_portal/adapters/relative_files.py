from __future__ import annotations

import errno
import os
import stat
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from palmimo_portal.ports import NotRegularFileError


def open_directory(path: str | Path, *, dir_fd: int | None = None) -> int:
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except NotADirectoryError:
        # O_DIRECTORY | O_NOFOLLOW can report ENOTDIR for a symlink.
        if stat.S_ISLNK(os.stat(path, dir_fd=dir_fd, follow_symlinks=False).st_mode):
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP)) from None
        raise


@contextmanager
def directory_at(path: str | Path, *, dir_fd: int | None = None) -> Iterator[int]:
    directory = open_directory(path, dir_fd=dir_fd)
    try:
        yield directory
    finally:
        os.close(directory)


@contextmanager
def descend_directory(root: int, components: Sequence[str]) -> Iterator[int]:
    directory = root
    try:
        for component in components:
            child = open_directory(component, dir_fd=directory)
            if directory != root:
                os.close(directory)
            directory = child
        yield directory
    finally:
        if directory != root:
            os.close(directory)


def open_regular_file(directory: int, name: str) -> tuple[BinaryIO, int]:
    mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
    if stat.S_ISLNK(mode):
        raise OSError(errno.ELOOP, os.strerror(errno.ELOOP))
    if not stat.S_ISREG(mode):
        raise NotRegularFileError()
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise NotRegularFileError()
        return os.fdopen(fd, "rb"), info.st_size
    except BaseException:
        os.close(fd)
        raise
