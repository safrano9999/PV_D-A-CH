"""Verify the public render metadata and the existing webhook contract."""

import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from qgis_http import create_app


class RenderRoutesTest(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_and_render_forwarding(self):
        class RenderOutput(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"ok":true}'

        async def render(request):
            body = await request.aread()
            if request.headers.get("authorization") != "Bearer test-only":
                return httpx.Response(403, stream=RenderOutput())
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.raw_path, b"/hooks/pv-dach-render?x=a%2Fb")
            self.assertEqual(body, b'{"example":true}')
            return httpx.Response(200, stream=RenderOutput(), headers={"Content-Type": "application/json"})

        handler = AsyncMock(side_effect=render)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as backend:
            transport = httpx.ASGITransport(app=create_app(backend))
            async with httpx.AsyncClient(transport=transport, base_url="http://render") as client:
                page = await client.get("/")
                self.assertEqual(page.status_code, 200)
                self.assertIn("<title>PV_D-A-CH Renderservice</title>", page.text)
                self.assertIn('href="/favicon.svg"', page.text)
                icon = await client.get("/favicon.svg")
                self.assertEqual(icon.headers["Content-Type"], "image/svg+xml")
                self.assertEqual(icon.content, (Path(__file__).resolve().parents[1] / "static/favicon.svg").read_bytes())
                handler.assert_not_awaited()
                response = await client.post(
                    "/hooks/pv-dach-render?x=a%2Fb", content=b'{"example":true}',
                    headers={"Authorization": "Bearer test-only", "Content-Type": "application/json"},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"ok": True})
                self.assertEqual((await client.post("/hooks/pv-dach-render")).status_code, 403)
