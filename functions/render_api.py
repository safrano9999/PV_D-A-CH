"""Optional render route; only a fixed runner receives a JSON payload."""

import json
from pathlib import Path
import subprocess
import threading

from fastapi import APIRouter, HTTPException


router = APIRouter()
_slot = threading.Lock()
RUNNER = Path(__file__).resolve().parent.parent / "qgis-webhook-runner.py"


@router.post("/hooks/pv-dach-render")
def render(payload: dict):
    if not _slot.acquire(blocking=False):
        raise HTTPException(409, "a render is already running")
    try:
        result = subprocess.run(["/usr/bin/python3", str(RUNNER), "--stdin"], input=json.dumps(payload), text=True, capture_output=True, timeout=150)
        if result.returncode:
            try:
                message = json.loads(result.stderr).get("error", "render failed")
            except ValueError:
                message = "render failed"
            raise HTTPException(400, message)
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired as error:
        raise HTTPException(504, "render timed out") from error
    finally:
        _slot.release()
