"""Serve the render API's public metadata and forward hook requests to webhook."""

import asyncio
from pathlib import Path
import sys
import tempfile

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from starlette.routing import Route


ROOT = Path(__file__).resolve().parent
TITLE = "PV_D-A-CH Renderservice"
HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailer", "transfer-encoding", "upgrade"}


async def landing_page(request):
    return HTMLResponse(
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{TITLE}</title>'
        '<link rel="icon" type="image/svg+xml" href="/favicon.svg"></head>'
        f'<body><h1>{TITLE}</h1><p><code>POST /hooks/pv-dach-render</code></p></body></html>'
    )


async def favicon(request):
    return FileResponse(ROOT / "static" / "favicon.svg", media_type="image/svg+xml")


def end_to_end_headers(headers):
    excluded = HOP_HEADERS | {name.strip().lower() for name in headers.get("connection", "").split(",")}
    return [(name.lower(), value) for name, value in headers.raw if name.decode("ascii").lower() not in excluded]


def create_app(client):
    async def forward_hook(request):
        target = request.scope["raw_path"]
        if request.scope["query_string"]:
            target += b"?" + request.scope["query_string"]
        url = httpx.URL("http://localhost").copy_with(raw_path=target)
        upstream = client.build_request(request.method, url, headers=end_to_end_headers(request.headers),
                                        content=request.stream())
        try:
            result = await client.send(upstream, stream=True)
        except httpx.TransportError:
            return Response("Render service unavailable.", status_code=503)
        response = StreamingResponse(result.aiter_raw(), status_code=result.status_code,
                                     background=BackgroundTask(result.aclose))
        response.raw_headers = end_to_end_headers(result.headers)
        return response

    return Starlette(routes=[
        Route("/", landing_page),
        Route("/favicon.svg", favicon),
        Route("/{path:path}", forward_hook, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]),
    ])


async def serve(binary, hooks, port):
    with tempfile.TemporaryDirectory(prefix="pv-dach-render-") as directory:
        socket = str(Path(directory) / "webhook.sock")
        transport = httpx.AsyncHTTPTransport(uds=socket)
        async with httpx.AsyncClient(transport=transport, timeout=None) as client:
            backend = await asyncio.create_subprocess_exec(binary, "-hooks", str(hooks), "-template", "-socket", socket)
            server = uvicorn.Server(uvicorn.Config(create_app(client), host="0.0.0.0", port=port))
            worker = asyncio.create_task(backend.wait())
            listener = asyncio.create_task(server.serve())
            try:
                done, _ = await asyncio.wait((worker, listener), return_when=asyncio.FIRST_COMPLETED)
                if worker in done:
                    raise RuntimeError(f"Render webhook exited with status {worker.result()}")
                await listener
                if not server.started:
                    raise RuntimeError("Render API listener failed to start")
            finally:
                server.should_exit = True
                if backend.returncode is None:
                    backend.terminate()
                await worker
                await listener


if __name__ == "__main__":
    asyncio.run(serve("webhook", "/etc/pv-dach/qgis-hooks.json.tmpl", int(sys.argv[1])))
