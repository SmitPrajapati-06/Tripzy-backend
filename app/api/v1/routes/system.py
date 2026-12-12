"""Health checks and browser error reports."""

import logging
import re
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.core.exceptions import AppError
from app.core.logging_config import redact
from app.core.rate_limit import RateLimit
from app.db.session import engine

router = APIRouter(tags=["System"])
client_logger = logging.getLogger("tripzy.client")
logger = logging.getLogger("tripzy.health")


def _check_database() -> None:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001
        logger.error("Database check failed: %s", type(exc).__name__)
        raise AppError("Database unavailable.", code="database_unavailable", status_code=503) from exc


@router.get("/health/live")
def live() -> dict[str, str]:
    """The process is up. Restart it if this fails. Checks nothing else, so a
    database outage doesn't cause a restart loop."""
    return {"status": "ok"}


@router.get("/health/ready", responses={503: {"description": "Database unavailable"}})
def ready() -> dict[str, str]:
    """Ready for traffic: the database answers."""
    _check_database()
    return {"status": "ok", "database": "ok"}


@router.get("/health", responses={503: {"description": "Database unavailable"}})
def health() -> dict[str, str]:
    """Same as /health/ready (kept for existing monitors)."""
    _check_database()
    return {"status": "ok", "database": "ok"}


class ClientError(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: Annotated[str, Field(min_length=1, max_length=500)]
    path: Annotated[str, Field(max_length=200)] = ""
    stack: Annotated[str, Field(max_length=2000)] = ""


_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


def _clean(value: str) -> str:
    # One line (no forged log entries), no tokens, no query string.
    return _CONTROL.sub(" | ", redact(re.sub(r"\?\S*", "", value)))


@router.post(
    "/client-errors",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(RateLimit("client-errors", limit=20, window_seconds=300))],
)
def report_client_error(body: ClientError) -> Response:
    """An unexpected error in someone's browser, written to the log. Anonymous:
    nothing about the person is recorded."""
    client_logger.error("Browser error at %s: %s [%s]", _clean(body.path), _clean(body.message), _clean(body.stack))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
