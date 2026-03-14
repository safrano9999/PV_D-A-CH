#!/usr/bin/env python3
"""PV D-A-CH – Photovoltaik-Potenzialanalyse für Deutschland, Österreich, Schweiz."""

import argparse
import base64
import csv
import io
import json
import math
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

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
    func,
    text,
)
from sqlalchemy.dialects.mysql import DECIMAL

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

import litellm


ENV_FILE = ".PV_D-A-CHenv"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
CONFIG_FILE = "pv_dach.toml"
MAP_SOURCES_FILE = "map_sources.toml"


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
                params[f"hn_{idx}"] = f"{num}%"
                clauses.append(f"housenumber LIKE :hn_{idx}")
                idx += 1
        else:
            params[f"hn_{idx}"] = f"{part.strip()}%"
            clauses.append(f"housenumber LIKE :hn_{idx}")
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
        return " AND ".join(clauses), params
    return "1=1", {}


# ─── CLI ──────────────────────────────────────────────────────────────


def parse_args():
    parser = argparse.ArgumentParser(description="PV D-A-CH – OSM-Adressimport & PV-Analyse")
    parser.add_argument("--plz", type=str, help="PLZ-Filter: '75210', '750*', '75000-75999' (komma-getrennt)")
    parser.add_argument("--country", type=str, choices=["AT", "DE", "CH"], help="Land (AT, DE, CH)")
    parser.add_argument("--street", type=str, help="Straßen-Filter: 'berg*, hauptstraße' (komma-getrennt, Wildcard *)")
    parser.add_argument("--housenumbers", type=str, help="Hausnummer-Filter: '1-3, 6' (Ranges + Einzeln)")
    parser.add_argument("--osm-only", action="store_true", help="Nur OSM-Import durchführen")
    parser.add_argument("--stats-only", action="store_true", help="Nur Statistik anzeigen")
    parser.add_argument("--export", action="store_true", help="CSV-Export")
    parser.add_argument("--yard", action="store_true", help="Satellitenbilder als BLOB speichern")
    parser.add_argument("--source", type=str, choices=["qgis", "direct"], default=None, help="Bildquelle: qgis oder direct (Default: auto)")
    parser.add_argument("--full-run", action="store_true", help="Alle offenen Adressen verarbeiten (ohne LIMIT)")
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
        Column("vision_timestamp", DateTime, nullable=True),
        Column("status", String(20), server_default="offen"),
        Column("pv_absent_percent", Float, nullable=True),
        Column("roof_surface_count", Integer, nullable=True),
        Column("dominant_orientation", String(10), nullable=True),
        Column("shading_score", Float, nullable=True),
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
        indexes = [r[2] for r in conn.execute(text("SHOW INDEX FROM pv_dach")).fetchall()]
        if "uq_address" in indexes:
            conn.execute(text("DROP INDEX uq_address ON pv_dach"))
            print("Migration: Alter Index 'uq_address' entfernt")
        if "uq_address_country" not in indexes:
            conn.execute(text(
                "CREATE UNIQUE INDEX uq_address_country ON pv_dach (country, plz, address_id)"
            ))
            print("Migration: Neuer Index 'uq_address_country' erstellt")


# ─── Aufgabe 2: Auto-Migration (Config -> DB-Spalten) ────────────────


TYPE_MAP = {
    "float": "FLOAT",
    "int": "INT",
    "bool": "TINYINT(1)",
    "string": "VARCHAR(255)",
}


def ensure_vision_columns(engine, config):
    """Liest Config-Keys und legt fehlende DB-Spalten an. Nur ADD, nie DROP/MODIFY."""
    vision_cfg = config["vision"]
    questions = vision_cfg["questions"]
    include_certainty = vision_cfg.get("include_certainty", False)

    with engine.begin() as conn:
        existing_cols = {r[0] for r in conn.execute(text("SHOW COLUMNS FROM pv_dach")).fetchall()}

        for key, spec in questions.items():
            col_type = TYPE_MAP.get(spec["type"], "VARCHAR(255)")
            if key not in existing_cols:
                conn.execute(text(f"ALTER TABLE pv_dach ADD COLUMN {key} {col_type} NULL"))
                print(f"Migration: Spalte '{key}' ({col_type}) hinzugefügt")

            if include_certainty:
                cert_key = f"{key}_certainty"
                if cert_key not in existing_cols:
                    conn.execute(text(f"ALTER TABLE pv_dach ADD COLUMN {cert_key} FLOAT NULL"))
                    print(f"Migration: Spalte '{cert_key}' (FLOAT) hinzugefügt")

        if "potential_kwp" not in existing_cols:
            conn.execute(text("ALTER TABLE pv_dach ADD COLUMN potential_kwp FLOAT NULL"))
            print("Migration: Spalte 'potential_kwp' (FLOAT) hinzugefügt")


# ─── Aufgabe 1: Config-gesteuerter Prompt ────────────────────────────


def build_prompt(config):
    """Baut System- und User-Prompt dynamisch aus [vision.questions] Config."""
    vision_cfg = config["vision"]
    questions = vision_cfg["questions"]
    system_instruction = vision_cfg.get("system_instruction", "")
    include_certainty = vision_cfg.get("include_certainty", False)
    building_terms = config["vision"].get("building_types", {}).get("terms", "")

    lines = []
    json_keys = []

    for key, spec in questions.items():
        question = spec["question"]
        # Für building_description: building_types.terms einfügen
        if key == "building_description" and building_terms:
            question += f" Gebäudetypen: {building_terms}"
        lines.append(f"- {key} ({spec['type']}): {question}")
        json_keys.append(f'  "{key}": <{spec["type"]}>')
        if include_certainty:
            json_keys.append(f'  "{key}_certainty": <float 0.0-1.0>')

    if include_certainty:
        lines.append("")
        lines.append("Für JEDEN Key musst du zusätzlich einen <key>_certainty Wert (float 0.0-1.0) angeben, der deine Sicherheit bei der Einschätzung widerspiegelt.")

    user_prompt = "Analysiere das Satellitenbild und beantworte folgende Fragen:\n\n"
    user_prompt += "\n".join(lines)
    user_prompt += "\n\nAntworte als JSON-Objekt mit genau diesen Keys:\n{\n"
    user_prompt += ",\n".join(json_keys)
    user_prompt += "\n}"

    return system_instruction.strip(), user_prompt


# ─── Aufgabe 3: Vision-Analyse mit Config-Keys ───────────────────────


def analyze_image_vision(image, config):
    """Sendet Bild an LiteLLM Vision-Modell. Gibt geparsten JSON-Dict zurück oder None."""
    vision_cfg = config["vision"]
    system_prompt, user_prompt = build_prompt(config)

    buffer = io.BytesIO()
    image.save(buffer, format="JPEG")
    img_b64 = base64.b64encode(buffer.getvalue()).decode()

    models = [vision_cfg["model"]] + vision_cfg.get("fallback_models", [])
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({
        "role": "user",
        "content": [
            {"type": "text", "text": user_prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
        ],
    })

    for model in models:
        for attempt in range(vision_cfg.get("max_retries", 3)):
            try:
                response = litellm.completion(
                    model=model,
                    messages=messages,
                    timeout=vision_cfg["request_timeout"],
                )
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
            except Exception as e:
                print(f"  ⚠ {model} fehlgeschlagen (Versuch {attempt+1}): {e}")
                continue
        print(f"  ✘ {model} nach {vision_cfg.get('max_retries', 3)} Versuchen aufgegeben")

    return None


# ─── Aufgabe 4: DB-Writeback mit Config-Keys ─────────────────────────


def write_vision_result(engine, address_id, plz, country, result, config, store_blob=False, image=None):
    """Schreibt Vision-Ergebnis dynamisch aus Config-Keys in pv_dach Tabelle."""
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

    set_parts.append("vision_timestamp = NOW()")
    set_parts.append("status = 'fertig'")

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
        done = conn.execute(text(f"SELECT COUNT(*) FROM pv_dach WHERE {where} AND status='fertig'"), params).scalar()
        offen = conn.execute(text(f"SELECT COUNT(*) FROM pv_dach WHERE {where} AND status='offen'"), params).scalar()
    print(f"Gesamt-Adressen: {total}")
    print(f"Fertig:          {done}")
    print(f"Offen:           {offen}")


def load_config():
    """Lädt pv_dach.toml Konfiguration."""
    with open(CONFIG_FILE, "rb") as f:
        return tomllib.load(f)


def load_map_sources():
    """Lädt map_sources.toml."""
    with open(MAP_SOURCES_FILE, "rb") as f:
        return tomllib.load(f)


def get_map_source(plz, country):
    """Wählt Kartenquelle: plz.<PLZ> → land.<COUNTRY> → default."""
    sources = load_map_sources()

    plz_sources = sources.get("plz", {})
    if plz in plz_sources:
        src = plz_sources[plz]
        return {"url": src["url"], "type": src["type"], "layer": src.get("layer"), "name": src.get("name", plz)}

    land_sources = sources.get("land", {})
    if country in land_sources:
        src = land_sources[country]
        return {"url": src["url"], "type": src["type"], "layer": src.get("layer"), "name": src.get("name", country)}

    src = sources["default"]
    return {"url": src["url"], "type": src["type"], "layer": src.get("layer"), "name": src.get("name", "default")}


def fetch_osm(plz, country):
    query = f"""[out:json][timeout:60];
area["ISO3166-1"="{country}"]->.country;
area["postal_code"="{plz}"](area.country)->.searchArea;
(
  node["addr:street"]["addr:housenumber"](area.searchArea);
  way["addr:street"]["addr:housenumber"](area.searchArea);
);
out center;"""

    print(f"Overpass-Abfrage für PLZ {plz} ({country}) …")
    try:
        resp = requests.post(OVERPASS_URL, data={"data": query}, timeout=90)
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"✘ Overpass-Fehler: {e}")
        sys.exit(1)

    data = resp.json()
    elements = data.get("elements", [])
    if not elements:
        print(f"Keine Adressen für PLZ {plz} gefunden.")
        sys.exit(0)

    print(f"{len(elements)} Elemente von Overpass erhalten.")
    return elements


def import_osm(engine, table, plz, country, elements):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    neu, aktualisiert = 0, 0

    with engine.begin() as conn:
        for el in elements:
            tags = el.get("tags", {})
            if el["type"] == "way":
                lat = el.get("center", {}).get("lat")
                lon = el.get("center", {}).get("lon")
            else:
                lat = el.get("lat")
                lon = el.get("lon")

            address_id = f"{el['type']}/{el['id']}"
            street = tags.get("addr:street", "")[:255]
            housenumber = tags.get("addr:housenumber", "")[:50]
            city = tags.get("addr:city", "")[:100]

            existing = conn.execute(
                text("SELECT id FROM pv_dach WHERE country = :country AND plz = :plz AND address_id = :aid"),
                {"country": country, "plz": plz, "aid": address_id},
            ).fetchone()

            if existing:
                conn.execute(
                    text(
                        "UPDATE pv_dach SET street=:street, housenumber=:hn, city=:city, "
                        "lat=:lat, lon=:lon, osm_timestamp=:ts "
                        "WHERE country=:country AND plz=:plz AND address_id=:aid"
                    ),
                    {
                        "street": street,
                        "hn": housenumber,
                        "city": city,
                        "lat": lat,
                        "lon": lon,
                        "ts": now,
                        "country": country,
                        "plz": plz,
                        "aid": address_id,
                    },
                )
                aktualisiert += 1
            else:
                conn.execute(
                    text(
                        "INSERT INTO pv_dach (country, plz, address_id, street, housenumber, city, lat, lon, osm_timestamp, status) "
                        "VALUES (:country, :plz, :aid, :street, :hn, :city, :lat, :lon, :ts, 'offen')"
                    ),
                    {
                        "country": country,
                        "plz": plz,
                        "aid": address_id,
                        "street": street,
                        "hn": housenumber,
                        "city": city,
                        "lat": lat,
                        "lon": lon,
                        "ts": now,
                    },
                )
                neu += 1

    gesamt = neu + aktualisiert
    print(f"{gesamt} Adressen importiert, {neu} neu, {aktualisiert} aktualisiert")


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

    exclude = {"id", "sat_image_blob"}
    col_indices = [i for i, c in enumerate(columns) if c not in exclude]
    out_columns = [columns[i] for i in col_indices]

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"export_{timestamp}.csv"

    with open(filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(out_columns)
        for row in rows:
            writer.writerow([row[i] for i in col_indices])

    print(f"{len(rows)} Zeilen exportiert → {filename}")


# ─── Image Fetching ──────────────────────────────────────────────────


def detect_source():
    """Auto-Detection: qgis verfügbar? Sonst direct."""
    if shutil.which("qgis_process"):
        return "qgis"
    for runtime in ["podman", "docker"]:
        try:
            result = subprocess.run(
                [runtime, "ps", "--format", "{{.Names}}"],
                capture_output=True, text=True, timeout=5,
            )
            if "qgis" in result.stdout:
                return "qgis"
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    return "direct"


def latlon_to_tile(lat, lon, zoom):
    """Konvertiert lat/lon zu Tile-Koordinaten."""
    n = 2 ** zoom
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return x, y


def fetch_image_direct(lat, lon, source_cfg, imagery_cfg):
    """Lädt Bild als 3x3 Tile-Grid (XYZ) oder per WMS."""
    if source_cfg["type"] == "wms":
        return fetch_image_wms(lat, lon, source_cfg, imagery_cfg)

    zoom = imagery_cfg["zoom"]
    cx, cy = latlon_to_tile(lat, lon, zoom)
    url_template = source_cfg["url"]

    tile_size = 256
    grid = 3
    combined = Image.new("RGB", (tile_size * grid, tile_size * grid))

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


def fetch_image_wms(lat, lon, source_cfg, imagery_cfg):
    """WMS GetMap Request mit BBox um lat/lon."""
    from owslib.wms import WebMapService

    radius_deg = imagery_cfg["bbox_radius_m"] / 111320.0
    bbox = (lon - radius_deg, lat - radius_deg, lon + radius_deg, lat + radius_deg)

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


def fetch_image_qgis(lat, lon, source_cfg, imagery_cfg, output_path):
    """Führt PyQGIS-Script im Container aus (best effort)."""
    radius = imagery_cfg["bbox_radius_m"]
    size = imagery_cfg["image_size"]
    url = source_cfg["url"]
    layer_name = source_cfg.get("layer", "")
    src_type = source_cfg["type"]

    script = f"""
import os, sys
sys.path.insert(0, "/usr/share/qgis/python")
sys.path.insert(0, "/usr/share/qgis/python/plugins")
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from qgis.core import *
app = QgsApplication([], False)
app.initQgis()

lat, lon = {lat}, {lon}
radius = {radius}
size = {size}

# BBox berechnen
radius_deg = radius / 111320.0
xmin, ymin = lon - radius_deg, lat - radius_deg
xmax, ymax = lon + radius_deg, lat + radius_deg
extent = QgsRectangle(xmin, ymin, xmax, ymax)

if "{src_type}" == "wms":
    uri = "url={url}&layers={layer_name}&styles=&format=image/jpeg&crs=EPSG:4326"
    layer = QgsRasterLayer(uri, "sat", "wms")
else:
    uri = "type=xyz&url={url}"
    layer = QgsRasterLayer(uri, "sat", "wms")

if not layer.isValid():
    print("FEHLER: Layer ungueltig", file=sys.stderr)
    sys.exit(1)

settings = QgsMapSettings()
settings.setLayers([layer])
settings.setExtent(extent)
settings.setOutputSize(QSize(size, size))

render = QgsMapRendererParallelJob(settings)
render.start()
render.waitForFinished()
img = render.renderedImage()
img.save("/data/qgis_output/{output_path}")
app.exitQgis()
"""
    result = subprocess.run(
        ["podman", "exec", "qgis", "python3", "-c", script],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"QGIS Fehler: {result.stderr}")

    local_path = Path("qgis_output") / output_path
    return Image.open(local_path)


# ─── API Keys ────────────────────────────────────────────────────────


def load_api_keys():
    """Lädt API-Keys aus .PV_D-A-CHenv in os.environ für LiteLLM."""
    import os
    env = dotenv_values(ENV_FILE)
    key_names = [
        "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
        "GROQ_API_KEY", "MISTRAL_API_KEY", "XAI_API_KEY",
    ]
    for k in key_names:
        if env.get(k) and k not in os.environ:
            os.environ[k] = env[k]


# ─── Aufgabe 6: Vision-Pipeline (integriert) ─────────────────────────


def run_vision_pipeline(engine, args, config):
    """Vision-Pipeline: Bild holen → analysieren → DB-Writeback."""
    load_api_keys()
    imagery_cfg = config["imagery"]
    vision_cfg = config["vision"]
    store_blob = vision_cfg.get("store_image_blob", False) or args.yard

    # Bestimme Source
    source_mode = args.source
    if source_mode is None:
        source_mode = detect_source()
    print(f"Bildquelle: {source_mode}")

    # Für Map Source brauchen wir eine einzelne PLZ – bei multi-PLZ den ersten konkreten Wert nehmen
    first_plz = args.plz.split(",")[0].strip().replace("*", "") if args.plz else ""
    source_cfg = get_map_source(first_plz, args.country)
    print(f"Kartenquelle: {source_cfg['name']} ({source_cfg['type']})")

    # Hole offene Adressen mit allen Filtern
    filter_clause, filter_params = build_filter_clause(args)
    limit_clause = "" if args.full_run else "LIMIT 5"

    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT address_id, plz, country, street, housenumber, city, lat, lon
            FROM pv_dach
            WHERE status = 'offen' AND {filter_clause}
            {limit_clause}
        """), filter_params).fetchall()

    if not rows:
        print("Keine offenen Adressen gefunden.")
        return

    total = len(rows)
    fertig, fehler = 0, 0
    print(f"{total} Adressen zu verarbeiten{' (LIMIT 5)' if not args.full_run else ''}…\n")

    for i, row in enumerate(rows, 1):
        address_id, row_plz, row_country, street, housenumber, city, lat, lon = row
        label = f"{street} {housenumber} {row_plz} {city}".strip()
        print(f"Verarbeite {i}/{total}: {label}…")

        try:
            lat_f, lon_f = float(lat), float(lon)

            # Map Source pro Adresse (PLZ-spezifisch)
            addr_source_cfg = get_map_source(row_plz, row_country)

            if source_mode == "qgis":
                output_name = f"{address_id.replace('/', '_')}_{row_plz}.jpg"
                image = fetch_image_qgis(lat_f, lon_f, addr_source_cfg, imagery_cfg, output_name)
            else:
                image = fetch_image_direct(lat_f, lon_f, addr_source_cfg, imagery_cfg)

            # Vision-Analyse
            result = analyze_image_vision(image, config)
            if result is None:
                print(f"  ✘ Vision-Analyse fehlgeschlagen")
                fehler += 1
                continue

            # DB-Writeback
            write_vision_result(engine, address_id, row_plz, row_country, result, config,
                                store_blob=store_blob, image=image)

            pv_info = "PV vorhanden" if result.get("pv_present") else "Kein PV"
            kwp = result.get("potential_kwp", "?")
            print(f"  ✔ {pv_info}, potential_kwp={kwp} kWp, shading={result.get('shading_score')}")
            fertig += 1

        except Exception as e:
            print(f"  ✘ Fehler: {e}")
            fehler += 1

    # Verbleibende zählen
    with engine.connect() as conn:
        remaining = conn.execute(text(f"""
            SELECT COUNT(*) FROM pv_dach
            WHERE status = 'offen' AND {filter_clause}
        """), filter_params).scalar()

    print(f"\n{fertig} fertig, {fehler} Fehler. Verbleibend: {remaining} offen.")


# ─── main() ──────────────────────────────────────────────────────────


def main():
    args = parse_args()
    db_cfg = load_env()
    engine = get_engine(db_cfg)

    db_healthcheck(engine)

    metadata = MetaData()
    table = build_table(metadata)
    ensure_schema(engine, metadata)

    # Config laden und Auto-Migration
    config = load_config()
    ensure_vision_columns(engine, config)

    if args.stats_only:
        show_stats(engine, args)
        return

    # Validate: --plz requires --country (except for --export and --stats-only)
    if args.plz and not args.country and not args.export:
        print("✘ --plz benötigt --country (AT, DE oder CH)")
        sys.exit(1)

    if args.osm_only:
        if not args.plz:
            print("✘ --osm-only benötigt --plz")
            sys.exit(1)
        if not args.country:
            print("✘ --osm-only benötigt --country (AT, DE oder CH)")
            sys.exit(1)
        elements = fetch_osm(args.plz, args.country)
        import_osm(engine, table, args.plz, args.country, elements)
        return

    if args.export:
        export_csv(engine, args=args)
        return

    # Vision-Pipeline: wenn --plz und --country, aber kein anderer Modus
    if args.plz and args.country and not any([args.osm_only, args.stats_only, args.export]):
        run_vision_pipeline(engine, args, config)
        return

    if not any([args.osm_only, args.stats_only, args.export, args.yard]):
        print("Kein Modus gewählt. Nutze --help für Optionen.")


if __name__ == "__main__":
    main()
