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
    "string": "TEXT",
}


# ─── Env / DB ────────────────────────────────────────────────────────


def get_merged_env():
    """Merge runtime env with optional local env file.
    Priority: os.environ wins, .PV_D-A-CHenv fills missing values."""
    merged = dict(dotenv_values(ENV_FILE))
    for key, value in os.environ.items():
        if value:
            merged[key] = value
    return merged


def load_env():
    import sys
    env = get_merged_env()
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
    """Lädt API-Keys aus gemergter Env-Sicht in os.environ für LiteLLM.
    Unterstützt Key-Rotation: ANTHROPIC_API_KEY, ANTHROPIC_API_KEY_2, _3, ..."""
    global PROVIDER_KEYS, KEY_INDEX
    env = get_merged_env()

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


# ─── Model Discovery ─────────────────────────────────────────────


_ENV_TO_PROVIDER = {"google": "gemini"}

_NON_LLM_KEYS = frozenset({
    "OSM_API_TOKEN", "VISION_API_TOKEN", "TILE_PROVIDER_API_TOKEN",
})

_SKIP_PATTERNS = ("embed", "tts", "dall-e", "whisper", "moderat", "audio",
                  "realtime", "image", "search", "computer", "live")


def _parse_providers_from_env(env=None):
    """Scan merged env for *_API_KEY entries → {provider: primary_key}."""
    env = env or get_merged_env()
    providers = {}
    for key, value in env.items():
        if not key.endswith("_API_KEY") or not value:
            continue
        if key in _NON_LLM_KEYS:
            continue
        raw = key.removesuffix("_API_KEY").lower()
        provider = _ENV_TO_PROVIDER.get(raw, raw)
        providers[provider] = value
    return providers


def _get_models_for_provider(provider):
    """Get chat models for a provider via litellm registry."""
    try:
        import litellm
        all_models = litellm.models_by_provider.get(provider, [])
        prefix = f"{provider}/"
        bare = [m[len(prefix):] if m.startswith(prefix) else m for m in all_models]
        known = set(litellm.model_cost.keys())
        chat = [m for m in bare if f"{provider}/{m}" in known or m in known]
        return sorted(m for m in chat if not any(s in m.lower() for s in _SKIP_PATTERNS))
    except Exception:
        return []


def get_kilocode_models(api_key):
    """Fetch available models from Kilo.ai API."""
    try:
        import urllib.request
        import json
        req = urllib.request.Request(
            "https://api.kilo.ai/api/gateway/models",
            headers={"Authorization": f"Bearer {api_key}"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        models = []
        for m in (data.get("data", data) if isinstance(data, dict) else data):
            model_id = m.get("id", "") if isinstance(m, dict) else str(m)
            if model_id:
                models.append(model_id)
        return sorted(m for m in models if not any(s in m.lower() for s in _SKIP_PATTERNS))
    except Exception:
        return []


def get_ollama_models():
    """Detect Ollama models via podman/docker/local."""
    import subprocess
    for cmd in [["podman", "exec", "ollama", "ollama", "list"],
                ["docker", "exec", "ollama", "ollama", "list"],
                ["ollama", "list"]]:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
            if result.returncode != 0:
                continue
            models = [line.split()[0] for line in result.stdout.strip().splitlines()[1:] if line.split()]
            if models:
                return sorted(models)
        except Exception:
            pass
    return []


def build_model_registry():
    """Build {provider: [model1, model2, ...]} from env keys + ollama + kilocode.
    Calls load_api_keys() first to ensure env is populated."""
    load_api_keys()

    registry = {}
    providers = _parse_providers_from_env(get_merged_env())

    for provider, api_key in providers.items():
        if provider == "kilocode":
            models = get_kilocode_models(api_key)
            if models:
                registry["kilocode"] = models
            continue
        models = _get_models_for_provider(provider)
        if models:
            registry[provider] = models

    # Ollama (local)
    ollama = get_ollama_models()
    if ollama:
        registry["ollama"] = ollama

    if VERBOSE:
        for p, ms in registry.items():
            print(f"  [VERBOSE] {p}: {len(ms)} models")

    return registry


def rotate_key(provider):
    """Rotate to next API key for provider. Returns (new_key, key_num, total) or None."""
    keys = PROVIDER_KEYS.get(provider, [])
    if len(keys) <= 1:
        return None
    nxt = KEY_INDEX.get(provider, 0) + 1
    if nxt >= len(keys):
        return None
    KEY_INDEX[provider] = nxt
    os.environ[f"{provider.upper()}_API_KEY"] = keys[nxt]
    return keys[nxt], nxt + 1, len(keys)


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
