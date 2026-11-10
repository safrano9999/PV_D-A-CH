"""Validated TOML edits; preserve comments and publish complete files atomically."""

import os
from pathlib import Path
import re
import tempfile
import threading

import tomlkit


LOCK = threading.RLock()
BOOLEANS = {
    "": ("rescan", "auto", "do_imagery", "do_vision"),
    "imagery": ("overlay", "plain", "crop", "calibration", "savepic", "overlay_crop", "plain_crop"),
    "vision": ("store_image_blob",),
}
NUMBERS = {
    "": {"limit": (0, 100000), "sleep": (0, 3600), "plz_sleep": (0, 300)},
    "imagery": {"zoom": (1, 21), "edge": (1, 10000), "image_size": (64, 4096)},
    "vision": {"max_retries": (0, 10), "request_timeout": (1, 600), "batch_size": (1, 100)},
}


def atomic_toml(path, document):
    path = Path(path)
    content = tomlkit.dumps(document)
    tomlkit.parse(content)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
            if path.exists():
                os.chmod(temporary, path.stat().st_mode & 0o777)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def question_document(questions):
    if not isinstance(questions, list) or len(questions) > 100:
        raise ValueError("questions must be a list of at most 100 items")
    entries = {}
    for question in questions:
        key = str(question.get("key", "")).strip().replace(" ", "_").lower()
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", key) or key in entries:
            raise ValueError("question keys must be unique SQL identifiers")
        kind = question.get("type")
        if kind not in {"float", "int", "bool", "string"}:
            raise ValueError("invalid question type")
        entry = {"name": question.get("name", key), "type": kind, "question": question.get("question", ""), "active": question.get("active", True), "certainty": question.get("certainty", True)}
        if any(not isinstance(entry[k], str) or len(entry[k]) > 10000 for k in ("name", "question")) or any(type(entry[k]) is not bool for k in ("active", "certainty")):
            raise ValueError("invalid question fields")
        entries[key] = entry
    return {"questions": entries}


def save_defaults(path, data):
    if not isinstance(data, dict):
        raise ValueError("settings must be an object")
    with LOCK:
        document = tomlkit.parse(Path(path).read_text(encoding="utf-8"))
        changes = []
        for section, ranges in NUMBERS.items():
            source = data.get(section, {}) if section else data
            if not isinstance(source, dict):
                raise ValueError("settings sections must be objects")
            target = document.setdefault(section, tomlkit.table()) if section else document
            for key in BOOLEANS[section]:
                if key in source:
                    if type(source[key]) is not bool:
                        raise ValueError(f"{key} must be boolean")
                    target[key] = source[key]
                    changes.append(key)
            for key, (lower, upper) in ranges.items():
                if key in source:
                    value = source[key]
                    if type(value) is not int or not lower <= value <= upper:
                        raise ValueError(f"{key} must be between {lower} and {upper}")
                    target[key] = value
                    changes.append(key)
        vision = data.get("vision", {})
        for key in ("model", "fallback_models"):
            if key in vision:
                values = [vision[key]] if key == "model" else vision[key]
                if not isinstance(values, list) or len(values) > 20 or any(not isinstance(v, str) or not 1 <= len(v) <= 256 for v in values):
                    raise ValueError("invalid model selection")
                document["vision"][key] = vision[key]
                changes.append(key)
        atomic_toml(path, document)
        return changes
