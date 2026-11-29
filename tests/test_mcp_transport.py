"""Verify that an independently supplied tool module inherits the image's HTTP behavior."""

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from starlette.responses import PlainTextResponse
from starlette.testclient import TestClient

from functions import mcp_transport


class MCPTransportTests(unittest.TestCase):
    def test_public_icon_and_authenticated_tools_with_an_external_tool_module(self):
        token = "test-token-for-mcp-transport-only-0001"
        upstream = PlainTextResponse("MCP tool handler")
        module = SimpleNamespace(mcp=SimpleNamespace(streamable_http_app=lambda: upstream))
        with patch.dict(sys.modules, {"qgis-mcp-http": module}), patch.dict(os.environ, PV_DACH_MCP_TOKEN=token):
            client = TestClient(mcp_transport.create_app())
        expected = (Path(mcp_transport.__file__).resolve().parents[1]
                    / "static" / "mcp-icon.svg").read_bytes()
        for path in ("/favicon.svg", "/static/mcp-icon.svg"):
            response = client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, expected)
        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn('<meta name="citadel-page-role" content="mcp-discovery">', page.text)
        self.assertEqual(client.head("/").content, b"")
        for path in ("/static/f24.css", "/static/mcp.css"):
            self.assertEqual(client.get(path).status_code, 200)
        for path in ("/", "/mcp"):
            self.assertEqual(client.post(path).status_code, 401)
        self.assertEqual(client.get("/static/mcp.html").status_code, 401)
        self.assertEqual(client.get("/mcp").status_code, 401)
        self.assertEqual(client.post("/favicon.svg").status_code, 401)
        self.assertEqual(client.get("/mcp", headers={"Authorization": f"Bearer {token}"}).text, "MCP tool handler")
        client.close()
