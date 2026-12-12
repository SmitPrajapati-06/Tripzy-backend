"""WebSocket endpoint: ``/api/v1/ws``.

Protocol (JSON text messages)
-----------------------------
Client -> server::

    {"action": "auth", "token": "<access token>"}     first message, within 10 s; again after a token refresh
    {"action": "subscribe", "trip_id": "..."}         active members only
    {"action": "unsubscribe", "trip_id": "..."}
    {"action": "ping"}

Server -> client: ``{"id": "...", "event": "...", "data": {...}}``; ``id`` is
unique per event (for de-duplication). Control events: ``ready``, ``pong``,
``subscribed``, ``unsubscribed``, ``error``, ``resync``.

Close codes: 4401 not authenticated / session ended, 4403 origin not allowed,
4408 authentication timeout, 4429 too many messages or connections, 1009
message too large, 1013 client too slow.

The token travels in a message, never in the URL (URLs end up in logs).
"""

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from urllib.parse import urlparse

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.exceptions import RateLimited
from app.core.rate_limit import enforce
from app.realtime import access
from app.realtime.hub import MAX_SUBSCRIPTIONS, Connection, hub

logger = logging.getLogger(__name__)
router = APIRouter()

AUTH_TIMEOUT_SECONDS = 10
MAX_MESSAGE_BYTES = 8192
MAX_MESSAGES_PER_MINUTE = 120


class _Close(Exception):
    def __init__(self, code: int, reason: str = "") -> None:
        self.code, self.reason = code, reason


def _origin_allowed(websocket: WebSocket) -> bool:
    """Browsers always send Origin; CORS doesn't cover WebSockets, so check it here."""
    origin = websocket.headers.get("origin")
    if origin is None:  # not a browser: it still needs a valid token
        return True
    if origin in get_settings().cors_origins:
        return True
    return urlparse(origin).netloc == websocket.headers.get("host", "")


async def _receive(websocket: WebSocket) -> dict:
    raw = await websocket.receive_text()
    if len(raw.encode()) > MAX_MESSAGE_BYTES:
        raise _Close(1009, "message too large")
    try:
        message = json.loads(raw)
    except ValueError:
        return {}
    return message if isinstance(message, dict) else {}


async def _authenticate(websocket: WebSocket) -> tuple[access.SocketAuth, str]:
    try:
        message = await asyncio.wait_for(_receive(websocket), AUTH_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        raise _Close(4408, "authentication timeout") from exc
    token = message.get("token")
    if message.get("action") != "auth" or not isinstance(token, str):
        raise _Close(4401, "authenticate first")
    auth = await run_in_threadpool(access.authenticate, token)
    if auth is None:
        raise _Close(4401, "invalid session")
    return auth, token


def _parse_trip(message: dict) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(message.get("trip_id")))
    except ValueError:
        return None


async def _read(websocket: WebSocket, connection: Connection) -> None:
    recent: deque[float] = deque()
    while True:
        message = await _receive(websocket)
        now = time.monotonic()
        recent.append(now)
        while recent[0] < now - 60:
            recent.popleft()
        if len(recent) > MAX_MESSAGES_PER_MINUTE:
            raise _Close(4429, "too many messages")

        action = message.get("action")
        if action == "ping":
            connection.push({"event": "pong", "data": {}})
        elif action == "auth":  # a refreshed access token
            token = message.get("token")
            auth = await run_in_threadpool(access.authenticate, token) if isinstance(token, str) else None
            if auth is None or str(auth.user_id) != connection.user_id:
                raise _Close(4401, "invalid session")
            connection.token, connection.expires_at = token, auth.expires_at
            connection.session_id, connection.checked_at = auth.session_id, now
            connection.push({"event": "ready", "data": {}})
        elif action in ("subscribe", "unsubscribe"):
            trip_id = _parse_trip(message)
            if trip_id is None:
                connection.push({"event": "error", "data": {"code": "invalid_trip"}})
            elif action == "unsubscribe":
                connection.trips.discard(str(trip_id))
                connection.push({"event": "unsubscribed", "data": {"trip_id": str(trip_id)}})
            elif len(connection.trips) >= MAX_SUBSCRIPTIONS and str(trip_id) not in connection.trips:
                connection.push({"event": "error", "data": {"code": "too_many_subscriptions"}})
            elif not await run_in_threadpool(access.can_subscribe, uuid.UUID(connection.user_id), trip_id):
                # The same answer for "doesn't exist" and "not yours".
                connection.push({"event": "error", "data": {"code": "trip_not_found", "trip_id": str(trip_id)}})
            else:
                connection.trips.add(str(trip_id))
                connection.push({"event": "subscribed", "data": {"trip_id": str(trip_id)}})
        else:
            connection.push({"event": "error", "data": {"code": "unknown_action"}})


async def _write(websocket: WebSocket, connection: Connection) -> None:
    """Send queued events. Before an event goes out, the session must have been
    checked within REALTIME_SESSION_CHECK_SECONDS (logout, password change and
    deactivation end it), so an idle socket costs no database work."""
    check_every = get_settings().realtime_session_check_seconds
    while True:
        message = await connection.queue.get()
        if time.monotonic() - connection.checked_at >= check_every:
            if await run_in_threadpool(access.authenticate, connection.token) is None:
                raise _Close(4401, "session ended")
            connection.checked_at = time.monotonic()
        await websocket.send_text(json.dumps(message))


async def _expire(connection: Connection) -> None:
    """Close when the access token expires, unless the client re-authenticated."""
    while (remaining := connection.expires_at - time.time()) > 0:
        await asyncio.sleep(min(remaining, 30))
    raise _Close(4401, "token expired")


async def _overflow(connection: Connection) -> None:
    await connection.overflowed.wait()
    raise _Close(1013, "too slow")


@router.websocket("/ws")
async def realtime(websocket: WebSocket) -> None:
    if not _origin_allowed(websocket):
        await websocket.close(4403)  # before accept: the handshake is refused with HTTP 403
        return
    await websocket.accept()
    if get_settings().realtime_backend == "off":
        await websocket.close(4403, "live updates are off")  # the app polls instead, and doesn't retry
        return
    hub.bind(asyncio.get_running_loop())
    connection: Connection | None = None
    tasks: list[asyncio.Task] = []
    try:
        try:
            enforce(f"ws:ip:{websocket.client.host if websocket.client else 'unknown'}", limit=60, window_seconds=60, shared=False)
        except RateLimited as exc:
            raise _Close(4429, "too many connections") from exc
        auth, token = await _authenticate(websocket)
        candidate = Connection(auth.user_id, auth.session_id, token, auth.expires_at)
        if not hub.add(candidate):
            raise _Close(4429, "too many connections")
        connection = candidate
        connection.push({"event": "ready", "data": {}})
        tasks = [
            asyncio.create_task(_read(websocket, connection)),
            asyncio.create_task(_write(websocket, connection)),
            asyncio.create_task(_expire(connection)),
            asyncio.create_task(_overflow(connection)),
        ]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()  # re-raise why it ended
    except _Close as exc:
        try:
            await websocket.close(exc.code, exc.reason)
        except RuntimeError:  # already closed by the client
            pass
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        if connection is not None:
            hub.remove(connection)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
