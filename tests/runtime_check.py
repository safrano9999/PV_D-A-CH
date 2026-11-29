"""Run inside the built image on GitHub: real QGIS/MCP plus a local Overpass fixture."""

import asyncio
import base64
import csv
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import time
import uuid

import httpx
from PIL import Image
import tomlkit
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client


class Overpass(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def do_GET(self):
        image = Image.new("RGB", (256, 256), "green")
        data = io.BytesIO()
        image.save(data, format="PNG")
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.end_headers()
        self.wfile.write(data.getvalue())
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        data = json.dumps({"elements": [{"type": "node", "id": 7, "lat": 48.14, "lon": 11.57,
            "tags": {"addr:street": "Runnerstraße", "addr:housenumber": "7", "addr:postcode": "81371", "addr:city": "München", "building":"yes", "roof:shape":"gabled", "map_column":"source value"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


async def check():
    api_token = os.environ["PV_DACH_API_TOKEN"]
    mcp_token = os.environ["PV_DACH_MCP_TOKEN"]
    server = ThreadingHTTPServer(("127.0.0.1", 9081), Overpass)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # Operator-approved local test tiles; no external imagery service is contacted.
        map_path = Path("map_sources.toml")
        sources = tomlkit.parse(map_path.read_text())
        tile_url = "http://127.0.0.1:9081/{z}/{x}/{y}.png"
        sources.setdefault("land", {})["TEST"] = {"name": "Runner", "type": "xyz", "url": tile_url}
        map_path.write_text(tomlkit.dumps(sources))
        async with httpx.AsyncClient(base_url="http://127.0.0.1:9000", timeout=15, headers={"Authorization": "Bearer " + api_token}) as client:
            for path in ("/osm", "/generate", "/vision", "/view", "/api/stats"):
                response = await client.get(path)
                assert response.status_code == 200, (path, response.status_code, response.text[:500])
            assert (await client.get("/api/stats", headers={"Authorization": "Bearer wrong"})).status_code == 401
            assert (await client.post("/api/save_defaults", headers={"Origin": "https://evil.invalid"}, json={})).status_code == 403
            assert (await client.post("/api/save_defaults", content=b"x" * (2 * 1024 * 1024 + 1))).status_code == 413
            assert (await client.post("/api/osm/exports", json={"bbox": [0, 0, 1, 1], "output": "../escape.csv"})).status_code == 400
            assert (await client.post("/hooks/pv-dach-render", json={"lat": 48.14, "lon": 11.57, "radius": 100, "size": 128,
                "source_type": "xyz", "source_url": "http://169.254.169.254/latest/meta-data/", "output_name": "bad.png"})).status_code == 400
            rendered = await client.post("/hooks/pv-dach-render", timeout=150, json={"lat": 48.14, "lon": 11.57, "radius": 100, "size": 128,
                "source_type": "xyz", "source_url": tile_url, "housenumber": "7", "geometry_wkt": "POLYGON((11.5699 48.1399,11.5701 48.1399,11.5701 48.1401,11.5699 48.1399))",
                "output_name": "runner-" + uuid.uuid4().hex + ".png"})
            assert rendered.status_code == 200, rendered.text
            image = Image.open(io.BytesIO(base64.b64decode(rendered.json()["image_base64"])))
            assert image.size == (256, 128), image.size
        async with httpx.AsyncClient(timeout=10) as client:
            for port, filename, protected in ((9000, "favicon.svg", "/api/stats"), (8000, "mcp-icon.svg", "/mcp")):
                base = f"http://127.0.0.1:{port}"
                expected = (Path("/opt/safrano9999/PV_D-A-CH/static") / filename).read_bytes()
                for path in ("/favicon.svg", f"/static/{filename}"):
                    icon = await client.get(base + path)
                    assert icon.status_code == 200 and icon.content == expected
                    assert icon.headers["content-type"] == "image/svg+xml"
                    head = await client.head(base + path)
                    assert head.status_code == 200 and not head.content
                assert (await client.get(base + protected)).status_code == 401
                page = await client.get(base + "/")
                if port == 8000:
                    assert page.status_code == 200 and 'content="mcp-discovery"' in page.text
                    assert (await client.get(base + "/static/mcp.css")).status_code == 200
                else:
                    assert page.status_code == 401
                    assert (await client.get(base + "/static/f24.css")).status_code == 401
                assert (await client.post(base + "/favicon.svg")).status_code == 401
        async with streamablehttp_client("http://127.0.0.1:8000/mcp", headers={"Authorization": "Bearer " + mcp_token}) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                names = {tool.name for tool in tools.tools}
                assert {"osm_export_csv", "osm_export_status", "osm_export_atlas", "osm_export_png", "osm_atlas_status", "ping"} <= names
                ping = await session.call_tool("ping", {})
                assert not ping.isError, ping
                diagnostic = await session.call_tool("diagnose", {})
                assert not diagnostic.isError, diagnostic
                result = await session.call_tool("osm_export_csv", {"bbox": [48.13, 11.56, 48.15, 11.59], "columns": ["addr:*"], "output": "runner-" + uuid.uuid4().hex + ".csv"})
                assert not result.isError, result
                data = json.loads(result.content[0].text)
                for _ in range(60):
                    status = await session.call_tool("osm_export_status", {"job_id": data["job_id"]})
                    assert not status.isError, status
                    record = json.loads(status.content[0].text)
                    if record["status"] != "running": break
                    await asyncio.sleep(0.25)
                assert record["status"] == "done" and record["rows"] == 1, record
                assert "Runnerstraße" in Path(record["path"]).read_text()
                assert "map_column" not in record["columns"] and "map_row" not in record["columns"]
                for mode in ("default", "full"):
                    atlas_name = "runner_" + uuid.uuid4().hex
                    atlas = await session.call_tool("osm_export_atlas", {"name": atlas_name,
                        "bbox": [48.139, 11.569, 48.141, 11.571], "basemap": "esri_satellite",
                        "long_edge_mm": 100, "mode": mode})
                    assert not atlas.isError, atlas
                    for _ in range(120):
                        result = await session.call_tool("osm_atlas_status", {"name": atlas_name})
                        assert not result.isError, result
                        state = json.loads(result.content[0].text)
                        if state["status"] in ("done", "failed"):
                            break
                        await asyncio.sleep(0.5)
                    assert state["status"] == "done" and state["written"] == 1, state
                    assert state["dpi"] == 300 and state["sheet_width_m"] == state["sheet_height_m"] == 1000
                    assert Path(state["csv"]).name == Path(state["directory"]).name + ".csv"
                    with Path(state["csv"]).open(newline="") as f:
                        reader = csv.DictReader(f)
                        expected = ["addr:street","addr:housenumber","housenumber_appendix","addr:postcode","addr:city","map_column","map_row"]
                        if mode == "full":
                            expected += ["building", "osm:map_column", "roof:shape"]
                        assert reader.fieldnames == expected, reader.fieldnames
                        addresses = list(reader)
                    if mode == "full":
                        assert addresses[0]["osm:map_column"] == "source value" and addresses[0]["building"] == "yes"
                    assert len(addresses) == 1 and (addresses[0]["map_column"], addresses[0]["map_row"]) == ("A", "1")
                    with Image.open(Path(state["directory"]) / "A1.png") as sheet:
                        assert sheet.format == "PNG" and abs(sheet.info["dpi"][0] - 300) < 0.1
                print(json.dumps({"qgis_ping": [c.text for c in ping.content if hasattr(c, "text")], "mcp_tools": len(names), "export_rows": record["rows"]}))
    finally:
        server.shutdown()


asyncio.run(check())
