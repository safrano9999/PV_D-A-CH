"""Database schema, migrations, queries, stats, export."""

import csv
from datetime import datetime

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    String,
    Table,
    UniqueConstraint,
    inspect,
    text,
)

import shared
from cli import build_filter_clause

PV_DACH_TABLE = shared.table_name()
UNIQUE_ADDRESS_INDEX = f"uq_{PV_DACH_TABLE}_address_country"


def _dialect_name(bind):
    return bind.dialect.name


def _is_postgresql(bind):
    return _dialect_name(bind) == "postgresql"


def _quote_ident(bind, name):
    return bind.dialect.identifier_preparer.quote(name)


def _qualified_table(bind, table_name):
    return _quote_ident(bind, table_name)


def get_table_columns(bind, table_name=PV_DACH_TABLE):
    return inspect(bind).get_columns(table_name)


def get_column_names(bind, table_name=PV_DACH_TABLE):
    return {col["name"] for col in get_table_columns(bind, table_name)}


def get_column_types(bind, table_name=PV_DACH_TABLE):
    return {col["name"]: str(col["type"]).lower() for col in get_table_columns(bind, table_name)}


def _get_index_names(bind, table_name=PV_DACH_TABLE):
    return {idx["name"] for idx in inspect(bind).get_indexes(table_name)}


def _get_unique_constraint_names(bind, table_name=PV_DACH_TABLE):
    return {
        item["name"]
        for item in inspect(bind).get_unique_constraints(table_name)
        if item.get("name")
    }


def add_column(bind, column_name, column_sql, table_name=PV_DACH_TABLE):
    table_sql = _qualified_table(bind, table_name)
    col_sql = _quote_ident(bind, column_name)
    bind.execute(text(f"ALTER TABLE {table_sql} ADD COLUMN {col_sql} {column_sql}"))


def drop_index(bind, index_name, table_name=PV_DACH_TABLE):
    if _is_postgresql(bind):
        bind.execute(text(f"DROP INDEX IF EXISTS {_quote_ident(bind, index_name)}"))
    else:
        bind.execute(
            text(
                f"DROP INDEX {_quote_ident(bind, index_name)} ON {_qualified_table(bind, table_name)}"
            )
        )


def drop_constraint(bind, constraint_name, table_name=PV_DACH_TABLE):
    if _is_postgresql(bind):
        bind.execute(
            text(
                f"ALTER TABLE {_qualified_table(bind, table_name)} "
                f"DROP CONSTRAINT IF EXISTS {_quote_ident(bind, constraint_name)}"
            )
        )


def build_table(metadata):
    return Table(
        PV_DACH_TABLE,
        metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("country", String(2), nullable=True),
        Column("plz", String(10), nullable=False),
        Column("address_id", String(64), nullable=False),
        Column("street", String(255)),
        Column("housenumber", String(50)),
        Column("city", String(100)),
        Column("lat", Numeric(10, 7)),
        Column("lon", Numeric(10, 7)),
        Column("osm_timestamp", DateTime),
        Column("osm_element_timestamp", DateTime, nullable=True),
        Column("vision_timestamp", DateTime, nullable=True),
        Column("imagery_timestamp", DateTime, nullable=True),
        Column("status", Integer, server_default=text("0")),
        Column(
            "sat_image_blob",
            LargeBinary().with_variant(LargeBinary(length=2**24 - 1), "mysql"),
            nullable=True,
        ),
        UniqueConstraint("country", "plz", "address_id", name=UNIQUE_ADDRESS_INDEX),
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
        cols = get_column_names(conn)
        if "country" not in cols:
            add_column(conn, "country", "VARCHAR(2) NULL")
            print("Migration: Spalte 'country' hinzugefügt")
        if "osm_element_timestamp" not in cols:
            add_column(conn, "osm_element_timestamp", "TIMESTAMP NULL")
            print("Migration: Spalte 'osm_element_timestamp' hinzugefügt")
        if "imagery_timestamp" not in cols:
            add_column(conn, "imagery_timestamp", "TIMESTAMP NULL")
            print("Migration: Spalte 'imagery_timestamp' hinzugefügt")

        col_types = get_column_types(conn)
        if "status" in col_types and any(
            marker in col_types["status"] for marker in ("char", "text", "varchar")
        ):
            print("Migration: status VARCHAR → INT …")
            add_column(conn, "status_new", "INTEGER DEFAULT 0")
            conn.execute(
                text(
                    f"UPDATE {PV_DACH_TABLE} SET status_new = CASE WHEN status = 'fertig' THEN 2 ELSE 1 END"
                )
            )
            conn.execute(text(f"ALTER TABLE {_qualified_table(conn, PV_DACH_TABLE)} DROP COLUMN status"))
            add_column(conn, "status", "INTEGER DEFAULT 0")
            conn.execute(text(f"UPDATE {PV_DACH_TABLE} SET status = status_new"))
            conn.execute(text(f"ALTER TABLE {_qualified_table(conn, PV_DACH_TABLE)} DROP COLUMN status_new"))
            print("Migration: status auf INT umgestellt (offen→1, fertig→2)")

        unique_constraints = _get_unique_constraint_names(conn)
        indexes = _get_index_names(conn)
        if "uq_address" in unique_constraints:
            drop_constraint(conn, "uq_address")
            print("Migration: Alter Constraint 'uq_address' entfernt")
        if "uq_address" in indexes:
            drop_index(conn, "uq_address")
            print("Migration: Alter Index 'uq_address' entfernt")
        if "uq_address_country" not in unique_constraints and "uq_address_country" not in indexes:
            conn.execute(
                text(
                    f"CREATE UNIQUE INDEX {UNIQUE_ADDRESS_INDEX} ON {PV_DACH_TABLE} (country, plz, address_id)"
                )
            )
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
        existing = get_column_names(conn)
        if shared.VERBOSE:
            print(f"  [VERBOSE] DB-Spalten vorhanden: {len(existing)}")
        for _osm_tag, col in extra:
            if col not in existing:
                add_column(conn, col, "VARCHAR(255) NULL")
                print(f"Migration: OSM-Spalte '{col}' hinzugefügt")
            elif shared.VERBOSE:
                print(f"  [VERBOSE] OSM-Spalte '{col}' existiert bereits")


def ensure_runtime_columns(engine):
    """Legt zusätzliche Laufzeit-/UI-Spalten an, die nicht aus der Vision-Config kommen."""
    with engine.begin() as conn:
        existing = get_column_names(conn)
        if "geometry" not in existing:
            add_column(conn, "geometry", "TEXT NULL")
            print("Migration: Spalte 'geometry' (TEXT) hinzugefügt")
        if "is_reference" not in existing:
            add_column(conn, "is_reference", "BOOLEAN DEFAULT FALSE")
            print("Migration: Spalte 'is_reference' hinzugefügt")
        if "trusted" not in existing:
            add_column(conn, "trusted", "BOOLEAN DEFAULT FALSE")
            print("Migration: Spalte 'trusted' hinzugefügt")


def ensure_vision_columns(engine, config):
    """Liest Config-Keys und legt fehlende DB-Spalten an."""
    questions = config["vision"]["questions"]

    with engine.begin() as conn:
        existing_cols = get_column_names(conn)
        col_types = get_column_types(conn)

        for key, spec in questions.items():
            col_type = shared.TYPE_MAP.get(spec["type"], "TEXT")
            if key not in existing_cols:
                add_column(conn, key, f"{col_type} NULL")
                print(f"Migration: Spalte '{key}' ({col_type}) hinzugefügt")
            elif spec["type"] == "string" and "varchar" in col_types.get(key, ""):
                quoted = _quote_ident(conn, key)
                if _is_postgresql(conn):
                    conn.execute(
                        text(
                            f"ALTER TABLE {_qualified_table(conn, PV_DACH_TABLE)} "
                            f"ALTER COLUMN {quoted} TYPE TEXT"
                        )
                    )
                else:
                    conn.execute(
                        text(
                            f"ALTER TABLE {_qualified_table(conn, PV_DACH_TABLE)} "
                            f"MODIFY COLUMN {quoted} TEXT"
                        )
                    )
                print(f"Migration: Spalte '{key}' VARCHAR → TEXT")
            elif shared.VERBOSE:
                print(f"  [VERBOSE] Vision-Spalte '{key}' ({col_type}) existiert bereits")

            cert_key = f"{key}_certainty"
            if cert_key not in existing_cols:
                add_column(conn, cert_key, "FLOAT NULL")
                print(f"Migration: Spalte '{cert_key}' (FLOAT) hinzugefügt")
            elif shared.VERBOSE:
                print(f"  [VERBOSE] Certainty-Spalte '{cert_key}' existiert bereits")

        if "potential_kwp" not in existing_cols:
            add_column(conn, "potential_kwp", "FLOAT NULL")
            print("Migration: Spalte 'potential_kwp' (FLOAT) hinzugefügt")
        elif shared.VERBOSE:
            print("  [VERBOSE] Spalte 'potential_kwp' existiert bereits")

        for corr_col in (
            "roof_area_total_sqm_corrected",
            "roof_area_usable_sqm_corrected",
            "roof_slope_multiplier_used",
        ):
            if corr_col not in existing_cols:
                add_column(conn, corr_col, "FLOAT NULL")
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

    for corr_col in (
        "roof_area_total_sqm_corrected",
        "roof_area_usable_sqm_corrected",
        "roof_slope_multiplier_used",
    ):
        if corr_col in result:
            set_parts.append(f"{corr_col} = :{corr_col}")
            params[corr_col] = result[corr_col]

    set_parts.append("vision_timestamp = CURRENT_TIMESTAMP")
    set_parts.append("imagery_timestamp = CURRENT_TIMESTAMP")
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
        conn.execute(
            text(
                f"UPDATE {PV_DACH_TABLE} SET {set_clause} "
                f"WHERE address_id = :aid AND plz = :plz AND country = :country"
            ),
            params,
        )


def show_stats(engine, args=None):
    """Statistik anzeigen, optional mit Filtern."""
    where = "1=1"
    params = {}
    if args and (args.plz or args.country or args.street or args.housenumbers):
        where, params = build_filter_clause(args)

    with engine.connect() as conn:
        total = conn.execute(text(f"SELECT COUNT(*) FROM {PV_DACH_TABLE} WHERE {where}"), params).scalar()
        nodes = conn.execute(text(f"SELECT COUNT(*) FROM {PV_DACH_TABLE} WHERE {where} AND status=0"), params).scalar()
        ways = conn.execute(text(f"SELECT COUNT(*) FROM {PV_DACH_TABLE} WHERE {where} AND status=1"), params).scalar()
        done = conn.execute(text(f"SELECT COUNT(*) FROM {PV_DACH_TABLE} WHERE {where} AND status=2"), params).scalar()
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
        result = conn.execute(text(f"SELECT * FROM {PV_DACH_TABLE} WHERE {where}"), params)
        rows = result.fetchall()
        columns = list(result.keys())

    config = shared.load_config()
    exclude = set(config.get("export", {}).get("exclude_columns", ["id", "sat_image_blob"]))
    col_indices = [i for i, c in enumerate(columns) if c not in exclude]
    out_columns = [columns[i] for i in col_indices]

    if shared.VERBOSE:
        print(
            f"  [VERBOSE] {len(rows)} Zeilen, {len(columns)} Spalten gesamt, "
            f"{len(exclude)} ausgeschlossen: {exclude}"
        )
        print(f"  [VERBOSE] Export-Spalten: {out_columns}")

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"export_{timestamp}.csv"

    with open(filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(out_columns)
        for row in rows:
            writer.writerow([row[i] for i in col_indices])

    print(f"{len(rows)} Zeilen exportiert → {filename}")
