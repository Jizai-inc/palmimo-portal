from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from palmimo_portal.adapters.telemetry_files import DirectoryTelemetryFilesPort
from palmimo_portal.core.telemetry import TelemetryValidationError
from palmimo_portal.core.telemetry_files import MAX_LINE_BYTES
from palmimo_portal.ports import TelemetryFileNotFoundError


@pytest.mark.parametrize("path", ["", "../x", "a/../x", "/etc/passwd", "a\x00b", "a\nb", "a\x7fb"])
@pytest.mark.parametrize("operation", ["tail", "open"])
def test_record_paths_reject_empty_absolute_traversal_and_control_characters(
    tmp_path: Path, path: str, operation: str
) -> None:
    port = DirectoryTelemetryFilesPort(tmp_path)
    with pytest.raises(TelemetryValidationError) as error:
        if operation == "tail":
            port.tail(path, 100)
        else:
            port.open(path)
    assert error.value.params["location"] == "path"


@pytest.mark.parametrize("kind", ["missing", "directory", "outside_link", "inside_link", "linked_directory", "fifo"])
@pytest.mark.parametrize("operation", ["tail", "open"])
def test_record_reads_reject_symlinks_and_non_regular_files(tmp_path: Path, kind: str, operation: str) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    if kind == "directory":
        (root / "target").mkdir()
    elif kind == "fifo":
        os.mkfifo(root / "target")
    elif kind in {"outside_link", "inside_link"}:
        source = (tmp_path if kind == "outside_link" else root) / "source"
        source.write_bytes(b"secret")
        (root / "target").symlink_to(source)
    elif kind == "linked_directory":
        directory = root / "real"
        directory.mkdir()
        (directory / "file").write_bytes(b"secret")
        (root / "target").symlink_to(directory, target_is_directory=True)
    port = DirectoryTelemetryFilesPort(root)
    with pytest.raises(TelemetryFileNotFoundError):
        if operation == "tail":
            port.tail("target/file" if kind == "linked_directory" else "target", 100)
        else:
            port.open("target/file" if kind == "linked_directory" else "target")


@pytest.mark.parametrize(
    ("content", "count", "expected", "truncated"),
    [
        (b"", 100, [], []),
        (b"a\nb\n", 100, [b"a", b"b"], [False, False]),
        (b"a\nb", 1, [b"b"], [False]),
        (b"\n\n", 100, [b"", b""], [False, False]),
        (b'a\n{"ok":true}\nnot json\n', 2, [b'{"ok":true}', b"not json"], [False, False]),
        (b"x" * MAX_LINE_BYTES + b"\n", 1, [b"x" * MAX_LINE_BYTES], [False]),
        (
            b"first\n" + b"x" * MAX_LINE_BYTES + b"tail\nlast",
            3,
            [b"first", b"x" * MAX_LINE_BYTES, b"last"],
            [False, True, False],
        ),
    ],
    ids=["empty", "fewer_lines", "no_final_newline", "empty_lines", "mixed_text", "limit", "oversized"],
)
def test_record_tail_returns_oldest_first_and_marks_oversized_lines(
    tmp_path: Path, content: bytes, count: int, expected: list[bytes], truncated: list[bool]
) -> None:
    (tmp_path / "file").write_bytes(content)
    lines = DirectoryTelemetryFilesPort(tmp_path).tail("file", count).lines
    assert [line.content for line in lines] == expected
    assert [line.truncated for line in lines] == truncated


def test_record_tail_reads_only_the_end_of_large_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "large"
    with path.open("wb") as handle:
        handle.seek(2 * 1024 * 1024 * 1024)
        handle.write(b"\nfirst\nsecond\n")
    port = DirectoryTelemetryFilesPort(tmp_path)
    original = port.open
    read_bytes = 0

    class Measured:
        def __init__(self, handle: Any) -> None:
            self.handle = handle

        def __getattr__(self, name: str) -> Any:
            return getattr(self.handle, name)

        def __enter__(self) -> Measured:
            return self

        def __exit__(self, *args: Any) -> None:
            self.handle.close()

        def read(self, size: int = -1) -> bytes:
            nonlocal read_bytes
            assert 0 <= size <= MAX_LINE_BYTES
            data: bytes = self.handle.read(size)
            read_bytes += len(data)
            return data

    def open_measured(name: str) -> tuple[Measured, int]:
        handle, size = original(name)
        return Measured(handle), size

    monkeypatch.setattr(port, "open", open_measured)
    assert [line.content for line in port.tail("large", 2).lines] == [b"first", b"second"]
    assert read_bytes <= MAX_LINE_BYTES


def test_record_listing_is_recursive_newest_first_and_excludes_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    root.mkdir()
    (root / "nested").mkdir()
    (root / "older").write_bytes(b"old")
    (root / "nested" / "newer").write_bytes(b"newer")
    os.utime(root / "older", (1, 1))
    os.utime(root / "nested" / "newer", (2, 2))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private").write_bytes(b"secret")
    (root / "outside").symlink_to(outside, target_is_directory=True)
    (root / "inside").symlink_to(root / "older")
    records = DirectoryTelemetryFilesPort(root).list_files()
    assert records is not None
    assert [(record.path, record.size, record.modified_at) for record in records] == [
        ("nested/newer", 5, 2),
        ("older", 3, 1),
    ]


@pytest.mark.parametrize("state", ["missing", "file", "unreadable"])
def test_record_listing_is_unavailable_when_root_cannot_be_read(tmp_path: Path, state: str) -> None:
    root = tmp_path / "logs"
    if state == "file":
        root.touch()
    elif state == "unreadable":
        root.mkdir(mode=0o000)
    try:
        assert DirectoryTelemetryFilesPort(root).list_files() is None
    finally:
        if root.is_dir():
            root.chmod(0o700)


def test_record_listing_skips_invalid_utf8_limits_depth_and_keeps_newest_thousand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager
    from itertools import chain
    from types import SimpleNamespace

    for index in range(1002):
        path = tmp_path / f"{index:04}.jsonl"
        path.touch()
        os.utime(path, (index, index))
    (tmp_path / "a" / "b" / "c").mkdir(parents=True)
    (tmp_path / "a" / "b" / "c" / "too-deep.jsonl").write_text("deep")
    allowed = tmp_path / "a" / "b" / "allowed.jsonl"
    allowed.touch()
    os.utime(allowed, (2000, 2000))
    original = os.scandir

    @contextmanager
    def entries(path: Any) -> Iterator[Any]:
        with original(path) as actual:
            yield chain(actual, [SimpleNamespace(name="\udcff")])

    monkeypatch.setattr(os, "scandir", entries)
    files = DirectoryTelemetryFilesPort(tmp_path).list_files()
    assert files is not None
    assert len(files) == 1000
    assert files[0].path == "a/b/allowed.jsonl"
    assert files[1].path == "1001.jsonl"
    assert files[-1].path == "0003.jsonl"
