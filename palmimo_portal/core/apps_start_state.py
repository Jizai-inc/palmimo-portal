from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import replace

from palmimo_portal.ports import AppJob, AppsState, StateStore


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


class StartJobState:
    def __init__(self) -> None:
        self._active: tuple[str, threading.Event] | None = None
        self._terminal: AppJob | None = None
        self._interrupted: dict[str, AppJob] = {}
        self._terminal_lock = threading.Lock()

    def begin(self, job: AppJob) -> threading.Event:
        alive = threading.Event()
        alive.set()
        self._active = (job.id, alive)
        return alive

    def is_alive(self) -> bool:
        active = self._active
        return active is not None and active[1].is_set()

    def finish(self, store: StateStore, terminal: AppJob) -> None:
        with self._terminal_lock:
            self._terminal = terminal
        store.update_apps_state(lambda state: _finish_start_job(state, terminal))

    def with_finished_job(self, state: AppsState, now: Callable[[], float], *, apps_locked: bool = False) -> AppsState:
        job = state.current_job
        if job is None or job.kind != "start" or job.state != "running":
            return state
        active = self._active
        if not apps_locked and active is not None and active[0] == job.id and active[1].is_set():
            return state
        with self._terminal_lock:
            terminal = self._terminal
            if terminal is None or terminal.id != job.id:
                terminal = self._interrupted.get(job.id)
                if terminal is None:
                    terminal = replace(
                        job, state="failed", error="interrupted", error_code="interrupted", finished_at=now()
                    )
                    self._interrupted[job.id] = terminal
        return _finish_start_job(state, terminal)

    def recover_locked(self, store: StateStore, now: Callable[[], float]) -> AppsState:
        """The caller holds apps.lock, so a completed worker may still be clearing its event."""
        state = store.read_apps_state()
        if self.with_finished_job(state, now, apps_locked=True) is state:
            return state
        return store.update_apps_state(lambda current: self.with_finished_job(current, now, apps_locked=True))
