"""Rate limits.

* ``RATE_LIMIT_BACKEND=memory``: a sliding window in this process.
* ``RATE_LIMIT_BACKEND=database``: one fixed-window counter per key in
  PostgreSQL, shared by every copy of the API. For the limits that guard
  against guessing and abuse (sign-in, reset, invitations ...). The generous
  per-person ceilings on ordinary requests (``shared=False``) stay in memory:
  they protect one process, and aren't worth a query per request.
"""

import hashlib
import hmac
import ipaddress
import logging
import math
import threading
import time
from collections import defaultdict, deque

from fastapi import Request

from app.core.config import get_settings
from app.core.exceptions import RateLimited

logger = logging.getLogger(__name__)


class SlidingWindowStore:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str, limit: int, window_seconds: int) -> float | None:
        """Record a hit. Return seconds to wait if the limit is exceeded, else None."""
        now = time.monotonic()
        with self._lock:
            hits = self._hits[key]
            while hits and hits[0] <= now - window_seconds:
                hits.popleft()
            if len(hits) >= limit:
                return max(hits[0] + window_seconds - now, 0.0)
            hits.append(now)
            if len(self._hits) > 50_000:  # bound memory under abuse
                self._evict(now, window_seconds)
            return None

    def _evict(self, now: float, window_seconds: int) -> None:
        stale = [k for k, v in self._hits.items() if not v or v[-1] <= now - window_seconds]
        for key in stale:
            del self._hits[key]

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


class DatabaseStore:
    """Counts in the ``rate_limits`` table. Has a few connections of its own: a request
    that already holds one must never wait for a second from the same pool."""

    def __init__(self, engine=None) -> None:
        self._engine = engine
        self._lock = threading.Lock()

    def _connect(self):
        with self._lock:
            if self._engine is None:
                from app.db.session import build_engine

                self._engine = build_engine(get_settings().database_url, pool_size=1, max_overflow=4)
        return self._engine.connect().execution_options(isolation_level="AUTOCOMMIT")

    def hit(self, key: str, limit: int, window_seconds: int) -> float | None:
        from sqlalchemy import case
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        from app.models import RateLimitCounter

        now = time.time()
        start = int(now // window_seconds) * window_seconds
        end = start + window_seconds
        with self._connect() as connection:
            insert = pg_insert if connection.dialect.name == "postgresql" else sqlite_insert
            statement = insert(RateLimitCounter.__table__).values(
                key=hashlib.sha256(f"{window_seconds}:{key}".encode()).hexdigest(), window_start=start, hits=1, expires_at=end
            )
            row = RateLimitCounter.__table__.c
            hits = connection.execute(
                statement.on_conflict_do_update(
                    index_elements=["key"],
                    set_={
                        "hits": case((row.window_start == start, row.hits + 1), else_=1),
                        "window_start": start,
                        "expires_at": end,
                    },
                ).returning(row.hits)
            ).scalar_one()
        return max(end - now, 0.0) if hits > limit else None


_store = SlidingWindowStore()
_shared = DatabaseStore()


def reset_rate_limits() -> None:
    _store.reset()


def client_ip(request: Request) -> str:
    """The visitor's address.

    Normally the connection's (run uvicorn with --proxy-headers behind a trusted proxy;
    Vercel does it). When the frontend forwards /api to us, that would be the proxy's
    for everybody, so it passes on the visitor's, proven by PROXY_SECRET."""
    secret = get_settings().proxy_secret
    if secret and hmac.compare_digest(request.headers.get("x-tripzy-proxy-secret", "").encode(), secret.encode()):
        try:
            return str(ipaddress.ip_address(request.headers.get("x-tripzy-client-ip", "").strip()))
        except ValueError:
            pass
    return request.client.host if request.client else "unknown"


def enforce(key: str, limit: int, window_seconds: int, *, shared: bool = True) -> None:
    """``shared``: count across all copies of the API, where that's configured."""
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return
    retry_after = None
    if shared and settings.rate_limit_backend == "database":
        try:
            retry_after = _shared.hit(key, limit, window_seconds)
        except Exception as exc:  # noqa: BLE001 - still limited, by this process alone
            logger.error("The shared rate limit failed (%s); counting in memory", type(exc).__name__)
            retry_after = _store.hit(key, limit, window_seconds)
    else:
        retry_after = _store.hit(key, limit, window_seconds)
    if retry_after is not None:
        raise RateLimited(headers={"Retry-After": str(max(1, math.ceil(retry_after)))})


class RateLimit:
    """FastAPI dependency limiting requests per client IP for one endpoint."""

    def __init__(self, scope: str, limit: int, window_seconds: int) -> None:
        self.scope = scope
        self.limit = limit
        self.window_seconds = window_seconds

    def __call__(self, request: Request) -> None:
        enforce(f"{self.scope}:ip:{client_ip(request)}", self.limit, self.window_seconds)
