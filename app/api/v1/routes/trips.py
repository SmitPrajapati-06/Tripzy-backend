import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Query, Response, status

from app.api.deps import CurrentUser, DbSession
from app.core.permissions import ROLE_PERMISSIONS, TripRole
from app.core.trip_covers import TRIP_COVERS
from app.repositories.trip_repository import TripListParams
from app.schemas.trip import (
    TripCoverRead,
    TripCreate,
    TripListResponse,
    TripRead,
    TripRoleRead,
    TripStats,
    TripStatusUpdate,
    TripStatusValue,
    TripUpdate,
)
from app.services.trip_service import TripService

router = APIRouter(
    prefix="/trips",
    tags=["Trips"],
    responses={
        401: {"description": "Not authenticated"},
        403: {"description": "Not allowed for your trip role / email not verified"},
    },
)
covers_router = APIRouter(tags=["Trips"])
roles_router = APIRouter(tags=["Trips"])

TRIP_RESPONSES = {404: {"description": "Trip not found (or you are not a member)"}}
STATE_RESPONSES = {**TRIP_RESPONSES, 409: {"description": "Invalid status transition, archived trip or concurrent update"}}

IdempotencyKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=64,
        pattern=r"^[A-Za-z0-9_\-]+$",
        description="Optional. Retrying with the same key returns the original trip instead of creating a duplicate.",
    ),
]


def _list_params(
    statuses: list[TripStatusValue] | None,
    q: str | None,
    destination: str | None,
    sort: str,
    order: str,
    page: int,
    page_size: int,
    *,
    archived_only: bool = False,
) -> TripListParams:
    return TripListParams(
        statuses=["archived"] if archived_only else (list(dict.fromkeys(statuses)) if statuses else None),
        exclude_archived=not archived_only,
        search=q.strip() or None if q else None,
        destination=destination.strip() or None if destination else None,
        sort=sort,
        order=order,
        page=page,
        page_size=page_size,
    )


SearchQ = Annotated[str | None, Query(max_length=100, description="Case-insensitive search in the trip name")]
DestinationQ = Annotated[str | None, Query(max_length=120, description="Case-insensitive match on destination")]
SortQ = Annotated[Literal["created_at", "start_date", "name"], Query()]
OrderQ = Annotated[Literal["asc", "desc"], Query()]
PageQ = Annotated[int, Query(ge=1, le=10_000)]
PageSizeQ = Annotated[int, Query(ge=1, le=50)]


@router.post(
    "",
    response_model=TripRead,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "Replayed request (same Idempotency-Key)"}, 422: {"description": "Validation error"}},
)
def create_trip(
    body: TripCreate, user: CurrentUser, db: DbSession, response: Response, idempotency_key: IdempotencyKey = None
) -> TripRead:
    """Create a trip. The authenticated user becomes its creator and admin."""
    trip, created = TripService(db).create_trip(user, body, idempotency_key)
    if not created:
        response.status_code = status.HTTP_200_OK
    return trip


@router.get("", response_model=TripListResponse)
def list_trips(
    user: CurrentUser,
    db: DbSession,
    status_filter: Annotated[
        list[TripStatusValue] | None,
        Query(alias="status", description="Repeatable. Default: every status except archived"),
    ] = None,
    q: SearchQ = None,
    destination: DestinationQ = None,
    sort: SortQ = "created_at",
    order: OrderQ = "desc",
    page: PageQ = 1,
    page_size: PageSizeQ = 12,
) -> TripListResponse:
    """Trips you are a member of, paginated. Sort by `created_at` (recent first by
    default), `start_date` or `name`."""
    params = _list_params(status_filter, q, destination, sort, order, page, page_size)
    return TripService(db).list_trips(user, params)


@router.get("/archived", response_model=TripListResponse)
def list_archived_trips(
    user: CurrentUser,
    db: DbSession,
    q: SearchQ = None,
    destination: DestinationQ = None,
    sort: SortQ = "created_at",
    order: OrderQ = "desc",
    page: PageQ = 1,
    page_size: PageSizeQ = 12,
) -> TripListResponse:
    params = _list_params(None, q, destination, sort, order, page, page_size, archived_only=True)
    return TripService(db).list_trips(user, params)


@router.get("/stats", response_model=TripStats)
def trip_stats(user: CurrentUser, db: DbSession) -> TripStats:
    """Count of your trips per status (one grouped query)."""
    return TripService(db).stats(user)


@router.get("/{trip_id}", response_model=TripRead, responses=TRIP_RESPONSES)
def get_trip(trip_id: uuid.UUID, user: CurrentUser, db: DbSession) -> TripRead:
    return TripService(db).get_trip(user, trip_id)


@router.patch("/{trip_id}", response_model=TripRead, responses={**STATE_RESPONSES, 422: {"description": "Validation error"}})
def update_trip(trip_id: uuid.UUID, body: TripUpdate, user: CurrentUser, db: DbSession) -> TripRead:
    """Edit trip details (trip admins). Send the `version` you loaded to get a 409
    instead of overwriting someone else's changes."""
    return TripService(db).update_trip(user, trip_id, body)


@router.patch("/{trip_id}/status", response_model=TripRead, responses=STATE_RESPONSES)
def change_trip_status(trip_id: uuid.UUID, body: TripStatusUpdate, user: CurrentUser, db: DbSession) -> TripRead:
    """Complete an active trip, or reopen a completed one (trip admins)."""
    return TripService(db).change_status(user, trip_id, body.status)


@router.post("/{trip_id}/archive", response_model=TripRead, responses=STATE_RESPONSES)
def archive_trip(trip_id: uuid.UUID, user: CurrentUser, db: DbSession) -> TripRead:
    """Archive a trip (read-only, hidden from the default listing, data kept)."""
    return TripService(db).archive(user, trip_id)


@router.post("/{trip_id}/restore", response_model=TripRead, responses=STATE_RESPONSES)
def restore_trip(trip_id: uuid.UUID, user: CurrentUser, db: DbSession) -> TripRead:
    """Restore an archived trip to the status it had before archiving."""
    return TripService(db).restore(user, trip_id)


@router.delete("/{trip_id}", status_code=status.HTTP_204_NO_CONTENT, responses=TRIP_RESPONSES)
def delete_trip(trip_id: uuid.UUID, user: CurrentUser, db: DbSession) -> Response:
    """Soft-delete a trip (creator only). The trip disappears for everyone, but no
    rows are physically removed, so related financial records stay intact."""
    TripService(db).delete(user, trip_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@covers_router.get("/trip-covers", response_model=list[TripCoverRead])
def list_trip_covers(_: CurrentUser) -> list[TripCoverRead]:
    """The predefined cover gallery (images are bundled with the frontend)."""
    return [TripCoverRead(id=c.id, name=c.name, category=c.category) for c in TRIP_COVERS]


@roles_router.get("/trip-roles", response_model=list[TripRoleRead])
def list_trip_roles(_: CurrentUser) -> list[TripRoleRead]:
    """What each trip role may do: the same policy every request is checked against."""
    return [
        TripRoleRead(role=role.value, permissions=sorted(ROLE_PERMISSIONS[role]))
        for role in (TripRole.ADMIN, TripRole.MEMBER, TripRole.VIEWER)
    ]
