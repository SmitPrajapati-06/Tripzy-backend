"""Scheduled work, for hosts that schedule by calling a URL (Vercel Cron).

Every call must carry ``Authorization: Bearer <CRON_SECRET>``, which Vercel
sends by itself. Without CRON_SECRET configured the endpoint doesn't exist.
"""

import hmac
from typing import Annotated

from fastapi import APIRouter, Header

from app.core.config import get_settings
from app.core.exceptions import AppError, NotAuthenticated
from app.services import email_outbox, maintenance

router = APIRouter(prefix="/cron", include_in_schema=False)


def _authorize(authorization: str | None) -> None:
    secret = get_settings().cron_secret
    if not secret:
        raise AppError("Not found.", code="not_found", status_code=404)
    if not hmac.compare_digest((authorization or "").encode(), f"Bearer {secret}".encode()):
        raise NotAuthenticated()


@router.get("/emails")
def emails(authorization: Annotated[str | None, Header()] = None) -> dict[str, int]:
    """Send notification emails that are due, including retries."""
    _authorize(authorization)
    return {"sent": email_outbox.deliver_due(limit=25)}


@router.get("/daily")
def daily(authorization: Annotated[str | None, Header()] = None) -> dict[str, int]:
    """Delete what has expired, and send any email still waiting."""
    _authorize(authorization)
    counts = maintenance.clean_up()
    return counts | {"sent": email_outbox.deliver_due(limit=25)}
