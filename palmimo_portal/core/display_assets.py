from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from palmimo_portal.core.apps_assets import DisplayAssetConversionError, DisplayCapacityError
from palmimo_portal.ports import (
    DisplayAssetPreview,
    DisplayAssetPreviewsPort,
    DisplayAssetsStatus,
    DisplaySyncPending,
    DisplaySyncPort,
    DisplaySyncResult,
    DisplayToolError,
    PlatformCommandError,
    PlatformPort,
    StandardAssetsPort,
    StateStore,
)


logger = logging.getLogger("palmimo_portal")


class UnknownDisplayAssetError(Exception):
    pass


class DisplayPreviewExpiredError(Exception):
    pass


@dataclass(frozen=True)
class DisplayAssetCapacity:
    ok: bool
    short_by: int
    apps_no_longer_fit: tuple[str, ...]


def replacement_capacity(status: DisplayAssetsStatus, name: str, size: int) -> DisplayAssetCapacity:
    sizes = [((size if row.name == name else row.bytes) + 4095) // 4096 * 4096 for row in status.standard]
    total = sum(sizes)
    largest = max(sizes, default=0)
    short_by = max(0, total + largest - status.capacity)
    apps = []
    for app_id, app in sorted(status.apps.items()):
        shortage = total + app.bytes + max(largest, app.largest) - status.capacity
        if shortage > 0:
            apps.append(app_id)
            short_by = max(short_by, shortage)
    return DisplayAssetCapacity(short_by == 0, short_by, tuple(apps))


@dataclass
class DisplayAssetsService:
    state: StateStore
    platform: PlatformPort
    standards: StandardAssetsPort
    previews: DisplayAssetPreviewsPort
    schedule_reconcile: Callable[[], None] = lambda: None
    capacity_changed: Callable[[], None] = lambda: None

    def require_standard(self, name: str) -> None:
        if name not in self.standards.list_standard_names():
            raise UnknownDisplayAssetError(name)

    def listing(self) -> tuple[DisplayAssetsStatus, dict[str, Any]]:
        with self.state.lock_run():
            status = self.platform.display_assets_status()
        catalog = self.standards.read_catalog()
        entries = {entry["id"].removeprefix("palmimo/"): entry for entry in catalog.get("assets", [])}
        return status, entries

    def source(self, name: str, variant: Literal["default", "override"]) -> tuple[bytes, str]:
        self.require_standard(name)
        source = None
        if variant == "override":
            source = self.previews.read_original(name)
        else:
            content = self.standards.read_source(name)
            if content is not None:
                source = content, "application/json"
        if source is None:
            raise UnknownDisplayAssetError(name)
        return source

    def preview(
        self, name: str, content: bytes, suffix: str
    ) -> tuple[DisplayAssetPreview, list[str], DisplayAssetCapacity]:
        self.require_standard(name)
        preview = self.previews.create(name, content, suffix)
        try:
            conversion = preview.conversion
            if not conversion.ok:
                raise DisplayAssetConversionError(name, conversion.errors)
            with self.state.lock_run():
                status = self.platform.display_assets_status()
            standard = next(row for row in status.standard if row.name == name)
            lost = sorted(set(standard.default_params) - conversion.params.keys())
            if conversion.bytes is None:
                raise ValueError("converted asset has no size")
            return preview, lost, replacement_capacity(status, name, conversion.bytes)
        except BaseException:
            self.previews.delete(preview.token)
            raise

    def put(self, name: str, token: str, sync: DisplaySyncPort) -> DisplaySyncResult:
        self.require_standard(name)
        with self.state.lock_apps(), self.state.lock_run():
            saved = False
            try:
                with self.previews.open(name, token) as preview:
                    if preview is None:
                        raise DisplayPreviewExpiredError(token)
                    status = self.platform.display_assets_status()
                    if preview.conversion.bytes is None:
                        raise ValueError("converted asset has no size")
                    capacity = replacement_capacity(status, name, preview.conversion.bytes)
                    if not capacity.ok:
                        raise DisplayCapacityError(capacity.short_by)
                    with self.previews.save_original(name, preview):
                        self.platform.override_display_asset(name, preview.path)
                        saved = True
            except OSError:
                if saved:
                    self.previews.delete_original(name)
                raise
            finally:
                if saved:
                    try:
                        try:
                            self.capacity_changed()
                        finally:
                            result = self._sync_saved(sync)
                    finally:
                        self.previews.delete(token)
            return result

    def delete(self, name: str, sync: DisplaySyncPort) -> DisplaySyncResult:
        names = self.standards.list_standard_names()
        with self.state.lock_apps(), self.state.lock_run():
            if name not in names and name not in self.platform.display_assets_status().orphan_overrides:
                raise UnknownDisplayAssetError(name)
            self.platform.override_display_asset(name, None)
            try:
                self.previews.delete_original(name)
            finally:
                try:
                    self.capacity_changed()
                finally:
                    result = self._sync_saved(sync)
            return result

    def _sync_saved(self, sync: DisplaySyncPort) -> DisplaySyncResult:
        try:
            return sync.sync_locked()
        except (PlatformCommandError, DisplayToolError) as error:
            reason = str(error)
            logger.warning("saved display asset could not be synchronized: %s", reason)
            try:
                self.state.write_display_sync(DisplaySyncPending(True, reason, self.platform.read_boot_id()))
            except OSError:
                logger.warning("display sync record could not be written")
            return DisplaySyncResult("failed", (), (), reason)

    def sync(self, sync: DisplaySyncPort) -> DisplaySyncResult:
        try:
            return sync.sync()
        finally:
            self.schedule_reconcile()
