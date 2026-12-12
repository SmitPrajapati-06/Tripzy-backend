"""Request id, one access-log line per request, body size limit, and the last
line of defence for unexpected errors.

A plain ASGI middleware (not BaseHTTPMiddleware). It is the innermost one, so
that even a 500 or a 413 passes through the CORS and security-header
middlewares: without CORS headers a browser reports a server error as a
network failure.
"""

import logging
import re
import time
import uuid

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.exceptions import error_body
from app.core.logging_config import request_id_var

logger = logging.getLogger("tripzy.request")

MAX_BODY_BYTES = 1_000_000  # nothing Tripzy accepts comes close
SLOW_MS = 2000
_ID = re.compile(r"^[A-Za-z0-9_\-]{8,64}$")


class _BodyTooLarge(Exception):
    pass


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        given = headers.get(b"x-request-id", b"").decode("latin-1")
        request_id = given if _ID.match(given) else uuid.uuid4().hex
        context = request_id_var.set(request_id)
        started = time.perf_counter()
        status = 500
        response_started = False
        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_BODY_BYTES:
                    raise _BodyTooLarge
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                status, response_started = message["status"], True
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        async def refuse(code: int, name: str, text: str) -> None:
            if not response_started:
                await JSONResponse(error_body(name, text), status_code=code)(scope, receive, tracked_send)

        try:
            length = headers.get(b"content-length", b"")
            if length.isdigit() and int(length) > MAX_BODY_BYTES:
                raise _BodyTooLarge
            await self.app(scope, limited_receive, tracked_send)
        except _BodyTooLarge:
            await refuse(413, "payload_too_large", "This request is too large.")
        except Exception:
            # Method and path only: bodies and query strings can hold secrets.
            logger.exception("Unhandled error on %s %s", scope["method"], scope["path"])
            await refuse(500, "internal_error", "Something went wrong on our side. Please try again.")
            if response_started:
                raise
        finally:
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            level = logging.ERROR if status >= 500 else logging.WARNING if elapsed > SLOW_MS else logging.INFO
            logger.log(
                level, "%s %s -> %d (%.1f ms)", scope["method"], scope["path"], status, elapsed,
                extra={"method": scope["method"], "path": scope["path"], "status": status, "duration_ms": elapsed},
            )
            request_id_var.reset(context)
