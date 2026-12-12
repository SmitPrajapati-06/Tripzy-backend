"""What has changed for one person? For browsers without a live connection.

``snapshot`` gives every trip of theirs, and their inbox, a short fingerprint.
The browser compares it with the previous one and re-reads only what differs,
so checking every few seconds costs two small queries, not a page of requests.

Everything that happens in a trip is written to ``trip_activities`` in the same
transaction, so "how many entries, and when was the newest" changes exactly
when the trip does. Nothing about the content is revealed.
"""

import hashlib

from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import Session

from app.models import InvitationStatus, MembershipStatus, Notification, Trip, TripActivity, TripInvitation, TripMember, User


def _fingerprint(*parts: object) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


def snapshot(db: Session, user: User) -> dict:
    mine = and_(TripMember.user_id == user.id, TripMember.status == MembershipStatus.ACTIVE.value)
    activity = (
        select(TripActivity.trip_id, func.count().label("entries"), func.max(TripActivity.created_at).label("newest"))
        .where(TripActivity.trip_id.in_(select(TripMember.trip_id).where(mine)))
        .group_by(TripActivity.trip_id)
        .subquery()
    )
    rows = db.execute(
        select(Trip.id, Trip.version, Trip.status, TripMember.role, activity.c.entries, activity.c.newest)
        .join(TripMember, and_(TripMember.trip_id == Trip.id, mine))
        .outerjoin(activity, activity.c.trip_id == Trip.id)
        .where(Trip.deleted_at.is_(None))
    ).all()
    invitations = (
        select(func.count())
        .select_from(TripInvitation)
        .where(TripInvitation.email == user.email, TripInvitation.status == InvitationStatus.PENDING.value)
        .scalar_subquery()
    )
    unread = case((Notification.is_read.is_(False), 1), else_=0)
    inbox = db.execute(
        select(func.count(), func.sum(unread), func.max(Notification.created_at), invitations).where(
            Notification.recipient_user_id == user.id, Notification.dismissed_at.is_(None)
        )
    ).one()
    return {"trips": {str(row[0]): _fingerprint(*row[1:]) for row in rows}, "inbox": _fingerprint(*inbox)}
