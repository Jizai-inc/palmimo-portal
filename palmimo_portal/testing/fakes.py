"""In-memory fakes for every port, scriptable for tests.

``PALMIMO_ADAPTERS=fake`` (the default) wires these into the app instead of
the real adapters, so the whole use-case layer can be exercised — in tests
and in ``make dev`` on a machine with no D-Bus or ``authorized_keys`` file —
without touching real hardware or OS state.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import secrets
import shutil
import threading
import time
import uuid as uuid_module
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, BinaryIO, Literal

from palmimo_portal.core.auth import AUTH_LOCK_TIMEOUT_SECONDS
from palmimo_portal.core.platform_update import IDLE_PLATFORM_STATE
from palmimo_portal.core.secrets import normalize_host_owner, validate_secret_name, validate_secret_value
from palmimo_portal.core.sshkey import fingerprint_key, parse_authorized_key
from palmimo_portal.core.telemetry import TelemetryValidationError
from palmimo_portal.core.telemetry_files import (
    MAX_LINE_BYTES,
    MAX_RECORD_DEPTH,
    MAX_RECORD_FILES,
    MAX_TAIL_BYTES,
    validate_record_path,
)
from palmimo_portal.core.update import IDLE_UPDATE_STATE
from palmimo_portal.core.wifi_attempt_manager import WifiAttemptManager
from palmimo_portal.ports import (
    DISPLAY_ASSET_SOURCE_MEDIA_TYPES,
    IDENTITY_UNAVAILABLE,
    PREVIEW_MAX_BYTES,
    PREVIEW_MAX_COUNT,
    PREVIEW_TTL_SECONDS,
    AppAssetsStatus,
    AppDataEntry,
    AppDataPort,
    AppDataUsage,
    AppEnvironmentPort,
    AppRefKind,
    AppsLockTimeoutError,
    AppsState,
    AppsStateFileState,
    AppUnitPort,
    AuthAlreadyExistsError,
    AuthFileState,
    AuthLockTimeoutError,
    AuthState,
    ClockPort,
    ComitupServicePort,
    ConnectionState,
    DiskPort,
    DisplayAssetConversion,
    DisplayAssetConverterPort,
    DisplayAssetPreview,
    DisplayAssetPreviewsPort,
    DisplayAssetsStatus,
    DisplayBusyError,
    DisplayDesireResult,
    DisplayFirmwareNeed,
    DisplayFirmwareResult,
    DisplayFirmwareSelection,
    DisplayFirmwareState,
    DisplayProtocol,
    DisplaySyncPending,
    DisplaySyncPort,
    DisplaySyncResult,
    DuplicateKeyError,
    GitCommandError,
    GitCredentialRecord,
    GitPort,
    Identity,
    IdentityStore,
    IdentityUnavailable,
    InstalledVersion,
    JournalEntry,
    JournalInvocation,
    JournalPage,
    JournalPort,
    KeyNotFoundError,
    LastKeyError,
    NetworkPort,
    NotConnectedError,
    NotRegularFileError,
    PlatformBundleFetchError,
    PlatformBundleSource,
    PlatformCommandError,
    PlatformInstalled,
    PlatformLockTimeoutError,
    PlatformManifest,
    PlatformPort,
    PlatformUpdateState,
    PlatformVerifyDiff,
    PreemptedApp,
    PublicCatalogAsset,
    PublicCatalogCacheState,
    PublicCatalogSource,
    PublicCatalogSourceError,
    Release,
    ReleaseSource,
    ReleaseSourceError,
    RunDirPort,
    RunLockTimeoutError,
    SavedNetwork,
    SavedNetworkActiveError,
    SavedNetworkNotFoundError,
    SavedNetworkOrderError,
    SavedNetworkPort,
    SecretInUseError,
    SecretNotFoundError,
    SecretRecord,
    SecretsStore,
    SshKey,
    SshKeyPort,
    StandardAssetsPort,
    StateStore,
    SyncUnitPort,
    SystemPort,
    TelemetryConfigRejectedError,
    TelemetryFileInfo,
    TelemetryFileLine,
    TelemetryFileNotFoundError,
    TelemetryFileTail,
    TelemetryLauncherStatus,
    TelemetryPending,
    TelemetryUnitStatus,
    UnitStatus,
    UnknownSecretNameError,
    Updater,
    UpdateState,
    UpdateStepError,
    UvPort,
    WifiAttempt,
    WifiDeviceStatus,
    WifiNetwork,
    WifiProfile,
    WifiProfilePort,
    WifiQrUnitMissingError,
    WifiQrUnitStatus,
    WifiStatus,
)
from palmimo_portal.settings import DEFAULT_REQUIRED_PLATFORM_VERSION


@dataclass(kw_only=True)
class FakeNetworkPort(NetworkPort):
    """Scriptable comitup state with a shared infrastructure-profile store."""

    profiles: FakeWifiProfilePort = field(default_factory=lambda: FakeWifiProfilePort())
    known_profiles: Callable[[], bool]
    display_ssid: Callable[[str | None], str | None]
    status: WifiStatus = field(
        default_factory=lambda: WifiStatus(state=ConnectionState.UNPROVISIONED, ssid=None, ip_address=None)
    )
    scanned_networks: list[WifiNetwork] = field(default_factory=list)
    connect_calls: list[tuple[str, str]] = field(default_factory=list)
    #: SSIDs `forget_current` was asked to forget, including one recorded automatically by
    #: `connect` when already CONNECTED (mirrors ComitupNetworkPort's connect-while-connected rule).
    forget_calls: list[str | None] = field(default_factory=list)
    next_connect_result: WifiStatus | None = None
    raise_on_connect: Exception | None = None  #: makes `connect` raise instead of succeeding
    raise_on_forget: Exception | None = None  #: makes `forget_current` raise instead of succeeding
    raise_on_get_status: Exception | None = None  #: makes `get_status` raise instead of returning `status`
    raise_on_list_networks: Exception | None = None  #: like raise_on_get_status, for GET /wifi/networks

    def get_status(self) -> WifiStatus:
        if self.raise_on_get_status is not None:
            raise self.raise_on_get_status
        return replace(self.status, ssid=self.display_ssid(self.status.ssid))

    def list_networks(self) -> list[WifiNetwork]:
        if self.raise_on_list_networks is not None:
            raise self.raise_on_list_networks
        return list(self.scanned_networks)

    def has_known_networks(self) -> bool:
        return self.known_profiles()

    def connect(self, ssid: str, psk: str) -> None:
        if self.status.state is ConnectionState.CONNECTED:
            # Mirrors ComitupNetworkPort.connect: forget the current SSID first, or
            # comitup would short-circuit back to it.
            self.forget_current()
        self.connect_calls.append((ssid, psk))
        if self.raise_on_connect is not None:
            raise self.raise_on_connect
        FakeSavedNetworkPort(profiles=self.profiles).save(ssid, psk, first=True)
        if self.next_connect_result is not None:
            self.status = self.next_connect_result
        else:
            self.status = WifiStatus(state=ConnectionState.CONNECTING, ssid=ssid, ip_address=None)

    def forget_current(self) -> None:
        # Mirrors ComitupNetworkPort's fresh-read rule: raise rather than pretend to forget
        # when nothing is connected -- the real adapter would otherwise delete comitup's
        # own hotspot profile instead.
        if self.status.state is not ConnectionState.CONNECTED:
            raise NotConnectedError(f"fake network port is not CONNECTED (state={self.status.state!r})")
        current_ssid = self.status.ssid
        self.forget_calls.append(current_ssid)
        if self.raise_on_forget is not None:
            raise self.raise_on_forget
        if current_ssid is not None:
            for profile in self.profiles.list_profiles():
                if profile.ssid.decode("utf-8", errors="replace") == current_ssid:
                    self.profiles.delete_profile(profile.uuid)
        next_state = ConnectionState.CONNECTING if self.profiles.list_profiles() else ConnectionState.UNPROVISIONED
        self.status = WifiStatus(state=next_state, ssid=None, ip_address=None)


@dataclass
class FakeSavedNetworkPort(SavedNetworkPort):
    profiles: FakeWifiProfilePort = field(default_factory=lambda: FakeWifiProfilePort())
    activate_calls: list[str] = field(default_factory=list)
    raise_on_call: Exception | None = None

    def _check(self) -> None:
        if self.raise_on_call is not None:
            raise self.raise_on_call

    @property
    def saved(self) -> list[str]:
        return [p.ssid for p in self.list_saved()]

    @saved.setter
    def saved(self, ssids: list[str]) -> None:
        self.profiles.profiles.clear()
        self.profiles.psks.clear()
        for ssid in ssids:
            self.save(ssid, "", first=False)

    @property
    def psks(self) -> dict[str, str]:
        return {
            p.ssid.decode("utf-8", errors="replace"): self.profiles.psks[p.uuid] for p in self.profiles.list_profiles()
        }

    @property
    def active(self) -> str | None:
        return next(
            (
                p.ssid.decode("utf-8", errors="replace")
                for p in self.profiles.list_profiles()
                if p.uuid == self.profiles.device.active_uuid
            ),
            None,
        )

    @active.setter
    def active(self, ssid: str) -> None:
        self.profiles.device = WifiDeviceStatus(100, self._find(ssid).uuid)

    def _find(self, ssid: str) -> WifiProfile:
        for profile in sorted(self.profiles.list_profiles(), key=lambda p: -p.priority):
            if profile.ssid.decode("utf-8", errors="replace") == ssid:
                return profile
        raise SavedNetworkNotFoundError(ssid)

    def list_saved(self) -> list[SavedNetwork]:
        self._check()
        listed: dict[str, SavedNetwork] = {}
        for profile in sorted(self.profiles.list_profiles(), key=lambda p: -p.priority):
            ssid = profile.ssid.decode("utf-8", errors="replace")
            listed.setdefault(
                ssid, SavedNetwork(ssid, profile.priority, profile.uuid == self.profiles.device.active_uuid)
            )
        return list(listed.values())

    def save(self, ssid: str, psk: str, *, first: bool) -> None:
        self._check()
        profiles = self.profiles.list_profiles()
        try:
            profile = self._find(ssid)
        except SavedNetworkNotFoundError:
            priority = (
                min(max((p.priority for p in profiles), default=0) + 1, 999)
                if first
                else max(min((p.priority for p in profiles), default=1) - 1, -999)
            )
            self.profiles.add_profile(ssid.encode(), psk, name=ssid, priority=priority, user_data={})
        else:
            self.profiles.psks[profile.uuid] = psk
            if first:
                self.profiles.update_profile(
                    profile.uuid,
                    priority=min(max((p.priority for p in profiles if p.uuid != profile.uuid), default=0) + 1, 999),
                )

    def delete(self, ssid: str) -> None:
        self._check()
        profiles = [p for p in self.profiles.list_profiles() if p.ssid.decode("utf-8", errors="replace") == ssid]
        if not profiles:
            raise SavedNetworkNotFoundError(ssid)
        if any(p.uuid == self.profiles.device.active_uuid for p in profiles):
            raise SavedNetworkActiveError(ssid)
        for profile in profiles:
            self.profiles.delete_profile(profile.uuid)

    def reorder(self, ssids: list[str]) -> None:
        self._check()
        if len(ssids) != len(set(ssids)) or set(ssids) != set(self.saved):
            raise SavedNetworkOrderError
        for profile in self.profiles.list_profiles():
            self.profiles.update_profile(
                profile.uuid, priority=len(ssids) - ssids.index(profile.ssid.decode("utf-8", errors="replace"))
            )

    def activate(self, ssid: str) -> None:
        self._check()
        self.profiles.device = WifiDeviceStatus(100, self._find(ssid).uuid)
        self.activate_calls.append(ssid)


@dataclass
class FakeSystemPort(SystemPort):
    """Records reboot/shutdown calls instead of touching the real machine."""

    reboot_calls: int = 0
    shutdown_calls: int = 0
    restart_calls: int = 0
    raise_on_reboot: Exception | None = None  #: makes `reboot` raise instead of succeeding
    raise_on_shutdown: Exception | None = None  #: like raise_on_reboot, for POST /system/shutdown
    raise_on_restart_portal: Exception | None = None  #: makes `restart_portal` raise instead of succeeding

    def reboot(self) -> None:
        if self.raise_on_reboot is not None:
            raise self.raise_on_reboot
        self.reboot_calls += 1

    def shutdown(self) -> None:
        if self.raise_on_shutdown is not None:
            raise self.raise_on_shutdown
        self.shutdown_calls += 1

    def restart_portal(self) -> None:
        if self.raise_on_restart_portal is not None:
            raise self.raise_on_restart_portal
        self.restart_calls += 1


@dataclass
class FakeSshKeyPort(SshKeyPort):
    """In-memory :class:`SshKeyPort`, keyed by fingerprint."""

    _keys: dict[str, SshKey] = field(default_factory=dict)
    _raw: dict[str, str] = field(default_factory=dict)

    def list_keys(self) -> list[SshKey]:
        return list(self._keys.values())

    def add_key(self, public_key: str) -> SshKey:
        key_type, comment = parse_authorized_key(public_key)
        fingerprint = fingerprint_key(public_key.strip())
        if fingerprint in self._keys:
            raise DuplicateKeyError(fingerprint)
        key = SshKey(fingerprint=fingerprint, key_type=key_type, comment=comment)
        self._keys[fingerprint] = key
        self._raw[fingerprint] = public_key
        return key

    def delete_key(self, fingerprint: str, *, allow_last: bool = False) -> None:
        if fingerprint not in self._keys:
            raise KeyNotFoundError(fingerprint)
        if len(self._keys) == 1 and not allow_last:
            raise LastKeyError(fingerprint)
        del self._keys[fingerprint]
        del self._raw[fingerprint]


@dataclass
class FakeStateStore(StateStore):
    """In-memory :class:`StateStore`.

    ``auth_corrupt`` is a test-only scripting hook that puts the store into
    :attr:`~palmimo_portal.ports.AuthFileState.CORRUPT` without a real,
    unparseable file on disk -- the real adapter
    (:class:`~palmimo_portal.adapters.state.JsonFileStateStore`) derives the
    same state from ``auth.json``'s actual contents.
    """

    _auth: AuthState | None = None
    _last_attempt: WifiAttempt | None = None
    _checklist_dismissed: bool = False
    auth_corrupt: bool = False
    #: Exercises POST /auth/reset's failure path (the reset rate-limit budget must not be
    #: spent when the delete itself fails).
    raise_on_delete_auth: Exception | None = None
    _initial_signing_key: str | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _update_state: UpdateState = field(default_factory=lambda: IDLE_UPDATE_STATE)
    #: Exercises a disk-full write failure (e.g. POST /update/apply returning 500 and
    #: persisting nothing).
    raise_on_write_update_state: Exception | None = None
    _apps_state: AppsState = field(default_factory=AppsState)
    #: Test-only scripting hook, mirroring `auth_corrupt`: puts apps.json into
    #: AppsStateFileState.CORRUPT without a real unparseable file on disk.
    apps_state_corrupt: bool = False
    apps_state_legacy: bool = False
    _apps_state_written: bool = field(default=False, init=False, repr=False)
    _apps_state_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _apps_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _run_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _platform_update_state: PlatformUpdateState = field(default_factory=lambda: IDLE_PLATFORM_STATE)
    _platform_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _public_catalog_cache: PublicCatalogCacheState = field(default_factory=PublicCatalogCacheState)

    def read_auth(self) -> AuthState | None:
        if self.auth_corrupt:
            return None
        return self._auth

    def auth_state(self) -> AuthFileState:
        if self.auth_corrupt:
            return AuthFileState.CORRUPT
        return AuthFileState.PRESENT if self._auth is not None else AuthFileState.ABSENT

    def create_auth(self, state: AuthState) -> None:
        if self._auth is not None or self.auth_corrupt:
            raise AuthAlreadyExistsError()
        self._auth = state

    def write_auth(self, state: AuthState) -> None:
        self._auth = state
        self.auth_corrupt = False

    def delete_auth(self) -> None:
        with self.lock_auth():
            if self.raise_on_delete_auth is not None:
                raise self.raise_on_delete_auth
            self._auth = None
            self.auth_corrupt = False
            if self._initial_signing_key is not None:
                self._initial_signing_key = secrets.token_urlsafe(32)

    def read_last_wifi_attempt(self) -> WifiAttempt | None:
        return self._last_attempt

    def write_last_wifi_attempt(self, attempt: WifiAttempt) -> None:
        self._last_attempt = attempt

    def read_checklist_dismissed(self) -> bool:
        return self._checklist_dismissed

    def write_checklist_dismissed(self, dismissed: bool) -> None:
        self._checklist_dismissed = dismissed

    def read_or_create_initial_signing_key(self) -> str:
        if self._initial_signing_key is None:
            self._initial_signing_key = secrets.token_urlsafe(32)
        return self._initial_signing_key

    def discard_initial_signing_key(self) -> None:
        self._initial_signing_key = None

    @contextlib.contextmanager
    def lock_auth(self) -> Iterator[None]:
        """Bounded `threading.Lock` stand-in for the real adapter's bounded `flock`.

        Mirrors JsonFileStateStore.lock_auth's bounded-wait semantics (same timeout, same
        exception on timeout).
        """
        acquired = self._lock.acquire(timeout=AUTH_LOCK_TIMEOUT_SECONDS)
        if not acquired:
            raise AuthLockTimeoutError()
        try:
            yield
        finally:
            self._lock.release()

    def read_update_state(self) -> UpdateState:
        return self._update_state

    def write_update_state(self, state: UpdateState) -> None:
        if self.raise_on_write_update_state is not None:
            raise self.raise_on_write_update_state
        self._update_state = state

    def read_apps_state(self) -> AppsState:
        return self.read_apps_state_with_status()[0]

    def apps_state_file_state(self) -> AppsStateFileState:
        return self.read_apps_state_with_status()[1]

    def read_apps_state_with_status(self) -> tuple[AppsState, AppsStateFileState]:
        if self.apps_state_corrupt:
            return AppsState(), AppsStateFileState.CORRUPT
        if self.apps_state_legacy:
            return AppsState(), AppsStateFileState.LEGACY
        status = AppsStateFileState.PRESENT if self._apps_state_written else AppsStateFileState.ABSENT
        return self._apps_state, status

    def write_apps_state(self, state: AppsState) -> None:
        self._apps_state = state
        self._apps_state_written = True
        self.apps_state_corrupt = False
        self.apps_state_legacy = False

    def update_apps_state(self, fn: Callable[[AppsState], AppsState]) -> AppsState:
        with self._apps_state_lock:
            state = fn(self.read_apps_state())
            self.write_apps_state(state)
            return state

    @contextlib.contextmanager
    def lock_apps(self) -> Iterator[None]:
        """Non-blocking `threading.Lock` stand-in, mirroring the real adapter's non-blocking `flock`."""
        if not self._apps_lock.acquire(blocking=False):
            raise AppsLockTimeoutError()
        try:
            yield
        finally:
            self._apps_lock.release()

    @contextlib.contextmanager
    def lock_run(self, timeout_s: float = 0.0) -> Iterator[None]:
        """Non-blocking `threading.Lock` stand-in, mirroring the real adapter's non-blocking `flock`."""
        if not self._run_lock.acquire(timeout=timeout_s):
            raise RunLockTimeoutError()
        try:
            yield
        finally:
            self._run_lock.release()

    _display_sync: DisplaySyncPending | None = None

    def read_display_sync(self) -> DisplaySyncPending | None:
        return self._display_sync

    def write_display_sync(self, pending: DisplaySyncPending | None) -> None:
        self._display_sync = pending

    _preempted_app: PreemptedApp | None = None

    def read_preempted_app(self) -> PreemptedApp | None:
        return self._preempted_app

    def write_preempted_app(self, record: PreemptedApp | None) -> None:
        self._preempted_app = record

    def read_platform_update_state(self) -> PlatformUpdateState:
        return self._platform_update_state

    def write_platform_update_state(self, state: PlatformUpdateState) -> None:
        self._platform_update_state = state

    @contextlib.contextmanager
    def lock_platform(self) -> Iterator[None]:
        """Non-blocking `threading.Lock` stand-in, mirroring the real adapter's non-blocking `flock`."""
        if not self._platform_lock.acquire(blocking=False):
            raise PlatformLockTimeoutError()
        try:
            yield
        finally:
            self._platform_lock.release()

    def read_public_catalog_cache(self) -> PublicCatalogCacheState:
        return self._public_catalog_cache

    def write_public_catalog_cache(self, state: PublicCatalogCacheState) -> None:
        self._public_catalog_cache = state


@dataclass
class FakeIdentityStore(IdentityStore):
    """Scriptable :class:`IdentityStore`. No identity (DIY/open-setup) by default.

    A test wanting an identity-carrying device sets ``identity`` directly. ``unavailable``
    simulates a transient read failure (e.g. `/boot/firmware` not mounted yet) without a real
    unreadable file on disk -- the real adapter derives the same state from an actual `OSError`.
    """

    identity: Identity | None = None
    unavailable: bool = False

    def read_identity(self) -> Identity | IdentityUnavailable | None:
        if self.unavailable:
            return IDENTITY_UNAVAILABLE
        return self.identity

    def read_identity_uncached(self) -> Identity | IdentityUnavailable | None:
        """Mirrors :meth:`read_identity` -- this fake holds no cache to bypass.

        Exists only to satisfy the full :class:`IdentityStore` protocol; the real cache
        distinction is exercised against `FileIdentityStore` in `tests/test_identity_adapter.py`.
        """
        return self.read_identity()


@dataclass
class FakeReleaseSource(ReleaseSource):
    """Scriptable :class:`ReleaseSource`. Reports no release by default (mirrors ``no_release``)."""

    latest: Release | None = None
    #: Exercises POST /update/check's ReleaseSourceError mapping.
    raise_on_fetch: Exception | None = None
    fetch_calls: int = field(default=0, init=False, repr=False)

    def fetch_latest(self) -> Release:
        self.fetch_calls += 1
        if self.raise_on_fetch is not None:
            raise self.raise_on_fetch
        if self.latest is None:
            raise ReleaseSourceError("no_release", "fake release source has no configured release")
        return self.latest


@dataclass
class FakeUpdater(Updater):
    """Scriptable :class:`Updater`. Reports an untagged checkout by default."""

    installed_version: InstalledVersion = field(default_factory=lambda: InstalledVersion(tag=None, commit="abc123"))
    steps: tuple[str, ...] = ("fetch", "assets", "checkout", "sync", "install-assets")
    fail_at_step: str | None = None  #: when set to one of `steps`, `apply` raises UpdateStepError there
    fail_message: str = "boom"
    apply_calls: list[str] = field(default_factory=list)  #: every tag `apply` was called with, in order

    def installed(self) -> InstalledVersion:
        return self.installed_version

    def apply(self, tag: str, on_step: Callable[[str], None]) -> None:
        self.apply_calls.append(tag)
        for step in self.steps:
            on_step(step)
            if step == self.fail_at_step:
                raise UpdateStepError(step, self.fail_message)
        self.installed_version = InstalledVersion(tag=tag, commit=self.installed_version.commit)


@dataclass
class FakePlatformPort(PlatformPort):
    """Scriptable :class:`PlatformPort`. Records every call so a test can assert none happened.

    Reports the required platform version installed and clean by default -- matches
    ``Settings.required_platform_version``'s own default, so every
    pre-existing test that never mentions the platform channel (app
    install/start, autostart, ...) keeps seeing ``platform_ready`` as
    ``True`` without opting in.
    """

    installed: PlatformInstalled | None = field(
        default_factory=lambda: PlatformInstalled(
            version=DEFAULT_REQUIRED_PLATFORM_VERSION, installed_at="2026-01-01T00:00:00Z", bundle_sha256="0" * 64
        )
    )
    verify_diffs: list[PlatformVerifyDiff] = field(default_factory=list)
    fail_on: str | None = None  #: "verify" / "install" / "record" -- makes that call raise
    fail_message: str = "boom"
    verify_calls: list[Path] = field(default_factory=list)
    install_calls: list[Path] = field(default_factory=list)
    record_calls: list[tuple[Path, str]] = field(default_factory=list)
    #: What `record` sets `installed.version` to -- a test sets this before triggering the job.
    next_version: int | None = None

    boot_id: str | None = None
    display_firmware_available: bool = True
    display_firmware_result: DisplayFirmwareResult = field(
        default_factory=lambda: DisplayFirmwareResult(result="current")
    )
    display_firmware_state: DisplayFirmwareState | None = None
    display_firmware_calls: int = 0

    display_firmware_selection: DisplayFirmwareSelection | None = None
    desire_display_firmware_calls: list[tuple[DisplayProtocol, str]] = field(default_factory=list)
    display_sync_result: DisplaySyncResult = field(default_factory=lambda: DisplaySyncResult("synced", (), (), None))
    sync_display_assets_calls: list[str | None] = field(default_factory=list)
    display_assets: DisplayAssetsStatus = field(default_factory=lambda: DisplayAssetsStatus(6_275_072, (), {}, ()))
    replace_display_assets_calls: list[tuple[str, Path]] = field(default_factory=list)
    uninstall_display_assets_calls: list[str] = field(default_factory=list)
    override_display_asset_calls: list[tuple[str, Path | None]] = field(default_factory=list)
    display_assets_status_calls: int = 0
    _asset_replacements: int = 0
    display_error: Exception | None = None

    def read_display_firmware_selection(self) -> DisplayFirmwareSelection | None:
        return self.display_firmware_selection

    def desire_display_firmware(
        self, protocol: DisplayProtocol, by: Literal["app-start", "initial"]
    ) -> DisplayDesireResult:
        self.desire_display_firmware_calls.append((protocol, by))
        if self.display_error is not None:
            raise self.display_error
        selection = DisplayFirmwareSelection(protocol, by)
        changed = selection != self.display_firmware_selection
        self.display_firmware_selection = selection
        return DisplayDesireResult(protocol, changed)

    def sync_display_assets(self, app_id: str | None) -> DisplaySyncResult:
        self.sync_display_assets_calls.append(app_id)
        if self.display_error is not None:
            raise self.display_error
        return self.display_sync_result

    def replace_display_assets(self, app_id: str, directory: Path) -> str:
        self.replace_display_assets_calls.append((app_id, directory))
        if self.display_error is not None:
            raise self.display_error
        files = sorted(directory.glob("*.bin"))
        if not files:
            self.display_assets.apps.pop(app_id, None)
            return "fake-empty-set"
        self._asset_replacements += 1
        digest = f"fake-asset-set-{self._asset_replacements}"
        sizes = [(path.stat().st_size + 4095) // 4096 * 4096 for path in files]
        self.display_assets.apps[app_id] = AppAssetsStatus(
            sum(sizes), max(sizes), tuple(path.stem for path in files), digest
        )
        return digest

    def uninstall_display_assets(self, app_id: str) -> None:
        self.uninstall_display_assets_calls.append(app_id)
        if self.display_error is not None:
            raise self.display_error
        self.display_assets.apps.pop(app_id, None)

    def override_display_asset(self, name: str, bin_path: Path | None) -> None:
        self.override_display_asset_calls.append((name, bin_path))
        if self.display_error is not None:
            raise self.display_error

    def display_assets_status(self) -> DisplayAssetsStatus:
        self.display_assets_status_calls += 1
        if self.display_error is not None:
            raise self.display_error
        return self.display_assets

    def read_boot_id(self) -> str | None:
        return self.boot_id

    def has_display_firmware_tool(self) -> bool:
        return self.display_firmware_available

    def ensure_display_firmware(self) -> DisplayFirmwareResult:
        self.display_firmware_calls += 1
        if self.fail_on == "display_firmware":
            raise PlatformCommandError("display_firmware", self.fail_message)
        return self.display_firmware_result

    def read_display_firmware_state(self) -> DisplayFirmwareState | None:
        return self.display_firmware_state

    def read_installed(self) -> PlatformInstalled | None:
        return self.installed

    def verify(self, bundle_dir: Path) -> list[PlatformVerifyDiff]:
        self.verify_calls.append(bundle_dir)
        if self.fail_on == "verify":
            raise PlatformCommandError("verify", self.fail_message)
        return list(self.verify_diffs)

    def install(self, bundle_dir: Path) -> None:
        self.install_calls.append(bundle_dir)
        if self.fail_on == "install":
            raise PlatformCommandError("install", self.fail_message)

    def record(self, bundle_dir: Path, sha: str) -> None:
        self.record_calls.append((bundle_dir, sha))
        if self.fail_on == "record":
            raise PlatformCommandError("record", self.fail_message)
        self.installed = PlatformInstalled(
            version=self.next_version or 0, installed_at="2026-01-01T00:00:00Z", bundle_sha256=sha
        )


@dataclass
class FakeAppEnvironmentPort(AppEnvironmentPort):
    files: AppEnvironmentPort
    display_firmware_need: DisplayFirmwareNeed = "none"
    needs: dict[Path, DisplayFirmwareNeed] = field(default_factory=dict)
    calls: list[Path] = field(default_factory=list)
    asset_sources: dict[tuple[Path, str], tuple[bytes, str]] = field(default_factory=dict)

    def check_project_directory(self, path: Path, *, root: Path) -> None:
        self.files.check_project_directory(path, root=root)

    def read_project_file(self, path: Path, *, root: Path, limit: int | None = None) -> bytes:
        return self.files.read_project_file(path, root=root, limit=limit)

    def read_project_asset(
        self, project_dir: Path, path: str, limit: int, *, root: Path | None = None, max_size: int | None = None
    ) -> bytes:
        return self.files.read_project_asset(project_dir, path, limit, root=root, max_size=max_size)

    def copy_project_asset(self, project_dir: Path, path: str, target: Path, *, root: Path | None = None) -> None:
        self.files.copy_project_asset(project_dir, path, target, root=root)

    def read_asset_source(self, project_dir: Path, path: str, *, root: Path | None = None) -> tuple[bytes, str] | None:
        return self.asset_sources.get((project_dir, path))

    def read_display_firmware_need(
        self, venv: Path, *, strict: bool = False, root: Path | None = None, require_venv: bool = False
    ) -> DisplayFirmwareNeed:
        if require_venv:
            self.files.check_project_directory(venv, root=venv if root is None else root)
        self.calls.append(venv)
        return self.needs.get(venv, self.display_firmware_need)


@dataclass
class FakeDisplayAssetConverterPort(DisplayAssetConverterPort):
    result: DisplayAssetConversion = field(
        default_factory=lambda: DisplayAssetConversion(True, "vector", 0, "00000000", {}, (), ())
    )
    content: bytes = b""
    convert_calls: list[tuple[Path, Path]] = field(default_factory=list)
    inspect_calls: list[Path] = field(default_factory=list)
    error: Exception | None = None

    def convert(self, src: Path, dst: Path, *, max_output_bytes: int | None = None) -> DisplayAssetConversion:
        result = self.convert_in_memory(src, dst)
        if result.ok:
            if max_output_bytes is not None and len(self.content) > max_output_bytes:
                raise DisplayBusyError()
            dst.write_bytes(self.content)
        return result

    def convert_in_memory(self, src: Path, dst: Path) -> DisplayAssetConversion:
        self.convert_calls.append((src, dst))
        if self.error is not None:
            raise self.error
        return self.result

    def inspect(self, path: Path) -> DisplayAssetConversion:
        self.inspect_calls.append(path)
        if self.error is not None:
            raise self.error
        return self.result


@dataclass
class FakeDisplayAssetPreviews(DisplayAssetPreviewsPort):
    converter: FakeDisplayAssetConverterPort
    monotonic: Callable[[], float]
    _entries: dict[str, tuple[DisplayAssetPreview, float, bytes, bytes]] = field(default_factory=dict, init=False)
    _originals: dict[str, tuple[bytes, str]] = field(default_factory=dict, init=False)
    _leased: dict[str, int] = field(default_factory=dict, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    _conversion_slots: threading.BoundedSemaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(2), init=False
    )

    def startup(self) -> None:
        pass

    def shutdown(self) -> None:
        pass

    def create(self, name: str, content: bytes, suffix: str) -> DisplayAssetPreview:
        if not self._conversion_slots.acquire(blocking=False):
            raise DisplayBusyError()
        try:
            return self._create(name, content, suffix)
        finally:
            self._conversion_slots.release()

    def _create(self, name: str, content: bytes, suffix: str) -> DisplayAssetPreview:
        token = secrets.token_hex(16)
        path = Path("display-previews") / f"{token}.bin"
        source = path.with_suffix(suffix.lower())
        conversion = self.converter.convert_in_memory(source, path)
        preview = DisplayAssetPreview(token, name, path, conversion, source)
        if conversion.ok:
            converted = self.converter.content
            size = len(converted) + len(content)
            if size > PREVIEW_MAX_BYTES:
                raise DisplayBusyError()
            with self._lock:
                self._make_room(size)
                self._entries[token] = (preview, self.monotonic() + PREVIEW_TTL_SECONDS, converted, content)
        return preview

    def _make_room(self, size: int) -> None:
        now = self.monotonic()
        for key, (_, deadline, _, _) in tuple(self._entries.items()):
            if deadline <= now and key not in self._leased:
                del self._entries[key]
        while len(self._entries) >= PREVIEW_MAX_COUNT or (
            size + sum(len(converted) + len(source) for _, _, converted, source in self._entries.values())
            > PREVIEW_MAX_BYTES
        ):
            oldest = next((token for token in self._entries if token not in self._leased), None)
            if oldest is None:
                raise DisplayBusyError()
            del self._entries[oldest]

    @contextlib.contextmanager
    def open(self, name: str, token: str) -> Iterator[DisplayAssetPreview | None]:
        preview = None
        with self._lock:
            entry = self._entries.get(token)
            if entry is not None and entry[1] > self.monotonic() and entry[0].name == name:
                preview = entry[0]
                self._leased[token] = self._leased.get(token, 0) + 1
        try:
            yield preview
        finally:
            if preview is not None:
                with self._lock:
                    self._leased[token] -= 1
                    if not self._leased[token]:
                        del self._leased[token]
                        if self._entries[token][1] <= self.monotonic():
                            del self._entries[token]

    def delete(self, token: str) -> None:
        with self._lock:
            if token not in self._leased:
                self._entries.pop(token, None)

    def read_bytes(self, path: Path) -> bytes:
        with self._lock:
            return self._entries[path.stem][2]

    @contextlib.contextmanager
    def save_original(self, name: str, preview: DisplayAssetPreview) -> Iterator[None]:
        with self._lock:
            content = self._entries[preview.token][3]
        media_type = DISPLAY_ASSET_SOURCE_MEDIA_TYPES[preview.source_path.suffix]
        yield
        with self._lock:
            self._originals[name] = content, media_type

    def delete_original(self, name: str) -> None:
        with self._lock:
            self._originals.pop(name, None)

    def read_original(self, name: str) -> tuple[bytes, str] | None:
        with self._lock:
            return self._originals.get(name)


@dataclass
class FakeStandardAssetsPort(StandardAssetsPort):
    names: tuple[str, ...] = ("happy", "sad")
    sources: dict[str, bytes] = field(default_factory=dict)
    catalog: dict[str, Any] = field(
        default_factory=lambda: {
            "schema": 1,
            "assets": [
                {
                    "id": "palmimo/happy",
                    "description": "A happy face",
                    "tags": [],
                    "params": {},
                    "translations": {"ja": {"description": "A translated happy face"}},
                }
            ],
        }
    )

    def list_standard_names(self) -> tuple[str, ...]:
        return self.names

    def read_catalog(self) -> dict[str, Any]:
        return self.catalog

    def read_source(self, name: str) -> bytes | None:
        return self.sources.get(name)


@dataclass
class FakeDisplaySyncService(DisplaySyncPort):
    platform: PlatformPort
    state: StateStore
    _running: bool = False

    @property
    def running(self) -> bool:
        return self._running

    def pending(self) -> DisplaySyncPending | None:
        return self.state.read_display_sync()

    def sync(self, app_id: str | None = None) -> DisplaySyncResult:
        with self.state.lock_apps(), self.state.lock_run():
            return self.sync_locked(app_id)

    def sync_locked(self, app_id: str | None = None) -> DisplaySyncResult:
        self._running = True
        try:
            result = self.platform.sync_display_assets(app_id)
            if result.result == "synced":
                self.state.write_display_sync(None)
            elif result.result == "busy":
                self.state.write_display_sync(DisplaySyncPending(True, result.reason, self.platform.read_boot_id()))
            return result
        finally:
            self._running = False


@dataclass
class FakePlatformBundleSource(PlatformBundleSource):
    """Scriptable :class:`PlatformBundleSource`. Writes a minimal fake bundle (``install.sh`` + ``manifest.json``)."""

    manifest: dict[str, Any] = field(default_factory=dict)
    sha: str = "0" * 64
    fail_on: str | None = None  #: "fetch" / "verify_sha" / "extract" -- makes fetch raise there
    fail_message: str = "boom"
    fetch_calls: list[str] = field(default_factory=list)
    #: The ``.manifest.json`` asset's content, keyed same as `manifest` -- `None` (the default)
    #: simulates an older `palmimo-image` release with no manifest asset published yet, so
    #: `fetch_latest_manifest` raises and the caller falls back to `fetch`.
    manifest_asset: dict[str, Any] | None = None
    fetch_manifest_calls: list[str] = field(default_factory=list)

    def fetch_latest_manifest(self, tag: str) -> PlatformManifest:
        self.fetch_manifest_calls.append(tag)
        if self.manifest_asset is None:
            raise PlatformBundleFetchError("fetch_manifest", "no manifest asset configured")
        data = self.manifest_asset
        return PlatformManifest(
            version=int(data["version"]),
            requires_portal=str(data["requires_portal"]),
            restart_portal=bool(data["restart_portal"]),
            summary=str(data["summary"]),
            reflash_required=bool(data.get("reflash_required", False)),
        )

    def fetch(self, tag: str, dest_dir: Path, on_step: Callable[[str], None]) -> tuple[Path, str]:
        self.fetch_calls.append(tag)
        for step in ("fetch", "verify_sha", "extract"):
            on_step(step)
            if step == self.fail_on:
                raise PlatformBundleFetchError(step, self.fail_message)
        bundle_dir = dest_dir / "staging"
        bundle_dir.mkdir(parents=True, exist_ok=True)
        (bundle_dir / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (bundle_dir / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")
        return bundle_dir, self.sha


@dataclass
class FakeSecretsStore(SecretsStore):
    """In-memory :class:`SecretsStore`, enforcing the same name/value rules as the real adapter."""

    _values: dict[str, tuple[str, float]] = field(default_factory=dict)
    _bindings: dict[str, dict[str, str]] = field(default_factory=dict)
    _git_credentials: dict[str, tuple[str, float]] = field(default_factory=dict)
    #: host_owner -> (rejected_at, rejected_status), mirroring the real adapter's persisted fields.
    _git_credential_rejections: dict[str, tuple[float, int]] = field(default_factory=dict)
    clock: Callable[[], float] = field(default=time.time)

    def list_secrets(self) -> list[SecretRecord]:
        return [SecretRecord(name=name, updated_at=updated_at) for name, (_, updated_at) in self._values.items()]

    def set_secret(self, name: str, value: str) -> None:
        validate_secret_name(name)
        validate_secret_value(value)
        self._values[name] = (value, self.clock())

    def get_secret_value(self, name: str) -> str | None:
        entry = self._values.get(name)
        return entry[0] if entry is not None else None

    def delete_secret(self, name: str) -> None:
        if name not in self._values:
            raise SecretNotFoundError(name)
        users = self.bindings_using(name)
        if users:
            raise SecretInUseError(users)
        del self._values[name]

    def read_bindings(self, app: str) -> dict[str, str]:
        return dict(self._bindings.get(app, {}))

    def write_bindings(self, app: str, bindings: dict[str, str]) -> None:
        unknown = sorted(set(bindings.values()) - set(self._values))
        if unknown:
            raise UnknownSecretNameError(f"unregistered secret name(s): {unknown}")
        self._bindings[app] = dict(bindings)

    def prune_bindings(self, app: str, requests: Collection[str]) -> None:
        bindings = self._bindings.get(app, {})
        kept = {name: secret for name, secret in bindings.items() if name in requests}
        if kept != bindings:
            self._bindings[app] = kept

    def delete_bindings(self, app: str) -> None:
        self._bindings.pop(app, None)

    def bindings_using(self, secret_name: str) -> list[tuple[str, str]]:
        return [
            (app, request_name)
            for app, app_bindings in self._bindings.items()
            for request_name, store_name in app_bindings.items()
            if store_name == secret_name
        ]

    def list_git_credentials(self) -> list[GitCredentialRecord]:
        records = []
        normalized = {
            normalize_host_owner(host_owner): (host_owner, entry) for host_owner, entry in self._git_credentials.items()
        }
        for host_owner, (stored_key, (_, updated_at)) in normalized.items():
            rejection = self._git_credential_rejections.get(stored_key)
            records.append(
                GitCredentialRecord(
                    host_owner=host_owner,
                    updated_at=updated_at,
                    rejected_at=rejection[0] if rejection is not None else None,
                    rejected_status=rejection[1] if rejection is not None else None,
                )
            )
        return records

    def set_git_credential(self, host_owner: str, token: str) -> None:
        host_owner = normalize_host_owner(host_owner)
        validate_secret_value(token)
        for key in list(self._git_credentials):
            if normalize_host_owner(key) == host_owner and key != host_owner:
                self._git_credentials.pop(key)
                self._git_credential_rejections.pop(key, None)
        self._git_credentials[host_owner] = (token, self.clock())
        self._git_credential_rejections.pop(host_owner, None)

    def get_git_credential(self, host_owner: str) -> str | None:
        host_owner = normalize_host_owner(host_owner)
        entry = next(
            (entry for key, entry in self._git_credentials.items() if normalize_host_owner(key) == host_owner), None
        )
        return entry[0] if entry is not None else None

    def delete_git_credential(self, host_owner: str) -> None:
        host_owner = normalize_host_owner(host_owner)
        for key in [key for key in self._git_credentials if normalize_host_owner(key) == host_owner]:
            self._git_credentials.pop(key)
            self._git_credential_rejections.pop(key, None)

    def mark_git_credential_rejected(self, host_owner: str, status: int) -> None:
        host_owner = normalize_host_owner(host_owner)
        if host_owner not in self._git_credentials:
            return
        self._git_credential_rejections[host_owner] = (self.clock(), status)

    def reset(self) -> None:
        self._values.clear()
        self._bindings.clear()
        self._git_credentials.clear()
        self._git_credential_rejections.clear()


@dataclass
class FakeGitPort(GitPort):
    """Scriptable :class:`GitPort`. Every call succeeds with a fake commit SHA by default."""

    next_commit: str = "deadbeef"
    #: (url, ref, ref_kind) -> commit SHA, for `fetch_commit`'s per-app scripting.
    remote_commits: dict[tuple[str, str, str], str] = field(default_factory=dict)
    clone_calls: list[tuple[str, str, str]] = field(default_factory=list)
    clone_options: list[tuple[bool, str | None]] = field(default_factory=list)
    fetch_commit_calls: list[tuple[str, str, str]] = field(default_factory=list)
    raise_on_clone: Exception | None = None
    raise_on_fetch_commit: Exception | None = None
    #: (url, ref, ref_kind) -> exception, for scripting one app's `fetch_commit` to fail
    #: (e.g. a rejected credential) while others in the same sweep keep succeeding.
    raise_on_fetch_commit_for: dict[tuple[str, str, str], Exception] = field(default_factory=dict)
    #: Called with (dest, manifest_text) on a successful clone, so a test can seed the
    #: cloned tree's palmimo.toml/pyproject.toml without a real git binary.
    on_clone: Callable[[Path, str, str, str], None] | None = None

    clone_commit_calls: list[tuple[str, str]] = field(default_factory=list)

    def clone_commit_shallow(self, url: str, sha: str, dest: Path) -> str:
        self.clone_commit_calls.append((url, sha))
        if self.raise_on_clone is not None:
            raise self.raise_on_clone
        if self.on_clone is not None:
            self.on_clone(dest, url, sha, "commit")
        return sha

    def clone_shallow(
        self,
        url: str,
        ref: str,
        ref_kind: AppRefKind,
        dest: Path,
        *,
        env: Mapping[str, str] | None = None,
        blobless: bool = False,
        sparse_subdir: str | None = None,
    ) -> str:
        self.clone_calls.append((url, ref, ref_kind))
        self.clone_options.append((blobless, sparse_subdir))
        if self.raise_on_clone is not None:
            raise self.raise_on_clone
        if self.on_clone is not None:
            self.on_clone(dest, url, ref, ref_kind)
        return self.remote_commits.get((url, ref, ref_kind), self.next_commit)

    def fetch_commit(self, url: str, ref: str, ref_kind: AppRefKind, *, env: Mapping[str, str] | None = None) -> str:
        self.fetch_commit_calls.append((url, ref, ref_kind))
        if (url, ref, ref_kind) in self.raise_on_fetch_commit_for:
            raise self.raise_on_fetch_commit_for[(url, ref, ref_kind)]
        if self.raise_on_fetch_commit is not None:
            raise self.raise_on_fetch_commit
        if (url, ref, ref_kind) not in self.remote_commits:
            raise GitCommandError(f"fake git port has no configured commit for {(url, ref, ref_kind)!r}")
        return self.remote_commits[(url, ref, ref_kind)]


@dataclass
class FakeUvPort(UvPort):
    """Scriptable :class:`UvPort`. Reports a fixed version string by default."""

    version_value: str = "uv 0.0.0-fake"
    system_python_satisfies: bool = True
    system_python_calls: list[str] = field(default_factory=list)
    install_python_calls: list[str] = field(default_factory=list)
    raise_on_install_python: Exception | None = None

    def version(self) -> str:
        return self.version_value

    def find_system_python(self, requirement: str) -> str | None:
        self.system_python_calls.append(requirement)
        return "/usr/bin/python3" if self.system_python_satisfies else None

    def install_python(self, requirement: str) -> None:
        self.install_python_calls.append(requirement)
        if self.raise_on_install_python is not None:
            raise self.raise_on_install_python


@dataclass
class FakeSyncUnitPort(SyncUnitPort):
    """Scriptable :class:`SyncUnitPort`. Every instance finishes ``success``/exit 0 by default.

    ``statuses``/``journal_tails`` are keyed by instance (the ``.staging/<id>/`` directory
    name) -- a test scripts one instance to fail by setting a non-``"success"`` result and,
    optionally, journal lines :meth:`~palmimo_portal.core.apps_jobs.AppsJobContext` would read
    back through the (separately faked) :class:`~palmimo_portal.ports.JournalPort`.
    """

    statuses: dict[str, UnitStatus] = field(default_factory=dict)
    default_status: UnitStatus = field(
        default_factory=lambda: UnitStatus(
            active_state="inactive", sub_state="dead", result="success", exec_main_status=0
        )
    )
    start_calls: list[str] = field(default_factory=list)
    wait_calls: list[str] = field(default_factory=list)
    stop_calls: list[str] = field(default_factory=list)
    raise_on_start: Exception | None = None
    raise_on_wait: Exception | None = None
    raise_on_stop: Exception | None = None
    stop_keeps_active: bool = False
    #: Root the real ``app-sync`` helper reads ``<instance>/sync.json`` under (``ctx.staging_dir``).
    #: ``None`` unless a test needs to exercise the unit's actual work (e.g. purge mode).
    staging_dir: Path | None = None
    #: Every ``sync.json`` this fake has read, keyed by instance -- lets a test assert on a
    #: request's content after `purge_path` has already deleted the staging directory it lived in.
    sync_specs: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Absolute paths (as strings) a purge request must fail to remove, simulating a
    #: file/directory `palmimo-app` owns that Portal's own uid cannot delete even through the
    #: privileged sync unit.
    undeletable_paths: set[str] = field(default_factory=set)
    #: Instance names a test scripts as already active -- simulates a unit left running by a
    #: process that died mid-job, for :meth:`list_active_instances`.
    active_instances: set[str] = field(default_factory=set)
    trash_dir: Path | None = None
    purge_calls: list[str] = field(default_factory=list)
    raise_on_purge: Exception | None = None

    def start(self, instance: str) -> None:
        self.start_calls.append(instance)
        if self.raise_on_start is not None:
            raise self.raise_on_start
        self.active_instances.add(instance)

    def wait(self, instance: str, timeout_s: float) -> UnitStatus:
        self.wait_calls.append(instance)
        if self.raise_on_wait is not None:
            raise self.raise_on_wait
        status = self.statuses.get(instance, self.default_status)
        self.active_instances.discard(instance)
        if status.result == "success" and status.exec_main_status == 0:
            self._simulate_unit_work(instance)
        return status

    def _simulate_unit_work(self, instance: str) -> None:
        """Stand in for the real ``app-sync`` helper: read ``<instance>/sync.json`` and, if it's
        a purge request, remove the target -- unless the test scripted that target undeletable.
        A no-op for a plain dependency-sync request (no ``purge`` key) and when `staging_dir`
        is unset (most tests never exercise the unit's actual work)."""
        if self.staging_dir is None:
            return
        sync_path = self.staging_dir / instance / "sync.json"
        try:
            spec = json.loads(sync_path.read_text(encoding="utf-8"))
        except OSError:
            return
        self.sync_specs[instance] = spec
        purge = spec.get("purge")
        if isinstance(purge, str):
            self._remove_purge_target(Path(purge))

    def purge_app(self, token: str) -> None:
        self.purge_calls.append(token)
        if self.raise_on_purge is not None:
            raise self.raise_on_purge
        if self.trash_dir is not None:
            self._remove_purge_target(self.trash_dir / token)

    def _remove_purge_target(self, path: Path) -> None:
        if str(path) in self.undeletable_paths:
            return
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists() or path.is_symlink():
            path.unlink(missing_ok=True)

    def stop(self, instance: str) -> None:
        self.stop_calls.append(instance)
        if self.raise_on_stop is not None:
            raise self.raise_on_stop
        if not self.stop_keeps_active:
            self.active_instances.discard(instance)

    def list_active_instances(self) -> list[str]:
        return sorted(self.active_instances)


@dataclass
class FakeDiskPort(DiskPort):
    """Scriptable :class:`DiskPort`. Reports abundant free space by default."""

    free_bytes_value: int = 10 * 1024 * 1024 * 1024
    total_bytes_value: int = 32 * 1024 * 1024 * 1024
    usage_value: AppDataUsage = field(default_factory=AppDataUsage)
    usage_calls: list[list[Path]] = field(default_factory=list)
    #: Set to simulate `apps_dir` not existing yet (`os.statvfs` raising `OSError`).
    raise_on_free_bytes: OSError | None = None

    def free_bytes(self, path: Path) -> int:
        if self.raise_on_free_bytes is not None:
            raise self.raise_on_free_bytes
        return self.free_bytes_value

    def total_bytes(self, path: Path) -> int:
        return self.total_bytes_value

    def usage(self, paths: Sequence[Path]) -> AppDataUsage:
        self.usage_calls.append(list(paths))
        return self.usage_value

    @contextlib.contextmanager
    def temporary_directory(self, parent: Path) -> Iterator[Path]:
        parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=parent) as work:
            yield Path(work)

    def sync_directory(self, path: Path) -> None:
        pass


@dataclass
class FakeClockPort(ClockPort):
    """Scriptable :class:`ClockPort`. Starts at monotonic 0.0, NTP-synchronized, unless scripted otherwise.

    ``monotonic_value`` is a plain field a test advances directly (``clock.monotonic_value +=
    300.0``) -- there is no real clock underneath to fast-forward.
    """

    monotonic_value: float = 0.0
    synchronized: bool = True

    def monotonic(self) -> float:
        return self.monotonic_value

    def sleep(self, seconds: float) -> None:
        self.monotonic_value += seconds

    def ntp_synchronized(self) -> bool:
        return self.synchronized


@dataclass
class FakePublicCatalogSource(PublicCatalogSource):
    asset: PublicCatalogAsset | None = None
    raise_on_fetch: Exception | None = None
    fetch_calls: int = field(default=0, init=False)

    def fetch(self) -> PublicCatalogAsset:
        self.fetch_calls += 1
        if self.raise_on_fetch is not None:
            raise self.raise_on_fetch
        if self.asset is None:
            raise PublicCatalogSourceError("fake public catalog has no configured asset")
        return self.asset


def make_wifi_attempt(ssid: str, result: str) -> WifiAttempt:
    """Build a :class:`WifiAttempt` timestamped at call time."""
    return WifiAttempt(ssid=ssid, result=result, timestamp=time.time())


@dataclass
class FakeAppUnitPort(AppUnitPort):
    """Scriptable :class:`AppUnitPort`. Every unit starts ``inactive``/``success`` and idle.

    ``statuses`` is keyed by app name (not unit string) -- tests set it
    directly to script :meth:`status`'s next answer, mirroring
    :class:`FakeNetworkPort`'s ``status`` field.
    """

    statuses: dict[str, UnitStatus] = field(default_factory=dict)
    default_status: UnitStatus = field(
        default_factory=lambda: UnitStatus(
            active_state="inactive", sub_state="dead", result="success", exec_main_status=0
        )
    )
    device_allow_calls: list[tuple[str, list[str]]] = field(default_factory=list)
    start_calls: list[str] = field(default_factory=list)
    stop_calls: list[str] = field(default_factory=list)
    raise_on_set_device_allow: Exception | None = None
    raise_on_start: Exception | None = None
    raise_on_stop: Exception | None = None
    raise_on_list_active: Exception | None = None
    #: App names `start` was called for and not yet `stop`-ped -- backs `list_active_app_units`.
    _active: set[str] = field(default_factory=set, init=False, repr=False)

    def set_device_allow(self, name: str, specs: list[str]) -> None:
        self.device_allow_calls.append((name, list(specs)))
        if self.raise_on_set_device_allow is not None:
            raise self.raise_on_set_device_allow

    def start(self, name: str) -> None:
        self.start_calls.append(name)
        if self.raise_on_start is not None:
            raise self.raise_on_start
        self._active.add(name)
        self.statuses.setdefault(
            name, UnitStatus(active_state="activating", sub_state="start", result="success", exec_main_status=0)
        )

    def stop(self, name: str) -> None:
        self.stop_calls.append(name)
        if self.raise_on_stop is not None:
            raise self.raise_on_stop
        self._active.discard(name)
        self.statuses[name] = UnitStatus(
            active_state="inactive", sub_state="dead", result="success", exec_main_status=0
        )

    def reset_failed(self, name: str) -> None:
        if self.status(name).active_state == "failed":
            self.statuses[name] = UnitStatus("inactive", "dead", "success", 0)

    def status(self, name: str) -> UnitStatus:
        return self.statuses.get(name, self.default_status)

    def list_active_app_units(self) -> list[str]:
        if self.raise_on_list_active is not None:
            raise self.raise_on_list_active
        return sorted(
            name
            for name in self._active
            if self.statuses.get(name, self.default_status).active_state in ("active", "activating", "deactivating")
        )

    def simulate_active_state(self, name: str, status: UnitStatus) -> None:
        """Test-only hook: set `name`'s status directly, adding it to the active set when appropriate."""
        self.statuses[name] = status
        if status.active_state in ("active", "activating", "deactivating"):
            self._active.add(name)
        else:
            self._active.discard(name)


@dataclass
class FakeRunDirPort(RunDirPort):
    """In-memory :class:`RunDirPort`, keyed by app name."""

    written: dict[str, dict[str, Any]] = field(default_factory=dict)
    raise_on_write: Exception | None = None

    def write(
        self,
        name: str,
        *,
        env: dict[str, str],
        argv: list[str],
        cwd: str,
        project: str,
        python: str | None = None,
        assets: str | None = None,
    ) -> None:
        if self.raise_on_write is not None:
            raise self.raise_on_write
        self.written[name] = {"env": dict(env), "argv": list(argv), "cwd": cwd, "project": project, "python": python}
        if assets is not None:
            self.written[name]["assets"] = assets

    def remove(self, name: str, *, strict: bool = False) -> None:
        self.written.pop(name, None)

    def remove_all(self) -> None:
        self.written.clear()


@dataclass
class FakeJournalPort(JournalPort):
    """Scriptable :class:`JournalPort`. Readable, with no entries, by default."""

    entries_by_unit: dict[str, list[JournalEntry]] = field(default_factory=dict)
    readable: bool = True

    def read(self, unit: str, *, cursor: str | None, lines: int, invocation: str | None = None) -> JournalPage:
        all_entries = self.entries_by_unit.get(unit, [])
        entries = (
            [entry for entry in all_entries if entry.invocation_id == invocation]
            if invocation is not None
            else all_entries
        )
        start = int(cursor) if cursor is not None else 0
        page = entries[start : start + lines]
        next_cursor = str(start + len(page)) if start + len(page) < len(entries) else None
        invocations: dict[str, float | None] = {}
        for entry in all_entries:
            if entry.invocation_id is not None:
                invocations.setdefault(entry.invocation_id, entry.timestamp)
        # Newest-appearance-first, matching JournalctlPort._list_invocations -- see its
        # docstring for why appearance order, not started_at, is the sort key.
        starts = [JournalInvocation(id=id, started_at=started_at) for id, started_at in invocations.items()]
        starts.reverse()
        return JournalPage(entries=page, next_cursor=next_cursor, invocations=starts[:20])

    def can_read(self) -> bool:
        return self.readable


class FakeLocalAddressPort:
    def __init__(self) -> None:
        self.addresses: set[str] = set()

    def is_local_address(self, address: str) -> bool:
        return address in self.addresses


@dataclass
class FakeAppDataPort(AppDataPort):
    paths: dict[Path, bytes | None] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False)

    def prepare(self, path: Path, *, repair: bool) -> None:
        with self._lock:
            if self.paths.get(path) is not None:
                raise NotADirectoryError(path)
            if repair:
                self.paths[path] = None

    def children(self, root: Path) -> list[Path]:
        with self._lock:
            return [path for path in self.paths if path.parent == root]

    def move(self, source: Path, target: Path) -> bool:
        with self._lock:
            if source not in self.paths:
                return False
            for path in list(self.paths):
                if path.is_relative_to(source):
                    self.paths[target / path.relative_to(source)] = self.paths.pop(path)
            return True

    def purge(self, path: Path) -> None:
        with self._lock:
            for child in list(self.paths):
                if child.is_relative_to(path):
                    del self.paths[child]

    def entries(self, root: Path, app_id: str, path: str) -> tuple[list[AppDataEntry], bool]:
        directory = root / app_id / path
        with self._lock:
            if path and directory not in self.paths:
                raise FileNotFoundError(directory)
            if self.paths.get(directory) is not None:
                raise NotADirectoryError(directory)
            entries = [
                AppDataEntry(child.name, "dir" if data is None else "file", len(data or b""), 0, True, True)
                for child, data in self.paths.items()
                if child.parent == directory
            ]
        return entries, False

    def usage(self, root: Path, app_id: str) -> AppDataUsage:
        directory = root / app_id
        total = files = 0
        with self._lock:
            for path, data in self.paths.items():
                if data is not None and path.is_relative_to(directory):
                    total += len(data)
                    files += 1
        return AppDataUsage(bytes=total, files=files)

    def open_file(self, root: Path, app_id: str, path: str) -> tuple[BinaryIO, int]:
        file = root / app_id / path
        with self._lock:
            if file not in self.paths:
                raise FileNotFoundError(file)
            data = self.paths[file]
        if data is None:
            raise NotRegularFileError(file)
        return io.BytesIO(data), len(data)


@dataclass(frozen=True)
class FakeAdapterBundle:
    """The same ports as :class:`~palmimo_portal.wiring.AdapterBundle`, typed to the concrete fakes.

    `AdapterBundle`'s own fields are typed to the port *protocols*, correct for production code
    but too narrow for a test that pokes fake-only attributes (`adapters.network.status`,
    `adapters.updater.fail_at_step`). Tests build a Portal with `settings.adapters == "fake"`
    (the suite's default), so this type lets the test suite say the concrete fakes are there.
    """

    network: FakeNetworkPort
    local_addresses: FakeLocalAddressPort
    saved_networks: FakeSavedNetworkPort
    wifi_profiles: FakeWifiProfilePort
    comitup_service: FakeComitupServicePort
    wifi_attempts: WifiAttemptManager
    wifi_qr_unit: FakeWifiQrUnitPort
    wifi_qr_client: FakeWifiQrClientFactory
    system: FakeSystemPort
    ssh_keys: FakeSshKeyPort
    state: FakeStateStore
    identity: FakeIdentityStore
    releases: FakeReleaseSource
    updater: FakeUpdater
    secrets: FakeSecretsStore
    git: FakeGitPort
    uv: FakeUvPort
    sync_unit: FakeSyncUnitPort
    disk: FakeDiskPort
    app_unit: FakeAppUnitPort
    app_environment: FakeAppEnvironmentPort
    asset_converter: FakeDisplayAssetConverterPort
    standard_assets: FakeStandardAssetsPort
    display_previews: DisplayAssetPreviewsPort
    display_sync: FakeDisplaySyncService | None
    run_dir: FakeRunDirPort
    journal: FakeJournalPort
    platform: FakePlatformPort
    platform_bundle: FakePlatformBundleSource
    platform_releases: FakeReleaseSource
    clock: FakeClockPort
    public_catalog: FakePublicCatalogSource
    telemetry_config: FakeTelemetryConfigPort
    telemetry_store: FakeTelemetryStore
    telemetry_unit: FakeTelemetryUnitPort
    telemetry_runtime: FakeTelemetryRuntimePort
    telemetry_files: FakeTelemetryFilesPort


@dataclass
class FakeWifiProfilePort(WifiProfilePort):
    profiles: dict[str, WifiProfile] = field(default_factory=dict)
    psks: dict[str, str] = field(default_factory=dict)
    device: WifiDeviceStatus = field(default_factory=lambda: WifiDeviceStatus(30, None))
    raise_on_call: Exception | None = None

    def _check(self) -> None:
        if self.raise_on_call is not None:
            raise self.raise_on_call

    def list_profiles(self) -> list[WifiProfile]:
        self._check()
        return [replace(profile, user_data=dict(profile.user_data)) for profile in self.profiles.values()]

    def add_profile(self, ssid: bytes, psk: str, *, name: str, priority: int, user_data: dict[str, str]) -> str:
        self._check()
        uid = str(uuid_module.uuid4())
        self.profiles[uid] = WifiProfile(uid, name, ssid, priority, True, dict(user_data))
        self.psks[uid] = psk
        return uid

    def update_profile(
        self,
        uuid: str,
        *,
        ssid: bytes | None = None,
        autoconnect: bool | None = None,
        priority: int | None = None,
        name: str | None = None,
        user_data: dict[str, str] | None = None,
    ) -> None:
        self._check()
        if uuid not in self.profiles:
            raise SavedNetworkNotFoundError(uuid)
        profile = self.profiles[uuid]
        self.profiles[uuid] = WifiProfile(
            uuid,
            name if name is not None else profile.name,
            ssid if ssid is not None else profile.ssid,
            priority if priority is not None else profile.priority,
            autoconnect if autoconnect is not None else profile.autoconnect,
            dict(user_data if user_data is not None else profile.user_data),
        )

    def delete_profile(self, uuid: str) -> None:
        self._check()
        if uuid not in self.profiles:
            raise SavedNetworkNotFoundError(uuid)
        del self.profiles[uuid]
        self.psks.pop(uuid, None)

    def device_status(self) -> WifiDeviceStatus:
        self._check()
        return self.device

    def disconnect_device(self) -> None:
        self._check()
        self.device = WifiDeviceStatus(30, None)


@dataclass
class FakeComitupServicePort(ComitupServicePort):
    running: bool = True
    raise_on_call: Exception | None = None
    network: FakeNetworkPort | None = None

    def start(self) -> None:
        if self.raise_on_call is not None:
            raise self.raise_on_call
        self.running = True
        if self.network is not None:
            profiles = self.network.profiles
            candidates = profiles.list_profiles()
            active = next((p for p in candidates if p.uuid == profiles.device.active_uuid), None)
            target = active or max(candidates, key=lambda p: p.priority, default=None)
            if target is None:
                profiles.device = WifiDeviceStatus(30, None)
                self.network.status = WifiStatus(ConnectionState.UNPROVISIONED, None, None)
            else:
                profiles.device = WifiDeviceStatus(100, target.uuid)
                self.network.status = WifiStatus(
                    ConnectionState.CONNECTED, target.ssid.decode("utf-8", errors="replace"), "192.0.2.2"
                )

    def stop(self) -> None:
        if self.raise_on_call is not None:
            raise self.raise_on_call
        self.running = False


@dataclass
class FakeWifiQrUnitPort:
    unit_status: WifiQrUnitStatus = field(default_factory=WifiQrUnitStatus)
    error: Exception | None = None
    calls: list[str] = field(default_factory=list)
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep

    def _check(self, verb: str) -> None:
        self.calls.append(verb)
        if self.error is not None:
            raise self.error

    def start(self) -> None:
        self._check("start")
        self.unit_status = replace(self.unit_status, active_state="active")

    def stop(self) -> None:
        self._check("stop")
        self.unit_status = replace(self.unit_status, active_state="inactive")

    def status(self) -> WifiQrUnitStatus:
        self._check("status")
        return self.unit_status

    def stop_and_wait(self, *, timeout_s: float) -> None:
        deadline = self.monotonic() + timeout_s
        self.stop()
        while True:
            status = self.status()
            if status.load_state == "not-found":
                raise WifiQrUnitMissingError("Wi-Fi QR unit is not installed")
            if status.active_state in {"inactive", "failed"}:
                return
            if self.monotonic() >= deadline:
                raise TimeoutError("Wi-Fi QR unit did not stop")
            self.sleep(min(0.1, deadline - self.monotonic()))


@dataclass
class FakeWifiQrClient:
    on_message: Callable[[dict[str, Any]], None]
    on_disconnect: Callable[[], None]
    messages: list[dict[str, Any]] = field(default_factory=list)
    connected: bool = False
    closed: bool = False
    connect_error: Exception | None = None
    send_error: Exception | None = None

    def connect(self) -> None:
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    def send(self, message: dict[str, Any]) -> bool:
        if self.send_error is not None:
            raise self.send_error
        if self.closed or not self.connected:
            raise ConnectionError("Fake reader is disconnected")
        self.messages.append(message)
        return True

    def close(self) -> None:
        connected = self.connected
        self.closed = True
        self.connected = False
        if connected:
            self.on_disconnect()

    def emit(self, message: dict[str, Any]) -> None:
        self.on_message(message)


@dataclass
class FakeWifiQrClientFactory:
    clients: list[FakeWifiQrClient] = field(default_factory=list)

    def __call__(
        self,
        message: Callable[[dict[str, Any]], None],
        disconnected: Callable[[], None],
    ) -> FakeWifiQrClient:
        client = FakeWifiQrClient(message, disconnected)
        self.clients.append(client)
        return client


@dataclass
class FakeTelemetryConfigPort:
    content: bytes | None = None
    reject: bool = False
    candidates: dict[str, bytes] = field(default_factory=dict)
    portal_version: bytes | None = None

    def sync_portal_version(self, version: str) -> bool:
        content = f"PALMIMO_PORTAL_VERSION={version}\n".encode()
        changed = self.portal_version != content
        self.portal_version = content
        return changed

    def read_portal_version(self) -> bytes | None:
        return self.portal_version

    def restore_portal_version(self, content: bytes | None) -> None:
        self.portal_version = content

    def stage(self, content: bytes) -> str:
        if self.reject:
            raise TelemetryConfigRejectedError()
        token = secrets.token_hex(8)
        self.candidates[token] = content
        return token

    def commit(self, token: str) -> None:
        self.content = self.candidates.pop(token)

    def discard(self, token: str) -> None:
        self.candidates.pop(token, None)

    def read(self) -> bytes | None:
        return self.content

    def restore(self, content: bytes | None) -> None:
        self.content = content

    def cleanup(self) -> None:
        self.candidates.clear()


@dataclass
class FakeTelemetryStore:
    content: bytes | None = None
    pending: TelemetryPending | None = None
    preserved: bytes | None = None
    _has_preserved: bool = False
    _lock: Any = field(default_factory=threading.Lock)
    _owner: int | None = None

    def read(self) -> bytes | None:
        return self.content

    def write(self, content: bytes | None) -> None:
        self.content = content

    def read_pending(self) -> TelemetryPending | None:
        return self.pending

    def write_pending(self, pending: TelemetryPending | None) -> None:
        self.pending = pending
        if pending is None:
            self.preserved = None
            self._has_preserved = False

    def preserve_unreadable(self) -> None:
        self.preserved, self.content = self.content, None
        self._has_preserved = True

    def restore_unreadable(self) -> None:
        if self._has_preserved:
            self.content = self.preserved
            self._has_preserved = False

    def is_locked(self) -> bool:
        return self._lock.locked()

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        if self._owner == threading.get_ident():
            raise RuntimeError("Telemetry lock is not reentrant")
        with self._lock:
            self._owner = threading.get_ident()
            try:
                yield
            finally:
                self._owner = None


@dataclass
class FakeTelemetryUnitPort:
    current: TelemetryUnitStatus = field(
        default_factory=lambda: TelemetryUnitStatus("loaded", "active", "running", "0" * 32)
    )
    statuses: list[TelemetryUnitStatus] = field(default_factory=list)
    restart_result: str = "done"
    restart_error: Exception | None = None
    restart_calls: list[bool] = field(default_factory=list)
    on_restart: Callable[[], None] = lambda: None

    def restart(self, *, timeout_s: float = 45) -> Literal["done", "failed"]:
        self._restart(True)
        return "done" if self.restart_result == "done" else "failed"

    def request_restart(self, *, timeout_s: float = 5) -> None:
        self._restart(False)

    def _restart(self, wait: bool) -> None:
        self.restart_calls.append(wait)
        if self.restart_error is not None:
            raise self.restart_error
        self.current = replace(self.current, invocation_id=f"{len(self.restart_calls):032x}")
        self.on_restart()

    def status(self, *, timeout_s: float = 5) -> TelemetryUnitStatus:
        if self.statuses:
            self.current = self.statuses.pop(0)
        return self.current


@dataclass
class FakeTelemetryRuntimePort:
    config: FakeTelemetryConfigPort
    unit: FakeTelemetryUnitPort
    binary_present: bool = True
    healthy_value: bool = True
    source: str = "portal"
    launcher: TelemetryLauncherStatus | None = field(
        default_factory=lambda: TelemetryLauncherStatus("default", "missing", "0" * 64, "0" * 32)
    )

    def installed(self) -> bool:
        return self.binary_present

    def launcher_status(self) -> TelemetryLauncherStatus | None:
        return self.launcher

    def healthy(self, *, timeout_s: float = 2) -> bool:
        return self.healthy_value

    def restarted(self) -> None:
        if self.source == "unknown":
            self.launcher = None
        else:
            self.launcher = TelemetryLauncherStatus(
                "default" if self.source == "default" else "portal",
                "invalid" if self.source == "default" else None,
                hashlib.sha256(self.config.content or b"").hexdigest(),
                self.unit.current.invocation_id,
            )


@dataclass
class FakeTelemetryFilesPort:
    files: dict[str, bytes] = field(default_factory=dict)
    modified_at: dict[str, float] = field(default_factory=dict)
    available: bool = True

    def list_files(self) -> list[TelemetryFileInfo] | None:
        if not self.available:
            return None
        return sorted(
            [
                TelemetryFileInfo(path, len(content), self.modified_at.get(path, 0))
                for path, content in self.files.items()
                if len(path.split("/")) <= MAX_RECORD_DEPTH
            ],
            key=lambda info: (-info.modified_at, info.path),
        )[:MAX_RECORD_FILES]

    def open(self, path: str) -> tuple[BinaryIO, int]:
        validate_record_path(path)
        if not self.available or path not in self.files:
            raise TelemetryFileNotFoundError()
        content = self.files[path]
        return io.BytesIO(content), len(content)

    def tail(self, path: str, lines: int) -> TelemetryFileTail:
        if not 1 <= lines <= 500:
            raise TelemetryValidationError("lines", "integer_out_of_range")
        handle, _ = self.open(path)
        with handle:
            content = handle.read()
        records = content.split(b"\n")
        if not records[-1]:
            records.pop()
        result = []
        size = 0
        limited = False
        for record in reversed(records[-lines:]):
            line = TelemetryFileLine(record[:MAX_LINE_BYTES], len(record) > MAX_LINE_BYTES)
            if size + len(line.content) > MAX_TAIL_BYTES:
                limited = True
                break
            result.append(line)
            size += len(line.content)
        return TelemetryFileTail(tuple(result[::-1]), limited)
