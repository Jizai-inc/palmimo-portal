from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, replace
from typing import Literal

from palmimo_portal.core.apps import new_job_id
from palmimo_portal.core.apps_start import (
    RUN_LOCK_WAIT_SECONDS,
    RUNNING_ACTIVE_STATES,
    AppBusyError,
    AppJobInProgressStartError,
    AppStartError,
    DisplayAssetsPendingError,
    PlatformNotReadyError,
    StartDeps,
    _continue_start_locked,
    _other_active_app,
    _plan_start,
    _prepare_app_data,
    _release_start,
    app_unit_name,
    autostart_apps,
)
from palmimo_portal.core.display_reconcile import DisplayReconciler
from palmimo_portal.core.secrets import collect_registered_secret_values, mask_known_values
from palmimo_portal.ports import (
    AppJob,
    AppRecord,
    AppsLockTimeoutError,
    AppsState,
    PolkitDeniedError,
    RunLockTimeoutError,
)


logger = logging.getLogger("palmimo_portal")


def _finish_start_job(state: AppsState, terminal: AppJob) -> AppsState:
    name = state.current_job_app
    if name is None or name not in state.apps:
        return replace(
            state,
            current_job=None,
            current_job_app=None,
            last_orphan_job=terminal,
            last_orphan_job_app=name,
        )
    return replace(
        state,
        apps={**state.apps, name: replace(state.apps[name], last_job=terminal)},
        current_job=None,
        current_job_app=None,
    )


class StartJobRunner:
    def __init__(self, deps: StartDeps, *, run_in_thread: bool = True) -> None:
        self._deps = deps
        self._run_in_thread = run_in_thread
        self._alive = threading.Event()
        self._terminal: AppJob | None = None

    def is_alive(self) -> bool:
        return self._alive.is_set()

    def current_state(self) -> AppsState:
        state = self._deps.state.read_apps_state()
        view = self.with_finished_job(state)
        if view is state:
            return state
        # A worker may have finished between the ledger read and the liveness check.
        return self.with_finished_job(self._deps.state.read_apps_state())

    def with_finished_job(self, state: AppsState) -> AppsState:
        job = state.current_job
        if job is None or job.kind != "start" or job.state != "running" or self.is_alive():
            return state
        terminal = self._terminal
        if terminal is None or terminal.id != job.id:
            terminal = replace(
                job, state="failed", error="interrupted", error_code="interrupted", finished_at=self._deps.now()
            )
        return _finish_start_job(state, terminal)

    def start(
        self,
        name: str,
        *,
        host: str,
        origin: Literal["api", "autostart", "resume"],
        confirm_display_firmware_switch: bool = False,
        admission: Callable[[], AbstractContextManager[None]] | None = None,
        on_accepted: Callable[[], None] | None = None,
        run_lock_timeout_s: float = RUN_LOCK_WAIT_SECONDS,
    ) -> AppJob:
        """Precheck and release synchronously, then hand apps.lock and run.lock to the worker."""
        deps = self._deps
        locks = ExitStack()
        try:
            try:
                locks.enter_context(deps.state.lock_apps())
            except AppsLockTimeoutError:
                raise AppJobInProgressStartError() from None
            # Publish completion before another job acquires apps.lock.
            locks.callback(self._alive.clear)
            try:
                locks.enter_context(deps.state.lock_run(timeout_s=run_lock_timeout_s))
            except RunLockTimeoutError:
                raise AppBusyError() from None
            with ExitStack() as acceptance:
                if admission is not None:
                    acceptance.enter_context(admission())
                state = deps.state.read_apps_state()
                view = self.with_finished_job(state)
                plan = _plan_start(
                    deps,
                    name,
                    view,
                    host=host,
                    origin=origin,
                    confirm_display_firmware_switch=confirm_display_firmware_switch,
                )
                if view is not state:
                    deps.state.update_apps_state(self.with_finished_job)
                _prepare_app_data(deps.apps_job_ctx, name, repair=True)
                _release_start(deps, plan, origin)
                platform = deps.apps_job_ctx.platform
                job = AppJob(
                    new_job_id(),
                    "start",
                    "running",
                    "firmware" if plan.display_stage else "launch",
                    None,
                    deps.now(),
                    None,
                    display_name=plan.record.name,
                    boot_id=platform.read_boot_id() if platform else None,
                )
                self._alive.set()
                deps.state.update_apps_state(lambda state: replace(state, current_job=job, current_job_app=name))
                if on_accepted is not None:
                    on_accepted()
        except BaseException:
            locks.close()
            raise
        result = job

        def advance(step: str) -> None:
            nonlocal result
            result = replace(result, step=step)
            deps.state.update_apps_state(lambda state: replace(state, current_job=result, current_job_app=name))

        def finish(terminal: AppJob) -> None:
            self._terminal = terminal
            try:
                deps.state.update_apps_state(lambda state: _finish_start_job(state, terminal))
            except Exception:
                logger.exception("app start terminal state could not be written app=%s", name)

        def fail(error: Exception) -> AppJob:
            code = (
                error.code
                if isinstance(error, AppStartError)
                else "polkit_denied"
                if isinstance(error, PolkitDeniedError)
                else "start_failed"
            )
            try:
                detail = str(error)
                if isinstance(error, AppStartError):
                    detail += f": {json.dumps(error.params)}"
                elif not isinstance(error, PolkitDeniedError) and deps.apps_job_ctx.journal.can_read():
                    try:
                        page = deps.apps_job_ctx.journal.read(app_unit_name(name), cursor=None, lines=20)
                        detail += "\n" + "\n".join(entry.message for entry in page.entries)
                    except Exception:
                        logger.warning("app start journal could not be read app=%s", name)
                detail = mask_known_values(detail, collect_registered_secret_values(deps.apps_job_ctx.secrets))
            except Exception:
                logger.warning("app start diagnostic details unavailable app=%s", name)
                detail = code
            return replace(result, state="failed", error=detail, error_code=code, finished_at=deps.now())

        def run() -> None:
            nonlocal result
            try:
                try:
                    warning = _continue_start_locked(deps, plan, on_step=advance, origin=origin)
                    result = replace(result, state="done", step="launch", warning=warning, finished_at=deps.now())
                except Exception as error:
                    result = fail(error)
                finish(result)
            finally:
                locks.close()

        if self._run_in_thread:
            try:
                threading.Thread(target=run, daemon=True, name="palmimo-portal-app-start").start()
            except BaseException as error:
                try:
                    if isinstance(error, Exception):
                        finish(fail(error))
                finally:
                    locks.close()
                raise
        else:
            run()
        return result


@dataclass(frozen=True)
class _StartupTarget:
    name: str
    origin: Literal["autostart", "resume"]
    generation: int
    installed_at: float | None
    commit: str | None
    interrupted_job: AppJob | None

    def matches(self, state: AppsState) -> bool:
        record = state.apps.get(self.name)
        if record is None or (record.installed_at, record.source.commit) != (self.installed_at, self.commit):
            return False
        if self.origin == "autostart":
            return autostart_apps(state)[:1] == [self.name]
        return self.interrupted_job is not None and record.last_job == self.interrupted_job


def _startup_blocked(deps: StartDeps, state: AppsState, name: str) -> bool:
    return (
        deps.wifi_setup_active()
        or deps.state.read_preempted_app() is not None
        or _other_active_app(deps, name, state) is not None
    )


class _StartupCancelledError(Exception):
    pass


class DeferredStartup:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._generation = 0
        self._stopped = False
        self._pending: _StartupTarget | None = None

    def generation(self) -> int:
        with self._lock:
            return self._generation

    def cancel(self, *, stopping: bool = False) -> None:
        with self._lock:
            self._generation += 1
            self._stopped |= stopping
            self._pending = None

    def start(
        self,
        runner: StartJobRunner,
        record: AppRecord,
        *,
        host: str,
        origin: Literal["autostart", "resume"],
        generation: int,
    ) -> AppJob | None:
        target = _StartupTarget(
            record.id,
            origin,
            generation,
            record.installed_at,
            record.source.commit,
            record.last_job if origin == "resume" else None,
        )
        try:
            return self._attempt(runner, target, host=host, retry=False)
        except _StartupCancelledError:
            return None
        except DisplayAssetsPendingError:
            with self._lock:
                if generation == self._generation:
                    self._pending = target
                    logger.info("startup: deferred %s app=%s code=display_assets_pending", origin, target.name)
            return None

    def retry(self, runner: StartJobRunner, reconciler: DisplayReconciler, *, host: str) -> None:
        with self._lock:
            target = self._pending
            if target is None:
                return
        deps = runner._deps
        try:
            state = deps.state.read_apps_state()
            if not target.matches(state):
                self._forget(target)
                return
            if reconciler.state_of(target.name).state == "pending" or _startup_blocked(deps, state, target.name):
                return
            self._attempt(runner, target, host=host, retry=True)
        except (
            AppJobInProgressStartError,
            AppBusyError,
            DisplayAssetsPendingError,
            PlatformNotReadyError,
            AppsLockTimeoutError,
            RunLockTimeoutError,
        ):
            return
        except _StartupCancelledError:
            self._forget(target)
        except Exception as error:
            self._forget(target)
            code = error.code if isinstance(error, AppStartError) else "start_failed"
            logger.warning("startup: discarded deferred %s app=%s code=%s", target.origin, target.name, code)

    def _attempt(self, runner: StartJobRunner, target: _StartupTarget, *, host: str, retry: bool) -> AppJob:
        deps = runner._deps

        @contextmanager
        def admission() -> Iterator[None]:
            with self._lock:
                if self._stopped or target.generation != self._generation or (retry and self._pending is not target):
                    raise _StartupCancelledError()
                state = deps.state.read_apps_state()
                if not target.matches(state):
                    raise _StartupCancelledError()
                if retry:
                    if _startup_blocked(deps, state, target.name):
                        raise AppBusyError()
                    if deps.app_unit.status(target.name).active_state in RUNNING_ACTIVE_STATES:
                        raise _StartupCancelledError()
                yield
                if self._pending is target:
                    self._pending = None

        return runner.start(
            target.name,
            host=host,
            origin=target.origin,
            admission=admission,
            run_lock_timeout_s=0 if retry else RUN_LOCK_WAIT_SECONDS,
        )

    def _forget(self, target: _StartupTarget) -> None:
        with self._lock:
            if self._pending is target:
                self._pending = None
