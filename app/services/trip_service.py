"""Trip business logic.

Status model
------------
``upcoming``  start date in the future.
``active``    start date reached. UPCOMING -> ACTIVE happens automatically by
              date (applied whenever trips are read; no background job needed).
``completed`` set manually by a trip admin, only from ``active``.
              *Reopen*: an admin may move a completed trip back; the server
              picks ``upcoming``/``active`` from the dates. End dates passing
              never auto-complete or auto-archive a trip.
``archived``  explicit, from any other status; read-only. *Restore* returns the
              trip to the status it had before archiving (date-adjusted for
              upcoming/active).

Editing the dates of an upcoming/active trip re-derives which of the two it is.

Authorization
-------------
Access goes through ``trip_members``: non-members get **404** (trip existence
is not revealed). Members need the role permission for each action; deleting
additionally requires being the trip's creator.

Deletion
--------
Soft delete only (``deleted_at``/``deleted_by``). Rows stay in the database so
future expense/settlement history is never destroyed by a cascade.
"""

import math
import uuid
from datetime import UTC, date, datetime
from typing import Any

from fastapi import status as http_status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.core.exceptions import AppError, Conflict
from app.core.permissions import TripPermission, TripRole, ensure_trip_permission, permissions_for
from app.db.types import utcnow
from app.models import ActivityAction, Trip, TripMember, TripStatus, User
from app.repositories.trip_repository import TripListParams, TripRepository, TripRow
from app.schemas.trip import TripCreate, TripListResponse, TripRead, TripStats, TripUpdate
from app.services.activity_service import ActivityService
from app.services.notification_events import Notifier

ACTIVE_STATES = {TripStatus.UPCOMING.value, TripStatus.ACTIVE.value}


class TripNotFound(AppError):
    status_code = http_status.HTTP_404_NOT_FOUND
    code = "trip_not_found"
    message = "Trip not found."


class InvalidStatusTransition(Conflict):
    code = "invalid_status_transition"


class TripArchived(Conflict):
    code = "trip_archived"
    message = "Archived trips are read-only. Restore the trip to edit it."


class StaleTrip(Conflict):
    code = "trip_modified"
    message = "This trip was changed by someone else. Reload it and try again."


# What the activity history records of a trip.
def audit_snapshot(trip: Trip) -> dict[str, Any]:
    budget = trip.estimated_budget
    return {
        "name": trip.name,
        "destination": trip.destination,
        "description": trip.description,
        "cover_id": trip.cover_id,
        "start_date": trip.start_date,
        "end_date": trip.end_date,
        "estimated_budget_minor": int(budget * 100) if budget is not None else None,
        "currency": trip.currency,
        "status": trip.status,
    }


def today_utc() -> date:
    return datetime.now(UTC).date()


def status_for_dates(start_date: date, today: date) -> str:
    return TripStatus.UPCOMING.value if start_date > today else TripStatus.ACTIVE.value


def to_read(row: TripRow, user_id: uuid.UUID) -> TripRead:
    trip = row.trip
    perms = permissions_for(row.role)
    visible = sorted(p.value for p in perms if p != TripPermission.DELETE_TRIP)
    if TripPermission.DELETE_TRIP in perms and trip.created_by == user_id:
        visible.append(TripPermission.DELETE_TRIP.value)
    return TripRead(
        id=trip.id,
        name=trip.name,
        destination=trip.destination,
        description=trip.description,
        cover_id=trip.cover_id,
        start_date=trip.start_date,
        end_date=trip.end_date,
        estimated_budget=trip.estimated_budget,
        currency=trip.currency,
        status=trip.status,
        created_by=trip.creator,
        created_at=trip.created_at,
        updated_at=trip.updated_at,
        completed_at=trip.completed_at,
        archived_at=trip.archived_at,
        version=trip.version,
        member_count=row.member_count,
        my_role=row.role,
        permissions=visible,
    )


class TripService:
    def __init__(self, db: Session, today: date | None = None) -> None:
        self.db = db
        self.trips = TripRepository(db)
        self.today = today or today_utc()
        self.notifier = Notifier(db)

    # --- Helpers -----------------------------------------------------------------

    def _load(self, user: User, trip_id: uuid.UUID, *, for_update: bool = False) -> TripRow:
        if self.trips.promote_started(self.today, trip_id=trip_id):
            self.db.commit()
        row = self.trips.get_for_user(trip_id, user.id, for_update=for_update)
        if row is None:
            raise TripNotFound()
        return row

    def _authorize(self, row: TripRow, permission: TripPermission) -> None:
        ensure_trip_permission(row.role, permission)

    def _log(
        self,
        trip: Trip,
        user: User,
        action: ActivityAction,
        *,
        old: dict[str, Any] | None = None,
        new: dict[str, Any] | None = None,
        key: str | None = None,
    ) -> None:
        ActivityService(self.db).create_activity(
            action, actor_id=user.id, trip_id=trip.id, entity_id=trip.id, entity_name=trip.name,
            old=old, new=new, details={"currency": trip.currency}, key=key,
        )

    def _commit(self) -> None:
        try:
            self.db.commit()
        except StaleDataError as exc:  # concurrent modification detected by version_id_col
            self.db.rollback()
            raise StaleTrip() from exc

    def _reload(self, user: User, trip_id: uuid.UUID) -> TripRead:
        row = self.trips.get_for_user(trip_id, user.id)
        if row is None:  # pragma: no cover - just written
            raise TripNotFound()
        return to_read(row, user.id)

    # --- Queries -------------------------------------------------------------------

    def list_trips(self, user: User, params: TripListParams) -> TripListResponse:
        if self.trips.promote_started(self.today, user_id=user.id):
            self.db.commit()
        rows, total = self.trips.list_for_user(user.id, params)
        return TripListResponse(
            items=[to_read(row, user.id) for row in rows],
            total=total,
            page=params.page,
            page_size=params.page_size,
            pages=math.ceil(total / params.page_size) if total else 0,
        )

    def stats(self, user: User) -> TripStats:
        if self.trips.promote_started(self.today, user_id=user.id):
            self.db.commit()
        counts = self.trips.status_counts(user.id)
        result = TripStats(**{k: v for k, v in counts.items() if k in TripStats.model_fields})
        result.total = result.upcoming + result.active + result.completed
        return result

    def get_trip(self, user: User, trip_id: uuid.UUID) -> TripRead:
        return to_read(self._load(user, trip_id), user.id)

    # --- Create ----------------------------------------------------------------------

    def create_trip(self, user: User, data: TripCreate, client_request_id: str | None = None) -> tuple[TripRead, bool]:
        """Return ``(trip, created)``. Replaying the same ``client_request_id``
        returns the trip created by the first request instead of a duplicate."""
        if client_request_id:
            existing = self.trips.find_by_request_id(user.id, client_request_id)
            if existing is not None:
                if existing.deleted_at is not None:
                    raise Conflict("This request was already used for a trip that has since been deleted.")
                return self._reload(user, existing.id), False

        trip = Trip(
            name=data.name,
            destination=data.destination,
            description=data.description,
            cover_id=data.cover_id,
            start_date=data.start_date,
            end_date=data.end_date,
            estimated_budget=data.estimated_budget,
            currency=data.currency,
            status=status_for_dates(data.start_date, self.today),
            created_by=user.id,  # always the authenticated user, never client-supplied
            client_request_id=client_request_id,
        )
        self.db.add(trip)
        try:
            self.db.flush()
            self.db.add(TripMember(trip_id=trip.id, user_id=user.id, role=TripRole.ADMIN.value))
            self._log(trip, user, ActivityAction.TRIP_CREATED, new=audit_snapshot(trip), key=f"trip_created:{trip.id}")
            self.notifier.trip_created(trip, user)
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            if client_request_id:  # lost a race with an identical concurrent request
                existing = self.trips.find_by_request_id(user.id, client_request_id)
                if existing is not None:
                    return self._reload(user, existing.id), False
            raise Conflict("The trip could not be saved. Please try again.") from exc
        return self._reload(user, trip.id), True

    # --- Update ----------------------------------------------------------------------

    def update_trip(self, user: User, trip_id: uuid.UUID, data: TripUpdate) -> TripRead:
        row = self._load(user, trip_id, for_update=True)
        self._authorize(row, TripPermission.MANAGE_TRIP_SETTINGS)
        trip = row.trip
        if trip.status == TripStatus.ARCHIVED.value:
            raise TripArchived()
        if data.version is not None and data.version != trip.version:
            raise StaleTrip()

        fields = data.model_fields_set - {"version"}
        start = data.start_date if "start_date" in fields else trip.start_date
        end = data.end_date if "end_date" in fields else trip.end_date
        if end < start:
            raise AppError(
                "End date cannot be earlier than the start date",
                code="validation_error",
                status_code=http_status.HTTP_422_UNPROCESSABLE_CONTENT,
                details=[{"field": "end_date", "message": "End date cannot be earlier than the start date"}],
            )
        changed = {field for field in fields if getattr(trip, field) != getattr(data, field)}
        before = audit_snapshot(trip)
        for field in fields:
            setattr(trip, field, getattr(data, field))
        if trip.status in ACTIVE_STATES:
            trip.status = status_for_dates(trip.start_date, self.today)
        if changed:
            self._log(trip, user, ActivityAction.TRIP_UPDATED, old=before, new=audit_snapshot(trip))
            self.notifier.trip_changed(trip, user, "updated", changed)
        self._commit()
        return self._reload(user, trip_id)

    # --- Status ------------------------------------------------------------------------

    def change_status(self, user: User, trip_id: uuid.UUID, target: str) -> TripRead:
        row = self._load(user, trip_id, for_update=True)
        self._authorize(row, TripPermission.MANAGE_TRIP_SETTINGS)
        trip = row.trip
        current = trip.status

        if current == TripStatus.ARCHIVED.value:
            raise TripArchived("Archived trips must be restored before changing their status.")
        if target == TripStatus.COMPLETED.value:
            if current == TripStatus.COMPLETED.value:
                raise InvalidStatusTransition("This trip is already completed.")
            if current != TripStatus.ACTIVE.value:
                raise InvalidStatusTransition("Only an active trip can be marked as completed.")
            trip.status = TripStatus.COMPLETED.value
            trip.completed_at = utcnow()
        else:  # reopen: "active" or "upcoming"
            if current != TripStatus.COMPLETED.value:
                raise InvalidStatusTransition(
                    "Upcoming trips become active automatically on their start date; only completed trips can be reopened."
                )
            trip.status = status_for_dates(trip.start_date, self.today)
            trip.completed_at = None
        self._log(
            trip, user,
            ActivityAction.TRIP_COMPLETED if target == TripStatus.COMPLETED.value else ActivityAction.TRIP_REOPENED,
            old={"status": current}, new={"status": trip.status},
        )
        self.notifier.trip_changed(trip, user, "completed" if target == TripStatus.COMPLETED.value else "reopened")
        self._commit()
        return self._reload(user, trip_id)

    def archive(self, user: User, trip_id: uuid.UUID) -> TripRead:
        row = self._load(user, trip_id, for_update=True)
        self._authorize(row, TripPermission.MANAGE_TRIP_SETTINGS)
        trip = row.trip
        if trip.status == TripStatus.ARCHIVED.value:
            raise InvalidStatusTransition("This trip is already archived.")
        trip.status_before_archive = trip.status
        trip.status = TripStatus.ARCHIVED.value
        trip.archived_at = utcnow()
        self._log(
            trip, user, ActivityAction.TRIP_ARCHIVED,
            old={"status": trip.status_before_archive}, new={"status": trip.status},
        )
        self.notifier.trip_changed(trip, user, "archived")
        self._commit()
        return self._reload(user, trip_id)

    def restore(self, user: User, trip_id: uuid.UUID) -> TripRead:
        row = self._load(user, trip_id, for_update=True)
        self._authorize(row, TripPermission.MANAGE_TRIP_SETTINGS)
        trip = row.trip
        if trip.status != TripStatus.ARCHIVED.value:
            raise InvalidStatusTransition("Only archived trips can be restored.")
        previous = trip.status_before_archive or TripStatus.UPCOMING.value
        if previous in ACTIVE_STATES:
            previous = status_for_dates(trip.start_date, self.today)
        trip.status = previous
        trip.status_before_archive = None
        trip.archived_at = None
        self._log(
            trip, user, ActivityAction.TRIP_RESTORED,
            old={"status": TripStatus.ARCHIVED.value}, new={"status": trip.status},
        )
        self.notifier.trip_changed(trip, user, "restored")
        self._commit()
        return self._reload(user, trip_id)

    # --- Delete ---------------------------------------------------------------------------

    def delete(self, user: User, trip_id: uuid.UUID) -> None:
        row = self._load(user, trip_id, for_update=True)
        self._authorize(row, TripPermission.DELETE_TRIP)
        if row.trip.created_by != user.id:
            raise AppError(
                "Only the trip's creator can delete it.", code="permission_denied", status_code=http_status.HTTP_403_FORBIDDEN
            )
        row.trip.deleted_at = utcnow()
        row.trip.deleted_by = user.id
        self._log(row.trip, user, ActivityAction.TRIP_DELETED, key=f"trip_deleted:{row.trip.id}")
        self.notifier.trip_changed(row.trip, user, "deleted")
        self._commit()
