"""PV D-A-CH WebUI – Flask backend."""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / "functions"))

import csv
import io
import json
import os
import gc
import threading
import uuid
from datetime import datetime

from flask import Flask, Response, jsonify, redirect, render_template, request, send_file
from PIL import Image
from sqlalchemy import MetaData, text

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

import shared
from db import (
    _quote_ident,
    build_table,
    db_healthcheck,
    ensure_runtime_columns,
    ensure_osm_columns,
    ensure_schema,
    ensure_vision_columns,
    get_column_names,
    write_vision_result,
)

# ─── App setup ────────────────────────────────────────────────────────

app = Flask(__name__)

db_cfg = shared.load_env()
engine = shared.get_engine(db_cfg)
db_healthcheck(engine)

config = shared.load_config()

metadata = MetaData()
build_table(metadata)
ensure_schema(engine, metadata)
ensure_runtime_columns(engine)
ensure_osm_columns(engine, config)
ensure_vision_columns(engine, config)

# Build model registry from env keys + ollama + kilocode
MODEL_REGISTRY = shared.build_model_registry()
print(f"✔️  Providers: {', '.join(f'{p}({len(ms)})' for p, ms in MODEL_REGISTRY.items())}")

VISION_QUESTIONS_FILE = "vision_questions.toml"

# Active generate jobs
jobs = {}


def _get_model_registry():
    """Return a fresh HTTP registry, otherwise reuse the cached startup registry."""
    if shared.use_openai_compatible_api():
        return shared.build_model_registry()
    return MODEL_REGISTRY


def _coerce_review_value(current_value, raw_value):
    """Convert edited review values back to a DB-friendly type."""
    if raw_value is None:
        return None

    if isinstance(current_value, bool):
        if isinstance(raw_value, bool):
            return raw_value
        return str(raw_value).strip().lower() in ("true", "1", "yes", "ja", "on")

    if isinstance(current_value, int) and not isinstance(current_value, bool):
        return int(raw_value)

    if isinstance(current_value, float):
        return float(raw_value)

    return raw_value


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
    # Map sources for dropdown
    sources_data = shared.load_map_sources()
    map_sources = []
    if "default" in sources_data:
        map_sources.append({"key": "default", "name": sources_data["default"].get("name", "Default"), "selected": False})
    for key, src in sources_data.get("land", {}).items():
        map_sources.append({"key": f"land.{key}", "name": src.get("name", key), "selected": False})
    for key, src in sources_data.get("plz", {}).items():
        map_sources.append({"key": f"plz.{key}", "name": src.get("name", key), "selected": False})

    imagery_cfg = config.get("imagery", {})
    return render_template("generate.html", active="generate",
                           has_data=_has_data(),
                           config=config,
                           limit=config.get("limit", 5),
                           map_sources=map_sources,
                           imagery=imagery_cfg,
                           store_blob=config["vision"].get("store_image_blob", False))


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
            "SELECT id, plz, street, housenumber, city, "
            "CASE WHEN sat_image_blob IS NOT NULL AND OCTET_LENGTH(sat_image_blob) > 0 THEN TRUE ELSE FALSE END as has_blob "
            "FROM pv_dach WHERE is_reference IS TRUE ORDER BY plz, street"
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

    # Model chain: default + fallbacks
    current_model = vision_cfg.get("model", "anthropic/claude-haiku-4-5")
    fallback_models = vision_cfg.get("fallback_models", [])
    model_chain = [current_model] + fallback_models
    model_registry = _get_model_registry()

    return render_template("vision.html", active="vision",
                           questions=questions,
                           references=references,
                           cal_exists=cal_exists,
                           model_registry=model_registry,
                           model_chain=model_chain,
                           params={
                               "max_retries": vision_cfg.get("max_retries", 3),
                               "request_timeout": vision_cfg.get("request_timeout", 30),
                               "batch_size": vision_cfg.get("batch_size", 10),
                           },
                           imagery=imagery_cfg)


# ─── API: Addresses ──────────────────────────────────────────────────


@app.route("/api/addresses")
def api_addresses():
    where, bind = _build_where(request.args)
    plz_sort = shared.numeric_prefix_sort_expr("plz")
    house_sort = shared.numeric_prefix_sort_expr("housenumber")
    with engine.connect() as conn:
        result = conn.execute(
            text(
                f"SELECT * FROM pv_dach WHERE {where} "
                f"ORDER BY {plz_sort}, plz, street, {house_sort}, housenumber LIMIT 5000"
            ),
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


# ─── API: Models ─────────────────────────────────────────────────────


@app.route("/api/models")
def api_models():
    """Return model registry grouped by provider."""
    return jsonify(_get_model_registry())


@app.route("/api/models/refresh", methods=["POST"])
def api_models_refresh():
    """Re-scan env and rebuild model registry."""
    global MODEL_REGISTRY
    MODEL_REGISTRY = shared.build_model_registry()
    return jsonify({"status": "ok", "providers": {p: len(ms) for p, ms in MODEL_REGISTRY.items()}})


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
        valid_cols = get_column_names(conn)
        quoted_cols = {name: _quote_ident(conn, name) for name in valid_cols}

    set_parts = []
    params = {"_id": addr_id}
    for k, v in fields.items():
        if k not in valid_cols or k in ("id",):
            continue
        safe_key = k.replace("-", "_")  # sanitize
        set_parts.append(f"{quoted_cols[k]} = :f_{safe_key}")
        # Type coercion
        if v == "" or v is None:
            params[f"f_{safe_key}"] = None
        elif v in ("true", "True", "1") and k in ("is_reference", "trusted", "pv_present"):
            params[f"f_{safe_key}"] = True
        elif v in ("false", "False", "0") and k in ("is_reference", "trusted", "pv_present"):
            params[f"f_{safe_key}"] = False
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
            ensure_osm_columns(engine, config)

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


# ─── API: Save Defaults ────────────────────────────────────────────


@app.route("/api/save_defaults", methods=["POST"])
def api_save_defaults():
    """Save current UI settings as defaults into PV_D-A-CH.toml."""
    data = request.json or {}
    toml_path = Path(shared.CONFIG_FILE)
    changes = []  # Track what was changed for debug

    # Read current TOML as text to preserve comments and structure
    toml_text = toml_path.read_text(encoding="utf-8")

    # Also load parsed config for reference
    cfg = shared.load_config()

    def _set(key, value, section=None):
        """Update or insert key = value in TOML text."""
        nonlocal toml_text
        import re
        if isinstance(value, bool):
            val_str = "true" if value else "false"
        elif isinstance(value, (int, float)):
            val_str = str(value)
        elif isinstance(value, str):
            val_str = f'"{value}"'
        else:
            changes.append(f"  SKIP {key} (type={type(value).__name__})")
            return
        pattern = re.compile(rf'^(\s*{re.escape(key)}\s*=\s*).*$', re.MULTILINE)
        if pattern.search(toml_text):
            toml_text = pattern.sub(rf'\g<1>{val_str}', toml_text)
            changes.append(f"  {key} = {val_str}")
        else:
            line = f"{key} = {val_str}\n"
            if section:
                section_pattern = re.compile(
                    rf'(^\[{re.escape(section)}\]\n)(.*?)(?=^\[|\Z)',
                    re.MULTILINE | re.DOTALL,
                )
                match = section_pattern.search(toml_text)
                if match:
                    body = match.group(2)
                    if body and not body.endswith("\n"):
                        body += "\n"
                    new_body = body + line
                    toml_text = (
                        toml_text[:match.start()]
                        + match.group(1)
                        + new_body
                        + toml_text[match.end():]
                    )
                    changes.append(f"  ADD [{section}] {key} = {val_str}")
                    return
            toml_text += ("\n" if not toml_text.endswith("\n") else "") + line
            changes.append(f"  ADD {key} = {val_str}")

    def _set_list(key, values, section=None):
        """Update or insert a TOML string list while preserving item order."""
        nonlocal toml_text
        import re

        if not isinstance(values, list):
            changes.append(f"  SKIP {key} (type={type(values).__name__})")
            return

        val_str = "[" + ", ".join(json.dumps(str(v)) for v in values) + "]"
        pattern = re.compile(rf'^(\s*{re.escape(key)}\s*=\s*).*$', re.MULTILINE)
        if pattern.search(toml_text):
            toml_text = pattern.sub(rf'\g<1>{val_str}', toml_text)
            changes.append(f"  {key} = {val_str}")
            return

        line = f"{key} = {val_str}\n"
        if section:
            section_pattern = re.compile(
                rf'(^\[{re.escape(section)}\]\n)(.*?)(?=^\[|\Z)',
                re.MULTILINE | re.DOTALL,
            )
            match = section_pattern.search(toml_text)
            if match:
                body = match.group(2)
                if body and not body.endswith("\n"):
                    body += "\n"
                new_body = body + line
                toml_text = (
                    toml_text[:match.start()]
                    + match.group(1)
                    + new_body
                    + toml_text[match.end():]
                )
                changes.append(f"  ADD [{section}] {key} = {val_str}")
                return

        toml_text += ("\n" if not toml_text.endswith("\n") else "") + line
        changes.append(f"  ADD {key} = {val_str}")

    # Top-level
    if "limit" in data:
        _set("limit", int(data["limit"]))
    if "plz_sleep" in data:
        _set("plz_sleep", int(data["plz_sleep"]))
    for k in ("rescan", "auto", "do_imagery", "do_vision"):
        if k in data:
            _set(k, bool(data[k]))
    if "sleep" in data:
        _set("sleep", int(data["sleep"]))

    # [imagery]
    img = data.get("imagery", {})
    for k in ("overlay", "plain", "crop", "calibration", "savepic"):
        if k in img:
            _set(k, bool(img[k]), section="imagery")
    for k in ("overlay_crop", "plain_crop"):
        if k in img:
            _set(k, bool(img[k]), section="imagery")
    for k in ("zoom", "edge", "image_size"):
        if k in img:
            _set(k, int(img[k]), section="imagery")

    # [vision]
    vis = data.get("vision", {})
    if "model" in vis:
        _set("model", str(vis["model"]), section="vision")
    if "store_image_blob" in vis:
        _set("store_image_blob", bool(vis["store_image_blob"]), section="vision")
    for k in ("max_retries", "request_timeout", "batch_size"):
        if k in vis:
            _set(k, int(vis[k]), section="vision")

    if "fallback_models" in vis:
        _set_list("fallback_models", vis["fallback_models"], section="vision")

    toml_path.write_text(toml_text, encoding="utf-8")

    # Save vision questions if included (active/certainty state)
    questions = data.get("questions")
    if questions and isinstance(questions, list):
        _save_vision_questions(questions)
        changes.append(f"  questions: {len(questions)} Fragen gespeichert")

    # Reload config globally
    global config
    config = shared.load_config()

    print(f"[SAVE_DEFAULTS] Received: {json.dumps(data, default=str)}")
    print(f"[SAVE_DEFAULTS] Changes:\n" + "\n".join(changes))

    return jsonify({"status": "ok", "file": str(toml_path), "changes": changes})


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
        "vision_started_at": None,
    }

    thread = threading.Thread(
        target=_run_pipeline, args=(job_id, ids, options), daemon=True
    )
    thread.start()

    return jsonify({"status": "started", "job_id": job_id})


def _log(job_id, msg):
    jobs[job_id]["log"] += msg + "\n"
    # Persist to file for debugging
    with open("/tmp/webui_pipeline.log", "a") as f:
        f.write(f"[{job_id}] {msg}\n")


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
                                "UPDATE pv_dach SET sat_image_blob = :blob, imagery_timestamp = CURRENT_TIMESTAMP "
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

                    import time as _time
                    _vision_t0 = _time.monotonic()
                    job["vision_started_at"] = int(_time.time() * 1000)
                    result, used_model = analyze_image_vision(
                        grid_img, run_config,
                        calibration_info=cal_info if do_imagery and cal_img else None,
                        crop_info=crop_info if do_imagery and crop_raw else None,
                    )
                    vision_elapsed_ms = int((_time.monotonic() - _vision_t0) * 1000)
                    job["vision_started_at"] = None

                    if not result:
                        _log(job_id, "  Vision leer")
                        job["processed"] = i + 1
                        continue

                    result = apply_roof_slope_correction(result, run_config)
                    _log(job_id, "  OK")

                    # Render results + legend onto image
                    display_img = rafael.render_results(
                        grid_img,
                        result,
                        metadata={
                            "timestamp": datetime.now().strftime("%d.%m.%Y %H:%M:%S"),
                            "model": used_model or run_config["vision"]["model"],
                            "map_source_name": source_cfg.get("name", ""),
                            "map_source_url": source_cfg.get("url", ""),
                        },
                    )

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
                            "vision_elapsed_ms": vision_elapsed_ms,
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
                import traceback
                _log(job_id, f"  FEHLER: {e}\n{traceback.format_exc()}")

            job["processed"] = i + 1
            gc.collect()

            if sleep_sec > 0 and i < len(ids) - 1:
                _log(job_id, f"  Sleep {sleep_sec}s...")
                time.sleep(sleep_sec)

    except Exception as e:
        _log(job_id, f"\nPIPELINE FEHLER: {e}")

    job["status"] = "done"
    _log(job_id, f"\nFertig: {job['processed']}/{job['total']}")


def _handle_review_response(job_id, resp, result, addr, run_config):
    """Process review response: save to DB, handle flags, hot-reload refs."""
    _log(job_id, f"  Review response: action={resp.get('action') if resp else 'None'}")
    if resp and resp.get("action") == "accept":
        edited = resp.get("fields", {})
        for k, v in edited.items():
            if k in result:
                try:
                    result[k] = _coerce_review_value(result[k], v)
                except (ValueError, TypeError):
                    result[k] = v

        plz = addr.get("plz")
        country = addr.get("country", "DE")
        _log(job_id, f"  write_vision_result: aid={addr.get('address_id')}, plz={plz}, country={country}")
        try:
            write_vision_result(engine, addr["address_id"], plz, country, result, run_config,
                                store_blob=False, image=None)
            _log(job_id, "  -> Status auf 2 gesetzt")
        except Exception as e:
            import traceback

            lengths = {
                key: len(val)
                for key, val in result.items()
                if isinstance(val, str)
            }
            _log(job_id, f"  FEHLER bei write_vision_result: {type(e).__name__}: {e}")
            if lengths:
                _log(job_id, f"  String-Längen: {json.dumps(lengths, ensure_ascii=False, sort_keys=True)}")
            _log(job_id, traceback.format_exc())

        flags = {}
        if resp.get("is_reference"):
            flags["is_reference"] = True
        if resp.get("trusted"):
            flags["trusted"] = True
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
                    text("SELECT * FROM pv_dach WHERE is_reference IS TRUE AND status = 2")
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
        "vision_started_at": job.get("vision_started_at"),
    })


@app.route("/api/generate/fulllog/<job_id>")
def api_generate_fulllog(job_id):
    """Debug: full job log without cursor."""
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "job not found"}), 404
    return Response(job["log"], mimetype="text/plain")


@app.route("/api/generate/jobs")
def api_generate_jobs():
    """Debug: list all jobs."""
    return jsonify({jid: {"status": j["status"], "processed": j["processed"], "total": j["total"]} for jid, j in jobs.items()})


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
    configured_port = config.get("webui", {}).get("port", 5000)
    env = shared.get_merged_env()
    port = int((env.get("PV_DACH_PORT") or configured_port))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
