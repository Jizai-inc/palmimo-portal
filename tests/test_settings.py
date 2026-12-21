"""Tests for :mod:`palmimo_portal.settings`."""

from __future__ import annotations

from pathlib import Path

import pytest

from palmimo_portal.settings import DEFAULT_PORT, Settings, get_settings


def test_get_settings_defaults_port_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PALMIMO_PORT", raising=False)

    settings = get_settings()

    assert settings.port == DEFAULT_PORT


def test_get_settings_rejects_a_malformed_port_naming_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PALMIMO_PORT", "not-a-number")

    with pytest.raises(ValueError, match="PALMIMO_PORT"):
        get_settings()


def test_get_settings_enable_docs_defaults_to_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PALMIMO_ENABLE_DOCS", raising=False)

    settings = get_settings()

    assert settings.enable_docs is False


@pytest.mark.parametrize("value", ["1", "true", "True", "yes", "on"])
def test_get_settings_enable_docs_true_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("PALMIMO_ENABLE_DOCS", value)

    settings = get_settings()

    assert settings.enable_docs is True


@pytest.mark.parametrize("value", ["0", "false", "False", "no", "off", ""])
def test_get_settings_enable_docs_false_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("PALMIMO_ENABLE_DOCS", value)

    settings = get_settings()

    assert settings.enable_docs is False


def test_get_settings_defaults_update_repo_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PALMIMO_UPDATE_REPO", raising=False)

    settings = get_settings()

    assert settings.update_repo == "Jizai-inc/palmimo-portal"


def test_get_settings_reads_update_repo_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PALMIMO_UPDATE_REPO", "acme/other-repo")

    settings = get_settings()

    assert settings.update_repo == "acme/other-repo"


def test_get_settings_defaults_portal_unit_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PALMIMO_PORTAL_UNIT", raising=False)

    settings = get_settings()

    assert settings.portal_unit == "palmimo-portal.service"


def test_get_settings_reads_portal_unit_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PALMIMO_PORTAL_UNIT", "custom.service")

    settings = get_settings()

    assert settings.portal_unit == "custom.service"


def test_get_settings_defaults_uv_bin_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PALMIMO_UV_BIN", raising=False)

    settings = get_settings()

    assert settings.uv_bin == "uv"


def test_get_settings_reads_uv_bin_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PALMIMO_UV_BIN", "/opt/uv/uv")

    settings = get_settings()

    assert settings.uv_bin == "/opt/uv/uv"


def test_get_settings_portal_dir_defaults_to_the_checkout_containing_this_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PALMIMO_PORTAL_DIR", raising=False)

    settings = get_settings()

    assert (settings.portal_dir / "palmimo_portal").is_dir()


def test_get_settings_reads_portal_dir_from_the_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PALMIMO_PORTAL_DIR", str(tmp_path))

    settings = get_settings()

    assert settings.portal_dir == tmp_path


def test_get_settings_defaults_update_channel_to_stable_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PALMIMO_UPDATE_CHANNEL", raising=False)

    settings = get_settings()

    assert settings.update_channel == "stable"


def test_get_settings_reads_update_channel_prerelease_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PALMIMO_UPDATE_CHANNEL", "prerelease")

    settings = get_settings()

    assert settings.update_channel == "prerelease"


def test_get_settings_falls_back_to_stable_and_warns_on_an_invalid_update_channel(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("PALMIMO_UPDATE_CHANNEL", "nightly")

    with caplog.at_level("WARNING", logger="palmimo_portal"):
        settings = get_settings()

    assert settings.update_channel == "stable"
    assert "nightly" in caplog.text


@pytest.mark.parametrize(
    "value,expected",
    [(None, None), ("0", False), ("false", False), ("off", False), ("1", True), ("true", True), ("on", True)],
)
def test_get_settings_controls_wifi_qr_setup(
    monkeypatch: pytest.MonkeyPatch, value: str | None, expected: bool | None
) -> None:
    if value is None:
        monkeypatch.delenv("PALMIMO_WIFI_QR_SETUP", raising=False)
    else:
        monkeypatch.setenv("PALMIMO_WIFI_QR_SETUP", value)
    assert get_settings().wifi_setup_enabled is expected


@pytest.mark.parametrize("root", ["app_data_dir", "app_data_trash_dir"])
def test_app_data_roots_reject_relative_paths(root: str, tmp_path: Path) -> None:
    relative = Path("relative-app-data")
    settings = Settings(
        app_data_dir=relative if root == "app_data_dir" else tmp_path / "data",
        app_data_trash_dir=relative if root == "app_data_trash_dir" else tmp_path / "trash",
    )

    assert not settings.app_data_roots_valid


@pytest.mark.parametrize("root", ["app_data_dir", "app_data_trash_dir"])
@pytest.mark.parametrize("protected", ["state_dir", "secrets_dir", "apps_dir", "static_dir", "portal_dir"])
@pytest.mark.parametrize("relationship", ["same", "child", "parent"])
def test_app_data_roots_reject_overlap_with_protected_directories(
    tmp_path: Path, root: str, protected: str, relationship: str
) -> None:
    protected_path = tmp_path / protected / "protected"
    conflicting = {
        "same": protected_path,
        "child": protected_path / "child",
        "parent": protected_path.parent,
    }[relationship]

    settings = Settings(
        app_data_dir=conflicting if root == "app_data_dir" else tmp_path / "data",
        app_data_trash_dir=conflicting if root == "app_data_trash_dir" else tmp_path / "trash",
        state_dir=tmp_path / "state_dir" / "protected",
        secrets_dir=tmp_path / "secrets_dir" / "protected",
        apps_dir=tmp_path / "apps_dir" / "protected",
        static_dir=tmp_path / "static_dir" / "protected",
        portal_dir=tmp_path / "portal_dir" / "protected",
    )

    assert not settings.app_data_roots_valid


def test_app_data_trash_rejects_a_symlink_to_the_state_directory(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    trash = tmp_path / "trash"
    trash.symlink_to(state_dir, target_is_directory=True)

    settings = Settings(state_dir=state_dir, app_data_dir=tmp_path / "data", app_data_trash_dir=trash)

    assert not settings.app_data_roots_valid
