"""Serve PV MCP tools with the image's HTTP authentication and public discovery page."""

import hmac
from importlib import import_module
import os

from starlette.responses import FileResponse, JSONResponse

from .web_security import STATIC_DIR, public_favicon


DISCOVERY_FILES = {
    "/": "mcp.html",
    "/static/f24.css": "f24.css",
    "/static/mcp.css": "mcp.css",
}


class AuthenticatedMCP:
    def __init__(self, app, token):
        if len(token) < 32 or token.startswith("example"):
            raise ValueError("PV_DACH_MCP_TOKEN must contain at least 32 characters")
        self.app, self.token = app, token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            if scope["method"] in {"GET", "HEAD"} and scope["path"] in DISCOVERY_FILES:
                page = FileResponse(STATIC_DIR / DISCOVERY_FILES[scope["path"]])
                return await page(scope, receive, send)
            icon = public_favicon(scope, "mcp-icon.svg")
            if icon is not None:
                return await icon(scope, receive, send)
            headers = dict(scope["headers"])
            supplied = headers.get(b"authorization", b"")
            if not hmac.compare_digest(supplied, b"Bearer " + self.token):
                return await JSONResponse({"error": "authentication required"}, 401)(scope, receive, send)
        await self.app(scope, receive, send)


def create_app():
    # Tool providers may be supplied independently of the image's HTTP entry point.
    tools = import_module("qgis-mcp-http").mcp
    return AuthenticatedMCP(tools.streamable_http_app(), os.environ.get("PV_DACH_MCP_TOKEN", ""))
