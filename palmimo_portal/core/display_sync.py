"""Display asset synchronization and pending retries."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from palmimo_portal.ports import (
    AppsLockTimeoutError,
    DisplaySyncPending,
    DisplaySyncResult,
    DisplayToolError,
    PlatformCommandError,
    PlatformPort,
    RunLockTimeoutError,
    StateStore,
)


logger = logging.getLogger("palmimo_portal")


def pending_display_sync(state: StateStore) -> DisplaySyncPending | None:
    try:
        repairs = state.read_display_asset_repairs()
    except (OSError, ValueError):
        return DisplaySyncPending(True, "Display asset repair state is unavailable.", None)
    if repairs:
        return DisplaySyncPending(True, "App display assets need repair.", None)
    return state.read_display_sync()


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

    @property
    def running(self) -> bool:
        return self._running.is_set()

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
            return self.sync_locked(app_id)

    def retry_pending(self) -> None:
        try:
            if not self._platform_ready():
                self._reset_retry()
                return
            if self._monotonic() < self._retry_at:
                return
            with self._state.lock_apps():
                repairs = self._state.read_display_asset_repairs()
                remaining = self._repair_pending_assets(repairs)
                with self._state.lock_run():
                    if remaining != repairs:
                        # A restart between the two writes must still schedule synchronization.
                        self._state.write_display_sync(DisplaySyncPending(True, None, self._platform.read_boot_id()))
                        self._state.write_display_asset_repairs(remaining)
                    if remaining:
                        self._retry_failed("app display asset repair incomplete")
                        return
                    pending = self._state.read_display_sync()
                    if pending is None or not pending.pending:
                        self._reset_retry()
                        return
                    result = self.sync_locked()
                    if result.result == "failed":
                        self._retry_failed(result.reason or "failed")
                    else:
                        self._reset_retry()
        except (AppsLockTimeoutError, RunLockTimeoutError):
            return
        except (OSError, ValueError, PlatformCommandError, DisplayToolError) as error:
            self._retry_failed(str(error))

    def _repair_pending_assets(self, repairs: set[str]) -> set[str]:
        if self._repair_app_assets is None:
            return repairs
        remaining = repairs.copy()
        for app_id in sorted(repairs):
            try:
                self._repair_app_assets(app_id)
            except Exception:
                logger.exception("display asset repair failed app=%s", app_id)
            else:
                remaining.remove(app_id)
        return remaining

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
