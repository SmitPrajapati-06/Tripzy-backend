"""Phase 5: server-calculated expense splits.

The split *configuration* is part of the expense (POST / PATCH ``/expenses``),
so an expense and its split can never disagree; there is deliberately no
separate endpoint that accepts shares. These routes read the calculated
result, its revision history, preview a configuration and recalculate.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Query

from app.api.deps import CurrentUser, DbSession
from app.schemas.split import (
    ExpenseSplitRead,
    RecalculateResponse,
    SplitHistoryResponse,
    SplitPreviewRead,
    SplitPreviewRequest,
)
from app.services.split_service import SplitService

router = APIRouter(
    prefix="/trips/{trip_id}/expenses",
    tags=["Expense splits"],
    responses={
        401: {"description": "Not authenticated"},
        403: {"description": "Your trip role does not allow this"},
        404: {"description": "Trip or expense not found, or you are not a member"},
    },
)


@router.post("/split-preview", response_model=SplitPreviewRead, responses={422: {"description": "Invalid split"}})
def preview_split(trip_id: uuid.UUID, body: SplitPreviewRequest, user: CurrentUser, db: DbSession) -> SplitPreviewRead:
    """Calculate a split with the real engine and rules, without saving anything. Admins and members."""
    return SplitService(db).preview(user, trip_id, body)


@router.get("/{expense_id}/split", response_model=ExpenseSplitRead)
def get_split(trip_id: uuid.UUID, expense_id: uuid.UUID, user: CurrentUser, db: DbSession) -> ExpenseSplitRead:
    """The saved, server-calculated split: each person's paid amount, share and per-expense net."""
    return SplitService(db).get_split(user, trip_id, expense_id)


@router.get("/{expense_id}/split-history", response_model=SplitHistoryResponse)
def split_history(
    trip_id: uuid.UUID,
    expense_id: uuid.UUID,
    user: CurrentUser,
    db: DbSession,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> SplitHistoryResponse:
    """Every calculation revision, newest first, with the full result of each."""
    return SplitService(db).history(user, trip_id, expense_id, page=page, page_size=page_size)


@router.post(
    "/{expense_id}/recalculate",
    response_model=RecalculateResponse,
    responses={409: {"description": "Archived trip, or a concurrent recalculation"}},
)
def recalculate_split(trip_id: uuid.UUID, expense_id: uuid.UUID, user: CurrentUser, db: DbSession) -> RecalculateResponse:
    """Recalculate from the saved configuration. Admins: any expense; members: their own.
    Nothing is written when the saved split is already up to date."""
    return SplitService(db).recalculate(user, trip_id, expense_id)
