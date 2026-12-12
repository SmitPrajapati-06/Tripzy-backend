"""Events queued on the database session and published only after it commits.

A rolled-back transaction publishes nothing. Every envelope names its
recipients, computed on the server in the same transaction, so nobody else can
receive it whatever they subscribed to.
"""

import logging
import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.db.session import SessionLocal

logger = logging.getLogger(__name__)

NOTIFICATION_CREATED = "notification.created"
NOTIFICATION_READ = "notification.read"
DASHBOARD_UPDATED = "dashboard.summary.updated"
TRIP_UPDATED = "trip.updated"
EXPENSE_CREATED = "expense.created"
EXPENSE_UPDATED = "expense.updated"
EXPENSE_DELETED = "expense.deleted"
BALANCE_UPDATED = "balance.updated"
SETTLEMENT_CREATED = "settlement.created"
SETTLEMENT_UPDATED = "settlement.updated"
INVITATION_UPDATED = "invitation.updated"
ACTIVITY_CREATED = "activity.created"
RESYNC = "resync"  # "you may have missed something": refetch

_QUEUE = "realtime_events"


def emit(
    db: Session,
    name: str,
    data: dict[str, Any],
    users: Iterable[uuid.UUID],
    *,
    trip_scope: uuid.UUID | None = None,
    revoke: bool = False,
) -> None:
    """Queue an event for ``users``.

    ``trip_scope``: only connections of those users that subscribed to the trip.
    ``revoke`` (with data["trip_id"]): these users lost access to the trip; also
    drop their subscriptions.
    """
    recipients = {str(u) for u in users}
    if not recipients:
        return
    queue: list[dict[str, Any]] = db.info.setdefault(_QUEUE, [])
    scope = str(trip_scope) if trip_scope else None
    for pending in queue:  # the same news twice in one transaction is sent once
        if (pending["event"], pending["data"], pending["scope"], pending["revoke"]) == (name, data, scope, revoke):
            pending["users"] = sorted(set(pending["users"]) | recipients)
            return
    queue.append(
        {
            "id": uuid.uuid4().hex,
            "event": name,
            "data": data,
            "users": sorted(recipients),
            "scope": scope,
            "revoke": revoke,
        }
    )


@event.listens_for(SessionLocal, "before_commit")
def _before_commit(session: Session) -> None:
    if session.info.get(_QUEUE):
        from app.realtime.broker import broker

        broker().in_transaction(session, session.info[_QUEUE])


@event.listens_for(SessionLocal, "after_commit")
def _after_commit(session: Session) -> None:
    queue = session.info.pop(_QUEUE, None)
    if queue:
        from app.realtime.broker import broker

        try:
            broker().after_commit(queue)
        except Exception:  # noqa: BLE001 - live updates must never break a saved change
            logger.exception("Publishing real-time events failed")


@event.listens_for(SessionLocal, "after_rollback")
def _after_rollback(session: Session) -> None:
    session.info.pop(_QUEUE, None)
