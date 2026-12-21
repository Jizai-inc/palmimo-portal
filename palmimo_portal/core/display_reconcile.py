from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from palmimo_portal.core.apps import validate_git_subdir_shape
from palmimo_portal.core.apps_assets import (
    DisplayAssetConversionError,
    DisplayAssetsRequireV2Error,
    MissingDisplayAssetError,
    prepare_display_assets,
)
from palmimo_portal.core.manifest import ManifestValidationError, manifest_from_snapshot
from palmimo_portal.core.secrets import mask_authorization_lines
from palmimo_portal.ports import (
    AppAssetsStatus,
    AppRecord,
    AppsLockTimeoutError,
    AppsState,
    AppsStateFileState,
    DisplayAssetsStatus,
    DisplayBusyError,
    DisplayFirmwareNeed,
    DisplayToolError,
    InvalidManifestSourceError,
    RunLockTimeoutError,
    StateStore,
)


if TYPE_CHECKING:
    from palmimo_portal.core.apps_jobs import AppsJobContext


logger = logging.getLogger("palmimo_portal")
_LOCK_RETRY_SECONDS = 5.0
_TRUSTED_LEDGER = {AppsStateFileState.PRESENT, AppsStateFileState.ABSENT}
Fingerprint = tuple[float | None, str | None, str | None, str | None, tuple[int, int, int] | None]
FailureKind = Literal["conversion", "missing", "capacity"]


@dataclass(frozen=True)
class DisplayReconcileState:
    state: Literal["verified", "pending", "unfixable"]
    reason: str | None = None
    kind: FailureKind | None = None


_PENDING = DisplayReconcileState("pending")
_VERIFICATION_FAILED = DisplayReconcileState("pending", "verification_failed")
_VERIFIED = DisplayReconcileState("verified")


@dataclass(frozen=True)
class _Entry:
    generation: int
    result: DisplayReconcileState = _PENDING
    failure: tuple[Fingerprint, DisplayReconcileState] | None = None
    due: float | None = 0.0
    delay: float = 60.0
    transient_failures: int = 0


@dataclass(frozen=True)
class _Work:
    app_id: str
    entry: _Entry
    record: AppRecord | None
    stored: AppAssetsStatus | None

    @property
    def declared(self) -> bool:
        return bool(self.record and self.record.manifest and self.record.manifest.get("assets"))


def _fingerprint(
    record: AppRecord,
    stored: AppAssetsStatus | None,
    status: DisplayAssetsStatus,
    kind: FailureKind | None,
) -> Fingerprint:
    capacity = None
    if kind == "capacity":
        sizes = [(asset.bytes + 4095) // 4096 * 4096 for asset in status.standard]
        capacity = (status.capacity, sum(sizes), max(sizes, default=0))
    return (
        record.installed_at,
        record.source.commit,
        record.display_assets_digest,
        stored.digest if stored else None,
        capacity,
    )


class DisplayReconciler:
    def __init__(
        self,
        *,
        platform_ready: Callable[[], bool],
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._ready = platform_ready
        self._monotonic = monotonic
        self._sleep = sleep
        self._lock = threading.Lock()
        self._entries: dict[str, _Entry] = {}
        self._generation = 0
        self._discovery: int | None = None
        self._discovery_due = 0.0
        self._discovery_delay = 60.0
        self._was_available: bool | None = None
        self._running = 0
        self._running_since = 0.0

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running > 0

    def running_for(self, seconds: float) -> bool:
        with self._lock:
            return self._running > 0 and self._monotonic() - self._running_since >= seconds

    def state_of(self, app_id: str) -> DisplayReconcileState:
        with self._lock:
            entry = self._entries.get(app_id)
            return entry.result if entry is not None else _PENDING

    def failures(self) -> dict[str, DisplayReconcileState]:
        with self._lock:
            return {
                app_id: entry.result for app_id, entry in self._entries.items() if entry.result.state == "unfixable"
            }

    def request(self, apps: Iterable[str] | None = None, *, coalesce: bool = False) -> None:
        with self._lock:
            self._generation += 1
            ticket = self._generation
            if apps is None:
                self._discovery = ticket
                self._discovery_due = 0.0
                self._discovery_delay = 60.0
            else:
                for app_id in apps:
                    self._enqueue(app_id, ticket, coalesce=coalesce)

    def retry_capacity_failures(self) -> None:
        with self._lock:
            for app_id, entry in self._entries.items():
                if entry.failure is not None and entry.failure[1].kind == "capacity":
                    self._generation += 1
                    self._entries[app_id] = _Entry(self._generation, entry.failure[1])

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

    def forget(self, app_id: str, ticket: int) -> None:
        with self._lock:
            entry = self._entries.get(app_id)
            if entry is not None and entry.generation == ticket:
                del self._entries[app_id]

    def _enqueue(self, app_id: str, generation: int, *, coalesce: bool = False) -> None:
        entry = self._entries.get(app_id)
        if entry is None:
            self._entries[app_id] = _Entry(generation)
        elif entry.generation < generation:
            if (
                coalesce
                and entry.failure is None
                and entry.result.state == "pending"
                and (entry.due is not None and entry.due <= self._monotonic())
            ):
                return
            result = _PENDING if entry.result.state == "verified" else entry.result
            self._entries[app_id] = replace(entry, generation=generation, result=result, due=0.0)

    def available(self, ctx: AppsJobContext) -> bool:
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

    def reconcile(
        self, ctx: AppsJobContext, apps: Iterable[str] | None = None, *, wait_for_locks: bool = False
    ) -> None:
        targets = set(apps) if apps is not None else None
        self.request(targets)
        if self.available(ctx):
            self._run(ctx, targets, one=False, wait_for_locks=wait_for_locks)

    def tick(self, ctx: AppsJobContext) -> None:
        available = self.available(ctx)
        with self._lock:
            became_available = available and self._was_available is False
            self._was_available = available
        if became_available:
            self.request()
        if available:
            self._run(ctx, None, one=True)

    @contextmanager
    def _locks(self, state: StateStore, wait: bool) -> Iterator[None]:
        attempts = 3 if wait else 1
        for attempt in range(attempts):
            with ExitStack() as locks:
                try:
                    locks.enter_context(state.lock_apps())
                    locks.enter_context(state.lock_run())
                except (AppsLockTimeoutError, RunLockTimeoutError):
                    if attempt + 1 == attempts:
                        raise
                else:
                    yield
                    return
            self._sleep(0.5)

    def _due(self, targets: set[str] | None, now: float) -> dict[str, _Entry]:
        return {
            app_id: entry
            for app_id, entry in self._entries.items()
            if (targets is None or app_id in targets) and entry.due is not None and entry.due <= now
        }

    def _run(self, ctx: AppsJobContext, targets: set[str] | None, *, one: bool, wait_for_locks: bool = False) -> None:
        assert ctx.state is not None and ctx.platform is not None
        with self._lock:
            now = self._monotonic()
            discovery = self._discovery if targets is None and self._discovery_due <= now else None
            due = self._due(targets, now)
            if discovery is None and not due:
                return
            if self._running == 0:
                self._running_since = now
            self._running += 1
        try:
            try:
                with self._locks(ctx.state, wait_for_locks):
                    ledger, file_state = ctx.state.read_apps_state_with_status()
                    if file_state not in _TRUSTED_LEDGER:
                        return
                    if discovery is not None:
                        with self._lock:
                            if discovery == self._discovery:
                                for app_id in ledger.apps:
                                    self._enqueue(app_id, discovery)
                                due = self._due(targets, self._monotonic())
                    status = ctx.platform.display_assets_status()
                    snapshot = replace(status, apps=status.apps.copy())
                    work = self._observe(ledger, snapshot, targets, discovery)
            except (AppsLockTimeoutError, RunLockTimeoutError):
                self._defer_scan(due, discovery, contention=True)
                return
            except DisplayBusyError:
                self._defer_scan(due, discovery, contention=True, busy=True)
                return
            except Exception as error:
                logger.warning("display reconciliation status failed: %s", mask_authorization_lines(str(error)))
                self._defer_scan(due, discovery, contention=False)
                return
            for item in work[:1] if one else work:
                self._apply(ctx, item, snapshot, wait_for_locks)
        finally:
            with self._lock:
                self._running -= 1

    def _observe(
        self, ledger: AppsState, status: DisplayAssetsStatus, targets: set[str] | None, discovery: int | None
    ) -> list[_Work]:
        with self._lock:
            if discovery is not None and discovery == self._discovery:
                self._discovery = None
                for app_id in ledger.apps.keys() | status.apps.keys():
                    self._enqueue(app_id, discovery)
            now = self._monotonic()
            for app_id, entry in list(self._entries.items()):
                if targets is not None and app_id not in targets:
                    continue
                record = ledger.apps.get(app_id)
                stored = status.apps.get(app_id)
                if record is None and stored is None:
                    del self._entries[app_id]
                elif entry.failure is not None:
                    fingerprint, failure = entry.failure
                    if record is None or fingerprint != _fingerprint(record, stored, status, failure.kind):
                        result = failure if record is not None and failure.kind == "capacity" else _PENDING
                        self._entries[app_id] = _Entry(entry.generation, result, due=now)

            work = []
            due = self._due(targets, now)
            for app_id, entry in sorted(
                due.items(), key=lambda item: (item[1].due or 0.0, item[1].generation, item[0])
            ):
                record = ledger.apps.get(app_id)
                stored = status.apps.get(app_id)
                item = _Work(app_id, entry, record, stored)
                if entry.failure is not None:
                    self._entries[app_id] = replace(entry, result=entry.failure[1], due=None, delay=60.0)
                elif self._matches(item):
                    self._entries[app_id] = _Entry(entry.generation, _VERIFIED, due=None)
                else:
                    work.append(item)
            return work

    @staticmethod
    def _matches(item: _Work) -> bool:
        record, stored = item.record, item.stored
        if record is None:
            return False
        if not item.declared:
            return stored is None and record.display_assets_digest is None
        return (
            stored is not None
            and not stored.invalid
            and record.display_assets_digest is not None
            and record.display_assets_digest == stored.digest
        )

    def _defer_scan(
        self, due: dict[str, _Entry], discovery: int | None, *, contention: bool, busy: bool = False
    ) -> None:
        for app_id, entry in due.items():
            self._defer(app_id, entry, contention=contention, busy=busy)
        with self._lock:
            if discovery is not None and discovery == self._discovery:
                delay = _LOCK_RETRY_SECONDS if contention else self._discovery_delay
                self._discovery_due = self._monotonic() + delay
                if not contention:
                    self._discovery_delay = min(delay * 2, 900.0)

    def _defer(self, app_id: str, entry: _Entry, *, contention: bool, busy: bool = False) -> None:
        with self._lock:
            if self._entries.get(app_id) is entry:
                delay = _LOCK_RETRY_SECONDS if contention else entry.delay
                failures = entry.transient_failures + int(busy or not contention)
                result = _VERIFICATION_FAILED if failures >= 3 else _PENDING
                if entry.failure is None and entry.result.kind == "capacity":
                    result = entry.result
                self._entries[app_id] = replace(
                    entry,
                    result=result,
                    due=self._monotonic() + delay,
                    delay=entry.delay if contention else min(delay * 2, 900.0),
                    transient_failures=failures,
                )

    def _apply(self, ctx: AppsJobContext, item: _Work, snapshot: DisplayAssetsStatus, wait: bool) -> None:
        assert ctx.state is not None and ctx.platform is not None
        app_id, entry, record = item.app_id, item.entry, item.record
        try:
            with ExitStack() as scratch:
                directory = None
                failure = None
                if item.declared:
                    assert record is not None
                    try:
                        _, directory = scratch.enter_context(self._prepare(ctx, app_id, record, snapshot))
                    except (MissingDisplayAssetError, InvalidManifestSourceError, FileNotFoundError) as error:
                        failure = DisplayReconcileState("unfixable", str(error), "missing")
                    except (DisplayAssetConversionError, DisplayAssetsRequireV2Error, ManifestValidationError) as error:
                        failure = DisplayReconcileState("unfixable", str(error), "conversion")
                    except DisplayToolError as error:
                        if error.short_by is None:
                            raise
                        failure = DisplayReconcileState("unfixable", str(error), "capacity")

                with self._locks(ctx.state, wait):
                    with self._lock:
                        if self._entries.get(app_id) is not entry:
                            return
                    ledger, file_state = ctx.state.read_apps_state_with_status()
                    if file_state not in _TRUSTED_LEDGER:
                        return
                    current = ledger.apps.get(app_id)
                    if current != record:
                        self._defer(app_id, entry, contention=True)
                        return
                    status = ctx.platform.display_assets_status()
                    if status.apps.get(app_id) != item.stored or (
                        item.declared and (status.capacity, status.standard) != (snapshot.capacity, snapshot.standard)
                    ):
                        self._defer(app_id, entry, contention=True)
                        return
                    if failure is None:
                        try:
                            self._store(ctx, item, directory)
                        except DisplayToolError as error:
                            if not item.declared or error.short_by is None:
                                raise
                            failure = DisplayReconcileState("unfixable", str(error), "capacity")
                    self._complete(item, failure, status)
        except (AppsLockTimeoutError, RunLockTimeoutError):
            self._defer(app_id, entry, contention=True)
        except DisplayBusyError:
            self._defer(app_id, entry, contention=True, busy=True)
        except Exception as error:
            logger.warning("display reconciliation failed app=%s: %s", app_id, mask_authorization_lines(str(error)))
            self._defer(app_id, entry, contention=False)

    def _complete(self, item: _Work, failure: DisplayReconcileState | None, status: DisplayAssetsStatus) -> None:
        with self._lock:
            if self._entries.get(item.app_id) is not item.entry:
                return
            if item.record is None:
                del self._entries[item.app_id]
            elif failure is None:
                self._entries[item.app_id] = _Entry(item.entry.generation, _VERIFIED, due=None)
            else:
                self._entries[item.app_id] = _Entry(
                    item.entry.generation,
                    failure,
                    (_fingerprint(item.record, item.stored, status, failure.kind), failure),
                    due=None,
                )

    def _store(self, ctx: AppsJobContext, item: _Work, directory: Path | None) -> None:
        assert ctx.state is not None and ctx.platform is not None
        digest = None
        if directory is not None:
            digest = ctx.platform.replace_display_assets(item.app_id, directory)
            if not isinstance(digest, str) or not digest:
                raise ValueError("invalid replacement digest")
        elif item.stored is not None:
            ctx.platform.uninstall_display_assets(item.app_id)
            self.retry_capacity_failures()
        if item.record is not None and digest != item.record.display_assets_digest:
            ctx.state.update_apps_state(
                lambda state: replace(
                    state,
                    apps={
                        **state.apps,
                        item.app_id: replace(state.apps[item.app_id], display_assets_digest=digest),
                    },
                )
            )

    def _prepare(
        self, ctx: AppsJobContext, app_id: str, record: AppRecord, status: DisplayAssetsStatus
    ) -> AbstractContextManager[tuple[DisplayFirmwareNeed | None, Path | None]]:
        if record.manifest is None:
            raise MissingDisplayAssetError(["installed manifest snapshot is missing"])
        if record.broken_reason:
            raise MissingDisplayAssetError([record.broken_reason])
        tree = ctx.app_dir(app_id)
        if tree.is_symlink():
            raise MissingDisplayAssetError(["installed app tree is a symlink"])
        try:
            project = tree / (validate_git_subdir_shape(record.source.subdir) or "")
            ctx.project_environment.check_project_directory(project, root=ctx.apps_dir)
        except (FileNotFoundError, NotADirectoryError, ValueError) as error:
            raise MissingDisplayAssetError(["installed project is missing"]) from error
        manifest = manifest_from_snapshot(record.manifest)
        return prepare_display_assets(
            ctx,
            manifest,
            project,
            had_assets=True,
            on_step=lambda _: None,
            status=status,
            strict_environment=True,
            source_root=ctx.apps_dir,
        )
