# Architecture

How the parts of Tripzy fit together. Feature-by-feature design decisions are in the [README](../README.md#implementation-decisions).

```
Browser (React SPA) ── HTTPS ──► reverse proxy ──► static files (frontend/dist)
        │                              ├─ /api/v1/…  ──► uvicorn (FastAPI) ──► PostgreSQL (Neon)
        └──── WebSocket ───────────────┴─ /api/v1/ws ──►        │
                                                                └──► SMTP server
Scheduler (cron) ──► deliver_notification_emails, cleanup_tokens ──► PostgreSQL, SMTP
```

## Backend layers

| Layer | Folder | Job |
|---|---|---|
| Routes | `app/api/v1/routes` | HTTP only: parse, call one service, return a schema |
| Services | `app/services` | Rules, permissions and transactions |
| Repositories | `app/repositories` | Queries |
| Pure engines | `services/splitting`, `services/settlement_engine.py` | Money arithmetic; no database |
| Core | `app/core` | Configuration, security, errors, rate limits, permission policy, logging |

Money is always integer paise. There is exactly one splitting engine and one balance formula, both on the server. The browser's split preview is only an estimate; what it sends is recalculated.

**Permissions.** `core/permissions.py` is the only place that says what a role may do. Every trip request first looks up the caller's active membership: none gives 404 (so a trip's existence isn't revealed), a role without the permission gives 403. `GET /api/v1/trip-roles` serves the same table to the settings page.

**Concurrent changes.** Anything that changes a trip's money or members locks the trip row first and reads the caller's role after that, so a permission removed a moment earlier is honoured. Trips and expenses also carry a version: a stale edit gets 409 and never overwrites. Creating a trip, expense or payment accepts an `Idempotency-Key`, so a retry returns the first result.

## One request

1. `RequestContextMiddleware` gives it an id (`X-Request-ID`, returned to the caller and on every log line), refuses bodies over 1 MB and writes one access-log line without the query string.
2. Security headers and CORS (exact origins).
3. Authentication (JWT plus a check that its session still exists), then the rate limit.
4. The service commits. Notification rows are saved in the same transaction; live events go out only after the commit.

Errors all have the shape `{"error": {"code", "message", "details"}}`. A database that can't be reached gives 503 `database_unavailable`, never a stack trace.

## Live updates

- The browser opens one WebSocket per tab and sends its access token as the first message (never in the URL). The server checks the Origin, the token, the session and, for each trip it subscribes to, the membership.
- Events are hints ("this trip changed"), not data. The browser refetches through the normal API, so permissions are always applied there. A removed member's subscriptions end at once.
- If the socket drops, the client reconnects with growing delays, then refetches everything on screen. With no socket at all it polls every 30 seconds.
- Limits: 10 sockets per person, 20 trips per socket, 120 messages a minute, 8 KB per message.

**More than one process.** `REALTIME_BACKEND=memory` reaches only sockets in the same process. Set `REALTIME_BACKEND=postgres` with a direct (non-pooler) `REALTIME_DATABASE_URL` to use LISTEN/NOTIFY. The API refuses to start in production with `WEB_CONCURRENCY` above 1 and the memory backend, but it **cannot detect several separate instances**. Rate limits are per process in either mode.

## Frontend

React Router pages load lazily. Redux Toolkit holds server data; a live event marks it stale. The access token lives only in memory. A network failure while renewing it doesn't sign anyone out; only a 401 or 403 does. Unexpected errors show a recovery page and are reported, without personal data, to `POST /api/v1/client-errors`.
