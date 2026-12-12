import uuid
from dataclasses import dataclass
from datetime import date

from sqlalchemy import Select, and_, func, select, update
from sqlalchemy.orm import Session, joinedload

from app.models import MembershipStatus, Trip, TripMember, TripStatus

ACTIVE = MembershipStatus.ACTIVE.value

SORT_COLUMNS = {
    "created_at": Trip.created_at,
    "start_date": Trip.start_date,
    "name": func.lower(Trip.name),
}


@dataclass
class TripRow:
    """A trip as seen by one user: the trip (creator eagerly loaded), the
    user's role in it and the member count."""

    trip: Trip
    role: str
    member_count: int


@dataclass
class TripListParams:
    statuses: list[str] | None = None
    exclude_archived: bool = True
    search: str | None = None
    destination: str | None = None
    sort: str = "created_at"
    order: str = "desc"
    page: int = 1
    page_size: int = 12


def escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _member_count():
    return (
        select(func.count(TripMember.id))
        .where(TripMember.trip_id == Trip.id, TripMember.status == ACTIVE)
        .correlate(Trip)
        .scalar_subquery()
    )


class TripRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    # --- Visibility: a user only ever sees trips they are an ACTIVE member of --
    # (removed members and members who left lose access immediately).

    def visible(self, user_id: uuid.UUID) -> Select:
        return (
            select(Trip, TripMember.role, _member_count().label("member_count"))
            .join(TripMember, and_(TripMember.trip_id == Trip.id, TripMember.user_id == user_id, TripMember.status == ACTIVE))
            .where(Trip.deleted_at.is_(None))
        )

    def get_for_user(self, trip_id: uuid.UUID, user_id: uuid.UUID, *, for_update: bool = False) -> TripRow | None:
        if for_update:
            # Lock first, read second (PostgreSQL). One query doing both could wait for the
            # lock and then still return the caller's role from before the wait: a role change
            # or removal committed meanwhile would be missed.
            locked = self.db.scalar(
                select(Trip.id)
                .join(TripMember, and_(TripMember.trip_id == Trip.id, TripMember.user_id == user_id, TripMember.status == ACTIVE))
                .where(Trip.id == trip_id, Trip.deleted_at.is_(None))
                .with_for_update(of=Trip)
            )
            if locked is None:
                return None
        stmt = self.visible(user_id).where(Trip.id == trip_id).options(joinedload(Trip.creator, innerjoin=True))
        if for_update:
            stmt = stmt.execution_options(populate_existing=True)
        row = self.db.execute(stmt).first()
        return TripRow(row[0], row[1], row[2]) if row else None

    def find_by_request_id(self, user_id: uuid.UUID, client_request_id: str) -> Trip | None:
        return self.db.scalar(
            select(Trip).where(Trip.created_by == user_id, Trip.client_request_id == client_request_id)
        )

    def list_for_user(self, user_id: uuid.UUID, params: TripListParams) -> tuple[list[TripRow], int]:
        filters = []
        if params.statuses:
            filters.append(Trip.status.in_(params.statuses))
        elif params.exclude_archived:
            filters.append(Trip.status != TripStatus.ARCHIVED.value)
        if params.search:
            filters.append(Trip.name.ilike(f"%{escape_like(params.search)}%", escape="\\"))
        if params.destination:
            filters.append(Trip.destination.ilike(f"%{escape_like(params.destination)}%", escape="\\"))

        base = self.visible(user_id).where(*filters)
        total = self.db.scalar(select(func.count()).select_from(base.with_only_columns(Trip.id).subquery())) or 0

        column = SORT_COLUMNS[params.sort]
        ordering = column.asc() if params.order == "asc" else column.desc()
        stmt = (
            base.options(joinedload(Trip.creator, innerjoin=True))
            .order_by(ordering, Trip.created_at.desc(), Trip.id)
            .offset((params.page - 1) * params.page_size)
            .limit(params.page_size)
        )
        rows = [TripRow(r[0], r[1], r[2]) for r in self.db.execute(stmt).all()]
        return rows, total

    def status_counts(self, user_id: uuid.UUID) -> dict[str, int]:
        stmt = (
            select(Trip.status, func.count(Trip.id))
            .join(TripMember, and_(TripMember.trip_id == Trip.id, TripMember.user_id == user_id, TripMember.status == ACTIVE))
            .where(Trip.deleted_at.is_(None))
            .group_by(Trip.status)
        )
        return {status: count for status, count in self.db.execute(stmt).all()}

    # --- Date-driven status ------------------------------------------------------

    def promote_started(self, today: date, *, user_id: uuid.UUID | None = None, trip_id: uuid.UUID | None = None) -> int:
        """UPCOMING -> ACTIVE for trips whose start date has arrived. One UPDATE,
        scoped to the trips about to be read. Deterministic, so it does not bump
        the optimistic-lock version."""
        stmt = update(Trip).where(
            Trip.status == TripStatus.UPCOMING.value,
            Trip.start_date <= today,
            Trip.deleted_at.is_(None),
        )
        if trip_id is not None:
            stmt = stmt.where(Trip.id == trip_id)
        if user_id is not None:
            stmt = stmt.where(Trip.id.in_(select(TripMember.trip_id).where(TripMember.user_id == user_id, TripMember.status == ACTIVE)))
        result = self.db.execute(
            stmt.values(status=TripStatus.ACTIVE.value).execution_options(synchronize_session=False)
        )
        return result.rowcount or 0
