from __future__ import annotations

import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import Literal

import pytest

from palmimo_portal.adapters.display_assets import DisplayAssetConverter
from palmimo_portal.adapters.display_previews import DisplayAssetPreviews
from palmimo_portal.ports import DisplayAssetConversion, DisplayBusyError
from palmimo_portal.testing.fakes import FakeClockPort, FakeDisplayAssetConverterPort, FakeDisplayAssetPreviews


@pytest.mark.parametrize("backend", ["disk", "fake"])
@pytest.mark.parametrize(("size", "count"), [(1, 9), (16 * 1024 * 1024, 4)])
def test_preview_limits_expire_the_oldest_token(tmp_path: Path, backend: str, size: int, count: int) -> None:
    converter = FakeDisplayAssetConverterPort(content=b"converted")
    store = (
        DisplayAssetPreviews(tmp_path / "previews", converter)
        if backend == "disk"
        else FakeDisplayAssetPreviews(converter, FakeClockPort().monotonic)
    )
    previews = [store.create("happy", b"x" * size, ".json") for _ in range(count)]
    oldest, *remaining = previews

    with store.open("happy", oldest.token) as opened:
        assert opened is None
    if backend == "disk":
        assert not oldest.path.exists()
        assert not oldest.source_path.exists()
    for preview in remaining:
        with store.open("happy", preview.token) as opened:
            assert opened == preview


@pytest.mark.parametrize("operation", ["create", "open"])
def test_preview_sweeps_expired_files_without_per_token_threads(tmp_path: Path, operation: str) -> None:
    clock = FakeClockPort()
    store = DisplayAssetPreviews(tmp_path / "previews", FakeDisplayAssetConverterPort(), clock.monotonic)
    thread_count = threading.active_count()
    expired = [store.create("happy", b"source", ".json") for _ in range(3)]
    clock.monotonic_value = 100
    active = store.create("happy", b"source", ".json")

    clock.monotonic_value = 600
    if operation == "create":
        store.create("happy", b"source", ".json")
    else:
        with store.open("happy", active.token) as opened:
            assert opened == active

    assert all(not preview.path.exists() and not preview.source_path.exists() for preview in expired)
    assert active.path.is_file()
    assert threading.active_count() <= thread_count + 1


@pytest.mark.parametrize("backend", ["disk", "fake"])
def test_preview_rejects_a_single_result_over_the_storage_limit(tmp_path: Path, backend: str) -> None:
    converter = FakeDisplayAssetConverterPort(content=b"x" * (64 * 1024 * 1024))
    store = (
        DisplayAssetPreviews(tmp_path / "previews", converter)
        if backend == "disk"
        else FakeDisplayAssetPreviews(converter, FakeClockPort().monotonic)
    )

    with pytest.raises(DisplayBusyError):
        store.create("happy", b"source", ".json")

    if backend == "disk":
        assert list((tmp_path / "previews").iterdir()) == []


def test_preview_eviction_keeps_a_leased_preview_readable(tmp_path: Path) -> None:
    store = DisplayAssetPreviews(tmp_path / "previews", FakeDisplayAssetConverterPort(content=b"converted"))
    leased, oldest_available, *_ = [store.create("happy", b"source", ".json") for _ in range(8)]

    with store.open("happy", leased.token) as opened:
        assert opened == leased
        store.create("happy", b"source", ".json")
        assert leased.path.read_bytes() == b"converted"
        assert leased.source_path.read_bytes() == b"source"
        with store.open("happy", oldest_available.token) as evicted:
            assert evicted is None


def test_preview_expiry_removes_file_but_waits_for_active_save(tmp_path: Path) -> None:
    clock = FakeClockPort()
    converter = FakeDisplayAssetConverterPort(content=b"converted")
    store = DisplayAssetPreviews(tmp_path / "previews", converter, clock.monotonic)
    preview = store.create("happy", b"source", ".json")

    with store.open("happy", preview.token) as opened:
        assert opened is not None
        clock.monotonic_value = 600
        store.delete(preview.token)
        assert preview.path.read_bytes() == b"converted"
    assert not preview.path.exists()
    with store.open("happy", preview.token) as opened:
        assert opened is None


def test_restarting_preview_store_invalidates_old_tokens_and_removes_files(tmp_path: Path) -> None:
    directory = tmp_path / "previews"
    store = DisplayAssetPreviews(directory, FakeDisplayAssetConverterPort())
    preview = store.create("happy", b"source", ".json")

    restarted = DisplayAssetPreviews(directory, FakeDisplayAssetConverterPort())

    assert not preview.path.exists()
    with restarted.open("happy", preview.token) as opened:
        assert opened is None
    store.delete(preview.token)


def test_saved_original_survives_restart_while_temporary_sources_are_removed(tmp_path: Path) -> None:
    directory = tmp_path / "display-assets" / "previews"
    store = DisplayAssetPreviews(directory, FakeDisplayAssetConverterPort())
    preview = store.create("happy", b"original", ".json")
    with store.save_original("happy", preview):
        pass

    restarted = DisplayAssetPreviews(directory, FakeDisplayAssetConverterPort())

    assert restarted.read_original("happy") == (b"original", "application/json")
    assert not preview.source_path.exists()
    assert not preview.path.exists()


@pytest.mark.parametrize("condition", ["symlink", "oversized"])
def test_saved_original_refuses_unsafe_files(tmp_path: Path, condition: str) -> None:
    store = DisplayAssetPreviews(tmp_path / "display-assets" / "previews", FakeDisplayAssetConverterPort())
    store.originals.mkdir()
    path = store.originals / "happy.png"
    if condition == "symlink":
        outside = tmp_path / "private"
        outside.write_bytes(b"private")
        path.symlink_to(outside)
    else:
        path.write_bytes(b"x" * (16 * 1024 * 1024 + 1))

    assert store.read_original("happy") is None


def test_restart_removes_legacy_preview_files_without_deleting_originals(tmp_path: Path) -> None:
    directory = tmp_path / "display-assets"
    originals = directory / "originals"
    originals.mkdir(parents=True)
    (originals / "happy.json").write_bytes(b"saved")
    legacy = directory / ("a" * 32 + ".bin")
    legacy.write_bytes(b"converted")

    store = DisplayAssetPreviews(directory / "previews", FakeDisplayAssetConverterPort())

    assert not legacy.exists()
    assert store.read_original("happy") == (b"saved", "application/json")


@pytest.mark.parametrize("backend", ["disk", "fake"])
def test_preview_allows_only_two_concurrent_conversions(tmp_path: Path, backend: str) -> None:
    both_entered = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    active = peak = 0

    class Converter(FakeDisplayAssetConverterPort):
        def convert_in_memory(self, src: Path, dst: Path) -> DisplayAssetConversion:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active == 2:
                    both_entered.set()
                wait = active <= 2
            try:
                if wait:
                    assert release.wait(5)
                return super().convert_in_memory(src, dst)
            finally:
                with lock:
                    active -= 1

    converter = Converter()
    store = (
        DisplayAssetPreviews(tmp_path / "previews", converter)
        if backend == "disk"
        else FakeDisplayAssetPreviews(converter, FakeClockPort().monotonic)
    )
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = [pool.submit(store.create, "happy", b"source", ".json") for _ in range(2)]
        try:
            assert both_entered.wait(2)
            with pytest.raises(DisplayBusyError):
                pool.submit(store.create, "happy", b"source", ".json").result(timeout=2)
        finally:
            release.set()
        for future in first:
            assert future.result(timeout=2).conversion.ok
    assert peak == 2
    assert store.create("happy", b"source", ".json").conversion.ok


def test_preview_unlink_failure_does_not_block_new_previews(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClockPort()
    store = DisplayAssetPreviews(tmp_path / "previews", FakeDisplayAssetConverterPort(), clock.monotonic)
    expired = store.create("happy", b"source", ".json")
    unlink = Path.unlink

    def fail_expired_file(path: Path, missing_ok: bool = False) -> None:
        if path == expired.path:
            raise PermissionError("preview cannot be removed")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_expired_file)
    clock.monotonic_value = 600
    next_preview = store.create("happy", b"next", ".json")

    assert not expired.source_path.exists()
    with store.open("happy", expired.token) as opened:
        assert opened is None
    with store.open("happy", next_preview.token) as opened:
        assert opened == next_preview


@pytest.mark.parametrize("failed_unlink", ["converted", "source"])
def test_preview_budget_counts_failed_unlinks_until_cleanup_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_unlink: str
) -> None:
    clock = FakeClockPort()
    mib = 1024 * 1024
    content = b"x" * (12 * mib)
    store = DisplayAssetPreviews(
        tmp_path / "previews", FakeDisplayAssetConverterPort(content=b"x" * (20 * mib)), clock.monotonic
    )
    expired = store.create("happy", content, ".json")
    leftover = expired.path if failed_unlink == "converted" else expired.source_path
    unlink = Path.unlink

    def fail_one_file(path: Path, missing_ok: bool = False) -> None:
        if path == leftover:
            raise PermissionError("preview cannot be removed")
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_one_file)
        clock.monotonic_value = 600
        next_preview = store.create("happy", content, ".json")
        newest = store.create("happy", content, ".json")
        assert leftover.is_file()
        assert sum(path.stat().st_size for path in store.directory.iterdir()) <= 64 * mib
        with store.open("happy", expired.token) as opened:
            assert opened is None
        with store.open("happy", next_preview.token) as opened:
            assert opened is None

    with store.open("happy", newest.token) as opened:
        assert opened == newest
    assert not leftover.exists()
    with store.open("happy", expired.token) as opened:
        assert opened is None


def test_preview_files_expire_without_another_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    removed = threading.Event()
    unlink = Path.unlink

    def observe_unlink(path: Path, missing_ok: bool = False) -> None:
        unlink(path, missing_ok=missing_ok)
        if path.suffix == ".json":
            removed.set()

    monkeypatch.setattr("palmimo_portal.adapters.display_previews.PREVIEW_TTL_SECONDS", 0.02)
    monkeypatch.setattr(Path, "unlink", observe_unlink)
    store = DisplayAssetPreviews(tmp_path / "previews", FakeDisplayAssetConverterPort())
    preview = store.create("happy", b"source", ".json")

    assert removed.wait(1)
    assert not preview.path.exists()
    assert not preview.source_path.exists()


def test_preview_retries_failed_unlinks_without_another_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    removed = threading.Event()
    unlink = Path.unlink
    failures = 0

    def fail_temporarily(path: Path, missing_ok: bool = False) -> None:
        nonlocal failures
        if path.suffix == ".bin" and failures < 2:
            failures += 1
            raise PermissionError("preview cannot be removed yet")
        unlink(path, missing_ok=missing_ok)
        if path.suffix == ".bin":
            removed.set()

    monkeypatch.setattr("palmimo_portal.adapters.display_previews.PREVIEW_TTL_SECONDS", 0.02)
    monkeypatch.setattr("palmimo_portal.adapters.display_previews._CLEANUP_RETRY_SECONDS", 0.02)
    monkeypatch.setattr(Path, "unlink", fail_temporarily)
    store = DisplayAssetPreviews(tmp_path / "previews", FakeDisplayAssetConverterPort())
    try:
        preview = store.create("happy", b"source", ".json")

        assert removed.wait(1)
        assert failures == 2
        assert not preview.path.exists()
        assert not preview.source_path.exists()
    finally:
        store.shutdown()


def test_preview_count_includes_failed_cleanup_until_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = DisplayAssetPreviews(tmp_path / "previews", FakeDisplayAssetConverterPort(content=b"output"))
    previews = [store.create("happy", b"source", ".json") for _ in range(8)]
    paths = {path for preview in previews for path in (preview.path, preview.source_path)}
    unlink = Path.unlink

    def fail_old_files(path: Path, missing_ok: bool = False) -> None:
        if path in paths:
            raise PermissionError("preview cannot be removed")
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_old_files)
        for preview in previews:
            store.delete(preview.token)
        with pytest.raises(DisplayBusyError):
            store.create("happy", b"new", ".json")
        assert set(store.directory.iterdir()) == paths

    assert store.create("happy", b"new", ".json").conversion.ok
    assert not any(path.exists() for path in paths)


def test_preview_evicts_before_writing_concurrent_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("palmimo_portal.adapters.display_previews.PREVIEW_MAX_BYTES", 64)
    entered = threading.Barrier(3)
    release = threading.Event()

    class Converter(FakeDisplayAssetConverterPort):
        def convert_in_memory(self, src: Path, dst: Path) -> DisplayAssetConversion:
            if src.read_bytes().startswith(b"upload"):
                entered.wait(2)
                assert release.wait(5)
            return super().convert_in_memory(src, dst)

    store = DisplayAssetPreviews(tmp_path / "previews", Converter())
    try:
        for _ in range(3):
            store.create("happy", b"x" * 20, ".json")
        with ThreadPoolExecutor(max_workers=2) as pool:
            previews = [pool.submit(store.create, "happy", b"upload" + b"x" * 10, ".json") for _ in range(2)]
            try:
                entered.wait(2)
                volume = sum(path.stat().st_size for path in store.directory.rglob("*") if path.is_file())
                assert volume <= 64
            finally:
                release.set()
            assert all(preview.result(timeout=2).conversion.ok for preview in previews)
    finally:
        store.shutdown()


def test_preview_limits_converter_writes_to_reserved_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("palmimo_portal.adapters.display_previews.PREVIEW_MAX_BYTES", 24)
    tool = tmp_path / "converter"
    tool.write_text(
        "#!/bin/sh\nset -e\nprintf '%s' '012345678901234567890123456789' > \"$4\"\n"
        'printf \'%s\\n\' \'{"ok":true,"kind":"vector","bytes":30,"crc32":"00000000","params":{}}\'\n'
    )
    tool.chmod(0o700)
    output_sizes: list[int] = []

    def run(
        argv: list[str], *, capture_output: bool, text: Literal[True], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(argv, capture_output=capture_output, text=text, timeout=timeout)
        output_sizes.extend(path.stat().st_size for path in (tmp_path / "previews").glob("*.bin"))
        return result

    store = DisplayAssetPreviews(tmp_path / "previews", DisplayAssetConverter(tool, run))
    try:
        with pytest.raises(DisplayBusyError):
            store.create("happy", b"input", ".json")
        assert output_sizes
        assert max(output_sizes) <= 19
        assert list(store.directory.iterdir()) == []
    finally:
        store.shutdown()


@pytest.mark.parametrize(("existing_sizes", "new_size", "evicted"), [((1,), 33, 0), ((1, 30), 34, 1)])
def test_preview_growth_preserves_tokens_that_fit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing_sizes: tuple[int, ...],
    new_size: int,
    evicted: int,
) -> None:
    monkeypatch.setattr("palmimo_portal.adapters.display_previews.PREVIEW_MAX_BYTES", 64)
    converter = FakeDisplayAssetConverterPort()
    store = DisplayAssetPreviews(tmp_path / "previews", converter)
    try:
        existing = [store.create("happy", b"x" * size, ".json") for size in existing_sizes]
        converter.content = b"x" * (new_size - 1)
        newest = store.create("happy", b"x", ".json")

        for preview in existing[:evicted]:
            with store.open("happy", preview.token) as opened:
                assert opened is None
        for preview in [*existing[evicted:], newest]:
            with store.open("happy", preview.token) as opened:
                assert opened == preview
    finally:
        store.shutdown()


@pytest.mark.parametrize("backend", ["disk", "fake"])
@pytest.mark.parametrize(("existing_sizes", "new_size"), [((1,) * 8, 1), ((62,), 3)])
def test_preview_returns_busy_while_leases_prevent_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str, existing_sizes: tuple[int, ...], new_size: int
) -> None:
    monkeypatch.setattr("palmimo_portal.adapters.display_previews.PREVIEW_MAX_BYTES", 64)
    monkeypatch.setattr("palmimo_portal.testing.fakes.PREVIEW_MAX_BYTES", 64)
    converter = FakeDisplayAssetConverterPort()
    store = (
        DisplayAssetPreviews(tmp_path / "previews", converter)
        if backend == "disk"
        else FakeDisplayAssetPreviews(converter, FakeClockPort().monotonic)
    )
    try:
        existing = [store.create("happy", b"x" * size, ".json") for size in existing_sizes]
        with ThreadPoolExecutor(max_workers=1) as pool, ExitStack() as leases:
            for preview in existing:
                assert leases.enter_context(store.open("happy", preview.token)) == preview
            blocked = pool.submit(store.create, "happy", b"x" * new_size, ".json")
            with pytest.raises(DisplayBusyError):
                blocked.result(timeout=1)
        assert store.create("happy", b"x" * new_size, ".json").conversion.ok
    finally:
        store.shutdown()
