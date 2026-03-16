"""PV D-A-CH WebUI – Flask backend."""

import csv
import io
import json
import threading
import uuid
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, jsonify, redirect, render_template, request, send_file
from PIL import Image
from sqlalchemy import text

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

import shared
from db import build_table, db_healthcheck, ensure_schema, write_vision_result

# ─── App setup ────────────────────────────────────────────────────────

app = Flask(__name__)

db_cfg = shared.load_env()
engine = shared.get_engine(db_cfg)
db_healthcheck(engine)

config = shared.load_config()

VISION_QUESTIONS_FILE = "vision_questions.toml"

# Active generate jobs
jobs = {}


# ─── DB helpers ───────────────────────────────────────────────────────


def _ensure_webui_columns():
    """Add is_reference and trusted columns if missing."""
    with engine.begin() as conn:
        cols = {r[0] for r in conn.execute(text("SHOW COLUMNS FROM pv_dach")).fetchall()}
        if "is_reference" not in cols:
            conn.execute(text("ALTER TABLE pv_dach ADD COLUMN is_reference TINYINT(1) DEFAULT 0"))
            print("Migration: Spalte 'is_reference' hinzugefügt")
        if "trusted" not in cols:
            conn.execute(text("ALTER TABLE pv_dach ADD COLUMN trusted TINYINT(1) DEFAULT 0"))
            print("Migration: Spalte 'trusted' hinzugefügt")


_ensure_webui_columns()


def _build_where(params):
    """Build WHERE clause from request params."""
    clauses = []
    bind = {}

    country = params.get("country", "")
    plz = params.get("plz", "")
    street = params.get("street", "")
    hn = params.get("housenumbers", "")

    if country:
        clauses.append("country = :country")
        bind["country"] = country
    if plz:
        from cli import parse_plz_filter
        c, p = parse_plz_filter(plz)
        clauses.append(c)
        bind.update(p)
    if street:
        from cli import parse_street_filter
        c, p = parse_street_filter(street)
        clauses.append(c)
        bind.update(p)
    if hn:
        from cli import parse_housenumbers_filter
        c, p = parse_housenumbers_filter(hn)
        clauses.append(c)
        bind.update(p)

    where = " AND ".join(clauses) if clauses else "1=1"
    return where, bind


def _row_to_dict(row, keys):
    """Convert a SQLAlchemy row to dict, skipping binary columns."""
    d = {}
    for i, k in enumerate(keys):
        v = row[i]
        if k == "sat_image_blob":
            d["has_blob"] = v is not None and len(v) > 0 if v else False
            continue
        if hasattr(v, "isoformat"):
            v = v.isoformat()
        elif isinstance(v, bytes):
            continue
        d[k] = v
    return d


def _has_data():
    """Check if any data exists in pv_dach."""
    with engine.connect() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM pv_dach")).scalar()
    return count > 0


# ─── Vision Questions TOML ───────────────────────────────────────────


def _load_vision_questions():
    """Load vision questions from separate TOML or fallback to main config."""
    p = Path(VISION_QUESTIONS_FILE)
    if p.exists():
        with open(p, "rb") as f:
            data = tomllib.load(f)
        questions = []
        for key, spec in data.get("questions", {}).items():
            questions.append({
                "key": key,
                "name": spec.get("name", key),
                "type": spec.get("type", "string"),
                "question": spec.get("question", ""),
                "active": spec.get("active", True),
                "certainty": spec.get("certainty", True),
            })
        return questions

    # Fallback: read from main config
    questions = []
    for key, spec in config.get("vision", {}).get("questions", {}).items():
        questions.append({
            "key": key,
            "name": key,
            "type": spec.get("type", "string"),
            "question": spec.get("question", ""),
            "active": True,
            "certainty": config.get("vision", {}).get("include_certainty", True),
        })
    return questions


def _save_vision_questions(questions):
    """Save vision questions to separate TOML."""
    lines = ["# Vision Questions – managed by WebUI\n"]
    for q in questions:
        key = q["key"].strip().replace(" ", "_").lower()
        lines.append(f'[questions.{key}]')
        lines.append(f'name = "{q.get("name", key)}"')
        lines.append(f'type = "{q["type"]}"')
        lines.append(f'active = {"true" if q.get("active", True) else "false"}')
        lines.append(f'certainty = {"true" if q.get("certainty", True) else "false"}')
        # Escape question text for TOML
        qtext = q["question"].replace('\\', '\\\\').replace('"', '\\"')
        lines.append(f'question = "{qtext}"')
        lines.append("")
    Path(VISION_QUESTIONS_FILE).write_text("\n".join(lines), encoding="utf-8")


# ─── Pages ────────────────────────────────────────────────────────────


@app.route("/")
def index():
    return redirect("/osm")


@app.route("/osm")
def page_osm():
    extra_raw = config.get("osm", {}).get("extra_tags", "")
    include_in_vision = config.get("osm", {}).get("include_in_vision", False)
    tags = []
    for t in [x.strip() for x in extra_raw.split(",") if x.strip()]:
        tags.append({"tag": t, "active": True, "in_vision": include_in_vision})
    plz_sleep = config.get("plz_sleep", 0)
    return render_template("osm.html", active="osm", extra_tags=tags, plz_sleep=plz_sleep)


@app.route("/generate")
def page_generate():
    models = [config["vision"].get("model", "anthropic/claude-haiku-4-5")]
    for m in ["anthropic/claude-opus-4-6", "anthropic/claude-sonnet-4-6",
              "anthropic/claude-haiku-4-5", "openai/gpt-4o", "openai/gpt-4o-mini"]:
        if m not in models:
            models.append(m)

    # Map sources for dropdown
    sources_data = shared.load_map_sources()
    map_sources = []
    if "default" in sources_data:
        map_sources.append({"key": "default", "name": sources_data["default"].get("name", "Default"), "selected": False})
    for key, src in sources_data.get("land", {}).items():
        map_sources.append({"key": f"land.{key}", "name": src.get("name", key), "selected": False})
    for key, src in sources_data.get("plz", {}).items():
        map_sources.append({"key": f"plz.{key}", "name": src.get("name", key), "selected": False})

    return render_template("generate.html", active="generate",
                           has_data=_has_data(),
                           models=models,
                           current_model=config["vision"].get("model"),
                           limit=config.get("limit", 5),
                           map_sources=map_sources)


@app.route("/api/map_sources")
def api_map_sources():
    """Return matching map sources for country + PLZ, best match first.
    Matching works both ways: input PLZ matches map wildcards AND map PLZs match input wildcards."""
    country = request.args.get("country", "DE")
    plz = request.args.get("plz", "").split(",")[0].strip()
    sources_data = shared.load_map_sources()

    matches = []
    seen_keys = set()

    plz_sources = sources_data.get("plz", {})
    input_prefix = plz.replace("*", "") if plz else ""

    if plz:
        hits = []  # (priority, key, src) — lower priority = better match
        for key, src in plz_sources.items():
            map_prefix = key.replace("*", "")

            # Exact match
            if key == plz:
                hits.append((0, key, src))
            # Input PLZ starts with map prefix (e.g. input "83367" matches map "83*")
            elif "*" in key and input_prefix.startswith(map_prefix):
                hits.append((1, key, src))
            # Map prefix starts with input prefix (e.g. input "83*" matches map "83*")
            elif input_prefix and map_prefix.startswith(input_prefix):
                hits.append((2, key, src))
            # Input prefix starts with map prefix (e.g. input "833*" matches map "83*")
            elif input_prefix and input_prefix.startswith(map_prefix):
                hits.append((1, key, src))

        hits.sort(key=lambda x: (x[0], -len(x[1].replace("*", ""))))
        for _, key, src in hits:
            if key not in seen_keys:
                matches.append({"key": f"plz.{key}", "name": src.get("name", key), "resolution": src.get("resolution", "")})
                seen_keys.add(key)

    # Country match
    land_sources = sources_data.get("land", {})
    if country in land_sources:
        src = land_sources[country]
        matches.append({"key": f"land.{country}", "name": src.get("name", country), "resolution": src.get("resolution", "")})

    # Default always last
    if "default" in sources_data:
        src = sources_data["default"]
        matches.append({"key": "default", "name": src.get("name", "Default"), "resolution": src.get("resolution", "")})

    return jsonify(matches)


@app.route("/view")
def page_view():
    return render_template("view.html", active="view")


@app.route("/vision")
def page_vision():
    questions = _load_vision_questions()

    # References
    references = []
    with engine.connect() as conn:
        result = conn.execute(text(
            "SELECT id, plz, street, housenumber, city, sat_image_blob IS NOT NULL AND LENGTH(sat_image_blob) > 0 as has_blob "
            "FROM pv_dach WHERE is_reference = 1 ORDER BY plz, street"
        ))
        for row in result.fetchall():
            references.append({
                "id": row[0], "plz": row[1], "street": row[2] or "",
                "housenumber": row[3] or "", "city": row[4] or "",
                "has_blob": bool(row[5]), "active": True,
            })

    # Calibration status (simplified check)
    cal_exists = Path("calibration.toml").exists()

    vision_cfg = config.get("vision", {})
    imagery_cfg = config.get("imagery", {})

    return render_template("vision.html", active="vision",
                           questions=questions,
                           references=references,
                           cal_exists=cal_exists,
                           params={
                               "max_retries": vision_cfg.get("max_retries", 3),
                               "request_timeout": vision_cfg.get("request_timeout", 30),
                               "batch_size": vision_cfg.get("batch_size", 10),
                           },
                           imagery={
                               "zoom": imagery_cfg.get("zoom", 19),
                               "edge": imagery_cfg.get("edge", 180),
                               "image_size": imagery_cfg.get("image_size", 768),
                           })


# ─── API: Addresses ──────────────────────────────────────────────────


@app.route("/api/addresses")
def api_addresses():
    where, bind = _build_where(request.args)
    with engine.connect() as conn:
        result = conn.execute(
            text(f"SELECT * FROM pv_dach WHERE {where} ORDER BY CAST(plz AS UNSIGNED), plz, street, CAST(housenumber AS UNSIGNED), housenumber LIMIT 5000"),
            bind,
        )
        keys = list(result.keys())
        rows = [_row_to_dict(r, keys) for r in result.fetchall()]
    return jsonify(rows)


@app.route("/api/address/<int:addr_id>")
def api_address_detail(addr_id):
    with engine.connect() as conn:
        result = conn.execute(text("SELECT * FROM pv_dach WHERE id = :id"), {"id": addr_id})
        keys = list(result.keys())
        row = result.fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404
    d = _row_to_dict(row, keys)
    d["fields"] = {k: v for k, v in d.items() if k not in ("id", "has_blob")}
    return jsonify(d)


@app.route("/api/image/<int:addr_id>")
def api_image(addr_id):
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT sat_image_blob FROM pv_dach WHERE id = :id"), {"id": addr_id}
        ).fetchone()
    if not row or not row[0]:
        return Response("No image", status=404)
    return send_file(io.BytesIO(row[0]), mimetype="image/jpeg")


# ─── API: Stats ──────────────────────────────────────────────────────


@app.route("/api/stats")
def api_stats():
    with engine.connect() as conn:
        total = conn.execute(text("SELECT COUNT(*) FROM pv_dach")).scalar()
        nodes = conn.execute(text("SELECT COUNT(*) FROM pv_dach WHERE status=0")).scalar()
        ways = conn.execute(text("SELECT COUNT(*) FROM pv_dach WHERE status=1")).scalar()
        done = conn.execute(text("SELECT COUNT(*) FROM pv_dach WHERE status=2")).scalar()
    return jsonify({"total": total, "nodes": nodes, "ways": ways, "done": done})


# ─── API: Export ─────────────────────────────────────────────────────


@app.route("/api/export")
def api_export():
    ids_str = request.args.get("ids", "")
    if ids_str:
        id_list = [int(x) for x in ids_str.split(",") if x.strip()]
        placeholders = ",".join(f":id_{i}" for i in range(len(id_list)))
        where = f"id IN ({placeholders})"
        bind = {f"id_{i}": v for i, v in enumerate(id_list)}
    else:
        where, bind = _build_where(request.args)

    exclude = set(config.get("export", {}).get("exclude_columns", ["id", "sat_image_blob"]))

    with engine.connect() as conn:
        result = conn.execute(text(f"SELECT * FROM pv_dach WHERE {where}"), bind)
        keys = list(result.keys())
        rows = result.fetchall()

    col_indices = [i for i, c in enumerate(keys) if c not in exclude]
    out_columns = [keys[i] for i in col_indices]

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(out_columns)
    for row in rows:
        writer.writerow([row[i] for i in col_indices])

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=export_{timestamp}.csv"},
    )


# ─── API: Address Editor (CRM) ───────────────────────────────────────


@app.route("/api/address/<int:addr_id>/edit", methods=["POST"])
def api_address_edit(addr_id):
    """Update any fields on a single address. CRM-style inline editor."""
    data = request.json
    fields = data.get("fields", {})
    if not fields:
        return jsonify({"error": "no fields"}), 400

    # Whitelist: only allow known column names (prevent SQL injection)
    with engine.connect() as conn:
        valid_cols = {r[0] for r in conn.execute(text("SHOW COLUMNS FROM pv_dach")).fetchall()}

    set_parts = []
    params = {"_id": addr_id}
    for k, v in fields.items():
        if k not in valid_cols or k in ("id",):
            continue
        safe_key = k.replace("-", "_")  # sanitize
        set_parts.append(f"`{k}` = :f_{safe_key}")
        # Type coercion
        if v == "" or v is None:
            params[f"f_{safe_key}"] = None
        elif v in ("true", "True", "1") and k in ("is_reference", "trusted", "pv_present"):
            params[f"f_{safe_key}"] = 1
        elif v in ("false", "False", "0") and k in ("is_reference", "trusted", "pv_present"):
            params[f"f_{safe_key}"] = 0
        else:
            params[f"f_{safe_key}"] = v

    if not set_parts:
        return jsonify({"error": "no valid fields"}), 400

    set_clause = ", ".join(set_parts)
    with engine.begin() as conn:
        conn.execute(text(f"UPDATE pv_dach SET {set_clause} WHERE id = :_id"), params)

    return jsonify({"status": "ok", "updated": list(fields.keys())})


# ─── API: OSM Import (streamed) ─────────────────────────────────────


@app.route("/api/osm/run", methods=["POST"])
def api_osm_run():
    data = request.json
    country = data.get("country", "DE")
    plz = data.get("plz", "")

    def stream():
        import sys
        from io import StringIO

        old_stdout = sys.stdout
        sys.stdout = buf = StringIO()

        try:
            from osm import osm_import
            from sqlalchemy import MetaData

            metadata = MetaData()
            build_table(metadata)
            ensure_schema(engine, metadata)

            for plz_single in [p.strip() for p in plz.split(",")]:
                yield f"Import PLZ {plz_single} ({country})...\n"
                try:
                    osm_import(engine, plz_single, country, config)
                    buf.seek(0)
                    output = buf.read()
                    if output:
                        yield output
                    buf.truncate(0)
                    buf.seek(0)
                except Exception as e:
                    yield f"Fehler bei {plz_single}: {e}\n"

            yield "\nImport abgeschlossen.\n"
        finally:
            sys.stdout = old_stdout

    return Response(stream(), mimetype="text/plain")


@app.route("/api/osm/tags", methods=["POST"])
def api_osm_add_tag():
    """Placeholder for adding OSM extra tags."""
    # TODO: write to config TOML
    return jsonify({"status": "ok"})


# ─── API: Vision Questions ───────────────────────────────────────────


@app.route("/api/vision/questions", methods=["POST"])
def api_save_questions():
    data = request.json
    questions = data.get("questions", [])
    _save_vision_questions(questions)
    return jsonify({"status": "ok", "count": len(questions)})


# ─── API: Generate Pipeline ─────────────────────────────────────────


@app.route("/api/generate/run", methods=["POST"])
def api_generate_run():
    data = request.json
    ids = data.get("ids", [])
    options = data.get("options", {})

    job_id = str(uuid.uuid4())[:8]
    jobs[job_id] = {
        "status": "running",
        "log": "",
        "log_cursor": 0,
        "processed": 0,
        "total": len(ids),
        "pending_review": None,
        "stop": False,
        "review_event": threading.Event(),
        "review_response": None,
    }

    thread = threading.Thread(
        target=_run_pipeline, args=(job_id, ids, options), daemon=True
    )
    thread.start()

    return jsonify({"status": "started", "job_id": job_id})


def _log(job_id, msg):
    jobs[job_id]["log"] += msg + "\n"


def _run_pipeline(job_id, ids, options):
    """Run pipeline in background thread.
    Pro Adresse: Klasse Rafael sammelt Bildelemente → Grid → Vision-Call → Review."""
    import time

    job = jobs[job_id]
    auto = options.get("auto", False)
    sleep_sec = options.get("sleep", 0)
    model = options.get("model")
    do_imagery = options.get("imagery", True)
    do_vision = options.get("vision", True)
    savepic = options.get("savepic", False)

    # Blob options
    blob_overlay = options.get("blob_overlay", True)
    blob_overlay_crop = options.get("blob_overlay_crop", False)
    blob_plain = options.get("blob_plain", True)
    blob_plain_crop = options.get("blob_plain_crop", False)

    run_config = shared.load_config()
    if model:
        run_config["vision"]["model"] = model

    try:
        if do_vision:
            shared.load_api_keys()

        _log(job_id, f"Pipeline: {len(ids)} Adressen")
        _log(job_id, f"Imagery: {do_imagery}, Vision: {do_vision}")
        if do_vision:
            _log(job_id, f"Modell: {run_config['vision']['model']}")
        _log(job_id, f"Auto: {auto}, Sleep: {sleep_sec}s")

        rescan = options.get("rescan", False)
        imagery_cfg = run_config["imagery"]

        # Load reference images
        ref_images = []
        if do_vision:
            from interactive import load_reference_images
            ref_images = load_reference_images()
            _log(job_id, f"Referenzen: {len(ref_images)}")

        for i, addr_id in enumerate(ids):
            if job["stop"]:
                _log(job_id, "[ABBRUCH]")
                break

            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT * FROM pv_dach WHERE id = :id"), {"id": addr_id}
                ).fetchone()
                keys = list(conn.execute(text("SELECT * FROM pv_dach LIMIT 0")).keys())

            if not row:
                _log(job_id, f"  ID {addr_id} nicht gefunden")
                job["processed"] = i + 1
                continue

            addr = _row_to_dict(row, keys)

            if not rescan and addr.get("status") == 2:
                _log(job_id, f"  Skip (status=2, kein Rescan)")
                job["processed"] = i + 1
                continue

            addr_label = f"{addr.get('plz','')} {addr.get('street','')} {addr.get('housenumber','')}"
            _log(job_id, f"\n[{i+1}/{len(ids)}] {addr_label}")

            try:
                lat, lon = float(addr["lat"]), float(addr["lon"])
                plz = addr["plz"]
                country = addr.get("country", "DE")
                source_cfg = shared.get_map_source(plz, country)

                from imagery import (Rafael, fetch_image_direct_clean, draw_overlay,
                                     crop_building_raw)
                from interactive import load_calibration_image

                rafael = Rafael(tile_size=imagery_cfg.get("image_size", 768))

                clean_img = None
                crop_raw = None

                # ── Imagery: Bilder sammeln ───────────────────────────
                if do_imagery:
                    _log(job_id, f"  Bild laden ({source_cfg['name']})...")
                    clean_img = fetch_image_direct_clean(lat, lon, source_cfg, imagery_cfg)

                    if clean_img is None:
                        _log(job_id, "  Kein Bild, skip")
                        job["processed"] = i + 1
                        continue

                    geometry_wkt = addr.get("geometry")
                    housenumber = addr.get("housenumber", "")
                    radius_m = imagery_cfg.get("edge", 120) / 2

                    # Overlay (full 768x768)
                    overlay_img = None
                    if geometry_wkt:
                        overlay_img = draw_overlay(clean_img, geometry_wkt, housenumber, lat, lon, radius_m)
                        if overlay_img:
                            num, q = rafael.add(overlay_img, f"Overlay {addr_label}")
                            _log(job_id, f"  {num}: Overlay ({'Q' if q else 'F'})")

                            # Overlay Crop
                            if blob_overlay_crop and geometry_wkt:
                                ov_crop, _ = crop_building_raw(overlay_img, geometry_wkt, lat, lon, imagery_cfg)
                                if ov_crop:
                                    num, q = rafael.add(ov_crop, f"Overlay Crop {addr_label}")
                                    _log(job_id, f"  {num}: Overlay Crop ({'Q' if q else 'F'})")

                    # Plain (full 768x768)
                    num, q = rafael.add(clean_img, f"Plain {addr_label}")
                    _log(job_id, f"  {num}: Plain ({'Q' if q else 'F'})")

                    # Plain Crop
                    if geometry_wkt:
                        crop_raw, crop_info = crop_building_raw(clean_img, geometry_wkt, lat, lon, imagery_cfg)
                        if crop_raw:
                            num, q = rafael.add(crop_raw, f"Plain Crop {addr_label}")
                            _log(job_id, f"  {num}: Plain Crop ({'Q' if q else 'F'})")

                    # Calibration (Sportplatz)
                    cal_img, cal_info = load_calibration_image(lat, lon, plz, source_cfg, imagery_cfg)
                    if cal_img:
                        cal_text = cal_info.get("text", "Calibration Sportplatz") if cal_info else "Calibration"
                        num, q = rafael.add(cal_img, cal_text)
                        _log(job_id, f"  {num}: Calibration ({'Q' if q else 'F'})")

                    # Referenzen
                    for ref_img, ref_text in ref_images:
                        num, q = rafael.add(ref_img, f"Referenz: {ref_text}")
                        _log(job_id, f"  {num}: Ref ({'Q' if q else 'F'})")

                    # ── Blob speichern ────────────────────────────────
                    blob_img = None
                    if blob_overlay and overlay_img:
                        blob_img = overlay_img
                        if blob_overlay_crop and geometry_wkt:
                            ov_crop, _ = crop_building_raw(overlay_img, geometry_wkt, lat, lon, imagery_cfg)
                            if ov_crop:
                                blob_img = ov_crop
                    elif blob_plain:
                        blob_img = clean_img
                        if blob_plain_crop and crop_raw:
                            blob_img = crop_raw

                    if blob_img is not None:
                        buf = io.BytesIO()
                        blob_img.save(buf, format="JPEG")
                        with engine.begin() as conn:
                            conn.execute(text(
                                "UPDATE pv_dach SET sat_image_blob = :blob, imagery_timestamp = NOW() "
                                "WHERE id = :id"
                            ), {"blob": buf.getvalue(), "id": addr_id})
                        _log(job_id, "  Blob gespeichert")

                # ── Vision-Call ────────────────────────────────────────
                if do_vision and len(rafael.panels) > 0:
                    from vision import analyze_image_vision, apply_roof_slope_correction

                    grid_img = rafael.compose()
                    if grid_img is None:
                        _log(job_id, "  Kein Grid, skip")
                        job["processed"] = i + 1
                        continue

                    _log(job_id, f"  Vision-Call ({run_config['vision']['model']})...")
                    _log(job_id, f"  Panels: {len(rafael.panels)} ({sum(1 for p in rafael.panels if p['is_quarter'])}Q + {sum(1 for p in rafael.panels if not p['is_quarter'])}F)")

                    result = analyze_image_vision(
                        grid_img, run_config,
                        calibration_info=cal_info if do_imagery and cal_img else None,
                        crop_info=crop_info if do_imagery and crop_raw else None,
                    )

                    if not result:
                        _log(job_id, "  Vision leer")
                        job["processed"] = i + 1
                        continue

                    result = apply_roof_slope_correction(result, run_config)
                    _log(job_id, "  OK")

                    # Render results + legend onto image
                    display_img = rafael.render_results(grid_img, result)

                    # Savepic
                    if savepic:
                        pic_dir = Path("output")
                        pic_dir.mkdir(parents=True, exist_ok=True)
                        fname = f"{plz}_{addr.get('street','')}_{housenumber}_{job_id}.jpg".replace(" ", "_")
                        display_img.save(pic_dir / fname, format="JPEG")
                        _log(job_id, f"  Gespeichert: {pic_dir / fname}")

                    # Review or auto-save
                    if auto:
                        write_vision_result(engine, addr["address_id"], plz, country, result, run_config,
                                            store_blob=False, image=None)
                        _log(job_id, "  -> DB (auto)")
                    else:
                        import base64
                        buf = io.BytesIO()
                        display_img.save(buf, format="JPEG")
                        img_b64 = base64.b64encode(buf.getvalue()).decode()

                        job["pending_review"] = {
                            "id": addr_id,
                            "job_id": job_id,
                            "plz": plz,
                            "street": addr.get("street"),
                            "housenumber": addr.get("housenumber"),
                            "address_id": addr.get("address_id"),
                            "country": country,
                            "image_url": f"data:image/jpeg;base64,{img_b64}",
                            "fields": result,
                        }
                        _log(job_id, "  Warte auf Review...")
                        job["review_event"].clear()
                        job["review_event"].wait()

                        resp = job["review_response"]
                        job["pending_review"] = None
                        job["review_response"] = None

                        _handle_review_response(job_id, resp, result, addr, run_config)

                    # Hot-reload refs
                    from interactive import load_reference_images
                    ref_images = load_reference_images()

            except Exception as e:
                _log(job_id, f"  FEHLER: {e}")

            job["processed"] = i + 1

            if sleep_sec > 0 and i < len(ids) - 1:
                _log(job_id, f"  Sleep {sleep_sec}s...")
                time.sleep(sleep_sec)

    except Exception as e:
        _log(job_id, f"\nPIPELINE FEHLER: {e}")

    job["status"] = "done"
    _log(job_id, f"\nFertig: {job['processed']}/{job['total']}")


def _handle_review_response(job_id, resp, result, addr, run_config):
    """Process review response: save to DB, handle flags, hot-reload refs."""
    if resp and resp.get("action") == "accept":
        edited = resp.get("fields", {})
        for k, v in edited.items():
            if k in result:
                try:
                    if isinstance(result[k], float): result[k] = float(v)
                    elif isinstance(result[k], int): result[k] = int(v)
                    elif isinstance(result[k], bool): result[k] = v.lower() in ("true", "1", "yes", "ja")
                    else: result[k] = v
                except (ValueError, TypeError):
                    result[k] = v

        plz = addr.get("plz")
        country = addr.get("country", "DE")
        write_vision_result(engine, addr["address_id"], plz, country, result, run_config,
                            store_blob=False, image=None)

        flags = {}
        if resp.get("is_reference"): flags["is_reference"] = 1
        if resp.get("trusted"): flags["trusted"] = 1
        if flags:
            set_parts = ", ".join(f"{k} = :{k}" for k in flags)
            flags["aid"] = addr["address_id"]
            flags["plz"] = plz
            flags["country"] = country
            with engine.begin() as conn:
                conn.execute(text(
                    f"UPDATE pv_dach SET {set_parts} WHERE address_id = :aid AND plz = :plz AND country = :country"
                ), flags)

        if resp.get("is_reference"):
            with engine.connect() as conn:
                ref_result = conn.execute(
                    text("SELECT * FROM pv_dach WHERE is_reference = 1 AND status = 2")
                )
                ref_keys = list(ref_result.keys())
                _log(job_id, f"  Refs aktualisiert: {len(ref_result.fetchall())}")

        _log(job_id, "  -> DB (reviewed)")
    else:
        _log(job_id, "  -> Skip")


@app.route("/api/generate/status/<job_id>")
def api_generate_status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "job not found"}), 404

    # Send only new log lines since last poll
    full_log = job["log"]
    cursor = job["log_cursor"]
    new_log = full_log[cursor:]
    job["log_cursor"] = len(full_log)

    return jsonify({
        "status": job["status"],
        "new_log": new_log,
        "processed": job["processed"],
        "total": job["total"],
        "pending_review": job["pending_review"],
    })


@app.route("/api/generate/review", methods=["POST"])
def api_generate_review():
    data = request.json
    job_id = data.get("job_id")
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "job not found"}), 404

    job["review_response"] = data
    job["review_event"].set()

    return jsonify({"status": "ok", "job_id": job_id, "total": job["total"]})


@app.route("/api/generate/stop", methods=["POST"])
def api_generate_stop():
    for job in jobs.values():
        if job["status"] == "running":
            job["stop"] = True
    return jsonify({"status": "stopped"})


# ─── Main ────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True, threaded=True)
