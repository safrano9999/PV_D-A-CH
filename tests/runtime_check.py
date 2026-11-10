"""Run inside the built image on GitHub: real QGIS/MCP plus a local Overpass fixture."""

import asyncio
import base64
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
            "tags": {"addr:street": "Runnerstraße", "addr:housenumber": "7", "addr:postcode": "81371"}}]}).encode()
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
            assert (await client.get("http://127.0.0.1:8000/mcp")).status_code == 401
        async with streamablehttp_client("http://127.0.0.1:8000/mcp", headers={"Authorization": "Bearer " + mcp_token}) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                names = {tool.name for tool in tools.tools}
                assert {"osm_export_csv", "osm_export_status", "ping"} <= names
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
                print(json.dumps({"qgis_ping": [c.text for c in ping.content if hasattr(c, "text")], "mcp_tools": len(names), "export_rows": record["rows"]}))
    finally:
        server.shutdown()


asyncio.run(check())
