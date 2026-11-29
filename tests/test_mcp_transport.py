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
        self.assertEqual(client.get("/mcp").status_code, 401)
        self.assertEqual(client.post("/favicon.svg").status_code, 401)
        self.assertEqual(client.get("/mcp", headers={"Authorization": f"Bearer {token}"}).text, "MCP tool handler")
        client.close()
