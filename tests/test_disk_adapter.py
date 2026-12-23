from __future__ import annotations

import os
from pathlib import Path

import pytest

from palmimo_portal.adapters import disk
from palmimo_portal.adapters.disk import OsDiskPort
from palmimo_portal.ports import AppDataUsage


def _allocated(*paths: Path) -> int:
    return sum(path.lstat().st_blocks * 512 for path in paths)


def test_total_bytes_covers_the_free_bytes(tmp_path: Path) -> None:
    port = OsDiskPort()

    assert port.total_bytes(tmp_path) >= port.free_bytes(tmp_path) > 0


def test_usage_counts_a_file_hardlinked_between_paths_once(tmp_path: Path) -> None:
    app, cache = tmp_path / "app", tmp_path / "cache"
    app.mkdir()
    cache.mkdir()
    wheel, own = cache / "wheel", app / "own"
    wheel.write_bytes(b"x" * 65536)
    own.write_bytes(b"x" * 4096)
    (app / "installed").hardlink_to(wheel)

    assert OsDiskPort().usage([app, cache]) == AppDataUsage(bytes=_allocated(wheel, own), files=2)


def test_usage_treats_a_missing_path_as_empty(tmp_path: Path) -> None:
    app = tmp_path / "app"
    app.mkdir()
    file = app / "file"
    file.write_bytes(b"x")

    assert OsDiskPort().usage([tmp_path / "missing", app]) == AppDataUsage(bytes=_allocated(file), files=1)


def test_usage_does_not_follow_symlinks(tmp_path: Path) -> None:
    app, outside = tmp_path / "app", tmp_path / "outside"
    app.mkdir()
    outside.mkdir()
    (outside / "large").write_bytes(b"x" * 65536)
    link = app / "link"
    link.symlink_to(outside, target_is_directory=True)

    assert OsDiskPort().usage([app]) == AppDataUsage(bytes=_allocated(link), files=0)


def test_usage_shares_the_entry_limit_between_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(disk, "_MAX_USAGE_ENTRIES", 3)
    paths = [tmp_path / "app", tmp_path / "cache"]
    for path in paths:
        path.mkdir()
        for index in range(2):
            (path / str(index)).touch()

    usage = OsDiskPort().usage(paths)

    assert (usage.files, usage.truncated) == (3, True)


def test_usage_reports_an_unreadable_path_and_measures_the_rest(tmp_path: Path) -> None:
    app, private = tmp_path / "app", tmp_path / "private"
    app.mkdir()
    private.mkdir()
    file = app / "file"
    file.write_bytes(b"x")
    private.chmod(0)
    try:
        if os.access(private, os.R_OK):
            pytest.skip("process bypasses directory permissions")

        assert OsDiskPort().usage([private, app]) == AppDataUsage(bytes=_allocated(file), unreadable_dirs=1, files=1)
    finally:
        private.chmod(0o700)
