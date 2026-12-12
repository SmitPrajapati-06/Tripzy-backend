"""Who may open a socket and subscribe to what (blocking; run in a thread)."""

import uuid
from dataclasses import dataclass

from sqlalchemy import select

from app.core.exceptions import AppError
from app.db.session import SessionLocal
from app.models import MembershipStatus, Trip, TripMember


@dataclass
class SocketAuth:
    user_id: uuid.UUID
    session_id: uuid.UUID
    expires_at: float


def authenticate(token: str) -> SocketAuth | None:
    """The same checks as every HTTP request: signature, expiry, token version,
    live session, active and verified account."""
    from app.api.deps import authenticate_token

    with SessionLocal() as db:
        try:
            context = authenticate_token(db, token)
        except AppError:
            return None
        return SocketAuth(context.user.id, context.session_id, context.expires_at)


def can_subscribe(user_id: uuid.UUID, trip_id: uuid.UUID) -> bool:
    """Active members of a trip that hasn't been deleted."""
    with SessionLocal() as db:
        return (
            db.scalar(
                select(TripMember.id)
                .join(Trip, Trip.id == TripMember.trip_id)
                .where(
                    TripMember.trip_id == trip_id,
                    TripMember.user_id == user_id,
                    TripMember.status == MembershipStatus.ACTIVE.value,
                    Trip.deleted_at.is_(None),
                )
            )
            is not None
        )
