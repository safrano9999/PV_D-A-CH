"""PV D-A-CH WebUI – FastAPI backend."""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / "functions"))

import asyncio
import csv
import io
import json
import threading
import uuid
from datetime import datetime

import uvicorn
from fastapi import FastAPI, Request, Query
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader
from PIL import Image  # noqa: F401
from sqlalchemy import MetaData, text

import core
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

app = FastAPI()

BASE_DIR = Path(__file__).resolve().parent
_jinja = Environment(loader=FileSystemLoader(str(BASE_DIR / "templates")))

_static_dir = BASE_DIR / "static"
if _static_dir.is_dir():
    app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")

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

# Build model registry from the configured OpenAI-compatible proxy.
MODEL_REGISTRY = shared.build_model_registry()
print(f"Providers: {', '.join(f'{p}({len(ms)})' for p, ms in MODEL_REGISTRY.items())}")

# Active generate jobs
jobs = {}


def _get_model_registry():
    """Return a fresh HTTP registry, otherwise reuse the cached startup registry."""
    if shared.use_openai_compatible_api():
        return shared.build_model_registry()
    return MODEL_REGISTRY


# ─── Pages ────────────────────────────────────────────────────────────


@app.get("/")
def index():
    return RedirectResponse("/osm")


@app.get("/osm", response_class=HTMLResponse)
def page_osm():
    extra_raw = config.get("osm", {}).get("extra_tags", "")
    include_in_vision = config.get("osm", {}).get("include_in_vision", False)
    tags = []
    for t in [x.strip() for x in extra_raw.split(",") if x.strip()]:
        tags.append({"tag": t, "active": True, "in_vision": include_in_vision})
    plz_sleep = config.get("plz_sleep", 0)
    tmpl = _jinja.get_template("osm.html")
    return tmpl.render(active="osm", extra_tags=tags, plz_sleep=plz_sleep)


@app.get("/generate", response_class=HTMLResponse)
def page_generate():
    sources_data = shared.load_map_sources()
    map_sources = []
    if "default" in sources_data:
        map_sources.append({"key": "default", "name": sources_data["default"].get("name", "Default"), "selected": False})
    for key, src in sources_data.get("land", {}).items():
        map_sources.append({"key": f"land.{key}", "name": src.get("name", key), "selected": False})
    for key, src in sources_data.get("plz", {}).items():
        map_sources.append({"key": f"plz.{key}", "name": src.get("name", key), "selected": False})

    imagery_cfg = config.get("imagery", {})
    tmpl = _jinja.get_template("generate.html")
    return tmpl.render(
        active="generate",
        has_data=core.has_data(engine),
        config=config,
        limit=config.get("limit", 5),
        map_sources=map_sources,
        imagery=imagery_cfg,
        store_blob=config["vision"].get("store_image_blob", False),
    )


@app.get("/api/map_sources")
def api_map_sources(country: str = "DE", plz: str = ""):
    """Return matching map sources for country + PLZ, best match first."""
    plz = plz.split(",")[0].strip()
    sources_data = shared.load_map_sources()

    matches = []
    seen_keys = set()

    plz_sources = sources_data.get("plz", {})
    input_prefix = plz.replace("*", "") if plz else ""

    if plz:
        hits = []
        for key, src in plz_sources.items():
            map_prefix = key.replace("*", "")

            if key == plz:
                hits.append((0, key, src))
            elif "*" in key and input_prefix.startswith(map_prefix):
                hits.append((1, key, src))
            elif input_prefix and map_prefix.startswith(input_prefix):
                hits.append((2, key, src))
            elif input_prefix and input_prefix.startswith(map_prefix):
                hits.append((1, key, src))

        hits.sort(key=lambda x: (x[0], -len(x[1].replace("*", ""))))
        for _, key, src in hits:
            if key not in seen_keys:
                matches.append({"key": f"plz.{key}", "name": src.get("name", key), "resolution": src.get("resolution", "")})
                seen_keys.add(key)

    land_sources = sources_data.get("land", {})
    if country in land_sources:
        src = land_sources[country]
        matches.append({"key": f"land.{country}", "name": src.get("name", country), "resolution": src.get("resolution", "")})

    if "default" in sources_data:
        src = sources_data["default"]
        matches.append({"key": "default", "name": src.get("name", "Default"), "resolution": src.get("resolution", "")})

    return matches


@app.get("/view", response_class=HTMLResponse)
def page_view():
    tmpl = _jinja.get_template("view.html")
    return tmpl.render(active="view")


@app.get("/vision", response_class=HTMLResponse)
def page_vision():
    questions = core.load_vision_questions(config)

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

    cal_exists = Path("calibration.toml").exists()

    vision_cfg = config.get("vision", {})
    imagery_cfg = config.get("imagery", {})

    current_model = vision_cfg.get("model", "anthropic/claude-haiku-4-5")
    fallback_models = vision_cfg.get("fallback_models", [])
    model_chain = [current_model] + fallback_models
    model_registry = _get_model_registry()

    tmpl = _jinja.get_template("vision.html")
    return tmpl.render(
        active="vision",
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
        imagery=imagery_cfg,
    )


# ─── API: Addresses ──────────────────────────────────────────────────


@app.get("/api/addresses")
def api_addresses(request: Request):
    where, bind = core.build_where(request.query_params)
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
        rows = [core.row_to_dict(r, keys) for r in result.fetchall()]
    return rows


@app.get("/api/address/{addr_id}")
def api_address_detail(addr_id: int):
    with engine.connect() as conn:
        result = conn.execute(text("SELECT * FROM pv_dach WHERE id = :id"), {"id": addr_id})
        keys = list(result.keys())
        row = result.fetchone()
    if not row:
        return JSONResponse({"error": "not found"}, status_code=404)
    d = core.row_to_dict(row, keys)
    d["fields"] = {k: v for k, v in d.items() if k not in ("id", "has_blob")}
    return d


@app.get("/api/image/{addr_id}")
def api_image(addr_id: int):
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT sat_image_blob FROM pv_dach WHERE id = :id"), {"id": addr_id}
        ).fetchone()
    if not row or not row[0]:
        return Response("No image", status_code=404)
    return Response(content=row[0], media_type="image/jpeg")


# ─── API: Stats ──────────────────────────────────────────────────────


@app.get("/api/stats")
def api_stats():
    with engine.connect() as conn:
        total = conn.execute(text("SELECT COUNT(*) FROM pv_dach")).scalar()
        nodes = conn.execute(text("SELECT COUNT(*) FROM pv_dach WHERE status=0")).scalar()
        ways = conn.execute(text("SELECT COUNT(*) FROM pv_dach WHERE status=1")).scalar()
        done = conn.execute(text("SELECT COUNT(*) FROM pv_dach WHERE status=2")).scalar()
    return {"total": total, "nodes": nodes, "ways": ways, "done": done}


# ─── API: Models ─────────────────────────────────────────────────────


@app.get("/api/models")
def api_models():
    return _get_model_registry()


@app.post("/api/models/refresh")
def api_models_refresh():
    global MODEL_REGISTRY
    MODEL_REGISTRY = shared.build_model_registry()
    return {"status": "ok", "providers": {p: len(ms) for p, ms in MODEL_REGISTRY.items()}}


# ─── API: Export ─────────────────────────────────────────────────────


@app.get("/api/export")
def api_export(request: Request, ids: str = ""):
    if ids:
        id_list = [int(x) for x in ids.split(",") if x.strip()]
        placeholders = ",".join(f":id_{i}" for i in range(len(id_list)))
        where = f"id IN ({placeholders})"
        bind = {f"id_{i}": v for i, v in enumerate(id_list)}
    else:
        where, bind = core.build_where(request.query_params)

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
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=export_{timestamp}.csv"},
    )


# ─── API: Address Editor (CRM) ───────────────────────────────────────


@app.post("/api/address/{addr_id}/edit")
async def api_address_edit(addr_id: int, request: Request):
    data = await request.json()
    fields = data.get("fields", {})
    if not fields:
        return JSONResponse({"error": "no fields"}, status_code=400)

    def _do_edit():
        with engine.connect() as conn:
            valid_cols = get_column_names(conn)
            quoted_cols = {name: _quote_ident(conn, name) for name in valid_cols}

        set_parts = []
        params = {"_id": addr_id}
        for k, v in fields.items():
            if k not in valid_cols or k in ("id",):
                continue
            safe_key = k.replace("-", "_")
            set_parts.append(f"{quoted_cols[k]} = :f_{safe_key}")
            if v == "" or v is None:
                params[f"f_{safe_key}"] = None
            elif v in ("true", "True", "1") and k in ("is_reference", "trusted", "pv_present"):
                params[f"f_{safe_key}"] = True
            elif v in ("false", "False", "0") and k in ("is_reference", "trusted", "pv_present"):
                params[f"f_{safe_key}"] = False
            else:
                params[f"f_{safe_key}"] = v

        if not set_parts:
            return None

        set_clause = ", ".join(set_parts)
        with engine.begin() as conn:
            conn.execute(text(f"UPDATE pv_dach SET {set_clause} WHERE id = :_id"), params)

        return True

    result = await asyncio.to_thread(_do_edit)
    if result is None:
        return JSONResponse({"error": "no valid fields"}, status_code=400)

    return {"status": "ok", "updated": list(fields.keys())}


# ─── API: OSM Import (streamed) ─────────────────────────────────────


@app.post("/api/osm/run")
async def api_osm_run(request: Request):
    data = await request.json()
    country = data.get("country", "DE")
    plz = data.get("plz", "")
    plz_items = [p.strip() for p in plz.split(",") if p.strip()]
    try:
        plz_sleep = max(0, int(data.get("plz_sleep") or 0))
    except (TypeError, ValueError):
        plz_sleep = 0

    def stream():
        import sys as _sys
        import time as _time
        from io import StringIO

        old_stdout = _sys.stdout
        _sys.stdout = buf = StringIO()

        try:
            from osm import osm_import
            from sqlalchemy import MetaData as _Meta

            meta = _Meta()
            build_table(meta)
            ensure_schema(engine, meta)
            ensure_osm_columns(engine, config)

            if not plz_items:
                yield "Fehler: keine PLZ angegeben\n"
                return

            for idx, plz_single in enumerate(plz_items):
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
                if plz_sleep and idx < len(plz_items) - 1:
                    yield f"Warte {plz_sleep}s...\n"
                    _time.sleep(plz_sleep)

            yield "\nImport abgeschlossen.\n"
        finally:
            _sys.stdout = old_stdout

    return StreamingResponse(stream(), media_type="text/plain")


@app.post("/api/osm/tags")
def api_osm_add_tag():
    return {"status": "ok"}


# ─── API: Vision Questions ───────────────────────────────────────────


@app.post("/api/vision/questions")
async def api_save_questions(request: Request):
    data = await request.json()
    questions = data.get("questions", [])
    core.save_vision_questions(questions)
    return {"status": "ok", "count": len(questions)}


# ─── API: Save Defaults ────────────────────────────────────────────


@app.post("/api/save_defaults")
async def api_save_defaults(request: Request):
    """Save current UI settings as defaults into PV_D-A-CH.toml."""
    data = await request.json()

    def _do_save():
        import re

        global config

        toml_path = Path(shared.CONFIG_FILE)
        changes = []

        toml_text = toml_path.read_text(encoding="utf-8")

        def _set(key, value, section=None):
            nonlocal toml_text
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
            nonlocal toml_text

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

        # Save vision questions if included
        questions = data.get("questions")
        if questions and isinstance(questions, list):
            core.save_vision_questions(questions)
            changes.append(f"  questions: {len(questions)} Fragen gespeichert")

        # Reload config globally
        config = shared.load_config()

        print(f"[SAVE_DEFAULTS] Received: {json.dumps(data, default=str)}")
        print(f"[SAVE_DEFAULTS] Changes:\n" + "\n".join(changes))

        return {"status": "ok", "file": str(toml_path), "changes": changes}

    return await asyncio.to_thread(_do_save)


# ─── API: Generate Pipeline ─────────────────────────────────────────


@app.post("/api/generate/run")
async def api_generate_run(request: Request):
    data = await request.json()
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
        target=core.run_pipeline,
        args=(jobs, job_id, ids, options, engine, shared.load_config),
        daemon=True,
    )
    thread.start()

    return {"status": "started", "job_id": job_id}


@app.get("/api/generate/status/{job_id}")
def api_generate_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        return JSONResponse({"error": "job not found"}, status_code=404)

    full_log = job["log"]
    cursor = job["log_cursor"]
    new_log = full_log[cursor:]
    job["log_cursor"] = len(full_log)

    return {
        "status": job["status"],
        "new_log": new_log,
        "processed": job["processed"],
        "total": job["total"],
        "pending_review": job["pending_review"],
        "vision_started_at": job.get("vision_started_at"),
    }


@app.get("/api/generate/fulllog/{job_id}")
def api_generate_fulllog(job_id: str):
    job = jobs.get(job_id)
    if not job:
        return JSONResponse({"error": "job not found"}, status_code=404)
    return Response(job["log"], media_type="text/plain")


@app.get("/api/generate/jobs")
def api_generate_jobs():
    return {jid: {"status": j["status"], "processed": j["processed"], "total": j["total"]} for jid, j in jobs.items()}


@app.post("/api/generate/review")
async def api_generate_review(request: Request):
    data = await request.json()
    job_id = data.get("job_id")
    job = jobs.get(job_id)
    if not job:
        return JSONResponse({"error": "job not found"}, status_code=404)

    job["review_response"] = data
    job["review_event"].set()

    return {"status": "ok", "job_id": job_id, "total": job["total"]}


@app.post("/api/generate/stop")
def api_generate_stop():
    for job in jobs.values():
        if job["status"] == "running":
            job["stop"] = True
    return {"status": "stopped"}


# ─── Main ────────────────────────────────────────────────────────────

if __name__ == "__main__":
    configured_port = config.get("webui", {}).get("port", 5000)
    env = shared.get_merged_env()
    port = int((env.get("PV_DACH_PORT") or configured_port))
    host = env.get("HOST") or "127.0.0.1"
    uvicorn.run(app, host=host, port=port)
