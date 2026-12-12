"""Carries events from a committed transaction to the hub(s).

* ``memory`` (default): straight to this process's hub. Correct **only with a
  single API process**; a second one would not hear about events.
* ``off``: no live connections (serverless hosts); browsers poll ``GET /updates``.
* ``postgres``: ``pg_notify`` inside the transaction (PostgreSQL delivers it on
  commit only), and one LISTEN connection per process feeding its hub. Works
  with any number of processes. The listener needs a *direct* (non-pooled)
  connection, ``REALTIME_DATABASE_URL``; a pooler can't LISTEN. On Neon that
  open connection keeps the compute awake.
"""

import json
import logging
import threading
from functools import lru_cache
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.realtime.hub import hub

logger = logging.getLogger(__name__)

CHANNEL = "tripzy_realtime"
MAX_USERS_PER_MESSAGE = 100  # NOTIFY payloads are limited to 8000 bytes


class MemoryBroker:
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def in_transaction(self, session: Session, queue: list[dict[str, Any]]) -> None: ...

    def after_commit(self, queue: list[dict[str, Any]]) -> None:
        hub.publish(queue)


class OffBroker(MemoryBroker):
    """Nobody is connected: nothing to carry."""

    def after_commit(self, queue: list[dict[str, Any]]) -> None: ...


class PostgresBroker:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn.replace("postgresql+psycopg://", "postgresql://", 1)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def in_transaction(self, session: Session, queue: list[dict[str, Any]]) -> None:
        for envelope in queue:
            users = envelope["users"]
            for start in range(0, len(users), MAX_USERS_PER_MESSAGE):
                payload = json.dumps({**envelope, "users": users[start : start + MAX_USERS_PER_MESSAGE]}, separators=(",", ":"))
                session.execute(text("SELECT pg_notify(:channel, :payload)"), {"channel": CHANNEL, "payload": payload})

    def after_commit(self, queue: list[dict[str, Any]]) -> None:
        pass  # arrives through LISTEN, in this process too

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._listen, name="realtime-listener", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _listen(self) -> None:
        import psycopg

        delay, connected_before = 1.0, False
        while not self._stop.is_set():
            try:
                with psycopg.connect(self._dsn, autocommit=True, connect_timeout=15) as connection:
                    connection.execute(f"LISTEN {CHANNEL}")
                    delay = 1.0
                    if connected_before:  # events may have been missed meanwhile
                        hub.broadcast_resync()
                    connected_before = True
                    while not self._stop.is_set():
                        for notice in connection.notifies(timeout=1.0):
                            self._receive(notice.payload)
            except Exception as exc:  # noqa: BLE001 - keep trying; clients fall back to polling
                if self._stop.is_set():
                    return
                logger.warning("Real-time listener lost its database connection (%s); retrying", type(exc).__name__)
                self._stop.wait(delay)
                delay = min(delay * 2, 60.0)

    @staticmethod
    def _receive(payload: str) -> None:
        try:
            hub.publish([json.loads(payload)])
        except ValueError:
            logger.warning("Ignored a malformed real-time message")


@lru_cache
def broker() -> "MemoryBroker | PostgresBroker":
    settings = get_settings()
    if settings.realtime_backend == "off":
        return OffBroker()
    if settings.realtime_backend == "postgres":
        return PostgresBroker(settings.realtime_database_url or settings.database_url)
    return MemoryBroker()
