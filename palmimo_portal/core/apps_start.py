"""App starts hold apps.lock before run.lock; prechecks precede release and display maintenance."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, cast

from palmimo_portal.core.app_data import app_data_supported
from palmimo_portal.core.apps_jobs import AppsJobContext, read_manifest_for_app
from palmimo_portal.core.apps_layout import LayoutPaths, resolve_layout
from palmimo_portal.core.display_firmware_activity import DisplayFirmwareActivity
from palmimo_portal.core.display_reconcile import FailureKind
from palmimo_portal.core.display_sync import DisplaySyncService
from palmimo_portal.core.manifest import (
    Manifest,
    ManifestValidationError,
    resolve_command,
    resolve_url,
    validate_param_values,
)
from palmimo_portal.ports import (
    AppNotFoundError,
    AppRecord,
    AppsLockTimeoutError,
    AppsState,
    AppUnitPort,
    DisplayBusyError,
    DisplayFirmwareNeed,
    InvalidManifestSourceError,
    RunDirPort,
    RunLockTimeoutError,
    StartOrigin,
    StateStore,
    UnitStatus,
)


logger = logging.getLogger("palmimo_portal")

APP_UNIT_TEMPLATE = "palmimo-app@{name}.service"

#: design doc 2.4 -- one declared `[devices]` entry expands to these `DeviceAllow` class specs.
DEVICE_ALLOW_SPECS: dict[str, tuple[str, ...]] = {
    "camera": ("char-video4linux", "char-media", "char-dma_heap"),
    "audio": ("char-alsa",),
    "motor_display": ("char-ttyACM",),
}

#: `UnitStatus.active_state` values meaning "occupying the one-app-at-a-time slot" (design doc 3.5 step 1).
#: Also what `api/app.py`'s autostart uses to detect a unit already running on a live cgroup --
#: resetting `DeviceAllow` on one (`set_device_allow` always clears first) would revoke device
#: access out from under an already-running process.
RUNNING_ACTIVE_STATES = frozenset({"active", "activating", "deactivating"})
RUN_LOCK_WAIT_SECONDS = 0.1


def app_unit_name(name: str) -> str:
    return APP_UNIT_TEMPLATE.format(name=name)


class AppStartError(Exception):
    """Base for every ``start_app``/``stop_app`` failure. ``code`` is the i18n key ``api/apps.py`` returns."""

    def __init__(self, code: str, **params: Any) -> None:
        self.code = code
        self.params = params
        super().__init__(code)


class AppBusyError(AppStartError):
    def __init__(self) -> None:
        super().__init__("app_busy")


class DisplayBusyStartError(AppStartError):
    def __init__(self, reason: str | None = None) -> None:
        super().__init__("display_busy", reason=reason)


class DisplayFirmwareStartError(AppStartError):
    def __init__(self, result: str, reason: str | None = None) -> None:
        super().__init__("display_firmware_failed", result=result, reason=reason)


class DisplayFirmwareSwitchUnconfirmedError(AppStartError):
    def __init__(self) -> None:
        super().__init__("display_firmware_switch_unconfirmed")


class DisplaySyncStartError(AppStartError):
    def __init__(self, reason: str | None = None) -> None:
        super().__init__("display_sync_failed", reason=reason)


class DisplayAssetsPendingError(AppStartError):
    def __init__(self) -> None:
        super().__init__("display_assets_pending")


class DisplayAssetsUnavailableError(AppStartError):
    def __init__(self, record: AppRecord, kind: FailureKind | None, reason: str | None) -> None:
        super().__init__("display_assets_unavailable", kind=kind, reason=reason, source_type=record.source.type)


class DisplayRecoveryPendingError(AppStartError):
    def __init__(self) -> None:
        super().__init__("display_recovery_pending")


class AppJobInProgressStartError(AppStartError):
    """Another app lifecycle job owns the app ledger."""

    def __init__(self) -> None:
        super().__init__("app_job_in_progress")


class AppRunningError(AppStartError):
    def __init__(self, running: str) -> None:
        super().__init__("app_running", running=running)
        self.running = running


class ManifestInvalidError(AppStartError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("manifest_invalid", errors=errors)


class EnvUnboundError(AppStartError):
    def __init__(self, names: list[str]) -> None:
        super().__init__("env_unbound", names=names)
        self.names = names


class ParamsMissingError(AppStartError):
    def __init__(self, names: list[str]) -> None:
        super().__init__("params_missing", names=names)
        self.names = names


class ParamsInvalidError(AppStartError):
    def __init__(self, names: list[str]) -> None:
        super().__init__("params_invalid", names=names)
        self.names = names


class VenvMissingError(AppStartError):
    def __init__(self) -> None:
        super().__init__("venv_missing")


class PlatformNotReadyError(AppStartError):
    def __init__(self) -> None:
        super().__init__("platform_not_ready")


class AppDataUnavailableError(AppStartError):
    def __init__(self) -> None:
        super().__init__("app_data_unavailable")


@dataclass(frozen=True)
class StartDeps:
    """Every port :func:`start_app`/:func:`stop_app` need, gathered in one place."""

    state: StateStore
    apps_job_ctx: AppsJobContext
    app_unit: AppUnitPort
    run_dir: RunDirPort
    #: Injected readiness gate (design doc 3.6's "new Portal on an old image" case) -- always
    #: True except where a platform-bundle feature wires a real check in.
    platform_ready: Callable[[], bool] = lambda: True
    now: Callable[[], float] = time.time
    before_start: Callable[[list[str]], None] = lambda devices: None
    wifi_setup_active: Callable[[], bool] = lambda: False
    display_sync: DisplaySyncService | None = None
    trigger_display_sync: Callable[[], None] = lambda: None
    on_display_ensure: Callable[[], None] = lambda: None
    firmware_activity: DisplayFirmwareActivity = field(default_factory=DisplayFirmwareActivity)


def _layout_for(ctx: AppsJobContext, record: AppRecord) -> LayoutPaths:
    return resolve_layout(ctx.app_dir(record.id), record.source.subdir)


def _other_active_app(deps: StartDeps, name: str, apps_state: AppsState) -> str | None:
    for other_name in apps_state.apps:
        if other_name == name:
            continue
        status = deps.app_unit.status(other_name)
        if status.active_state in RUNNING_ACTIVE_STATES:
            return other_name
    return None


def start_app(
    deps: StartDeps,
    name: str,
    *,
    host: str,
    origin: StartOrigin = "api",
    confirm_display_firmware_switch: bool = False,
) -> None:
    """Start under apps.lock then run.lock; precheck refusals leave state unchanged."""
    # Every path that takes both locks acquires apps.lock before run.lock. Holding both through
    # systemd start makes a job unable to begin after the prechecks but before the unit starts.
    apps_lock_cm = deps.state.lock_apps()
    try:
        apps_lock_cm.__enter__()
    except AppsLockTimeoutError:
        raise AppJobInProgressStartError() from None
    lock_cm = deps.state.lock_run(timeout_s=RUN_LOCK_WAIT_SECONDS)
    try:
        lock_cm.__enter__()
    except RunLockTimeoutError:
        apps_lock_cm.__exit__(None, None, None)
        raise AppBusyError() from None
    try:
        _start_app_locked(
            deps, name, host=host, origin=origin, confirm_display_firmware_switch=confirm_display_firmware_switch
        )
    finally:
        lock_cm.__exit__(None, None, None)
        apps_lock_cm.__exit__(None, None, None)


@dataclass(frozen=True)
class _StartPlan:
    """Everything :func:`_start_app_locked` needs once every precheck (steps 1-5) has passed."""

    record: AppRecord
    manifest: Manifest
    bindings: dict[str, str]
    env: dict[str, str]
    argv: list[str]
    layout: LayoutPaths
    devices: list[str]
    need: DisplayFirmwareNeed = "none"
    display_stage: bool = False
    assets_json: str | None = None


def _run_prechecks(
    deps: StartDeps,
    name: str,
    apps_state: AppsState,
    *,
    host: str,
    origin: StartOrigin = "api",
    confirm_display_firmware_switch: bool,
) -> _StartPlan:
    """Run design doc 3.5 steps 1-5, raising the same subclass :func:`start_app` would. Never writes anything."""
    if name not in apps_state.apps:
        raise AppNotFoundError(name)

    if apps_state.current_job_app is not None:
        raise AppJobInProgressStartError()

    running = _other_active_app(deps, name, apps_state)
    if running is not None:
        raise AppRunningError(running)

    if not deps.platform_ready():
        raise PlatformNotReadyError()

    record = apps_state.apps[name]
    try:
        manifest = read_manifest_for_app(deps.apps_job_ctx, record)
    except InvalidManifestSourceError as error:
        raise ManifestInvalidError([str(error)]) from error
    except ManifestValidationError as error:
        raise ManifestInvalidError(error.errors) from error

    secrets = deps.apps_job_ctx.secrets
    bindings = secrets.read_bindings(name)

    def _bound_value(request_name: str) -> str | None:
        store_name = bindings.get(request_name)
        return secrets.get_secret_value(store_name) if store_name is not None else None

    unbound = missing_env(manifest, bindings, lambda store_name: secrets.get_secret_value(store_name) is not None)
    if unbound:
        raise EnvUnboundError(unbound)

    missing_params = sorted(
        param_name
        for param_name, spec in manifest.params.items()
        if not spec.has_default and param_name not in record.params
    )
    if missing_params:
        raise ParamsMissingError(missing_params)

    invalid_params = []
    for param_name, value in record.params.items():
        try:
            validate_param_values(manifest, {param_name: value})
        except ManifestValidationError:
            invalid_params.append(param_name)
    if invalid_params:
        raise ParamsInvalidError(sorted(invalid_params))

    try:
        layout = _layout_for(deps.apps_job_ctx, record)
    except InvalidManifestSourceError as error:
        raise ManifestInvalidError([str(error)]) from error
    if not layout.venv_python.exists():
        raise VenvMissingError()

    argv = resolve_command(manifest, record.params, host=host, app_dir=str(layout.cwd))
    env: dict[str, str] = {}
    for request_name in manifest.env:
        value = _bound_value(request_name)
        if value is not None:
            env[request_name] = value
    env["PALMIMO_SERVICE_NAME"] = record.id

    ctx = deps.apps_job_ctx
    environment = ctx.app_environment
    venv = ctx.app_dir(record.id) / (record.source.subdir or "") / ".venv"
    need = environment.read_display_firmware_need(venv, root=ctx.apps_dir) if environment else "none"
    display_stage = manages_display_firmware(need, manifest)
    if display_stage and origin == "api" and not confirm_display_firmware_switch:
        platform = deps.apps_job_ctx.platform
        selection = platform.read_display_firmware_selection() if platform is not None else None
        if selection is None or str(selection.protocol) != need:
            raise DisplayFirmwareSwitchUnconfirmedError()
    reconciler = deps.apps_job_ctx.display_reconcile
    if display_stage and manifest.assets:
        assets = reconciler.state_of(record.id) if reconciler is not None else None
        if assets is None or assets.state != "verified":
            if origin == "restore":
                logger.warning(
                    "app restore proceeding with %s display assets app=%s",
                    assets.state if assets is not None else "pending",
                    record.id,
                )
            elif assets is None or assets.state == "pending":
                raise DisplayAssetsPendingError()
            else:
                raise DisplayAssetsUnavailableError(record, assets.kind, assets.reason)

    devices = sorted(manifest.devices)
    return _StartPlan(
        record=record,
        manifest=manifest,
        bindings=bindings,
        env=env,
        argv=argv,
        layout=layout,
        devices=devices,
        need=need,
        display_stage=display_stage,
    )


def _prepare_app_data(ctx: AppsJobContext, name: str, *, repair: bool) -> None:
    if app_data_supported(ctx):
        try:
            ctx.app_data_port.prepare(ctx.app_data_dir / name, repair=repair)
        except OSError as error:
            if repair:
                logger.warning("apps: app data unavailable name=%s: %s", name, error)
            raise AppDataUnavailableError() from error


@dataclass(frozen=True)
class PrecheckResult:
    """The read-only outcome of start prechecks for app diagnostics."""

    ok: bool
    code: str | None = None
    names: list[str] | None = None
    running: str | None = None
    kind: str | None = None
    reason: str | None = None


def precheck_report(deps: StartDeps, name: str, *, host: str, apps_state: AppsState | None = None) -> PrecheckResult:
    """Run every design doc 3.5 precheck (steps 1-5) for ``name`` and report the result, changing nothing.

    Unlike :func:`start_app`, does not take ``run.lock`` -- this is a
    read-only diagnostic snapshot, not a request to actually start the app,
    so it does not need to serialize against a concurrent start/stop.
    """
    try:
        _run_prechecks(
            deps,
            name,
            apps_state if apps_state is not None else deps.state.read_apps_state(),
            host=host,
            confirm_display_firmware_switch=True,
        )
        _prepare_app_data(deps.apps_job_ctx, name, repair=False)
    except AppNotFoundError:
        return PrecheckResult(ok=False, code="app_not_found")
    except AppStartError as error:
        return PrecheckResult(
            ok=False,
            code=error.code,
            names=cast(list[str] | None, error.params.get("names")),
            running=cast(str | None, error.params.get("running")),
            kind=cast(str | None, error.params.get("kind")),
            reason=cast(str | None, error.params.get("reason")),
        )
    return PrecheckResult(ok=True)


def manages_display_firmware(need: DisplayFirmwareNeed | None, manifest: Manifest | None) -> bool:
    return need in {"1", "2"} and manifest is not None and "motor_display" in manifest.devices


def _plan_start(
    deps: StartDeps,
    name: str,
    apps_state: AppsState,
    *,
    host: str,
    origin: StartOrigin,
    confirm_display_firmware_switch: bool,
) -> _StartPlan:
    try:
        plan = _run_prechecks(
            deps,
            name,
            apps_state,
            host=host,
            origin=origin,
            confirm_display_firmware_switch=confirm_display_firmware_switch,
        )
    except DisplayAssetsPendingError:
        reconciler = deps.apps_job_ctx.display_reconcile
        if reconciler is not None:
            reconciler.request({name}, coalesce=True)
        raise
    assets = []
    for asset_name, asset in plan.manifest.assets.items():
        translations = {}
        for locale, messages in plan.manifest.translations.items():
            fields = {
                "description": f"assets.{asset_name}",
                **{f"params.{sid}": f"assets.{asset_name}.params.{sid}" for sid in asset.params},
            }
            translated = {key: messages[source] for key, source in fields.items() if source in messages}
            if translated:
                translations[locale] = translated
        assets.append(
            {
                "id": f"{name}/{asset_name}",
                "description": asset.description,
                "tags": list(asset.tags),
                "params": {sid: {"description": description} for sid, description in asset.params.items()},
                "translations": translations,
            }
        )
    return replace(
        plan,
        assets_json=json.dumps({"schema": 1, "assets": assets}) if assets else None,
    )


def _no_step(step: str) -> None:
    pass


def _release_start(deps: StartDeps, plan: _StartPlan, origin: StartOrigin) -> None:
    if origin == "api":
        deps.before_start(plan.devices)


def _start_app_locked(
    deps: StartDeps,
    name: str,
    *,
    host: str,
    on_step: Callable[[str], None] = _no_step,
    origin: StartOrigin = "api",
    confirm_display_firmware_switch: bool = False,
) -> str | None:
    on_step("precheck")
    try:
        state = deps.apps_job_ctx.start_jobs.recover_locked(deps.state, deps.now)
    except OSError as error:
        raise AppJobInProgressStartError() from error
    plan = _plan_start(
        deps,
        name,
        state,
        host=host,
        origin=origin,
        confirm_display_firmware_switch=confirm_display_firmware_switch,
    )
    _prepare_app_data(deps.apps_job_ctx, name, repair=True)
    on_step("release")
    _release_start(deps, plan, origin)
    return _continue_start_locked(deps, plan, on_step=on_step, origin=origin)


def _display_firmware(deps: StartDeps, plan: _StartPlan) -> tuple[bool, str | None]:
    platform = deps.apps_job_ctx.platform
    try:
        if platform is None:
            raise RuntimeError("display platform is unavailable")
        platform.desire_display_firmware(1 if plan.need == "1" else 2, "app-start")
        deps.on_display_ensure()
        result = deps.firmware_activity.ensure(platform)
    except DisplayBusyError as error:
        raise DisplayBusyStartError(str(error)) from error
    except Exception as error:
        raise DisplayFirmwareStartError("failed", str(error)) from error
    if result.result == "busy":
        raise DisplayBusyStartError(result.reason)
    if result.result in {"absent", "undeclared"}:
        return True, result.result
    if result.result not in {"updated", "current"}:
        raise DisplayFirmwareStartError(result.result, result.reason)
    return False, None


def _sync_display_assets(deps: StartDeps, plan: _StartPlan) -> None:
    platform = deps.apps_job_ctx.platform
    try:
        if platform is None:
            raise RuntimeError("display platform is unavailable")
        sync = deps.display_sync or DisplaySyncService(deps.state, platform)
        result = sync.sync_locked(plan.record.id)
    except Exception as error:
        raise DisplaySyncStartError(str(error)) from error
    if result.result == "busy":
        raise DisplayBusyStartError(result.reason)
    elif result.result == "failed":
        raise DisplaySyncStartError(result.reason)


def _continue_start_locked(
    deps: StartDeps, plan: _StartPlan, *, on_step: Callable[[str], None] = _no_step, origin: StartOrigin
) -> str | None:
    name = plan.record.id
    if origin == "resume" and deps.app_unit.status(name).active_state in RUNNING_ACTIVE_STATES:
        on_step("launch")
        return None
    if plan.record.display_firmware != plan.need:
        try:
            deps.state.update_apps_state(
                lambda state: replace(
                    state, apps={**state.apps, name: replace(state.apps[name], display_firmware=plan.need)}
                )
            )
        except OSError:
            logger.warning("app display firmware record could not be written app=%s", name)
    warning = None
    skip_assets = False
    try:
        if plan.display_stage:
            on_step("firmware")
            skip_assets, warning = _display_firmware(deps, plan)
        if plan.display_stage and plan.need == "2" and not skip_assets:
            on_step("assets")
            _sync_display_assets(deps, plan)
    except (DisplayFirmwareStartError, DisplaySyncStartError) as error:
        if origin != "restore":
            raise
        warning = error.code
        logger.warning(
            "app restore display maintenance failed app=%s code=%s params=%s", name, error.code, error.params
        )
    on_step("launch")
    _prepare_app_data(deps.apps_job_ctx, name, repair=True)
    device_specs = [spec for device in plan.devices for spec in DEVICE_ALLOW_SPECS[device]]
    try:
        deps.run_dir.write(
            name,
            env=plan.env,
            argv=plan.argv,
            cwd=str(plan.layout.cwd),
            project=str(plan.layout.project),
            python=plan.record.requires_python,
            assets=plan.assets_json,
        )
        deps.app_unit.set_device_allow(name, device_specs)
        logger.info(
            "app start requested name=%s argv=%s params=%s bindings=%s devices=%s",
            name,
            plan.argv,
            plan.record.params,
            plan.bindings,
            plan.devices,
        )
        deps.app_unit.start(name)
    except BaseException:
        deps.run_dir.remove(name)
        raise
    return warning


def stop_app(deps: StartDeps, name: str, *, on_accepted: Callable[[], None] | None = None) -> None:
    """Stop ``name``'s unit and remove its run directory, under ``run.lock``.

    The acceptance callback runs under run.lock after StopUnit succeeds.

    The run directory is removed even if ``StopUnit`` itself raises (a
    polkit refusal, a D-Bus outage) -- it carries the app's secrets-bearing
    ``env`` file, so it must never outlive an attempt to stop the app that
    wrote it.

    Raises:
        AppNotFoundError: no app named ``name`` is installed.
        AppBusyError: another start/stop/autostart already holds ``run.lock``.
    """
    lock_cm = deps.state.lock_run(timeout_s=RUN_LOCK_WAIT_SECONDS)
    try:
        lock_cm.__enter__()
    except RunLockTimeoutError:
        raise AppBusyError() from None
    try:
        _stop_app_locked(deps, name, on_accepted=on_accepted)
    finally:
        lock_cm.__exit__(None, None, None)
    pending = deps.display_sync.pending() if deps.display_sync is not None else deps.state.read_display_sync()
    if pending is not None and pending.pending:
        deps.trigger_display_sync()


def _stop_app_locked(deps: StartDeps, name: str, *, on_accepted: Callable[[], None] | None = None) -> None:
    if name not in deps.state.read_apps_state().apps:
        raise AppNotFoundError(name)
    logger.info("app stop requested name=%s", name)
    started = deps.now()
    try:
        deps.app_unit.stop(name)
        if on_accepted is not None:
            on_accepted()
    finally:
        deps.run_dir.remove(name)
    status = deps.app_unit.status(name)
    logger.info(
        "app stopped name=%s result=%s exec_main_status=%s stop_duration_s=%.3f",
        name,
        status.result,
        status.exec_main_status,
        deps.now() - started,
    )


def reconcile_run_dirs(app_unit: AppUnitPort, run_dir: RunDirPort, state: AppsState) -> None:
    """Remove every ledgered app's run directory whose unit is not active/activating/deactivating.

    Called once at Portal startup, after ledger finalize: a run directory
    left by a process that died before its unit ever started (or after the
    unit already stopped) carries a secrets-bearing ``env`` file that must
    not linger past the process that would have cleaned it up.
    """
    for name in state.apps:
        if app_unit.status(name).active_state not in RUNNING_ACTIVE_STATES:
            run_dir.remove(name)


@dataclass(frozen=True)
class AppRunStatus:
    """The user-facing run status derived from :class:`UnitStatus` (design doc 3.5's status table)."""

    status: str
    exit_code: int | None = None
    reason: str | None = None


def derive_run_status(unit_status: UnitStatus) -> AppRunStatus:
    """Map systemd's `ActiveState`/`Result`/`ExecMainStatus` onto the design doc 3.5 status table."""
    if unit_status.active_state == "active":
        return AppRunStatus("running")
    if unit_status.active_state == "activating":
        return AppRunStatus("starting")
    if unit_status.active_state == "deactivating":
        return AppRunStatus("stopping")
    if unit_status.active_state == "failed":
        if unit_status.result == "exit-code":
            if unit_status.exec_main_status == 78:
                return AppRunStatus("needs_repair")
            return AppRunStatus("failed", exit_code=unit_status.exec_main_status)
        if unit_status.result == "resources":
            return AppRunStatus("failed", reason="env file")
        if unit_status.result in ("signal", "timeout", "start-limit-hit"):
            return AppRunStatus("failed", reason=unit_status.result)
        return AppRunStatus("failed", reason=unit_status.result)
    return AppRunStatus("stopped")


def missing_env(manifest: Manifest, bindings: dict[str, str], has_secret: Callable[[str], bool]) -> list[str]:
    """Required ``[env.*]`` names with no binding, or bound to a secret that no longer exists -- what start refuses as ``env_unbound``."""
    return sorted(
        name
        for name, spec in manifest.env.items()
        if spec.required and (bindings.get(name) is None or not has_secret(bindings[name]))
    )


def autostart_apps(apps_state: AppsState) -> list[str]:
    """Ids boot would start -- ``autostart`` on and not broken -- in boot order; see :func:`default_app` for more than one."""
    return sorted(name for name, record in apps_state.apps.items() if record.autostart and record.broken_reason is None)


def default_app(apps_state: AppsState) -> str | None:
    """The default app is the one app :func:`autostart_apps` returns -- several means the owner must choose.

    Stored as the existing per-app flag rather than a ledger field so an older
    Portal (after a rollback) still boots the same app.
    """
    candidates = autostart_apps(apps_state)
    return candidates[0] if len(candidates) == 1 else None


def with_default_app(apps_state: AppsState, app_id: str | None) -> AppsState:
    """Turn ``autostart`` on for ``app_id`` only (or off everywhere for ``None``)."""
    return replace(
        apps_state,
        apps={name: replace(record, autostart=name == app_id) for name, record in apps_state.apps.items()},
    )


@dataclass(frozen=True)
class RunningApp:
    id: str
    name: str
    state: str


def find_running_app(app_unit: AppUnitPort, apps_state: AppsState) -> RunningApp | None:
    """Return the ledgered app occupying the one-app-at-a-time slot, or ``None``; unledgered units are ignored."""
    for app_id in app_unit.list_active_app_units():
        record = apps_state.apps.get(app_id)
        if record is None:
            continue
        run_status = derive_run_status(app_unit.status(app_id))
        if run_status.status in ("running", "starting", "stopping"):
            return RunningApp(id=app_id, name=record.name, state=run_status.status)
    return None


def resolve_running_url(deps: StartDeps, record: AppRecord, *, host: str) -> str | None:
    """Return the app's resolved ``url``, if it declares one -- caller only calls this while ``running``."""
    try:
        manifest = read_manifest_for_app(deps.apps_job_ctx, record)
    except (InvalidManifestSourceError, ManifestValidationError):
        return None
    layout = _layout_for(deps.apps_job_ctx, record)
    try:
        return resolve_url(manifest, record.params, host=host, app_dir=str(layout.cwd))
    except ManifestValidationError:
        return None
