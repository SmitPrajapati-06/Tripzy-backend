"""Outbox for notification emails.

``queue_email`` writes a row in the caller's transaction: the email exists if,
and only if, the business change was saved. ``deliver_due`` sends what is due
afterwards, outside any request transaction, so a mail server that is down
never fails a payment or an expense; the row is retried with growing delays
(up to ``MAX_ATTEMPTS``).

Who calls ``deliver_due``: a background task after each request that queued
something, and ``python -m app.scripts.deliver_notification_emails`` (cron),
which picks up retries when nobody is using the app.

Delivery is at-least-once: a row is *claimed* (conditional UPDATE) so two
workers can't send it together, but a crash between the mail server accepting
the message and the row being marked sent repeats it.

Verification, password-reset and invitation emails don't use this outbox and
can't be turned off.
"""

import logging
import uuid
from datetime import timedelta

from sqlalchemy import event, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.db.session import SessionLocal
from app.db.types import utcnow
from app.models import AccountStatus, EmailDelivery, User
from app.services import email_service
from app.services.email_service import EmailDeliveryError, OutgoingEmail

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
BACKOFF = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2), timedelta(hours=6))
_PENDING, _READY = "emails_pending", "emails_ready"


def dialect_insert(db: Session, table):
    """INSERT that supports ON CONFLICT on the database in use."""
    return (pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert)(table)


def queue_email(db: Session, recipient_id: uuid.UUID, key: str, mail: OutgoingEmail) -> bool:
    """False if an email with this key was already queued for this person."""
    row_id = uuid.uuid4()
    now = utcnow()
    table = EmailDelivery.__table__
    inserted = db.execute(
        dialect_insert(db, table)
        .values(
            id=row_id, recipient_user_id=recipient_id, idempotency_key=key[:160], subject=mail.subject[:300],
            text_body=mail.text, html_body=mail.html, status="pending", attempts=0, next_attempt_at=now, created_at=now,
        )
        .on_conflict_do_nothing(index_elements=["recipient_user_id", "idempotency_key"])
        .returning(table.c.id)
    ).scalar()
    if inserted is None:
        return False
    db.info.setdefault(_PENDING, []).append(row_id)
    return True


@event.listens_for(SessionLocal, "after_commit")
def _committed(session: Session) -> None:
    if pending := session.info.pop(_PENDING, None):
        session.info.setdefault(_READY, []).extend(pending)


@event.listens_for(SessionLocal, "after_rollback")
def _rolled_back(session: Session) -> None:
    session.info.pop(_PENDING, None)


def take_queued(db: Session) -> list[uuid.UUID]:
    """Ids of the emails this session has committed (and forget them)."""
    return db.info.pop(_READY, [])


def deliver_due(limit: int = 25) -> int:
    """Send due emails. Returns how many the mail server accepted. Never raises."""
    sent = 0
    try:
        with SessionLocal() as db:
            due = db.scalars(
                select(EmailDelivery.id)
                .where(EmailDelivery.status == "pending", EmailDelivery.next_attempt_at <= utcnow())
                .order_by(EmailDelivery.next_attempt_at)
                .limit(limit)
            ).all()
            db.rollback()
            for row_id in due:
                sent += _deliver_one(db, row_id)
    except Exception:  # noqa: BLE001 - rows stay pending and are retried
        logger.exception("Delivering notification emails failed")
    return sent


def _deliver_one(db: Session, row_id: uuid.UUID) -> int:
    now = utcnow()
    attempts = db.scalar(select(EmailDelivery.attempts).where(EmailDelivery.id == row_id)) or 0
    claimed = db.execute(
        update(EmailDelivery)
        .where(
            EmailDelivery.id == row_id,
            EmailDelivery.status == "pending",
            EmailDelivery.attempts == attempts,
            EmailDelivery.next_attempt_at <= now,
        )
        .values(attempts=attempts + 1, next_attempt_at=now + BACKOFF[min(attempts, len(BACKOFF) - 1)])
        .execution_options(synchronize_session=False)
    ).rowcount
    row = db.get(EmailDelivery, row_id, populate_existing=True)
    user = db.get(User, row.recipient_user_id, populate_existing=True) if row else None
    db.commit()  # claimed; no transaction stays open while talking to the mail server
    if not claimed or row is None:
        return 0
    # Resolve the address now: it may have changed, or the account been disabled.
    if user is None or user.status != AccountStatus.ACTIVE.value or not user.is_email_verified:
        outcome = "skipped"
    else:
        try:
            outcome = email_service.deliver_email(OutgoingEmail(user.email, row.subject, row.text_body, row.html_body))
        except EmailDeliveryError:
            outcome = "failed" if attempts + 1 >= MAX_ATTEMPTS else "pending"
    if outcome != "pending":
        db.execute(
            update(EmailDelivery)
            .where(EmailDelivery.id == row_id)
            .values(status=outcome, sent_at=utcnow() if outcome == "sent" else None)
            .execution_options(synchronize_session=False)
        )
        db.commit()
    return 1 if outcome == "sent" else 0
