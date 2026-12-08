"""Rendered configurations against the real Collector (CI pins the platform bundle's release)."""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from palmimo_portal.core.telemetry import (
    SCRAPERS,
    default_settings,
    render_collector_config,
    resolve_settings,
    settings_to_json,
)


COLLECTOR = os.environ.get("PALMIMO_TEST_OTELCOL_BIN")

pytestmark = pytest.mark.skipif(not COLLECTOR, reason="PALMIMO_TEST_OTELCOL_BIN is not set")


def _request(*, full: bool) -> dict[str, Any]:
    raw = json.loads(settings_to_json(default_settings()))
    raw.pop("schema")
    if full:
        raw["host_metrics"] = {"enabled": True, "interval_seconds": 10, "scrapers": list(SCRAPERS)}
        raw["destinations"] += [
            {
                "kind": "otlp_http",
                "label": "Backend",
                "signals": ["traces", "logs", "metrics"],
                "otlp_http": {
                    "endpoint": "http://127.0.0.1:9/v1",
                    "headers": [{"name": "Authorization", "value": "Bearer ${env:HOME} $x"}],
                    "compression": "gzip",
                    "queue_megabytes": 16,
                },
            },
            {
                "kind": "file",
                "label": "Expo",
                "signals": ["logs"],
                "file": {"path_prefix": "expo/day1-", "max_megabytes": 4, "max_backups": 1, "max_days": 0},
            },
        ]
    return raw


def _render(tmp_path: Path, *, full: bool, power: bool = False) -> Path:
    ids = iter(["abcd1234", "efgh5678"])
    raw = _request(full=full)
    if power and not full:
        raw["host_metrics"].update(enabled=True, scrapers=["power"])
    settings = resolve_settings(raw, default_settings(), id_factory=lambda: next(ids))
    text = render_collector_config(settings, platform_version=13 if power else None).decode()
    # The image launcher creates file parents and journal storage before validation.
    text = text.replace("/var/log/palmimo/telemetry", str(tmp_path / "log"))
    text = text.replace("/var/lib/palmimo/otelcol-state/queue", str(tmp_path / "queue"))
    for parent in {Path(e["path"]).parent for e in json.loads(text)["exporters"].values() if "path" in e}:
        parent.mkdir(parents=True, exist_ok=True)
    if power:
        (tmp_path / "queue" / "journald").mkdir(parents=True, exist_ok=True)
    config = tmp_path / "config.yaml"
    config.write_text(text)
    return config


@pytest.mark.parametrize(
    ("full", "power"),
    [(False, False), (True, False), (False, True), (True, True)],
    ids=["default", "full", "power-only", "full-with-power"],
)
def test_rendered_config_passes_collector_validation(tmp_path: Path, full: bool, power: bool) -> None:
    config = _render(tmp_path, full=full, power=power)

    result = subprocess.run(
        [COLLECTOR or "", "validate", f"--config={config}"], capture_output=True, text=True, timeout=60
    )

    assert result.returncode == 0, result.stderr


def test_rendered_config_starts_healthy_and_keeps_dollar_literal(tmp_path: Path) -> None:
    config = _render(tmp_path, full=True)
    log = tmp_path / "collector.log"
    with log.open("wb") as output:
        process = subprocess.Popen([COLLECTOR or "", f"--config={config}"], stdout=output, stderr=output)
    try:
        deadline = time.monotonic() + 30
        healthy = False
        while time.monotonic() < deadline and process.poll() is None:
            try:
                with urllib.request.urlopen("http://127.0.0.1:13133/", timeout=1) as response:
                    healthy = response.status == 200
            except OSError:
                time.sleep(0.2)
            if healthy:
                break
        assert healthy, log.read_text(errors="replace")[-4000:]
        printed = subprocess.run(
            [COLLECTOR or "", "print-config", "--mode=unredacted", f"--config={config}"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert printed.returncode == 0, printed.stderr
        assert "Bearer ${env:HOME} $x" in printed.stdout
    finally:
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
