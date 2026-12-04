from __future__ import annotations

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

from palmimo_portal.adapters.atomic_write import atomic_write_text, ensure_private_dir, fsync_dir
from palmimo_portal.ports import TelemetryConfigRejectedError, TelemetryLauncherStatus


logger = logging.getLogger("palmimo_portal")


class FileTelemetryConfigPort:
    def __init__(self, path: Path, *, otelcol_bin: str, runner: Callable[..., Any] = subprocess.run) -> None:
        self.path = path
        self._otelcol_bin = otelcol_bin
        self._runner = runner

    def _stage(self, content: bytes) -> str:
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.")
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
        for path in self.path.parent.glob(f".{self.path.name}.*"):
            path.unlink(missing_ok=True)


class FileTelemetryStore:
    def __init__(self, path: Path, lock_path: Path) -> None:
        self.path = path
        self._lock_path = lock_path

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
            atomic_write_text(self.path, content.decode("utf-8"))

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
            if not isinstance(raw, dict) or set(raw) != {"source", "reason", "sha256", "invocation_id"}:
                return None
            if raw["source"] not in ("portal", "default") or raw["reason"] not in (
                None,
                "missing",
                "unreadable",
                "invalid",
                "validate_timeout",
            ):
                return None
            if not isinstance(raw["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", raw["sha256"]):
                return None
            if not isinstance(raw["invocation_id"], str) or not re.fullmatch(r"[a-f0-9]{32}", raw["invocation_id"]):
                return None
            return TelemetryLauncherStatus(**raw)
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
