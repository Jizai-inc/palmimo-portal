"""FastAPI assembly: the middleware chain, router registration, and adapter wiring.

Middleware runs outside-in as **ResponseHeaders -> HostGuard -> Session -> CSRF -> router**:

- :class:`HostGuardMiddleware` rejects DNS-rebinding-style requests (a
  ``Host`` header that names neither this machine nor an explicitly allowed
  one) with 421, before anything else runs -- except an OS captive-portal
  probe while the setup AP is up, which it redirects to this machine so the
  AP's captive portal opens automatically.
- :class:`SessionMiddleware` records whether the signed cookie and
  ``X-Palmimo-Session`` header authenticate against the current signing key.
  Enforcement is per-route, via :func:`~palmimo_portal.api.deps.require_auth` /
  :func:`~palmimo_portal.api.deps.require_wifi_access`.
- :class:`CSRFMiddleware` requires the ``X-Requested-With: PalmimoPortal/2``
  header on every state-changing request — a header a cross-site form
  submission cannot attach.

Every error response — including FastAPI's own request-validation errors —
is translated to the Portal's ``{"error": {"code", "params"}}`` envelope by
the exception handlers registered in :func:`create_app`.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import socket
import struct
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, Literal

import anyio.to_thread
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from palmimo_portal.api import apps as apps_api
from palmimo_portal.api import auth as auth_api
from palmimo_portal.api import display_assets as display_assets_api
from palmimo_portal.api import platform as platform_api
from palmimo_portal.api import public_catalog as public_catalog_api
from palmimo_portal.api import secrets as secrets_api
from palmimo_portal.api import ssh_keys as ssh_keys_api
from palmimo_portal.api import system as system_api
from palmimo_portal.api import telemetry as telemetry_api
from palmimo_portal.api import update as update_api
from palmimo_portal.api import wifi as wifi_api
from palmimo_portal.core.app_data import sweep_app_data
from palmimo_portal.core.apps import finalize_apps_state, validate_git_subdir_shape
from palmimo_portal.core.apps_job_runner import AppsJobRunner, retain_apps_lock_until_exit
from palmimo_portal.core.apps_jobs import (
    AppsJobContext,
    cleanup_staging_and_trash,
    disk_state_checks,
    prune_undeclared_app_bindings,
    recover_interrupted_update_swap,
    sweep_orphan_app_dirs,
)
from palmimo_portal.core.apps_start import (
    RUNNING_ACTIVE_STATES,
    AppStartError,
    StartDeps,
    autostart_apps,
    reconcile_run_dirs,
)
from palmimo_portal.core.apps_start_job import DeferredStartup, StartJobRunner
from palmimo_portal.core.auth import (
    SESSION_COOKIE_NAME,
    SESSION_HEADER_NAME,
    SESSION_MODE_FULL,
    SESSION_MODE_INITIAL,
    LoginRateLimiter,
    ResetRateLimiter,
    decode_session,
    session_header_token,
)
from palmimo_portal.core.display_firmware import (
    initial_display_protocol,
    restore_preempted_app,
    retry_preempted_app,
    run_display_firmware,
)
from palmimo_portal.core.display_reconcile import DisplayReconciler
from palmimo_portal.core.display_sync import DisplaySyncService
from palmimo_portal.core.periodic import build_scheduler
from palmimo_portal.core.platform import (
    PlatformJobRunner,
    PlatformLatestCache,
    PlatformUpdateRunner,
    compute_status,
    run_verify,
)
from palmimo_portal.core.provisioning import is_serving_setup_ap
from palmimo_portal.core.public_catalog import PublicCatalogCache
from palmimo_portal.core.telemetry_apply import TelemetryService
from palmimo_portal.core.update import finalize_after_restart
from palmimo_portal.core.update_runner import UpdateRunner
from palmimo_portal.core.wifi_attempt_manager import (
    AttemptInProgressError,
    CleanupFailedError,
    KickUnavailableError,
    WifiConnectFailed,
)
from palmimo_portal.core.wifi_setup import WifiSetup, WifiSetupApps
from palmimo_portal.ports import (
    AdapterUnavailableError,
    AppJob,
    AppNotFoundError,
    AppRecord,
    AppsState,
    AppsStateFileState,
    AuthFileState,
    DisplayFirmwareNeed,
    Identity,
    IdentityStore,
    InvalidManifestSourceError,
    NetworkPort,
    PolkitDeniedError,
    StateStore,
)
from palmimo_portal.settings import BINDINGS_FILENAME, Settings, get_settings
from palmimo_portal.version import portal_version
from palmimo_portal.wiring import AdapterBundle, build_adapters, telemetry_portal_version


# The prefix every API router registers under. The SPA fallback route below
# must never answer for this prefix -- an unmatched API path must keep
# 404ing as JSON, not silently serve index.html.
API_PATH_PREFIX = "api/"


logger = logging.getLogger("palmimo_portal")

STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
CSRF_HEADER_NAME = "x-requested-with"
CSRF_HEADER_VALUE = "PalmimoPortal/2"

# How long HostGuard trusts its cached snapshot of this machine's own
# hostnames/IPs before re-resolving. Short enough that an address which
# appears after boot (e.g. DHCP finally assigning one once the device
# leaves AP mode) becomes allowed without a restart.
_HOST_CACHE_TTL_SECONDS = 30.0

# How long HostGuard trusts its cached setup-AP snapshot before re-asking
# the network port. Short enough that joining a Wi-Fi network stops the
# captive-probe redirect within one probe interval, without
# hammering D-Bus on every probe (OSes poll this every few seconds).
_SETUP_AP_CACHE_TTL_SECONDS = 5.0

# Hostnames the major OSes' connectivity-check clients query to detect a
# captive portal. Wildcard DNS on the setup AP (comitup's dnsmasq) answers
# every one of these with the AP's own IP, routing the probe here.
CAPTIVE_PROBE_HOSTS = frozenset(
    {
        "captive.apple.com",
        "connectivitycheck.gstatic.com",
        "connectivitycheck.android.com",
        "clients3.google.com",
        "www.msftconnecttest.com",
        "msftconnecttest.com",
        "www.msftncsi.com",
        "msftncsi.com",
        "detectportal.firefox.com",
        "nmcheck.gnome.org",
    }
)

_CAPTIVE_PROBE_METHODS = frozenset({"GET", "HEAD"})


def _is_api_path(path: str) -> bool:
    """Match the SPA fallback's own API-namespace check (see ``_serve_spa``)."""
    return path.startswith(f"/{API_PATH_PREFIX}") or path == f"/{API_PATH_PREFIX.rstrip('/')}"


_SIOCGIFADDR = 0x8915


def _interface_ipv4_addresses() -> frozenset[str]:
    """Enumerate this machine's own bound interface IPv4 addresses (Linux only).

    ``gethostbyname_ex`` -- the other source in ``_machine_hosts`` -- resolves
    through the resolver, not the network stack, so on a Pi it typically only
    finds the ``/etc/hosts`` loopback alias, missing the AP-mode gateway IP a
    setup client would connect to by numeric IP (which HostGuard would then
    reject with 421). ``SIOCGIFADDR`` reads what the kernel actually has bound
    to each interface, closing that gap. Linux-specific; any failure is
    swallowed as "nothing found here", falling back to the other sources.
    """
    addresses: set[str] = set()
    try:
        import fcntl  # POSIX-only; lazy import so this module still loads elsewhere

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            for _, name in socket.if_nameindex():
                try:
                    packed = fcntl.ioctl(
                        probe.fileno(),
                        _SIOCGIFADDR,
                        struct.pack("256s", name[:15].encode("ascii")),
                    )
                except OSError:
                    continue  # no IPv4 bound (down, or IPv6-only)
                addresses.add(socket.inet_ntoa(packed[20:24]))
    except (ImportError, AttributeError, OSError):
        return frozenset()
    return frozenset(addresses)


def _machine_hosts() -> frozenset[str]:
    """Return this machine's own hostname, ``<hostname>.local``, and IP addresses."""
    hostname = socket.gethostname()
    hosts = {hostname, f"{hostname}.local", "localhost", "127.0.0.1"}
    try:
        _, _, addresses = socket.gethostbyname_ex(hostname)
        hosts.update(addresses)
    except OSError:
        pass  # no resolvable address yet (e.g. AP mode, no DHCP lease)
    hosts.update(_interface_ipv4_addresses())
    return frozenset(hosts)


def _normalize_host(host_header: str) -> str:
    """Strip a ``:port`` suffix from a ``Host`` header value, IPv6 literals included."""
    if host_header.startswith("["):
        # IPv6 literal, e.g. "[::1]:8080" -> "::1".
        return host_header[1:].split("]", 1)[0]
    return host_header.rsplit(":", 1)[0] if host_header.count(":") == 1 else host_header


class HostGuardMiddleware(BaseHTTPMiddleware):
    """Rejects any request whose ``Host`` header does not name this machine.

    A DNS-rebinding defense: a browser tab on an attacker's page can be made
    to issue a request that resolves to this device's LAN IP, carrying the
    visitor's cookies, without this check. ``always_allowed_hosts``
    (localhost + ``settings.allowed_hosts``) is fixed at construction; this
    machine's own hostname/IPs re-resolve lazily, at most once per
    :data:`_HOST_CACHE_TTL_SECONDS`, rather than once at :func:`create_app`
    time -- resolving before the network is up would otherwise permanently
    exclude an address that only becomes valid after boot.

    One exception to the 421: a GET/HEAD to a non-API path (see
    :func:`_is_api_path`) with a :data:`CAPTIVE_PROBE_HOSTS` ``Host``
    header, while the setup AP is up, gets a 302 to this machine
    instead -- see :meth:`dispatch`.
    """

    def __init__(
        self,
        app: Any,
        always_allowed_hosts: frozenset[str],
        network: NetworkPort | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(app)
        self._always_allowed_hosts = always_allowed_hosts
        self._network = network
        self._clock = clock
        self._cached_machine_hosts: frozenset[str] = frozenset()
        self._cached_at: float = float("-inf")
        self._cached_on_setup_ap: bool = False
        self._setup_ap_cached_at: float = float("-inf")
        self._setup_ap_warned_at: float = float("-inf")
        self._setup_ap_refresh_lock = asyncio.Lock()

    def _allowed_hosts(self) -> frozenset[str]:
        now = self._clock()
        if now - self._cached_at > _HOST_CACHE_TTL_SECONDS:
            self._cached_machine_hosts = _machine_hosts()
            self._cached_at = now
        return self._always_allowed_hosts | self._cached_machine_hosts

    async def _is_on_setup_ap(self) -> bool:
        """Report whether the setup AP is up, cached for :data:`_SETUP_AP_CACHE_TTL_SECONDS`.

        The port call runs off the event loop (:func:`anyio.to_thread.run_sync`)
        -- the real adapter's D-Bus round trip can take several seconds, and
        blocking the loop for that would stall every other request the
        moment a probe lands. A refresh past the TTL takes
        ``_setup_ap_refresh_lock`` and re-checks the TTL once inside it,
        so a burst of simultaneous probes triggers one port call, not one
        per request; the rest just wait on the lock.

        Fails closed: a missing network port or a raising one is treated as
        off the AP, so the ambiguous case keeps the existing 421 behavior
        rather than opening the redirect exception. A raise is logged at
        most once per TTL window, so a broken D-Bus link during a probe
        storm does not flood the log.
        """
        if self._network is None:
            return False
        if self._clock() - self._setup_ap_cached_at <= _SETUP_AP_CACHE_TTL_SECONDS:
            return self._cached_on_setup_ap
        async with self._setup_ap_refresh_lock:
            now = self._clock()
            if now - self._setup_ap_cached_at <= _SETUP_AP_CACHE_TTL_SECONDS:
                return self._cached_on_setup_ap
            network = self._network
            try:
                self._cached_on_setup_ap = await anyio.to_thread.run_sync(is_serving_setup_ap, network)
            except Exception as error:
                if now - self._setup_ap_warned_at > _SETUP_AP_CACHE_TTL_SECONDS:
                    logger.warning("HostGuard: network port unavailable, treating as off the setup AP: %s", error)
                    self._setup_ap_warned_at = now
                self._cached_on_setup_ap = False
            self._setup_ap_cached_at = self._clock()
            return self._cached_on_setup_ap

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Any:
        host = _normalize_host(request.headers.get("host", ""))
        if host not in self._allowed_hosts():
            if (
                host in CAPTIVE_PROBE_HOSTS
                and request.method in _CAPTIVE_PROBE_METHODS
                and not _is_api_path(request.url.path)
                and await self._is_on_setup_ap()
            ):
                return RedirectResponse(url=f"http://{socket.gethostname()}.local/", status_code=302)
            logger.warning("HostGuard rejected a request: Host=%r", host)
            return JSONResponse(
                status_code=421,
                content={"error": {"code": "host_not_allowed", "params": {"host": host}}},
            )
        return await call_next(request)


class SessionMiddleware(BaseHTTPMiddleware):
    """The initial signing key is trusted only while auth storage is absent and identity is present."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Any:
        request.state.authenticated = False
        request.state.session_mode = None
        cookie = request.cookies.get(SESSION_COOKIE_NAME)
        header = request.headers.get(SESSION_HEADER_NAME)
        if cookie and header:
            adapters = request.app.state.adapters
            state: StateStore = adapters.state
            identity_store: IdentityStore = adapters.identity
            auth = state.read_auth()
            if auth is not None:
                signing_key, default_mode = auth.signing_key, SESSION_MODE_FULL
            elif state.auth_state() is AuthFileState.ABSENT and isinstance(identity_store.read_identity(), Identity):
                signing_key, default_mode = state.read_or_create_initial_signing_key(), SESSION_MODE_INITIAL
            else:
                return await call_next(request)

            payload = decode_session(signing_key, cookie)
            if payload is not None:
                sid = payload.get("sid")
                if (
                    isinstance(sid, str)
                    and sid
                    and hmac.compare_digest(
                        header.encode("latin-1"), session_header_token(signing_key, sid).encode("ascii")
                    )
                ):
                    request.state.authenticated = True
                    request.state.session_mode = payload.get("mode", default_mode)
        return await call_next(request)


class CSRFMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Any:
        if request.method in STATE_CHANGING_METHODS and request.headers.get(CSRF_HEADER_NAME) != CSRF_HEADER_VALUE:
            return JSONResponse(
                status_code=403,
                content={"error": {"code": "csrf_header_missing", "params": {}}},
            )
        return await call_next(request)


class ResponseHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Frame-Options"] = "DENY"
                policy = headers.get("Content-Security-Policy")
                frame_ancestors = "frame-ancestors 'none'"
                headers["Content-Security-Policy"] = f"{policy}; {frame_ancestors}" if policy else frame_ancestors
            await send(message)

        await self.app(scope, receive, send_with_headers)


class _PortalApp(FastAPI):
    def build_middleware_stack(self) -> ASGIApp:
        # Starlette's ServerErrorMiddleware wraps middleware registered via add_middleware.
        return ResponseHeadersMiddleware(super().build_middleware_stack())


def _error_envelope(status_code: int, code: str, params: dict[str, Any]) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "params": params}})


async def _handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, HTTPException)
    if isinstance(exc.detail, dict) and "code" in exc.detail:
        return _error_envelope(exc.status_code, str(exc.detail["code"]), dict(exc.detail.get("params", {})))
    return _error_envelope(exc.status_code, "http_error", {"detail": str(exc.detail)})


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    excluded = {"ctx", "input"} if request.url.path == "/api/v1/telemetry" else {"ctx"}
    errors = [{key: value for key, value in item.items() if key not in excluded} for item in exc.errors()]
    return _error_envelope(422, "validation_error", {"errors": errors})


async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    return _error_envelope(500, "internal_error", {})


async def _handle_adapter_unavailable(request: Request, exc: Exception) -> JSONResponse:
    """Translate :class:`~palmimo_portal.ports.AdapterUnavailableError` into a 503 error envelope.

    Registered app-wide, not per-endpoint: a D-Bus failure can surface from
    a dependency (``require_wifi_access``, ``require_provisioned``, etc.
    all call :meth:`~palmimo_portal.ports.NetworkPort.get_status`) before a
    gated endpoint's own body ever runs, so one handler covers every site.
    """
    assert isinstance(exc, AdapterUnavailableError)
    logger.error("adapter unavailable: %s", exc, exc_info=exc)
    return _error_envelope(503, exc.code, {})


async def _handle_wifi_attempt_error(request: Request, exc: Exception) -> JSONResponse:
    if isinstance(exc, AttemptInProgressError):
        return _error_envelope(409, "wifi_attempt_in_progress", {})
    logger.error("Wi-Fi request failed", exc_info=exc)
    if isinstance(exc, CleanupFailedError):
        return _error_envelope(503, "wifi_cleanup_failed", {})
    if isinstance(exc, KickUnavailableError):
        return _error_envelope(503, "wifi_kick_unavailable", {})
    return _error_envelope(502, "wifi_connect_failed", {})


def _stop_orphan_sync_units(adapters: AdapterBundle, ctx: AppsJobContext) -> bool:
    """Stop every ``palmimo-app-sync@`` unit a previous Portal process left running.

    Returns ``False`` when one could not be confirmed stopped. ``apps.lock`` is then held for
    the rest of this process, so no app job or app start runs beside untrusted build code.
    """
    try:
        orphans = ctx.sync_unit.list_active_instances()
    except Exception:
        logger.exception("apps: could not list sync units; app jobs and app starts stay blocked until the next restart")
        orphans = None
    if orphans is not None:
        try:
            for instance in orphans:
                ctx.sync_unit.stop(instance)
                logger.warning("apps: stopped orphan sync unit instance=%s", instance)
            still_active = set(orphans) & set(ctx.sync_unit.list_active_instances())
        except Exception:
            logger.exception(
                "apps: could not stop an orphan sync unit; app jobs and app starts stay blocked until the next restart"
            )
            still_active = set(orphans)
        if not still_active:
            return True
        logger.error("apps: orphan sync units still active after stop instances=%s", sorted(still_active))
    try:
        lock_cm = adapters.state.lock_apps()
        lock_cm.__enter__()
    except Exception:
        logger.exception("apps: could not hold apps.lock after an orphan sync unit failed to stop")
        return False
    retain_apps_lock_until_exit(lock_cm)
    return False


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Resolve a ``"restarting"`` update job left over from before this process started.

    Runs on every startup: a ``"restarting"`` job persisted just before
    ``restart_portal()`` (:class:`~palmimo_portal.core.update_runner.UpdateRunner`)
    is only observed once the *new* process asks
    :meth:`~palmimo_portal.ports.Updater.installed` what tag it landed on --
    see :func:`~palmimo_portal.core.update.finalize_after_restart` for the
    done/failed decision. A no-op, safe unconditionally, on every other boot.
    """
    adapters: AdapterBundle = app.state.adapters
    adapters.display_previews.startup()
    app.state.startup_recovery_complete.clear()
    app.state.deferred_startup = DeferredStartup()
    startup_generation = app.state.deferred_startup.generation()
    await anyio.to_thread.run_sync(app.state.wifi_setup.startup)
    telemetry_thread = threading.Thread(
        target=app.state.telemetry_service.reconcile, daemon=True, name="palmimo-telemetry-reconcile"
    )
    telemetry_thread.start()
    try:
        state = adapters.state.read_update_state()
        finalized = finalize_after_restart(state, adapters.updater.installed(), time.time())
        if finalized is not state:
            adapters.state.write_update_state(finalized)
        logger.info("update: startup finalize -> job.state=%s job.target=%s", finalized.job.state, finalized.job.target)
    except Exception:
        logger.exception("update: finalize_after_restart failed at startup")

    ctx: AppsJobContext = app.state.apps_job_context
    resume: AppRecord | None = None
    orphans_stopped = _stop_orphan_sync_units(adapters, ctx)
    try:
        apps_state, apps_file_state = adapters.state.read_apps_state_with_status()
        trusted_ledger = apps_file_state in {AppsStateFileState.ABSENT, AppsStateFileState.PRESENT}
        if trusted_ledger:
            recover_interrupted_update_swap(ctx, apps_state)
            prune_undeclared_app_bindings(ctx.secrets, apps_state)
        if orphans_stopped:
            cleanup_staging_and_trash(ctx)
        if trusted_ledger:
            sweep_orphan_app_dirs(ctx, apps_state)
        elif apps_file_state is AppsStateFileState.LEGACY:
            logger.error("apps: legacy ledger; skipping the orphan app directory sweep")
        else:
            logger.error("apps: ledger corrupt; skipping the orphan app directory sweep")
        manifest_exists, venv_exists = disk_state_checks(ctx, apps_state)
        finalized_apps, resume_id = finalize_apps_state(
            apps_state,
            manifest_exists=manifest_exists,
            venv_exists=venv_exists,
            now=time.time(),
            boot_id=adapters.platform.read_boot_id(),
        )
        if resume_id is not None:
            resume = finalized_apps.apps[resume_id]
        if finalized_apps != apps_state:
            adapters.state.update_apps_state(lambda _: finalized_apps)
        logger.info("apps: startup finalize -> current_job=%s", finalized_apps.current_job)
        reconcile_run_dirs(adapters.app_unit, adapters.run_dir, finalized_apps)
    except Exception:
        logger.exception("apps: finalize_apps_state failed at startup")

    _backfill_display_requirements(app)

    try:
        platform_state = adapters.state.read_platform_update_state()
        finalized_platform = app.state.platform_update_runner.finalize_after_restart(platform_state)
        if finalized_platform is not platform_state:
            adapters.state.write_platform_update_state(finalized_platform)
        logger.info(
            "app-platform: startup finalize -> state=%s step=%s",
            finalized_platform.job.state,
            finalized_platform.job.step,
        )
    except Exception:
        logger.exception("app-platform: finalize_after_restart failed at startup")

    try:
        logger.info("app-platform: startup verify begin")
        await anyio.to_thread.run_sync(_refresh_platform_readiness, app)
        logger.info("app-platform: startup verify end")
    except Exception:
        # install.sh verify is a sudo-backed subprocess call -- a hang or an unexpected
        # crash here must never keep the app from serving every other route.
        logger.exception("app-platform: startup verify failed")

    try:
        adapters.wifi_attempts.start_recovery()
    except Exception:
        logger.exception("Wi-Fi startup recovery could not start")

    settings: Settings = app.state.settings
    setup_enabled = settings.wifi_setup_enabled
    if setup_enabled is None:
        setup_enabled = settings.adapters == "real"

    periodic_thread: threading.Thread | None = None
    if app.state.settings.periodic_enabled:
        periodic_thread = threading.Thread(
            target=app.state.periodic_scheduler.run_forever, daemon=True, name="palmimo-portal-periodic"
        )
        periodic_thread.start()

    wifi_setup_thread: threading.Thread | None = None
    startup_stop = threading.Event()
    watcher_lock = threading.Lock()

    def start_watcher() -> None:
        nonlocal wifi_setup_thread
        with watcher_lock:
            if startup_stop.is_set():
                return
            app.state.startup_recovery_complete.set()
            if setup_enabled:
                wifi_setup_thread = threading.Thread(
                    target=app.state.wifi_setup.run_forever, daemon=True, name="palmimo-wifi-setup"
                )
                wifi_setup_thread.start()

    app.state.startup_thread = None
    if settings.startup_run_in_thread:
        app.state.startup_thread = threading.Thread(
            target=lambda: _startup_sequence(
                app, resume, setup_enabled, start_watcher, startup_stop, startup_generation
            ),
            daemon=True,
            name="palmimo-portal-startup",
        )
        app.state.startup_thread.start()
    else:
        _startup_sequence(app, resume, setup_enabled, start_watcher, startup_stop, startup_generation)
    try:
        yield
    finally:
        with watcher_lock:
            startup_stop.set()
            app.state.startup_recovery_complete.clear()
        app.state.deferred_startup.cancel(stopping=True)
        adapters.display_previews.shutdown()
        try:
            try:
                await anyio.to_thread.run_sync(app.state.wifi_setup.shutdown)
            except Exception:
                logger.warning("wifi-setup: shutdown could not finish")
        finally:
            if wifi_setup_thread is not None:
                wifi_setup_thread.join(timeout=10)
                if wifi_setup_thread.is_alive():
                    logger.warning("wifi-setup: monitor is still finishing shutdown")
            adapters.wifi_attempts.stop_recovery()
            if periodic_thread is not None:
                app.state.periodic_scheduler.stop()
                periodic_thread.join(timeout=5.0)


def _refresh_platform_readiness(app: FastAPI) -> None:
    """Recompute and cache the platform-bundle verify result and log the ready/not-ready transition.

    Called at startup (before autostart, design doc 2.8) and after every
    successful platform-update job. ``GET /platform`` without
    ``?verify=true`` and ``StartDeps.platform_ready`` both read the cached
    result this writes rather than re-running ``install.sh verify`` on
    every request.
    """
    adapters: AdapterBundle = app.state.adapters
    settings: Settings = app.state.settings
    diffs = run_verify(adapters.platform, settings.platform_dir)
    app.state.platform_verify_diffs = diffs
    installed = adapters.platform.read_installed()
    status = compute_status(installed, settings.required_platform_version, diffs, None, None, None)
    if status["ready"]:
        logger.info("app-platform: ready platform_version=%s", status["installed_version"])
    else:
        missing = [(d["kind"], d["path"]) for d in status["verify_diffs"]]
        logger.warning(
            "app-platform: not ready reason=%s installed_version=%s diffs=%s journal_readable=%s",
            status["reason"],
            status["installed_version"],
            missing,
            adapters.journal.can_read(),
        )


def _backfill_display_requirements(app: FastAPI) -> None:
    deps: StartDeps = app.state.start_deps
    ctx = deps.apps_job_ctx
    environment = ctx.app_environment
    if environment is None:
        return
    for name, record in deps.state.read_apps_state().apps.items():
        if record.display_firmware is not None:
            continue
        try:
            subdir = validate_git_subdir_shape(record.source.subdir)
            venv = ctx.app_dir(record.id) / (subdir or "") / ".venv"
            try:
                need = environment.read_display_firmware_need(venv, root=ctx.apps_dir, require_venv=True)
            except (FileNotFoundError, NotADirectoryError):
                continue

            def update(state: AppsState, name: str = name, need: DisplayFirmwareNeed = need) -> AppsState:
                return replace(state, apps={**state.apps, name: replace(state.apps[name], display_firmware=need)})

            deps.state.update_apps_state(update)
        except OSError:
            logger.warning("apps: display requirement backfill could not be saved app=%s", name)
        except InvalidManifestSourceError:
            logger.warning("apps: display requirement backfill has invalid source app=%s", name)
        except Exception:
            logger.exception("apps: display requirement backfill failed app=%s", name)


def _startup_sequence(
    app: FastAPI,
    resume: AppRecord | None,
    setup_enabled: bool,
    start_watcher: Callable[[], None],
    stopped: threading.Event,
    generation: int,
) -> None:
    adapters: AdapterBundle = app.state.adapters
    deps: StartDeps = app.state.start_deps
    changed = False
    scheduled_display = False
    skip_autostart = False
    try:
        ready = deps.platform_ready()
    except Exception:
        logger.exception("startup: readiness check failed")
        ready = False
    if ready and not stopped.is_set():
        try:
            with deps.state.lock_apps():
                if adapters.platform.read_display_firmware_selection() is None:
                    initial = initial_display_protocol(deps)
                    changed = adapters.platform.desire_display_firmware(initial, "initial").changed
        except Exception:
            logger.exception("startup: initial display selection failed")
    if stopped.is_set():
        return
    try:
        record = adapters.state.read_preempted_app()
        if record is not None and record.by == "display-firmware":
            skip_autostart = True
            skip_autostart = restore_preempted_app(deps)
        elif record is not None and record.by == "wifi-setup":
            skip_autostart = record.preempted_app is not None
            app.state.wifi_setup.recover_startup(enabled=setup_enabled)
    except Exception:
        logger.exception("preempt: startup recovery failed")
    if not stopped.is_set():
        app.state.display_reconcile.request()
        if resume is not None and not skip_autostart:
            skip_autostart = True
            try:
                job = _start_at_boot(app, resume, origin="resume", generation=generation)
                scheduled_display = job is not None and job.state == "running" and job.step == "firmware"
            except Exception:
                logger.exception("startup: app resume failed")
        elif resume is not None:
            logger.info("startup: resume suppressed by preempt recovery app=%s", resume.id)
        if app.state.settings.autostart_enabled and not skip_autostart:
            try:
                job = _run_autostart(app, generation)
                scheduled_display = job is not None and job.state == "running" and job.step == "firmware"
            except Exception:
                logger.exception("autostart: startup autostart failed")
    if scheduled_display:
        logger.info("startup: display maintenance delegated to app start")
    if (
        ready
        and changed
        and not stopped.is_set()
        and not scheduled_display
        and not app.state.startup_display_ensure.is_set()
    ):
        while app.state.start_job_runner.is_alive() and not stopped.wait(0.05):
            pass
        if stopped.is_set():
            return
        if not app.state.startup_display_ensure.is_set():
            try:
                with deps.state.lock_apps():
                    result = run_display_firmware(deps, adapters.platform)
                if result.result not in {"current", "updated"}:
                    logger.warning(
                        "startup: initial display maintenance result=%s reason=%s", result.result, result.reason
                    )
            except Exception:
                logger.exception("startup: initial display maintenance failed")
    try:
        start_watcher()
    except Exception:
        logger.exception("wifi-setup: monitor could not start")
    ctx = app.state.apps_job_context
    threading.Thread(target=sweep_app_data, args=(ctx, stopped), daemon=True, name="palmimo-app-data-sweep").start()
    if not stopped.is_set():
        app.state.periodic_scheduler.trigger("display_reconcile")
        pending = app.state.display_sync.pending()
        if pending is not None and pending.pending:
            app.state.periodic_scheduler.trigger("display_sync")


def _start_at_boot(
    app: FastAPI, record: AppRecord, *, origin: Literal["autostart", "resume"], generation: int
) -> AppJob | None:
    deferred: DeferredStartup = app.state.deferred_startup
    app.state.display_reconcile.reconcile(app.state.apps_job_context, {record.id}, wait_for_locks=True)
    return deferred.start(
        app.state.start_job_runner, record, host=socket.gethostname(), origin=origin, generation=generation
    )


def _run_autostart(app: FastAPI, generation: int) -> AppJob | None:
    """Start the first eligible autostart app unless its unit survived the restart."""
    adapters: AdapterBundle = app.state.adapters
    apps_state = adapters.state.read_apps_state()
    candidates = autostart_apps(apps_state)
    if not candidates:
        logger.info("autostart: no app selected")
        return None

    selected, *skipped = candidates
    for name in skipped:
        logger.warning("autostart: skipped name=%s", name)

    if adapters.app_unit.status(selected).active_state in RUNNING_ACTIVE_STATES:
        # The unit survived a Portal restart on its own systemd lifecycle (e.g. a Portal
        # self-update) -- starting it again would reset DeviceAllow (always cleared first)
        # out from under the still-running process.
        logger.info("autostart: already running name=%s", selected)
        return None

    logger.info("autostart: selected name=%s", selected)
    try:
        return _start_at_boot(app, apps_state.apps[selected], origin="autostart", generation=generation)
    except AppNotFoundError as error:
        logger.warning("autostart: failed reason=%s", error)
    except (AppStartError, PolkitDeniedError) as error:
        reason = getattr(error, "code", None) or str(error)
        logger.warning("autostart: failed reason=%s", reason)
    except Exception:
        logger.exception("autostart: failed reason=unexpected_error")

    return None


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the Palmimo Portal FastAPI application.

    Adapter construction -- including, for ``settings.adapters == "real"``,
    the :func:`~palmimo_portal.adapters.state.preflight_state_dir` startup
    check -- is :func:`~palmimo_portal.wiring.build_adapters`'s job, not
    this function's: ``api/`` never imports ``adapters/`` directly (see
    ``tests/test_import_contracts.py``); only :mod:`palmimo_portal.wiring`
    and :mod:`palmimo_portal.testing` do.
    """
    if settings is None:
        settings = get_settings()

    adapters = build_adapters(settings)
    always_allowed_hosts = frozenset({"localhost", "127.0.0.1"}) | settings.allowed_hosts

    app = _PortalApp(
        title="Palmimo Portal",
        docs_url="/docs" if settings.enable_docs else None,
        redoc_url="/redoc" if settings.enable_docs else None,
        openapi_url="/openapi.json" if settings.enable_docs else None,
        lifespan=_lifespan,
    )
    app.state.settings = settings
    app.state.adapters = adapters
    app.state.telemetry_service = TelemetryService(
        adapters.telemetry_store,
        adapters.telemetry_config,
        adapters.telemetry_unit,
        adapters.telemetry_runtime,
        adapters.clock,
        version=partial(telemetry_portal_version, adapters.updater),
        platform=adapters.platform,
    )
    app.state.rate_limiter = LoginRateLimiter()
    app.state.reset_rate_limiter = ResetRateLimiter()
    app.state.update_lock = threading.Lock()
    # One UpdateRunner instance for the whole app's lifetime: its
    # `_busy_lock` is a real cross-request, cross-job guard, which only
    # works if every request shares the same instance.
    # `update_runner_alive` is the liveness flag that instance sets for
    # the duration of any job it runs -- see
    # `core.update.expire_stale_running` for why liveness, not a
    # wall-clock timeout, decides whether a "running" job is stuck.
    app.state.update_runner_alive = threading.Event()
    app.state.update_runner = UpdateRunner(
        adapters.state,
        adapters.updater,
        adapters.system,
        run_in_thread=bool(settings.update_run_in_thread),
        restart_delay_seconds=float(settings.update_restart_delay_seconds),
        alive=app.state.update_runner_alive,
    )
    app.state.public_catalog_cache = PublicCatalogCache(
        adapters.public_catalog, adapters.state, monotonic=adapters.clock.monotonic
    )
    # One AppsJobContext/AppsJobRunner for the whole app's lifetime, for the same reason as
    # UpdateRunner above -- also reused by _lifespan's startup finalize.
    app.state.apps_job_context = AppsJobContext(
        apps_dir=settings.apps_dir,
        uv_cache_dir=settings.uv_cache_dir,
        app_data_dir=settings.app_data_dir,
        app_data_trash_dir=settings.app_data_trash_dir,
        app_data_roots_valid=settings.app_data_roots_valid,
        app_data=adapters.app_data,
        platform=adapters.platform,
        bindings_path=settings.secrets_dir / BINDINGS_FILENAME,
        run_dir_root=settings.run_dir,
        git=adapters.git,
        uv=adapters.uv,
        sync_unit=adapters.sync_unit,
        journal=adapters.journal,
        disk=adapters.disk,
        secrets=adapters.secrets,
        app_unit=adapters.app_unit,
        state=adapters.state,
        run_dir=adapters.run_dir,
        public_catalog_cache=app.state.public_catalog_cache,
        public_catalog_url=settings.public_catalog_url,
        app_environment=adapters.app_environment,
        asset_converter=adapters.asset_converter,
    )
    app.state.apps_job_runner = AppsJobRunner(
        adapters.state, app.state.apps_job_context, adapters.app_unit, run_in_thread=bool(settings.apps_run_in_thread)
    )

    # Populated by _refresh_platform_readiness (startup, and after every successful
    # platform-update job) -- None until the first successful verification.
    app.state.platform_verify_diffs = None
    app.state.platform_latest_cache = PlatformLatestCache(
        adapters.platform_releases, adapters.platform_bundle, adapters.state, settings.platform_dir
    )
    app.state.platform_update_runner = PlatformUpdateRunner(
        adapters.state,
        adapters.platform_bundle,
        adapters.platform,
        adapters.system,
        settings.platform_dir,
        portal_installed_version=portal_version(),
        on_finish=lambda: _refresh_platform_readiness(app),
        display_firmware=lambda: run_display_firmware(app.state.start_deps, adapters.platform),
    )
    app.state.platform_job_runner = PlatformJobRunner(
        adapters.state, app.state.platform_update_runner, run_in_thread=bool(settings.apps_run_in_thread)
    )

    def _platform_ready() -> bool:
        installed = adapters.platform.read_installed()
        status = compute_status(
            installed, settings.required_platform_version, app.state.platform_verify_diffs, None, None, None
        )
        return bool(status["ready"])

    app.state.startup_recovery_complete = threading.Event()
    reconciler = DisplayReconciler(
        platform_ready=_platform_ready, monotonic=adapters.clock.monotonic, sleep=adapters.clock.sleep
    )
    app.state.display_reconcile = reconciler
    app.state.deferred_startup = DeferredStartup()

    def reconcile_display() -> None:
        if app.state.startup_recovery_complete.is_set():
            reconciler.tick(app.state.apps_job_context)
            app.state.deferred_startup.retry(app.state.start_job_runner, reconciler, host=socket.gethostname())

    app.state.apps_job_context.display_reconcile = reconciler
    app.state.display_sync = DisplaySyncService(
        adapters.state,
        adapters.platform,
        platform_ready=_platform_ready,
        monotonic=adapters.clock.monotonic,
    )
    app.state.periodic_scheduler = build_scheduler(
        clock=adapters.clock,
        apps_job_context=app.state.apps_job_context,
        state_store=adapters.state,
        public_catalog_cache=app.state.public_catalog_cache,
        platform_latest_cache=app.state.platform_latest_cache,
        display_sync=app.state.display_sync.retry_pending,
        display_reconcile=reconcile_display,
        display_recovery=lambda: (
            retry_preempted_app(app.state.start_deps) if app.state.startup_recovery_complete.is_set() else None
        ),
    )

    app.state.startup_display_ensure = threading.Event()
    app.state.start_deps = StartDeps(
        state=adapters.state,
        apps_job_ctx=app.state.apps_job_context,
        app_unit=adapters.app_unit,
        run_dir=adapters.run_dir,
        platform_ready=_platform_ready,
        display_sync=app.state.display_sync,
        trigger_display_sync=lambda: app.state.periodic_scheduler.trigger("display_sync"),
        on_display_ensure=app.state.startup_display_ensure.set,
    )
    hostname = socket.gethostname()
    app.state.wifi_setup = WifiSetup(
        network=adapters.network,
        profiles=adapters.wifi_profiles,
        attempts=adapters.wifi_attempts,
        unit=adapters.wifi_qr_unit,
        apps=WifiSetupApps(app.state.start_deps, hostname=hostname),
        client_factory=adapters.wifi_qr_client,
        monotonic=adapters.clock.monotonic,
        hostname=hostname,
    )
    app.state.start_deps = replace(
        app.state.start_deps,
        before_start=app.state.wifi_setup.before_app_start,
        wifi_setup_active=lambda: app.state.wifi_setup.status().mode in {"starting", "active", "stopping"},
    )

    app.state.start_job_runner = StartJobRunner(app.state.start_deps, run_in_thread=settings.start_run_in_thread)

    # HostGuard must run before Session and CSRF.
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(SessionMiddleware)
    app.add_middleware(HostGuardMiddleware, always_allowed_hosts=always_allowed_hosts, network=adapters.network)

    # PortalError is an HTTPException subclass, so registering the base class
    # covers it too, alongside every other HTTPException FastAPI itself
    # raises (a 404 for an unmatched path, for instance).
    app.add_exception_handler(HTTPException, _handle_http_exception)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(AdapterUnavailableError, _handle_adapter_unavailable)
    for error_type in (AttemptInProgressError, CleanupFailedError, KickUnavailableError, WifiConnectFailed):
        app.add_exception_handler(error_type, _handle_wifi_attempt_error)
    app.add_exception_handler(Exception, _handle_unexpected_error)

    app.include_router(system_api.router)
    app.include_router(telemetry_api.router)
    app.include_router(auth_api.router)
    app.include_router(wifi_api.router)
    app.include_router(ssh_keys_api.router)
    app.include_router(update_api.router)
    app.include_router(apps_api.router)
    app.include_router(display_assets_api.router)
    app.include_router(platform_api.router)
    app.include_router(secrets_api.router)
    app.include_router(public_catalog_api.router)

    _mount_frontend(app, settings.static_dir)

    _log_startup_banner(settings)

    return app


def _mount_frontend(app: FastAPI, static_dir: Path) -> None:
    """Serve the frontend's build output, with an SPA fallback to ``index.html``.

    Registered after every ``api/`` router, so an ``/api/...`` path always
    hits a router (404ing as JSON) before this catch-all ever runs. A no-op
    when ``static_dir`` does not exist -- a checkout without ``make build``
    has nothing to serve, and should 404 rather than raise at startup.

    Logged at WARNING, not INFO: the build ships as a GitHub Release asset
    the Updater fetches (doc/releasing.md), so an absent ``static/`` on a
    real deployment is a gap an operator needs to notice in ``journalctl``.
    """
    assets_dir = static_dir / "assets"
    if (
        not static_dir.is_dir()
        or not (static_dir / "index.html").is_file()
        or not assets_dir.is_dir()
        or not any(assets_dir.iterdir())
    ):
        # sync contract: an interrupted build or half-extracted release
        # asset can leave index.html present with assets/ missing (or vice
        # versa) -- StaticFiles would raise at mount time, crashing
        # create_app() instead of degrading to "API only". Treat any
        # incomplete combination as a missing build; `any(assets_dir.iterdir())`
        # also catches an empty assets/ dir, which StaticFiles mounts without raising.
        logger.warning(
            "frontend build not found (or incomplete) at %s -- run 'make build' in the repository root, or "
            "let the updater fetch the release asset; the API works, the UI will 404",
            static_dir,
        )
        return

    # Fixed-name build assets (see frontend/vite.config.ts) served directly.
    app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="frontend-assets")

    index_path = static_dir / "index.html"

    @app.get("/", include_in_schema=False)
    def _serve_index() -> FileResponse:
        return FileResponse(index_path, headers={"Cache-Control": "no-cache"})

    @app.get("/{full_path:path}", include_in_schema=False)
    def _serve_spa(full_path: str) -> FileResponse:
        """Serve a static file at ``full_path`` if one exists, else fall back to ``index.html``.

        The fallback makes client-side routes (``/login``, ``/setup``, ...)
        work on a hard refresh: there is no server-side route for them,
        only a TanStack Router route the bundle registers once it loads.
        """
        # `full_path == "api"` (no trailing slash) misses the "api/" prefix
        # check but is still an API path -- else GET /api 200s with index.html.
        if full_path.startswith(API_PATH_PREFIX) or full_path == API_PATH_PREFIX.rstrip("/"):
            raise HTTPException(status_code=404, detail={"code": "not_found", "params": {}})
        candidate = static_dir / full_path
        if full_path and candidate.is_file():
            # is_file() above follows `..`; resolve().relative_to() rejects
            # a result outside static_dir before FileResponse opens it.
            try:
                candidate.resolve().relative_to(static_dir.resolve())
            except ValueError as error:
                raise HTTPException(status_code=404, detail={"code": "not_found", "params": {}}) from error
            return _serve_index() if candidate == index_path else FileResponse(candidate)
        return _serve_index()


def _log_startup_banner(settings: Settings) -> None:
    """Log a one-line startup summary, at WARNING when running on fake adapters.

    Fake adapters are correct for local dev/CI but silently wrong on a
    shipped device -- WARNING makes that visible in ``journalctl`` unprompted.
    """
    banner = (
        f"palmimo-portal {portal_version()} starting: "
        f"adapters={settings.adapters} port={settings.port} state_dir={settings.state_dir} "
        f"allowed_hosts={sorted(settings.allowed_hosts)}"
    )
    if settings.adapters == "fake":
        logger.warning(banner)
    else:
        logger.info(banner)
