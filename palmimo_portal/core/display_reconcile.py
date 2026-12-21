from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from palmimo_portal.core.apps import resolve_subdir
from palmimo_portal.core.apps_assets import (
    DisplayAssetConversionError,
    DisplayAssetsRequireV2Error,
    MissingDisplayAssetError,
    prepare_display_assets,
)
from palmimo_portal.core.manifest import ManifestValidationError, manifest_from_snapshot
from palmimo_portal.core.secrets import mask_authorization_lines
from palmimo_portal.ports import (
    AppRecord,
    AppsLockTimeoutError,
    AppsStateFileState,
    DisplayAssetsStatus,
    DisplayToolError,
    InvalidManifestSourceError,
    RunLockTimeoutError,
)


if TYPE_CHECKING:
    from palmimo_portal.core.apps_jobs import AppsJobContext


logger = logging.getLogger("palmimo_portal")
_TRUSTED_LEDGER = {AppsStateFileState.PRESENT, AppsStateFileState.ABSENT}
Fingerprint = tuple[float | None, str | None, str | None, str | None]
FailureKind = Literal["conversion", "missing", "capacity"]


@dataclass(frozen=True)
class DisplayReconcileState:
    state: Literal["verified", "pending", "unfixable"]
    reason: str | None = None
    kind: FailureKind | None = None


_PENDING = DisplayReconcileState("pending")
_VERIFIED = DisplayReconcileState("verified")


@dataclass(frozen=True)
class _Entry:
    generation: int
    result: DisplayReconcileState = _PENDING
    failure: tuple[Fingerprint, DisplayReconcileState] | None = None
    due: float | None = 0.0
    delay: float = 60.0


class DisplayReconciler:
    def __init__(self, *, platform_ready: Callable[[], bool], monotonic: Callable[[], float] = time.monotonic) -> None:
        self._ready = platform_ready
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._entries: dict[str, _Entry] = {}
        self._generation = 0
        self._discovery: int | None = None
        self._discovery_due = 0.0
        self._discovery_delay = 60.0
        self._was_available: bool | None = None
        self._running = 0

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running > 0

    def state_of(self, app_id: str) -> DisplayReconcileState:
        with self._lock:
            entry = self._entries.get(app_id)
            return entry.result if entry is not None else _PENDING

    def failures(self) -> dict[str, DisplayReconcileState]:
        with self._lock:
            return {
                app_id: entry.result for app_id, entry in self._entries.items() if entry.result.state == "unfixable"
            }

    def request(self, apps: Iterable[str] | None = None) -> None:
        with self._lock:
            self._generation += 1
            ticket = self._generation
            if apps is None:
                self._discovery = ticket
                self._discovery_due = 0.0
                self._discovery_delay = 60.0
            else:
                for app_id in apps:
                    self._enqueue(app_id, ticket)

    def begin_change(self, app_id: str) -> int:
        with self._lock:
            self._generation += 1
            self._entries[app_id] = _Entry(self._generation)
            return self._generation

    def verified(self, app_id: str, ticket: int) -> None:
        with self._lock:
            entry = self._entries.get(app_id)
            if entry is not None and entry.generation == ticket:
                self._entries[app_id] = _Entry(ticket, _VERIFIED, due=None)

    def _enqueue(self, app_id: str, generation: int) -> None:
        entry = self._entries.get(app_id)
        if entry is None:
            self._entries[app_id] = _Entry(generation)
        elif entry.generation < generation:
            result = entry.result if entry.result.state == "unfixable" else _PENDING
            self._entries[app_id] = replace(entry, generation=generation, result=result, due=0.0)

    def _available(self, ctx: AppsJobContext) -> bool:
        try:
            return (
                ctx.state is not None
                and ctx.platform is not None
                and self._ready()
                and (ctx.platform.has_display_firmware_tool())
            )
        except Exception as error:
            logger.debug("display reconciliation readiness check failed: %s", error)
            return False

    def reconcile(self, ctx: AppsJobContext, apps: Iterable[str] | None = None) -> None:
        targets = set(apps) if apps is not None else None
        self.request(targets)
        if self._available(ctx):
            self._run(ctx, targets, one=False)

    def tick(self, ctx: AppsJobContext) -> None:
        available = self._available(ctx)
        with self._lock:
            became_available = available and self._was_available is False
            self._was_available = available
        if became_available:
            self.request()
        if available:
            self._run(ctx, None, one=True)

    def _run(self, ctx: AppsJobContext, targets: set[str] | None, *, one: bool) -> None:
        with self._lock:
            self._running += 1
        try:
            if targets is None:
                self._discover(ctx)
            now = self._monotonic()
            with self._lock:
                ready = [
                    (app_id, entry)
                    for app_id, entry in self._entries.items()
                    if (targets is None or app_id in targets) and entry.due is not None and entry.due <= now
                ]
            ready.sort(key=lambda item: (item[1].due or 0.0, item[1].generation, item[0]))
            for app_id, entry in ready[:1] if one else ready:
                self._check(ctx, app_id, entry)
        finally:
            with self._lock:
                self._running -= 1

    def _discover(self, ctx: AppsJobContext) -> None:
        assert ctx.state is not None and ctx.platform is not None
        with self._lock:
            ticket = self._discovery
            if ticket is None or self._discovery_due > self._monotonic():
                return
        try:
            with ctx.state.lock_apps():
                ledger, file_state = ctx.state.read_apps_state_with_status()
                if file_state not in _TRUSTED_LEDGER:
                    return
                with ctx.state.lock_run():
                    ids = ledger.apps.keys() | ctx.platform.display_assets_status().apps.keys()
        except (AppsLockTimeoutError, RunLockTimeoutError):
            return
        except Exception as error:
            logger.warning("display reconciliation discovery failed: %s", mask_authorization_lines(str(error)))
            with self._lock:
                if ticket == self._discovery:
                    self._discovery_due = self._monotonic() + self._discovery_delay
                    self._discovery_delay = min(self._discovery_delay * 2, 900.0)
            return
        with self._lock:
            if ticket == self._discovery:
                self._discovery = None
            for app_id in ids | self._entries.keys():
                self._enqueue(app_id, ticket)

    def _check(self, ctx: AppsJobContext, app_id: str, entry: _Entry) -> None:
        assert ctx.state is not None and ctx.platform is not None
        result = _PENDING
        failure = entry.failure
        try:
            with ctx.state.lock_apps():
                with self._lock:
                    if self._entries.get(app_id) != entry:
                        return
                ledger, file_state = ctx.state.read_apps_state_with_status()
                if file_state not in _TRUSTED_LEDGER:
                    return
                record = ledger.apps.get(app_id)
                with ctx.state.lock_run():
                    status = ctx.platform.display_assets_status()
                    stored = status.apps.get(app_id)
                    stored_digest = stored.digest if stored is not None else None
                    if record is None:
                        failure = None
                        if stored is not None:
                            ctx.platform.uninstall_display_assets(app_id)
                        result = _VERIFIED
                    else:
                        fingerprint = (
                            record.installed_at,
                            record.source.commit,
                            record.display_assets_digest,
                            stored_digest,
                        )
                        if failure is not None and failure[0] == fingerprint:
                            result = failure[1]
                        else:
                            failure = None
                            result = self._check_installed(ctx, app_id, record, status)
                            if result.state == "unfixable":
                                failure = (fingerprint, result)
        except (AppsLockTimeoutError, RunLockTimeoutError):
            pass
        except Exception as error:
            logger.warning("display reconciliation failed app=%s: %s", app_id, mask_authorization_lines(str(error)))
        with self._lock:
            if self._entries.get(app_id) != entry:
                return
            if result == _VERIFIED:
                self._entries[app_id] = _Entry(entry.generation, result, due=None)
            else:
                self._entries[app_id] = _Entry(
                    entry.generation,
                    result,
                    failure,
                    self._monotonic() + entry.delay,
                    min(entry.delay * 2, 900.0),
                )

    def _check_installed(
        self, ctx: AppsJobContext, app_id: str, record: AppRecord, status: DisplayAssetsStatus
    ) -> DisplayReconcileState:
        assert ctx.state is not None and ctx.platform is not None
        stored = status.apps.get(app_id)
        digest = record.display_assets_digest
        declared = bool(record.manifest and record.manifest.get("assets"))
        if declared and stored is not None and not stored.invalid and digest is not None and stored.digest == digest:
            return _VERIFIED
        if declared or (stored is not None and stored.invalid):
            try:
                saved = self._rebuild(ctx, app_id, record, status)
                digest = saved if declared else None
            except (MissingDisplayAssetError, InvalidManifestSourceError, FileNotFoundError) as error:
                return DisplayReconcileState("unfixable", str(error), "missing")
            except (DisplayAssetConversionError, DisplayAssetsRequireV2Error, ManifestValidationError) as error:
                return DisplayReconcileState("unfixable", str(error), "conversion")
            except DisplayToolError as error:
                if error.short_by is None:
                    raise
                return DisplayReconcileState("unfixable", str(error), "capacity")
        else:
            if stored is not None:
                ctx.platform.uninstall_display_assets(app_id)
            digest = None
        if digest != record.display_assets_digest:
            ctx.state.update_apps_state(
                lambda state: replace(
                    state, apps={**state.apps, app_id: replace(state.apps[app_id], display_assets_digest=digest)}
                )
            )
        return _VERIFIED

    def _rebuild(self, ctx: AppsJobContext, app_id: str, record: AppRecord, status: DisplayAssetsStatus) -> str:
        assert ctx.platform is not None
        if record.manifest is None:
            raise MissingDisplayAssetError(["installed manifest snapshot is missing"])
        if record.broken_reason:
            raise MissingDisplayAssetError([record.broken_reason])
        tree = ctx.app_dir(app_id)
        if tree.is_symlink():
            raise MissingDisplayAssetError(["installed app tree is a symlink"])
        project = resolve_subdir(tree, record.source.subdir)
        if not project.is_dir():
            raise MissingDisplayAssetError(["installed project is missing"])
        manifest = manifest_from_snapshot(record.manifest)
        with prepare_display_assets(ctx, manifest, project, had_assets=True, on_step=lambda _: None, status=status) as (
            _,
            directory,
        ):
            assert directory is not None
            digest = ctx.platform.replace_display_assets(app_id, directory)
            if not isinstance(digest, str) or not digest:
                raise ValueError("invalid replacement digest")
            return digest
