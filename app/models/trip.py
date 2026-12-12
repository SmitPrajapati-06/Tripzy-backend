"""Trips and trip membership.

Deletion policy: trips are **soft-deleted** (``deleted_at``). Every foreign key
that points at ``trips`` or ``users`` from here uses ``ON DELETE RESTRICT``, so
a future hard delete can never silently cascade into expense or settlement
records added by later phases.
"""

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.db.types import UTCDateTime, utcnow


class TripStatus(enum.StrEnum):
    UPCOMING = "upcoming"
    ACTIVE = "active"
    COMPLETED = "completed"
    ARCHIVED = "archived"


class Trip(TimestampMixin, Base):
    __tablename__ = "trips"
    __table_args__ = (
        CheckConstraint("status IN ('upcoming', 'active', 'completed', 'archived')", name="status_valid"),
        CheckConstraint(
            "status_before_archive IS NULL OR status_before_archive IN ('upcoming', 'active', 'completed')",
            name="status_before_archive_valid",
        ),
        CheckConstraint("end_date >= start_date", name="dates_ordered"),
        CheckConstraint("estimated_budget IS NULL OR estimated_budget >= 0", name="budget_non_negative"),
        # Retried create requests (same Idempotency-Key) never produce duplicates.
        UniqueConstraint("created_by", "client_request_id", name="uq_trips_created_by_client_request_id"),
        Index("ix_trips_status_start_date", "status", "start_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    destination: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    cover_id: Mapped[str] = mapped_column(String(32), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    estimated_budget: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=TripStatus.UPCOMING.value)
    # Status to return to when an archived trip is restored.
    status_before_archive: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    client_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Optimistic-concurrency counter (SQLAlchemy version_id_col).
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, index=True)
    deleted_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )

    creator = relationship("User", foreign_keys=[created_by], lazy="raise")
    members = relationship("TripMember", back_populates="trip", lazy="raise")

    __mapper_args__ = {"version_id_col": version}


class MembershipStatus(enum.StrEnum):
    ACTIVE = "active"
    REMOVED = "removed"
    LEFT = "left"


class TripMember(TimestampMixin, Base):
    """A user's role in one trip. The creator is added as ``admin``.

    There is exactly one row per (trip, user). Removing a member or leaving a
    trip only changes ``status`` (the row and its history are kept); joining
    again later re-activates the same row. Every change is also recorded in
    ``trip_activities``. Only ``active`` rows grant access.
    """

    __tablename__ = "trip_members"
    __table_args__ = (
        CheckConstraint("role IN ('admin', 'member', 'viewer')", name="role_valid"),
        CheckConstraint("status IN ('active', 'removed', 'left')", name="status_valid"),
        UniqueConstraint("trip_id", "user_id", name="uq_trip_members_trip_id_user_id"),
        Index("ix_trip_members_user_id_trip_id", "user_id", "trip_id"),
        Index("ix_trip_members_trip_id_status_role", "trip_id", "status", "role"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    trip_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("trips.id", ondelete="RESTRICT"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=MembershipStatus.ACTIVE.value, server_default="active"
    )
    joined_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)
    # Who added this member (the inviter); NULL for the trip creator.
    added_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    # The invitation that was accepted to join (NULL for the creator).
    invitation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("trip_invitations.id", ondelete="RESTRICT"), nullable=True
    )
    removed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    removed_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )

    trip = relationship("Trip", back_populates="members", lazy="raise")
    user = relationship("User", foreign_keys=[user_id], lazy="raise")
    adder = relationship("User", foreign_keys=[added_by], lazy="raise")

    @property
    def is_active(self) -> bool:
        return self.status == MembershipStatus.ACTIVE.value
