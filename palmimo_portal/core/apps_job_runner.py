"""Runs install/update/delete jobs on a background thread, under ``apps.lock``, for the whole pipeline.

Mirrors :class:`~palmimo_portal.core.update_runner.UpdateRunner`'s shape
(``run_in_thread=False`` is the same synchronous test seam), but with one
twist install/update/delete do not need: :meth:`AppsJobRunner.start_install`
takes an already-fetched :class:`~palmimo_portal.core.apps_jobs.PreparedInstall`
(``api/apps.py`` calls :func:`~palmimo_portal.core.apps_jobs.prepare_install_zip`/
``prepare_install_git`` synchronously first) so the app's name -- and an
``app_exists`` conflict -- are known, and ``current_job_app`` can be set,
*before* this runner ever starts a thread. Only the unbounded step
(``uv sync``) actually runs in the background.

**Lock handoff across threads.** ``apps.lock`` is entered in the caller's
thread (a non-blocking attempt -- contention raises
:class:`~palmimo_portal.ports.AppsLockTimeoutError` immediately, before any
thread is spawned) and exited in the worker thread once the pipeline
finishes. This is safe for both backends: a ``flock`` is scoped to the open
file descriptor, not the thread that called ``flock()``, and
:class:`threading.Lock` (the fake's stand-in) explicitly allows release from
a different thread than acquired it. Held this way, the lock both serializes
app jobs and doubles as the mutual-exclusion signal a Portal self-update
probes (``api/update.py``).

**Progress persistence.** ``current_job``/``current_job_app`` are written to
``apps.json`` before the worker thread starts, and again on every
``on_step`` transition and at completion -- so a crash at any point leaves
exactly what :func:`~palmimo_portal.core.apps.finalize_apps_state` expects
to find and resolve into ``failed(interrupted)`` at the next startup.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import replace

from palmimo_portal.core import apps as apps_core
from palmimo_portal.core.apps_assets import (
    DisplayAssetConversionError,
    DisplayAssetsRequireV2Error,
    DisplayCapacityError,
)
from palmimo_portal.core.apps_jobs import (
    AppsJobContext,
    PreparedInstall,
    SyncUnitContainmentError,
    _purge_uv_cache,
    commit_install,
    delete_from_ledger,
    purge_app_files,
    purge_path,
    update_git,
)
from palmimo_portal.core.apps_start import RUNNING_ACTIVE_STATES, AppRunningError, derive_run_status
from palmimo_portal.core.legacy_official import is_retired_official
from palmimo_portal.core.manifest import ManifestSchemaUnsupportedError, ManifestValidationError
from palmimo_portal.core.public_catalog import (
    PublicAppChangedError,
    PublicAppInstalledError,
    PublicAppUnavailableError,
    effective_public_source,
    installed_public_app,
    is_public_source,
    public_update_source,
)
from palmimo_portal.core.secrets import mask_authorization_lines
from palmimo_portal.ports import (
    AdapterUnavailableError,
    AppExistsError,
    AppJob,
    AppNotFoundError,
    AppRecord,
    AppsLockTimeoutError,
    AppsState,
    AppUnitPort,
    DisplayBusyError,
    GitCommandError,
    PolkitDeniedError,
    StateStore,
)


logger = logging.getLogger("palmimo_portal")

# A generator-backed lock context would release its file descriptor when collected.
_UNCONTAINED_LOCKS: list[contextlib.AbstractContextManager[None]] = []


def retain_apps_lock_until_exit(lock_cm: contextlib.AbstractContextManager[None]) -> None:
    """Keep an entered ``apps.lock`` held for the rest of this process's life."""
    _UNCONTAINED_LOCKS.append(lock_cm)


_ADAPTER_ERROR_CODE = "sync_unit_uncontained"


def _job_error_code(error: Exception) -> str | None:
    if isinstance(error, ManifestSchemaUnsupportedError):
        return error.code
    if isinstance(error, (DisplayAssetConversionError, DisplayAssetsRequireV2Error, DisplayCapacityError)):
        return error.code
    if isinstance(error, DisplayBusyError):
        return "display_busy"
    if isinstance(error, ManifestValidationError):
        return "manifest_invalid"
    if isinstance(error, PublicAppUnavailableError):
        return "public_app_unavailable"
    if isinstance(error, GitCommandError):
        return error.reason
    if isinstance(error, SyncUnitContainmentError):
        return _ADAPTER_ERROR_CODE
    return None


def _merge_job_record(current: AppRecord | None, job_record: AppRecord) -> AppRecord:
    """Merge only the fields an install/update job owns onto ``current``, the freshly re-read record.

    ``None`` for ``current`` (a fresh install, nothing to merge onto) returns ``job_record`` as-is.
    Otherwise the job owns ``source`` (the ref/commit/manifest-file it just fetched),
    ``installed_at``, and ``last_job`` -- everything else, notably ``autostart`` and any ``params``
    edit, must come from ``current`` rather than the stale snapshot the job started with. A param
    the job's new manifest no longer declares (``job_record.last_job.dropped_params``) is dropped
    from ``current.params`` the same way the job itself would have dropped it.
    """
    if current is None:
        return job_record
    dropped_params = job_record.last_job.dropped_params if job_record.last_job is not None else ()
    params = {key: value for key, value in current.params.items() if key not in dropped_params}
    return replace(
        current,
        source=job_record.source,
        installed_at=job_record.installed_at,
        params=params,
        last_job=job_record.last_job,
        broken_reason=job_record.broken_reason,
        manifest=job_record.manifest,
        requires_python=job_record.requires_python,
        display_firmware=job_record.display_firmware,
        display_assets_digest=job_record.display_assets_digest,
    )


class AppsJobRunner:
    def __init__(
        self, state_store: StateStore, ctx: AppsJobContext, app_unit: AppUnitPort, *, run_in_thread: bool = True
    ) -> None:
        self._state = state_store
        self._ctx = ctx
        self._app_unit = app_unit
        self._run_in_thread = run_in_thread

    def _acquire_lock(self) -> contextlib.AbstractContextManager[None]:
        lock_cm = self._state.lock_apps()
        lock_cm.__enter__()
        try:
            self._ctx.start_jobs.recover_locked(self._state, self._ctx.now)
        except BaseException:
            lock_cm.__exit__(None, None, None)
            raise
        return lock_cm

    def _spawn(self, run: Callable[[], None], lock_cm: contextlib.AbstractContextManager[None]) -> None:
        if not self._run_in_thread:
            run()
            return
        try:
            threading.Thread(target=run, daemon=True, name="palmimo-portal-apps-job").start()
        except BaseException:
            # `Thread.start()` can fail (e.g. `RuntimeError: can't start new thread`) before
            # `run()` ever gets a chance to release `apps.lock` itself -- caught as
            # `BaseException` so even a `SystemExit`/`KeyboardInterrupt` here still frees it.
            lock_cm.__exit__(None, None, None)
            raise

    def start_install(self, prepared: PreparedInstall, *, requested_name: str | None = None) -> AppJob:
        """Start the slow half of an install (:func:`~palmimo_portal.core.apps_jobs.commit_install`).

        Raises:
            AppsLockTimeoutError: another app job is already in flight.
            AppExistsError: ``prepared.manifest.name`` is already installed
                (checked against a fresh read, immediately, before any
                thread is spawned).
        """
        lock_cm = self._acquire_lock()
        started = time.time()
        namespace = apps_core.app_namespace(prepared.source.type, prepared.source.url)
        name = ""
        job: AppJob | None = None
        try:
            active = self._app_unit.list_active_app_units()
            if active:
                raise AppRunningError(active[0])

            def begin(state: AppsState) -> AppsState:
                nonlocal name, job, prepared
                if prepared.public_app is not None:
                    existing = installed_public_app(
                        state, self._ctx.public_catalog_cache, prepared.public_app.public.app_id
                    )
                    if existing is not None:
                        raise PublicAppInstalledError(existing)
                    name = apps_core.app_id_from_public_catalog(prepared.public_app, state)
                else:
                    desired_name = requested_name or apps_core.suggest_app_name(
                        namespace, prepared.manifest.name, state
                    )
                    name = f"{namespace}.{desired_name}"
                prepared = replace(prepared, app_id=name)
                if name in state.apps:
                    raise AppExistsError(name)
                job = AppJob(
                    prepared.job_id, "install", "running", "fetch", None, started, None, prepared.manifest.name
                )
                return replace(state, current_job=job, current_job_app=name)

            self._state.update_apps_state(begin)
        except BaseException:
            lock_cm.__exit__(None, None, None)
            raise

        assert job is not None
        logger.info("apps: install started job_id=%s name=%s source=%s", prepared.job_id, name, prepared.source.type)
        result: dict[str, AppJob] = {}
        last_step = "fetch"

        def on_step(step: str) -> None:
            nonlocal last_step
            last_step = step
            logger.info("apps: job step job_id=%s name=%s step=%s", prepared.job_id, name, step)
            self._advance(name, step)

        def run() -> None:
            keep_lock = False
            try:
                latest = self._state.read_apps_state()
                try:
                    _new_state, record = commit_install(
                        self._ctx,
                        latest,
                        prepared,
                        started,
                        on_step,
                        on_registered=lambda registered: self._write_own_record(name, registered),
                    )
                    self._finish_registration(name, record)
                    finished = record.last_job or job
                    result["job"] = finished
                    logger.info(
                        "apps: install finished job_id=%s name=%s lock_generated=%s duration_s=%.3f",
                        prepared.job_id,
                        name,
                        finished.lock_generated,
                        (finished.finished_at or time.time()) - started,
                    )
                except Exception as error:
                    logger.warning(
                        "apps: job failed job_id=%s step=%s stderr_tail=%s",
                        prepared.job_id,
                        last_step,
                        mask_authorization_lines(str(error)),
                    )
                    if isinstance(error, SyncUnitContainmentError):
                        keep_lock = True
                        retain_apps_lock_until_exit(lock_cm)
                    else:
                        _purge_uv_cache(self._ctx, name)
                    failed = self._fail_current_job(error, finished_at=time.time(), attach_to=name)
                    result["job"] = failed
            finally:
                if not keep_lock:
                    self._safe_cleanup(prepared)
                    lock_cm.__exit__(None, None, None)

        self._spawn(run, lock_cm)
        return result.get("job", job)

    def preflight_update(self, name: str) -> None:
        with self._state.lock_apps():
            state = self._ctx.start_jobs.recover_locked(self._state, self._ctx.now)
            if state.current_job is not None:
                raise AppsLockTimeoutError("an app job is already in progress")
            active = self._app_unit.list_active_app_units()
            if active:
                raise AppRunningError(active[0])
            if name not in state.apps:
                raise AppNotFoundError(name)

    def start_update(self, name: str, *, prepared: PreparedInstall | None = None) -> AppJob:
        """Start updating a git-sourced app.

        Raises:
            AppsLockTimeoutError: another app job is already in flight.
            AppNotFoundError: no app named ``name`` is installed.
        """
        lock_cm = self._acquire_lock()
        job_id = prepared.job_id if prepared is not None else apps_core.new_job_id()
        started = time.time()
        try:
            active = self._app_unit.list_active_app_units()
            if active:
                raise AppRunningError(active[0])
            job = AppJob(
                id=job_id,
                kind="update",
                state="running",
                step="fetch",
                error=None,
                started_at=started,
                finished_at=None,
                display_name=None,
            )

            def begin(state: AppsState) -> AppsState:
                nonlocal job
                record = state.apps.get(name)
                if record is None:
                    raise AppNotFoundError(name)
                if (
                    prepared is not None
                    and prepared.source.public_app_id
                    != effective_public_source(self._ctx.public_catalog_cache, record).public_app_id
                ):
                    raise PublicAppChangedError("public_app_changed")
                if is_retired_official(record):
                    if record.broken_reason is None:
                        status = derive_run_status(self._app_unit.status(name))
                        if status.status != "needs_repair":
                            raise PublicAppUnavailableError("public_app_unavailable")
                    if record.source.commit is None:
                        raise PublicAppUnavailableError("public_app_unavailable")
                elif is_public_source(record):
                    target = public_update_source(self._ctx.public_catalog_cache, record)
                    if prepared is None or prepared.public_app is None or prepared.source != target:
                        raise PublicAppChangedError("public_app_changed")
                job = replace(job, display_name=record.name)
                return replace(state, current_job=job, current_job_app=name)

            self._state.update_apps_state(begin)
        except BaseException:
            lock_cm.__exit__(None, None, None)
            raise

        result: dict[str, AppJob] = {}
        last_step = "fetch"

        def on_step(step: str) -> None:
            nonlocal last_step
            last_step = step
            logger.info("apps: job step job_id=%s name=%s step=%s", job_id, name, step)
            self._advance(name, step)

        def run() -> None:
            keep_lock = False
            try:
                latest = self._state.read_apps_state()
                try:
                    _new_state, record = update_git(
                        self._ctx,
                        latest,
                        name,
                        job_id=job_id,
                        started=started,
                        on_step=on_step,
                        prepared=prepared,
                        on_registered=lambda updated: self._write_own_record(
                            name, updated, clear_credential_for_host_owner=not is_public_source(updated)
                        ),
                    )
                    self._finish_registration(name, record)
                    result["job"] = record.last_job or job
                except Exception as error:
                    logger.warning(
                        "apps: job failed job_id=%s step=%s stderr_tail=%s",
                        job_id,
                        last_step,
                        mask_authorization_lines(str(error)),
                    )
                    if isinstance(error, SyncUnitContainmentError):
                        keep_lock = True
                        retain_apps_lock_until_exit(lock_cm)
                    result["job"] = self._fail_current_job(error, finished_at=time.time(), attach_to=name)
            finally:
                if not keep_lock:
                    lock_cm.__exit__(None, None, None)

        self._spawn(run, lock_cm)
        return result.get("job", job)

    def start_delete(self, name: str) -> AppJob:
        """Start deleting an app: drop it from the ledger, then remove its files (design doc 3.4 order).

        Raises:
            AppsLockTimeoutError: another app job is already in flight.
            AppNotFoundError: no app named ``name`` is installed.
        """
        lock_cm = self._acquire_lock()
        job_id = apps_core.new_job_id()
        started = time.time()
        try:
            if self._app_unit.status(name).active_state in RUNNING_ACTIVE_STATES:
                raise AppRunningError(name)
            job = AppJob(
                id=job_id,
                kind="delete",
                state="running",
                step="unregister",
                error=None,
                started_at=started,
                finished_at=None,
            )

            def begin(state: AppsState) -> AppsState:
                if name not in state.apps:
                    raise AppNotFoundError(name)
                return replace(state, current_job=job, current_job_app=name)

            self._state.update_apps_state(begin)
        except BaseException:
            lock_cm.__exit__(None, None, None)
            raise

        result: dict[str, AppJob] = {}

        def run() -> None:
            original_record = None
            files_detached = False
            cleanup_error = None
            try:

                def unregister(current: AppsState) -> AppsState:
                    nonlocal original_record
                    new_state, original_record = delete_from_ledger(current, name)
                    return replace(new_state, current_job=replace(job, step="cleanup"), current_job_app=name)

                self._state.update_apps_state(unregister)
                leftovers = purge_app_files(
                    self._ctx, name, on_step=lambda step: self._advance(name, step), record=original_record
                )
                files_detached = True
                if leftovers:
                    cleanup_error = "could not remove " + ", ".join(leftovers)
                done = replace(
                    job,
                    state="done",
                    step="cleanup",
                    finished_at=time.time(),
                    error=cleanup_error,
                )
                self._state.update_apps_state(
                    lambda final: AppsState(
                        apps={app_name: record for app_name, record in final.apps.items() if app_name != name},
                        current_job=None,
                        current_job_app=None,
                        last_orphan_job=done,
                        last_orphan_job_app=name,
                    )
                )
                if self._ctx.display_reconcile is not None:
                    self._ctx.display_reconcile.retry_capacity_failures()
                result["job"] = done
            except Exception as error:
                logger.warning(
                    "apps: job failed job_id=%s step=cleanup stderr_tail=%s",
                    job_id,
                    mask_authorization_lines(str(error)),
                )
                failed = replace(
                    job,
                    state="failed",
                    error=f"{error}. {cleanup_error}" if cleanup_error else str(error),
                    error_code=_job_error_code(error),
                    finished_at=time.time(),
                )

                def fail_delete(final: AppsState) -> AppsState:
                    final_apps = dict(final.apps)
                    if original_record is not None and not files_detached:
                        final_apps[name] = replace(original_record, last_job=failed)
                        return AppsState(apps=final_apps, current_job=None, current_job_app=None)
                    return AppsState(
                        apps=final_apps,
                        current_job=None,
                        current_job_app=None,
                        last_orphan_job=failed,
                        last_orphan_job_app=name,
                    )

                self._state.update_apps_state(fail_delete)
                result["job"] = failed
            finally:
                lock_cm.__exit__(None, None, None)

        self._spawn(run, lock_cm)
        return result.get("job", job)

    def _finish_registration(self, name: str, record: AppRecord) -> None:
        """Keep job polling in progress until the unit's failure state has been handled."""
        try:
            self._app_unit.reset_failed(name)
        except (AdapterUnavailableError, PolkitDeniedError) as error:
            logger.warning("apps: could not reset failed unit name=%s: %s", name, error)

        def finish(final: AppsState) -> AppsState:
            registered = replace(final.apps[name], last_job=record.last_job)
            return AppsState(apps={**final.apps, name: registered})

        try:
            self._state.update_apps_state(finish)
        except OSError as error:
            raise OSError(f"The app is installed, but job completion could not be recorded. {error}") from error

    def _write_own_record(self, name: str, record: AppRecord, *, clear_credential_for_host_owner: bool = False) -> None:
        """Merge ``record`` into a freshly re-read ledger, rather than writing back the
        possibly-stale ``apps`` dict a job read before its unbounded step ran -- see the
        module docstring's lock-handoff note: a concurrent write to another app's record
        (e.g. ``PUT .../autostart``) landing while this job's ``uv sync`` was in flight
        must not be lost when this job completes. This includes a concurrent write to
        *this same app's* record: only the fields the job itself is authoritative for
        (``source``, ``installed_at``, ``last_job`` -- see :func:`_merge_job_record`) are
        taken from ``record``; everything else (``autostart``, ``params`` the job did not
        itself drop) is taken from the freshly re-read entry, not this job's stale start-of-run
        snapshot.

        ``clear_credential_for_host_owner`` (set for a successful ``update``, design doc
        3.6) also un-marks ``credential_rejected`` on every other app sharing this app's
        git host/owner -- a completed clone/fetch proves the credential works again.
        """

        def write(final: AppsState) -> AppsState:
            merged = _merge_job_record(final.apps.get(name), record)
            apps = {**final.apps, name: merged}
            if clear_credential_for_host_owner and merged.source.url is not None:
                host_owner = apps_core.host_owner_from_url(merged.source.url)
                if host_owner is not None:
                    apps = apps_core.clear_credential_rejected(replace(final, apps=apps), host_owner).apps
            return replace(final, apps=apps)

        self._state.update_apps_state(write)

    def _advance(self, name: str, step: str) -> None:
        def advance(current: AppsState) -> AppsState:
            if current.current_job is not None and current.current_job_app == name:
                return replace(current, current_job=replace(current.current_job, step=step))
            return current

        self._state.update_apps_state(advance)

    def _fail_current_job(self, error: Exception, *, finished_at: float, attach_to: str | None = None) -> AppJob:
        """Persist ``current_job`` as failed, attached to ``attach_to``'s record when it has one.

        A fresh install's name is never in ``apps`` yet, so ``attach_to`` names an app with
        no record to write ``last_job`` onto -- the failure is kept as ``last_orphan_job``
        instead (see :class:`~palmimo_portal.ports.AppsState`), or the caller's ``GET
        /apps/jobs/{id}`` for this job would 404 the moment this write lands.
        """
        failed: AppJob | None = None

        def fail(current: AppsState) -> AppsState:
            nonlocal failed
            assert current.current_job is not None
            error_code = _job_error_code(error)
            failed = replace(
                current.current_job, state="failed", error=str(error), error_code=error_code, finished_at=finished_at
            )
            apps = dict(current.apps)
            if attach_to is not None and attach_to in apps:
                apps[attach_to] = replace(apps[attach_to], last_job=failed)
                return AppsState(apps=apps, current_job=None, current_job_app=None)
            return AppsState(
                apps=apps, current_job=None, current_job_app=None, last_orphan_job=failed, last_orphan_job_app=attach_to
            )

        self._state.update_apps_state(fail)
        assert failed is not None
        return failed

    def _safe_cleanup(self, prepared: PreparedInstall) -> None:
        purge_path(self._ctx, prepared.staging_container)
