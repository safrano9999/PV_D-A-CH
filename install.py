#!/usr/bin/env python3
"""PV D-A-CH Installer – venv anlegen, interaktiv konfigurieren, DB bootstrappen."""

import getpass
import os
import subprocess
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
VENV = HERE / "venv"
REQ = HERE / "requirements.txt"
ENV_FILE = HERE / ".PV_D-A-CHenv"
ENV_EXAMPLE = HERE / ".PV_D-A-CHenv.example"
CONFIG_FILE = HERE / "PV_D-A-CH.toml"
OPENAI_COMPATIBLE_BASE_KEYS = ("OPENAI_API_BASE", "OPENAI_BASE_URL", "OPENAI_URL")
ALWAYS_UPGRADE = ["litellm"]


def run(cmd, **kwargs):
    print(f"  → {' '.join(str(c) for c in cmd)}")
    subprocess.check_call(cmd, **kwargs)


def load_env_file(path):
    env = {}
    if not path.exists():
        return env
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def merged_env():
    env = dict(os.environ)
    file_env = load_env_file(ENV_FILE)
    if not file_env and ENV_EXAMPLE.exists():
        file_env = load_env_file(ENV_EXAMPLE)
    env.update(file_env)
    return env


def openai_compatible_api_base(env):
    for key in OPENAI_COMPATIBLE_BASE_KEYS:
        value = env.get(key, "").strip()
        if value:
            return value.rstrip("/")
    return ""


def required_requirements(env):
    packages = []
    skip_litellm = bool(openai_compatible_api_base(env))
    for raw_line in REQ.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        pkg_name = line.split("==", 1)[0].split(">=", 1)[0].split("[", 1)[0].strip().lower()
        if skip_litellm and pkg_name == "litellm":
            continue
        packages.append(line)
    return packages


def upgrade_packages(env):
    if openai_compatible_api_base(env):
        return []
    return ALWAYS_UPGRADE[:]


def prompt_value(label, default="", secret=False, allow_empty=False):
    suffix = f" [{default}]" if default else ""
    while True:
        raw = getpass.getpass(f"{label}{suffix}: ") if secret else input(f"{label}{suffix}: ")
        value = raw.strip() or default
        if value or allow_empty:
            return value
        print("  Wert erforderlich.")


def prompt_choice(label, options, default):
    normalized = {opt.lower(): opt for opt in options}
    while True:
        value = prompt_value(label, default=default).lower()
        if value in normalized:
            return normalized[value]
        print(f"  Ungültig. Erlaubt: {', '.join(options)}")


def infer_api_key_var(model):
    provider = model.split("/", 1)[0].strip().lower() if "/" in model else ""
    mapping = {
        "openai": "OPENAI_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
        "gemini": "GEMINI_API_KEY",
        "google": "GEMINI_API_KEY",
        "groq": "GROQ_API_KEY",
        "mistral": "MISTRAL_API_KEY",
        "xai": "XAI_API_KEY",
        "kilocode": "KILOCODE_API_KEY",
    }
    return mapping.get(provider, "")


def current_default_model():
    in_vision = False
    for line in CONFIG_FILE.read_text().splitlines():
        stripped = line.strip()
        if stripped == "[vision]":
            in_vision = True
            continue
        if in_vision and stripped.startswith("[") and stripped.endswith("]"):
            break
        if in_vision and stripped.startswith("model ="):
            return stripped.split("=", 1)[1].strip().strip('"').strip("'")
    return "openai/gpt-5.4"


def set_default_model(model):
    lines = CONFIG_FILE.read_text().splitlines()
    out = []
    in_vision = False
    replaced = False

    for line in lines:
        stripped = line.strip()
        if stripped == "[vision]":
            in_vision = True
            out.append(line)
            continue
        if in_vision and stripped.startswith("[") and stripped.endswith("]"):
            if not replaced:
                out.append(f'model = "{model}"')
                replaced = True
            in_vision = False
        if in_vision and stripped.startswith("model ="):
            out.append(f'model = "{model}"')
            replaced = True
            continue
        out.append(line)

    if in_vision and not replaced:
        out.append(f'model = "{model}"')

    CONFIG_FILE.write_text("\n".join(out) + "\n")


def write_env_file(env):
    order = [
        "PV_DACH_PORT",
        "DB_BACKEND",
        "DB_HOST",
        "DB_PORT",
        "DB_USER",
        "DB_PASSWORD",
        "DB_NAME",
        "OPENAI_API_BASE",
        "DEFAULT_MODEL",
        "OPENAI_API_KEY",
        "OSM_API_TOKEN",
        "VISION_API_TOKEN",
        "TILE_PROVIDER_API_TOKEN",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY_2",
        "ANTHROPIC_API_KEY",
        "GROQ_API_KEY",
        "MISTRAL_API_KEY",
        "XAI_API_KEY",
        "KILOCODE_API_KEY",
    ]
    lines = []
    seen = set()
    for key in order:
        if key in env:
            lines.append(f"{key}={env.get(key, '')}")
            seen.add(key)
    for key in sorted(k for k in env if k not in seen):
        lines.append(f"{key}={env[key]}")
    ENV_FILE.write_text("\n".join(lines) + "\n")


def collect_env_interactively():
    print("Keine .PV_D-A-CHenv gefunden. Interaktive Einrichtung startet.\n")

    db_backend = prompt_choice("DB_BACKEND (mysql/postgres)", ["mysql", "postgres"], "mysql")
    default_port = "5432" if db_backend == "postgres" else "3306"
    db_host = prompt_value("DB Host", "127.0.0.1")
    db_port = prompt_value("DB Port", default_port)
    db_user = prompt_value("DB User", "pv_dach")
    db_password = prompt_value("DB Password", secret=True)
    db_name = prompt_value("DB Name", "pv_dach")
    web_port = prompt_value("Web UI Port", "8080")

    default_model = prompt_value("Default Vision Model", current_default_model())
    llm_mode = prompt_choice("LiteLLM Modus (local/http)", ["local", "http"], "local")

    env = {
        "PV_DACH_PORT": web_port,
        "DB_BACKEND": db_backend,
        "DB_HOST": db_host,
        "DB_PORT": db_port,
        "DB_USER": db_user,
        "DB_PASSWORD": db_password,
        "DB_NAME": db_name,
        "DEFAULT_MODEL": default_model,
    }

    if llm_mode == "http":
        env["OPENAI_API_BASE"] = prompt_value("OpenAI-compatible API Base", "http://127.0.0.1:4000/v1")
        env["OPENAI_API_KEY"] = prompt_value("Bearer/API Key (optional)", allow_empty=True, secret=True)
    else:
        key_var = infer_api_key_var(default_model)
        if key_var:
            key_value = prompt_value(f"{key_var} (optional)", allow_empty=True, secret=True)
            if key_value:
                env[key_var] = key_value

    set_default_model(default_model)
    write_env_file(env)
    print(f"\n✔ Env-Datei geschrieben: {ENV_FILE.name}")
    print(f"✔ Default-Modell gesetzt: {default_model}")
    return env


def bootstrap_database(python_bin):
    code = """
from sqlalchemy import MetaData
import shared
from db import build_table, db_healthcheck, ensure_osm_columns, ensure_runtime_columns, ensure_schema, ensure_vision_columns

db_cfg = shared.load_env()
engine = shared.get_engine(db_cfg)
db_healthcheck(engine)
metadata = MetaData()
build_table(metadata)
ensure_schema(engine, metadata)
config = shared.load_config()
ensure_runtime_columns(engine)
ensure_osm_columns(engine, config)
ensure_vision_columns(engine, config)
print("✔ DB-Schema initialisiert")
""".strip()
    run([str(python_bin), "-c", code], cwd=str(HERE))


def main():
    print("PV D-A-CH Installer\n")

    if not ENV_FILE.exists():
        env = collect_env_interactively()
    else:
        print(".PV_D-A-CHenv gefunden.")
        env = merged_env()

    if not VENV.exists():
        print("venv anlegen …")
        run([sys.executable, "-m", "venv", "--system-site-packages", str(VENV)])
    else:
        print("venv existiert bereits.")

    python_bin = VENV / "bin" / "python"
    pip = VENV / "bin" / "pip"

    print("\npip aktualisieren …")
    run([str(pip), "install", "--upgrade", "pip", "--quiet"])

    print("\nDependencies installieren …")
    packages = required_requirements(env)
    run([str(pip), "install", *packages, "--quiet"])

    upgrades = upgrade_packages(env)
    if upgrades:
        print(f"\nUpgrade: {', '.join(upgrades)} …")
        run([str(pip), "install", "--upgrade", *upgrades, "--quiet"])
    else:
        print("\nUpgrade: litellm übersprungen (OpenAI-kompatible HTTP-API aktiv).")

    print("\nDB-Schema initialisieren …")
    bootstrap_database(python_bin)

    print("\n✔ Fertig. Starten mit:")
    print(f"  {python_bin} webui.py")


if __name__ == "__main__":
    main()
