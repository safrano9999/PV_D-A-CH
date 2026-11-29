"""Small ASGI boundary: optional token authentication and bounded JSON requests."""

import base64
import hmac
import os
from pathlib import Path
from urllib.parse import urlsplit

from starlette.responses import FileResponse, JSONResponse


STATIC_DIR = Path(__file__).resolve().parents[1] / "static"


def public_favicon(scope, filename):
    if scope["method"] in {"GET", "HEAD"} and scope["path"] in {"/favicon.svg", f"/static/{filename}"}:
        return FileResponse(STATIC_DIR / filename, media_type="image/svg+xml")
    return None


class WebSecurity:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        icon = public_favicon(scope, "favicon.svg")
        if icon is not None:
            return await icon(scope, receive, send)
        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope["headers"]}
        token = os.environ.get("PV_DACH_API_TOKEN", "").strip()
        supplied = headers.get("authorization", "")
        credential = supplied[7:] if supplied.lower().startswith("bearer ") else ""
        if supplied.lower().startswith("basic "):
            try:
                credential = base64.b64decode(supplied[6:], validate=True).decode().partition(":")[2]
            except (ValueError, UnicodeError):
                pass
        error = None
        if token and not hmac.compare_digest(credential.encode(), token.encode()):
            error = JSONResponse({"error": "authentication required"}, 401, headers={"WWW-Authenticate": 'Basic realm="PV-D-A-CH", charset="UTF-8"'})
        elif scope["method"] not in {"GET", "HEAD", "OPTIONS"}:
            origin = headers.get("origin")
            if origin and urlsplit(origin).netloc != headers.get("host"):
                error = JSONResponse({"error": "cross-origin writes are not allowed"}, 403)
        if error:
            return await error(scope, receive, send)
        # Buffer at most 2 MiB, including chunked bodies, before application side effects.
        messages, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            size += len(message.get("body", b""))
            if size > 2 * 1024 * 1024:
                return await JSONResponse({"error": "request exceeds 2 MiB"}, 413)(scope, receive, send)
            messages.append(message)
            if not message.get("more_body", False):
                break
        async def replay():
            return messages.pop(0) if messages else await receive()
        async def secured_send(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).extend([
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"same-origin"),
                ])
            await send(message)
        await self.app(scope, replay, secured_send)
