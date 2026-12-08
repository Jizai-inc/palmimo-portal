from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace

from palmimo_portal.core.telemetry import (
    POWER_MIN_PLATFORM_VERSION,
    StoredTelemetryError,
    TelemetrySettings,
    default_settings,
    render_collector_config,
    resolve_settings,
    settings_from_json,
    settings_to_json,
)
from palmimo_portal.ports import (
    AdapterUnavailableError,
    ClockPort,
    PlatformPort,
    PolkitDeniedError,
    TelemetryConfigPort,
    TelemetryLauncherStatus,
    TelemetryPending,
    TelemetryRuntimePort,
    TelemetryStore,
    TelemetryUnitPort,
    TelemetryUnitStatus,
)


logger = logging.getLogger("palmimo_portal")


class TelemetryApplyError(Exception):
    def __init__(self, code: str, reason: str | None = None) -> None:
        self.code = code
        self.params = {"reason": reason} if reason is not None else {}
        super().__init__(code)


@dataclass(frozen=True)
class TelemetrySnapshot:
    settings: TelemetrySettings
    available: bool
    unit: TelemetryUnitStatus
    launcher: TelemetryLauncherStatus | None
    applied: bool
    healthy: bool
    applying: bool = False
    saved_unreadable: bool = False
    power_available: bool = False


def _saved_settings(saved: bytes | None, unreadable: bool) -> tuple[TelemetrySettings, bool]:
    try:
        return (settings_from_json(saved) if saved is not None else default_settings()), unreadable
    except (StoredTelemetryError, RecursionError):
        return default_settings(), True


class TelemetryService:
    def __init__(
        self,
        store: TelemetryStore,
        config: TelemetryConfigPort,
        unit: TelemetryUnitPort,
        runtime: TelemetryRuntimePort,
        clock: ClockPort,
        *,
        version: Callable[[], str],
        platform: PlatformPort,
        sleep: Callable[[float], None] | None = None,
        timeout_s: float = 90,
        job_timeout_s: float = 45,
        poll_interval_s: float = 0.5,
    ) -> None:
        self.store = store
        self.config = config
        self.unit = unit
        self.runtime = runtime
        self.clock = clock
        self.version = version
        self.platform = platform
        self.sleep = sleep if sleep is not None else clock.sleep
        self.timeout_s = timeout_s
        self.job_timeout_s = job_timeout_s
        self.poll_interval_s = poll_interval_s

    def _platform_version(self) -> int | None:
        installed = self.platform.read_installed()
        return installed.version if installed else None

    def _render_config(self, settings: TelemetrySettings) -> bytes:
        return render_collector_config(settings, platform_version=self._platform_version())

    def _unit_status(self, *, timeout_s: float = 5) -> TelemetryUnitStatus:
        try:
            return self.unit.status(timeout_s=timeout_s)
        except (AdapterUnavailableError, TimeoutError):
            return TelemetryUnitStatus("unknown", "unknown", "unknown")

    def _available(self, unit: TelemetryUnitStatus) -> bool:
        return self.runtime.installed() and unit.load_state == "loaded"

    def _read_saved(self) -> tuple[bytes | None, bool]:
        try:
            return self.store.read(), False
        except OSError:
            return None, True

    def saved_settings(self) -> tuple[TelemetrySettings, bool]:
        return _saved_settings(*self._read_saved())

    def _snapshot(self, saved: bytes | None, unreadable: bool = False, *, applying: bool = False) -> TelemetrySnapshot:
        settings, unreadable = _saved_settings(saved, unreadable)
        unit = self._unit_status()
        available = self._available(unit)
        launcher = self.runtime.launcher_status()
        applied = (
            not applying
            and not unreadable
            and launcher is not None
            and (
                (saved is None and launcher.source == "default")
                or (
                    saved is not None
                    and launcher.source == "portal"
                    and launcher.sha256 == hashlib.sha256(self._render_config(settings)).hexdigest()
                )
            )
        )
        platform_version = self._platform_version()
        return TelemetrySnapshot(
            settings,
            available,
            unit,
            launcher,
            applied,
            available and self.runtime.healthy(),
            applying,
            unreadable,
            platform_version is not None and platform_version >= POWER_MIN_PLATFORM_VERSION,
        )

    def view(self) -> TelemetrySnapshot:
        try:
            applying = self.store.is_locked()
        except OSError:
            applying = False
        return self._snapshot(*self._read_saved(), applying=applying)

    def apply(self, raw: object) -> TelemetrySnapshot:
        with self.store.lock():
            self._recover()
            previous, unreadable = self._read_saved()
            snapshot = self._snapshot(previous, unreadable)
            if not snapshot.available:
                raise TelemetryApplyError("telemetry_unavailable")
            settings = resolve_settings(raw, snapshot.settings, power_available=snapshot.power_available)
            saved = settings_to_json(settings)
            generated = self._render_config(settings)
            old_config = self.config.read()
            if previous == saved and old_config == generated and snapshot.applied:
                return snapshot
            self._install(saved, generated, TelemetryPending(previous, old_config, unreadable), write_saved=True)
            return self._snapshot(saved)

    def _restore(self, pending: TelemetryPending, *, restart: bool) -> None:
        """Restore Collector bytes first; retain the journal until both files and restart are restored."""
        self.config.restore(pending.config)
        if pending.saved_unreadable:
            self.store.restore_unreadable()
        else:
            self.store.write(pending.saved)
        if restart:
            self.unit.request_restart(timeout_s=5)
        self._write_pending(None)

    def _write_pending(self, pending: TelemetryPending | None) -> None:
        try:
            self.store.write_pending(pending)
        except OSError:
            raise TelemetryApplyError("telemetry_storage_failed") from None

    def _recover(self) -> None:
        try:
            pending = self.store.read_pending()
            if pending is None:
                return
            launcher = self.runtime.launcher_status()
            if (
                pending.new_sha256 is not None
                and launcher is not None
                and launcher.source == "portal"
                and launcher.sha256 == pending.new_sha256
                and hashlib.sha256(self.config.read() or b"").hexdigest() == pending.new_sha256
                and self.runtime.healthy()
            ):
                self._write_pending(None)
            else:
                self._restore(pending, restart=True)
        except TimeoutError:
            raise TelemetryApplyError("telemetry_apply_timeout") from None
        except OSError:
            raise TelemetryApplyError("telemetry_storage_failed") from None

    def _install(self, saved: bytes, generated: bytes, pending: TelemetryPending, *, write_saved: bool) -> None:
        token = self.config.stage(generated)
        try:
            self._write_pending(replace(pending, new_sha256=hashlib.sha256(generated).hexdigest()))
            try:
                if pending.saved_unreadable:
                    self.store.preserve_unreadable()
                if write_saved:
                    self.store.write(saved)
                self.config.commit(token)
                self._restart_and_confirm(generated)
            except PolkitDeniedError:
                self._restore(pending, restart=False)
                raise
            except (TelemetryApplyError, AdapterUnavailableError, TimeoutError) as error:
                try:
                    self._restore(pending, restart=True)
                except (PolkitDeniedError, AdapterUnavailableError, TimeoutError):
                    logger.warning("Collector rollback restart could not be queued")
                if isinstance(error, TelemetryApplyError):
                    raise
                raise TelemetryApplyError("telemetry_config_failed_to_start") from None
            except Exception:
                self._restore(pending, restart=True)
                raise
            else:
                self._write_pending(None)
        finally:
            self.config.discard(token)

    def _failed_start(self, before: str) -> TelemetryApplyError:
        launcher = self.runtime.launcher_status()
        unit = self._unit_status()
        reason = (
            launcher.reason
            if launcher is not None and launcher.invocation_id == unit.invocation_id and unit.invocation_id != before
            else None
        )
        return TelemetryApplyError("telemetry_config_failed_to_start", reason)

    def _restart_and_confirm(self, generated: bytes) -> None:
        deadline = self.clock.monotonic() + self.timeout_s
        before = self._unit_status(timeout_s=min(5, self.timeout_s)).invocation_id
        remaining = deadline - self.clock.monotonic()
        if remaining <= 0:
            raise TelemetryApplyError("telemetry_apply_timeout")
        try:
            result: str | None = self.unit.restart(timeout_s=min(self.job_timeout_s, remaining))
        except TimeoutError:
            result = None
        if result is not None and result != "done":
            raise self._failed_start(before)
        invocation = ""
        expected = hashlib.sha256(generated).hexdigest()
        while (remaining := deadline - self.clock.monotonic()) > 0:
            unit = self._unit_status(timeout_s=min(5, remaining))
            launcher = self.runtime.launcher_status()
            correlated = launcher is not None and launcher.invocation_id == unit.invocation_id
            new_invocation = bool(unit.invocation_id) and (
                (bool(before) and unit.invocation_id != before)
                or (not before and unit.active_state in {"active", "activating"} and (result == "done" or correlated))
            )
            if new_invocation:
                if invocation and invocation != unit.invocation_id:
                    raise TelemetryApplyError(
                        "telemetry_config_failed_to_start", launcher.reason if correlated and launcher else None
                    )
                invocation = unit.invocation_id
            if invocation and launcher is not None and launcher.invocation_id == invocation:
                if launcher.source == "default":
                    raise TelemetryApplyError("telemetry_config_failed_to_start", launcher.reason)
                remaining = deadline - self.clock.monotonic()
                if (
                    unit.active_state == "active"
                    and launcher.sha256 == expected
                    and remaining > 0
                    and self.runtime.healthy(timeout_s=min(2, remaining))
                    and self.clock.monotonic() <= deadline
                ):
                    return
            remaining = deadline - self.clock.monotonic()
            if remaining > 0:
                self.sleep(min(self.poll_interval_s, remaining))
        raise TelemetryApplyError("telemetry_apply_timeout")

    def reconcile(self) -> None:
        try:
            with self.store.lock():
                self._recover()
                self.config.cleanup()
                if not self._available(self._unit_status()):
                    return
                try:
                    previous_version = self.config.read_portal_version()
                    if self.config.sync_portal_version(self.version()):
                        try:
                            if self.unit.restart(timeout_s=self.job_timeout_s) != "done":
                                raise TelemetryApplyError("telemetry_config_failed_to_start")
                        except Exception:
                            self.config.restore_portal_version(previous_version)
                            raise
                except Exception:
                    logger.warning("Collector Portal version reconciliation could not finish", exc_info=True)
                saved, unreadable = self._read_saved()
                settings, unreadable = _saved_settings(saved, unreadable)
                if saved is None or unreadable:
                    return
                generated = self._render_config(settings)
                old_config = self.config.read()
                if old_config != generated:
                    self._install(saved, generated, TelemetryPending(saved, old_config), write_saved=False)
        except Exception:
            logger.warning("Collector startup reconciliation could not finish", exc_info=True)
