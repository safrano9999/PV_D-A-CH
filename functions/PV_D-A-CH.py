#!/usr/bin/env python3
"""PV D-A-CH – Photovoltaik-Potenzialanalyse für Deutschland, Österreich, Schweiz."""

import json
import os
import sys
import time
from pathlib import Path

# ─── Auto-Activate venv ─────────────────────────────────────────────
VENV = Path(__file__).resolve().parent / "venv"
if VENV.exists() and not sys.prefix.startswith(str(VENV)):
    venv_python = VENV / "bin" / "python3"
    if venv_python.exists():
        os.execv(str(venv_python), [str(venv_python)] + sys.argv)

from sqlalchemy import MetaData, text

import shared
from cli import parse_args, expand_plz_wildcard, build_filter_clause
from db import (
    build_table, db_healthcheck, ensure_schema, ensure_osm_columns,
    ensure_vision_columns, write_vision_result, show_stats, export_csv,
)
from osm import fetch_osm, import_osm, parse_osm_extra_tags
from imagery import (
    validate_imagery_config, detect_source, fetch_image_direct,
    fetch_image_direct_clean, fetch_image_qgis, crop_building, save_datasheet,
    compose_grid, _stamp_number, draw_overlay,
)
from vision import analyze_image_vision, apply_roof_slope_correction
from interactive import (
    interactive_calibration, load_calibration_image, interactive_review,
    load_reference_images, _plz_to_center,
)


# ─── Vision-Pipeline ─────────────────────────────────────────────────


def run_vision_pipeline(engine, args, config):
    """Vision-Pipeline: Bild holen → analysieren → DB-Writeback."""
    interactive = getattr(args, "interactive", False)
    if not args.picsonly:
        shared.ensure_openai_compatible_api()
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
    source_cfg = shared.get_map_source(first_plz, args.country)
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

    # Referenzbilder laden
    reference_images = load_reference_images()
    if reference_images:
        print(f"{len(reference_images)} Referenzbild(er) geladen.")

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
    house_sort = shared.numeric_prefix_sort_expr("housenumber")
    order_clause = f"ORDER BY street, {house_sort}, housenumber"

    query_sql = f"""SELECT address_id, plz, country, street, housenumber, city, lat, lon, geometry{extra_cols}
            FROM {shared.table_name()}
            WHERE {status_clause} AND {filter_clause}
            {order_clause}
            {limit_clause}"""

    if shared.VERBOSE:
        print(f"  [VERBOSE] Status-Clause: {status_clause}")
        print(f"  [VERBOSE] SQL:\n    {query_sql.strip()}")
        if filter_params:
            print(f"  [VERBOSE] Params: {filter_params}")

    with engine.connect() as conn:
        rows = conn.execute(text(query_sql), filter_params).fetchall()

    if not rows:
        print("Keine Adressen gefunden.")
        if shared.VERBOSE:
            with engine.connect() as conn:
                total = conn.execute(text(f"SELECT COUNT(*) FROM {shared.table_name()}")).scalar()
                offen = conn.execute(text(f"SELECT COUNT(*) FROM {shared.table_name()} WHERE status IN (0, 1)")).scalar()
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
            if shared.VERBOSE:
                print(f"  [VERBOSE] Koordinaten: {lat_f}, {lon_f}")

            # Map Source pro Adresse (PLZ-spezifisch)
            addr_source_cfg = shared.get_map_source(row_plz, row_country)
            if shared.VERBOSE:
                print(f"  [VERBOSE] Kartenquelle: {addr_source_cfg['name']} ({addr_source_cfg['type']})")
                print(f"  [VERBOSE] URL: {addr_source_cfg['url'][:120]}…")

            # Clean-Bild holen (immer separat für Grid-Kacheln)
            if shared.VERBOSE:
                if source_mode == "qgis":
                    print(f"  [VERBOSE] QGIS-Modus, hole Clean via WMS direkt")
                else:
                    print(f"  [VERBOSE] Direct-Tile-Fetch: zoom={imagery_cfg['zoom']}, size={imagery_cfg['image_size']}px")
            clean_image = fetch_image_direct_clean(lat_f, lon_f, addr_source_cfg, imagery_cfg)

            if shared.VERBOSE:
                print(f"  [VERBOSE] Bild erhalten: {clean_image.size[0]}x{clean_image.size[1]}px")
                if osm_context:
                    print(f"  [VERBOSE] OSM-Kontext: {osm_context}")

            if args.picsonly:
                if imagery_cfg.get("savepic", False):
                    safe_street = street.replace(" ", "_").replace("/", "_")
                    safe_hn = housenumber.replace("/", "_")
                    filename = f"{row_plz}_{safe_street}_{safe_hn}.jpg"
                    out_dir = Path("output")
                    out_dir.mkdir(exist_ok=True)
                    clean_image.save(str(out_dir / filename), "JPEG", quality=90)
                    print(f"  ✔ Bild gespeichert: output/{filename}")
                else:
                    print(f"  ✔ Bild gerendert ({clean_image.size[0]}x{clean_image.size[1]}px)")
                fertig += 1
                continue

            # Overlay-Bild erzeugen
            radius_m = imagery_cfg.get("edge", 120) / 2
            overlay_image = draw_overlay(clean_image, geometry_wkt, housenumber, lat_f, lon_f, radius_m)

            # Crop (wenn konfiguriert und Polygon vorhanden)
            crop_image = None
            crop_info = None
            if imagery_cfg.get("crop", False) and geometry_wkt:
                crop_image, crop_info = crop_building(clean_image, geometry_wkt, lat_f, lon_f, imagery_cfg)
                if crop_image and shared.VERBOSE:
                    print(f"  [VERBOSE] Crop: {crop_info['crop_w']}x{crop_info['crop_h']}m")

            # Alle Kacheln sammeln — jede quadratisch, nummeriert
            grid_panels = []
            grid_labels = []
            num = 1

            # ① Clean
            grid_panels.append((_stamp_number(clean_image, num), num))
            num += 1

            # ② Overlay
            grid_panels.append((_stamp_number(overlay_image, num), num))
            num += 1

            # ③ Kalibrierung
            if calibration_image and calibration_info:
                cal_label = calibration_info.get("prompt_text") or f"Referenzbild: {calibration_info.get('ref_label', 'Kalibrierung')}"
                grid_panels.append((_stamp_number(calibration_image, num), num))
                grid_labels.append((cal_label, num))
                num += 1

            # ④+ Referenzbilder
            for ref_img, ref_text in reference_images:
                grid_panels.append((_stamp_number(ref_img, num), num))
                grid_labels.append((ref_text, num))
                num += 1

            # Crop als letzte Kachel
            if crop_image:
                grid_panels.append((_stamp_number(crop_image, num), num))
                grid_labels.append((f"Gebäude-Crop ({crop_info['crop_w']}x{crop_info['crop_h']}m, 1:1)", num))
                num += 1

            # Ein Grid-Bild
            grid_image = compose_grid(grid_panels)

            if shared.VERBOSE:
                print(f"  [VERBOSE] Grid: {len(grid_panels)} Kacheln, {grid_image.size[0]}x{grid_image.size[1]}px")

            # Vision-Analyse — EIN Bild
            result, used_model = analyze_image_vision(grid_image, config, osm_context=osm_context,
                                                      calibration_info=calibration_info,
                                                      crop_info=crop_info,
                                                      extra_image_labels=grid_labels if grid_labels else None)
            if result is None:
                print(f"  ✘ Vision-Analyse fehlgeschlagen")
                fehler += 1
                continue

            # Roof Slope Correction
            result = apply_roof_slope_correction(result, config)

            if shared.VERBOSE:
                print(f"  [VERBOSE] Vision-Ergebnis: {json.dumps(result, ensure_ascii=False, indent=2)}")
                if used_model:
                    print(f"  [VERBOSE] Verwendetes Modell: {used_model}")

            # Datenblatt speichern (immer bei interactive, sonst nach Config)
            datasheet_path = None
            if interactive or imagery_cfg.get("savepic", False):
                save_datasheet(grid_image, row_plz, street, housenumber, osm_context, result, config,
                               grid_labels=grid_labels if grid_labels else None,
                               calibration_info=calibration_info)
                safe_street = street.replace(" ", "_").replace("/", "_")
                safe_hn = housenumber.replace("/", "_")
                datasheet_path = Path("output") / f"{row_plz}_{safe_street}_{safe_hn}.jpg"

            # Interactive: Datenblatt anzeigen, continue/reference
            # Für Referenz: Crop bevorzugt, sonst clean_image
            ref_image = crop_image if crop_image else clean_image
            if interactive:
                if datasheet_path and datasheet_path.exists():
                    action = interactive_review(ref_image, str(datasheet_path),
                                                plz=row_plz, street=street, housenumber=housenumber)
                else:
                    grid_image.show()
                    action = interactive_review(ref_image, None,
                                                plz=row_plz, street=street, housenumber=housenumber)

                if action == "reference":
                    print(f"  📌 Als Referenz gesichert (nicht in DB)")
                    # Referenzbilder neu laden und Schleife von vorne
                    reference_images = load_reference_images()
                    print(f"  🔄 {len(reference_images)} Referenzbild(er) geladen — starte von vorne.")
                    return run_vision_pipeline(engine, args, config)

            # DB-Writeback
            write_vision_result(engine, address_id, row_plz, row_country, result, config,
                                store_blob=store_blob, image=grid_image)
            if shared.VERBOSE:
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
            SELECT COUNT(*) FROM {shared.table_name()}
            WHERE status IN (0, 1) AND {filter_clause}
        """), filter_params).scalar()

    skip_info = f", {skipped} übersprungen" if skipped else ""
    print(f"\n{fertig} fertig, {fehler} Fehler{skip_info}. Verbleibend: {remaining} offen.")


# ─── main() ──────────────────────────────────────────────────────────


def main():
    args = parse_args()
    shared.VERBOSE = args.verbose

    db_cfg = shared.load_env()
    if shared.VERBOSE:
        print(f"[VERBOSE] DB: {db_cfg['user']}@{db_cfg['host']}:{db_cfg['port']}/{db_cfg['database']}")

    engine = shared.get_engine(db_cfg)

    db_healthcheck(engine)

    metadata = MetaData()
    build_table(metadata)
    ensure_schema(engine, metadata)

    # Config laden und Auto-Migration
    config = shared.load_config()
    if shared.VERBOSE:
        print(f"[VERBOSE] Config: {shared.CONFIG_FILE}")
        print(f"[VERBOSE] Limit: {config.get('limit', 5)}")
        print(f"[VERBOSE] OSM extra_tags: {config.get('osm', {}).get('extra_tags', '-')}")
        print(f"[VERBOSE] OSM include_in_vision: {config.get('osm', {}).get('include_in_vision', False)}")
        print(f"[VERBOSE] Vision model: {config['vision']['model']}")
        print(f"[VERBOSE] Vision fallback: {config['vision'].get('fallback_models', [])}")
        print(f"[VERBOSE] Vision questions: {', '.join(config['vision']['questions'].keys())}")
        print(f"[VERBOSE] include_certainty: {config['vision'].get('include_certainty', False)}")
        print(f"[VERBOSE] store_image_blob: {config['vision'].get('store_image_blob', False)}")
        print(f"[VERBOSE] Imagery: zoom={config['imagery']['zoom']}, edge={config['imagery'].get('edge', 120)}m, size={config['imagery']['image_size']}px")
        print(f"[VERBOSE] Map-Sources: {shared.MAP_SOURCES_FILE}")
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

        if shared.VERBOSE:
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
                if shared.VERBOSE:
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
