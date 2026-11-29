"""Native QGIS MCP over Streamable HTTP, plus the PV-D-A-CH export bridge."""

import asyncio
from base64 import b64encode
import hmac
import json
import re
from pathlib import Path
import sys
import os
from typing import Literal

import httpx
import uvicorn
from mcp.types import Icon
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.staticfiles import StaticFiles

from functions.web_security import public_favicon

# Internal wiring is fixed; external URLs/ports belong to the reverse proxy.
os.environ["QGIS_MCP_HOST"] = "127.0.0.1"
os.environ["QGIS_MCP_PORT"] = "9876"
os.environ.pop("QGIS_MCP_INSTANCES", None)

from mcp.server.transport_security import TransportSecuritySettings
from qgis_mcp.server import mcp

STATIC_DIR = Path(__file__).resolve().with_name("static")
icon_data = b64encode((STATIC_DIR / "mcp-icon.svg").read_bytes()).decode("ascii")
mcp._mcp_server.icons = [Icon(src=f"data:image/svg+xml;base64,{icon_data}", mimeType="image/svg+xml")]

mcp.settings.host = "0.0.0.0"
mcp.settings.port = 8000
mcp.settings.stateless_http = True
mcp.settings.json_response = True
# Discovery and tool requests require a bearer token.
mcp.settings.transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)


@mcp.custom_route("/", methods=["GET", "HEAD"])
async def discovery(_request: Request) -> FileResponse:
    return FileResponse(STATIC_DIR / "mcp.html", media_type="text/html")


@mcp.custom_route("/static/{path:path}", methods=["GET", "HEAD"])
async def static_asset(request: Request):
    return await static_files.get_response(request.path_params["path"], request.scope)


static_files = StaticFiles(directory=STATIC_DIR)


async def _api(method, path, payload=None):
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        response = await client.request(method, "http://127.0.0.1:9000" + path,
            headers={"Authorization": "Bearer " + os.environ["PV_DACH_API_TOKEN"]}, json=payload)
        response.raise_for_status()
        return response.json()


@mcp.tool()
async def osm_export_csv(bbox: list[float], columns: list[str] | None = None,
                         filters: dict[str, str] | None = None, output: str = "addresses.csv",
                         complete_columns: bool | None = None, housenumber_clear: Literal[0, 1] = 1,
                         mode: Literal["default", "full"] = "default") -> dict:
    """Start an OSM CSV export. bbox is south,west,north,east; addr:* selects all address tags.

    With only bbox and output, require house number, street, postcode and city.
    Whenever addr:housenumber is exported, housenumber_clear=1 keeps its leading digits
    and writes housenumber_appendix next to the number in the default CSV (11a -> 11 and a,
    2/4 -> 2 and /4). Plain numbers have a blank appendix. Set 0 for the raw OSM value. complete_columns=True applies the same rule
    to custom literal columns. Filters are ANDed; '*' means existence. CSV is written to
    PV_DACH_OSM_EXPORT_DIR, never returned inline. Poll osm_export_status(job_id).
    mode="full" appends all additional OSM tags on the selected objects in alphabetical order.
    Missing tag values are blank. mode="default" uses the regular projection.
    A standalone CSV does not contain sheet coordinates. Use osm_export_atlas to
    create maps and the matching address table with map_column and map_row.
    Ways/relations use Overpass bounding-box centers, not address-point coordinates.
    """
    if complete_columns is None:
        complete_columns = columns is None and filters is None
    return await _api("POST", "/api/osm/exports", {"bbox": bbox, "columns": columns, "filters": filters,
                      "output": output, "complete_columns": complete_columns, "housenumber_clear": housenumber_clear, "mode": mode})


_map_slot = asyncio.Lock()


@mcp.tool()
async def osm_export_png(bbox: list[float], output: str, filters: dict[str, str] | None = None,
                         dpi: int = 300, basemap: Literal["google_sat", "esri_satellite"] = "google_sat",
                         long_edge_mm: int = 420, road_opacity: float = 0.25) -> dict:
    """Render a bbox (south, west, north, east) over unlabelled QMS satellite imagery.
    Use the CSV tool's four required address tags by default, or pass the same explicit
    AND filters as your CSV selection. Label address points and way/relation centers
    with their raw street and house number. Saves a PNG in the configured export
    directory. Returns dimensions and placement counts. Use a smaller bbox or increase long_edge_mm for crowded maps.
    road_opacity controls OSM road lines below address markers (0–1, default 0.25). dpi controls print sampling (96–300).
    """
    if not 0 <= road_opacity <= 1:
        raise ValueError("road_opacity must be between 0 and 1")
    if _map_slot.locked():
        raise ValueError("another PNG export is running")
    async with _map_slot:
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(Path(__file__).with_name("osm-map.py")),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        payload = dict(bbox=bbox, output=output, filters=filters, dpi=dpi, basemap=basemap, long_edge_mm=long_edge_mm, road_opacity=road_opacity)
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(json.dumps(payload).encode()), 150)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode:
            raise ValueError(stderr.decode(errors="replace").strip()[-600:] or "map rendering failed")
        return json.loads(stdout)


_atlas_process = None


def atlas_directory(name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", name):
        raise ValueError("use a simple atlas name")
    return Path(os.environ.get("PV_DACH_OSM_EXPORT_DIR", "/data/exports")) / ("atlas_" + name)


@mcp.tool()
async def osm_export_atlas(bbox: list[float], name: str, filters: dict[str,str] | None = None,
                           dpi: int = 300, basemap: Literal["google_sat","esri_satellite"] = "google_sat",
                           long_edge_mm: int = 420, sheet_width_m: int = 1000, sheet_height_m: int = 1000,
                           plan_only: bool = False, road_opacity: float = 0.25, map_grid: Literal[0, 1] = 1,
                           mode: Literal["default","full"] = "default") -> dict:
    """Export a city grid of labelled satellite PNGs. Bbox is south,west,north,east.
    A1 is northwest. Columns A, B, ... Z, AA run east and rows 1, 2, ... run south.
    Fetch the selection once; assign each located object to one sheet. Each occupied
    sheet gets one PNG and an entry in index.csv. plan_only writes the index and
    reports sheet counts without fetching imagery. Poll osm_atlas_status(name).
    road_opacity controls OSM road lines below address markers (0–1, default 0.25).
    After rendering the sheets, atlas_<name>.csv inside atlas_<name>/ contains the plotted addresses
    in the order street, house number, appendix, postcode, city, followed by optional sheet coordinates.
    map_grid=1 appends map_column (A, B, ... AA) and map_row (1, 2, ...); 0 omits
    the two columns. mode="full" appends all further OSM tag columns after the
    address and optional sheet columns; missing values are blank. The default atlas uses 1000 by 1000 m sheets at 300 dpi.
    No map columns are added by the standalone osm_export_csv tool. Use a fresh name.
    """
    global _atlas_process
    if not 0 <= road_opacity <= 1:
        raise ValueError("road_opacity must be between 0 and 1")
    if _atlas_process is not None and _atlas_process.returncode is None:
        raise ValueError("another atlas is running")
    if not (96<=dpi<=300 and 100<=long_edge_mm<=600 and dpi*long_edge_mm/25.4<=5000):
        raise ValueError("use 96–300 dpi, 100–600 mm, maximum 5000 pixels")
    if not (30<=sheet_width_m<=5000 and 30<=sheet_height_m<=5000):
        raise ValueError("sheet dimensions must be 30–5000 metres")
    folder=atlas_directory(name)
    folder.mkdir()
    (folder/"status.json").write_text(json.dumps({"status":"queued"}))
    payload=dict(bbox=bbox,directory=folder.name,filters=filters,dpi=dpi,basemap=basemap,
                 long_edge_mm=long_edge_mm,sheet_width_m=sheet_width_m,sheet_height_m=sheet_height_m,plan_only=plan_only,road_opacity=road_opacity,map_grid=map_grid,mode=mode)
    try:
        with (folder/"render.log").open("x") as log:
            _atlas_process=await asyncio.create_subprocess_exec(
                sys.executable,str(Path(__file__).with_name("osm-map.py")),"atlas",stdin=asyncio.subprocess.PIPE,
                stdout=log,stderr=log)
        _atlas_process.stdin.write(json.dumps(payload).encode())
        _atlas_process.stdin.close()
        await _atlas_process.stdin.wait_closed()
    except Exception:
        (folder/"status.json").write_text(json.dumps({"status":"failed","error":"could not start atlas"}))
        raise
    return {"name":name,"status":"queued","directory":str(folder)}


@mcp.tool()
async def osm_atlas_status(name: str) -> dict:
    """Read progress, sheet count, labels and output directory of a named PNG atlas."""
    folder=atlas_directory(name)
    state=json.loads((folder/"status.json").read_text())
    if state["status"] in {"queued","selecting","rendering"}:
        import fcntl
        if state["status"]!="queued":
            with (folder/".running").open() as f:
                try:
                    fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    state=json.loads((folder/"status.json").read_text())
                    if state["status"] in {"selecting","rendering"}:
                        state.update(status="failed",error="atlas process interrupted")
        elif _atlas_process is None or _atlas_process.returncode is not None:
            state.update(status="failed",error="atlas process exited during startup")
    return dict(name=name,directory=str(folder),**state)


@mcp.tool()
async def osm_export_status(job_id: str) -> dict:
    """Get running/done/failed export status, CSV path and row count without reading the CSV."""
    if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
        raise ValueError("invalid job id")
    return await _api("GET", "/api/osm/exports/" + job_id)


class AuthenticatedMCP:
    def __init__(self, app, token):
        if len(token) < 32 or token.startswith("example"):
            raise ValueError("PV_DACH_MCP_TOKEN must contain at least 32 characters")
        self.app, self.token = app, token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            icon = public_favicon(scope, "mcp-icon.svg")
            if icon is not None:
                return await icon(scope, receive, send)
            headers = dict(scope["headers"])
            supplied = headers.get(b"authorization", b"")
            if not hmac.compare_digest(supplied, b"Bearer " + self.token):
                return await JSONResponse({"error": "authentication required"}, 401)(scope, receive, send)
        await self.app(scope, receive, send)


if __name__ == "__main__":
    uvicorn.run(AuthenticatedMCP(mcp.streamable_http_app(), os.environ.get("PV_DACH_MCP_TOKEN", "")), host="0.0.0.0", port=8000)
