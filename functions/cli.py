"""CLI argument parsing, filter functions, PLZ expansion."""

import argparse
import re
import shared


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

    if shared.VERBOSE:
        print(f"  [VERBOSE] Wildcard '{pattern}' ({country}, {total_len}-stellig) → {len(plzs)} PLZs ({plzs[0]}–{plzs[-1]})")
    return plzs


# ─── Filter-Parsing ─────────────────────────────────────────────────


def parse_plz_filter(plz_str):
    """Parst PLZ-Filter: '20095, 200*, 20000-20999' -> SQL WHERE clause parts."""
    parts = [p.strip() for p in plz_str.split(",")]
    clauses = []
    params = {}

    for i, part in enumerate(parts):
        if "-" in part and not part.startswith("-"):
            lo, hi = part.split("-", 1)
            params[f"plz_lo_{i}"] = lo.strip()
            params[f"plz_hi_{i}"] = hi.strip()
            clauses.append(f"plz BETWEEN :plz_lo_{i} AND :plz_hi_{i}")
        elif "*" in part:
            params[f"plz_like_{i}"] = part.replace("*", "%")
            clauses.append(f"plz LIKE :plz_like_{i}")
        else:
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
    """Parst Housenumber-Filter: '1-3, 6' -> SQL WHERE clause parts."""
    if len(hn_str) > 4096:
        raise ValueError("house-number filter is too long")
    parts = [p.strip() for p in hn_str.split(",")]
    clauses = []
    params = {}
    idx = 0

    for part in parts:
        if "-" in part:
            lo, hi = part.split("-", 1)
            lo, hi = int(lo.strip()), int(hi.strip())
            if lo < 0 or hi < lo or hi - lo + idx > 1000:
                raise ValueError("house-number range must contain at most 1000 values")
            for num in range(lo, hi + 1):
                params[f"hn_{idx}"] = f"^{num}([^0-9]|$)"
                if shared.db_backend_name() == "postgresql":
                    clauses.append(f"housenumber ~ :hn_{idx}")
                else:
                    clauses.append(f"housenumber REGEXP :hn_{idx}")
                idx += 1
        else:
            params[f"hn_{idx}"] = f"^{re.escape(part.strip())}([^0-9]|$)"
            if shared.db_backend_name() == "postgresql":
                clauses.append(f"housenumber ~ :hn_{idx}")
            else:
                clauses.append(f"housenumber REGEXP :hn_{idx}")
            idx += 1

    clause = " OR ".join(clauses)
    if len(clauses) > 1:
        clause = f"({clause})"
    return clause, params


def build_filter_clause(args):
    """Baut kombinierte WHERE-Clause aus allen Filtern."""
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

    if shared.VERBOSE:
        print(f"  [VERBOSE] Filter-Clause: {clause}")
        if params:
            print(f"  [VERBOSE] Filter-Params: {params}")

    return clause, params


# ─── Argparser ───────────────────────────────────────────────────────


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
