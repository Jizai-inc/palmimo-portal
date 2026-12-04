from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass

from palmimo_portal.core.telemetry import (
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
    PolkitDeniedError,
    TelemetryConfigPort,
    TelemetryLauncherStatus,
    TelemetryRuntimePort,
    TelemetryStore,
    TelemetryUnitPort,
    TelemetryUnitStatus,
)


logger = logging.getLogger("palmimo_portal")


class TelemetryApplyError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class TelemetrySnapshot:
    settings: TelemetrySettings
    available: bool
    unit: TelemetryUnitStatus
    launcher: TelemetryLauncherStatus | None
    applied: bool
    healthy: bool


class TelemetryService:
    def __init__(
        self,
        store: TelemetryStore,
        config: TelemetryConfigPort,
        unit: TelemetryUnitPort,
        runtime: TelemetryRuntimePort,
        clock: ClockPort,
        *,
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
        self.sleep = sleep if sleep is not None else clock.sleep
        self.timeout_s = timeout_s
        self.job_timeout_s = job_timeout_s
        self.poll_interval_s = poll_interval_s

    def _unit_status(self, *, timeout_s: float = 5) -> TelemetryUnitStatus:
        try:
            return self.unit.status(timeout_s=timeout_s)
        except (AdapterUnavailableError, TimeoutError):
            return TelemetryUnitStatus("unknown", "unknown", "unknown")

    def _available(self, unit: TelemetryUnitStatus) -> bool:
        return self.runtime.installed() and unit.load_state == "loaded"

    def _snapshot(self, saved: bytes | None) -> TelemetrySnapshot:
        settings = settings_from_json(saved) if saved is not None else default_settings()
        unit = self._unit_status()
        available = self._available(unit)
        launcher = self.runtime.launcher_status()
        applied = launcher is not None and (
            (saved is None and launcher.source == "default")
            or (
                saved is not None
                and launcher.source == "portal"
                and launcher.sha256 == hashlib.sha256(render_collector_config(settings)).hexdigest()
            )
        )
        return TelemetrySnapshot(settings, available, unit, launcher, applied, available and self.runtime.healthy())

    def view(self) -> TelemetrySnapshot:
        with self.store.lock():
            return self._snapshot(self.store.read())

    def apply(self, raw: object) -> TelemetrySnapshot:
        with self.store.lock():
            previous = self.store.read()
            snapshot = self._snapshot(previous)
            if not snapshot.available:
                raise TelemetryApplyError("telemetry_unavailable")
            settings = resolve_settings(raw, snapshot.settings)
            saved = settings_to_json(settings)
            generated = render_collector_config(settings)
            old_config = self.config.read()
            if previous == saved and old_config == generated and snapshot.applied:
                return snapshot
            self._install(saved, generated, previous, old_config, rollback=True)
            return self._snapshot(saved)

    def _install(
        self, saved: bytes, generated: bytes, old_saved: bytes | None, old_config: bytes | None, *, rollback: bool
    ) -> None:
        token = self.config.stage(generated)
        try:
            self.store.write(saved)
            self.config.commit(token)
        except BaseException:
            self.store.write(old_saved)
            self.config.restore(old_config)
            raise
        finally:
            self.config.discard(token)
        try:
            self._restart_and_confirm(generated)
        except PolkitDeniedError:
            raise
        except (TelemetryApplyError, AdapterUnavailableError, TimeoutError) as error:
            if rollback:
                self.store.write(old_saved)
                self.config.restore(old_config)
                try:
                    self.unit.request_restart(timeout_s=5)
                except (PolkitDeniedError, AdapterUnavailableError, TimeoutError):
                    logger.warning("Collector rollback restart could not be queued")
            if isinstance(error, TelemetryApplyError):
                raise
            raise TelemetryApplyError("telemetry_config_failed_to_start") from None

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
            raise TelemetryApplyError("telemetry_config_failed_to_start")
        invocation = ""
        expected = hashlib.sha256(generated).hexdigest()
        while (remaining := deadline - self.clock.monotonic()) > 0:
            unit = self._unit_status(timeout_s=min(5, remaining))
            if unit.invocation_id and unit.invocation_id != before:
                if invocation and invocation != unit.invocation_id:
                    raise TelemetryApplyError("telemetry_config_failed_to_start")
                invocation = unit.invocation_id
            launcher = self.runtime.launcher_status()
            if invocation and launcher is not None and launcher.invocation_id == invocation:
                if launcher.source == "default":
                    raise TelemetryApplyError("telemetry_config_failed_to_start")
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
                self.config.cleanup()
                saved = self.store.read()
                if saved is None or not self._available(self._unit_status()):
                    return
                generated = render_collector_config(settings_from_json(saved))
                old_config = self.config.read()
                if old_config != generated:
                    self._install(saved, generated, saved, old_config, rollback=False)
        except Exception:
            logger.warning("Collector startup reconciliation could not finish")
