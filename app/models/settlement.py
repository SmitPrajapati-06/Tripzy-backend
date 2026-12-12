"""Settlements (Phase 6): payments between trip members that clear balances.

Tripzy **records** payments that people report; it does not move money and
cannot verify a bank, UPI or cash transfer. That is why a payment reported by
the payer stays ``pending`` until the receiver confirms that they got it, and
only ``confirmed`` settlements change anyone's balance.

Lifecycle
---------
::

    reported by payer ─► pending ─┬─► confirmed (receiver) ─► cancelled ("reversed", receiver)
                                  ├─► rejected  (receiver, with a reason)
                                  └─► cancelled (payer/reporter, or a trip admin)
    recorded by receiver ─────────────► confirmed

Rows are never deleted or edited in place: rejected and cancelled payments
stay in the history with who did it, when and why. ``confirmed_at`` survives
a reversal, so a reversed payment is ``status = 'cancelled' AND confirmed_at
IS NOT NULL``. Amounts are integer minor units (``BIGINT``), never floats.
"""

import enum
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Index, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.db.types import UTCDateTime


class SettlementStatus(enum.StrEnum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


class PaymentMethod(enum.StrEnum):
    CASH = "cash"
    UPI = "upi"
    BANK_TRANSFER = "bank_transfer"
    OTHER = "other"


class Settlement(TimestampMixin, Base):
    __tablename__ = "settlements"
    __table_args__ = (
        CheckConstraint("amount_minor > 0", name="amount_positive"),
        CheckConstraint("payer_id <> receiver_id", name="payer_not_receiver"),
        CheckConstraint("status IN ('pending', 'confirmed', 'rejected', 'cancelled')", name="status_valid"),
        CheckConstraint("payment_method IN ('cash', 'upi', 'bank_transfer', 'other')", name="payment_method_valid"),
        CheckConstraint(
            "(status = 'confirmed') = (confirmed_at IS NOT NULL AND cancelled_at IS NULL)", name="confirmed_consistent"
        ),
        CheckConstraint(
            "(status = 'rejected') = (rejected_at IS NOT NULL) AND (rejected_at IS NULL OR rejection_reason IS NOT NULL)",
            name="rejected_consistent",
        ),
        CheckConstraint("(status = 'cancelled') = (cancelled_at IS NOT NULL)", name="cancelled_consistent"),
        CheckConstraint("confirmed_at IS NULL OR rejected_at IS NULL", name="not_confirmed_and_rejected"),
        CheckConstraint(
            "confirmed_at IS NULL OR cancelled_at IS NULL OR cancellation_reason IS NOT NULL",
            name="reversal_has_reason",
        ),
        CheckConstraint("version > 0", name="version_positive"),
        # A retried create (same Idempotency-Key) never records a payment twice.
        UniqueConstraint("created_by", "client_request_id", name="uq_settlements_created_by_client_request_id"),
        Index("ix_settlements_trip_id_status_created_at", "trip_id", "status", "created_at"),
        Index("ix_settlements_trip_id_created_at", "trip_id", "created_at"),
        Index("ix_settlements_payer_id", "payer_id"),
        Index("ix_settlements_receiver_id", "receiver_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    trip_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("trips.id", ondelete="RESTRICT"), nullable=False)
    payer_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    receiver_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=SettlementStatus.PENDING.value)
    payment_method: Mapped[str] = mapped_column(String(16), nullable=False)
    reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    client_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    rejected_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    rejection_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    payer = relationship("User", foreign_keys=[payer_id], lazy="raise")
    receiver = relationship("User", foreign_keys=[receiver_id], lazy="raise")
    creator = relationship("User", foreign_keys=[created_by], lazy="raise")
    confirmer = relationship("User", foreign_keys=[confirmed_by], lazy="raise")
    rejecter = relationship("User", foreign_keys=[rejected_by], lazy="raise")
    canceller = relationship("User", foreign_keys=[cancelled_by], lazy="raise")

    __mapper_args__ = {"version_id_col": version}

    @property
    def display_status(self) -> str:
        if self.status == SettlementStatus.CANCELLED.value and self.confirmed_at is not None:
            return "reversed"
        return self.status
