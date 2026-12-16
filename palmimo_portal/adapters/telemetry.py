from __future__ import annotations

import base64
import fcntl
import json
import logging
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from palmimo_portal.adapters.atomic_write import atomic_write_bytes, ensure_private_dir, fsync_dir
from palmimo_portal.ports import TelemetryConfigRejectedError, TelemetryLauncherStatus, TelemetryPending


logger = logging.getLogger("palmimo_portal")


class FileTelemetryConfigPort:
    def __init__(self, path: Path, *, otelcol_bin: str, runner: Callable[..., Any] = subprocess.run) -> None:
        self.path = path
        self._otelcol_bin = otelcol_bin
        self._runner = runner

    def sync_portal_version(self, version: str) -> bool:
        content = f"PALMIMO_PORTAL_VERSION={version}\n".encode()
        if self.read_portal_version() == content:
            return False
        self.restore_portal_version(content)
        return True

    def read_portal_version(self) -> bytes | None:
        try:
            return self.path.with_name("versions.env").read_bytes()
        except FileNotFoundError:
            return None

    def restore_portal_version(self, content: bytes | None) -> None:
        path = self.path.with_name("versions.env")
        if content is None:
            path.unlink(missing_ok=True)
            fsync_dir(path.parent)
        else:
            token = self._stage(content, path=path)
            try:
                os.replace(token, path)
                fsync_dir(path.parent)
            finally:
                self.discard(token)

    def _stage(self, content: bytes, *, path: Path | None = None) -> str:
        path = path if path is not None else self.path
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "wb") as handle:
                os.fchmod(handle.fileno(), 0o640)
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise
        return name

    def stage(self, content: bytes) -> str:
        token = self._stage(content)
        try:
            try:
                result = self._runner(
                    [self._otelcol_bin, "validate", f"--config={token}"],
                    capture_output=True,
                    timeout=60,
                    check=False,
                )
                if result.returncode == 0:
                    return token
                stderr = result.stderr
            except subprocess.TimeoutExpired as error:
                stderr = error.stderr or b""
            except OSError:
                stderr = b"Collector validation could not run"
            diagnostic = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else str(stderr)
            config = json.loads(content)
            secrets = {
                variant
                for exporter in config.get("exporters", {}).values()
                for value in exporter.get("headers", {}).values()
                for variant in (
                    value,
                    value.replace("$$", "$"),
                    json.dumps(value)[1:-1],
                    json.dumps(value.replace("$$", "$"))[1:-1],
                )
                if variant
            }
            for secret in sorted(secrets, key=len, reverse=True):
                diagnostic = diagnostic.replace(secret, "[redacted]")
            logger.warning("Collector validation rejected: %s", diagnostic)
            raise TelemetryConfigRejectedError("Collector validation rejected") from None
        except BaseException:
            self.discard(token)
            raise

    def commit(self, token: str) -> None:
        os.replace(token, self.path)
        fsync_dir(self.path.parent)

    def discard(self, token: str) -> None:
        Path(token).unlink(missing_ok=True)

    def read(self) -> bytes | None:
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    def restore(self, content: bytes | None) -> None:
        if content is None:
            self.path.unlink(missing_ok=True)
            fsync_dir(self.path.parent)
        else:
            token = self._stage(content)
            try:
                self.commit(token)
            finally:
                self.discard(token)

    def cleanup(self) -> None:
        for name in (self.path.name, "versions.env"):
            for path in self.path.parent.glob(f".{name}.*"):
                path.unlink(missing_ok=True)


class FileTelemetryStore:
    def __init__(self, path: Path, lock_path: Path, pending_path: Path | None = None) -> None:
        self.path = path
        self._lock_path = lock_path
        self._pending_path = pending_path or path.with_name("telemetry.pending.json")
        self._unreadable_path = path.with_name(f".{path.name}.previous")

    def read(self) -> bytes | None:
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    def write(self, content: bytes | None) -> None:
        if content is None:
            self.path.unlink(missing_ok=True)
            fsync_dir(self.path.parent)
        else:
            atomic_write_bytes(self.path, content)

    def read_pending(self) -> TelemetryPending | None:
        raw: object = None
        try:
            try:
                raw = json.loads(self._pending_path.read_bytes())
            except FileNotFoundError:
                self._unreadable_path.unlink(missing_ok=True)
                return None
            if (
                not isinstance(raw, dict)
                or set(raw) - {"schema", "saved", "config", "saved_unreadable", "new_sha256"}
                or not {"schema", "saved", "config", "saved_unreadable"} <= raw.keys()
                or type(raw["schema"]) is not int
                or raw["schema"] != 1
                or type(raw["saved_unreadable"]) is not bool
            ):
                raise ValueError("Invalid telemetry recovery record")
            sha = raw.get("new_sha256")
            if sha is not None and (not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha)):
                raise ValueError("Invalid telemetry recovery hash")
            decoded: dict[str, bytes | None] = {}
            for key in ("saved", "config"):
                value = raw[key]
                if value is not None and not isinstance(value, str):
                    raise ValueError("Invalid telemetry recovery bytes")
                decoded[key] = base64.b64decode(value, validate=True) if value is not None else None
            return TelemetryPending(decoded["saved"], decoded["config"], raw["saved_unreadable"], sha)
        except (ValueError, UnicodeError, RecursionError):
            schema = raw.get("schema") if isinstance(raw, dict) else None
            logger.warning(
                "Unreadable telemetry journal: schema=%r keys=%r",
                schema if type(schema) is int else type(schema).__name__,
                sorted(raw) if isinstance(raw, dict) else [],
            )
            os.replace(self._pending_path, self._pending_path.with_name(f".{self._pending_path.name}.unreadable"))
            fsync_dir(self._pending_path.parent)
            return None

    def write_pending(self, pending: TelemetryPending | None) -> None:
        if pending is None:
            self._pending_path.unlink(missing_ok=True)
            fsync_dir(self._pending_path.parent)
            self._unreadable_path.unlink(missing_ok=True)
            if self.path.parent != self._pending_path.parent:
                fsync_dir(self.path.parent)
        else:
            raw = {
                "schema": 1,
                "new_sha256": pending.new_sha256,
                "saved_unreadable": pending.saved_unreadable,
                "saved": base64.b64encode(pending.saved).decode("ascii") if pending.saved is not None else None,
                "config": base64.b64encode(pending.config).decode("ascii") if pending.config is not None else None,
            }
            atomic_write_bytes(self._pending_path, json.dumps(raw, sort_keys=True).encode())

    def preserve_unreadable(self) -> None:
        try:
            os.replace(self.path, self._unreadable_path)
        except FileNotFoundError:
            return
        fsync_dir(self.path.parent)

    def restore_unreadable(self) -> None:
        try:
            os.replace(self._unreadable_path, self.path)
        except FileNotFoundError:
            return
        fsync_dir(self.path.parent)

    def is_locked(self) -> bool:
        ensure_private_dir(self._lock_path.parent)
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)

    @contextmanager
    def lock(self) -> Iterator[None]:
        ensure_private_dir(self._lock_path.parent)
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


class LocalTelemetryRuntimePort:
    def __init__(self, *, otelcol_bin: str, status_path: Path, health_url: str) -> None:
        self._otelcol_bin = otelcol_bin
        self._status_path = status_path
        self._health_url = health_url
        self._http = build_opener(ProxyHandler({}))

    def installed(self) -> bool:
        return os.path.isfile(self._otelcol_bin) and os.access(self._otelcol_bin, os.X_OK)

    def launcher_status(self) -> TelemetryLauncherStatus | None:
        try:
            raw = json.loads(self._status_path.read_bytes())
            if not isinstance(raw, dict) or not {"source", "reason", "sha256", "invocation_id"} <= raw.keys():
                return None
            if raw["source"] not in ("portal", "default"):
                return None
            if raw["reason"] not in (
                None,
                "missing",
                "unreadable",
                "invalid",
                "validate_timeout",
                "unknown",
            ):
                raw["reason"] = "unknown"
            if not isinstance(raw["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", raw["sha256"]):
                return None
            if not isinstance(raw["invocation_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", raw["invocation_id"]):
                return None
            readable = raw.get("journald_readable")
            return TelemetryLauncherStatus(
                **{key: raw[key] for key in ("source", "reason", "sha256", "invocation_id")},
                journald_readable=readable if type(readable) is bool else None,
            )
        except (OSError, ValueError, UnicodeError, RecursionError):
            return None

    def healthy(self, *, timeout_s: float = 2) -> bool:
        if timeout_s <= 0:
            return False
        try:
            with self._http.open(self._health_url, timeout=timeout_s) as response:
                return response.status == 200
        except (OSError, URLError, ValueError, HTTPException):
            return False
