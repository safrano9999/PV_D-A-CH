"""Native QGIS MCP over Streamable HTTP, plus the PV-D-A-CH export bridge."""

import hmac
import os
from typing import Literal

import httpx
import uvicorn
from starlette.responses import JSONResponse

# Internal wiring is fixed; external URLs/ports belong to the reverse proxy.
os.environ["QGIS_MCP_HOST"] = "127.0.0.1"
os.environ["QGIS_MCP_PORT"] = "9876"
os.environ.pop("QGIS_MCP_INSTANCES", None)

from mcp.server.transport_security import TransportSecuritySettings
from qgis_mcp.server import mcp

mcp.settings.host = "0.0.0.0"
mcp.settings.port = 8000
mcp.settings.stateless_http = True
mcp.settings.json_response = True
# Endpoint authentication is enforced for every HTTP request below, including discovery.
mcp.settings.transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)


async def _api(method, path, payload=None):
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        response = await client.request(method, "http://127.0.0.1:9000" + path,
            headers={"Authorization": "Bearer " + os.environ["PV_DACH_API_TOKEN"]}, json=payload)
        response.raise_for_status()
        return response.json()


@mcp.tool()
async def osm_export_csv(bbox: list[float], columns: list[str] | None = None,
                         filters: dict[str, str] | None = None, output: str = "addresses.csv",
                         complete_columns: bool | None = None, housenumber_clear: Literal[0, 1] = 1) -> dict:
    """Start an OSM CSV export. bbox is south,west,north,east; addr:* selects all address tags.

    With only bbox and output, require house number, street, postcode and city.
    Whenever addr:housenumber is exported, housenumber_clear=1 keeps its leading digits
    and appends housenumber_appendix as the last CSV column (11a -> 11 and a,
    2/4 -> 2 and /4). Plain numbers have a blank appendix. Set 0 for the raw OSM value. complete_columns=True applies the same rule
    to custom literal columns. Filters are ANDed; '*' means existence. CSV is written to
    PV_DACH_OSM_EXPORT_DIR, never returned inline. Poll osm_export_status(job_id).
    Ways/relations use Overpass bounding-box centers, not address-point coordinates.
    """
    if complete_columns is None:
        complete_columns = columns is None and filters is None
    return await _api("POST", "/api/osm/exports", {"bbox": bbox, "columns": columns, "filters": filters,
                      "output": output, "complete_columns": complete_columns, "housenumber_clear": housenumber_clear})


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
            headers = dict(scope["headers"])
            supplied = headers.get(b"authorization", b"")
            if not hmac.compare_digest(supplied, b"Bearer " + self.token):
                return await JSONResponse({"error": "authentication required"}, 401)(scope, receive, send)
        await self.app(scope, receive, send)


if __name__ == "__main__":
    uvicorn.run(AuthenticatedMCP(mcp.streamable_http_app(), os.environ.get("PV_DACH_MCP_TOKEN", "")), host="0.0.0.0", port=8000)
