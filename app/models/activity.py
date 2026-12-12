"""The activity history (audit trail): one append-only row per thing that happened.

Rows are written by ``app.services.activity_service`` in the same transaction
as the change they describe, and never changed or deleted afterwards. A
database trigger (below, and in migration 0008) refuses UPDATE, DELETE and
TRUNCATE, and ORM hooks refuse the first two earlier with a clearer error. This
protects against application bugs and endpoints; it isn't cryptographic
tamper-proofing (a database owner can drop a trigger).
"""

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DDL, JSON, CheckConstraint, ForeignKey, Index, String, Uuid, event
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.db.types import UTCDateTime, utcnow


class ActivityCategory(enum.StrEnum):
    TRIP = "trip"
    MEMBER = "member"
    EXPENSE = "expense"
    SETTLEMENT = "settlement"
    ACCOUNT = "account"  # private to the account's owner; the only category without a trip


class ActivityAction(enum.StrEnum):
    # Trips (Phase 8)
    TRIP_CREATED = "trip_created"
    TRIP_UPDATED = "trip_updated"
    TRIP_COMPLETED = "trip_completed"
    TRIP_REOPENED = "trip_reopened"
    TRIP_ARCHIVED = "trip_archived"
    TRIP_RESTORED = "trip_restored"
    TRIP_DELETED = "trip_deleted"
    # Members and invitations (Phase 3)
    MEMBER_INVITED = "member_invited"
    INVITATION_RESENT = "invitation_resent"
    INVITATION_REVOKED = "invitation_revoked"
    INVITATION_ACCEPTED = "invitation_accepted"
    INVITATION_DECLINED = "invitation_declined"
    INVITATION_EXPIRED = "invitation_expired"  # by the system: no actor
    LINK_CREATED = "invitation_link_created"
    LINK_REGENERATED = "invitation_link_regenerated"
    LINK_REVOKED = "invitation_link_revoked"
    MEMBER_JOINED_VIA_LINK = "member_joined_via_link"
    MEMBER_ROLE_CHANGED = "member_role_changed"
    MEMBER_REMOVED = "member_removed"
    MEMBER_LEFT = "member_left"
    # Phase 4
    EXPENSE_CREATED = "expense_created"
    EXPENSE_UPDATED = "expense_updated"
    EXPENSE_DELETED = "expense_deleted"
    # Phase 5
    EXPENSE_SPLIT_RECALCULATED = "expense_split_recalculated"
    # Phase 6
    SETTLEMENT_REPORTED = "settlement_reported"    # payer reported a payment (pending)
    SETTLEMENT_RECORDED = "settlement_recorded"    # receiver recorded a payment they got (confirmed)
    SETTLEMENT_CONFIRMED = "settlement_confirmed"
    SETTLEMENT_REJECTED = "settlement_rejected"
    SETTLEMENT_CANCELLED = "settlement_cancelled"
    SETTLEMENT_REVERSED = "settlement_reversed"    # receiver undid a confirmed payment
    # Accounts (Phase 8)
    ACCOUNT_CREATED = "account_created"
    ACCOUNT_EMAIL_VERIFIED = "account_email_verified"
    ACCOUNT_EMAIL_CHANGED = "account_email_changed"
    ACCOUNT_PROFILE_UPDATED = "account_profile_updated"
    ACCOUNT_AVATAR_CHANGED = "account_avatar_changed"
    ACCOUNT_PASSWORD_CHANGED = "account_password_changed"
    ACCOUNT_PASSWORD_RESET = "account_password_reset"
    ACCOUNT_SESSION_REVOKED = "account_session_revoked"  # by the system: a stolen session was suspected

    @property
    def category(self) -> ActivityCategory:
        prefix = self.value.split("_", 1)[0]
        return {
            "trip": ActivityCategory.TRIP,
            "expense": ActivityCategory.EXPENSE,
            "settlement": ActivityCategory.SETTLEMENT,
            "account": ActivityCategory.ACCOUNT,
        }.get(prefix, ActivityCategory.MEMBER)


class TripActivity(Base):
    """One entry of the activity history. Never holds tokens, passwords or other
    secrets. ``details`` is the entry's metadata (an invitee's address in it is
    only ever shown to the trip's admins)."""

    __tablename__ = "trip_activities"
    __table_args__ = (
        CheckConstraint(
            "category IN ('trip', 'member', 'expense', 'settlement', 'account')", name="category_valid"
        ),
        CheckConstraint("(trip_id IS NULL) = (category = 'account')", name="account_has_no_trip"),
        CheckConstraint("trip_id IS NOT NULL OR target_user_id IS NOT NULL", name="account_has_owner"),
        Index("ix_trip_activities_trip_id_created_at", "trip_id", "created_at"),
        Index("ix_trip_activities_trip_id_category_created_at", "trip_id", "category", "created_at"),
        Index("ix_trip_activities_trip_id_action_created_at", "trip_id", "action", "created_at"),
        Index("ix_trip_activities_actor_id_created_at", "actor_id", "created_at"),
        Index("ix_trip_activities_target_user_id_created_at", "target_user_id", "created_at"),
        Index("ix_trip_activities_expense_id_created_at", "expense_id", "created_at"),
        Index("ix_trip_activities_settlement_id_created_at", "settlement_id", "created_at"),
        Index("uq_trip_activities_idempotency_key", "idempotency_key", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # NULL only for account entries.
    trip_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("trips.id", ondelete="RESTRICT"), nullable=True)
    category: Mapped[str] = mapped_column(String(16), nullable=False)
    action: Mapped[str] = mapped_column(String(48), nullable=False)
    # Who did it (NULL: the system, or someone not signed in), as they were called then.
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    actor_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    actor_avatar_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Whom it was about. For account entries: the account's owner.
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    target_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # What it was about; the name survives the thing being renamed or deleted.
    entity_type: Mapped[str] = mapped_column(String(16), nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    entity_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    invitation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("trip_invitations.id", ondelete="RESTRICT"), nullable=True
    )
    # Phase 4: the expense an expense_* event is about (its change history).
    expense_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("expenses.id", ondelete="RESTRICT"), nullable=True
    )
    # Phase 6: the settlement a settlement_* event is about.
    settlement_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("settlements.id", ondelete="RESTRICT"), nullable=True
    )
    # What was done, without the actor's name: "added “Dinner” (₹500.00)". Also what search looks in.
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    # Only the fields that changed. Money in minor units, dates in ISO format.
    old_values: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    new_values: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    # The same for every entry written by one request.
    correlation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)

    actor = relationship("User", foreign_keys=[actor_id], lazy="raise")
    target = relationship("User", foreign_keys=[target_user_id], lazy="raise")


# --- Append-only --------------------------------------------------------------------------------


class ActivityIsImmutable(RuntimeError):
    """Some code tried to change the history. Record a new entry instead."""


@event.listens_for(TripActivity, "before_update")
@event.listens_for(TripActivity, "before_delete")
def _refuse(_mapper, _connection, target: TripActivity) -> None:
    raise ActivityIsImmutable(f"Activity entries can't be changed or deleted ({target.action})")


# Keep in step with migration 0008 (tests build the schema from the models).
POSTGRES_TRIGGERS = (
    """
    CREATE OR REPLACE FUNCTION trip_activities_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'trip_activities is append-only' USING ERRCODE = 'restrict_violation';
    END $$
    """,
    """
    CREATE TRIGGER trip_activities_append_only_row BEFORE UPDATE OR DELETE ON trip_activities
    FOR EACH ROW EXECUTE FUNCTION trip_activities_append_only()
    """,
    """
    CREATE TRIGGER trip_activities_append_only_truncate BEFORE TRUNCATE ON trip_activities
    FOR EACH STATEMENT EXECUTE FUNCTION trip_activities_append_only()
    """,
)
SQLITE_TRIGGERS = tuple(
    f"""
    CREATE TRIGGER trip_activities_append_only_{verb.lower()} BEFORE {verb} ON trip_activities
    BEGIN SELECT RAISE(ABORT, 'trip_activities is append-only'); END
    """
    for verb in ("UPDATE", "DELETE")
)
for _dialect, _statements in (("postgresql", POSTGRES_TRIGGERS), ("sqlite", SQLITE_TRIGGERS)):
    for _statement in _statements:
        event.listen(TripActivity.__table__, "after_create", DDL(_statement).execute_if(dialect=_dialect))
