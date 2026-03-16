#!/usr/bin/env python3
"""PV D-A-CH – Photovoltaik-Potenzialanalyse für Deutschland, Österreich, Schweiz."""

import os
import sys
from pathlib import Path

# ─── Auto-Activate venv ─────────────────────────────────────────────
VENV = Path(__file__).resolve().parent / "venv"
if VENV.exists() and not sys.prefix.startswith(str(VENV)):
    venv_python = VENV / "bin" / "python3"
    if venv_python.exists():
        os.execv(str(venv_python), [str(venv_python)] + sys.argv)

import argparse
import base64
import csv
import io
import json
import math
import shutil
import subprocess
import time
from datetime import datetime, timezone

import requests
from dotenv import dotenv_values
from PIL import Image
from sqlalchemy import (
    Column,
    DateTime,
    Float,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    create_engine,
    text,
)
from sqlalchemy.dialects.mysql import DECIMAL

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

import re as _re

import litellm


ENV_FILE = ".PV_D-A-CHenv"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
CONFIG_FILE = "PV_D-A-CH.toml"
MAP_SOURCES_FILE = "map_sources.toml"

VERBOSE = False
PROVIDER_KEYS = {}  # provider → [key1, key2, ...]
KEY_INDEX = {}      # provider → index des aktiven Keys


# ─── Aufgabe 5: CLI Filter-Hilfsfunktionen ───────────────────────────


def parse_plz_filter(plz_str):
    """Parst PLZ-Filter: '20095, 200*, 20000-20999' -> SQL WHERE clause parts.
    Returns (clause_str, params_dict)."""
    parts = [p.strip() for p in plz_str.split(",")]
    clauses = []
    params = {}

    for i, part in enumerate(parts):
        if "-" in part and not part.startswith("-"):
            # Range: 75000-75999
            lo, hi = part.split("-", 1)
            params[f"plz_lo_{i}"] = lo.strip()
            params[f"plz_hi_{i}"] = hi.strip()
            clauses.append(f"plz BETWEEN :plz_lo_{i} AND :plz_hi_{i}")
        elif "*" in part:
            # Wildcard: 750* -> LIKE '750%'
            params[f"plz_like_{i}"] = part.replace("*", "%")
            clauses.append(f"plz LIKE :plz_like_{i}")
        else:
            # Einzeln: 75210
            params[f"plz_exact_{i}"] = part
            clauses.append(f"plz = :plz_exact_{i}")

    clause = " OR ".join(clauses)
    if len(clauses) > 1:
        clause = f"({clause})"
    return clause, params


def parse_street_filter(street_str):
    """Parst Street-Filter: 'berg*, hauptstraße' -> SQL WHERE clause parts."""
    parts = [p.strip() for p in street_str.split(",")]
    clauses = []
    params = {}

    for i, part in enumerate(parts):
        params[f"street_{i}"] = part.replace("*", "%").lower()
        clauses.append(f"LOWER(street) LIKE :street_{i}")

    clause = " OR ".join(clauses)
    if len(clauses) > 1:
        clause = f"({clause})"
    return clause, params


def parse_housenumbers_filter(hn_str):
    """Parst Housenumber-Filter: '1-3, 6' -> SQL WHERE clause parts.
    Ranges und Einzeln, Suffixe (a,b,c) immer inkludiert via LIKE."""
    parts = [p.strip() for p in hn_str.split(",")]
    clauses = []
    params = {}
    idx = 0

    for part in parts:
        if "-" in part:
            lo, hi = part.split("-", 1)
            lo, hi = int(lo.strip()), int(hi.strip())
            for num in range(lo, hi + 1):
                params[f"hn_{idx}"] = f"^{num}([^0-9]|$)"
                clauses.append(f"housenumber REGEXP :hn_{idx}")
                idx += 1
        else:
            params[f"hn_{idx}"] = f"^{part.strip()}([^0-9]|$)"
            clauses.append(f"housenumber REGEXP :hn_{idx}")
            idx += 1

    clause = " OR ".join(clauses)
    if len(clauses) > 1:
        clause = f"({clause})"
    return clause, params


def build_filter_clause(args):
    """Baut kombinierte WHERE-Clause aus allen Filtern. Returns (clause_str, params_dict)."""
    clauses = []
    params = {}

    if args.plz:
        plz_clause, plz_params = parse_plz_filter(args.plz)
        clauses.append(plz_clause)
        params.update(plz_params)

    if args.country:
        clauses.append("country = :country")
        params["country"] = args.country

    if args.street:
        street_clause, street_params = parse_street_filter(args.street)
        clauses.append(street_clause)
        params.update(street_params)

    if args.housenumbers:
        hn_clause, hn_params = parse_housenumbers_filter(args.housenumbers)
        clauses.append(hn_clause)
        params.update(hn_params)

    if clauses:
        clause = " AND ".join(clauses)
    else:
        clause = "1=1"

    if VERBOSE:
        print(f"  [VERBOSE] Filter-Clause: {clause}")
        if params:
            print(f"  [VERBOSE] Filter-Params: {params}")

    return clause, params


# ─── PLZ-Expansion ───────────────────────────────────────────────────

PLZ_LENGTH = {"DE": 5, "AT": 4, "CH": 4}


def expand_plz_wildcard(pattern, country):
    """Expandiert PLZ-Wildcard: '752*' → ['75200', '75201', ..., '75299'] je nach Landeslänge."""
    total_len = PLZ_LENGTH.get(country, 5)
    prefix = pattern.replace("*", "")
    missing = total_len - len(prefix)

    if missing <= 0:
        return [prefix[:total_len]]

    plzs = []
    for i in range(10 ** missing):
        plzs.append(prefix + str(i).zfill(missing))

    if VERBOSE:
        print(f"  [VERBOSE] Wildcard '{pattern}' ({country}, {total_len}-stellig) → {len(plzs)} PLZs ({plzs[0]}–{plzs[-1]})")
    return plzs


# ─── CLI ──────────────────────────────────────────────────────────────


def parse_args():
    parser = argparse.ArgumentParser(description="PV D-A-CH – OSM-Adressimport & PV-Analyse")
    parser.add_argument("--plz", type=str, help="PLZ-Filter: '20095', '200*', '20000-20999' (komma-getrennt)")
    parser.add_argument("--country", type=str, choices=["AT", "DE", "CH"], help="Land (AT, DE, CH)")
    parser.add_argument("--street", type=str, help="Straßen-Filter: 'berg*, hauptstraße' (komma-getrennt, Wildcard *)")
    parser.add_argument("--housenumbers", type=str, help="Hausnummer-Filter: '1-3, 6' (Ranges + Einzeln)")
    parser.add_argument("--osm-only", action="store_true", help="Nur OSM-Import durchführen")
    parser.add_argument("--stats-only", action="store_true", help="Nur Statistik anzeigen")
    parser.add_argument("--export", action="store_true", help="CSV-Export")
    parser.add_argument("--yard", action="store_true", help="Satellitenbilder als BLOB speichern")
    parser.add_argument("--source", type=str, choices=["qgis", "direct"], default=None, help="Bildquelle: qgis oder direct (Default: auto)")
    parser.add_argument("--limit", type=int, default=None, help="Anzahl Datensätze pro Durchlauf (Default: aus Config, 0 = alle)")
    parser.add_argument("--fill", action="store_true", help="Vision auch für bereits verarbeitete Adressen mit fehlenden Feldern ausführen")
    parser.add_argument("--rescan", action="store_true", help="Vision für alle Adressen erneut ausführen (überschreibt bestehende Ergebnisse)")
    parser.add_argument("--picsonly", action="store_true", help="Nur Bilder generieren (kein Vision-Call, kein Datenblatt-Text)")
    parser.add_argument("--noosm", action="store_true", help="OSM-Import überspringen, nur vorhandene DB-Daten nutzen")
    parser.add_argument("--verbose", action="store_true", help="Mehr Details ausgeben (SQL-Queries, Filter, Config)")
    parser.add_argument("--interactive", action="store_true", help="Interaktiver Modus: Kalibrierpunkt wählen, take/skip pro Gebäude")
    return parser.parse_args()


# ─── DB / Config ──────────────────────────────────────────────────────


def load_env():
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


def build_table(metadata):
    return Table(
        "pv_dach",
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("country", String(2), nullable=True),
        Column("plz", String(10), nullable=False),
        Column("address_id", String(64), nullable=False),
        Column("street", String(255)),
        Column("housenumber", String(50)),
        Column("city", String(100)),
        Column("lat", DECIMAL(10, 7)),
        Column("lon", DECIMAL(10, 7)),
        Column("osm_timestamp", DateTime),
        Column("osm_element_timestamp", DateTime, nullable=True),
        Column("vision_timestamp", DateTime, nullable=True),
        Column("imagery_timestamp", DateTime, nullable=True),
        Column("status", Integer, server_default="0"),
        Column("sat_image_blob", LargeBinary().with_variant(LargeBinary(length=2**24 - 1), "mysql"), nullable=True),
        UniqueConstraint("country", "plz", "address_id", name="uq_address_country"),
    )


def db_healthcheck(engine):
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        print("✔️  DB-Verbindung OK")
    except Exception as e:
        print(f"✘  DB-Verbindung fehlgeschlagen: {e}")
        sys.exit(1)


def ensure_schema(engine, metadata):
    metadata.create_all(engine)
    with engine.begin() as conn:
        cols = [r[0] for r in conn.execute(text("SHOW COLUMNS FROM pv_dach")).fetchall()]
        if "country" not in cols:
            conn.execute(text("ALTER TABLE pv_dach ADD COLUMN country VARCHAR(2) NULL AFTER id"))
            print("Migration: Spalte 'country' hinzugefügt")
        if "osm_element_timestamp" not in cols:
            conn.execute(text("ALTER TABLE pv_dach ADD COLUMN osm_element_timestamp DATETIME NULL"))
            print("Migration: Spalte 'osm_element_timestamp' hinzugefügt")
        if "imagery_timestamp" not in cols:
            conn.execute(text("ALTER TABLE pv_dach ADD COLUMN imagery_timestamp DATETIME NULL"))
            print("Migration: Spalte 'imagery_timestamp' hinzugefügt")

        # Status-Migration: VARCHAR 'offen'/'fertig' → INT 0/1/2
        col_info = conn.execute(text("SHOW COLUMNS FROM pv_dach WHERE Field='status'")).fetchone()
        if col_info and "varchar" in str(col_info[1]).lower():
            print("Migration: status VARCHAR → INT …")
            conn.execute(text("ALTER TABLE pv_dach ADD COLUMN status_new INT DEFAULT 0"))
            conn.execute(text("UPDATE pv_dach SET status_new = CASE WHEN status = 'fertig' THEN 2 ELSE 1 END"))
            conn.execute(text("ALTER TABLE pv_dach DROP COLUMN status"))
            conn.execute(text("ALTER TABLE pv_dach CHANGE status_new status INT DEFAULT 0"))
            print("Migration: status auf INT umgestellt (offen→1, fertig→2)")

        indexes = [r[2] for r in conn.execute(text("SHOW INDEX FROM pv_dach")).fetchall()]
        if "uq_address" in indexes:
            conn.execute(text("DROP INDEX uq_address ON pv_dach"))
            print("Migration: Alter Index 'uq_address' entfernt")
        if "uq_address_country" not in indexes:
            conn.execute(text(
                "CREATE UNIQUE INDEX uq_address_country ON pv_dach (country, plz, address_id)"
            ))
            print("Migration: Neuer Index 'uq_address_country' erstellt")


# ─── OSM Extra-Tags (Config-gesteuert) ────────────────────────────────


def parse_osm_extra_tags(config):
    """Liest [osm].extra_tags aus Config. Returns Liste von (osm_tag, db_column) Tupeln."""
    raw = config.get("osm", {}).get("extra_tags", "")
    if not raw:
        return []
    tags = [t.strip() for t in raw.split(",") if t.strip()]
    return [(tag, tag.replace(":", "_")) for tag in tags]


def ensure_osm_columns(engine, config):
    """Legt fehlende DB-Spalten für OSM extra_tags an."""
    extra = parse_osm_extra_tags(config)
    if not extra:
        if VERBOSE:
            print("  [VERBOSE] Keine OSM extra_tags konfiguriert")
        return
    with engine.begin() as conn:
        existing = {r[0] for r in conn.execute(text("SHOW COLUMNS FROM pv_dach")).fetchall()}
        if VERBOSE:
            print(f"  [VERBOSE] DB-Spalten vorhanden: {len(existing)}")
        for _osm_tag, col in extra:
            if col not in existing:
                conn.execute(text(f"ALTER TABLE pv_dach ADD COLUMN {col} VARCHAR(255) NULL"))
                print(f"Migration: OSM-Spalte '{col}' hinzugefügt")
            elif VERBOSE:
                print(f"  [VERBOSE] OSM-Spalte '{col}' existiert bereits")


# ─── Auto-Migration Vision (Config -> DB-Spalten) ────────────────────


TYPE_MAP = {
    "float": "FLOAT",
    "int": "INT",
    "bool": "TINYINT(1)",
    "string": "VARCHAR(255)",
}


def ensure_vision_columns(engine, config):
    """Liest Config-Keys und legt fehlende DB-Spalten an. Nur ADD, nie DROP/MODIFY."""
    questions = config["vision"]["questions"]

    with engine.begin() as conn:
        existing_cols = {r[0] for r in conn.execute(text("SHOW COLUMNS FROM pv_dach")).fetchall()}

        for key, spec in questions.items():
            col_type = TYPE_MAP.get(spec["type"], "VARCHAR(255)")
            if key not in existing_cols:
                conn.execute(text(f"ALTER TABLE pv_dach ADD COLUMN {key} {col_type} NULL"))
                print(f"Migration: Spalte '{key}' ({col_type}) hinzugefügt")
            elif VERBOSE:
                print(f"  [VERBOSE] Vision-Spalte '{key}' ({col_type}) existiert bereits")

            cert_key = f"{key}_certainty"
            if cert_key not in existing_cols:
                conn.execute(text(f"ALTER TABLE pv_dach ADD COLUMN {cert_key} FLOAT NULL"))
                print(f"Migration: Spalte '{cert_key}' (FLOAT) hinzugefügt")
            elif VERBOSE:
                print(f"  [VERBOSE] Certainty-Spalte '{cert_key}' existiert bereits")

        if "potential_kwp" not in existing_cols:
            conn.execute(text("ALTER TABLE pv_dach ADD COLUMN potential_kwp FLOAT NULL"))
            print("Migration: Spalte 'potential_kwp' (FLOAT) hinzugefügt")
        elif VERBOSE:
            print("  [VERBOSE] Spalte 'potential_kwp' existiert bereits")

        # Korrigierte Dachflächen-Spalten (Roof Slope Correction)
        for corr_col in ("roof_area_total_sqm_corrected", "roof_area_usable_sqm_corrected",
                         "roof_slope_multiplier_used"):
            if corr_col not in existing_cols:
                conn.execute(text(f"ALTER TABLE pv_dach ADD COLUMN {corr_col} FLOAT NULL"))
                print(f"Migration: Spalte '{corr_col}' (FLOAT) hinzugefügt")
            elif VERBOSE:
                print(f"  [VERBOSE] Spalte '{corr_col}' existiert bereits")


# ─── Aufgabe 1: Config-gesteuerter Prompt ────────────────────────────


def build_prompt(config, calibration_info=None, crop_info=None,
                 main_image_num=1, extra_image_labels=None):
    """Baut System- und User-Prompt dynamisch aus [vision.questions] und [vision.prompts] Config.
    main_image_num: Nummer des Hauptbilds (für Referenz im Text).
    extra_image_labels: Liste von (label_str, nummer) für Extra-Bilder."""
    vision_cfg = config["vision"]
    questions = vision_cfg["questions"]
    prompts_cfg = vision_cfg.get("prompts", {})
    system_instruction = vision_cfg.get("system_instruction", "")
    include_certainty = vision_cfg.get("include_certainty", False)

    lines = []
    json_keys = []

    for key, spec in questions.items():
        lines.append(f"- {key} ({spec['type']}): {spec['question']}")
        json_keys.append(f'  "{key}": <{spec["type"]}>')
        if include_certainty:
            json_keys.append(f'  "{key}_certainty": <float 0.0-1.0>')

    if include_certainty:
        lines.append("")
        lines.append("Für JEDEN Key musst du zusätzlich einen <key>_certainty Wert (float 0.0-1.0) angeben, der deine Sicherheit bei der Einschätzung widerspiegelt.")

    imagery_cfg = config.get("imagery", {})
    edge = imagery_cfg.get("edge", 120)
    img_size = imagery_cfg.get("image_size", 768)
    do_overlay = imagery_cfg.get("overlay", True)
    do_double = imagery_cfg.get("double", True)

    user_prompt = f"Bild {main_image_num}: Analysiere das Satellitenbild und beantworte folgende Fragen:\n\n"

    # Bild-Beschreibung aus TOML-Prompts
    if do_overlay and do_double:
        user_prompt += prompts_cfg.get("double_image",
            "Das Bild besteht aus zwei Hälften. Links: Satellitenbild mit dem Zielgebäude rot umrandet und beschriftet. Rechts: dasselbe Gebiet ohne Markierung. Analysiere NUR das markierte Gebäude.") + "\n"
    elif do_overlay:
        user_prompt += prompts_cfg.get("single_overlay",
            "Das Zielgebäude ist rot umrandet und beschriftet. Analysiere NUR dieses Gebäude.") + "\n"
    else:
        user_prompt += prompts_cfg.get("single_clean",
            "Das Zielgebäude befindet sich in der Bildmitte.") + "\n"

    # Scale Hint
    scale_hint = prompts_cfg.get("scale_hint", "Bildausschnitt: {scale}x{scale} Meter bei {img_size}x{img_size} Pixeln.")
    user_prompt += scale_hint.format(scale=edge, img_size=img_size) + "\n"

    # Extra-Bilder Beschreibungen (Crop, Kalibrierung, etc.)
    if extra_image_labels:
        user_prompt += "\n"
        for label, num in extra_image_labels:
            user_prompt += f"Bild {num}: {label}\n"

    # Calibration Hint (textuelle Zusatzinfo)
    if calibration_info:
        cal_hint = prompts_cfg.get("calibration_hint",
            "Das Referenzbild zeigt ein {ref_label} ({ref_dimensions}, {ref_area_sqm} m², {ref_din}). Nutze es zur Maßstab-Einschätzung.")
        user_prompt += cal_hint.format(**calibration_info) + "\n"

    # Crop Hint
    if crop_info:
        crop_hint = prompts_cfg.get("crop_hint",
            "Der Crop zeigt {crop_w}x{crop_h} Meter, 1:1 Pixel ohne Skalierung.")
        user_prompt += crop_hint.format(**crop_info) + "\n"

    user_prompt += "\n"
    user_prompt += "\n".join(lines)
    user_prompt += "\n\nAntworte als JSON-Objekt mit genau diesen Keys:\n{\n"
    user_prompt += ",\n".join(json_keys)
    user_prompt += "\n}"

    return system_instruction.strip(), user_prompt


# ─── Bild-Nummerierung ───────────────────────────────────────────────


def _stamp_number(image, number):
    """Stempelt eine Nummer oben links ins Bild (weißer Text, schwarzer Hintergrund)."""
    from PIL import ImageDraw, ImageFont

    img = image.copy()
    draw = ImageDraw.Draw(img)
    label = str(number)

    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 28)
    except (OSError, IOError):
        font = ImageFont.load_default()

    bbox = draw.textbbox((0, 0), label, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad = 6
    draw.rectangle([(4, 4), (4 + tw + pad * 2, 4 + th + pad * 2)], fill=(0, 0, 0, 200))
    draw.text((4 + pad, 4 + pad), label, fill=(255, 255, 255), font=font)
    return img


def _image_to_b64(image):
    """PIL Image → base64 JPEG string."""
    buf = io.BytesIO()
    image.save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode()


# ─── Aufgabe 3: Vision-Analyse mit Config-Keys ───────────────────────


def analyze_image_vision(image, config, osm_context=None, extra_images=None,
                         calibration_info=None, crop_info=None):
    """Sendet Bild(er) an LiteLLM Vision-Modell. Gibt geparsten JSON-Dict zurück oder None.
    extra_images: Liste von (PIL.Image, label_str) Tupeln für Kalibrierung/Crop.
    Jedes Bild bekommt eine fortlaufende Nummer ins Eck gestempelt."""
    vision_cfg = config["vision"]

    # Bilder nummerieren: Hauptbild = 1, dann Extra-Bilder fortlaufend
    num = 1
    stamped_main = _stamp_number(image, num)
    num += 1

    stamped_extras = []
    if extra_images:
        for extra_img, label in extra_images:
            stamped_extras.append((_stamp_number(extra_img, num), label, num))
            num += 1

    # Prompt bauen — mit Bildnummern
    system_prompt, user_prompt = build_prompt(config, calibration_info=calibration_info,
                                              crop_info=crop_info,
                                              main_image_num=1,
                                              extra_image_labels=[(label, n) for _, label, n in stamped_extras])

    if osm_context and config.get("osm", {}).get("include_in_vision", False):
        ctx_lines = [f"  {k}: {v}" for k, v in osm_context.items() if v]
        if ctx_lines:
            user_prompt += "\n\nBekannte OSM-Daten zu diesem Gebäude:\n" + "\n".join(ctx_lines)

    # Content-Parts: Text + nummerierte Bilder
    img_b64 = _image_to_b64(stamped_main)
    content_parts = [
        {"type": "text", "text": user_prompt},
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
    ]

    for stamped_img, label, n in stamped_extras:
        b64 = _image_to_b64(stamped_img)
        content_parts.append({"type": "text", "text": f"Bild {n}: {label}"})
        content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

    models = [vision_cfg["model"]] + vision_cfg.get("fallback_models", [])
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({
        "role": "user",
        "content": content_parts,
    })

    if VERBOSE:
        print(f"  [VERBOSE] Vision-Modellkette: {models}")
        print(f"  [VERBOSE] Prompt-Länge: {len(user_prompt)} Zeichen")
        print(f"  [VERBOSE] Bild-Größe: {len(img_b64)} bytes (base64)")

    for model in models:
        # Provider aus Modellname ableiten (z.B. "anthropic/claude-haiku-4-5" → "anthropic")
        provider = model.split("/")[0] if "/" in model else ""

        for attempt in range(vision_cfg.get("max_retries", 3)):
            try:
                if VERBOSE:
                    key_info = ""
                    keys = PROVIDER_KEYS.get(provider, [])
                    if len(keys) > 1:
                        idx = KEY_INDEX.get(provider, 0)
                        key_info = f" [key {idx+1}/{len(keys)}]"
                    print(f"  [VERBOSE] → {model}{key_info} (Versuch {attempt+1}/{vision_cfg.get('max_retries', 3)})")

                # Key-Rotation: aktuellen Key für den Provider mitgeben
                call_kwargs = {
                    "model": model,
                    "messages": messages,
                    "timeout": vision_cfg["request_timeout"],
                }
                keys = PROVIDER_KEYS.get(provider, [])
                if keys:
                    idx = KEY_INDEX.get(provider, 0)
                    call_kwargs["api_key"] = keys[idx]

                response = litellm.completion(**call_kwargs)
                content = response.choices[0].message.content
                content = content.strip()
                if content.startswith("```"):
                    content = content.split("\n", 1)[1] if "\n" in content else content[3:]
                    if content.endswith("```"):
                        content = content[:-3]
                    content = content.strip()
                result = json.loads(content)

                # Berechnetes Feld: potential_kwp
                module_count = result.get("potential_module_count")
                if module_count is not None:
                    result["potential_kwp"] = round(module_count * 430 / 1000, 2)

                return result
            except json.JSONDecodeError as e:
                print(f"  ⚠ {model} JSON-Parse-Fehler (Versuch {attempt+1}): {e}")
                continue
            except litellm.RateLimitError:
                keys = PROVIDER_KEYS.get(provider, [])
                nxt = KEY_INDEX.get(provider, 0) + 1
                if nxt < len(keys):
                    KEY_INDEX[provider] = nxt
                    print(f"  ⚠ Rate limit – rotiert zu {provider} Key {nxt+1}/{len(keys)}")
                    continue
                print(f"  ⚠ {model} Rate limit, alle Keys aufgebraucht")
                break  # nächstes Modell in der Fallback-Kette
            except Exception as e:
                print(f"  ⚠ {model} fehlgeschlagen (Versuch {attempt+1}): {e}")
                continue
        print(f"  ✘ {model} aufgegeben")

    return None


# ─── Aufgabe 4: DB-Writeback mit Config-Keys ─────────────────────────


def write_vision_result(engine, address_id, plz, country, result, config, store_blob=False, image=None):
    """Schreibt Vision-Ergebnis dynamisch aus Config-Keys in pv_dach-Tabelle."""
    vision_cfg = config["vision"]
    questions = vision_cfg["questions"]
    include_certainty = vision_cfg.get("include_certainty", False)

    set_parts = []
    params = {}

    for key in questions:
        if key in result:
            set_parts.append(f"{key} = :{key}")
            params[key] = result[key]
        if include_certainty:
            cert_key = f"{key}_certainty"
            if cert_key in result:
                set_parts.append(f"{cert_key} = :{cert_key}")
                params[cert_key] = result[cert_key]

    # potential_kwp (berechnetes Feld)
    if "potential_kwp" in result:
        set_parts.append("potential_kwp = :potential_kwp")
        params["potential_kwp"] = result["potential_kwp"]

    # Korrigierte Dachflächen (Roof Slope Correction)
    for corr_col in ("roof_area_total_sqm_corrected", "roof_area_usable_sqm_corrected",
                     "roof_slope_multiplier_used"):
        if corr_col in result:
            set_parts.append(f"{corr_col} = :{corr_col}")
            params[corr_col] = result[corr_col]

    set_parts.append("vision_timestamp = NOW()")
    set_parts.append("imagery_timestamp = NOW()")
    set_parts.append("status = 2")

    # Blob speichern wenn gewünscht
    if store_blob and image is not None:
        buf = io.BytesIO()
        image.save(buf, format="JPEG")
        set_parts.append("sat_image_blob = :blob")
        params["blob"] = buf.getvalue()

    set_clause = ", ".join(set_parts)
    params["aid"] = address_id
    params["plz"] = plz
    params["country"] = country

    with engine.begin() as conn:
        conn.execute(text(f"""
            UPDATE pv_dach SET {set_clause}
            WHERE address_id = :aid AND plz = :plz AND country = :country
        """), params)


# ─── Stats / OSM / Export / Map Sources / Image Fetch ─────────────────


def show_stats(engine, args=None):
    """Statistik anzeigen, optional mit Filtern."""
    where = "1=1"
    params = {}
    if args and (args.plz or args.country or args.street or args.housenumbers):
        where, params = build_filter_clause(args)

    with engine.connect() as conn:
        total = conn.execute(text(f"SELECT COUNT(*) FROM pv_dach WHERE {where}"), params).scalar()
        nodes = conn.execute(text(f"SELECT COUNT(*) FROM pv_dach WHERE {where} AND status=0"), params).scalar()
        ways = conn.execute(text(f"SELECT COUNT(*) FROM pv_dach WHERE {where} AND status=1"), params).scalar()
        done = conn.execute(text(f"SELECT COUNT(*) FROM pv_dach WHERE {where} AND status=2"), params).scalar()
    offen = nodes + ways
    print(f"Gesamt-Adressen: {total}")
    print(f"Offen:           {offen} ({nodes} Nodes, {ways} Ways)")
    print(f"Vision fertig:   {done}")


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
    # Exakter Match
    if plz in plz_sources:
        src = plz_sources[plz]
        result = {"url": src["url"], "type": src["type"], "layer": src.get("layer"), "name": src.get("name", plz)}
        if VERBOSE:
            print(f"  [VERBOSE] Map-Source PLZ={plz}: exakter Match → {result['name']}")
        return result

    # Wildcard-Match: "75*" matcht "75210". Längster Prefix gewinnt.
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


def fetch_osm(plz, country):
    """Holt Adress-Elemente UND Gebäudepolygone aus Overpass.
    Gibt (address_elements, building_ways) zurück."""
    query = f"""[out:json][timeout:90];
area["ISO3166-1"="{country}"]->.country;
area["postal_code"="{plz}"](area.country)->.searchArea;
(
  node["addr:street"]["addr:housenumber"](area.searchArea);
  way["addr:street"]["addr:housenumber"](area.searchArea);
  way["building"](area.searchArea);
);
out geom meta;"""

    print(f"Overpass-Abfrage für PLZ {plz} ({country}) …")
    if VERBOSE:
        print(f"  [VERBOSE] Overpass-URL: {OVERPASS_URL}")
        print(f"  [VERBOSE] Query:\n{query}")
    try:
        resp = requests.post(OVERPASS_URL, data={"data": query}, timeout=120)
        resp.raise_for_status()
        if VERBOSE:
            print(f"  [VERBOSE] HTTP {resp.status_code}, {len(resp.content)} bytes")
    except requests.RequestException as e:
        print(f"✘ Overpass-Fehler: {e}")
        sys.exit(1)

    data = resp.json()
    elements = data.get("elements", [])
    if not elements:
        print(f"Keine Adressen für PLZ {plz} gefunden – übersprungen.")
        return [], []

    # Trennen: Adress-Elemente vs. reine Gebäude-Ways (ohne Adresse)
    address_elements = []
    building_ways = []
    address_way_ids = set()

    for el in elements:
        tags = el.get("tags", {})
        has_address = "addr:street" in tags and "addr:housenumber" in tags
        if has_address:
            address_elements.append(el)
            if el["type"] == "way":
                address_way_ids.add(el["id"])
        elif el["type"] == "way" and "building" in tags:
            building_ways.append(el)

    # Ways die sowohl Adresse als auch Gebäude sind, sind schon in address_elements
    # und brauchen nicht nochmal in building_ways (haben bereits Polygon)

    print(f"{len(address_elements)} Adressen + {len(building_ways)} Gebäudepolygone von Overpass erhalten.")
    if VERBOSE:
        addr_nodes = sum(1 for e in address_elements if e["type"] == "node")
        addr_ways = sum(1 for e in address_elements if e["type"] == "way")
        print(f"  [VERBOSE] Adressen: {addr_nodes} Nodes, {addr_ways} Ways")
        print(f"  [VERBOSE] Gebäude-Ways (ohne Adresse): {len(building_ways)}")
    return address_elements, building_ways


def geom_to_wkt(el):
    """Extrahiert Polygon-WKT aus Overpass-Way-Geometry. Nodes geben None."""
    if el["type"] != "way":
        return None
    geom = el.get("geometry", [])
    if not geom:
        return None
    coords = ", ".join(f"{p['lon']} {p['lat']}" for p in geom)
    return f"POLYGON(({coords}))"


def point_in_polygon(lat, lon, geom_points):
    """Ray-Casting: prüft ob (lat, lon) innerhalb des Polygons liegt.
    geom_points = Liste von {lat, lon} Dicts (Overpass geometry)."""
    n = len(geom_points)
    inside = False
    j = n - 1
    for i in range(n):
        yi, xi = geom_points[i]["lat"], geom_points[i]["lon"]
        yj, xj = geom_points[j]["lat"], geom_points[j]["lon"]
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def match_building_polygons(address_elements, building_ways):
    """Ordnet Adress-Nodes das Gebäudepolygon zu per Point-in-Polygon.
    Polygon-Pool: reine Gebäude-Ways UND Adress-Ways (die haben auch Polygone).
    Gibt dict: address_element_id -> WKT string."""
    matches = {}
    nodes_without_geom = [el for el in address_elements if el["type"] == "node"]
    if not nodes_without_geom:
        return matches

    # Polygon-Pool: Gebäude-Ways ohne Adresse + Adress-Ways mit Geometry
    all_polygon_ways = list(building_ways)
    for el in address_elements:
        if el["type"] == "way" and el.get("geometry"):
            all_polygon_ways.append(el)

    if not all_polygon_ways:
        return matches

    if VERBOSE:
        print(f"  [VERBOSE] Point-in-Polygon: {len(nodes_without_geom)} Nodes vs {len(all_polygon_ways)} Polygone ({len(building_ways)} Gebäude + {len(all_polygon_ways) - len(building_ways)} Adress-Ways)")

    for node in nodes_without_geom:
        node_lat = node["lat"]
        node_lon = node["lon"]
        for bw in all_polygon_ways:
            geom = bw.get("geometry", [])
            if not geom:
                continue
            if point_in_polygon(node_lat, node_lon, geom):
                wkt = ", ".join(f"{p['lon']} {p['lat']}" for p in geom)
                matches[node["id"]] = f"POLYGON(({wkt}))"
                if VERBOSE:
                    print(f"    [VERBOSE] Node {node['id']} → Way {bw['id']} ({len(geom)} pts)")
                break

    if VERBOSE:
        print(f"  [VERBOSE] {len(matches)}/{len(nodes_without_geom)} Nodes mit Gebäudepolygon gematcht")
    return matches


def import_osm(engine, plz, country, address_elements, building_ways, config):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    extra_tags = parse_osm_extra_tags(config)
    neu, aktualisiert, skip_muell, skip_exists = 0, 0, 0, 0

    # Point-in-Polygon: Gebäudepolygone den Adress-Nodes zuordnen
    pip_matches = match_building_polygons(address_elements, building_ways)

    with engine.begin() as conn:
        # Migrations
        existing_cols = {r[0] for r in conn.execute(text("SHOW COLUMNS FROM pv_dach")).fetchall()}
        if "geometry" not in existing_cols:
            conn.execute(text("ALTER TABLE pv_dach ADD COLUMN geometry TEXT NULL"))
            print("Migration: Spalte 'geometry' (TEXT) hinzugefügt")
        if "osm_element_timestamp" not in existing_cols:
            conn.execute(text("ALTER TABLE pv_dach ADD COLUMN osm_element_timestamp DATETIME NULL"))
            print("Migration: Spalte 'osm_element_timestamp' (DATETIME) hinzugefügt")
        if "imagery_timestamp" not in existing_cols:
            conn.execute(text("ALTER TABLE pv_dach ADD COLUMN imagery_timestamp DATETIME NULL"))
            print("Migration: Spalte 'imagery_timestamp' (DATETIME) hinzugefügt")

        for el in address_elements:
            tags = el.get("tags", {})
            if el["type"] == "way":
                geom = el.get("geometry", [])
                if geom:
                    lat = sum(p["lat"] for p in geom) / len(geom)
                    lon = sum(p["lon"] for p in geom) / len(geom)
                else:
                    lat = el.get("center", {}).get("lat")
                    lon = el.get("center", {}).get("lon")
            else:
                lat = el.get("lat")
                lon = el.get("lon")

            address_id = f"{el['type']}/{el['id']}"
            street = tags.get("addr:street", "")[:255]
            housenumber = tags.get("addr:housenumber", "")[:50]
            city = tags.get("addr:city", "")[:100]

            # Polygon: direkt vom Way, oder via PiP
            wkt = geom_to_wkt(el)
            if wkt is None and el["type"] == "node" and el["id"] in pip_matches:
                wkt = pip_matches[el["id"]]

            # Status: 0=Node mit PiP, 1=Way
            if el["type"] == "way":
                new_status = 1
            elif wkt:
                new_status = 0
            else:
                # Node ohne Polygon → Müll, skip
                if VERBOSE:
                    print(f"  [VERBOSE] SKIP (kein Polygon): {address_id}: {street} {housenumber}")
                skip_muell += 1
                continue

            # OSM-Element-Timestamp (aus meta)
            # OSM-Timestamp parsen: "2019-07-23T18:29:15Z" → datetime
            osm_el_ts_raw = el.get("timestamp")
            osm_el_ts = datetime.fromisoformat(osm_el_ts_raw.replace("Z", "+00:00")).replace(tzinfo=None) if osm_el_ts_raw else None

            if VERBOSE:
                extra_info = " ".join(f"{t}={tags.get(t, '-')}" for t, _ in extra_tags)
                geom_info = f"polygon={len(el.get('geometry', []))} pts" if el.get("geometry") else "pip"
                print(f"  [VERBOSE] {address_id} (s={new_status}): {street} {housenumber}, {city} | {geom_info} | {extra_info}")

            # DB-Lookup: gleiche Adresse schon vorhanden? (plz + street + housenumber)
            existing = conn.execute(
                text("SELECT address_id, status FROM pv_dach WHERE country = :country AND plz = :plz AND street = :street AND housenumber = :hn"),
                {"country": country, "plz": plz, "street": street, "hn": housenumber},
            ).fetchone()

            if existing:
                existing_aid, existing_status = existing
                # Bestehender Status >= neuer Status → skip
                if existing_status >= new_status:
                    if VERBOSE:
                        print(f"    [VERBOSE] SKIP (bestehend {existing_aid} s={existing_status} >= neu s={new_status})")
                    skip_exists += 1
                    continue
                # Neuer besser → überschreiben (Way ersetzt Node)
                if VERBOSE:
                    print(f"    [VERBOSE] UPGRADE: {existing_aid} (s={existing_status}) → {address_id} (s={new_status})")

                extra_set = "".join(f", {col}=:{col}" for _, col in extra_tags)
                extra_values = {}
                for osm_tag, col in extra_tags:
                    extra_values[col] = tags.get(osm_tag, "")[:255]

                params_update = {
                    "new_aid": address_id, "street": street, "hn": housenumber,
                    "city": city, "lat": lat, "lon": lon, "geom": wkt,
                    "ts": now, "osm_el_ts": osm_el_ts, "new_status": new_status,
                    "country": country, "plz": plz, "old_aid": existing_aid,
                }
                params_update.update(extra_values)
                conn.execute(
                    text(
                        f"UPDATE pv_dach SET address_id=:new_aid, street=:street, housenumber=:hn, city=:city"
                        f"{extra_set}, lat=:lat, lon=:lon, geometry=:geom, osm_timestamp=:ts,"
                        f" osm_element_timestamp=:osm_el_ts, status=:new_status"
                        f" WHERE country=:country AND plz=:plz AND address_id=:old_aid"
                    ),
                    params_update,
                )
                aktualisiert += 1
            else:
                # Neu einfügen
                extra_cols = "".join(f", {col}" for _, col in extra_tags)
                extra_vals = "".join(f", :{col}" for _, col in extra_tags)
                extra_values = {}
                for osm_tag, col in extra_tags:
                    extra_values[col] = tags.get(osm_tag, "")[:255]

                conn.execute(
                    text(
                        f"INSERT INTO pv_dach (country, plz, address_id, street, housenumber, city"
                        f"{extra_cols}, lat, lon, geometry, osm_timestamp, osm_element_timestamp, status) "
                        f"VALUES (:country, :plz, :aid, :street, :hn, :city"
                        f"{extra_vals}, :lat, :lon, :geom, :ts, :osm_el_ts, :new_status)"
                    ),
                    {
                        "country": country, "plz": plz, "aid": address_id,
                        "street": street, "hn": housenumber, "city": city,
                        **extra_values,
                        "lat": lat, "lon": lon, "geom": wkt,
                        "ts": now, "osm_el_ts": osm_el_ts, "new_status": new_status,
                    },
                )
                neu += 1

    print(f"{neu + aktualisiert} Adressen importiert ({neu} neu, {aktualisiert} upgrades), {skip_muell} Müll-Nodes, {skip_exists} Duplikate übersprungen")


def export_csv(engine, args=None, plz=None, country=None):
    where = "1=1"
    params = {}
    if args and (args.plz or args.country or args.street or args.housenumbers):
        where, params = build_filter_clause(args)
    else:
        if country:
            where = "country = :country"
            params["country"] = country
        if plz:
            where += " AND plz = :plz" if where != "1=1" else "plz = :plz"
            params["plz"] = plz

    with engine.connect() as conn:
        result = conn.execute(text(f"SELECT * FROM pv_dach WHERE {where}"), params)
        rows = result.fetchall()
        columns = list(result.keys())

    config = load_config()
    exclude = set(config.get("export", {}).get("exclude_columns", ["id", "sat_image_blob"]))
    col_indices = [i for i, c in enumerate(columns) if c not in exclude]
    out_columns = [columns[i] for i in col_indices]

    if VERBOSE:
        print(f"  [VERBOSE] {len(rows)} Zeilen, {len(columns)} Spalten gesamt, {len(exclude)} ausgeschlossen: {exclude}")
        print(f"  [VERBOSE] Export-Spalten: {out_columns}")

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"export_{timestamp}.csv"

    with open(filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(out_columns)
        for row in rows:
            writer.writerow([row[i] for i in col_indices])

    print(f"{len(rows)} Zeilen exportiert → {filename}")


# ─── Koordinaten-Parser ──────────────────────────────────────────────


def _parse_coordinates(raw):
    """Parst Koordinaten-String mit optionalen N/S/E/W Suffixen.
    Akzeptiert: '47.9407', '47.9407N', '47.9407 N', '12.6985E'."""
    s = raw.strip().upper()
    negate = False
    if s.endswith(("S", "W")):
        negate = True
        s = s[:-1].strip()
    elif s.endswith(("N", "E")):
        s = s[:-1].strip()
    val = float(s)
    return -val if negate else val


# ─── Imagery Validation ─────────────────────────────────────────────


def validate_imagery_config(imagery_cfg):
    """Prüft imagery-Config: edge muss vorhanden sein, overlay/double konsistent."""
    edge = imagery_cfg.get("edge")
    if edge is None:
        print("WARNUNG: [imagery].edge fehlt, verwende Default 120m")
    if imagery_cfg.get("double", False) and not imagery_cfg.get("overlay", False):
        print("WARNUNG: double=true ohne overlay=true hat keinen Effekt")


# ─── Roof Slope Correction ──────────────────────────────────────────


def apply_roof_slope_correction(result, config):
    """Wendet Dachneigung-Multiplikator auf Flächenwerte an.
    Liest roof_type aus result, Multiplikator aus [vision.roof_slope_multiplier]."""
    multipliers = config.get("vision", {}).get("roof_slope_multiplier", {})
    if not multipliers:
        return result

    roof_type = result.get("roof_type", "")
    if not roof_type:
        return result

    mult = multipliers.get(roof_type, multipliers.get("default", 1.0))

    # Korrigierte Werte berechnen
    for key in ("roof_area_total_sqm", "roof_area_usable_sqm"):
        val = result.get(key)
        if val is not None:
            result[f"{key}_corrected"] = round(float(val) * mult, 2)

    result["roof_slope_multiplier_used"] = mult
    return result


# ─── Calibration ────────────────────────────────────────────────────


CALIBRATION_FILE = "calibration.toml"


def _load_calibration():
    """Lädt calibration.toml, gibt dict zurück oder leeres dict."""
    if not Path(CALIBRATION_FILE).exists():
        return {}
    with open(CALIBRATION_FILE, "rb") as f:
        return tomllib.load(f)


def _save_calibration(data):
    """Speichert calibration.toml."""
    lines = ["# calibration.toml – Kalibrierpunkte für PV D-A-CH\n"]
    for key, entry in data.items():
        lines.append(f'["{key}"]')
        for k, v in entry.items():
            if isinstance(v, str):
                lines.append(f'{k} = "{v}"')
            elif isinstance(v, float):
                lines.append(f"{k} = {v}")
            elif isinstance(v, int):
                lines.append(f"{k} = {v}")
        lines.append("")
    with open(CALIBRATION_FILE, "w") as f:
        f.write("\n".join(lines))


def _fetch_calibration_at(lat, lon, source_cfg, imagery_cfg):
    """Holt Sat-Bild an gegebenen Koordinaten (für Kalibrierung)."""
    if source_cfg["type"] == "wms":
        return fetch_image_wms_clean(lat, lon, source_cfg, imagery_cfg)
    else:
        return fetch_image_direct_clean(lat, lon, source_cfg, imagery_cfg)


def _plz_to_center(engine, plz, country):
    """Holt Mittelpunkt einer PLZ aus DB (avg lat/lon)."""
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT AVG(lat), AVG(lon) FROM pv_dach WHERE plz = :plz AND country = :country"
        ), {"plz": plz, "country": country}).fetchone()
    if row and row[0] is not None:
        return float(row[0]), float(row[1])
    return None, None


def _calibration_filename(plz, source_name, edge):
    """Erzeugt eindeutigen Dateinamen für Kalibrierbild."""
    safe_name = source_name.replace(" ", "_").replace("/", "_").lower()
    return f"{plz}_{safe_name}_edge{edge}.jpg"


def load_calibration_image(lat, lon, plz, source_cfg, imagery_cfg):
    """Lädt Kalibrierbild von Datei. Prüft edge- und Karten-Match.
    Returns (image, info_dict) oder (None, None)."""
    cal = _load_calibration()
    entry = cal.get(plz)
    if not entry:
        return None, None

    current_edge = imagery_cfg.get("edge", 120)
    current_source = source_cfg.get("name", "unknown")
    stored_edge = entry.get("edge")
    stored_source = entry.get("source_name", "")

    # Edge-Check
    if stored_edge is not None and stored_edge != current_edge:
        print(f"  Kalibrierpunkt für PLZ {plz} hat edge={stored_edge}, aktuell edge={current_edge} — neu kalibrieren nötig.")
        return None, None

    # Karten-Check
    if stored_source and stored_source != current_source:
        print(f"  Kalibrierpunkt für PLZ {plz} nutzt Karte '{stored_source}', aktuell '{current_source}' — neu kalibrieren nötig.")
        return None, None

    # Bild von Datei laden
    image_path = entry.get("image_path", "")
    if image_path and Path(image_path).exists():
        image = Image.open(image_path)
        if VERBOSE:
            print(f"  [VERBOSE] Kalibrierbild geladen: {image_path}")
    else:
        # Fallback: neu fetchen
        cal_lat = entry["lat"]
        cal_lon = entry["lon"]
        image = _fetch_calibration_at(cal_lat, cal_lon, source_cfg, imagery_cfg)
        if VERBOSE:
            print(f"  [VERBOSE] Kalibrierbild neu geladen (Datei nicht gefunden: {image_path})")

    info = {
        "ref_label": entry.get("label", "Referenzobjekt"),
        "ref_dimensions": entry.get("dimensions", ""),
        "ref_area_sqm": entry.get("area_sqm", ""),
        "ref_din": entry.get("din", ""),
        "prompt_text": entry.get("prompt_text", ""),
    }
    return image, info


def _overpass_sportplatz(lat, lon, radius=2000):
    """Sucht Sportplätze via Overpass im Umkreis. Gibt Liste von (name, lat, lon) zurück."""
    query = f"""[out:json][timeout:10];
(
  way["leisure"="pitch"]["sport"="soccer"](around:{radius},{lat},{lon});
);
out center;"""
    try:
        resp = requests.post(OVERPASS_URL, data={"data": query}, timeout=15)
        resp.raise_for_status()
        results = []
        for el in resp.json().get("elements", []):
            name = el.get("tags", {}).get("name", "Sportplatz")
            c = el.get("center", {})
            if c:
                results.append((name, c["lat"], c["lon"]))
        return results
    except Exception:
        return []


def interactive_calibration(engine, plz, country, source_cfg, imagery_cfg):
    """Interaktive Kalibrierung: User wählt Referenzpunkt.
    Overpass-Suche ist nur ein Tipp — User gibt immer selbst Koordinaten ein."""
    current_edge = imagery_cfg.get("edge", 120)
    source_name = source_cfg.get("name", "unknown")

    # Vorhandenen Kalibrierpunkt prüfen
    cal = _load_calibration()
    if plz in cal:
        entry = cal[plz]
        stored_edge = entry.get("edge")
        stored_source = entry.get("source_name", "")
        if stored_edge == current_edge and stored_source == source_name:
            print(f"  Kalibrierpunkt für PLZ {plz} vorhanden (edge={stored_edge}m, Karte={stored_source}).")
            return
        else:
            reasons = []
            if stored_edge != current_edge:
                reasons.append(f"edge={stored_edge}→{current_edge}")
            if stored_source != source_name:
                reasons.append(f"Karte={stored_source}→{source_name}")
            print(f"  Kalibrierpunkt für PLZ {plz} veraltet ({', '.join(reasons)}) — neu kalibrieren.")

    print(f"\n  Kalibrierpunkt wählen (innerhalb von {current_edge}x{current_edge}m, z.B. Fussballplatz)")
    print(f"  Karte: {source_name}")

    # PLZ-Center für Overpass-Suche
    center_lat, center_lon = _plz_to_center(engine, plz, country)
    if center_lat:
        pitches = _overpass_sportplatz(center_lat, center_lon)
        if pitches:
            print(f"  Tipp: Sportplatz in der Nähe: {pitches[0][0]} ({pitches[0][1]:.5f}, {pitches[0][2]:.5f})")

    while True:
        try:
            raw = input("  Koordinaten eingeben (z.B. 47.9407,12.6985) oder [s] skip: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n  Kalibrierung abgebrochen.")
            return

        if raw.lower() == "s":
            print("  Kalibrierung übersprungen.")
            return

        try:
            parts = raw.replace(";", ",").split(",")
            cal_lat = _parse_coordinates(parts[0])
            cal_lon = _parse_coordinates(parts[1])
        except (ValueError, IndexError):
            print("  Ungültige Eingabe. Format: 47.9407,12.6985")
            continue

        # Bild holen und anzeigen
        print(f"  Lade Bild bei {cal_lat:.5f}, {cal_lon:.5f} …")
        try:
            image = _fetch_calibration_at(cal_lat, cal_lon, source_cfg, imagery_cfg)
            image.show()
        except Exception as e:
            print(f"  Fehler beim Laden: {e}")
            continue

        choice = input("  [ok] übernehmen | [k] Koordinaten korrigieren | [s] skip: ").strip().lower()
        if choice == "ok":
            label = input("  Label (z.B. Fussballplatz Waging): ").strip() or "Referenzobjekt"
            dimensions = input("  Dimensionen (z.B. 100x65m): ").strip()
            area_str = input("  Fläche in m² (z.B. 6500): ").strip()
            din = input("  DIN/Norm (z.B. FIFA Regelspielfeld): ").strip()
            print("  Prompt-Text für dieses Kalibrierbild (wird an die Vision geschickt):")
            prompt_text = input("  > ").strip()

            area_sqm = float(area_str) if area_str else 0.0

            # Bild speichern
            cal_dir = Path("calibration")
            cal_dir.mkdir(exist_ok=True)
            filename = _calibration_filename(plz, source_name, current_edge)
            image_path = str(cal_dir / filename)
            image.save(image_path, "JPEG", quality=95)
            print(f"  Kalibrierbild gespeichert: {image_path}")

            cal[plz] = {
                "lat": cal_lat,
                "lon": cal_lon,
                "edge": current_edge,
                "source_name": source_name,
                "image_path": image_path,
                "label": label,
                "dimensions": dimensions,
                "area_sqm": area_sqm,
                "din": din,
                "prompt_text": prompt_text,
            }
            _save_calibration(cal)
            print(f"  Kalibrierpunkt gespeichert: {label} (edge={current_edge}m, Karte={source_name})")
            return
        elif choice == "s":
            print("  Kalibrierung übersprungen.")
            return
        # choice == "k" oder alles andere → nächste Runde


# ─── Interactive Take/Skip ──────────────────────────────────────────


def interactive_take(image, datasheet_path):
    """Zeigt Datenblatt und fragt take/skip.
    Returns True (take) oder False (skip)."""
    # Datenblatt anzeigen
    try:
        ds = Image.open(datasheet_path)
        ds.show()
    except Exception:
        image.show()

    while True:
        choice = input("  [t] take (in DB schreiben) | [s] skip: ").strip().lower()
        if choice == "t":
            return True
        elif choice == "s":
            return False


# ─── Crop Building ──────────────────────────────────────────────────


def crop_building(clean_image, geometry_wkt, lat, lon, imagery_cfg):
    """Erstellt 1:1 Crop des Gebäudes auf weißer Leinwand. NICHT skalieren.
    Returns (crop_image, crop_info_dict) oder (None, None) wenn kein Polygon."""
    if not geometry_wkt:
        return None, None

    img_size = imagery_cfg["image_size"]
    radius_m = imagery_cfg.get("edge", 120) / 2

    # Pixel-Koordinaten des Polygons berechnen
    points = wkt_to_pixel_coords(geometry_wkt, lat, lon, radius_m, img_size)
    if not points:
        return None, None

    # Bounding Box mit großzügigem Padding
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    padding_px = 30
    x_min = max(0, min(xs) - padding_px)
    y_min = max(0, min(ys) - padding_px)
    x_max = min(img_size, max(xs) + padding_px)
    y_max = min(img_size, max(ys) + padding_px)

    # Crop ausschneiden (1:1, kein Resize)
    crop_region = clean_image.crop((x_min, y_min, x_max, y_max))
    crop_w, crop_h = crop_region.size

    # Auf weiße 768x768 Leinwand setzen, mittig
    canvas = Image.new("RGB", (img_size, img_size), (255, 255, 255))
    paste_x = (img_size - crop_w) // 2
    paste_y = (img_size - crop_h) // 2
    canvas.paste(crop_region, (paste_x, paste_y))

    # Meter pro Pixel berechnen (aus edge)
    edge = imagery_cfg.get("edge", 120)
    m_per_px = edge / img_size
    crop_m_w = round(crop_w * m_per_px, 1)
    crop_m_h = round(crop_h * m_per_px, 1)

    crop_info = {
        "crop_w": crop_m_w,
        "crop_h": crop_m_h,
    }
    return canvas, crop_info


# ─── Image Fetching ──────────────────────────────────────────────────


def detect_source():
    """Auto-Detection: qgis verfügbar und funktionsfähig? Sonst direct."""
    if shutil.which("qgis_process"):
        if VERBOSE:
            print("  [VERBOSE] Auto-Detection: qgis_process gefunden → qgis")
        return "qgis"
    for runtime in ["podman", "docker"]:
        try:
            result = subprocess.run(
                [runtime, "ps", "--format", "{{.Names}}"],
                capture_output=True, text=True, timeout=5,
            )
            if "qgis" in result.stdout.lower():
                if VERBOSE:
                    print(f"  [VERBOSE] Auto-Detection: QGIS-Container via {runtime} gefunden")
                # Schneller Funktionstest: kann der Container Python starten?
                test = subprocess.run(
                    [runtime, "exec", "qgis", "python3", "-c", "print('ok')"],
                    capture_output=True, text=True, timeout=10,
                )
                if test.returncode == 0 and "ok" in test.stdout:
                    if VERBOSE:
                        print(f"  [VERBOSE] Auto-Detection: QGIS-Container antwortet → qgis")
                    return "qgis"
                elif VERBOSE:
                    print(f"  [VERBOSE] Auto-Detection: QGIS-Container antwortet nicht → direct")
            elif VERBOSE:
                print(f"  [VERBOSE] Auto-Detection: {runtime} vorhanden, kein QGIS-Container")
        except (FileNotFoundError, subprocess.TimeoutExpired):
            if VERBOSE:
                print(f"  [VERBOSE] Auto-Detection: {runtime} nicht gefunden")
            continue
    if VERBOSE:
        print("  [VERBOSE] Auto-Detection: kein QGIS → direct")
    return "direct"


def latlon_to_tile(lat, lon, zoom):
    """Konvertiert lat/lon zu Tile-Koordinaten."""
    n = 2 ** zoom
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return x, y


def wkt_to_pixel_coords(wkt, lat_center, lon_center, radius_m, img_size):
    """Konvertiert WKT-Polygon-Koordinaten zu Pixel-Koordinaten im Bild."""
    # WKT parsen: "POLYGON((lon1 lat1, lon2 lat2, ...))"
    coords_str = wkt.replace("POLYGON((", "").replace("))", "")
    points = []
    radius_deg = radius_m / 111320.0
    for pair in coords_str.split(","):
        lon_s, lat_s = pair.strip().split()
        px = (float(lon_s) - (lon_center - radius_deg)) / (2 * radius_deg) * img_size
        py = ((lat_center + radius_deg) - float(lat_s)) / (2 * radius_deg) * img_size
        points.append((int(px), int(py)))
    return points


def draw_overlay(image, geometry_wkt, housenumber, lat, lon, radius_m):
    """Zeichnet Gebäudepolygon + Hausnummer auf ein Pillow-Image."""
    from PIL import ImageDraw, ImageFont

    overlay = image.copy()
    draw = ImageDraw.Draw(overlay, "RGBA")
    size = image.size[0]

    if geometry_wkt:
        points = wkt_to_pixel_coords(geometry_wkt, lat, lon, radius_m, size)
        # Füllung 20% opacity rot
        draw.polygon(points, fill=(255, 0, 0, 51), outline=(255, 0, 0, 255))

        # Hausnummer als Label in der Mitte des Polygons
        if housenumber and points:
            cx = sum(p[0] for p in points) // len(points)
            cy = sum(p[1] for p in points) // len(points)
            try:
                font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 14)
            except (OSError, IOError):
                font = ImageFont.load_default()
            # Weißer Text mit schwarzem Outline
            for dx in [-1, 0, 1]:
                for dy in [-1, 0, 1]:
                    draw.text((cx + dx, cy + dy), housenumber, fill=(0, 0, 0, 255), font=font, anchor="mm")
            draw.text((cx, cy), housenumber, fill=(255, 255, 255, 255), font=font, anchor="mm")

    return overlay


def compose_image(clean_image, geometry_wkt, housenumber, lat, lon, imagery_cfg):
    """Erstellt Bild je nach overlay/double Config."""
    do_overlay = imagery_cfg.get("overlay", True)
    do_double = imagery_cfg.get("double", True)
    radius_m = imagery_cfg.get("edge", 120) / 2

    if not do_overlay:
        return clean_image

    overlay_image = draw_overlay(clean_image, geometry_wkt, housenumber, lat, lon, radius_m)

    if not do_double:
        return overlay_image

    # Overlay links, Clean rechts
    size = clean_image.size[0]
    combined = Image.new("RGB", (size * 2, size))
    combined.paste(overlay_image, (0, 0))
    combined.paste(clean_image, (size, 0))
    return combined


def fetch_image_direct(lat, lon, source_cfg, imagery_cfg, geometry_wkt=None, housenumber=None):
    """Lädt Bild als 3x3 Tile-Grid (XYZ) oder per WMS. Gibt zusammengesetztes Bild zurück."""
    if source_cfg["type"] == "wms":
        return fetch_image_wms(lat, lon, source_cfg, imagery_cfg, geometry_wkt=geometry_wkt, housenumber=housenumber)

    zoom = imagery_cfg["zoom"]
    cx, cy = latlon_to_tile(lat, lon, zoom)
    url_template = source_cfg["url"]

    tile_size = 256
    grid = 3
    combined = Image.new("RGB", (tile_size * grid, tile_size * grid))

    if VERBOSE:
        print(f"  [VERBOSE] Tile-Grid 3x3 um ({cx},{cy}) bei zoom={zoom}")

    for dy in range(-1, 2):
        for dx in range(-1, 2):
            tx, ty = cx + dx, cy + dy
            url = url_template.format(z=zoom, x=tx, y=ty)
            if VERBOSE:
                print(f"  [VERBOSE] Tile ({tx},{ty}): {url[:100]}…")
            resp = requests.get(url, timeout=imagery_cfg["tile_request_timeout"])
            resp.raise_for_status()
            tile = Image.open(io.BytesIO(resp.content))
            combined.paste(tile, ((dx + 1) * tile_size, (dy + 1) * tile_size))
            time.sleep(1.0 / imagery_cfg.get("tile_rate_limit", 2))

    clean = combined.resize((imagery_cfg["image_size"], imagery_cfg["image_size"]))
    return compose_image(clean, geometry_wkt, housenumber, lat, lon, imagery_cfg)


def fetch_image_wms(lat, lon, source_cfg, imagery_cfg, geometry_wkt=None, housenumber=None):
    """WMS GetMap Request mit BBox um lat/lon."""
    from owslib.wms import WebMapService

    radius_m = imagery_cfg.get("edge", 120) / 2
    radius_deg = radius_m / 111320.0
    bbox = (lon - radius_deg, lat - radius_deg, lon + radius_deg, lat + radius_deg)

    if VERBOSE:
        print(f"  [VERBOSE] WMS: {source_cfg['url'][:100]}")
        print(f"  [VERBOSE] BBox: {bbox}")

    wms = WebMapService(source_cfg["url"], version="1.3.0")
    layer = source_cfg.get("layer") or list(wms.contents.keys())[0]
    if VERBOSE:
        print(f"  [VERBOSE] WMS Layer: {layer}")

    response = wms.getmap(
        layers=[layer],
        srs="EPSG:4326",
        bbox=bbox,
        size=(imagery_cfg["image_size"], imagery_cfg["image_size"]),
        format="image/jpeg",
        timeout=imagery_cfg["tile_request_timeout"],
    )
    clean = Image.open(io.BytesIO(response.read()))
    return compose_image(clean, geometry_wkt, housenumber, lat, lon, imagery_cfg)


def fetch_image_wms_clean(lat, lon, source_cfg, imagery_cfg):
    """WMS GetMap Request – gibt sauberes Bild ohne Overlay zurück."""
    from owslib.wms import WebMapService

    radius_m = imagery_cfg.get("edge", 120) / 2
    radius_deg = radius_m / 111320.0
    bbox = (lon - radius_deg, lat - radius_deg, lon + radius_deg, lat + radius_deg)

    if VERBOSE:
        print(f"  [VERBOSE] WMS clean: {source_cfg['url'][:100]}")
        print(f"  [VERBOSE] BBox: {bbox}")

    wms = WebMapService(source_cfg["url"], version="1.3.0")
    layer = source_cfg.get("layer") or list(wms.contents.keys())[0]

    response = wms.getmap(
        layers=[layer],
        srs="EPSG:4326",
        bbox=bbox,
        size=(imagery_cfg["image_size"], imagery_cfg["image_size"]),
        format="image/jpeg",
        timeout=imagery_cfg["tile_request_timeout"],
    )
    return Image.open(io.BytesIO(response.read()))


def fetch_image_direct_clean(lat, lon, source_cfg, imagery_cfg):
    """Lädt sauberes Bild (ohne Overlay) als 3x3 Tile-Grid (XYZ) oder per WMS."""
    if source_cfg["type"] == "wms":
        return fetch_image_wms_clean(lat, lon, source_cfg, imagery_cfg)

    zoom = imagery_cfg["zoom"]
    cx, cy = latlon_to_tile(lat, lon, zoom)
    url_template = source_cfg["url"]

    tile_size = 256
    grid = 3
    combined = Image.new("RGB", (tile_size * grid, tile_size * grid))

    if VERBOSE:
        print(f"  [VERBOSE] Tile-Grid 3x3 clean um ({cx},{cy}) bei zoom={zoom}")

    for dy in range(-1, 2):
        for dx in range(-1, 2):
            tx, ty = cx + dx, cy + dy
            url = url_template.format(z=zoom, x=tx, y=ty)
            resp = requests.get(url, timeout=imagery_cfg["tile_request_timeout"])
            resp.raise_for_status()
            tile = Image.open(io.BytesIO(resp.content))
            combined.paste(tile, ((dx + 1) * tile_size, (dy + 1) * tile_size))
            time.sleep(1.0 / imagery_cfg.get("tile_rate_limit", 2))

    return combined.resize((imagery_cfg["image_size"], imagery_cfg["image_size"]))


def fetch_image_qgis(lat, lon, source_cfg, imagery_cfg, output_path, geometry_wkt=None, housenumber=None):
    """Führt PyQGIS-Script im Container aus. Rendert zwei Bilder (clean + overlay) nebeneinander."""
    radius = imagery_cfg.get("edge", 120) / 2
    size = imagery_cfg["image_size"]
    url = source_cfg["url"]
    layer_name = source_cfg.get("layer", "")
    src_type = source_cfg["type"]
    geom_wkt = geometry_wkt or ""
    hn = housenumber or ""

    script = f"""
import os, sys, pathlib

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["XDG_RUNTIME_DIR"] = "/tmp/runtime-qgis"
os.environ["HOME"] = "/tmp/qgis-home"

for d in ["/tmp/qgis-home", "/tmp/qgis-home/.local/share/profiles/default", "/tmp/qgis-home/.local/share/profiles/default/fonts", "/tmp/oauth2-cache"]:
    pathlib.Path(d).mkdir(parents=True, exist_ok=True)
pathlib.Path("/tmp/runtime-qgis").mkdir(mode=0o700, parents=True, exist_ok=True)
os.chmod("/tmp/runtime-qgis", 0o700)

sys.path.insert(0, "/usr/share/qgis/python")
sys.path.insert(0, "/usr/share/qgis/python/plugins")

from qgis.core import *
from PyQt5.QtCore import QSize, Qt
from PyQt5.QtGui import QColor, QFont, QImage, QPainter

app = QgsApplication([], False)
app.setPrefixPath("/usr", True)
app.initQgis()

lat, lon = {lat}, {lon}
radius = {radius}
size = {size}
geom_wkt = "{geom_wkt}"
housenumber = "{hn}"

radius_deg = radius / 111320.0
xmin, ymin = lon - radius_deg, lat - radius_deg
xmax, ymax = lon + radius_deg, lat + radius_deg
extent = QgsRectangle(xmin, ymin, xmax, ymax)

if "{src_type}" == "wms":
    uri = "url={url}&layers={layer_name}&styles=&format=image/jpeg&crs=EPSG:4326&IgnoreGetMapUrl=1"
    sat = QgsRasterLayer(uri, "sat", "wms")
else:
    uri = "type=xyz&url={url}"
    sat = QgsRasterLayer(uri, "sat", "wms")

if not sat.isValid():
    print(f"FEHLER: Layer ungueltig. URI: {{uri}}", file=sys.stderr)
    sys.exit(1)

# ─── Render 1: Clean (rechts) ───
settings = QgsMapSettings()
settings.setLayers([sat])
settings.setExtent(extent)
settings.setOutputSize(QSize(size, size))
render = QgsMapRendererParallelJob(settings)
render.start()
render.waitForFinished()
img_clean = render.renderedImage()

# ─── Render 2: Mit Overlay (links) ───
layers = [sat]

if geom_wkt:
    vl = QgsVectorLayer("Polygon?crs=EPSG:4326", "building", "memory")
    pr = vl.dataProvider()
    pr.addAttributes([QgsField("hn", 10)])  # 10 = QVariant.String
    vl.updateFields()

    feat = QgsFeature(vl.fields())
    feat.setGeometry(QgsGeometry.fromWkt(geom_wkt))
    feat.setAttribute("hn", housenumber)
    pr.addFeatures([feat])
    vl.updateExtents()

    # Styling: rote Umrandung, 20% opacity Füllung
    symbol = QgsFillSymbol.createSimple({{}})
    symbol.setColor(QColor(255, 0, 0, 51))  # 20% opacity
    symbol.symbolLayer(0).setStrokeColor(QColor(255, 0, 0, 255))
    symbol.symbolLayer(0).setStrokeWidth(1.5)
    vl.setRenderer(QgsSingleSymbolRenderer(symbol))

    # Label mit Hausnummer
    label_settings = QgsPalLayerSettings()
    label_settings.fieldName = "hn"
    text_format = QgsTextFormat()
    text_format.setSize(12)
    text_format.setColor(QColor(255, 255, 255))
    buf = QgsTextBufferSettings()
    buf.setEnabled(True)
    buf.setSize(1.5)
    buf.setColor(QColor(0, 0, 0))
    text_format.setBuffer(buf)
    label_settings.setFormat(text_format)
    labeling = QgsVectorLayerSimpleLabeling(label_settings)
    vl.setLabeling(labeling)
    vl.setLabelsEnabled(True)

    QgsProject.instance().addMapLayer(vl, False)
    layers = [vl, sat]

settings2 = QgsMapSettings()
settings2.setLayers(layers)
settings2.setExtent(extent)
settings2.setOutputSize(QSize(size, size))
render2 = QgsMapRendererParallelJob(settings2)
render2.start()
render2.waitForFinished()
img_overlay = render2.renderedImage()

# ─── Zusammenkleben: Overlay links, Clean rechts ───
combined = QImage(size * 2, size, QImage.Format_RGB32)
painter = QPainter(combined)
painter.drawImage(0, 0, img_overlay)
painter.drawImage(size, 0, img_clean)
painter.end()

pathlib.Path("/data/qgis_output").mkdir(parents=True, exist_ok=True)
combined.save("/data/qgis_output/{output_path}")
print(f"OK: /data/qgis_output/{output_path}")
app.exitQgis()
"""
    result = subprocess.run(
        ["podman", "exec", "qgis", "python3", "-c", script],
        capture_output=True, text=True, timeout=120,
    )
    if VERBOSE:
        if result.stdout.strip():
            print(f"  [VERBOSE] QGIS stdout: {result.stdout.strip()}")
        if result.stderr.strip():
            for line in result.stderr.strip().splitlines()[:10]:
                print(f"  [VERBOSE] QGIS stderr: {line}")
    if result.returncode != 0:
        raise RuntimeError(f"QGIS Fehler: {result.stderr}")

    local_path = Path("qgis_output") / output_path
    return Image.open(local_path)


# ─── API Keys ────────────────────────────────────────────────────────


def load_api_keys():
    """Lädt API-Keys aus .PV_D-A-CHenv in os.environ für LiteLLM.
    Unterstützt Key-Rotation: ANTHROPIC_API_KEY, ANTHROPIC_API_KEY_2, _3, ..."""
    global PROVIDER_KEYS, KEY_INDEX
    env = dotenv_values(ENV_FILE)

    # Alle Keys (inkl. _2, _3, ...) in os.environ laden
    loaded = []
    for k, v in env.items():
        if k.endswith("_API_KEY") or _re.match(r'.+_API_KEY_\d+$', k):
            if v and k not in os.environ:
                os.environ[k] = v
                loaded.append(k)

    # Provider-Keys gruppieren: ANTHROPIC_API_KEY + ANTHROPIC_API_KEY_2 → anthropic: [key1, key2]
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


# ─── Datenblatt (savepic) ─────────────────────────────────────────────


def save_datasheet(image, plz, street, housenumber, osm_context, vision_result, config):
    """Speichert Bild mit weißem Datenbereich darunter als Datenblatt-JPG."""
    from PIL import ImageDraw, ImageFont

    img_w, img_h = image.size
    questions = config["vision"]["questions"]
    imagery_cfg = config.get("imagery", {})

    # ─── Text umbrechen ───
    def wrap_text(text, font, max_width, draw):
        """Bricht Text um damit er in max_width passt. Gibt Liste von Zeilen zurück."""
        words = text.split()
        lines_out = []
        current = ""
        for word in words:
            test = f"{current} {word}".strip()
            bbox = draw.textbbox((0, 0), test, font=font)
            if bbox[2] > max_width and current:
                lines_out.append(current)
                current = word
            else:
                current = test
        if current:
            lines_out.append(current)
        return lines_out if lines_out else [""]

    # Dummy-Draw für Textmessung
    _dummy = Image.new("RGB", (1, 1))
    _draw = ImageDraw.Draw(_dummy)

    # ─── Daten sammeln ───
    raw_lines = []
    raw_lines.append(("title", f"{street} {housenumber}, {plz}"))
    raw_lines.append(("spacer", ""))

    # OSM-Daten
    if osm_context:
        raw_lines.append(("header", "OSM-Daten"))
        for k, v in osm_context.items():
            if v:
                raw_lines.append(("data", f"{k}: {v}"))
        raw_lines.append(("spacer", ""))

    # Vision-Fragen + Antworten
    if vision_result:
        raw_lines.append(("header", "Vision-Analyse"))
        for key, spec in questions.items():
            answer = vision_result.get(key, "–")
            cert = vision_result.get(f"{key}_certainty")
            cert_str = f"  (certainty: {cert})" if cert is not None else ""
            raw_lines.append(("question", f"Q: {spec['question']}"))
            raw_lines.append(("answer", f"A: {answer}{cert_str}"))

        # Berechnete Felder
        if "potential_kwp" in vision_result:
            raw_lines.append(("spacer", ""))
            raw_lines.append(("data", f"potential_kwp: {vision_result['potential_kwp']} kWp"))

    # Metadaten
    raw_lines.append(("spacer", ""))
    raw_lines.append(("meta", f"Bildausschnitt: {imagery_cfg.get('edge', 120)}x{imagery_cfg.get('edge', 120)}m | Zoom: {imagery_cfg.get('zoom', 19)} | Modell: {config['vision']['model']}"))

    # ─── Font-Größen ───
    padding = 15
    text_area_width = img_w - padding * 2

    def get_font(size):
        try:
            return ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", size)
        except (OSError, IOError):
            try:
                return ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", size)
            except (OSError, IOError):
                return ImageFont.load_default()

    # Iterativ Font-Größe finden die passt
    for font_size in range(16, 7, -1):
        font = get_font(font_size)
        font_title = get_font(min(font_size + 6, 24))
        font_header = get_font(min(font_size + 3, 20))
        font_meta = get_font(max(8, font_size - 2))
        line_height = font_size + 6

        # Text umbrechen und Gesamthöhe berechnen
        lines = []
        for typ, text in raw_lines:
            if typ == "spacer":
                lines.append(("spacer", ""))
            elif typ == "title":
                for wl in wrap_text(text, font_title, text_area_width, _draw):
                    lines.append(("title", wl))
            elif typ == "header":
                lines.append(("header", text))
            elif typ == "question":
                for wl in wrap_text(text, font, text_area_width - 5, _draw):
                    lines.append(("question", wl))
            elif typ == "answer":
                for wl in wrap_text(text, font, text_area_width - 5, _draw):
                    lines.append(("answer", wl))
            elif typ == "meta":
                for wl in wrap_text(text, font_meta, text_area_width, _draw):
                    lines.append(("meta", wl))
            else:
                for wl in wrap_text(text, font, text_area_width, _draw):
                    lines.append(("data", wl))

        total_h = padding * 2
        for typ, _ in lines:
            if typ == "spacer":
                total_h += int(line_height * 0.5)
            elif typ == "title":
                total_h += int(line_height * 1.3)
            elif typ == "header":
                total_h += line_height + 4
            else:
                total_h += line_height

        if total_h <= img_h:
            break

    text_height = max(total_h, img_h)

    # ─── Bild zusammenbauen ───
    datasheet = Image.new("RGB", (img_w, img_h + text_height), (255, 255, 255))
    datasheet.paste(image, (0, 0))

    draw = ImageDraw.Draw(datasheet)
    draw.line([(0, img_h), (img_w, img_h)], fill=(180, 180, 180), width=2)

    y = img_h + padding
    for typ, text in lines:
        if typ == "spacer":
            y += int(line_height * 0.5)
            continue
        elif typ == "title":
            draw.text((padding, y), text, fill=(20, 20, 20), font=font_title)
            y += int(line_height * 1.3)
        elif typ == "header":
            draw.text((padding, y), text, fill=(80, 80, 80), font=font_header)
            y += line_height
            draw.line([(padding, y), (img_w - padding, y)], fill=(200, 200, 200), width=1)
            y += 4
        elif typ == "question":
            draw.text((padding + 5, y), text, fill=(100, 100, 100), font=font)
            y += line_height
        elif typ == "answer":
            draw.text((padding + 5, y), text, fill=(30, 30, 30), font=font)
            y += line_height
        elif typ == "meta":
            draw.text((padding, y), text, fill=(150, 150, 150), font=font_meta)
            y += line_height
        else:
            draw.text((padding, y), text, fill=(50, 50, 50), font=font)
            y += line_height

    # ─── Speichern ───
    safe_street = street.replace(" ", "_").replace("/", "_")
    safe_hn = housenumber.replace("/", "_")
    filename = f"{plz}_{safe_street}_{safe_hn}.jpg"

    out_dir = Path("output")
    out_dir.mkdir(exist_ok=True)
    filepath = out_dir / filename
    datasheet.save(str(filepath), "JPEG", quality=90)

    if VERBOSE:
        print(f"  [VERBOSE] Datenblatt gespeichert: {filepath} ({datasheet.size[0]}x{datasheet.size[1]}px, font={font_size}px)")


# ─── Aufgabe 6: Vision-Pipeline (integriert) ─────────────────────────


def run_vision_pipeline(engine, args, config):
    """Vision-Pipeline: Bild holen → analysieren → DB-Writeback."""
    interactive = getattr(args, "interactive", False)
    if not args.picsonly:
        load_api_keys()
    imagery_cfg = config["imagery"]
    vision_cfg = config["vision"]
    store_blob = vision_cfg.get("store_image_blob", False) or args.yard

    validate_imagery_config(imagery_cfg)

    # Bestimme Source
    source_mode = args.source
    if source_mode is None:
        source_mode = detect_source()
    print(f"Bildquelle: {source_mode}")

    # Für Map Source brauchen wir eine einzelne PLZ – bei multi-PLZ den ersten konkreten Wert nehmen
    first_plz = args.plz.split(",")[0].strip().replace("*", "") if args.plz else ""
    source_cfg = get_map_source(first_plz, args.country)
    print(f"Kartenquelle: {source_cfg['name']} ({source_cfg['type']})")

    # Interaktiv: Kalibrierung vor der Schleife
    calibration_image = None
    calibration_info = None
    do_calibration = imagery_cfg.get("calibration", False)

    if do_calibration and interactive:
        interactive_calibration(engine, first_plz, args.country, source_cfg, imagery_cfg)

    if do_calibration:
        center_lat, center_lon = _plz_to_center(engine, first_plz, args.country)
        if center_lat:
            calibration_image, calibration_info = load_calibration_image(
                center_lat, center_lon, first_plz, source_cfg, imagery_cfg)
            if calibration_image:
                print(f"Kalibrierbild geladen: {calibration_info.get('ref_label', '?')}")
            elif interactive:
                # Edge mismatch oder kein Kalibrierpunkt → Kalibrierung wurde schon angeboten
                pass

    # Hole Adressen mit allen Filtern
    filter_clause, filter_params = build_filter_clause(args)
    limit = args.limit if args.limit is not None else config.get("limit", 5)
    limit_clause = "" if limit == 0 else f"LIMIT {limit}"

    extra_tags = parse_osm_extra_tags(config)
    extra_cols = "".join(f", {col}" for _, col in extra_tags)

    # Status-Filter: 0=Node, 1=Way, 2=Vision fertig
    if args.picsonly:
        status_clause = "1=1"
        mode_label = "PICSONLY"
    elif args.rescan:
        status_clause = "1=1"
        mode_label = "RESCAN"
    elif args.fill:
        vision_keys = list(config["vision"]["questions"].keys())
        null_checks = " OR ".join(f"{k} IS NULL" for k in vision_keys)
        status_clause = f"(status IN (0, 1) OR ({null_checks}))"
        mode_label = "FILL"
    else:
        status_clause = "status IN (0, 1)"
        mode_label = None

    if interactive:
        mode_label = (mode_label + " INTERACTIVE") if mode_label else "INTERACTIVE"

    # Sortierung: alphabetisch nach Straße + Hausnummer
    order_clause = "ORDER BY street, CAST(housenumber AS UNSIGNED), housenumber"

    query_sql = f"""SELECT address_id, plz, country, street, housenumber, city, lat, lon, geometry{extra_cols}
            FROM pv_dach
            WHERE {status_clause} AND {filter_clause}
            {order_clause}
            {limit_clause}"""

    if VERBOSE:
        print(f"  [VERBOSE] Status-Clause: {status_clause}")
        print(f"  [VERBOSE] SQL:\n    {query_sql.strip()}")
        if filter_params:
            print(f"  [VERBOSE] Params: {filter_params}")

    with engine.connect() as conn:
        rows = conn.execute(text(query_sql), filter_params).fetchall()

    if not rows:
        print("Keine Adressen gefunden.")
        if VERBOSE:
            with engine.connect() as conn:
                total = conn.execute(text("SELECT COUNT(*) FROM pv_dach")).scalar()
                offen = conn.execute(text("SELECT COUNT(*) FROM pv_dach WHERE status IN (0, 1)")).scalar()
                print(f"  [VERBOSE] DB enthält {total} Adressen gesamt, {offen} offen")
        return

    total = len(rows)
    fertig, fehler, skipped = 0, 0, 0
    mode_info = f" [{mode_label}]" if mode_label else ""
    print(f"{total} Adressen zu verarbeiten{f' (LIMIT {limit})' if limit else ''}{mode_info}…\n")

    for i, row in enumerate(rows, 1):
        address_id, row_plz, row_country, street, housenumber, city, lat, lon, geometry_wkt = row[:9]
        osm_context = {col: row[9 + j] for j, (_, col) in enumerate(extra_tags) if row[9 + j]}
        label = f"{street} {housenumber} {row_plz} {city}".strip()
        print(f"Verarbeite {i}/{total}: {label}…")

        try:
            lat_f, lon_f = float(lat), float(lon)
            if VERBOSE:
                print(f"  [VERBOSE] Koordinaten: {lat_f}, {lon_f}")

            # Map Source pro Adresse (PLZ-spezifisch)
            addr_source_cfg = get_map_source(row_plz, row_country)
            if VERBOSE:
                print(f"  [VERBOSE] Kartenquelle: {addr_source_cfg['name']} ({addr_source_cfg['type']})")
                print(f"  [VERBOSE] URL: {addr_source_cfg['url'][:120]}…")

            if source_mode == "qgis":
                output_name = f"{address_id.replace('/', '_')}_{row_plz}.jpg"
                if VERBOSE:
                    print(f"  [VERBOSE] QGIS-Render: {output_name}")
                    if geometry_wkt:
                        print(f"  [VERBOSE] Polygon: {len(geometry_wkt)} chars WKT")
                image = fetch_image_qgis(lat_f, lon_f, addr_source_cfg, imagery_cfg, output_name,
                                         geometry_wkt=geometry_wkt, housenumber=housenumber)
            else:
                if VERBOSE:
                    print(f"  [VERBOSE] Direct-Tile-Fetch: zoom={imagery_cfg['zoom']}, size={imagery_cfg['image_size']}px")
                image = fetch_image_direct(lat_f, lon_f, addr_source_cfg, imagery_cfg,
                                           geometry_wkt=geometry_wkt, housenumber=housenumber)

            if VERBOSE:
                print(f"  [VERBOSE] Bild erhalten: {image.size[0]}x{image.size[1]}px")
                if osm_context:
                    print(f"  [VERBOSE] OSM-Kontext: {osm_context}")

            if args.picsonly:
                # Nur Bild speichern, kein Vision-Call
                if imagery_cfg.get("savepic", False):
                    safe_street = street.replace(" ", "_").replace("/", "_")
                    safe_hn = housenumber.replace("/", "_")
                    filename = f"{row_plz}_{safe_street}_{safe_hn}.jpg"
                    out_dir = Path("output")
                    out_dir.mkdir(exist_ok=True)
                    image.save(str(out_dir / filename), "JPEG", quality=90)
                    print(f"  ✔ Bild gespeichert: output/{filename}")
                else:
                    print(f"  ✔ Bild gerendert ({image.size[0]}x{image.size[1]}px)")
                fertig += 1
                continue

            # Crop (wenn konfiguriert und Polygon vorhanden)
            crop_image = None
            crop_info = None
            if imagery_cfg.get("crop", False) and geometry_wkt:
                # Clean image für Crop holen
                if source_mode == "qgis":
                    clean_for_crop = image  # QGIS liefert combined, Crop nutzt das Hauptbild
                else:
                    clean_for_crop = fetch_image_direct_clean(lat_f, lon_f, addr_source_cfg, imagery_cfg)
                crop_image, crop_info = crop_building(clean_for_crop, geometry_wkt, lat_f, lon_f, imagery_cfg)
                if crop_image and VERBOSE:
                    print(f"  [VERBOSE] Crop: {crop_info['crop_w']}x{crop_info['crop_h']}m")

            # Extra-Bilder für Vision zusammenstellen
            extra_images = []
            if calibration_image and calibration_info:
                cal_label = calibration_info.get("prompt_text") or f"Referenzbild: {calibration_info.get('ref_label', 'Kalibrierung')}"
                extra_images.append((calibration_image, cal_label))
            if crop_image:
                extra_images.append((crop_image, "Gebäude-Crop (1:1, nicht skaliert):"))

            # Vision-Analyse
            if VERBOSE:
                print(f"  [VERBOSE] Vision-Call: model={config['vision']['model']}, images={1 + len(extra_images)}")
            result = analyze_image_vision(image, config, osm_context=osm_context,
                                          extra_images=extra_images if extra_images else None,
                                          calibration_info=calibration_info,
                                          crop_info=crop_info)
            if result is None:
                print(f"  ✘ Vision-Analyse fehlgeschlagen")
                fehler += 1
                continue

            # Roof Slope Correction
            result = apply_roof_slope_correction(result, config)

            if VERBOSE:
                print(f"  [VERBOSE] Vision-Ergebnis: {json.dumps(result, ensure_ascii=False, indent=2)}")

            # Datenblatt speichern (immer bei interactive, sonst nach Config)
            datasheet_path = None
            if interactive or imagery_cfg.get("savepic", False):
                save_datasheet(image, row_plz, street, housenumber, osm_context, result, config)
                safe_street = street.replace(" ", "_").replace("/", "_")
                safe_hn = housenumber.replace("/", "_")
                datasheet_path = Path("output") / f"{row_plz}_{safe_street}_{safe_hn}.jpg"

            # Interactive: Datenblatt anzeigen, take/skip
            if interactive:
                if datasheet_path and datasheet_path.exists():
                    take = interactive_take(image, str(datasheet_path))
                else:
                    image.show()
                    take = interactive_take(image, None)

                if not take:
                    print(f"  ⏭ Übersprungen")
                    skipped += 1
                    continue

            # DB-Writeback
            write_vision_result(engine, address_id, row_plz, row_country, result, config,
                                store_blob=store_blob, image=image)
            if VERBOSE:
                print(f"  [VERBOSE] DB-Update: address_id={address_id}, status=2, blob={'ja' if store_blob else 'nein'}")

            pv_info = "PV vorhanden" if result.get("pv_present") else "Kein PV"
            kwp = result.get("potential_kwp", "?")
            mult = result.get("roof_slope_multiplier_used")
            mult_info = f", slope_mult={mult}" if mult and mult != 1.0 else ""
            print(f"  ✔ {pv_info}, potential_kwp={kwp} kWp, shading={result.get('shading_score')}{mult_info}")
            fertig += 1

        except Exception as e:
            print(f"  ✘ Fehler: {e}")
            fehler += 1

    # Verbleibende zählen
    with engine.connect() as conn:
        remaining = conn.execute(text(f"""
            SELECT COUNT(*) FROM pv_dach
            WHERE status IN (0, 1) AND {filter_clause}
        """), filter_params).scalar()

    skip_info = f", {skipped} übersprungen" if skipped else ""
    print(f"\n{fertig} fertig, {fehler} Fehler{skip_info}. Verbleibend: {remaining} offen.")


# ─── main() ──────────────────────────────────────────────────────────


def main():
    global VERBOSE
    args = parse_args()
    VERBOSE = args.verbose

    db_cfg = load_env()
    if VERBOSE:
        print(f"[VERBOSE] DB: {db_cfg['user']}@{db_cfg['host']}:{db_cfg['port']}/{db_cfg['database']}")

    engine = get_engine(db_cfg)

    db_healthcheck(engine)

    metadata = MetaData()
    build_table(metadata)
    ensure_schema(engine, metadata)

    # Config laden und Auto-Migration
    config = load_config()
    if VERBOSE:
        print(f"[VERBOSE] Config: {CONFIG_FILE}")
        print(f"[VERBOSE] Limit: {config.get('limit', 5)}")
        print(f"[VERBOSE] OSM extra_tags: {config.get('osm', {}).get('extra_tags', '-')}")
        print(f"[VERBOSE] OSM include_in_vision: {config.get('osm', {}).get('include_in_vision', False)}")
        print(f"[VERBOSE] Vision model: {config['vision']['model']}")
        print(f"[VERBOSE] Vision fallback: {config['vision'].get('fallback_models', [])}")
        print(f"[VERBOSE] Vision questions: {', '.join(config['vision']['questions'].keys())}")
        print(f"[VERBOSE] include_certainty: {config['vision'].get('include_certainty', False)}")
        print(f"[VERBOSE] store_image_blob: {config['vision'].get('store_image_blob', False)}")
        print(f"[VERBOSE] Imagery: zoom={config['imagery']['zoom']}, edge={config['imagery'].get('edge', 120)}m, size={config['imagery']['image_size']}px")
        print(f"[VERBOSE] Map-Sources: {MAP_SOURCES_FILE}")
    ensure_osm_columns(engine, config)
    ensure_vision_columns(engine, config)

    if args.stats_only:
        show_stats(engine, args)
        return

    # Validate: --street/--housenumbers require --plz
    if (args.street or args.housenumbers) and not args.plz:
        print("✘ --street/--housenumbers benötigt --plz")
        sys.exit(1)

    # Validate: --plz requires --country (except for --export and --stats-only)
    if args.plz and not args.country and not args.export:
        print("✘ --plz benötigt --country (AT, DE oder CH)")
        sys.exit(1)

    if args.export:
        export_csv(engine, args=args)
        return

    if args.osm_only:
        if not args.plz:
            print("✘ --osm-only benötigt --plz")
            sys.exit(1)
        if not args.country:
            print("✘ --osm-only benötigt --country (AT, DE oder CH)")
            sys.exit(1)

    # OSM-Import: bei --plz + --country immer zuerst Adressen ziehen (außer --noosm)
    if args.plz and args.country and not args.noosm:
        plz_list = [p.strip() for p in args.plz.split(",")]
        expanded = []
        for plz in plz_list:
            if "*" in plz:
                expanded.extend(expand_plz_wildcard(plz, args.country))
            elif "-" in plz:
                lo, hi = plz.split("-", 1)
                expanded.extend(str(p) for p in range(int(lo.strip()), int(hi.strip()) + 1))
            else:
                expanded.append(plz)

        if VERBOSE:
            print(f"  [VERBOSE] PLZ-Liste expandiert: {len(expanded)} PLZs")
            if len(expanded) <= 20:
                print(f"  [VERBOSE] PLZs: {', '.join(expanded)}")

        plz_sleep = config.get("plz_sleep", 0)

        for i, plz in enumerate(expanded, 1):
            print(f"\n{'─'*40}")
            print(f"OSM-Import {i}/{len(expanded)}: PLZ {plz} ({args.country})")
            address_elements, building_ways = fetch_osm(plz, args.country)
            if address_elements:
                import_osm(engine, plz, args.country, address_elements, building_ways, config)
            if plz_sleep > 0 and i < len(expanded):
                if VERBOSE:
                    print(f"  [VERBOSE] Pause {plz_sleep}s …")
                time.sleep(plz_sleep)

        if args.osm_only:
            return

    # Vision-Pipeline: --plz+--country, oder --fill/--rescan/--picsonly (auch ohne PLZ)
    if args.fill or args.rescan or args.picsonly or (args.plz and args.country):
        run_vision_pipeline(engine, args, config)
        return

    if not any([args.osm_only, args.stats_only, args.export, args.yard]):
        print("Kein Modus gewählt. Nutze --help für Optionen.")


if __name__ == "__main__":
    main()
