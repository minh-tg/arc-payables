"""Refuses a request body above a fixed size while it is still arriving.

The framework reads and parses a JSON body before it runs the sign-in check, so without this anyone
who can reach the server could make it hold a body of any size in memory.
"""

from __future__ import annotations

from fastapi import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: The largest valid requests hold 200,000 characters of text, and JSON can need 12 bytes for one, an emoji.
MAX_BODY_BYTES = 4 * 1024 * 1024

TOO_LARGE = {"code": "body_too_large", "message": "This request is too large. The limit is 4 MB."}


class RequestSizeLimit:
    def __init__(self, app: ASGIApp, max_bytes: int = MAX_BODY_BYTES):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        stated = next((value for name, value in scope["headers"] if name == b"content-length"), b"")
        if stated.isdigit() and int(stated) > self.max_bytes:
            await JSONResponse({"detail": TOO_LARGE}, status_code=413)(scope, receive, send)
            return
        received = 0

        async def limited() -> Message:
            # The stated length can be missing, so what arrives is counted too.
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise HTTPException(status_code=413, detail=TOO_LARGE)
            return message

        await self.app(scope, limited, send)
