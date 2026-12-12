"""Phase 6: trip balances, settlement suggestions and settlements.

Every number is calculated by the server from saved expense splits and
confirmed settlements. Tripzy records payments people report; it does not
move money or verify bank / UPI transfers.
"""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Header, Query, Response, status

from app.api.deps import CurrentUser, DbSession
from app.schemas.settlement import (
    SettlementCancel,
    SettlementCreate,
    SettlementDisplayStatus,
    SettlementListQuery,
    SettlementListResponse,
    SettlementRead,
    SettlementReject,
    SettlementSortValue,
    SettlementSuggestionsRead,
    TripBalancesRead,
)
from app.services.settlement_service import SettlementService

router = APIRouter(
    prefix="/trips/{trip_id}",
    tags=["Balances & settlements"],
    responses={
        401: {"description": "Not authenticated"},
        403: {"description": "Your trip role does not allow this"},
        404: {"description": "Trip or payment not found, or you are not a member"},
    },
)

IdempotencyKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=64,
        pattern=r"^[A-Za-z0-9_\-]+$",
        description="Optional. Retrying with the same key returns the original payment instead of a duplicate.",
    ),
]
WRITE_RESPONSES = {
    409: {"description": "Archived trip, payment no longer pending, or balances inconsistent"},
    422: {"description": "Invalid payment"},
}


@router.get("/balances", response_model=TripBalancesRead)
def trip_balances(trip_id: uuid.UUID, user: CurrentUser, db: DbSession) -> TripBalancesRead:
    """Every person's paid, share, net and adjusted balance, plus an integrity check. All roles."""
    return SettlementService(db).balances(user, trip_id)


@router.get(
    "/settlement-recommendations",
    response_model=SettlementSuggestionsRead,
    responses={409: {"description": "Balances inconsistent: recalculate the affected expense splits"}},
)
def settlement_recommendations(trip_id: uuid.UUID, user: CurrentUser, db: DbSession) -> SettlementSuggestionsRead:
    """Suggested payments that settle every balance (at most people-who-owe + people-owed - 1). All roles."""
    return SettlementService(db).suggestions(user, trip_id)


@router.get("/settlements", response_model=SettlementListResponse)
def list_settlements(
    trip_id: uuid.UUID,
    user: CurrentUser,
    db: DbSession,
    q: Annotated[str | None, Query(max_length=100)] = None,
    member_id: uuid.UUID | None = None,
    payer_id: uuid.UUID | None = None,
    receiver_id: uuid.UUID | None = None,
    status_filter: Annotated[list[SettlementDisplayStatus] | None, Query(alias="status")] = None,
    date_from: date | None = None,
    date_to: date | None = None,
    sort: SettlementSortValue = "newest",
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> SettlementListResponse:
    """Payment history with search, filters (member, status, date in UTC) and sorting. All roles."""
    query = SettlementListQuery(
        q=q.strip() if q and q.strip() else None,
        member_id=member_id,
        payer_id=payer_id,
        receiver_id=receiver_id,
        statuses=status_filter,
        date_from=date_from,
        date_to=date_to,
        sort=sort,
        page=page,
        page_size=page_size,
    )
    return SettlementService(db).list(user, trip_id, query)


@router.post(
    "/settlements",
    response_model=SettlementRead,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "Replayed request (same Idempotency-Key)"}, **WRITE_RESPONSES},
)
def create_settlement(
    trip_id: uuid.UUID,
    body: SettlementCreate,
    user: CurrentUser,
    db: DbSession,
    response: Response,
    idempotency_key: IdempotencyKey = None,
) -> SettlementRead:
    """Admins and members. As the payer: reported, pending until the receiver confirms.
    As the receiver: recorded and confirmed at once."""
    outcome = SettlementService(db).create(user, trip_id, body, idempotency_key)
    if not outcome.created:
        response.status_code = status.HTTP_200_OK
    return outcome.settlement


@router.get("/settlements/{settlement_id}", response_model=SettlementRead)
def get_settlement(trip_id: uuid.UUID, settlement_id: uuid.UUID, user: CurrentUser, db: DbSession) -> SettlementRead:
    return SettlementService(db).get(user, trip_id, settlement_id)


@router.post("/settlements/{settlement_id}/confirm", response_model=SettlementRead, responses=WRITE_RESPONSES)
def confirm_settlement(
    trip_id: uuid.UUID, settlement_id: uuid.UUID, user: CurrentUser, db: DbSession
) -> SettlementRead:
    """The receiver confirms they got the money. Only then does it change balances."""
    return SettlementService(db).confirm(user, trip_id, settlement_id).settlement


@router.post("/settlements/{settlement_id}/reject", response_model=SettlementRead, responses=WRITE_RESPONSES)
def reject_settlement(
    trip_id: uuid.UUID,
    settlement_id: uuid.UUID,
    body: SettlementReject,
    user: CurrentUser,
    db: DbSession,
) -> SettlementRead:
    """The receiver says they didn't get it (a reason is required). The record is kept."""
    return SettlementService(db).reject(user, trip_id, settlement_id, body).settlement


@router.post("/settlements/{settlement_id}/cancel", response_model=SettlementRead, responses=WRITE_RESPONSES)
def cancel_settlement(
    trip_id: uuid.UUID,
    settlement_id: uuid.UUID,
    user: CurrentUser,
    db: DbSession,
    body: SettlementCancel | None = None,
) -> SettlementRead:
    """Pending: its payer or a trip admin cancels it. Confirmed: only the receiver can reverse it, with a reason."""
    return SettlementService(db).cancel(user, trip_id, settlement_id, body or SettlementCancel()).settlement
