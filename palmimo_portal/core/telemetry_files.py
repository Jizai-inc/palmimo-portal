from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Literal, cast

from palmimo_portal.core.telemetry import (
    TelemetrySettings,
    TelemetryValidationError,
    render_collector_config,
)
from palmimo_portal.ports import TelemetryFileLine


MAX_LINE_BYTES = 1024 * 1024
MAX_TAIL_BYTES = 4 * 1024 * 1024
MAX_RECORD_FILES = 1000
MAX_RECORD_DEPTH = 3
MAX_JSON_DEPTH = 64


@dataclass(frozen=True)
class ParsedTelemetryLine:
    json_value: Any
    text: str | None
    truncated: bool


def validate_record_path(path: str) -> None:
    try:
        path.encode("utf-8")
    except UnicodeError:
        raise TelemetryValidationError("path", "invalid_relative_path") from None
    if (
        not path
        or path.startswith("/")
        or ".." in path.split("/")
        or any(unicodedata.category(c) == "Cc" for c in path)
    ):
        raise TelemetryValidationError("path", "invalid_relative_path")


def parse_record_line(line: TelemetryFileLine) -> ParsedTelemetryLine:
    text = line.content.decode("utf-8", errors="replace")
    if not line.truncated:
        try:
            value = json.loads(line.content)
            stack = [(value, 0)]
            while stack:
                item, depth = stack.pop()
                if isinstance(item, (dict, list)):
                    if depth >= MAX_JSON_DEPTH:
                        raise ValueError("Record JSON is too deep")
                    children = item.values() if isinstance(item, dict) else item
                    stack.extend((child, depth + 1) for child in children)
            json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
            return ParsedTelemetryLine(value, None, False)
        except (ValueError, UnicodeError, RecursionError):
            pass
    return ParsedTelemetryLine(None, text, line.truncated)


def active_record_paths(settings: TelemetrySettings, root: str) -> set[str]:
    config = json.loads(render_collector_config(settings))
    prefix = f"{root.rstrip('/')}/"
    return {
        exporter["path"].removeprefix(prefix)
        for name, exporter in config["exporters"].items()
        if name.startswith("file/") and exporter["path"].startswith(prefix)
    }


def record_signal(path: str) -> Literal["traces", "logs", "metrics"] | None:
    match = re.fullmatch(r".*(traces|logs|metrics)(?:-.*)?\.jsonl", path.rsplit("/", 1)[-1])
    return cast('Literal["traces", "logs", "metrics"]', match[1]) if match else None
