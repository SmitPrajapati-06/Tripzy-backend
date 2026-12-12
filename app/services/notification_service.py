"""Notifications: the only place that creates, reads and changes them.

Creating (``create_notification`` / ``create_bulk_notifications``)
    Runs inside the caller's transaction and never commits: a notification
    exists if, and only if, the change it reports was saved. ``INSERT ... ON
    CONFLICT DO NOTHING`` on (recipient, idempotency key) makes repeats
    harmless. Preferences are applied here, so no caller can forget them.

Reading
    Always filtered by the recipient. A notification about a trip is hidden
    while the recipient isn't an active member of it (or the trip is deleted),
    except the few whose point is exactly that. Links are re-checked on every
    read; the destination's own API authorizes again anyway.
"""

import math
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from fastapi import status as http_status
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.orm import Session, joinedload

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.db.types import utcnow
from app.models import (
    CATEGORY_OF,
    VISIBLE_WITHOUT_ACCESS,
    AccountStatus,
    Expense,
    ExpenseStatus,
    InvitationStatus,
    MembershipStatus,
    Notification,
    NotificationCategory,
    NotificationPreference,
    NotificationType,
    Settlement,
    SettlementStatus,
    Trip,
    TripInvitation,
    TripMember,
    User,
)
from app.realtime import events
from app.schemas.membership import UserSummary
from app.schemas.notification import (
    NotificationAction,
    NotificationListResponse,
    NotificationRead,
    NotificationTrip,
    PreferencesRead,
    PreferencesUpdate,
)
from app.services import email_service
from app.services.email_outbox import dialect_insert, queue_email
from app.services.email_service import OutgoingEmail


class NotificationNotFound(AppError):
    status_code = http_status.HTTP_404_NOT_FOUND
    code = "notification_not_found"
    message = "Notification not found."


SWITCHABLE = {
    NotificationCategory.TRIP.value,
    NotificationCategory.EXPENSE.value,
    NotificationCategory.SETTLEMENT.value,
}
DEFAULTS = {
    "in_app_trip": True,
    "in_app_expense": True,
    "in_app_settlement": True,
    "email_trip": False,
    "email_expense": False,
    "email_settlement": True,
}


def clean_text(value: str, limit: int) -> str:
    """Names and titles come from users: drop control/format characters, collapse spaces."""
    value = "".join(" " if unicodedata.category(c).startswith("C") else c for c in value)
    value = " ".join(value.split())
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


@dataclass
class Draft:
    """One notification to create."""

    recipient_id: uuid.UUID
    type: NotificationType
    key: str  # idempotency key: identifies the event for this recipient
    title: str
    message: str
    trip_id: uuid.UUID | None = None
    actor_id: uuid.UUID | None = None
    action_url: str | None = None
    entity_type: str | None = None
    entity_id: uuid.UUID | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    # Replaces the generic notification email (settlements have their own).
    email: Callable[[User], OutgoingEmail] | None = None

    @property
    def category(self) -> str:
        return CATEGORY_OF[self.type].value


def _active_trip_ids(user_id: uuid.UUID):
    return (
        select(TripMember.trip_id)
        .join(Trip, Trip.id == TripMember.trip_id)
        .where(
            TripMember.user_id == user_id,
            TripMember.status == MembershipStatus.ACTIVE.value,
            Trip.deleted_at.is_(None),
        )
    )


class NotificationService:
    def __init__(self, db: Session) -> None:
        self.db = db

    # --- Create -------------------------------------------------------------------------

    def create_notification(self, draft: Draft) -> bool:
        return self.create_bulk_notifications([draft]) == 1

    def create_bulk_notifications(self, drafts: Sequence[Draft]) -> int:
        """Create what the recipients' preferences allow. Returns the number created."""
        drafts = [d for d in drafts if d.recipient_id != d.actor_id]  # never about your own action
        if not drafts:
            return 0
        preferences = self._preferences_of({d.recipient_id for d in drafts})

        def wants(d: Draft, channel: str) -> bool:
            if d.category not in SWITCHABLE:  # invitations and account notices: always in the app
                return channel == "in_app"
            return preferences[d.recipient_id][f"{channel}_{d.category}"]

        in_app = [d for d in drafts if wants(d, "in_app")]
        created = self._insert(in_app) if in_app else 0
        self._queue_emails([d for d in drafts if wants(d, "email")])
        return created

    def _insert(self, drafts: list[Draft]) -> int:
        now = utcnow()
        expires = now + timedelta(days=get_settings().notification_retention_days)
        table = Notification.__table__
        rows = [
            {
                "id": uuid.uuid4(),
                "recipient_user_id": d.recipient_id,
                "trip_id": d.trip_id,
                "actor_user_id": d.actor_id,
                "notification_type": d.type.value,
                "category": d.category,
                "title": clean_text(d.title, 200),
                "message": clean_text(d.message, 500),
                "action_url": d.action_url,
                "entity_type": d.entity_type,
                "entity_id": d.entity_id,
                "metadata": d.meta,
                "is_read": False,
                "created_at": now,
                "expires_at": expires,
                "idempotency_key": d.key[:160],
            }
            for d in drafts
        ]
        inserted = self.db.execute(
            dialect_insert(self.db, table)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["recipient_user_id", "idempotency_key"])
            .returning(table.c.id, table.c.recipient_user_id, table.c.category)
        ).all()
        for row in inserted:
            self.publish_notification_event(row.id, row.recipient_user_id, row.category)
        return len(inserted)

    def publish_notification_event(self, notification_id: uuid.UUID, recipient_id: uuid.UUID, category: str) -> None:
        """Tell the recipient's open sessions (after commit). Ids only."""
        events.emit(
            self.db, events.NOTIFICATION_CREATED, {"id": str(notification_id), "category": category}, [recipient_id]
        )

    def _queue_emails(self, drafts: list[Draft]) -> None:
        if not drafts:
            return
        users = {
            u.id: u
            for u in self.db.scalars(
                select(User).where(
                    User.id.in_({d.recipient_id for d in drafts}), User.status == AccountStatus.ACTIVE.value
                )
            )
        }
        for d in drafts:
            user = users.get(d.recipient_id)
            if user is None:
                continue
            mail = d.email(user) if d.email else email_service.notification_email(
                to=user.email,
                name=user.full_name,
                title=clean_text(d.title, 200),
                message=clean_text(d.message, 500),
                path=d.action_url or "/notifications",
            )
            queue_email(self.db, user.id, d.key, mail)

    # --- Read -----------------------------------------------------------------------------

    @staticmethod
    def _visible(user_id: uuid.UUID) -> list:
        return [
            Notification.recipient_user_id == user_id,
            Notification.dismissed_at.is_(None),
            or_(Notification.expires_at.is_(None), Notification.expires_at > utcnow()),
            or_(
                Notification.trip_id.is_(None),
                Notification.notification_type.in_(VISIBLE_WITHOUT_ACCESS),
                Notification.trip_id.in_(_active_trip_ids(user_id)),
            ),
        ]

    def get_unread_count(self, user_id: uuid.UUID) -> int:
        return (
            self.db.scalar(
                select(func.count(Notification.id)).where(*self._visible(user_id), Notification.is_read.is_(False))
            )
            or 0
        )

    def get_user_notifications(
        self,
        user_id: uuid.UUID,
        *,
        category: str | None = None,
        unread_only: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> NotificationListResponse:
        filters = self._visible(user_id)
        if category:
            filters.append(Notification.category == category)
        if unread_only:
            filters.append(Notification.is_read.is_(False))
        total = self.db.scalar(select(func.count(Notification.id)).where(*filters)) or 0
        rows = self.db.scalars(
            select(Notification)
            .where(*filters)
            .options(joinedload(Notification.actor), joinedload(Notification.trip))
            .order_by(Notification.created_at.desc(), Notification.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        return NotificationListResponse(
            items=self._serialize(user_id, rows),
            total=total,
            page=page,
            page_size=page_size,
            pages=math.ceil(total / page_size) if total else 0,
            unread_count=self.get_unread_count(user_id),
        )

    def get(self, user_id: uuid.UUID, notification_id: uuid.UUID) -> NotificationRead:
        return self._serialize(user_id, [self._load(user_id, notification_id)])[0]

    def _load(self, user_id: uuid.UUID, notification_id: uuid.UUID) -> Notification:
        row = self.db.scalar(
            select(Notification)
            .where(Notification.id == notification_id, *self._visible(user_id))
            .options(joinedload(Notification.actor), joinedload(Notification.trip))
        )
        if row is None:  # the same answer for "doesn't exist" and "someone else's"
            raise NotificationNotFound()
        return row

    def _serialize(self, user_id: uuid.UUID, rows: Sequence[Notification]) -> list[NotificationRead]:
        trip_ids = {n.trip_id for n in rows if n.trip_id}
        accessible: set[uuid.UUID] = (
            set(self.db.scalars(_active_trip_ids(user_id).where(TripMember.trip_id.in_(trip_ids)))) if trip_ids else set()
        )

        def ids(kind: str) -> set[uuid.UUID]:
            return {n.entity_id for n in rows if n.entity_type == kind and n.entity_id}

        live_expenses = self._existing(Expense, ids("expense"), Expense.status == ExpenseStatus.ACTIVE.value)
        open_invitations = self._existing(
            TripInvitation,
            ids("invitation"),
            and_(TripInvitation.status == InvitationStatus.PENDING.value, TripInvitation.expires_at > utcnow()),
        )
        to_confirm = self._existing(
            Settlement,
            ids("settlement"),
            and_(Settlement.status == SettlementStatus.PENDING.value, Settlement.receiver_id == user_id),
        )

        def action(n: Notification) -> NotificationAction | None:
            def opens(label: str, url: str | None) -> NotificationAction | None:
                return NotificationAction(kind="open", label=label, url=url) if url else None

            if n.notification_type == NotificationType.INVITATION_RECEIVED.value:
                if n.entity_id in open_invitations:
                    return NotificationAction(kind="respond_invitation", label="View invitation", url="/dashboard#invitations")
                return opens("Open trip", f"/trips/{n.trip_id}") if n.trip_id in accessible else None
            if n.trip_id is not None and n.trip_id not in accessible:
                return None
            if n.entity_type == "expense":
                if n.entity_id in live_expenses:
                    return opens("View expense", n.action_url)
                return opens("View expenses", f"/trips/{n.trip_id}/expenses")
            if n.entity_type == "settlement":
                if n.entity_id in to_confirm and n.action_url:
                    return NotificationAction(kind="confirm_payment", label="Review payment", url=n.action_url)
                return opens("View payments", n.action_url)
            if n.action_url and n.action_url.endswith("/members"):
                return opens("View members", n.action_url)
            return opens("Open trip" if n.trip_id else "View account", n.action_url)

        return [
            NotificationRead(
                id=n.id,
                type=n.notification_type,
                category=n.category,
                title=n.title,
                message=n.message,
                actor=UserSummary(id=n.actor.id, full_name=n.actor.full_name, avatar_id=n.actor.avatar_id) if n.actor else None,
                trip=self._trip(n, accessible),
                entity_type=n.entity_type,
                entity_id=n.entity_id,
                action=action(n),
                is_read=n.is_read,
                read_at=n.read_at,
                created_at=n.created_at,
            )
            for n in rows
        ]

    @staticmethod
    def _trip(n: Notification, accessible: set[uuid.UUID]) -> NotificationTrip | None:
        if n.trip_id is None:
            return None
        if n.trip_id in accessible:
            return NotificationTrip(id=n.trip_id, name=n.trip.name, accessible=True)
        # No access: only the name known when it happened.
        return NotificationTrip(id=None, name=str((n.meta or {}).get("trip_name", "A trip")), accessible=False)

    def _existing(self, model, wanted: set[uuid.UUID], condition) -> set[uuid.UUID]:
        if not wanted:
            return set()
        return set(self.db.scalars(select(model.id).where(model.id.in_(wanted), condition)))

    # --- Change ---------------------------------------------------------------------------

    def mark_notification_read(self, user_id: uuid.UUID, notification_id: uuid.UUID) -> NotificationRead:
        row = self._load(user_id, notification_id)
        if not row.is_read:
            row.is_read, row.read_at = True, utcnow()
            events.emit(self.db, events.NOTIFICATION_READ, {"id": str(row.id)}, [user_id])
            self.db.commit()
        return self._serialize(user_id, [row])[0]

    def mark_all_notifications_read(self, user_id: uuid.UUID, category: str | None = None) -> int:
        conditions = [Notification.recipient_user_id == user_id]
        if category:
            conditions.append(Notification.category == category)
        changed = self._set_read(conditions)
        if changed:
            events.emit(self.db, events.NOTIFICATION_READ, {"all": True, "category": category}, [user_id])
        self.db.commit()
        return changed

    def dismiss(self, user_id: uuid.UUID, notification_id: uuid.UUID) -> None:
        row = self._load(user_id, notification_id)
        now = utcnow()
        row.dismissed_at = now  # the row is kept, so a retried event can't bring it back
        if not row.is_read:
            row.is_read, row.read_at = True, now
        events.emit(self.db, events.NOTIFICATION_READ, {"id": str(row.id), "dismissed": True}, [user_id])
        self.db.commit()

    def resolve(self, recipient_id: uuid.UUID, kind: NotificationType, entity_id: uuid.UUID) -> None:
        """The recipient dealt with it elsewhere (confirmed the payment, answered
        the invitation): no longer unread. Part of the caller's transaction."""
        changed = self._set_read(
            [
                Notification.recipient_user_id == recipient_id,
                Notification.notification_type == kind.value,
                Notification.entity_id == entity_id,
            ]
        )
        if changed:
            events.emit(self.db, events.NOTIFICATION_READ, {"entity_id": str(entity_id)}, [recipient_id])

    def _set_read(self, conditions: list) -> int:
        return (
            self.db.execute(
                update(Notification)
                .where(*conditions, Notification.is_read.is_(False))
                .values(is_read=True, read_at=utcnow())
                .execution_options(synchronize_session=False)
            ).rowcount
            or 0
        )

    # --- Preferences ------------------------------------------------------------------------

    def _preferences_of(self, user_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, dict[str, bool]]:
        out = {uid: dict(DEFAULTS) for uid in user_ids}
        for row in self.db.scalars(
            select(NotificationPreference)
            .where(NotificationPreference.user_id.in_(list(out)))
            .execution_options(populate_existing=True)
        ):
            out[row.user_id] = {name: getattr(row, name) for name in DEFAULTS}
        return out

    def preferences(self, user_id: uuid.UUID) -> PreferencesRead:
        return PreferencesRead(**self._preferences_of([user_id])[user_id])

    def update_preferences(self, user_id: uuid.UUID, data: PreferencesUpdate) -> PreferencesRead:
        changes: dict[str, Any] = {k: v for k, v in data.model_dump(exclude_unset=True).items() if v is not None}
        if changes:
            changes["updated_at"] = utcnow()
            self.db.execute(
                dialect_insert(self.db, NotificationPreference.__table__)
                .values(user_id=user_id, **{**DEFAULTS, **changes})
                .on_conflict_do_update(index_elements=["user_id"], set_=changes)
            )
            self.db.commit()
        return self.preferences(user_id)

    # --- Housekeeping (daily script) ----------------------------------------------------------

    def delete_expired(self) -> int:
        return (
            self.db.execute(
                delete(Notification)
                .where(Notification.expires_at.is_not(None), Notification.expires_at <= utcnow())
                .execution_options(synchronize_session=False)
            ).rowcount
            or 0
        )
