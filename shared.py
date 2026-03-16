"""Shared config, constants, globals for PV D-A-CH."""

import os
import re as _re
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import create_engine

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


# ─── Constants ───────────────────────────────────────────────────────

ENV_FILE = ".PV_D-A-CHenv"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
CONFIG_FILE = "PV_D-A-CH.toml"
MAP_SOURCES_FILE = "map_sources.toml"

# ─── Mutable Globals (set from main, read everywhere via shared.VERBOSE) ──

VERBOSE = False
PROVIDER_KEYS = {}  # provider → [key1, key2, ...]
KEY_INDEX = {}      # provider → index des aktiven Keys

TYPE_MAP = {
    "float": "FLOAT",
    "int": "INT",
    "bool": "TINYINT(1)",
    "string": "VARCHAR(255)",
}


# ─── Env / DB ────────────────────────────────────────────────────────


def load_env():
    import sys
    env = dotenv_values(ENV_FILE)
    required = ("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME")
    missing = [k for k in required if not env.get(k)]
    if missing:
        print(f"✘ Fehlende Env-Variablen: {', '.join(missing)}")
        sys.exit(1)

    host_raw = env["DB_HOST"]
    if ":" in host_raw:
        host, port = host_raw.rsplit(":", 1)
        port = int(port)
    else:
        host, port = host_raw, 3306

    return {
        "host": host,
        "port": port,
        "user": env["DB_USER"],
        "password": env["DB_PASSWORD"],
        "database": env["DB_NAME"],
    }


def get_engine(db_cfg):
    url = f"mysql+pymysql://{db_cfg['user']}:{db_cfg['password']}@{db_cfg['host']}:{db_cfg['port']}/{db_cfg['database']}?charset=utf8mb4"
    return create_engine(url, pool_pre_ping=True)


# ─── Config ──────────────────────────────────────────────────────────


def load_config():
    """Lädt PV_D-A-CH.toml Konfiguration."""
    with open(CONFIG_FILE, "rb") as f:
        return tomllib.load(f)


_map_sources_cache = None


def load_map_sources():
    """Lädt map_sources.toml (gecached)."""
    global _map_sources_cache
    if _map_sources_cache is None:
        with open(MAP_SOURCES_FILE, "rb") as f:
            _map_sources_cache = tomllib.load(f)
    return _map_sources_cache


def get_map_source(plz, country):
    """Wählt Kartenquelle: plz exakt → plz Wildcard (längster Match) → land → default."""
    sources = load_map_sources()

    plz_sources = sources.get("plz", {})
    if plz in plz_sources:
        src = plz_sources[plz]
        result = {"url": src["url"], "type": src["type"], "layer": src.get("layer"), "name": src.get("name", plz)}
        if VERBOSE:
            print(f"  [VERBOSE] Map-Source PLZ={plz}: exakter Match → {result['name']}")
        return result

    best_match = None
    best_len = 0
    best_key = None
    for key, src in plz_sources.items():
        if "*" in key:
            prefix = key.replace("*", "")
            if plz.startswith(prefix) and len(prefix) > best_len:
                best_match = src
                best_len = len(prefix)
                best_key = key
    if best_match:
        result = {"url": best_match["url"], "type": best_match["type"], "layer": best_match.get("layer"), "name": best_match.get("name", plz)}
        if VERBOSE:
            print(f"  [VERBOSE] Map-Source PLZ={plz}: Wildcard '{best_key}' → {result['name']}")
        return result

    land_sources = sources.get("land", {})
    if country in land_sources:
        src = land_sources[country]
        result = {"url": src["url"], "type": src["type"], "layer": src.get("layer"), "name": src.get("name", country)}
        if VERBOSE:
            print(f"  [VERBOSE] Map-Source PLZ={plz}: Land '{country}' → {result['name']}")
        return result

    src = sources["default"]
    result = {"url": src["url"], "type": src["type"], "layer": src.get("layer"), "name": src.get("name", "default")}
    if VERBOSE:
        print(f"  [VERBOSE] Map-Source PLZ={plz}: Default → {result['name']}")
    return result


# ─── API Keys ────────────────────────────────────────────────────────


def load_api_keys():
    """Lädt API-Keys aus .PV_D-A-CHenv in os.environ für LiteLLM.
    Unterstützt Key-Rotation: ANTHROPIC_API_KEY, ANTHROPIC_API_KEY_2, _3, ..."""
    global PROVIDER_KEYS, KEY_INDEX
    env = dotenv_values(ENV_FILE)

    loaded = []
    for k, v in env.items():
        if k.endswith("_API_KEY") or _re.match(r'.+_API_KEY_\d+$', k):
            if v and k not in os.environ:
                os.environ[k] = v
                loaded.append(k)

    _env_to_provider = {"gemini": "gemini", "openai": "openai", "anthropic": "anthropic",
                        "groq": "groq", "mistral": "mistral", "xai": "xai"}
    buckets = {}
    for k, v in os.environ.items():
        if not v:
            continue
        m = _re.match(r'^(.+?)_API_KEY(?:_(\d+))?$', k)
        if not m:
            continue
        raw = m.group(1).lower()
        provider = _env_to_provider.get(raw, raw)
        idx = int(m.group(2)) if m.group(2) else 0
        buckets.setdefault(provider, {})[idx] = v

    PROVIDER_KEYS = {p: [v for _, v in sorted(d.items())] for p, d in buckets.items()}
    KEY_INDEX = {p: 0 for p in PROVIDER_KEYS}

    if VERBOSE:
        print(f"  [VERBOSE] API-Keys geladen: {', '.join(loaded) if loaded else 'keine neuen'}")
        multi = {p: len(ks) for p, ks in PROVIDER_KEYS.items() if len(ks) > 1}
        if multi:
            print(f"  [VERBOSE] Key-Rotation aktiv: {multi}")
        present = [f"{p}({len(ks)})" for p, ks in PROVIDER_KEYS.items()]
        print(f"  [VERBOSE] Provider: {', '.join(present) if present else 'keine'}")


# ─── Helpers ─────────────────────────────────────────────────────────


def _parse_coordinates(raw):
    """Parst Koordinaten-String mit optionalen N/S/E/W Suffixen."""
    s = raw.strip().upper()
    negate = False
    if s.endswith(("S", "W")):
        negate = True
        s = s[:-1].strip()
    elif s.endswith(("N", "E")):
        s = s[:-1].strip()
    val = float(s)
    return -val if negate else val
