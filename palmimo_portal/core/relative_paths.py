from __future__ import annotations

import unicodedata


def display_filename(name: str) -> str:
    return "".join("\ufffd" if unicodedata.category(char) in {"Cc", "Cs"} else char for char in name)


def is_relative_path(path: str) -> bool:
    return bool(path) and not path.startswith("/") and ".." not in path.split("/") and path == display_filename(path)
