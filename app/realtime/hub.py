"""The WebSocket connections of this process. All state lives on the event loop;
``publish`` may be called from any thread."""

import asyncio
import logging
import time
import uuid
from typing import Any

logger = logging.getLogger(__name__)

QUEUE_SIZE = 200
MAX_CONNECTIONS_PER_USER = 10
MAX_SUBSCRIPTIONS = 20


class Connection:
    def __init__(self, user_id: uuid.UUID, session_id: uuid.UUID, token: str, expires_at: float) -> None:
        self.user_id = str(user_id)
        self.session_id = session_id
        self.token = token
        self.expires_at = expires_at  # unix time the access token expires
        self.checked_at = time.monotonic()  # when the session was last known to be valid
        self.trips: set[str] = set()
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=QUEUE_SIZE)
        self.overflowed = asyncio.Event()

    def push(self, message: dict[str, Any]) -> None:
        try:
            self.queue.put_nowait(message)
        except asyncio.QueueFull:  # a client too slow to keep up reconnects and refetches
            self.overflowed.set()


class Hub:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._by_user: dict[str, set[Connection]] = {}

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def unbind(self) -> None:
        self._loop = None
        self._by_user.clear()

    def add(self, connection: Connection) -> bool:
        mine = self._by_user.setdefault(connection.user_id, set())
        if len(mine) >= MAX_CONNECTIONS_PER_USER:
            return False
        mine.add(connection)
        return True

    def remove(self, connection: Connection) -> None:
        mine = self._by_user.get(connection.user_id)
        if mine is not None:
            mine.discard(connection)
            if not mine:
                del self._by_user[connection.user_id]

    @property
    def connection_count(self) -> int:
        return sum(len(c) for c in self._by_user.values())

    # --- Publishing -------------------------------------------------------------------

    def publish(self, envelopes: list[dict[str, Any]]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._deliver, envelopes)

    def broadcast_resync(self) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        def send() -> None:
            for connections in self._by_user.values():
                for connection in connections:
                    connection.push({"id": uuid.uuid4().hex, "event": "resync", "data": {}})

        loop.call_soon_threadsafe(send)

    def _deliver(self, envelopes: list[dict[str, Any]]) -> None:
        for envelope in envelopes:
            message = {"id": envelope["id"], "event": envelope["event"], "data": envelope["data"]}
            for user_id in envelope["users"]:
                for connection in self._by_user.get(user_id, ()):
                    if envelope["scope"] is None or envelope["scope"] in connection.trips:
                        connection.push(message)
                    if envelope["revoke"]:
                        connection.trips.discard(envelope["data"].get("trip_id", ""))


hub = Hub()
