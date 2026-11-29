#!/usr/bin/env python3
"""Supervise QGIS, its MCP server and PV-D-A-CH with fixed internal ports."""

import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "functions"))
from python_header import get


def main():
    for key in ("PV_DACH_MCP_TOKEN", "PV_DACH_API_TOKEN"):
        if len(get(key)) < 32 or get(key).startswith("example"):
            raise ValueError(f"{key} must contain at least 32 characters")
    os.environ.update(DISPLAY=":99", QT_QPA_PLATFORM="xcb", QGIS_MCP_TOKEN=secrets.token_hex(32),
                      PV_DACH_RENDER_API="true", XDG_RUNTIME_DIR="/tmp/pv-dach-runtime")
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    runtime.mkdir(mode=0o700, exist_ok=True)
    # Persist writable application settings without bind-mounting the image's source.
    data = Path("/data/app")
    data.mkdir(parents=True, exist_ok=True)
    for name in ("PV_D-A-CH.toml", "vision_questions.toml", "map_sources.toml", "calibration.toml", "references.toml"):
        if not (data / name).exists():
            shutil.copyfile(ROOT / name, data / name)
    os.environ["PV_DACH_CONFIG_DIR"] = str(data)
    os.chdir(data)
    children = []
    def start(args):
        process = subprocess.Popen(args)
        children.append(process)
        return process
    def stop(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        start(["Xvfb", ":99", "-screen", "0", "1280x1024x24", "-nolisten", "tcp"])
        for _ in range(100):
            if Path("/tmp/.X11-unix/X99").exists():
                break
            if children[0].poll() is not None:
                raise RuntimeError("Xvfb failed to start")
            time.sleep(0.1)
        else:
            raise TimeoutError("Xvfb display did not become ready")
        start(["qgis", "--nologo", "--noplugins", "--noversioncheck", "--profiles-path", "/data/qgis-profiles", "--code", str(ROOT / "qgis-mcp-startup.py")])
        deadline = time.monotonic() + 120
        while True:
            if any(p.poll() is not None for p in children):
                raise RuntimeError("QGIS or Xvfb exited during startup")
            try:
                with socket.create_connection(("127.0.0.1", 9876), timeout=1):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("QGIS MCP plugin did not become ready")
                time.sleep(0.5)
        start([sys.executable, "-m", "uvicorn", "webui:app", "--app-dir", str(ROOT), "--host", "0.0.0.0", "--port", "9000", "--workers", "1"])
        start([sys.executable, "-m", "uvicorn", "functions.mcp_transport:create_app", "--factory",
               "--app-dir", str(ROOT), "--host", "0.0.0.0", "--port", "8000"])
        while all(p.poll() is None for p in children):
            time.sleep(0.5)
        raise RuntimeError("a required service exited")
    finally:
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    main()
