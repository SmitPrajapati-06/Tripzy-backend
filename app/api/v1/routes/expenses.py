"""Phase 4: trip expenses."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Header, Query, Response, status

from app.api.deps import CurrentUser, DbSession
from app.schemas.expense import (
    CategoryListResponse,
    ExpenseCreate,
    ExpenseHistoryResponse,
    ExpenseListResponse,
    ExpenseRead,
    ExpenseSortValue,
    ExpenseStatusValue,
    ExpenseSummary,
    ExpenseUpdate,
)
from app.services.expense_service import ExpenseListParams, ExpenseService

router = APIRouter(
    prefix="/trips/{trip_id}",
    tags=["Expenses"],
    responses={
        401: {"description": "Not authenticated"},
        403: {"description": "Your trip role does not allow this"},
        404: {"description": "Trip or expense not found, or you are not a member"},
    },
)

IdempotencyKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=64,
        pattern=r"^[A-Za-z0-9_\-]+$",
        description="Optional. Retrying with the same key returns the original expense instead of a duplicate.",
    ),
]
PageQ = Annotated[int, Query(ge=1, le=10_000)]
WRITE_RESPONSES = {
    409: {"description": "Archived trip, or the expense changed since you loaded it (`expense_modified`)"},
    422: {"description": "Validation error (amounts, payers, participants, split, currency, date)"},
}


@router.get("/expense-categories", response_model=CategoryListResponse)
def list_categories(trip_id: uuid.UUID, user: CurrentUser, db: DbSession) -> CategoryListResponse:
    """The predefined expense categories, in display order."""
    return ExpenseService(db).categories(user, trip_id)


@router.get("/expenses", response_model=ExpenseListResponse)
def list_expenses(
    trip_id: uuid.UUID,
    user: CurrentUser,
    db: DbSession,
    q: Annotated[str | None, Query(max_length=100, description="Title, notes, payer name or category")] = None,
    category: Annotated[list[str] | None, Query(max_length=12, description="Category id; repeat for several")] = None,
    paid_by: Annotated[uuid.UUID | None, Query(description="User id of a payer")] = None,
    participant: Annotated[uuid.UUID | None, Query(description="User id of a participant")] = None,
    created_by: Annotated[uuid.UUID | None, Query(description="User id of the person who added it")] = None,
    date_from: Annotated[date | None, Query()] = None,
    date_to: Annotated[date | None, Query()] = None,
    sort: Annotated[ExpenseSortValue, Query()] = "newest",
    status_filter: Annotated[ExpenseStatusValue, Query(alias="status", description="`deleted` is admin-only")] = "active",
    page: PageQ = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ExpenseListResponse:
    """Search, filter, sort and paginate the trip's expenses. Every filter combines (AND)."""
    params = ExpenseListParams(
        q=q.strip() or None if q else None,
        categories=[c for c in dict.fromkeys(category)] if category else None,
        paid_by=paid_by,
        participant=participant,
        created_by=created_by,
        date_from=date_from,
        date_to=date_to,
        sort=sort,
        status=status_filter,
        page=page,
        page_size=page_size,
    )
    return ExpenseService(db).list_expenses(user, trip_id, params)


@router.post(
    "/expenses",
    response_model=ExpenseRead,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "Replayed request (same Idempotency-Key)"}, **WRITE_RESPONSES},
)
def create_expense(
    trip_id: uuid.UUID,
    body: ExpenseCreate,
    user: CurrentUser,
    db: DbSession,
    response: Response,
    idempotency_key: IdempotencyKey = None,
) -> ExpenseRead:
    """Admins and members. Amounts are integer minor units; payer amounts must add up to the total."""
    expense, created = ExpenseService(db).create_expense(user, trip_id, body, idempotency_key)
    if not created:
        response.status_code = status.HTTP_200_OK
    return expense


# Declared before /expenses/{expense_id} so "summary" isn't parsed as an id.
@router.get("/expenses/summary", response_model=ExpenseSummary)
def expense_summary(trip_id: uuid.UUID, user: CurrentUser, db: DbSession) -> ExpenseSummary:
    """Totals of recorded (non-deleted) expenses. These are not balances."""
    return ExpenseService(db).summary(user, trip_id)


@router.get("/expenses/{expense_id}", response_model=ExpenseRead)
def get_expense(trip_id: uuid.UUID, expense_id: uuid.UUID, user: CurrentUser, db: DbSession) -> ExpenseRead:
    """One expense with payers, participants and split. Deleted expenses: admins only."""
    return ExpenseService(db).get_expense(user, trip_id, expense_id)


@router.patch("/expenses/{expense_id}", response_model=ExpenseRead, responses=WRITE_RESPONSES)
def update_expense(
    trip_id: uuid.UUID, expense_id: uuid.UUID, body: ExpenseUpdate, user: CurrentUser, db: DbSession
) -> ExpenseRead:
    """Admins: any expense. Members: their own. Send the `version` you loaded."""
    return ExpenseService(db).update_expense(user, trip_id, expense_id, body)


@router.delete("/expenses/{expense_id}", status_code=status.HTTP_204_NO_CONTENT, responses=WRITE_RESPONSES)
def delete_expense(trip_id: uuid.UUID, expense_id: uuid.UUID, user: CurrentUser, db: DbSession) -> Response:
    """Soft delete: the expense leaves every list and total, its history stays."""
    ExpenseService(db).delete_expense(user, trip_id, expense_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/expenses/{expense_id}/history", response_model=ExpenseHistoryResponse)
def expense_history(
    trip_id: uuid.UUID,
    expense_id: uuid.UUID,
    user: CurrentUser,
    db: DbSession,
    page: PageQ = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> ExpenseHistoryResponse:
    """Who created, changed and deleted this expense, with before/after values."""
    return ExpenseService(db).history(user, trip_id, expense_id, page=page, page_size=page_size)
