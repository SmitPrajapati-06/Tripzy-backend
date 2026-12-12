import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.deps import CLIENT_HEADER, deliver_queued_emails, limit_writes
from app.api.v1.routes import activities, auth, cron, dashboard, expenses, members, notifications, realtime, reports, settlements, splits, system, trips, users
from app.core.config import get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging_config import configure_logging
from app.middleware.request_context import RequestContextMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.realtime.broker import broker
from app.realtime.hub import hub


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    hub.bind(asyncio.get_running_loop())
    broker().start()
    try:
        yield
    finally:
        broker().stop()
        hub.unbind()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format or ("json" if settings.is_production else "text"))

    app = FastAPI(
        lifespan=lifespan,
        title="Tripzy API",
        version="10.0.0",
        description="Tripzy API – authentication, user profiles (Phase 1) and trip management (Phase 2), members & invitations (Phase 3), expenses (Phase 4), the expense-splitting engine (Phase 5), balances and settlements (Phase 6), the dashboard, notifications and real-time updates (Phase 7), the activity history (Phase 8), and reports (Phase 9).",
        # Interactive docs are disabled in production.
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None if settings.is_production else "/redoc",
        openapi_url=None if settings.is_production else "/openapi.json",
    )

    # Last added = outermost. Order on the way in: CORS, security headers, request context.
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", CLIENT_HEADER],
        expose_headers=["Content-Disposition", "X-Request-ID"],  # a download's name; what to quote in a bug report
        max_age=600,
    )
    register_exception_handlers(app)

    api = APIRouter(prefix=settings.api_v1_prefix)
    api.include_router(auth.router)
    api.include_router(users.router)
    # Writes on these routers can queue notification emails (sent after the response).
    notifying = [Depends(deliver_queued_emails)]
    writing = [Depends(limit_writes), *notifying]
    api.include_router(trips.router, dependencies=writing)
    api.include_router(trips.covers_router)
    api.include_router(trips.roles_router)
    api.include_router(members.router, dependencies=writing)
    api.include_router(members.public_router, dependencies=notifying)
    api.include_router(splits.router, dependencies=writing)
    api.include_router(expenses.router, dependencies=writing)
    api.include_router(settlements.router, dependencies=writing)
    api.include_router(dashboard.router)
    api.include_router(notifications.router)
    api.include_router(activities.router)
    api.include_router(reports.router)
    api.include_router(realtime.router)
    api.include_router(system.router)
    api.include_router(cron.router)

    app.include_router(api)
    return app


app = create_app()
