"""Display asset synchronization and pending retries."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from palmimo_portal.core.secrets import mask_authorization_lines
from palmimo_portal.ports import (
    AppsLockTimeoutError,
    AppsStateFileState,
    DisplaySyncPending,
    DisplaySyncResult,
    DisplayToolError,
    PlatformCommandError,
    PlatformPort,
    RunLockTimeoutError,
    StateStore,
)


logger = logging.getLogger("palmimo_portal")


def read_or_rebuild_display_asset_repairs(state: StateStore) -> set[str]:
    """The caller holds apps.lock so the repair set and installed ledger agree."""
    try:
        return state.read_display_asset_repairs()
    except (OSError, ValueError) as error:
        apps, status = state.read_apps_state_with_status()
        if status not in {AppsStateFileState.ABSENT, AppsStateFileState.PRESENT}:
            raise ValueError("Cannot rebuild display asset repairs without a valid app ledger") from error
        repairs = set(apps.apps)
        state.replace_invalid_display_asset_repairs(repairs)
        return repairs


def record_display_sync(state: StateStore, platform: PlatformPort, result: DisplaySyncResult) -> None:
    if result.result == "synced":
        pending = None
    elif result.result == "busy" or (result.result == "failed" and result.deleted):
        pending = DisplaySyncPending(True, result.reason, platform.read_boot_id())
    else:
        return
    _write_display_sync(state, pending)


def _write_display_sync(state: StateStore, pending: DisplaySyncPending | None) -> None:
    try:
        state.write_display_sync(pending)
    except OSError:
        logger.warning("display sync record could not be written")


class DisplaySyncService:
    def __init__(
        self,
        state: StateStore,
        platform: PlatformPort,
        *,
        platform_ready: Callable[[], bool] = lambda: True,
        monotonic: Callable[[], float] = time.monotonic,
        repair_app_assets: Callable[[str], None] | None = None,
    ) -> None:
        self._state = state
        self._platform = platform
        self._running = threading.Event()
        self._platform_ready = platform_ready
        self._monotonic = monotonic
        self._repair_app_assets = repair_app_assets
        self._retry_reason: str | None = None
        self._retry_delay = 60.0
        self._retry_at = 0.0
        self._repair_retry_at = 0.0
        self._repair_retry_delay = 60.0
        self._repair_failures: dict[str, str] = {}

    @property
    def running(self) -> bool:
        return self._running.is_set()

    def _available(self) -> bool:
        try:
            return self._platform_ready() and self._platform.has_display_firmware_tool()
        except Exception as error:
            logger.debug("display readiness check failed: %s", error)
            return False

    def pending(self, *, detailed: bool = False) -> DisplaySyncPending | None:
        try:
            repairs = self._state.read_display_asset_repairs()
        except (OSError, ValueError):
            if self._available():
                return DisplaySyncPending(True, "Display asset repair state is unavailable.", None)
        else:
            if repairs and self._available():
                reason = self._repair_failure_reason(repairs) if detailed else None
                return DisplaySyncPending(True, reason or "App display assets need repair.", None)
        return self._state.read_display_sync()

    def sync_locked(self, app_id: str | None = None) -> DisplaySyncResult:
        """The caller must hold run.lock."""
        self._running.set()
        try:
            try:
                result = self._platform.sync_display_assets(app_id)
            except (PlatformCommandError, DisplayToolError) as error:
                _write_display_sync(self._state, DisplaySyncPending(True, str(error), self._platform.read_boot_id()))
                raise
            record_display_sync(self._state, self._platform, result)
            if result.result == "synced":
                self._reset_retry()
            return result
        finally:
            self._running.clear()

    def sync(self, app_id: str | None = None) -> DisplaySyncResult:
        with self._state.lock_apps(), self._state.lock_run():
            if self._available():
                self._repair_pending_assets_locked(app_id)
            return self.sync_locked(app_id)

    def sync_app_locked(self, app_id: str) -> DisplaySyncResult:
        """The caller holds apps.lock and run.lock through repair and launch."""
        remaining, _ = self._repair_pending_assets_locked(app_id)
        if app_id in remaining:
            raise DisplayToolError(self._repair_failure_reason({app_id}) or "App display assets need repair.")
        return self.sync_locked(app_id)

    def retry_pending(self) -> None:
        try:
            if not self._available():
                self._reset_retry()
                self._reset_repair_retry()
                return
            now = self._monotonic()
            pending = self._state.read_display_sync()
            sync_due = pending is not None and pending.pending and now >= self._retry_at
            repairs_pending = self._has_pending_repairs()
            repair_due = repairs_pending and now >= self._repair_retry_at
            if pending is None or not pending.pending:
                self._reset_retry()
            if not repairs_pending:
                self._reset_repair_retry()
            if not (sync_due or repair_due):
                return
            with self._state.lock_apps(), self._state.lock_run():
                repaired = self._retry_repairs_locked() if repair_due else False
                pending = self._state.read_display_sync()
                if (sync_due or repaired) and pending is not None and pending.pending:
                    result = self.sync_locked()
                    if result.result == "failed":
                        self._retry_failed(result.reason or "failed")
                    else:
                        self._reset_retry()
        except (AppsLockTimeoutError, RunLockTimeoutError):
            return
        except (OSError, ValueError, PlatformCommandError, DisplayToolError) as error:
            self._retry_failed(str(error))

    def _has_pending_repairs(self) -> bool:
        try:
            return bool(self._state.read_display_asset_repairs())
        except (OSError, ValueError):
            return True

    def _retry_repairs_locked(self) -> bool:
        try:
            remaining, repaired = self._repair_pending_assets_locked()
        except (OSError, ValueError) as error:
            logger.warning("display asset repair state unavailable reason=%s", " ".join(str(error).splitlines()))
            self._back_off_repairs()
            return False
        if remaining:
            self._back_off_repairs()
        else:
            self._reset_repair_retry()
        return repaired

    def _repair_pending_assets_locked(self, app_id: str | None = None) -> tuple[set[str], bool]:
        repairs = read_or_rebuild_display_asset_repairs(self._state)
        if self._repair_app_assets is None:
            return repairs, False
        remaining = repairs.copy()
        for target in sorted(repairs if app_id is None else repairs & {app_id}):
            try:
                self._repair_app_assets(target)
            except Exception as error:
                reason = " ".join(mask_authorization_lines(str(error)).splitlines()) or type(error).__name__
                if self._repair_failures.get(target) != reason:
                    logger.warning("display asset repair failed app=%s reason=%s", target, reason)
                self._repair_failures[target] = reason
            else:
                remaining.remove(target)
        if remaining != repairs:
            # A restart between the two writes must still schedule synchronization.
            pending = self._state.read_display_sync()
            if pending is None or not pending.pending:
                self._state.write_display_sync(DisplaySyncPending(True, None, self._platform.read_boot_id()))
            self._state.write_display_asset_repairs(remaining)
        self._repair_failures = {
            target: reason for target, reason in self._repair_failures.items() if target in remaining
        }
        return remaining, remaining != repairs

    def _repair_failure_reason(self, repairs: set[str]) -> str | None:
        failures = self._repair_failures
        return next((f"{target}: {failures[target]}" for target in sorted(repairs & failures.keys())), None)

    def _reset_retry(self) -> None:
        self._retry_reason = None
        self._retry_delay = 60.0
        self._retry_at = 0.0

    def _retry_failed(self, reason: str) -> None:
        if reason != self._retry_reason:
            logger.warning("display sync retry failed reason=%s", " ".join(reason.splitlines()))
            self._retry_delay = 60.0
        self._retry_reason = reason
        self._retry_delay = min(self._retry_delay * 2, 900.0)
        self._retry_at = self._monotonic() + self._retry_delay

    def _reset_repair_retry(self) -> None:
        self._repair_retry_at = 0.0
        self._repair_retry_delay = 60.0

    def _back_off_repairs(self) -> None:
        self._repair_retry_delay = min(self._repair_retry_delay * 2, 900.0)
        self._repair_retry_at = self._monotonic() + self._repair_retry_delay
