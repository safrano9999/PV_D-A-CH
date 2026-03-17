"""Database schema, migrations, queries, stats, export."""

import csv
from datetime import datetime
from pathlib import Path

from sqlalchemy import (
    Column, DateTime, Float, Integer, LargeBinary, MetaData, String, Table,
    UniqueConstraint, text,
)
from sqlalchemy.dialects.mysql import DECIMAL

import shared
from cli import build_filter_clause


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
    import sys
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


def ensure_osm_columns(engine, config):
    """Legt fehlende DB-Spalten für OSM extra_tags an."""
    from osm import parse_osm_extra_tags
    extra = parse_osm_extra_tags(config)
    if not extra:
        if shared.VERBOSE:
            print("  [VERBOSE] Keine OSM extra_tags konfiguriert")
        return
    with engine.begin() as conn:
        existing = {r[0] for r in conn.execute(text("SHOW COLUMNS FROM pv_dach")).fetchall()}
        if shared.VERBOSE:
            print(f"  [VERBOSE] DB-Spalten vorhanden: {len(existing)}")
        for _osm_tag, col in extra:
            if col not in existing:
                conn.execute(text(f"ALTER TABLE pv_dach ADD COLUMN {col} VARCHAR(255) NULL"))
                print(f"Migration: OSM-Spalte '{col}' hinzugefügt")
            elif shared.VERBOSE:
                print(f"  [VERBOSE] OSM-Spalte '{col}' existiert bereits")


def ensure_vision_columns(engine, config):
    """Liest Config-Keys und legt fehlende DB-Spalten an."""
    questions = config["vision"]["questions"]

    with engine.begin() as conn:
        existing_cols = {r[0] for r in conn.execute(text("SHOW COLUMNS FROM pv_dach")).fetchall()}

        # Column type info for migration check
        col_types = {r[0]: str(r[1]) for r in conn.execute(text("SHOW COLUMNS FROM pv_dach")).fetchall()}

        for key, spec in questions.items():
            col_type = shared.TYPE_MAP.get(spec["type"], "TEXT")
            if key not in existing_cols:
                conn.execute(text(f"ALTER TABLE pv_dach ADD COLUMN {key} {col_type} NULL"))
                print(f"Migration: Spalte '{key}' ({col_type}) hinzugefügt")
            elif spec["type"] == "string" and "varchar" in col_types.get(key, "").lower():
                conn.execute(text(f"ALTER TABLE pv_dach MODIFY COLUMN {key} TEXT"))
                print(f"Migration: Spalte '{key}' VARCHAR → TEXT")
            elif shared.VERBOSE:
                print(f"  [VERBOSE] Vision-Spalte '{key}' ({col_type}) existiert bereits")

            cert_key = f"{key}_certainty"
            if cert_key not in existing_cols:
                conn.execute(text(f"ALTER TABLE pv_dach ADD COLUMN {cert_key} FLOAT NULL"))
                print(f"Migration: Spalte '{cert_key}' (FLOAT) hinzugefügt")
            elif shared.VERBOSE:
                print(f"  [VERBOSE] Certainty-Spalte '{cert_key}' existiert bereits")

        if "potential_kwp" not in existing_cols:
            conn.execute(text("ALTER TABLE pv_dach ADD COLUMN potential_kwp FLOAT NULL"))
            print("Migration: Spalte 'potential_kwp' (FLOAT) hinzugefügt")
        elif shared.VERBOSE:
            print("  [VERBOSE] Spalte 'potential_kwp' existiert bereits")

        for corr_col in ("roof_area_total_sqm_corrected", "roof_area_usable_sqm_corrected",
                         "roof_slope_multiplier_used"):
            if corr_col not in existing_cols:
                conn.execute(text(f"ALTER TABLE pv_dach ADD COLUMN {corr_col} FLOAT NULL"))
                print(f"Migration: Spalte '{corr_col}' (FLOAT) hinzugefügt")
            elif shared.VERBOSE:
                print(f"  [VERBOSE] Spalte '{corr_col}' existiert bereits")


def write_vision_result(engine, address_id, plz, country, result, config, store_blob=False, image=None):
    """Schreibt Vision-Ergebnis dynamisch aus Config-Keys in pv_dach-Tabelle."""
    import io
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

    if "potential_kwp" in result:
        set_parts.append("potential_kwp = :potential_kwp")
        params["potential_kwp"] = result["potential_kwp"]

    for corr_col in ("roof_area_total_sqm_corrected", "roof_area_usable_sqm_corrected",
                     "roof_slope_multiplier_used"):
        if corr_col in result:
            set_parts.append(f"{corr_col} = :{corr_col}")
            params[corr_col] = result[corr_col]

    set_parts.append("vision_timestamp = NOW()")
    set_parts.append("imagery_timestamp = NOW()")
    set_parts.append("status = 2")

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

    config = shared.load_config()
    exclude = set(config.get("export", {}).get("exclude_columns", ["id", "sat_image_blob"]))
    col_indices = [i for i, c in enumerate(columns) if c not in exclude]
    out_columns = [columns[i] for i in col_indices]

    if shared.VERBOSE:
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
