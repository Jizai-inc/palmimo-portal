"""The release channel applies to every GitHub release lookup, not only the Portal's own update."""

import re
import time
from pathlib import Path

import pytest

from palmimo_portal.adapters.github_releases import GitHubReleaseSource
from palmimo_portal.ports import ConnectionState, InstalledVersion
from palmimo_portal.settings import Settings
from palmimo_portal.testing.fakes import FakeUpdater
from palmimo_portal.wiring import build_adapters, telemetry_portal_version


@pytest.mark.parametrize(
    "tag,commit,expected",
    [
        ("v0.3.4-rc5", "1a2b3c4", "0.3.4-rc5"),
        ("v0.3.4", "1a2b3c4", "0.3.4"),
        ("0.3.4-rc5", None, "0.3.4-rc5"),
        (None, "1a2b3c4", "0.3.3+1a2b3c4"),
        (None, None, "0.3.3"),
        ("vbad$tag", "1a2b3c4", "0.3.3+1a2b3c4"),
        ("v" + "a" * 64, None, "a" * 64),
        ("v" + "a" * 65, None, "0.3.3"),
        (None, "a" * 64, "0.3.3"),
        (None, "bad\ncommit", "0.3.3"),
    ],
)
def test_telemetry_version_identifies_checkout_with_collector_safe_fallbacks(
    monkeypatch: pytest.MonkeyPatch, tag: str | None, commit: str | None, expected: str
) -> None:
    monkeypatch.setattr("palmimo_portal.wiring.portal_version", lambda: "0.3.3")
    updater = FakeUpdater(installed_version=InstalledVersion(tag=tag, commit=commit))
    value = telemetry_portal_version(updater)
    assert value == expected
    assert re.fullmatch(r"[0-9A-Za-z.+-]{1,64}", value)


@pytest.mark.parametrize("saved", [False, True])
def test_default_fake_wifi_attempt_completes_and_updates_network_status(tmp_path: Path, saved: bool) -> None:
    bundle = build_adapters(Settings(adapters="fake", static_dir=tmp_path / "static"))
    if saved:
        bundle.saved_networks.save("home", "password", first=True)
        attempt_id = bundle.wifi_attempts.activate_saved("home")
    else:
        attempt_id = bundle.wifi_attempts.start_wifi_attempt("credentials", b"home", "password", None)

    deadline = time.monotonic() + 5
    while bundle.wifi_attempts.in_progress and time.monotonic() < deadline:
        time.sleep(0.01)

    assert bundle.wifi_attempts.outcome(attempt_id) == "connected"
    status = bundle.network.get_status()
    assert status.state is ConnectionState.CONNECTED
    assert status.ssid == "home"
    assert status.ip_address is not None
    assert [(p.ssid, p.active) for p in bundle.saved_networks.list_saved()] == [("home", True)]
    attempt = bundle.state.read_last_wifi_attempt()
    assert attempt is not None and attempt.result == "connected"


@pytest.mark.parametrize("channel", ["stable", "prerelease"])
def test_platform_release_lookups_follow_the_update_channel(tmp_path: Path, channel: str) -> None:
    settings = Settings(adapters="real", state_dir=tmp_path / "state", update_channel=channel)  # type: ignore[arg-type]
    (tmp_path / "state").mkdir()

    bundle = build_adapters(settings)

    assert isinstance(bundle.platform_releases, GitHubReleaseSource)
    assert bundle.platform_releases.channel == channel
