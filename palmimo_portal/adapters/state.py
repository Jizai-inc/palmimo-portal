"""Real :class:`~palmimo_portal.ports.StateStore`: JSON files under the state directory.

Schema::

    <state_dir>/
      auth.json                -> password hash + session signing key (0600)
      last_attempt.json        -> most recent Wi-Fi connect attempt
      initial_session_key.json -> signing key for initial-mode sessions,
                                   created lazily on first login while
                                   auth.json is absent and an identity file
                                   is present (0600)

Directory creation is left to the caller (systemd's ``StateDirectory=`` on
the real device; a test fixture here). Runtime preemption uses the separate
``preempt_path`` supplied to the constructor.

``last_attempt.json`` is not security-bearing: every read tolerates a
missing, corrupt, or wrong-shaped file as absent, and a write simply
replaces it; decode/shape errors log at ERROR.

``auth.json`` is different: "no password set" and "the file exists but
cannot be read" must never be confused, or a crash corrupting an
already-owned device's auth file would let anyone on the LAN claim it.
:meth:`read_auth` returns ``None`` for both, but :meth:`auth_state` reports
:class:`~palmimo_portal.ports.AuthFileState.CORRUPT` distinctly, and
``api/auth.py`` checks it before touching ``read_auth``/``create_auth`` --
a corrupt file makes ``/setup`` and ``/login`` answer 409
``auth_state_corrupt`` instead of running as if unprovisioned. Recovery is
manual and out-of-band: an operator deletes ``auth.json`` over SSH,
returning it to ``ABSENT``. This module never auto-deletes a corrupt file
itself -- doing so from a read path would reintroduce the fail-open bug.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict
from pathlib import Path
from typing import Any

from palmimo_portal.adapters.atomic_write import (
    atomic_write_bytes,
    atomic_write_text,
    create_exclusive_text,
    ensure_private_dir,
    fsync_dir,
)
from palmimo_portal.adapters.public_catalog import parse_public_catalog_payload
from palmimo_portal.core.apps import APP_ID_RE
from palmimo_portal.core.auth import AUTH_LOCK_TIMEOUT_SECONDS
from palmimo_portal.core.manifest import ManifestValidationError, manifest_from_snapshot, manifest_snapshot
from palmimo_portal.core.platform_update import IDLE_PLATFORM_STATE
from palmimo_portal.core.update import IDLE_UPDATE_JOB, IDLE_UPDATE_STATE, is_valid_release_tag
from palmimo_portal.ports import (
    AppJob,
    AppRecord,
    AppsLockTimeoutError,
    AppSource,
    AppsState,
    AppsStateFileState,
    AuthAlreadyExistsError,
    AuthFileState,
    AuthLockTimeoutError,
    AuthState,
    DisplayFirmwareResult,
    DisplaySyncPending,
    PlatformJob,
    PlatformLockTimeoutError,
    PlatformUpdateState,
    PreemptedApp,
    PublicCatalogCacheState,
    PublicCatalogSourceError,
    Release,
    RunLockTimeoutError,
    StateStore,
    UpdateJob,
    UpdateState,
    WifiAttempt,
)


logger = logging.getLogger("palmimo_portal")

AUTH_FILENAME = "auth.json"
LAST_ATTEMPT_FILENAME = "last_attempt.json"
INITIAL_SESSION_KEY_FILENAME = "initial_session_key.json"
AUTH_LOCK_FILENAME = ".auth.json.lock"
UPDATE_STATE_FILENAME = "update.json"
APPS_STATE_FILENAME = "apps.json"
APPS_LOCK_FILENAME = "apps.lock"
RUN_LOCK_FILENAME = "run.lock"
PLATFORM_UPDATE_STATE_FILENAME = "platform_update.json"
PLATFORM_LOCK_FILENAME = "platform.lock"
HOME_FILENAME = "home.json"
DISPLAY_SYNC_FILENAME = "display_sync.json"
DISPLAY_ASSET_REPAIRS_FILENAME = "display_asset_repairs.json"

_LEGACY_APP_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")

_VALID_PLATFORM_JOB_STATES = frozenset({"idle", "running", "done", "failed"})

#: Non-blocking: a second app job attempted while one is in flight must see
#: an immediate 409, not queue behind a job that can run for minutes (uv sync).
APPS_LOCK_TIMEOUT_SECONDS = 0.0

#: Poll interval for :meth:`lock_auth`'s non-blocking ``flock`` retries --
#: short enough to honor AUTH_LOCK_TIMEOUT_SECONDS closely, not so short it busy-spins.
_AUTH_LOCK_POLL_INTERVAL_SECONDS = 0.05


#: Mirrors the UpdateJobState/UpdateJobKind literal sets so
#: :meth:`_parse_update_state` can validate with a plain ``in`` check.
_VALID_UPDATE_JOB_STATES = frozenset({"idle", "checking", "running", "restarting", "done", "failed"})
_VALID_UPDATE_JOB_KINDS = frozenset({"update", "rollback"})


class LegacyAppsLedgerError(TypeError):
    """Raised when an otherwise readable ledger uses pre-app-ID keys."""


def _require_optional_type(value: Any, expected: type | tuple[type, ...], field_name: str) -> None:
    """Raise :class:`TypeError` unless ``value`` is ``None`` or an instance of ``expected``.

    ``bool`` is excluded even where ``int`` is one of ``expected`` --
    ``isinstance(True, int)`` is ``True`` in Python, which would let a stray
    JSON ``true``/``false`` through as a fake timestamp.
    """
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, expected):
        raise TypeError(f"{field_name} has an unexpected type: {value!r}")


_ORPHAN_TEMP_GLOB = ".*.tmp"

#: Minimum age before the startup sweep treats a temp file as orphaned --
#: protects an overlapping restart's still-in-flight write-temp-then-rename
#: from being unlinked by the new process's sweep.
_ORPHAN_TEMP_MIN_AGE_SECONDS = 60.0


def _sweep_orphan_temp_files(state_dir: Path, *, min_age_seconds: float = _ORPHAN_TEMP_MIN_AGE_SECONDS) -> None:
    """Remove leftover ``atomic_write_text``/``create_exclusive_text`` temp files older than *min_age_seconds*.

    Both write helpers use ``.<name>.<random>.tmp``, then rename onto the
    final path; a crash between those steps leaves the temp file behind
    forever without this sweep. Startup-only; matches only the exact orphan
    shape (a real state file never starts with ``.`` or ends with ``.tmp``).

    Single-instance assumption: exactly one process holds ``state_dir`` at
    a time. The age threshold guards only against an unexpected second
    process racing an in-flight write, not a substitute for supporting two.
    """
    now = time.time()
    for orphan in sorted(state_dir.glob(_ORPHAN_TEMP_GLOB)):
        try:
            age = now - orphan.stat().st_mtime
        except OSError as error:
            logger.error("failed to stat orphaned temp file %s: %s", orphan, error)
            continue
        if age < min_age_seconds:
            continue
        try:
            orphan.unlink()
        except OSError as error:
            logger.error("failed to remove orphaned temp file %s: %s", orphan, error)
            continue
        logger.info("removed orphaned temp file left over from an interrupted write: %s", orphan)


def preflight_state_dir(state_dir: Path) -> None:
    """Create ``state_dir`` (mode ``0700``), probe-write it, and sweep orphan temp files -- before anything else starts.

    Called at startup (``PALMIMO_ADAPTERS=real``), so an unwritable or
    root-owned state directory surfaces as a clear error before uvicorn
    binds rather than an opaque request-time 500. Startup is also the one
    moment this process can safely assume no write in this directory is in
    flight, so :func:`_sweep_orphan_temp_files` runs here too.

    Raises:
        RuntimeError: the directory could not be created or is not writable
            (the original :class:`OSError` is chained as the cause).
    """
    probe_path = state_dir / f".preflight-{os.getpid()}"
    try:
        ensure_private_dir(state_dir)
        probe_path.write_text("", encoding="utf-8")
        probe_path.unlink()
    except OSError as error:
        raise RuntimeError(
            f"palmimo-portal cannot use state_dir={state_dir}: {error.strerror} (errno {error.errno})"
        ) from error
    _sweep_orphan_temp_files(state_dir)


class JsonFileStateStore(StateStore):
    """Persists :class:`AuthState` and :class:`WifiAttempt` as JSON files.

    Every write goes through :func:`~palmimo_portal.adapters.atomic_write.atomic_write_text`:
    a ``0600`` temp file, renamed onto the target -- a crash mid-write
    never leaves a truncated or briefly world-readable file.
    """

    def __init__(self, state_dir: Path, *, preempt_path: Path = Path("/run/palmimo/preempt.json")) -> None:
        self._preempt_path = preempt_path
        self._state_dir = state_dir
        self._apps_state_lock = threading.Lock()

    @property
    def _auth_path(self) -> Path:
        return self._state_dir / AUTH_FILENAME

    @property
    def _last_attempt_path(self) -> Path:
        return self._state_dir / LAST_ATTEMPT_FILENAME

    @property
    def _initial_session_key_path(self) -> Path:
        return self._state_dir / INITIAL_SESSION_KEY_FILENAME

    @property
    def _auth_lock_path(self) -> Path:
        return self._state_dir / AUTH_LOCK_FILENAME

    @property
    def _update_state_path(self) -> Path:
        return self._state_dir / UPDATE_STATE_FILENAME

    @property
    def _apps_state_path(self) -> Path:
        return self._state_dir / APPS_STATE_FILENAME

    @property
    def _apps_lock_path(self) -> Path:
        return self._state_dir / APPS_LOCK_FILENAME

    @property
    def _run_lock_path(self) -> Path:
        return self._state_dir / RUN_LOCK_FILENAME

    @property
    def _platform_update_state_path(self) -> Path:
        return self._state_dir / PLATFORM_UPDATE_STATE_FILENAME

    @property
    def _platform_lock_path(self) -> Path:
        return self._state_dir / PLATFORM_LOCK_FILENAME

    @property
    def _home_path(self) -> Path:
        return self._state_dir / HOME_FILENAME

    @contextlib.contextmanager
    def lock_auth(self) -> Iterator[None]:
        """Hold an exclusive ``flock`` on a dedicated lockfile for the block's duration, bounded.

        Same lockfile-next-to-``auth.json`` pattern as
        :meth:`~palmimo_portal.adapters.ssh_keys.AuthorizedKeysSshKeyPort._locked`.

        Raises:
            AuthLockTimeoutError: the lock could not be acquired within
                :data:`~palmimo_portal.core.auth.AUTH_LOCK_TIMEOUT_SECONDS`.
        """
        ensure_private_dir(self._state_dir)
        fd = os.open(self._auth_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            deadline = time.monotonic() + AUTH_LOCK_TIMEOUT_SECONDS
            waited = False
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not waited:
                        logger.warning(
                            "auth lock contended, waiting up to %gs: %s",
                            AUTH_LOCK_TIMEOUT_SECONDS,
                            self._auth_lock_path,
                        )
                        waited = True
                    if time.monotonic() >= deadline:
                        raise AuthLockTimeoutError() from None
                    time.sleep(_AUTH_LOCK_POLL_INTERVAL_SECONDS)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def read_display_sync(self) -> DisplaySyncPending | None:
        path = self._state_dir / DISPLAY_SYNC_FILENAME
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(data, dict)
                or type(data.get("schema")) is not int
                or data["schema"] != 1
                or type(data.get("pending")) is not bool
            ):
                raise ValueError("invalid display sync record")
            for key in ("reason", "boot_id"):
                if data.get(key) is not None and not isinstance(data[key], str):
                    raise ValueError(f"invalid display sync {key}")
            return DisplaySyncPending(data["pending"], data.get("reason"), data.get("boot_id"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError) as error:
            logger.warning("cannot read display sync record: %s", error)
            return None

    def write_display_sync(self, pending: DisplaySyncPending | None) -> None:
        path = self._state_dir / DISPLAY_SYNC_FILENAME
        if pending is None:
            path.unlink(missing_ok=True)
            if path.parent.exists():
                fsync_dir(path.parent)
        else:
            atomic_write_text(path, json.dumps({"schema": 1, **asdict(pending)}))

    def read_display_asset_repairs(self) -> set[str]:
        path = self._state_dir / DISPLAY_ASSET_REPAIRS_FILENAME
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return set()
        if (
            not isinstance(data, dict)
            or type(data.get("schema")) is not int
            or data["schema"] != 1
            or not isinstance(data.get("apps"), list)
            or any(not isinstance(app_id, str) or APP_ID_RE.fullmatch(app_id) is None for app_id in data["apps"])
        ):
            raise ValueError("invalid display asset repair record")
        return set(data["apps"])

    def write_display_asset_repairs(self, app_ids: set[str]) -> None:
        if any(not isinstance(app_id, str) or APP_ID_RE.fullmatch(app_id) is None for app_id in app_ids):
            raise ValueError("invalid display asset repair app ID")
        path = self._state_dir / DISPLAY_ASSET_REPAIRS_FILENAME
        atomic_write_text(path, json.dumps({"schema": 1, "apps": sorted(app_ids)}))

    def replace_invalid_display_asset_repairs(self, app_ids: set[str]) -> None:
        path = self._state_dir / DISPLAY_ASSET_REPAIRS_FILENAME
        backup = path.with_name(f"{path.name}.invalid-{secrets.token_hex(8)}")
        atomic_write_bytes(backup, path.read_bytes())
        logger.warning("display asset repair record archived at %s", backup)
        self.write_display_asset_repairs(app_ids)

    def read_preempted_app(self) -> PreemptedApp | None:
        try:
            data = json.loads(self._preempt_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("invalid preempt record")
            app = data["preempted_app"]
            if app is not None and not isinstance(app, str):
                raise ValueError("invalid preempted app")
            if not isinstance(data["by"], str):
                raise ValueError("invalid preempt owner")
            hold = data.get("hold", False)
            if not isinstance(hold, bool):
                raise ValueError("invalid preempt hold")
            return PreemptedApp(app, data["by"], hold=hold)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as error:
            logger.warning("cannot read preempt record: %s", error)
            return None

    def write_preempted_app(self, record: PreemptedApp | None) -> None:
        if record is None:
            self._preempt_path.unlink(missing_ok=True)
        else:
            atomic_write_text(self._preempt_path, json.dumps(asdict(record)))

    @staticmethod
    def _parse_platform_update_state(text: str) -> PlatformUpdateState:
        data: Any = json.loads(text)
        if not isinstance(data, dict):
            raise TypeError(f"platform_update.json top-level value is a {type(data).__name__}, expected an object")
        job = data["job"]
        if not isinstance(job, dict) or job.get("state") not in _VALID_PLATFORM_JOB_STATES:
            raise TypeError("platform_update.json job is missing or has an invalid state")
        target_version = job.get("target_version")
        _require_optional_type(target_version, int, "job.target_version")
        return PlatformUpdateState(
            job=PlatformJob(
                state=job["state"],
                target_version=target_version,
                step=job.get("step"),
                error=job.get("error"),
                started_at=job.get("started_at"),
                finished_at=job.get("finished_at"),
            ),
            display_firmware=(
                DisplayFirmwareResult.from_payload(data["display_firmware"])
                if data.get("display_firmware") is not None
                else None
            ),
        )

    def read_platform_update_state(self) -> PlatformUpdateState:
        if not self._platform_update_state_path.is_file():
            return IDLE_PLATFORM_STATE
        try:
            return self._parse_platform_update_state(self._platform_update_state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, KeyError, OSError, TypeError, ValueError) as error:
            logger.warning(
                "platform update state file is corrupt or unreadable, treating as idle: %s (%s)",
                self._platform_update_state_path,
                error,
            )
            return IDLE_PLATFORM_STATE

    def write_platform_update_state(self, state: PlatformUpdateState) -> None:
        payload = {
            "job": {
                "state": state.job.state,
                "target_version": state.job.target_version,
                "step": state.job.step,
                "error": state.job.error,
                "started_at": state.job.started_at,
                "finished_at": state.job.finished_at,
            },
            "display_firmware": asdict(state.display_firmware) if state.display_firmware is not None else None,
        }
        try:
            atomic_write_text(self._platform_update_state_path, json.dumps(payload))
        except OSError as error:
            logger.error("failed to write state file %s: %s", self._platform_update_state_path, error)
            raise

    @contextlib.contextmanager
    def lock_platform(self) -> Iterator[None]:
        """Non-blocking exclusive ``flock`` on ``platform.lock``. See :meth:`~palmimo_portal.ports.StateStore.lock_platform`."""
        ensure_private_dir(self._state_dir)
        fd = os.open(self._platform_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PlatformLockTimeoutError() from None
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def read_public_catalog_cache(self) -> PublicCatalogCacheState:
        path = self._state_dir / "public_catalog_cache.json"
        if not path.is_file():
            return PublicCatalogCacheState()
        try:
            payload = json.loads(path.read_bytes())
            fetched_at = payload.get("fetched_at")
            _require_optional_type(fetched_at, (int, float), "public catalog fetched_at")
            asset = parse_public_catalog_payload(payload)
            if len(asset.apps) != len(payload["apps"]):
                raise TypeError("public catalog cache contains invalid items")
            return PublicCatalogCacheState(asset.generated_at, asset.apps, fetched_at)
        except (OSError, ValueError, TypeError, AttributeError, RecursionError, PublicCatalogSourceError) as error:
            logger.warning("public catalog cache unreadable: %s", error)
            return PublicCatalogCacheState()

    def write_public_catalog_cache(self, state: PublicCatalogCacheState) -> None:
        payload = {
            "schema": 1,
            "generated_at": state.generated_at,
            "fetched_at": state.fetched_at,
            "apps": [
                {
                    **asdict(app),
                    "env": {
                        name: {key: value for key, value in asdict(spec).items() if value is not None}
                        for name, spec in app.env.items()
                    },
                }
                for app in state.apps
            ],
        }
        atomic_write_text(self._state_dir / "public_catalog_cache.json", json.dumps(payload))

    @staticmethod
    def _parse_auth(text: str) -> AuthState:
        """Parse ``auth.json`` text, raising on any decode, shape, or type problem.

        Valid JSON of the wrong shape must be rejected just as loudly as
        invalid JSON -- both are "corrupt" from the caller's point of view.
        """
        data: Any = json.loads(text)
        if not isinstance(data, dict):
            raise TypeError(f"auth.json top-level value is a {type(data).__name__}, expected an object")
        password_hash, signing_key = data["password_hash"], data["signing_key"]
        if not isinstance(password_hash, str) or not isinstance(signing_key, str):
            raise TypeError("auth.json password_hash/signing_key must be strings")
        return AuthState(password_hash=password_hash, signing_key=signing_key)

    def read_auth(self) -> AuthState | None:
        if not self._auth_path.is_file():
            return None
        try:
            return self._parse_auth(self._auth_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, KeyError, OSError, TypeError, ValueError) as error:
            logger.error("state file is corrupt or unreadable, treating as absent: %s (%s)", self._auth_path, error)
            return None

    def auth_state(self) -> AuthFileState:
        if not self._auth_path.is_file():
            return AuthFileState.ABSENT
        try:
            self._parse_auth(self._auth_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, KeyError, OSError, TypeError, ValueError) as error:
            logger.error("auth state file is corrupt or unreadable: %s (%s)", self._auth_path, error)
            return AuthFileState.CORRUPT
        return AuthFileState.PRESENT

    def create_auth(self, state: AuthState) -> None:
        payload = {"password_hash": state.password_hash, "signing_key": state.signing_key}
        try:
            create_exclusive_text(self._auth_path, json.dumps(payload))
        except FileExistsError as error:
            raise AuthAlreadyExistsError() from error
        except OSError as error:
            logger.error("failed to create state file %s: %s", self._auth_path, error)
            raise

    def write_auth(self, state: AuthState) -> None:
        payload = {"password_hash": state.password_hash, "signing_key": state.signing_key}
        try:
            atomic_write_text(self._auth_path, json.dumps(payload))
        except OSError as error:
            logger.error("failed to write state file %s: %s", self._auth_path, error)
            raise

    def delete_auth(self) -> None:
        """Remove ``auth.json`` under :meth:`lock_auth`, and rotate an existing initial-mode key.

        See :meth:`~palmimo_portal.ports.StateStore.delete_auth` for why the
        key is rotated in place only when it already exists (preserving
        :meth:`read_or_create_initial_signing_key`'s lazy-creation contract).
        Rotation happens **before** the unlink: if this raises partway
        through, the caller must be left at worst with "nothing changed
        yet", never "credentials gone, but a stale initial-mode cookie
        still verifies" -- unlinking first would open exactly that window.
        """
        with self.lock_auth():
            if self._initial_session_key_path.is_file():
                fresh_key = secrets.token_urlsafe(32)
                atomic_write_text(self._initial_session_key_path, json.dumps({"signing_key": fresh_key}))
            existed = self._auth_path.exists()
            self._auth_path.unlink(missing_ok=True)
            if existed:
                fsync_dir(self._state_dir)

    @staticmethod
    def _parse_wifi_attempt(text: str) -> WifiAttempt:
        """Parse ``last_attempt.json`` text, raising on any decode, shape, or type problem.

        Not security-bearing, but still validated the same way as ``auth.json``:
        a wrong-shaped payload must be treated as absent, not raise past this
        adapter's tolerant-read contract into a 500.
        """
        data: Any = json.loads(text)
        if not isinstance(data, dict):
            raise TypeError(f"last_attempt.json top-level value is a {type(data).__name__}, expected an object")
        ssid, result, timestamp = data["ssid"], data["result"], data["timestamp"]
        if not isinstance(ssid, str) or not isinstance(result, str) or not isinstance(timestamp, int | float):
            raise TypeError("last_attempt.json ssid/result/timestamp have unexpected types")
        observed_connection_name = data.get("observed_connection_name")
        if observed_connection_name is not None and not isinstance(observed_connection_name, str):
            raise TypeError("last_attempt.json observed_connection_name must be a string or absent/null")
        # A pre-existing record (written before ssid validation existed, or with an
        # untrusted observed_connection_name) can hold a lone surrogate: valid JSON,
        # not valid UTF-8 -- which would make every later serialization of this
        # attempt raise. Encode-check here so read_last_wifi_attempt can delete the
        # poisoned file outright, healing by removal rather than masking on every call.
        for value in (ssid, observed_connection_name):
            if value is not None:
                value.encode("utf-8")
        return WifiAttempt(
            ssid=ssid, result=result, timestamp=float(timestamp), observed_connection_name=observed_connection_name
        )

    def read_last_wifi_attempt(self) -> WifiAttempt | None:
        if not self._last_attempt_path.is_file():
            return None
        try:
            return self._parse_wifi_attempt(self._last_attempt_path.read_text(encoding="utf-8"))
        except UnicodeEncodeError as error:
            # Masking without deleting would re-warn on every ~10s status poll forever.
            # No lock needed: writes here are lock-free too, so missing_ok=True alone
            # makes a concurrent deleter a silent no-op rather than a crash.
            self._last_attempt_path.unlink(missing_ok=True)
            logger.warning(
                "state file contained an ssid/observed name that cannot encode to UTF-8, deleted it: %s (%s)",
                self._last_attempt_path,
                error,
            )
            return None
        except (json.JSONDecodeError, KeyError, OSError, TypeError, ValueError) as error:
            logger.error(
                "state file is corrupt or unreadable, treating as absent: %s (%s)", self._last_attempt_path, error
            )
            return None

    def write_last_wifi_attempt(self, attempt: WifiAttempt) -> None:
        payload = {
            "ssid": attempt.ssid,
            "result": attempt.result,
            "timestamp": attempt.timestamp,
            "observed_connection_name": attempt.observed_connection_name,
        }
        try:
            atomic_write_text(self._last_attempt_path, json.dumps(payload))
        except OSError as error:
            logger.error("failed to write state file %s: %s", self._last_attempt_path, error)
            raise

    def read_checklist_dismissed(self) -> bool:
        if not self._home_path.is_file():
            return False
        try:
            data: Any = json.loads(self._home_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as error:
            logger.error("state file is corrupt or unreadable, treating as absent: %s (%s)", self._home_path, error)
            return False
        return isinstance(data, dict) and data.get("checklist_dismissed") is True

    def write_checklist_dismissed(self, dismissed: bool) -> None:
        try:
            atomic_write_text(self._home_path, json.dumps({"checklist_dismissed": dismissed}))
        except OSError as error:
            logger.error("failed to write state file %s: %s", self._home_path, error)
            raise

    def read_or_create_initial_signing_key(self) -> str:
        key = self._read_initial_signing_key()
        if key is not None:
            return key

        fresh_key = secrets.token_urlsafe(32)
        payload = json.dumps({"signing_key": fresh_key})
        try:
            create_exclusive_text(self._initial_session_key_path, payload)
            return fresh_key
        except FileExistsError:
            pass

        # A file exists but our read above returned None -- either a
        # concurrent writer won the creation race, or the pre-existing
        # file is genuinely corrupt. Re-read to tell the two apart.
        won = self._read_initial_signing_key()
        if won is not None:
            return won

        # Still unreadable: genuinely corrupt, not a race -- repair in
        # place with atomic_write_text (which overwrites) rather than
        # minting a fresh key every restart that never gets persisted.
        logger.warning(
            "initial session key file is corrupt, repairing with a freshly generated key: %s",
            self._initial_session_key_path,
        )
        atomic_write_text(self._initial_session_key_path, payload)
        return fresh_key

    def discard_initial_signing_key(self) -> None:
        """Delete the initial-mode signing key file, fsyncing the parent directory afterward.

        Without the fsync, a power loss right after this call returns could
        lose the unlink itself, resurrecting a key
        :func:`~palmimo_portal.core.auth.change_password_from_initial`
        already told the rest of the system is gone.
        """
        existed = self._initial_session_key_path.exists()
        self._initial_session_key_path.unlink(missing_ok=True)
        if existed:
            fsync_dir(self._state_dir)

    def _read_initial_signing_key(self) -> str | None:
        if not self._initial_session_key_path.is_file():
            return None
        try:
            data: Any = json.loads(self._initial_session_key_path.read_text(encoding="utf-8"))
            key = data["signing_key"] if isinstance(data, dict) else None
        except (json.JSONDecodeError, KeyError, OSError, TypeError, ValueError) as error:
            logger.error(
                "initial session key file is corrupt or unreadable, regenerating: %s (%s)",
                self._initial_session_key_path,
                error,
            )
            return None
        if not isinstance(key, str) or not key:
            logger.error(
                "initial session key file has an unexpected shape, regenerating: %s",
                self._initial_session_key_path,
            )
            return None
        return key

    @staticmethod
    def _parse_update_state(text: str, *, path: Path | None = None) -> UpdateState:
        """Parse ``update.json`` text, raising on any decode, shape, or type problem.

        Not security-bearing -- unlike ``auth.json``, a parse failure here
        is treated as absent by :meth:`read_update_state`, not a distinct
        "corrupt" state. Still validated strictly: a malformed ``latest.tag``
        would later be handed to ``git``/``uv`` as an update target, and a
        non-numeric ``started_at`` would make
        :func:`~palmimo_portal.core.update.expire_stale_restart` raise on
        every status call.

        An unrecognized ``job.state``/``job.kind`` is the one exception to
        "raise and fall back to idle": handled here directly, salvaging
        ``latest``/``checked_at``/``previous_tag`` and resetting only
        ``job`` to :data:`~palmimo_portal.core.update.IDLE_UPDATE_JOB`
        (logged at WARNING) -- what a *downgrade* to an older Portal build
        sees reading a state a newer build already advanced past.
        """
        data: Any = json.loads(text)
        if not isinstance(data, dict):
            raise TypeError(f"update.json top-level value is a {type(data).__name__}, expected an object")

        latest_data = data.get("latest")
        latest = None
        if latest_data is not None:
            if not isinstance(latest_data, dict):
                raise TypeError("update.json latest must be an object or null")
            tag, name, published_at, html_url = (
                latest_data["tag"],
                latest_data["name"],
                latest_data["published_at"],
                latest_data["html_url"],
            )
            if not all(isinstance(value, str) for value in (tag, name, published_at, html_url)):
                raise TypeError("update.json latest.tag/name/published_at/html_url must be strings")
            if not is_valid_release_tag(tag):
                raise TypeError(f"update.json latest.tag is not a valid release tag: {tag!r}")
            latest = Release(tag=tag, name=name, published_at=published_at, html_url=html_url)

        checked_at = data.get("checked_at")
        _require_optional_type(checked_at, (int, float), "update.json checked_at")
        previous_tag = data.get("previous_tag")
        _require_optional_type(previous_tag, str, "update.json previous_tag")

        job_data = data["job"]
        if not isinstance(job_data, dict):
            raise TypeError("update.json job must be an object")

        job_state = job_data["state"]
        job_kind = job_data.get("kind", "update")
        for field_name in ("target", "step", "error"):
            _require_optional_type(job_data.get(field_name), str, f"update.json job.{field_name}")
        for field_name in ("started_at", "finished_at", "restarting_at"):
            _require_optional_type(job_data.get(field_name), (int, float), f"update.json job.{field_name}")

        if job_state not in _VALID_UPDATE_JOB_STATES or job_kind not in _VALID_UPDATE_JOB_KINDS:
            logger.warning(
                "update.json job has an unrecognized state/kind (state=%r, kind=%r), likely from a newer "
                "Portal build -- salvaging latest/checked_at/previous_tag and resetting the job to idle: %s",
                job_state,
                job_kind,
                path,
            )
            return UpdateState(latest=latest, checked_at=checked_at, previous_tag=previous_tag, job=IDLE_UPDATE_JOB)

        job = UpdateJob(
            state=job_state,
            kind=job_kind,
            target=job_data.get("target"),
            step=job_data.get("step"),
            error=job_data.get("error"),
            started_at=job_data.get("started_at"),
            finished_at=job_data.get("finished_at"),
            # Absent in an `update.json` written before this field existed --
            # tolerated as `None`, the same as every other optional field
            # here (`.get(...)` rather than `[...]`).
            restarting_at=job_data.get("restarting_at"),
        )
        return UpdateState(latest=latest, checked_at=checked_at, previous_tag=previous_tag, job=job)

    def read_update_state(self) -> UpdateState:
        if not self._update_state_path.is_file():
            return IDLE_UPDATE_STATE
        try:
            return self._parse_update_state(
                self._update_state_path.read_text(encoding="utf-8"), path=self._update_state_path
            )
        except (json.JSONDecodeError, KeyError, OSError, TypeError, ValueError) as error:
            logger.warning(
                "update state file is corrupt or unreadable, treating as idle: %s (%s)", self._update_state_path, error
            )
            return IDLE_UPDATE_STATE

    def write_update_state(self, state: UpdateState) -> None:
        payload = {
            "latest": (
                {
                    "tag": state.latest.tag,
                    "name": state.latest.name,
                    "published_at": state.latest.published_at,
                    "html_url": state.latest.html_url,
                }
                if state.latest is not None
                else None
            ),
            "checked_at": state.checked_at,
            "previous_tag": state.previous_tag,
            "job": {
                "state": state.job.state,
                "kind": state.job.kind,
                "target": state.job.target,
                "step": state.job.step,
                "error": state.job.error,
                "started_at": state.job.started_at,
                "finished_at": state.job.finished_at,
                "restarting_at": state.job.restarting_at,
            },
        }
        try:
            atomic_write_text(self._update_state_path, json.dumps(payload))
        except OSError as error:
            logger.error("failed to write state file %s: %s", self._update_state_path, error)
            raise

    @staticmethod
    def _parse_app_job(data: Any, *, field_prefix: str) -> AppJob:
        if not isinstance(data, dict):
            raise TypeError(f"{field_prefix} must be an object")
        job_id, kind, job_state = data["id"], data["kind"], data["state"]
        if not all(isinstance(value, str) for value in (job_id, kind, job_state)):
            raise TypeError(f"{field_prefix}.id/kind/state must be strings")
        for name in ("step", "error", "error_code", "boot_id", "warning"):
            _require_optional_type(data.get(name), str, f"{field_prefix}.{name}")
        _require_optional_type(data.get("display_name"), str, f"{field_prefix}.display_name")
        for name in ("started_at", "finished_at"):
            _require_optional_type(data.get(name), (int, float), f"{field_prefix}.{name}")
        dropped_bindings = tuple(data.get("dropped_bindings", ()))
        dropped_params = tuple(data.get("dropped_params", ()))
        return AppJob(
            id=job_id,
            kind=kind,
            state=job_state,
            step=data.get("step"),
            error=data.get("error"),
            started_at=data.get("started_at"),
            finished_at=data.get("finished_at"),
            display_name=data.get("display_name"),
            lock_generated=bool(data.get("lock_generated", False)),
            dropped_bindings=dropped_bindings,
            dropped_params=dropped_params,
            error_code=data.get("error_code"),
            boot_id=data.get("boot_id"),
            warning=data.get("warning"),
        )

    @staticmethod
    def _source_payload(source: AppSource) -> dict[str, Any]:
        """Serialize an :class:`AppSource`, omitting ``manifest`` when it is ``None`` (the default).

        Keeps a ledger written before the manifest field existed byte-identical to one written
        since, for every app installed from the default ``palmimo.toml``.
        """
        payload: dict[str, Any] = {
            "type": source.type,
            "url": source.url,
            "ref": source.ref,
            "ref_kind": source.ref_kind,
            "subdir": source.subdir,
            "commit": source.commit,
        }
        if source.manifest is not None:
            payload["manifest"] = source.manifest
        if source.public_app_id is not None:
            payload["public_app_id"] = source.public_app_id
        return payload

    @staticmethod
    def _dump_app_job(job: AppJob) -> dict[str, Any]:
        return {
            "id": job.id,
            "kind": job.kind,
            "state": job.state,
            "step": job.step,
            "error": job.error,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "display_name": job.display_name,
            "lock_generated": job.lock_generated,
            "dropped_bindings": list(job.dropped_bindings),
            "dropped_params": list(job.dropped_params),
            "error_code": job.error_code,
            "boot_id": job.boot_id,
            "warning": job.warning,
        }

    @classmethod
    def _parse_apps_state(cls, text: str) -> AppsState:
        """Parse ``apps.json`` text, raising on any decode, shape, or type problem.

        Like ``auth.json`` (and unlike ``update.json``), a parse failure
        here must surface as a distinct corrupt state, not silently as
        "no apps installed" -- see :meth:`apps_state_file_state`.
        """
        data: Any = json.loads(text)
        if not isinstance(data, dict) or data.get("schema") != 1:
            raise TypeError("apps.json must be an object with schema == 1")
        apps_data = data["apps"]
        if not isinstance(apps_data, dict):
            raise TypeError("apps.json apps must be an object")
        if apps_data and all(cls._is_legacy_app_entry(name, entry) for name, entry in apps_data.items()):
            raise LegacyAppsLedgerError("apps.json uses pre-app-ID app records")
        apps: dict[str, AppRecord] = {}
        for name, entry in apps_data.items():
            if not isinstance(name, str) or APP_ID_RE.fullmatch(name) is None:
                raise TypeError(f"apps.json apps key is not an app id: {name!r}")
            if not isinstance(entry, dict):
                raise TypeError(f"apps.json apps.{name} must be an object")
            source_data = entry["source"]
            if not isinstance(source_data, dict):
                raise TypeError(f"apps.json apps.{name}.source must be an object")
            _require_optional_type(source_data.get("public_app_id"), str, "apps.json public_app_id")
            source = AppSource(
                type=source_data["type"],
                url=source_data.get("url"),
                ref=source_data.get("ref"),
                ref_kind=source_data.get("ref_kind"),
                subdir=source_data.get("subdir"),
                commit=source_data.get("commit"),
                manifest=source_data.get("manifest"),
                public_app_id=source_data.get("public_app_id"),
            )
            last_job_data = entry.get("last_job")
            last_job = (
                cls._parse_app_job(last_job_data, field_prefix=f"apps.json apps.{name}.last_job")
                if last_job_data is not None
                else None
            )
            params = entry.get("params", {})
            if not isinstance(params, dict):
                raise TypeError(f"apps.json apps.{name}.params must be an object")
            requires_python = entry.get("requires_python")
            _require_optional_type(requires_python, str, f"apps.json apps.{name}.requires_python")
            display_firmware = entry.get("display_firmware")
            if display_firmware is not None and display_firmware not in ("1", "2", "none"):
                raise ValueError(f"apps.json apps.{name}.display_firmware is invalid")
            label = entry.get("label")
            _require_optional_type(label, str, f"apps.json apps.{name}.label")
            try:
                manifest = manifest_snapshot(manifest_from_snapshot(entry["manifest"]))
            except ManifestValidationError as error:
                raise TypeError(f"apps.json apps.{name}.manifest is invalid: {error}") from error
            apps[name] = AppRecord(
                name=entry["name"],
                source=source,
                installed_at=entry.get("installed_at"),
                params=params,
                autostart=bool(entry.get("autostart", False)),
                last_job=last_job,
                broken_reason=entry.get("broken_reason"),
                credential_rejected=bool(entry.get("credential_rejected", False)),
                update_available=bool(entry.get("update_available", False)),
                latest_commit=entry.get("latest_commit"),
                manifest=manifest,
                requires_python=requires_python,
                id=name,
                label=label,
                display_firmware=display_firmware,
            )
        current_job_data = data.get("current_job")
        current_job = (
            cls._parse_app_job(current_job_data, field_prefix="apps.json current_job")
            if current_job_data is not None
            else None
        )
        current_job_app = data.get("current_job_app")
        _require_optional_type(current_job_app, str, "apps.json current_job_app")
        last_orphan_job_data = data.get("last_orphan_job")
        last_orphan_job = (
            cls._parse_app_job(last_orphan_job_data, field_prefix="apps.json last_orphan_job")
            if last_orphan_job_data is not None
            else None
        )
        last_orphan_job_app = data.get("last_orphan_job_app")
        _require_optional_type(last_orphan_job_app, str, "apps.json last_orphan_job_app")
        return AppsState(
            apps=apps,
            current_job=current_job,
            current_job_app=current_job_app,
            last_orphan_job=last_orphan_job,
            last_orphan_job_app=last_orphan_job_app,
        )

    @staticmethod
    def _is_legacy_app_entry(name: Any, entry: Any) -> bool:
        if not isinstance(name, str) or _LEGACY_APP_NAME_RE.fullmatch(name) is None:
            return False
        if not isinstance(entry, dict) or "id" in entry or entry.get("name") != name:
            return False
        source = entry.get("source")
        if not isinstance(source, dict) or source.get("type") not in {"git", "zip"}:
            return False
        if any(
            value in source and source[value] is not None and not isinstance(source[value], str)
            for value in ("url", "ref", "ref_kind", "subdir", "commit", "manifest")
        ):
            return False
        if (
            "installed_at" in entry
            and entry["installed_at"] is not None
            and not isinstance(entry["installed_at"], (int, float))
        ):
            return False
        if "params" in entry and not isinstance(entry["params"], dict):
            return False
        if entry.get("last_job") is not None:
            try:
                JsonFileStateStore._parse_app_job(entry["last_job"], field_prefix="apps.json legacy app last_job")
            except (KeyError, TypeError, ValueError):
                return False
        return all(
            key not in entry or entry[key] is None or isinstance(entry[key], value_type)
            for key, value_type in (
                ("autostart", bool),
                ("broken_reason", str),
                ("credential_rejected", bool),
                ("update_available", bool),
                ("latest_commit", str),
            )
        )

    def read_apps_state(self) -> AppsState:
        return self.read_apps_state_with_status()[0]

    def apps_state_file_state(self) -> AppsStateFileState:
        return self.read_apps_state_with_status()[1]

    def read_apps_state_with_status(self) -> tuple[AppsState, AppsStateFileState]:
        path = self._apps_state_path
        try:
            try:
                info = path.lstat()
            except FileNotFoundError:
                return AppsState(), AppsStateFileState.ABSENT
            if stat.S_ISLNK(info.st_mode):
                info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise OSError("apps.json must be a regular file")
            state = self._parse_apps_state(path.read_text(encoding="utf-8"))
        except LegacyAppsLedgerError as error:
            logger.warning("apps: state file uses legacy keys path=%s reason=%s", path, error)
            return AppsState(), AppsStateFileState.LEGACY
        except (KeyError, OSError, TypeError, ValueError) as error:
            logger.error("apps: state file unreadable path=%s reason=%s", path, error)
            return AppsState(), AppsStateFileState.CORRUPT
        return state, AppsStateFileState.PRESENT

    def write_apps_state(self, state: AppsState) -> None:
        payload = {
            "schema": 1,
            "apps": {
                name: {
                    "name": record.name,
                    "source": self._source_payload(record.source),
                    "installed_at": record.installed_at,
                    "params": record.params,
                    "autostart": record.autostart,
                    "last_job": self._dump_app_job(record.last_job) if record.last_job is not None else None,
                    "broken_reason": record.broken_reason,
                    "credential_rejected": record.credential_rejected,
                    "update_available": record.update_available,
                    "latest_commit": record.latest_commit,
                    "manifest": record.manifest,
                    "requires_python": record.requires_python,
                    "label": record.label,
                    "display_firmware": record.display_firmware,
                }
                for name, record in state.apps.items()
            },
            "current_job": self._dump_app_job(state.current_job) if state.current_job is not None else None,
            "current_job_app": state.current_job_app,
            "last_orphan_job": self._dump_app_job(state.last_orphan_job) if state.last_orphan_job is not None else None,
            "last_orphan_job_app": state.last_orphan_job_app,
        }
        try:
            atomic_write_text(self._apps_state_path, json.dumps(payload))
        except OSError as error:
            logger.error("failed to write state file %s: %s", self._apps_state_path, error)
            raise

    def update_apps_state(self, fn: Callable[[AppsState], AppsState]) -> AppsState:
        with self._apps_state_lock:
            state = fn(self.read_apps_state())
            self.write_apps_state(state)
            return state

    @contextlib.contextmanager
    def lock_apps(self) -> Iterator[None]:
        """Non-blocking exclusive ``flock`` on ``apps.lock``. See :meth:`~palmimo_portal.ports.StateStore.lock_apps`."""
        ensure_private_dir(self._state_dir)
        fd = os.open(self._apps_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise AppsLockTimeoutError() from None
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def lock_run(self, timeout_s: float = 0.0) -> Iterator[None]:
        """Non-blocking exclusive ``flock`` on ``run.lock``. See :meth:`~palmimo_portal.ports.StateStore.lock_run`."""
        ensure_private_dir(self._state_dir)
        fd = os.open(self._run_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            deadline = time.monotonic() + timeout_s
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RunLockTimeoutError() from None
                    time.sleep(0.01)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
