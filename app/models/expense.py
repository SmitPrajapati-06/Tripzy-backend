"""Expenses (Phase 4): categories, expenses, payers and participants.

Money
-----
Every amount is an integer number of **minor units** (paise for INR) in a
``BIGINT`` column. No floating-point value is ever stored or computed; the API
accepts and returns integers only.

Integrity
---------
* ``SUM(expense_payers.paid_amount_minor) = expenses.amount_minor`` is enforced
  by the service inside the same transaction that writes the rows (a
  cross-table rule a CHECK constraint can't express).
* One row per (expense, payer) and per (expense, participant): unique
  constraints make duplicates impossible.
* Expenses are **soft-deleted** (``status = 'deleted'`` + ``deleted_at``), so
  history is never destroyed; every query that feeds totals (and Phase 5
  balances) must filter ``status = 'active'``.
* ``version`` is an optimistic-concurrency counter: an update based on an old
  version is rejected instead of silently overwriting someone else's change.
* All foreign keys use ``ON DELETE RESTRICT``.

Split configuration
-------------------
``split_type`` plus each participant's ``split_value`` record *how* the
expense should be shared. Phase 5 (``app/services/splitting``) turns
this configuration into per-person allocations, stored in ``expense_splits``
(current result) and ``expense_split_calculations`` (every revision).

=============  =========================================================
split_type     participant ``split_value``
=============  =========================================================
``equal``      NULL
``exact``      amount in minor units; the values sum to ``amount_minor``
``percentage`` basis points (1 % = 100); the values sum to 10 000
``shares``     non-negative integer weight (total > 0)
=============  =========================================================
"""

import enum
import uuid
from datetime import date, datetime, time

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    JSON,
    Index,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
    Uuid,
    event,
    insert,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.expense_categories import EXPENSE_CATEGORIES
from app.db.base import Base, TimestampMixin
from app.db.types import UTCDateTime, utcnow


class ExpenseStatus(enum.StrEnum):
    ACTIVE = "active"
    DELETED = "deleted"


class SplitType(enum.StrEnum):
    EQUAL = "equal"
    EXACT = "exact"
    PERCENTAGE = "percentage"
    SHARES = "shares"


PERCENT_TOTAL_BP = 10_000  # 100 % in basis points


class ExpenseCategory(Base):
    __tablename__ = "expense_categories"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    icon: Mapped[str] = mapped_column(String(32), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)


@event.listens_for(ExpenseCategory.__table__, "after_create")
def _seed_categories(target, connection, **_):
    """Seed the predefined categories whenever the table is created through
    metadata (the test database). Production gets them from migration 0004."""
    now = utcnow()
    connection.execute(
        insert(target),
        [{"id": c.id, "name": c.name, "icon": c.icon, "sort_order": c.sort_order, "is_active": True, "created_at": now}
         for c in EXPENSE_CATEGORIES],
    )


class Expense(TimestampMixin, Base):
    __tablename__ = "expenses"
    __table_args__ = (
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint("status IN ('active', 'deleted')", name="status_valid"),
        CheckConstraint("split_type IN ('equal', 'exact', 'percentage', 'shares')", name="split_type_valid"),
        CheckConstraint("(status = 'deleted') = (deleted_at IS NOT NULL)", name="deleted_consistent"),
        # Retried create requests (same Idempotency-Key) never produce duplicates.
        UniqueConstraint("created_by", "client_request_id", name="uq_expenses_created_by_client_request_id"),
        Index("ix_expenses_trip_id_status_expense_date", "trip_id", "status", "expense_date"),
        Index("ix_expenses_trip_id_status_created_at", "trip_id", "status", "created_at"),
        Index("ix_expenses_trip_id_category_id", "trip_id", "category_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    trip_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("trips.id", ondelete="RESTRICT"), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    category_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("expense_categories.id", ondelete="RESTRICT"), nullable=False
    )
    # Calendar date (and optional wall-clock time) of the expense as the user
    # entered it: NOT converted between time zones, so it never shifts a day.
    expense_date: Mapped[date] = mapped_column(Date, nullable=False)
    expense_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    split_type: Mapped[str] = mapped_column(String(16), nullable=False, default=SplitType.EQUAL.value)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=ExpenseStatus.ACTIVE.value)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    deleted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    client_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    category = relationship("ExpenseCategory", lazy="raise")
    creator = relationship("User", foreign_keys=[created_by], lazy="raise")
    updater = relationship("User", foreign_keys=[updated_by], lazy="raise")
    deleter = relationship("User", foreign_keys=[deleted_by], lazy="raise")
    payers = relationship(
        "ExpensePayer", back_populates="expense", lazy="raise", order_by="ExpensePayer.created_at",
        cascade="all, delete-orphan",
    )
    participants = relationship(
        "ExpenseParticipant", back_populates="expense", lazy="raise", order_by="ExpenseParticipant.created_at",
        cascade="all, delete-orphan",
    )

    __mapper_args__ = {"version_id_col": version}


class ExpensePayer(TimestampMixin, Base):
    """Who actually paid, and how much. The amounts add up to the expense total."""

    __tablename__ = "expense_payers"
    __table_args__ = (
        CheckConstraint("paid_amount_minor > 0", name="paid_amount_positive"),
        UniqueConstraint("expense_id", "user_id", name="uq_expense_payers_expense_id_user_id"),
        Index("ix_expense_payers_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    expense_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("expenses.id", ondelete="RESTRICT"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    paid_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)

    expense = relationship("Expense", back_populates="payers", lazy="raise")
    user = relationship("User", lazy="raise")


class ExpenseParticipant(Base):
    """A member included in the expense, with their split input (see module doc)."""

    __tablename__ = "expense_participants"
    __table_args__ = (
        # Phase 5: zero is allowed (e.g. someone included with a 0 % or 0-share part).
        CheckConstraint("split_value IS NULL OR split_value >= 0", name="split_value_non_negative"),
        UniqueConstraint("expense_id", "user_id", name="uq_expense_participants_expense_id_user_id"),
        Index("ix_expense_participants_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    expense_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("expenses.id", ondelete="RESTRICT"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    split_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)

    expense = relationship("Expense", back_populates="participants", lazy="raise")
    user = relationship("User", lazy="raise")


# --- Phase 5: calculated splits ----------------------------------------------------------------


class SplitReason(enum.StrEnum):
    CREATED = "created"            # the expense was added
    UPDATED = "updated"            # an edit changed amount, payers, participants or split
    RECALCULATED = "recalculated"  # an admin/editor asked for a recalculation
    BACKFILL = "backfill"          # computed for an expense saved before Phase 5


class ExpenseSplitCalculation(Base):
    """Append-only history: one row per calculation revision of an expense.

    Keeps the exact inputs and the full result, so any past result can be shown
    and reproduced. The latest revision is the one ``expense_splits`` holds.
    """

    __tablename__ = "expense_split_calculations"
    __table_args__ = (
        CheckConstraint("revision > 0", name="revision_positive"),
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint("remainder_minor >= 0", name="remainder_non_negative"),
        CheckConstraint("split_type IN ('equal', 'exact', 'percentage', 'shares')", name="split_type_valid"),
        CheckConstraint("reason IN ('created', 'updated', 'recalculated', 'backfill')", name="reason_valid"),
        UniqueConstraint("expense_id", "revision", name="uq_expense_split_calculations_expense_id_revision"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    expense_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("expenses.id", ondelete="RESTRICT"), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    engine_version: Mapped[str] = mapped_column(String(16), nullable=False)
    split_type: Mapped[str] = mapped_column(String(16), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    inputs: Mapped[dict] = mapped_column(JSON, nullable=False)
    allocations: Mapped[list] = mapped_column(JSON, nullable=False)
    remainder_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reason: Mapped[str] = mapped_column(String(16), nullable=False)
    calculated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)

    calculator = relationship("User", lazy="raise")


class ExpenseSplit(TimestampMixin, Base):
    """The current, authoritative allocation: one row per person involved in an
    expense (every participant, and every payer even if not a participant).

    ``net = paid - share``: positive means the person should get money back for
    this expense, negative means they owe. Per expense, shares add up to the
    amount and nets add up to zero (verified by the engine before saving).
    Phase 6 balances are ``SUM(net)`` over the trip's *active* expenses.
    """

    __tablename__ = "expense_splits"
    __table_args__ = (
        CheckConstraint("paid_amount_minor >= 0", name="paid_non_negative"),
        CheckConstraint("share_amount_minor >= 0", name="share_non_negative"),
        CheckConstraint("net_amount_minor = paid_amount_minor - share_amount_minor", name="net_consistent"),
        CheckConstraint("rounding_adjustment_minor >= 0", name="adjustment_non_negative"),
        CheckConstraint("is_participant OR share_amount_minor = 0", name="share_only_for_participants"),
        CheckConstraint("is_payer = (paid_amount_minor > 0)", name="payer_consistent"),
        CheckConstraint("is_participant OR is_payer", name="involved"),
        UniqueConstraint("expense_id", "user_id", name="uq_expense_splits_expense_id_user_id"),
        Index("ix_expense_splits_user_id", "user_id"),
        Index("ix_expense_splits_calculation_id", "calculation_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    expense_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("expenses.id", ondelete="RESTRICT"), nullable=False)
    calculation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("expense_split_calculations.id", ondelete="RESTRICT"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    is_participant: Mapped[bool] = mapped_column(Boolean, nullable=False)
    is_payer: Mapped[bool] = mapped_column(Boolean, nullable=False)
    configured_value: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    paid_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    share_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    net_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    rounding_adjustment_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)

    calculation = relationship("ExpenseSplitCalculation", lazy="raise")
    user = relationship("User", lazy="raise")
