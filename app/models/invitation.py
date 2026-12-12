"""Trip invitations (email and shareable link).

Invitation tokens are 256-bit random values. Only their SHA-256 digest is
stored; the raw token exists solely in the emailed link or in the response
that created/regenerated a shareable link.
"""

import enum
import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin
from app.db.types import UTCDateTime


class InvitationType(enum.StrEnum):
    EMAIL = "email"
    SHAREABLE_LINK = "shareable_link"


class InvitationStatus(enum.StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"  # email: accepted; link: every allowed use consumed
    DECLINED = "declined"
    REVOKED = "revoked"
    EXPIRED = "expired"


class DeliveryStatus(enum.StrEnum):
    """Outcome of the most recent attempt to email an invitation."""

    SENT = "sent"  # accepted by the SMTP server (or the test outbox)
    NOT_DELIVERED = "not_delivered"  # MAIL_BACKEND=file: saved locally, not delivered
    FAILED = "failed"


_PENDING_EMAIL = "status = 'pending' AND invitation_type = 'email'"


class TripInvitation(TimestampMixin, Base):
    __tablename__ = "trip_invitations"
    __table_args__ = (
        CheckConstraint("invitation_type IN ('email', 'shareable_link')", name="type_valid"),
        CheckConstraint(
            "status IN ('pending', 'accepted', 'declined', 'revoked', 'expired')", name="status_valid"
        ),
        CheckConstraint("role IN ('admin', 'member', 'viewer')", name="role_valid"),
        # A public link can never grant admin rights.
        CheckConstraint("invitation_type = 'email' OR role <> 'admin'", name="link_not_admin"),
        CheckConstraint("invitation_type <> 'email' OR email IS NOT NULL", name="email_required"),
        CheckConstraint("max_uses IS NULL OR max_uses > 0", name="max_uses_positive"),
        CheckConstraint("use_count >= 0 AND (max_uses IS NULL OR use_count <= max_uses)", name="use_count_valid"),
        CheckConstraint(
            "delivery_status IS NULL OR delivery_status IN ('sent', 'not_delivered', 'failed')",
            name="delivery_status_valid",
        ),
        # At most one pending email invitation per trip and address.
        Index(
            "uq_trip_invitations_pending_email",
            "trip_id",
            "email",
            unique=True,
            postgresql_where=text(_PENDING_EMAIL),
            sqlite_where=text(_PENDING_EMAIL),
        ),
        Index("ix_trip_invitations_trip_id_type_status", "trip_id", "invitation_type", "status"),
        Index("ix_trip_invitations_email_status", "email", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    trip_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("trips.id", ondelete="RESTRICT"), nullable=False)
    invitation_type: Mapped[str] = mapped_column(String(16), nullable=False)
    # Lower-cased; NULL for shareable links.
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    invited_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    invited_by: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=InvitationStatus.PENDING.value)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    # Shareable links: optional use limit and the number of successful joins.
    max_uses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    use_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    accepted_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    accepted_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    declined_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    # Email delivery bookkeeping (email invitations only).
    delivery_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    send_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    trip = relationship("Trip", lazy="raise")
    inviter = relationship("User", foreign_keys=[invited_by], lazy="raise")
