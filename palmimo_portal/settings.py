"""Environment-driven configuration for the Palmimo Portal.

Deliberately not a pydantic-settings model: the allowed-dependency list for
this PR is ``fastapi``, ``uvicorn``, ``argon2-cffi``, and ``itsdangerous``
(plus ``httpx`` for tests), so configuration is read from ``os.environ`` by
hand instead of adding another dependency for it.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from palmimo_portal.core.telemetry import TELEMETRY_LOG_ROOT


logger = logging.getLogger("palmimo_portal")


DEFAULT_STATE_DIR = Path("/var/lib/palmimo/portal")
DEFAULT_PORT = 8080
DEFAULT_IDENTITY_FILE = Path("/boot/firmware/palmimo-identity.json")
# The frontend's build output (frontend/ -> `make build` -> here), committed as a build
# artifact -- see app.py's `_mount_frontend`. Resolved from this module's own location, not
# an environment variable: not operator-configurable, only a test seam (`static_dir` field).
DEFAULT_STATIC_DIR = Path(__file__).resolve().parent / "static"

# Climbs from this file past the `palmimo_portal` package dir to the repository root --
# the Portal checkout this process is itself running out of, and what GitUvUpdater updates.
DEFAULT_PORTAL_DIR = Path(__file__).resolve().parents[1]
DEFAULT_UPDATE_REPO = "Jizai-inc/palmimo-portal"
DEFAULT_PORTAL_UNIT = "palmimo-portal.service"
DEFAULT_UV_BIN = "uv"
DEFAULT_APPS_DIR = Path("/var/lib/palmimo/apps")
DEFAULT_APP_DATA_DIR = Path("/var/lib/palmimo/app-data")
DEFAULT_APP_DATA_TRASH_DIR = Path("/var/lib/palmimo/app-data-trash")
BINDINGS_FILENAME = "bindings.json"
DEFAULT_SECRETS_DIR = Path("/var/lib/palmimo/secrets")
DEFAULT_RUN_DIR = Path("/run/palmimo/apps")
DEFAULT_UV_CACHE_DIR = Path("/var/lib/palmimo/uv-cache")
DEFAULT_PLATFORM_REPO = "Jizai-inc/palmimo-image"
DEFAULT_PUBLIC_CATALOG_URL = "https://apps.palmimo.dev/v1/catalog.json"
DEFAULT_REQUIRED_PLATFORM_VERSION = 16
DEFAULT_SUDO_BIN = "sudo"
DEFAULT_PLATFORM_DIR = Path("/var/lib/palmimo/platform")
DEFAULT_OTELCOL_BIN = "/usr/local/bin/otelcol-k8s"
DEFAULT_OTELCOL_UNIT = "palmimo-otelcol.service"
DEFAULT_OTELCOL_CONFIG_PATH = Path("/var/lib/palmimo/otelcol/config.yaml")
DEFAULT_OTELCOL_STATUS_PATH = Path("/run/palmimo-otelcol/status.json")
DEFAULT_OTELCOL_HEALTH_URL = "http://127.0.0.1:13133"
DEFAULT_TELEMETRY_LOG_DIR = Path(TELEMETRY_LOG_ROOT)

AdapterMode = Literal["fake", "real"]
UpdateChannel = Literal["stable", "prerelease"]
DEFAULT_UPDATE_CHANNEL: UpdateChannel = "stable"


def _paths_overlap(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


@dataclass(frozen=True)
class Settings:
    """Resolved Portal configuration."""

    state_dir: Path = DEFAULT_STATE_DIR  #: JsonFileStateStore's auth.json / last_attempt.json dir
    wlan_interface: str = "wlan0"  #: PALMIMO_WLAN_INTERFACE: NM device lookup and comitup IPv4 reads
    port: int = DEFAULT_PORT  #: uvicorn bind port (__main__)
    #: FileIdentityStore's manufacturing-identity file. Read-only for the Portal; absence is
    #: a supported state (a DIY, self-flashed image) -- see ports.IdentityStore.
    identity_file: Path = DEFAULT_IDENTITY_FILE
    #: Extra Host header values HostGuard accepts, beyond hostname/<hostname>.local/IPs/localhost.
    allowed_hosts: frozenset[str] = field(default_factory=frozenset)
    #: Which adapter set create_app wires up: "fake" (default) uses the in-memory
    #: testing.fakes adapters; "real" uses the OS-backed ones (comitup/logind over D-Bus,
    #: filesystem for the rest). See wiring.build_adapters.
    adapters: AdapterMode = "fake"
    #: Serve FastAPI's /docs, /redoc, /openapi.json. False by default -- those routes are
    #: unauthenticated and would expose the whole admin API schema to anyone on the LAN.
    #: Env PALMIMO_ENABLE_DOCS.
    enable_docs: bool = False
    #: Frontend build output dir (app.py's _mount_frontend). Not read from the environment
    #: (see DEFAULT_STATIC_DIR) -- a test seam so tests can point it at an empty/missing dir.
    static_dir: Path = DEFAULT_STATIC_DIR
    #: Portal checkout GitUvUpdater applies fetch/checkout/uv sync to. Defaults to the checkout
    #: this process runs out of; overridable via PALMIMO_PORTAL_DIR mainly for tests.
    portal_dir: Path = DEFAULT_PORTAL_DIR
    update_repo: str = DEFAULT_UPDATE_REPO  #: owner/repo GitHubReleaseSource queries. Env PALMIMO_UPDATE_REPO
    #: "stable" (default) resolves releases/latest and refuses a pre-release tag; "prerelease" is
    #: an unsupported dev-machine opt-in that also accepts the newest pre-release from the release
    #: list. Never exposed in the UI on purpose. Env PALMIMO_UPDATE_CHANNEL -- an unrecognized value
    #: falls back to "stable" with a WARNING (appliance: fail safe, not loud).
    update_channel: UpdateChannel = DEFAULT_UPDATE_CHANNEL
    #: systemd unit SystemdSystemPort.restart_portal restarts after an update applies.
    #: Env PALMIMO_PORTAL_UNIT.
    portal_unit: str = DEFAULT_PORTAL_UNIT
    #: uv executable GitUvUpdater runs sync with. Not necessarily resolvable via a bare "uv" on
    #: PATH under systemd -- see GitUvUpdater._resolve_uv_bin's fallback. Env PALMIMO_UV_BIN.
    uv_bin: str = DEFAULT_UV_BIN
    #: Whether UpdateRunner runs an apply/rollback job on a background thread (the real
    #: default) or inline before POST /update/apply|rollback returns. A test seam, not read
    #: from the environment, so tests can drive the fake updater synchronously.
    update_run_in_thread: bool = True
    #: How long UpdateRunner sleeps after persisting "restarting" and before calling
    #: SystemPort.restart_portal -- long enough for the HTTP response that triggered the
    #: restart to finish flushing before systemd kills this process. Tests set this to 0.
    update_restart_delay_seconds: float = 1.0
    #: Where installed apps live (design doc 2.1's apps/ tree). Env PALMIMO_APPS_DIR.
    apps_dir: Path = DEFAULT_APPS_DIR
    app_data_dir: Path = DEFAULT_APP_DATA_DIR
    app_data_trash_dir: Path = DEFAULT_APP_DATA_TRASH_DIR
    #: Where the secret value store / bindings / git credentials live. Env PALMIMO_SECRETS_DIR.
    secrets_dir: Path = DEFAULT_SECRETS_DIR
    #: Where a running app's env/argv.json live (tmpfiles.d, gone on reboot). Env PALMIMO_RUN_DIR.
    run_dir: Path = DEFAULT_RUN_DIR
    #: uv's UV_CACHE_DIR for app installs/updates -- distinct from the Portal's own uv cache.
    #: Env PALMIMO_UV_CACHE_DIR.
    uv_cache_dir: Path = DEFAULT_UV_CACHE_DIR
    #: owner/repo GET /platform checks for the realtime platform bundle (design doc 2.8).
    #: Env PALMIMO_PLATFORM_REPO.
    platform_repo: str = DEFAULT_PLATFORM_REPO
    public_catalog_url: str = DEFAULT_PUBLIC_CATALOG_URL
    #: The platform bundle version this Portal build requires (design doc 2.8) -- below this,
    #: install/start refuse with 409 platform_not_ready. Env PALMIMO_REQUIRED_PLATFORM_VERSION.
    required_platform_version: int = DEFAULT_REQUIRED_PLATFORM_VERSION
    #: sudo executable POST /platform/update's install.sh runs through -- the one place in the
    #: Portal that calls sudo (design doc 2.8). Env PALMIMO_SUDO_BIN.
    sudo_bin: str = DEFAULT_SUDO_BIN
    #: Where installed.json lives and where a fetched platform bundle is staged/cached for verify
    #: (design doc 2.8's /var/lib/palmimo/platform/). Env PALMIMO_PLATFORM_DIR.
    platform_dir: Path = DEFAULT_PLATFORM_DIR
    #: Whether AppsJobRunner runs an install/update/delete job on a background thread (the real
    #: default) or inline before the triggering request returns. A test seam, not read from the
    #: environment -- mirrors update_run_in_thread.
    apps_run_in_thread: bool = True
    #: Test seams for StartJobRunner and the startup sequence; not read from the environment.
    start_run_in_thread: bool = True
    startup_run_in_thread: bool = True
    #: Whether startup finalize starts an `autostart: true` app (design doc 2.5). A test seam,
    #: not read from the environment -- default True so a real device always attempts it.
    autostart_enabled: bool = True
    #: Whether the periodic scheduler (git update checks, catalog/platform-latest refresh --
    #: design doc 3.2/3.6) runs its background thread. A test seam, not read from the
    #: environment -- default True so a real device always runs it; tests set it False and
    #: drive `PeriodicScheduler.tick()` directly instead of racing a real thread.
    periodic_enabled: bool = True
    #: None starts on real adapters; fake sessions can opt in or drive tick() directly.
    wifi_setup_enabled: bool | None = None
    otelcol_bin: str = DEFAULT_OTELCOL_BIN
    otelcol_unit: str = DEFAULT_OTELCOL_UNIT
    otelcol_config_path: Path = DEFAULT_OTELCOL_CONFIG_PATH
    otelcol_status_path: Path = DEFAULT_OTELCOL_STATUS_PATH
    otelcol_health_url: str = DEFAULT_OTELCOL_HEALTH_URL
    telemetry_settings_path: Path | None = None
    telemetry_lock_path: Path | None = None
    telemetry_pending_path: Path | None = None
    telemetry_log_dir: Path = DEFAULT_TELEMETRY_LOG_DIR
    app_data_roots_valid: bool = field(init=False)

    def __post_init__(self) -> None:
        valid = False
        if self.app_data_dir.is_absolute() and self.app_data_trash_dir.is_absolute():
            try:
                data = self.app_data_dir.resolve()
                trash = self.app_data_trash_dir.resolve()
                protected = (
                    self.state_dir.resolve(),
                    self.secrets_dir.resolve(),
                    self.apps_dir.resolve(),
                    self.static_dir.resolve(),
                    self.portal_dir.resolve(),
                )
                valid = not _paths_overlap(data, trash) and not any(
                    _paths_overlap(root, directory) for root in (data, trash) for directory in protected
                )
            except (OSError, RuntimeError):
                valid = False
        object.__setattr__(self, "app_data_roots_valid", valid)
        if not valid:
            logger.warning(
                "apps: app data disabled: invalid data/trash roots %s and %s",
                self.app_data_dir,
                self.app_data_trash_dir,
            )


_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


def _env_flag(name: str) -> bool:
    """Report whether the environment variable ``name`` is set to a truthy value."""
    return os.environ.get(name, "").strip().lower() in _TRUTHY_ENV_VALUES


def get_settings() -> Settings:
    """Read :class:`Settings` from the process environment."""
    state_dir = Path(os.environ.get("PALMIMO_STATE_DIR", str(DEFAULT_STATE_DIR)))
    identity_file = Path(os.environ.get("PALMIMO_IDENTITY_FILE", str(DEFAULT_IDENTITY_FILE)))
    port_raw = os.environ.get("PALMIMO_PORT", str(DEFAULT_PORT))
    try:
        port = int(port_raw)
    except ValueError as error:
        raise ValueError(f"PALMIMO_PORT must be an integer, got {port_raw!r}") from error
    allowed_hosts_raw = os.environ.get("PALMIMO_ALLOWED_HOSTS", "")
    allowed_hosts = frozenset(host.strip() for host in allowed_hosts_raw.split(",") if host.strip())
    adapters_raw = os.environ.get("PALMIMO_ADAPTERS", "fake").strip().lower()
    if adapters_raw not in ("fake", "real"):
        raise ValueError(f"PALMIMO_ADAPTERS must be 'fake' or 'real', got {adapters_raw!r}")
    adapters: AdapterMode = adapters_raw  # type: ignore[assignment]
    enable_docs = _env_flag("PALMIMO_ENABLE_DOCS")
    portal_dir = Path(os.environ.get("PALMIMO_PORTAL_DIR", str(DEFAULT_PORTAL_DIR)))
    update_repo = os.environ.get("PALMIMO_UPDATE_REPO", DEFAULT_UPDATE_REPO)
    update_channel_raw = os.environ.get("PALMIMO_UPDATE_CHANNEL", DEFAULT_UPDATE_CHANNEL).strip().lower()
    if update_channel_raw not in ("stable", "prerelease"):
        logger.warning(
            "PALMIMO_UPDATE_CHANNEL=%r is not 'stable' or 'prerelease' -- falling back to 'stable'",
            update_channel_raw,
        )
        update_channel_raw = "stable"
    update_channel: UpdateChannel = update_channel_raw  # type: ignore[assignment]
    portal_unit = os.environ.get("PALMIMO_PORTAL_UNIT", DEFAULT_PORTAL_UNIT)
    uv_bin = os.environ.get("PALMIMO_UV_BIN", DEFAULT_UV_BIN)
    apps_dir = Path(os.environ.get("PALMIMO_APPS_DIR", str(DEFAULT_APPS_DIR)))
    secrets_dir = Path(os.environ.get("PALMIMO_SECRETS_DIR", str(DEFAULT_SECRETS_DIR)))
    run_dir = Path(os.environ.get("PALMIMO_RUN_DIR", str(DEFAULT_RUN_DIR)))
    uv_cache_dir = Path(os.environ.get("PALMIMO_UV_CACHE_DIR", str(DEFAULT_UV_CACHE_DIR)))
    platform_repo = os.environ.get("PALMIMO_PLATFORM_REPO", DEFAULT_PLATFORM_REPO)
    required_platform_version_raw = os.environ.get(
        "PALMIMO_REQUIRED_PLATFORM_VERSION", str(DEFAULT_REQUIRED_PLATFORM_VERSION)
    )
    try:
        required_platform_version = int(required_platform_version_raw)
    except ValueError as error:
        raise ValueError(
            f"PALMIMO_REQUIRED_PLATFORM_VERSION must be an integer, got {required_platform_version_raw!r}"
        ) from error
    sudo_bin = os.environ.get("PALMIMO_SUDO_BIN", DEFAULT_SUDO_BIN)
    platform_dir = Path(os.environ.get("PALMIMO_PLATFORM_DIR", str(DEFAULT_PLATFORM_DIR)))
    return Settings(
        otelcol_bin=os.environ.get("PALMIMO_OTELCOL_BIN", DEFAULT_OTELCOL_BIN),
        otelcol_unit=os.environ.get("PALMIMO_OTELCOL_UNIT", DEFAULT_OTELCOL_UNIT),
        otelcol_config_path=Path(os.environ.get("PALMIMO_OTELCOL_CONFIG_PATH", str(DEFAULT_OTELCOL_CONFIG_PATH))),
        otelcol_status_path=Path(os.environ.get("PALMIMO_OTELCOL_STATUS_PATH", str(DEFAULT_OTELCOL_STATUS_PATH))),
        otelcol_health_url=os.environ.get("PALMIMO_OTELCOL_HEALTH_URL", DEFAULT_OTELCOL_HEALTH_URL),
        telemetry_settings_path=Path(
            os.environ.get("PALMIMO_TELEMETRY_SETTINGS_PATH", str(state_dir / "telemetry.json"))
        ),
        telemetry_lock_path=Path(os.environ.get("PALMIMO_TELEMETRY_LOCK_PATH", str(state_dir / "telemetry.lock"))),
        telemetry_pending_path=Path(
            os.environ.get("PALMIMO_TELEMETRY_PENDING_PATH", str(state_dir / "telemetry.pending.json"))
        ),
        telemetry_log_dir=Path(os.environ.get("PALMIMO_TELEMETRY_LOG_DIR", str(DEFAULT_TELEMETRY_LOG_DIR))),
        state_dir=state_dir,
        port=port,
        identity_file=identity_file,
        wlan_interface=os.environ.get("PALMIMO_WLAN_INTERFACE", "wlan0"),
        allowed_hosts=allowed_hosts,
        adapters=adapters,
        enable_docs=enable_docs,
        wifi_setup_enabled=_env_flag("PALMIMO_WIFI_QR_SETUP") if "PALMIMO_WIFI_QR_SETUP" in os.environ else None,
        portal_dir=portal_dir,
        update_repo=update_repo,
        update_channel=update_channel,
        portal_unit=portal_unit,
        uv_bin=uv_bin,
        apps_dir=apps_dir,
        app_data_dir=Path(os.environ.get("PALMIMO_APP_DATA_DIR", str(DEFAULT_APP_DATA_DIR))),
        app_data_trash_dir=Path(os.environ.get("PALMIMO_APP_DATA_TRASH_DIR", str(DEFAULT_APP_DATA_TRASH_DIR))),
        secrets_dir=secrets_dir,
        run_dir=run_dir,
        uv_cache_dir=uv_cache_dir,
        platform_repo=platform_repo,
        public_catalog_url=os.environ.get("PALMIMO_PUBLIC_CATALOG_URL", DEFAULT_PUBLIC_CATALOG_URL),
        required_platform_version=required_platform_version,
        sudo_bin=sudo_bin,
        platform_dir=platform_dir,
    )
