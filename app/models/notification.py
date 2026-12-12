"""Notifications (Phase 7): in-app notifications, per-user preferences and the email outbox.

* ``notifications`` holds one row per recipient and event. ``idempotency_key``
  names the event (e.g. ``expense_added:<expense id>``); the unique
  (recipient, key) constraint makes duplicates impossible, whether a request,
  a transaction or an event delivery is retried. Dismissing a notification
  only sets ``dismissed_at``, so the key keeps protecting against a repeat.
* ``notification_preferences`` holds one row per user who changed something;
  no row means the defaults.
* ``email_deliveries`` is the outbox: a row is written in the *same
  transaction* as the business change and sent afterwards, so an unavailable
  mail server never fails (or loses) anything. See ``notification_email.py``.

``metadata`` (attribute ``meta``) holds display data only: names, amounts and
titles the recipient may see anyway. Never tokens, passwords or payment references.
"""

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, CheckConstraint, ForeignKey, Index, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.db.types import UTCDateTime, utcnow


class NotificationCategory(enum.StrEnum):
    TRIP = "trip"
    EXPENSE = "expense"
    SETTLEMENT = "settlement"
    INVITATION = "invitation"
    SYSTEM = "system"


class NotificationType(enum.StrEnum):
    # trip
    MEMBER_JOINED = "member_joined"
    MEMBER_LEFT = "member_left"
    MEMBER_REMOVED = "member_removed"
    ROLE_CHANGED = "role_changed"
    TRIP_UPDATED = "trip_updated"
    TRIP_ARCHIVED = "trip_archived"
    TRIP_RESTORED = "trip_restored"
    TRIP_DELETED = "trip_deleted"
    # expense
    EXPENSE_ADDED = "expense_added"
    EXPENSE_UPDATED = "expense_updated"
    EXPENSE_DELETED = "expense_deleted"
    EXPENSE_PARTICIPANT_ADDED = "expense_participant_added"
    EXPENSE_ALLOCATION_CHANGED = "expense_allocation_changed"
    # settlement
    SETTLEMENT_REPORTED = "settlement_reported"
    SETTLEMENT_RECORDED = "settlement_recorded"
    SETTLEMENT_CONFIRMED = "settlement_confirmed"
    SETTLEMENT_REJECTED = "settlement_rejected"
    SETTLEMENT_CANCELLED = "settlement_cancelled"
    SETTLEMENT_REVERSED = "settlement_reversed"
    # invitation
    INVITATION_RECEIVED = "invitation_received"
    INVITATION_ACCEPTED = "invitation_accepted"
    INVITATION_DECLINED = "invitation_declined"
    INVITATION_EXPIRED = "invitation_expired"
    # system
    PASSWORD_CHANGED = "password_changed"
    EMAIL_CHANGED = "email_changed"


CATEGORY_OF: dict[NotificationType, NotificationCategory] = {
    t: (
        NotificationCategory.EXPENSE
        if t.value.startswith("expense_")
        else NotificationCategory.SETTLEMENT
        if t.value.startswith("settlement_")
        else NotificationCategory.INVITATION
        if t.value.startswith("invitation_")
        else NotificationCategory.SYSTEM
        if t in (NotificationType.PASSWORD_CHANGED, NotificationType.EMAIL_CHANGED)
        else NotificationCategory.TRIP
    )
    for t in NotificationType
}

# Shown even though the recipient has no access to the trip: that *is* the
# news (removed, deleted) or they were never a member yet (invitations).
VISIBLE_WITHOUT_ACCESS: frozenset[str] = frozenset(
    {NotificationType.MEMBER_REMOVED.value, NotificationType.TRIP_DELETED.value, NotificationType.INVITATION_RECEIVED.value}
)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint("category IN ('trip', 'expense', 'settlement', 'invitation', 'system')", name="category_valid"),
        CheckConstraint("is_read = (read_at IS NOT NULL)", name="read_consistent"),
        # In-app paths only: a stored link can never lead to another site.
        CheckConstraint("action_url IS NULL OR (action_url LIKE '/%' AND action_url NOT LIKE '//%')", name="action_url_local"),
        UniqueConstraint("recipient_user_id", "idempotency_key", name="uq_notifications_recipient_user_id_idempotency_key"),
        Index("ix_notifications_recipient_created", "recipient_user_id", "created_at"),
        Index("ix_notifications_recipient_unread", "recipient_user_id", "is_read", "dismissed_at"),
        Index("ix_notifications_trip_id", "trip_id"),
        Index("ix_notifications_expires_at", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    recipient_user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    trip_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("trips.id", ondelete="RESTRICT"), nullable=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    notification_type: Mapped[str] = mapped_column(String(40), nullable=False)
    category: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    message: Mapped[str] = mapped_column(String(500), nullable=False)
    action_url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    entity_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    # "metadata" is reserved on SQLAlchemy models, so the attribute is ``meta``.
    meta: Mapped[dict[str, Any] | None] = mapped_column("metadata", JSON, nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    read_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    dismissed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(160), nullable=True)

    actor = relationship("User", foreign_keys=[actor_user_id], lazy="raise")
    trip = relationship("Trip", lazy="raise")


class NotificationPreference(Base):
    """What a user wants to hear about. Invitations, account and security
    notices are always delivered and have no switch."""

    __tablename__ = "notification_preferences"

    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    in_app_trip: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    in_app_expense: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    in_app_settlement: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    email_trip: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    email_expense: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    email_settlement: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow, onupdate=utcnow)


class EmailDelivery(Base):
    """One optional notification email waiting to be sent, sent, or given up on."""

    __tablename__ = "email_deliveries"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'sent', 'not_delivered', 'failed', 'skipped')", name="status_valid"),
        UniqueConstraint("recipient_user_id", "idempotency_key", name="uq_email_deliveries_recipient_user_id_idempotency_key"),
        Index("ix_email_deliveries_status_next_attempt_at", "status", "next_attempt_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    recipient_user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)
    subject: Mapped[str] = mapped_column(String(300), nullable=False)
    text_body: Mapped[str] = mapped_column(Text, nullable=False)
    html_body: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)
