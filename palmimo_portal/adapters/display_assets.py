from __future__ import annotations

import csv
import errno
import json
import logging
import os
import re
import signal
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, BinaryIO, Literal

from palmimo_portal.core.apps_assets import MissingDisplayAssetError
from palmimo_portal.core.manifest import ManifestValidationError, validate_asset_path
from palmimo_portal.ports import (
    DISPLAY_ASSET_SOURCE_MAX_BYTES,
    DISPLAY_ASSET_SOURCE_MEDIA_TYPES,
    DisplayAssetConversion,
    DisplayAssetMessage,
    DisplayBusyError,
    DisplayFirmwareNeed,
    DisplayToolError,
)


logger = logging.getLogger("palmimo_portal")


def valid_asset_name(name: str) -> bool:
    return re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,39}", name) is not None and name != "include"


class _NonRegularFileError(ValueError):
    pass


class _SymlinkDirectoryError(NotADirectoryError):
    pass


def _open_component(part: str, flags: int, parent: int) -> int:
    try:
        return os.open(part, flags | os.O_NOFOLLOW, dir_fd=parent)
    except OSError as error:
        if error.errno == errno.ELOOP and flags & os.O_DIRECTORY:
            raise _SymlinkDirectoryError(error.errno, error.strerror, part) from error
        if error.errno in {errno.ENOTDIR, errno.ENXIO, errno.ENODEV, errno.EOPNOTSUPP}:
            try:
                mode = os.stat(part, dir_fd=parent, follow_symlinks=False).st_mode
            except FileNotFoundError:
                raise error from None
            if stat.S_ISLNK(mode):
                raise _SymlinkDirectoryError(error.errno, error.strerror, part) from error
            if not flags & os.O_DIRECTORY and not stat.S_ISREG(mode):
                raise _NonRegularFileError("expected a regular file") from error
        raise


@contextmanager
def _walk_directories(parent: int, parts: tuple[str, ...]) -> Iterator[int]:
    descriptor = os.dup(parent)
    try:
        for part in parts:
            child = _open_component(part, os.O_RDONLY | os.O_DIRECTORY, descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _open_directory(path: Path, *, root: Path | None = None) -> Iterator[int]:
    """Allow symlinks above root, rejecting them in every descendant component."""
    if root is None:
        path = path.absolute()
        root = Path(path.anchor)
    parts = path.relative_to(root).parts
    if ".." in parts:
        raise ValueError("expected a path within the root")
    descriptor = os.open(root.resolve(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with _walk_directories(descriptor, parts) as directory:
            yield directory
    finally:
        os.close(descriptor)


@contextmanager
def _open_regular_at(parent: int, name: str) -> Iterator[BinaryIO]:
    file = _open_component(name, os.O_RDONLY | os.O_NONBLOCK, parent)
    try:
        if not stat.S_ISREG(os.fstat(file).st_mode):
            raise _NonRegularFileError("expected a regular file")
        with os.fdopen(file, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(file)


@contextmanager
def _open_regular(path: Path, *, root: Path | None = None) -> Iterator[BinaryIO]:
    if path.name in {"", ".."}:
        raise ValueError("expected a file path within the root")
    with _open_directory(path.parent, root=root) as parent, _open_regular_at(parent, path.name) as stream:
        yield stream


def _read_bounded(stream: BinaryIO, limit: int | None) -> bytes:
    data = stream.read() if limit is None else stream.read(limit + 1)
    if limit is not None and len(data) > limit:
        raise ValueError("file exceeds size limit")
    return data


def _read_regular_at(parent: int, name: str, limit: int | None = None) -> bytes:
    with _open_regular_at(parent, name) as stream:
        return _read_bounded(stream, limit)


def _read_regular(path: Path, limit: int | None = None, *, root: Path | None = None) -> bytes:
    with _open_regular(path, root=root) as stream:
        return _read_bounded(stream, limit)


@dataclass
class AppEnvironment:
    def check_project_directory(self, path: Path, *, root: Path) -> None:
        with _open_directory(path, root=root):
            pass

    def read_project_file(self, path: Path, *, root: Path, limit: int | None = None) -> bytes:
        try:
            with _open_regular(path, root=root) as stream:
                return stream.read() if limit is None else stream.read(limit)
        except _NonRegularFileError as error:
            raise FileNotFoundError(path) from error
        except _SymlinkDirectoryError as error:
            raise ManifestValidationError(
                [f"invalid project path for {path.name!r}: asset paths cannot follow symlinks"]
            ) from error
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise FileNotFoundError(path) from error
            raise

    def read_project_asset(
        self, project_dir: Path, path: str, limit: int, *, root: Path | None = None, max_size: int | None = None
    ) -> bytes:
        missing = f"asset source {path!r} must be an existing regular file"
        try:
            validate_asset_path(path)
            with _open_regular(project_dir / path, root=project_dir if root is None else root) as stream:
                if max_size is not None and os.fstat(stream.fileno()).st_size > max_size:
                    raise ValueError("file exceeds size limit")
                return stream.read(limit)
        except OSError as error:
            if isinstance(error, _SymlinkDirectoryError) or error.errno == errno.ELOOP:
                raise ManifestValidationError(
                    [f"invalid asset source {path!r}: asset paths cannot follow symlinks"]
                ) from error
            if isinstance(error, (FileNotFoundError, NotADirectoryError)):
                raise MissingDisplayAssetError([missing]) from error
            raise
        except _NonRegularFileError as error:
            raise MissingDisplayAssetError([missing]) from error
        except ValueError as error:
            raise ManifestValidationError([f"invalid asset source {path!r}: {error}"]) from error

    def copy_project_asset(self, project_dir: Path, path: str, target: Path, *, root: Path | None = None) -> None:
        data = self.read_project_asset(project_dir, path, DISPLAY_ASSET_SOURCE_MAX_BYTES + 1, root=root)
        if len(data) > DISPLAY_ASSET_SOURCE_MAX_BYTES:
            raise ManifestValidationError([f"invalid asset source {path!r}: file exceeds size limit"])
        target.write_bytes(data)

    def read_asset_source(self, project_dir: Path, path: str, *, root: Path | None = None) -> tuple[bytes, str] | None:
        try:
            media_type = DISPLAY_ASSET_SOURCE_MEDIA_TYPES.get(Path(path).suffix.lower())
            if media_type is None:
                return None
            data = self.read_project_asset(project_dir, path, DISPLAY_ASSET_SOURCE_MAX_BYTES + 1, root=root)
            return (data, media_type) if len(data) <= DISPLAY_ASSET_SOURCE_MAX_BYTES else None
        except (OSError, ValueError, ManifestValidationError):
            return None

    def read_display_firmware_need(
        self, venv: Path, *, strict: bool = False, root: Path | None = None, require_venv: bool = False
    ) -> DisplayFirmwareNeed:
        opened = False
        try:
            with _open_directory(venv, root=venv if root is None else root) as directory:
                opened = True
                distributions = _sdk_distributions(directory)
                if not distributions:
                    return "none"
                if len(distributions) != 1:
                    raise ValueError("multiple SDK distributions")
                python, distribution = distributions[0]
                with _walk_directories(directory, ("lib", python, "site-packages")) as site:
                    with _walk_directories(site, (distribution,)) as info:
                        rows = csv.reader(_read_regular_at(info, "RECORD").decode("utf-8").splitlines())
                        declarations = sum(bool(row) and row[0] == "palmimo_sdk/display_firmware.json" for row in rows)
                    if declarations == 0:
                        return "1"
                    if declarations != 1:
                        raise ValueError("firmware declaration must appear exactly once in RECORD")
                    with _walk_directories(site, ("palmimo_sdk",)) as package:
                        payload = json.loads(_read_regular_at(package, "display_firmware.json", 4096))
            if (
                isinstance(payload, dict)
                and type(payload.get("schema")) is int
                and payload["schema"] == 1
                and type(payload.get("protocol")) is int
                and payload["protocol"] in (1, 2)
            ):
                return "2" if payload["protocol"] == 2 else "1"
            raise ValueError("invalid firmware declaration schema or protocol")
        except (OSError, ValueError, csv.Error) as error:
            if not opened:
                if require_venv:
                    raise
                if isinstance(error, FileNotFoundError) and not strict:
                    return "none"
            logger.warning("display firmware declaration unreadable venv=%s reason=%s", venv, error)
            if strict and isinstance(error, OSError) and not isinstance(error, (FileNotFoundError, NotADirectoryError)):
                raise
            return "1"


def _sdk_distributions(venv: int) -> list[tuple[str, str]]:
    distributions: list[tuple[str, str]] = []
    try:
        with _walk_directories(venv, ("lib",)) as lib:
            for python in os.listdir(lib):
                if not python.startswith("python3."):
                    continue
                try:
                    with _walk_directories(lib, (python, "site-packages")) as site:
                        distributions.extend(
                            (python, name) for name in os.listdir(site) if fnmatchcase(name, "palmimo_sdk-*.dist-info")
                        )
                except FileNotFoundError:
                    continue
    except FileNotFoundError:
        pass
    return distributions


@dataclass
class StandardAssets:
    directory: Path = Path("/usr/local/share/palmimo/display-assets")

    def read_source(self, name: str) -> bytes | None:
        if not valid_asset_name(name):
            return None
        try:
            return _read_regular(
                self.directory / "source" / f"{name}.json", DISPLAY_ASSET_SOURCE_MAX_BYTES, root=self.directory
            )
        except (OSError, ValueError):
            return None

    def list_standard_names(self) -> tuple[str, ...]:
        try:
            names = []
            for path in self.directory.iterdir():
                if path.suffix != ".bin":
                    continue
                name = path.stem
                if (
                    re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,39}", name) is None
                    or name == "include"
                    or not stat.S_ISREG(path.lstat().st_mode)
                ):
                    raise ValueError(f"invalid standard asset: {path.name}")
                names.append(name)
            return tuple(sorted(names))
        except (OSError, ValueError) as error:
            raise DisplayToolError(str(error)) from error

    def read_catalog(self) -> dict[str, Any]:
        try:
            payload = json.loads(_read_regular(self.directory / "catalog.json"))
            if not isinstance(payload, dict):
                raise ValueError("invalid display asset catalog")
            return payload
        except (OSError, ValueError) as error:
            raise DisplayToolError(str(error)) from error


def _messages(payload: object) -> tuple[DisplayAssetMessage, ...]:
    if not isinstance(payload, list):
        raise ValueError("invalid converter diagnostics")
    messages = []
    for entry in payload:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("code"), str)
            or not isinstance(entry.get("message"), str)
            or (entry.get("path") is not None and not isinstance(entry["path"], str))
        ):
            raise ValueError("invalid converter diagnostic")
        messages.append(DisplayAssetMessage(entry["code"], entry["message"], entry.get("path")))
    return tuple(messages)


# Set the limit in a fresh interpreter rather than using preexec_fn in a threaded process.
_LIMIT_OUTPUT = """
import os, resource, signal, sys
limit = int(sys.argv[1])
_, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
if hard != resource.RLIM_INFINITY:
    limit = min(limit, hard)
resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
os.execvp(sys.argv[2], sys.argv[2:])
"""


@dataclass
class DisplayAssetConverter:
    tool: Path = Path("/usr/local/libexec/palmimo/palmimo-display-assets")
    runner: object = field(default=subprocess.run)

    def convert(self, src: Path, dst: Path, *, max_output_bytes: int | None = None) -> DisplayAssetConversion:
        argv = [str(self.tool), "convert", str(src), "-o", str(dst), "--json"]
        if max_output_bytes is not None:
            argv = [sys.executable, "-I", "-c", _LIMIT_OUTPUT, str(max_output_bytes), *argv]
        return self._run(argv, output_limit=(dst, max_output_bytes) if max_output_bytes is not None else None)

    def inspect(self, path: Path) -> DisplayAssetConversion:
        return self._run([str(self.tool), "inspect", str(path), "--json"])

    def _run(self, argv: list[str], *, output_limit: tuple[Path, int] | None = None) -> DisplayAssetConversion:
        try:
            process = self.runner(argv, capture_output=True, text=True, timeout=60.0)  # type: ignore[operator]
            if output_limit is not None and process.returncode:
                dst, limit = output_limit
                if process.returncode == -signal.SIGXFSZ or (dst.is_file() and dst.stat().st_size >= limit):
                    raise DisplayBusyError()
            if process.returncode not in (0, 2):
                raise ValueError(process.stderr or f"converter exited {process.returncode}")
            if len(process.stdout.strip().splitlines()) != 1:
                raise ValueError("expected one JSON line")
            payload = json.loads(process.stdout)
            if not isinstance(payload, dict) or type(payload.get("ok")) is not bool:
                raise ValueError("invalid converter result")
            ok = payload["ok"]
            if ok != (process.returncode == 0):
                raise ValueError("converter exit code disagrees with result")
            kind: Literal["vector", "image", "gif"] | None = None
            size = crc = None
            params = {}
            if ok:
                if payload.get("kind") not in ("vector", "image", "gif"):
                    raise ValueError("invalid converter kind")
                kind = payload["kind"]
                size, crc = payload.get("bytes"), payload.get("crc32")
                if (
                    type(size) is not int
                    or size < 0
                    or not isinstance(crc, str)
                    or not re.fullmatch(r"[0-9a-f]{8}", crc)
                ):
                    raise ValueError("invalid converter metadata")
                if not isinstance(payload.get("params"), dict):
                    raise ValueError("invalid converter parameters")
                for sid, entry in payload["params"].items():
                    if not isinstance(entry, dict) or type(entry.get("dim")) is not int or entry["dim"] <= 0:
                        raise ValueError("invalid converter parameter dimension")
                    params[sid] = entry["dim"]
            return DisplayAssetConversion(
                ok,
                kind,
                size,
                crc,
                params,
                _messages(payload.get("warnings", [])),
                _messages(payload.get("errors", [])),
            )
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            raise DisplayToolError(str(error)) from error
