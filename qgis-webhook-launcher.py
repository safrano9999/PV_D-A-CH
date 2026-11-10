#!/usr/bin/env python3
"""Start the shared QGIS webhook on a baremetal installation."""

import os
from pathlib import Path
import shutil
import sys


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "functions"))

from python_header import get, get_bool, get_port  # noqa: E402


def _webhook_binary():
    configured = get("PV_DACH_QGIS_WEBHOOK_SERVER_BINARY")
    candidates = [configured, shutil.which("webhook"), str(Path.home() / ".local/bin/webhook")]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise RuntimeError("webhook binary not found; run ./set_qgis_webhook_daemon.sh")


def main():
    enabled = get_bool("PV_DACH_QGIS_WEBHOOK_SERVER_ON", False)
    if "--check" in sys.argv:
        return 0 if enabled else 1
    if not enabled:
        print("PV_DACH_QGIS_WEBHOOK_SERVER_ON is disabled.")
        return 0

    token = get("PV_DACH_QGIS_WEBHOOK_SERVER_TOKEN")
    if len(token) < 32 or token.startswith("example"):
        raise RuntimeError("PV_DACH_QGIS_WEBHOOK_SERVER_TOKEN is required")
    port = get_port("PV_DACH_QGIS_WEBHOOK_SERVER_PORT", 9000)
    os.environ["PV_DACH_QGIS_RUNNER"] = str(ROOT / "qgis-webhook-runner.py")
    os.execv(
        _webhook_binary(),
        [
            "webhook",
            "-hooks",
            str(ROOT / "qgis-hooks.json.tmpl"),
            "-template",
            "-ip",
            "0.0.0.0",
            "-port",
            str(port),
        ],
    )


if __name__ == "__main__":
    raise SystemExit(main())
