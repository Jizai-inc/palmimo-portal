from __future__ import annotations

import csv
import errno
import json
import logging
import os
import re
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Literal

from palmimo_portal.core.apps_assets import MissingDisplayAssetError
from palmimo_portal.core.manifest import ManifestValidationError, validate_asset_path
from palmimo_portal.ports import (
    DISPLAY_ASSET_SOURCE_MAX_BYTES,
    DISPLAY_ASSET_SOURCE_MEDIA_TYPES,
    DisplayAssetConversion,
    DisplayAssetMessage,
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
def _open_regular(path: Path, *, root: Path | None = None) -> Iterator[BinaryIO]:
    """Allow symlinks above root, rejecting them in every descendant component."""
    if root is None:
        absolute = path.absolute()
        root = Path(absolute.anchor)
        parts = absolute.relative_to(root).parts
    else:
        parts = path.relative_to(root).parts
        root = root.resolve()
    if not parts or ".." in parts:
        raise ValueError("expected a file path within the root")
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = _open_component(part, os.O_RDONLY | os.O_DIRECTORY, descriptor)
            os.close(descriptor)
            descriptor = child
        file = _open_component(parts[-1], os.O_RDONLY | os.O_NONBLOCK, descriptor)
        try:
            if not stat.S_ISREG(os.fstat(file).st_mode):
                raise _NonRegularFileError("expected a regular file")
            with os.fdopen(file, "rb", closefd=False) as stream:
                yield stream
        finally:
            os.close(file)
    finally:
        os.close(descriptor)


def _read_regular(path: Path, limit: int | None = None, *, root: Path | None = None) -> bytes:
    with _open_regular(path, root=root) as stream:
        data = stream.read() if limit is None else stream.read(limit + 1)
        if limit is not None and len(data) > limit:
            raise ValueError("file exceeds size limit")
        return data


@dataclass
class AppEnvironment:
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

    def read_display_firmware_need(self, venv: Path, *, strict: bool = False) -> DisplayFirmwareNeed:
        try:
            if strict:
                venv.stat()
                distributions: list[Path] = []
                lib = venv / "lib"
                for python in _children(lib):
                    if python.name.startswith("python3."):
                        distributions.extend(
                            entry
                            for entry in _children(python / "site-packages")
                            if entry.match("palmimo_sdk-*.dist-info")
                        )
            else:
                distributions = list(venv.glob("lib/python3.*/site-packages/palmimo_sdk-*.dist-info"))
            if not distributions:
                return "none"
            if len(distributions) != 1:
                raise ValueError("multiple SDK distributions")
            distribution = distributions[0]
            rows = csv.reader(_read_regular(distribution / "RECORD", root=venv).decode("utf-8").splitlines())
            declarations = sum(bool(row) and row[0] == "palmimo_sdk/display_firmware.json" for row in rows)
            if declarations == 0:
                return "1"
            if declarations != 1:
                raise ValueError("firmware declaration must appear exactly once in RECORD")
            payload = json.loads(
                _read_regular(distribution.parent / "palmimo_sdk/display_firmware.json", 4096, root=venv)
            )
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
            logger.warning("display firmware declaration unreadable venv=%s reason=%s", venv, error)
            if strict and isinstance(error, OSError) and not isinstance(error, (FileNotFoundError, NotADirectoryError)):
                raise
            return "1"


def _children(directory: Path) -> list[Path]:
    try:
        return list(directory.iterdir())
    except FileNotFoundError:
        return []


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


@dataclass
class DisplayAssetConverter:
    tool: Path = Path("/usr/local/libexec/palmimo/palmimo-display-assets")
    runner: object = field(default=subprocess.run)

    def convert(self, src: Path, dst: Path) -> DisplayAssetConversion:
        return self._run(["convert", str(src), "-o", str(dst), "--json"])

    def inspect(self, path: Path) -> DisplayAssetConversion:
        return self._run(["inspect", str(path), "--json"])

    def _run(self, arguments: list[str]) -> DisplayAssetConversion:
        try:
            process = self.runner(  # type: ignore[operator]
                [str(self.tool), *arguments], capture_output=True, text=True, timeout=60.0
            )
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
