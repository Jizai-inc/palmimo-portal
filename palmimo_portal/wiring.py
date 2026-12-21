"""Builds the concrete adapter set :func:`~palmimo_portal.api.app.create_app` wires in.

Kept separate from :mod:`palmimo_portal.api.app` (the FastAPI wiring) so
nothing outside ``api/`` needs ``fastapi`` at all: this module imports only
the port protocols, the concrete adapters, the in-memory fakes, and
:class:`~palmimo_portal.settings.Settings` -- never ``fastapi``/``starlette``.
See ``tests/test_import_contracts.py`` for the import-discipline contract
this keeps.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from functools import partial

from palmimo_portal.adapters.app_data import DirectoryAppDataPort
from palmimo_portal.adapters.clock import SystemClockPort
from palmimo_portal.adapters.comitup import ComitupNetworkPort
from palmimo_portal.adapters.disk import OsDiskPort
from palmimo_portal.adapters.display_assets import AppEnvironment, DisplayAssetConverter, StandardAssets
from palmimo_portal.adapters.display_previews import DisplayAssetPreviews
from palmimo_portal.adapters.git_port import SubprocessGitPort
from palmimo_portal.adapters.git_uv_updater import GitUvUpdater
from palmimo_portal.adapters.github_releases import GitHubReleaseSource
from palmimo_portal.adapters.identity import FileIdentityStore
from palmimo_portal.adapters.journal import JournalctlPort
from palmimo_portal.adapters.local_address import SocketLocalAddressPort
from palmimo_portal.adapters.networkmanager import NetworkManagerSavedNetworkPort
from palmimo_portal.adapters.platform import GitHubPlatformBundleSource, SudoPlatformPort
from palmimo_portal.adapters.public_catalog import HttpPublicCatalogSource
from palmimo_portal.adapters.rundir import TmpfsRunDirPort
from palmimo_portal.adapters.secrets import JsonSecretsStore
from palmimo_portal.adapters.ssh_keys import AuthorizedKeysSshKeyPort
from palmimo_portal.adapters.state import JsonFileStateStore, preflight_state_dir
from palmimo_portal.adapters.static_asset import repair_static_dir
from palmimo_portal.adapters.systemd import (
    SystemdAppUnitPort,
    SystemdComitupServicePort,
    SystemdSyncUnitPort,
    SystemdSystemPort,
    SystemdTelemetryUnitPort,
    SystemdWifiQrUnitPort,
)
from palmimo_portal.adapters.telemetry import FileTelemetryConfigPort, FileTelemetryStore, LocalTelemetryRuntimePort
from palmimo_portal.adapters.telemetry_files import DirectoryTelemetryFilesPort
from palmimo_portal.adapters.uv_port import SubprocessUvPort
from palmimo_portal.adapters.wifi_qr_socket import WifiQrSocketClient
from palmimo_portal.core.wifi_attempt_manager import WifiAttemptManager, connect_legacy
from palmimo_portal.ports import (
    AppDataPort,
    AppEnvironmentPort,
    AppUnitPort,
    ClockPort,
    ComitupServicePort,
    DiskPort,
    DisplayAssetConverterPort,
    DisplayAssetPreviewsPort,
    DisplaySyncPort,
    GitPort,
    IdentityStore,
    JournalPort,
    LocalAddressPort,
    NetworkPort,
    PlatformBundleSource,
    PlatformPort,
    PublicCatalogSource,
    ReleaseSource,
    RunDirPort,
    SavedNetworkPort,
    SecretsStore,
    SshKeyPort,
    StandardAssetsPort,
    StateStore,
    SyncUnitPort,
    SystemPort,
    TelemetryConfigPort,
    TelemetryFilesPort,
    TelemetryRuntimePort,
    TelemetryStore,
    TelemetryUnitPort,
    Updater,
    UvPort,
    WifiProfilePort,
    WifiQrClientFactory,
    WifiQrUnitPort,
)
from palmimo_portal.settings import Settings
from palmimo_portal.testing.fakes import (
    FakeAppDataPort,
    FakeAppEnvironmentPort,
    FakeAppUnitPort,
    FakeClockPort,
    FakeComitupServicePort,
    FakeDiskPort,
    FakeDisplayAssetConverterPort,
    FakeDisplaySyncService,
    FakeGitPort,
    FakeIdentityStore,
    FakeJournalPort,
    FakeLocalAddressPort,
    FakeNetworkPort,
    FakePlatformBundleSource,
    FakePlatformPort,
    FakePublicCatalogSource,
    FakeReleaseSource,
    FakeRunDirPort,
    FakeSavedNetworkPort,
    FakeSecretsStore,
    FakeSshKeyPort,
    FakeStandardAssetsPort,
    FakeStateStore,
    FakeSyncUnitPort,
    FakeSystemPort,
    FakeTelemetryConfigPort,
    FakeTelemetryFilesPort,
    FakeTelemetryRuntimePort,
    FakeTelemetryStore,
    FakeTelemetryUnitPort,
    FakeUpdater,
    FakeUvPort,
    FakeWifiProfilePort,
    FakeWifiQrClientFactory,
    FakeWifiQrUnitPort,
)
from palmimo_portal.version import portal_version


def telemetry_portal_version(updater: Updater) -> str:
    installed = updater.installed()
    base = portal_version()
    candidates = (
        installed.tag.removeprefix("v") if installed.tag else "",
        f"{base}+{installed.commit}" if installed.commit else "",
        base,
        "0.0.0",
    )
    return next(value for value in candidates if re.fullmatch(r"[0-9A-Za-z.+-]{1,64}", value))


# GitHub exposes one releases/latest per repository; devkit mixes SDK and examples releases.


@dataclass(frozen=True)
class AdapterBundle:
    """The five ports, wired to concrete implementations."""

    network: NetworkPort
    local_addresses: LocalAddressPort
    saved_networks: SavedNetworkPort
    wifi_profiles: WifiProfilePort
    comitup_service: ComitupServicePort
    wifi_attempts: WifiAttemptManager
    wifi_qr_unit: WifiQrUnitPort
    wifi_qr_client: WifiQrClientFactory
    system: SystemPort
    ssh_keys: SshKeyPort
    state: StateStore
    identity: IdentityStore
    releases: ReleaseSource
    updater: Updater
    secrets: SecretsStore
    git: GitPort
    uv: UvPort
    sync_unit: SyncUnitPort
    app_data: AppDataPort
    disk: DiskPort
    app_unit: AppUnitPort
    app_environment: AppEnvironmentPort
    asset_converter: DisplayAssetConverterPort
    standard_assets: StandardAssetsPort
    display_previews: DisplayAssetPreviewsPort
    display_sync: DisplaySyncPort | None
    run_dir: RunDirPort
    journal: JournalPort
    platform: PlatformPort
    platform_bundle: PlatformBundleSource
    platform_releases: ReleaseSource
    clock: ClockPort
    public_catalog: PublicCatalogSource
    telemetry_config: TelemetryConfigPort
    telemetry_store: TelemetryStore
    telemetry_unit: TelemetryUnitPort
    telemetry_runtime: TelemetryRuntimePort
    telemetry_files: TelemetryFilesPort


def build_adapters(settings: Settings) -> AdapterBundle:
    """Build the adapter bundle :func:`~palmimo_portal.api.app.create_app` wires into the app.

    ``settings.adapters == "fake"`` (default) wires every port to an in-memory fake; ``"real"``
    wires every port to its OS-backed adapter (comitup/logind over D-Bus, filesystem for the rest).

    When ``"real"``, runs :func:`~palmimo_portal.adapters.state.preflight_state_dir` first -- an
    unwritable or root-owned state directory fails loudly here, before uvicorn ever binds,
    instead of surfacing as an opaque 500 on ``/setup``. Also runs
    :func:`~palmimo_portal.adapters.static_asset.repair_static_dir` unconditionally, before
    ``_mount_frontend`` looks at ``settings.static_dir`` -- pure filesystem repair (undoing a
    power loss mid-swap) regardless of ``settings.adapters``.
    """
    repair_static_dir(settings.static_dir)
    edit_lock = threading.RLock()
    if settings.adapters == "fake":
        fake_updater = FakeUpdater()
        telemetry_config = FakeTelemetryConfigPort()
        telemetry_config.sync_portal_version(telemetry_portal_version(fake_updater))
        telemetry_unit = FakeTelemetryUnitPort()
        telemetry_runtime = FakeTelemetryRuntimePort(telemetry_config, telemetry_unit)
        telemetry_unit.on_restart = telemetry_runtime.restarted
        fake_state = FakeStateStore()
        fake_platform = FakePlatformPort()
        fake_clock = FakeClockPort()
        fake_converter = FakeDisplayAssetConverterPort()
        fake_profiles = FakeWifiProfilePort()
        fake_network = FakeNetworkPort(
            profiles=fake_profiles,
            known_profiles=lambda: fake_attempts.has_known_networks(),
            display_ssid=lambda ssid: fake_attempts.display_ssid(ssid),
        )
        fake_service = FakeComitupServicePort(network=fake_network)
        fake_saved = FakeSavedNetworkPort(profiles=fake_profiles)
        fake_attempts = WifiAttemptManager(
            fake_profiles,
            fake_service,
            fake_state,
            edit_lock=edit_lock,
            legacy_connect=partial(connect_legacy, fake_network, fake_saved),
            legacy_status=fake_network.get_status,
        )
        return AdapterBundle(
            telemetry_config=telemetry_config,
            telemetry_store=FakeTelemetryStore(),
            telemetry_unit=telemetry_unit,
            telemetry_runtime=telemetry_runtime,
            telemetry_files=FakeTelemetryFilesPort(),
            network=fake_network,
            local_addresses=FakeLocalAddressPort(),
            saved_networks=fake_saved,
            wifi_profiles=fake_profiles,
            comitup_service=fake_service,
            wifi_attempts=fake_attempts,
            wifi_qr_unit=FakeWifiQrUnitPort(),
            wifi_qr_client=FakeWifiQrClientFactory(),
            system=FakeSystemPort(),
            ssh_keys=FakeSshKeyPort(),
            state=fake_state,
            identity=FakeIdentityStore(),
            releases=FakeReleaseSource(),
            updater=fake_updater,
            secrets=FakeSecretsStore(),
            git=FakeGitPort(),
            uv=FakeUvPort(),
            sync_unit=FakeSyncUnitPort(trash_dir=settings.apps_dir / ".trash"),
            app_data=FakeAppDataPort(),
            disk=FakeDiskPort(),
            app_unit=FakeAppUnitPort(),
            app_environment=FakeAppEnvironmentPort(),
            asset_converter=fake_converter,
            standard_assets=FakeStandardAssetsPort(),
            display_previews=DisplayAssetPreviews(
                settings.state_dir / "display-assets" / "previews",
                fake_converter,
                fake_clock.monotonic,
                initialize=False,
            ),
            display_sync=FakeDisplaySyncService(fake_platform, fake_state),
            run_dir=FakeRunDirPort(),
            journal=FakeJournalPort(),
            platform=fake_platform,
            platform_bundle=FakePlatformBundleSource(),
            platform_releases=FakeReleaseSource(),
            clock=fake_clock,
            public_catalog=FakePublicCatalogSource(),
        )
    preflight_state_dir(settings.state_dir)
    real_state = JsonFileStateStore(settings.state_dir)
    saved_networks = NetworkManagerSavedNetworkPort(edit_lock=edit_lock, wlan_interface=settings.wlan_interface)
    comitup_service = SystemdComitupServicePort()
    network = ComitupNetworkPort(
        known_profiles=lambda: attempts.has_known_networks(),
        display_ssid=lambda ssid: attempts.display_ssid(ssid),
        wlan_interface=settings.wlan_interface,
    )
    attempts = WifiAttemptManager(
        saved_networks,
        comitup_service,
        real_state,
        edit_lock=edit_lock,
        legacy_connect=partial(connect_legacy, network, saved_networks),
        legacy_status=network.get_status,
    )
    sync_unit = SystemdSyncUnitPort()
    return AdapterBundle(
        telemetry_config=FileTelemetryConfigPort(settings.otelcol_config_path, otelcol_bin=settings.otelcol_bin),
        telemetry_files=DirectoryTelemetryFilesPort(settings.telemetry_log_dir),
        telemetry_store=FileTelemetryStore(
            settings.telemetry_settings_path or settings.state_dir / "telemetry.json",
            settings.telemetry_lock_path or settings.state_dir / "telemetry.lock",
            settings.telemetry_pending_path or settings.state_dir / "telemetry.pending.json",
        ),
        telemetry_unit=SystemdTelemetryUnitPort(unit=settings.otelcol_unit),
        telemetry_runtime=LocalTelemetryRuntimePort(
            otelcol_bin=settings.otelcol_bin,
            status_path=settings.otelcol_status_path,
            health_url=settings.otelcol_health_url,
        ),
        network=network,
        local_addresses=SocketLocalAddressPort(),
        saved_networks=saved_networks,
        wifi_profiles=saved_networks,
        comitup_service=comitup_service,
        wifi_attempts=attempts,
        wifi_qr_unit=SystemdWifiQrUnitPort(),
        wifi_qr_client=lambda message, disconnected: WifiQrSocketClient(message, on_disconnect=disconnected),
        system=SystemdSystemPort(unit=settings.portal_unit),
        ssh_keys=AuthorizedKeysSshKeyPort(),
        state=real_state,
        identity=FileIdentityStore(settings.identity_file),
        releases=GitHubReleaseSource(repo=settings.update_repo, channel=settings.update_channel),
        updater=GitUvUpdater(portal_dir=settings.portal_dir, uv_bin=settings.uv_bin, update_repo=settings.update_repo),
        secrets=JsonSecretsStore(settings.secrets_dir),
        git=SubprocessGitPort(),
        uv=SubprocessUvPort(uv_bin=settings.uv_bin),
        sync_unit=sync_unit,
        app_data=DirectoryAppDataPort(sync_unit.purge_app_data),
        disk=OsDiskPort(),
        app_unit=SystemdAppUnitPort(),
        app_environment=AppEnvironment(),
        asset_converter=DisplayAssetConverter(),
        standard_assets=StandardAssets(),
        display_previews=DisplayAssetPreviews(
            settings.state_dir / "display-assets" / "previews", DisplayAssetConverter()
        ),
        display_sync=None,
        run_dir=TmpfsRunDirPort(settings.run_dir),
        journal=JournalctlPort(),
        platform=SudoPlatformPort(installed_path=settings.platform_dir / "installed.json", sudo_bin=settings.sudo_bin),
        platform_bundle=GitHubPlatformBundleSource(platform_repo=settings.platform_repo),
        platform_releases=GitHubReleaseSource(repo=settings.platform_repo, channel=settings.update_channel),
        clock=SystemClockPort(),
        public_catalog=HttpPublicCatalogSource(public_catalog_url=settings.public_catalog_url),
    )
