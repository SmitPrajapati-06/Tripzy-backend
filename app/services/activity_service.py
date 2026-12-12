"""The activity history: the only place entries are written, and where they are read.

Writing
-------
Business services call :meth:`ActivityService.create_activity` (or the bulk
form) inside their own transaction, just before committing. Nothing here
commits or swallows errors: the change and its history are saved together or
not at all. Entries are never edited or deleted; a correction is a new entry.

It is independent of notifications: neither reads the other's tables.

Reading: who may see what
-------------------------
* A trip's history: its **active** members, whatever their role. Anyone else,
  including people who left or were removed, gets 404, like for the trip itself.
* Account entries: only the account's owner.
* After losing access, a person still sees two kinds of entry, both their own
  doing: that they left a trip, and that they deleted one. Without its values.
* An invitee's address is only shown to the trip's admins.
"""

import base64
import binascii
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import status as http_status
from sqlalchemy import Select, and_, exists, or_, select
from sqlalchemy.orm import Session

from app.core.exceptions import AppError
from app.core.permissions import TripPermission, ensure_trip_permission, has_trip_permission
from app.db.types import utcnow
from app.models import (
    ActivityAction,
    ActivityCategory,
    Expense,
    ExpenseStatus,
    MembershipStatus,
    Trip,
    TripActivity,
    TripMember,
    User,
)
from app.realtime import events
from app.repositories.trip_repository import TripRepository, escape_like
from app.schemas.activity import (
    ActivityChange,
    ActivityDetail,
    ActivityEntity,
    ActivityItem,
    ActivityPage,
    ActivityPerson,
    ActivityTripRef,
)
from app.services.activity_text import describe

ACTIVE = MembershipStatus.ACTIVE.value
ACCOUNT = ActivityCategory.ACCOUNT.value
# Still visible to the person who did it once the trip isn't.
FAREWELLS = (ActivityAction.TRIP_DELETED.value, ActivityAction.MEMBER_LEFT.value)
MAX_TEXT = 200
_FORBIDDEN = re.compile(r"password|token|secret|hash|jwt|credential", re.IGNORECASE)
_CORRELATION = "activity_correlation_id"


class ActivityNotFound(AppError):
    status_code = http_status.HTTP_404_NOT_FOUND
    code = "activity_not_found"
    message = "Activity not found."


class ActivityFilterInvalid(AppError):
    status_code = http_status.HTTP_422_UNPROCESSABLE_CONTENT
    code = "validation_error"

    def __init__(self, name: str, message: str) -> None:
        super().__init__(message, details=[{"field": name, "message": message}])


@dataclass
class ActivityDraft:
    action: ActivityAction
    actor_id: uuid.UUID | None
    trip_id: uuid.UUID | None = None
    target_user_id: uuid.UUID | None = None
    entity_type: str | None = None  # default: the category
    entity_id: uuid.UUID | None = None
    entity_name: str | None = None
    old: Mapping[str, Any] | None = None
    new: Mapping[str, Any] | None = None
    details: Mapping[str, Any] = field(default_factory=dict)
    invitation_id: uuid.UUID | None = None
    expense_id: uuid.UUID | None = None
    settlement_id: uuid.UUID | None = None
    key: str | None = None  # idempotency: a second entry with the same key isn't written


@dataclass
class ActivityQuery:
    category: str | None = None
    action: str | None = None
    member_id: uuid.UUID | None = None
    search: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    timezone: str = "UTC"
    oldest_first: bool = False
    cursor: str | None = None
    limit: int = 30


# --- Values -------------------------------------------------------------------------------------


def _plain(value: Any) -> Any:
    """JSON-safe, secret-free copy; long text is shortened."""
    if isinstance(value, Mapping):
        if bad := next((k for k in value if _FORBIDDEN.search(str(k))), None):
            raise ValueError(f"{bad!r} must not be recorded in the activity history")
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, (uuid.UUID, Decimal)):
        return str(value)
    if isinstance(value, str) and len(value) > MAX_TEXT:
        return value[: MAX_TEXT - 1] + "…"
    return value


def changed_values(
    old: Mapping[str, Any] | None, new: Mapping[str, Any] | None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Keep only what differs. One side missing: the thing was created or deleted."""
    old_out, new_out = dict(old or {}), dict(new or {})
    if old and new:
        same = {k for k in old_out.keys() & new_out.keys() if old_out[k] == new_out[k]}
        old_out = {k: v for k, v in old_out.items() if k not in same}
        new_out = {k: v for k, v in new_out.items() if k not in same}
    else:  # created/deleted: empty fields say nothing
        old_out = {k: v for k, v in old_out.items() if v not in (None, "", [])}
        new_out = {k: v for k, v in new_out.items() if v not in (None, "", [])}
    return _plain(old_out) or None, _plain(new_out) or None


def _encode_cursor(entry: TripActivity, oldest_first: bool) -> str:
    raw = f"{'a' if oldest_first else 'd'}|{entry.created_at.astimezone(UTC).isoformat()}|{entry.id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str, oldest_first: bool) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        direction, at, entry_id = raw.split("|")
        moment = datetime.fromisoformat(at)
        if direction != ("a" if oldest_first else "d") or moment.tzinfo is None:
            raise ValueError
        return moment.astimezone(UTC), uuid.UUID(entry_id)
    except (ValueError, OverflowError, binascii.Error) as exc:
        raise ActivityFilterInvalid("cursor", "This page link is no longer valid. Start from the first page.") from exc


class ActivityService:
    def __init__(self, db: Session) -> None:
        self.db = db

    # --- Writing ------------------------------------------------------------------------------

    def create_activity(self, action: ActivityAction, *, actor_id: uuid.UUID | None, **fields: Any) -> TripActivity:
        return self.create_bulk_activities([ActivityDraft(action=action, actor_id=actor_id, **fields)])[0]

    def account(
        self,
        user: User,
        action: ActivityAction,
        *,
        system: bool = False,
        old: Mapping[str, Any] | None = None,
        new: Mapping[str, Any] | None = None,
        key: str | None = None,
    ) -> TripActivity:
        return self.create_activity(
            action, actor_id=None if system else user.id, target_user_id=user.id, entity_id=user.id, old=old, new=new, key=key
        )

    def create_bulk_activities(self, drafts: Iterable[ActivityDraft]) -> list[TripActivity]:
        """Add entries to the caller's transaction, and tell open screens once it commits."""
        correlation = self.db.info.setdefault(_CORRELATION, uuid.uuid4())  # one session per request
        entries = []
        for d in drafts:
            if d.key and (existing := self._with_key(d.key)):
                entries.append(existing)
                continue
            category = d.action.category
            actor = self.db.get(User, d.actor_id) if d.actor_id else None
            target = self.db.get(User, d.target_user_id) if d.target_user_id else None
            old, new = changed_values(d.old, d.new)
            details = {k: v for k, v in _plain(d.details).items() if v is not None}
            entry = TripActivity(
                id=uuid.uuid4(),
                trip_id=d.trip_id,
                category=category.value,
                action=d.action.value,
                actor_id=d.actor_id,
                actor_name=actor.full_name if actor else None,
                actor_avatar_id=actor.avatar_id if actor else None,
                target_user_id=d.target_user_id,
                target_name=target.full_name if target else None,
                entity_type=d.entity_type or category.value,
                entity_id=d.entity_id,
                entity_name=d.entity_name[:200] if d.entity_name else None,
                invitation_id=d.invitation_id,
                expense_id=d.expense_id,
                settlement_id=d.settlement_id,
                description=describe(
                    d.action,
                    target=target.full_name if target else None,
                    entity=d.entity_name,
                    details=details,
                    changed={**(old or {}), **(new or {})},
                )[:500],
                old_values=old,
                new_values=new,
                details=details,
                correlation_id=correlation,
                idempotency_key=d.key,
                created_at=utcnow(),
            )
            self.db.add(entry)
            self._announce(entry)
            entries.append(entry)
        return entries

    def _with_key(self, key: str) -> TripActivity | None:
        for pending in self.db.new:  # added earlier in this transaction
            if isinstance(pending, TripActivity) and pending.idempotency_key == key:
                return pending
        return self.db.scalar(select(TripActivity).where(TripActivity.idempotency_key == key))

    def _announce(self, entry: TripActivity) -> None:
        """``activity.created``: ids only; whoever hears it asks the API, which checks access."""
        if entry.action == ActivityAction.TRIP_DELETED.value:
            return  # nobody can open it any more
        if entry.trip_id is None:
            users: Iterable[uuid.UUID] = [entry.target_user_id]
        else:
            users = self.db.scalars(
                select(TripMember.user_id).where(TripMember.trip_id == entry.trip_id, TripMember.status == ACTIVE)
            ).all()
        events.emit(
            self.db,
            events.ACTIVITY_CREATED,
            {
                "activity_id": str(entry.id),
                "trip_id": str(entry.trip_id) if entry.trip_id else None,
                "category": entry.category,
                "action_type": entry.action,
                "created_at": entry.created_at.isoformat(),
            },
            users,
            trip_scope=entry.trip_id,
        )

    # --- Access --------------------------------------------------------------------------------

    @staticmethod
    def _visible(user: User):
        """SQL form of the access rules (see the module docstring)."""
        member_now = exists().where(
            TripMember.trip_id == TripActivity.trip_id,
            TripMember.user_id == user.id,
            TripMember.status == ACTIVE,
            Trip.id == TripActivity.trip_id,
            Trip.deleted_at.is_(None),
        )
        return or_(
            and_(TripActivity.trip_id.is_(None), TripActivity.target_user_id == user.id),
            member_now,
            and_(TripActivity.actor_id == user.id, TripActivity.action.in_(FAREWELLS)),
        )

    def validate_activity_access(self, user: User, activity_id: uuid.UUID) -> TripActivity:
        """The entry, or 404 whether it doesn't exist or isn't this user's to see."""
        entry = self.db.scalar(select(TripActivity).where(TripActivity.id == activity_id, self._visible(user)))
        if entry is None:
            raise ActivityNotFound()
        return entry

    # --- Reading -------------------------------------------------------------------------------

    def get_trip_activities(self, user: User, trip_id: uuid.UUID, query: ActivityQuery) -> ActivityPage:
        row = TripRepository(self.db).get_for_user(trip_id, user.id)
        if row is None:
            from app.services.trip_service import TripNotFound

            raise TripNotFound()
        ensure_trip_permission(row.role, TripPermission.VIEW_ACTIVITY)
        return self._page(select(TripActivity).where(TripActivity.trip_id == trip_id), query, user)

    def get_user_activities(self, user: User, query: ActivityQuery) -> ActivityPage:
        """What the user did (where they may still see it), and what happened to their account."""
        mine = or_(
            TripActivity.actor_id == user.id,
            and_(TripActivity.trip_id.is_(None), TripActivity.target_user_id == user.id),
        )
        return self._page(select(TripActivity).where(mine, self._visible(user)), query, user)

    def get_activity_details(self, user: User, activity_id: uuid.UUID) -> ActivityDetail:
        entry = self.validate_activity_access(user, activity_id)
        item = self.serialize_activity([entry], user)[0]
        return ActivityDetail(**item.model_dump(), correlation_id=entry.correlation_id)

    @staticmethod
    def _days(q: ActivityQuery) -> tuple[datetime | None, datetime | None]:
        """The date filter as [start, end) in UTC."""
        if q.date_from and q.date_to and q.date_from > q.date_to:
            raise ActivityFilterInvalid("date_to", "The end date can't be before the start date.")
        try:
            zone = ZoneInfo(q.timezone)
        except (ValueError, OSError, KeyError) as exc:  # ZoneInfoNotFoundError is a KeyError
            raise ActivityFilterInvalid("timezone", "Unknown time zone.") from exc
        for name, day in (("date_from", q.date_from), ("date_to", q.date_to)):
            if day and not 1970 <= day.year <= 9000:
                raise ActivityFilterInvalid(name, "This date is out of range.")

        def start_of(day: date) -> datetime:
            return datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)

        return (
            start_of(q.date_from) if q.date_from else None,
            start_of(q.date_to + timedelta(days=1)) if q.date_to else None,
        )

    def _page(self, stmt: Select, q: ActivityQuery, user: User) -> ActivityPage:
        if q.category:
            stmt = stmt.where(TripActivity.category == q.category)
        if q.action:
            stmt = stmt.where(TripActivity.action == q.action)
        if q.member_id:  # what they did and what was done to them
            stmt = stmt.where(or_(TripActivity.actor_id == q.member_id, TripActivity.target_user_id == q.member_id))
        start, end = self._days(q)
        if start:
            stmt = stmt.where(TripActivity.created_at >= start)
        if end:
            stmt = stmt.where(TripActivity.created_at < end)
        if q.search and q.search.strip():
            pattern = f"%{escape_like(q.search.strip())}%"
            columns = (TripActivity.description, TripActivity.entity_name, TripActivity.actor_name, TripActivity.target_name)
            stmt = stmt.where(or_(*(c.ilike(pattern, escape="\\") for c in columns)))

        # Keyset pagination: new entries never shift a page, and the id breaks ties.
        at, key = TripActivity.created_at, TripActivity.id
        if q.cursor:
            moment, last = _decode_cursor(q.cursor, q.oldest_first)
            if q.oldest_first:
                stmt = stmt.where(or_(at > moment, and_(at == moment, key > last)))
            else:
                stmt = stmt.where(or_(at < moment, and_(at == moment, key < last)))
        order = (at.asc(), key.asc()) if q.oldest_first else (at.desc(), key.desc())
        entries = list(self.db.scalars(stmt.order_by(*order).limit(q.limit + 1)))
        more = len(entries) > q.limit
        entries = entries[: q.limit]
        return ActivityPage(
            items=self.serialize_activity(entries, user),
            next_cursor=_encode_cursor(entries[-1], q.oldest_first) if more else None,
        )

    # --- Serialising ----------------------------------------------------------------------------

    def serialize_activity(self, entries: list[TripActivity], user: User) -> list[ActivityItem]:
        """Entries the caller was already allowed to see. A fixed number of queries."""
        trip_ids = {e.trip_id for e in entries if e.trip_id}
        expense_ids = {e.expense_id for e in entries if e.expense_id}
        trips: dict[uuid.UUID, Trip] = {}
        roles: dict[uuid.UUID, str] = {}
        live_expenses: set[uuid.UUID] = set()
        if trip_ids:
            trips = {t.id: t for t in self.db.scalars(select(Trip).where(Trip.id.in_(trip_ids)))}
            roles = dict(
                self.db.execute(
                    select(TripMember.trip_id, TripMember.role).where(
                        TripMember.trip_id.in_(trip_ids), TripMember.user_id == user.id, TripMember.status == ACTIVE
                    )
                ).all()
            )
        if expense_ids:
            live_expenses = set(
                self.db.scalars(
                    select(Expense.id).where(Expense.id.in_(expense_ids), Expense.status == ExpenseStatus.ACTIVE.value)
                )
            )

        items = []
        for e in entries:
            trip = trips.get(e.trip_id) if e.trip_id else None
            role = roles.get(e.trip_id) if trip and trip.deleted_at is None else None
            current = e.trip_id is None or role is not None  # else: one of the FAREWELLS
            old, new = (e.old_values or {}, e.new_values or {}) if current else ({}, {})
            details = e.details or {}
            is_admin = has_trip_permission(role, TripPermission.MANAGE_MEMBERS)
            items.append(
                ActivityItem(
                    id=e.id,
                    category=e.category,
                    action=e.action,
                    description=e.description,
                    actor=ActivityPerson(id=e.actor_id, full_name=e.actor_name or "Someone", avatar_id=e.actor_avatar_id)
                    if e.actor_id
                    else None,
                    target=ActivityPerson(id=e.target_user_id, full_name=e.target_name or "Someone")
                    if e.target_user_id
                    else None,
                    trip=ActivityTripRef(id=trip.id, name=trip.name) if trip else None,
                    entity=self._entity(e, current, trip, live_expenses),
                    changes=[
                        ActivityChange(field=f, old=old.get(f), new=new.get(f))
                        for f in [*old, *(k for k in new if k not in old)]
                    ],
                    currency=details.get("currency") or (trip.currency if trip else None),
                    reason=details.get("reason") if current else None,
                    invited_email=details.get("email") if is_admin else None,
                    created_at=e.created_at,
                )
            )
        return items

    @staticmethod
    def _entity(e: TripActivity, current: bool, trip: Trip | None, live_expenses: set[uuid.UUID]) -> ActivityEntity:
        deleted = trip is not None and trip.deleted_at is not None
        if e.expense_id and e.expense_id not in live_expenses:
            deleted = True
        url = None
        if e.category == ACCOUNT:
            url = "/profile"
        elif current and not deleted:
            page = {"member": "/members", "settlement": "/settlements", "expense": f"/expenses/{e.expense_id}"}
            url = f"/trips/{e.trip_id}{page.get(e.category, '')}"
        return ActivityEntity(type=e.entity_type, id=e.entity_id, name=e.entity_name, url=url, deleted=deleted)
