"""Shared config, constants, globals for PV D-A-CH."""

from python_header import get  # noqa: F401 — loads .env

import os
from pathlib import Path
from urllib.parse import quote_plus

import requests
from sqlalchemy import create_engine

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


# ─── Constants ───────────────────────────────────────────────────────

ENV_FILE = ".env"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
CONFIG_FILE = "PV_D-A-CH.toml"
MAP_SOURCES_FILE = "map_sources.toml"
OPENAI_COMPATIBLE_BASE_KEYS = ("OPENAI_API_BASE", "OPENAI_BASE_URL", "OPENAI_URL")
DEFAULT_MODEL_ENV_KEYS = ("PV_DACH_LITELLM_MODEL",)

# ─── Mutable Globals (set from main, read everywhere via shared.VERBOSE) ──

VERBOSE = False

TYPE_MAP = {
    "float": "FLOAT",
    "int": "INT",
    "bool": "BOOLEAN",
    "string": "TEXT",
}


# ─── Env / DB ────────────────────────────────────────────────────────


def get_merged_env():
    """Return current environment (already merged by python_header)."""
    return dict(os.environ)


def _env_value(env, *keys):
    for key in keys:
        value = (env.get(key) or "").strip().strip('"').strip("'")
        if value:
            return value
    return ""


def get_openai_compatible_api_base(env=None):
    """Return the configured OpenAI-compatible base URL, if any."""
    env = env or get_merged_env()
    for key in OPENAI_COMPATIBLE_BASE_KEYS:
        value = _env_value(env, key)
        if value:
            return value.rstrip("/")

    litellm_url = _env_value(env, "LITELLM_URL").rstrip("/")
    litellm_port = _env_value(env, "LITELLM_PORT")
    if litellm_url:
        if litellm_port:
            litellm_url = f"{litellm_url}:{litellm_port}"
        if not litellm_url.endswith("/v1"):
            litellm_url = f"{litellm_url}/v1"
        return litellm_url.rstrip("/")
    return ""


def get_openai_compatible_api_key(env=None):
    """Return the configured OpenAI-compatible bearer key, if any."""
    env = env or get_merged_env()
    return _env_value(env, "LITELLM_API_KEY", "OPENAI_API_KEY", "OPENAI_KEY")


def ensure_openai_compatible_api(env=None):
    """Validate that the proxy route needed by vision calls is configured."""
    env = env or get_merged_env()
    api_base = get_openai_compatible_api_base(env)
    if not api_base:
        raise RuntimeError("LITELLM_URL or OPENAI-compatible API base is not configured.")
    return {
        "api_base": api_base,
        "has_api_key": bool(get_openai_compatible_api_key(env)),
    }


def get_openai_compatible_client(env=None, timeout=None):
    """Return an OpenAI SDK client configured for the OpenAI-compatible proxy."""
    env = env or get_merged_env()
    info = ensure_openai_compatible_api(env)
    api_key = get_openai_compatible_api_key(env) or "not-needed"
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise RuntimeError("Python package 'openai' is required for vision calls.") from exc
    kwargs = {
        "api_key": api_key,
        "base_url": info["api_base"],
    }
    if timeout:
        kwargs["timeout"] = timeout
    return OpenAI(**kwargs)


def use_openai_compatible_api(env=None):
    """Whether model calls should be routed to an OpenAI-compatible HTTP API."""
    return bool(get_openai_compatible_api_base(env))


def get_default_model_override(env=None):
    """Return default model override from env, if configured."""
    env = env or get_merged_env()
    for key in DEFAULT_MODEL_ENV_KEYS:
        value = (env.get(key) or "").strip().strip('"').strip("'")
        if value:
            return value
    return ""


def load_env():
    import sys
    env = get_merged_env()
    db_url = _env_value(env, "PV_DACH_DATABASE_URL", "DATABASE_URL")
    backend = normalize_db_backend(_env_value(env, "PV_DACH_DB_BACKEND", "DB_BACKEND", "DB_DIALECT"))
    if db_url:
        return {
            "backend": backend or backend_from_url(db_url),
            "url": db_url,
        }

    db_values = {
        "host": _env_value(env, "PV_DACH_DB_HOST", "DB_HOST"),
        "port": _env_value(env, "PV_DACH_DB_PORT", "DB_PORT"),
        "user": _env_value(env, "PV_DACH_DB_USER", "DB_USER"),
        "password": _env_value(env, "PV_DACH_DB_PASSWORD", "DB_PASSWORD"),
        "database": _env_value(env, "PV_DACH_DB_NAME", "DB_NAME"),
    }
    missing = [f"PV_DACH_DB_{name.upper()}" for name, value in db_values.items() if not value]
    if missing:
        print(f"✘ Fehlende Env-Variablen: {', '.join(missing)}")
        sys.exit(1)

    host = db_values["host"]
    port = int(db_values["port"])

    if not backend:
        backend = "postgresql" if port == 5432 else "mysql"

    return {
        "backend": backend,
        "host": host,
        "port": port,
        "user": db_values["user"],
        "password": db_values["password"],
        "database": db_values["database"],
    }


def get_engine(db_cfg):
    if db_cfg.get("url"):
        url = db_cfg["url"]
    elif db_cfg.get("backend") == "postgresql":
        user = quote_plus(db_cfg["user"])
        password = quote_plus(db_cfg["password"])
        url = f"postgresql+psycopg://{user}:{password}@{db_cfg['host']}:{db_cfg['port']}/{db_cfg['database']}"
    else:
        user = quote_plus(db_cfg["user"])
        password = quote_plus(db_cfg["password"])
        url = f"mysql+pymysql://{user}:{password}@{db_cfg['host']}:{db_cfg['port']}/{db_cfg['database']}?charset=utf8mb4"
    return create_engine(url, pool_pre_ping=True)


def normalize_db_backend(value):
    raw = (value or "").strip().lower()
    aliases = {
        "postgres": "postgresql",
        "postgresql": "postgresql",
        "psql": "postgresql",
        "mysql": "mysql",
        "mariadb": "mysql",
    }
    return aliases.get(raw, raw)


def backend_from_url(url):
    lower = (url or "").strip().lower()
    if lower.startswith(("postgresql://", "postgres://", "postgresql+", "postgres+")):
        return "postgresql"
    if lower.startswith(("mysql://", "mysql+", "mariadb://", "mariadb+")):
        return "mysql"
    return "mysql"


def default_db_port(backend):
    return 5432 if normalize_db_backend(backend) == "postgresql" else 3306


def db_backend_name():
    """Return the normalized backend name from merged env."""
    env = get_merged_env()
    return normalize_db_backend(_env_value(env, "PV_DACH_DB_BACKEND", "DB_BACKEND", "DB_DIALECT")) or "mysql"


def numeric_prefix_sort_expr(column_name):
    """Return a dialect-safe SQL expression to sort by a leading numeric prefix."""
    if db_backend_name() == "postgresql":
        return (
            f"CASE WHEN {column_name} ~ '^[0-9]+' "
            f"THEN CAST(SUBSTRING({column_name} FROM '^[0-9]+') AS INTEGER) END"
        )
    return (
        f"CASE WHEN {column_name} REGEXP '^[0-9]+' "
        f"THEN CAST({column_name} AS UNSIGNED) END"
    )


# ─── Config ──────────────────────────────────────────────────────────


def load_config():
    """Lädt PV_D-A-CH.toml Konfiguration."""
    with open(CONFIG_FILE, "rb") as f:
        cfg = tomllib.load(f)

    default_model = get_default_model_override()
    if default_model:
        cfg.setdefault("vision", {})["model"] = default_model

    return cfg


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


# ─── Model Discovery ─────────────────────────────────────────────


def _group_model_ids(model_ids):
    """Convert raw model ids into {provider: [model_name, ...]}."""
    registry = {}
    for model_id in model_ids:
        model_id = (model_id or "").strip()
        if not model_id:
            continue
        provider, model_name = _split_model_id(model_id)
        registry.setdefault(provider, [])
        if model_name not in registry[provider]:
            registry[provider].append(model_name)
    for provider in registry:
        registry[provider].sort()
    return registry


def _configured_model_ids():
    """Return configured default + fallback model ids from TOML."""
    vision_cfg = load_config().get("vision", {})
    models = [vision_cfg.get("model")] + vision_cfg.get("fallback_models", [])
    return [model.strip() for model in models if isinstance(model, str) and model.strip()]


def _split_model_id(model_id):
    """Split a model id into provider and display name."""
    if "/" in model_id:
        provider, _, model_name = model_id.partition("/")
        return provider, model_name
    return _infer_provider_for_model(model_id), model_id


def _infer_provider_for_model(model_id):
    """Best-effort provider inference for slashless LiteLLM model ids."""
    lower = model_id.lower()
    if lower.startswith(("gemini", "imagen", "veo", "learnlm", "lyria")):
        return "gemini"
    if lower.startswith("claude"):
        return "anthropic"
    if lower.startswith(("grok", "xai-")):
        return "xai"
    if lower.startswith((
        "mistral", "ministral", "codestral", "magistral", "pixtral",
        "devstral", "open-mistral", "open-mixtral",
    )):
        return "mistral"
    if lower.startswith(("kimi", "moonshot")):
        return "moonshot"
    if lower.startswith((
        "gpt", "chatgpt", "o1", "o3", "o4", "dall-e",
        "whisper", "tts", "text-embedding", "codex",
    )):
        return "openai"
    return "openai"


def get_openai_compatible_models(env=None):
    """Fetch model ids from an OpenAI-compatible /models endpoint."""
    env = env or get_merged_env()
    base = get_openai_compatible_api_base(env)
    if not base:
        return []

    url = f"{base}/models"
    headers = {}
    api_key = _env_value(env, "LITELLM_API_KEY", "OPENAI_API_KEY", "OPENAI_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        response = requests.get(url, headers=headers, timeout=10)
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        if VERBOSE:
            print(f"  [VERBOSE] OpenAI-compatible model fetch fehlgeschlagen: {exc}")
        return []

    model_ids = []
    for entry in payload.get("data", []) or []:
        model_id = (entry or {}).get("id")
        if model_id:
            model_ids.append(model_id)

    return sorted(set(model_ids))


def build_model_registry():
    """Build {provider: [model1, model2, ...]} from proxy discovery + TOML defaults."""
    env = get_merged_env()
    discovered = get_openai_compatible_models(env)
    configured = _configured_model_ids()
    registry = _group_model_ids(discovered + configured)

    if VERBOSE:
        base = get_openai_compatible_api_base(env) or "not configured"
        print(f"  [VERBOSE] OpenAI-compatible API: {base}")
        print(f"  [VERBOSE] Modelle: {len(discovered)} entdeckt, {len(configured)} konfiguriert")
        for p, ms in registry.items():
            print(f"  [VERBOSE] {p}: {len(ms)} models")

    return registry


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
