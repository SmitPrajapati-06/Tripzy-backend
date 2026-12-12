"""Phase 7: the signed-in user's dashboard. Read-only; only their own trips."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query

from app.api.deps import CurrentUser, DbSession, user_rate_limit
from app.schemas.dashboard import DashboardActivityList, DashboardSummary, DashboardTripList, PendingActions
from app.schemas.trip import TripStatusValue
from app.services.dashboard_service import DashboardService

router = APIRouter(
    prefix="/dashboard",
    tags=["Dashboard"],
    dependencies=[Depends(user_rate_limit("dashboard", limit=240))],
    responses={401: {"description": "Not authenticated"}, 429: {"description": "Too many requests"}},
)


@router.get("/summary", response_model=DashboardSummary)
def dashboard_summary(user: CurrentUser, db: DbSession) -> DashboardSummary:
    """Trip counts, amounts per currency, and what is pending. Archived trips are left out of every amount."""
    return DashboardService(db).summary(user)


@router.get("/trips", response_model=DashboardTripList)
def dashboard_trips(
    user: CurrentUser,
    db: DbSession,
    q: Annotated[str | None, Query(max_length=100, description="Trip name or destination")] = None,
    status: TripStatusValue | None = None,
    sort: Literal["recent_activity", "start_date", "name", "created_at"] = "recent_activity",
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 6,
) -> DashboardTripList:
    """Your trips with their total spend and your balance. Archived ones only with ``status=archived``."""
    search = q.strip() if q and q.strip() else None
    return DashboardService(db).list_trips(user, search=search, status=status, sort=sort, page=page, page_size=page_size)


@router.get("/recent-activity", response_model=DashboardActivityList)
def dashboard_recent_activity(
    user: CurrentUser, db: DbSession, limit: Annotated[int, Query(ge=1, le=30)] = 8
) -> DashboardActivityList:
    return DashboardService(db).recent_activity(user, limit)


@router.get("/pending-actions", response_model=PendingActions)
def dashboard_pending_actions(user: CurrentUser, db: DbSession) -> PendingActions:
    """Invitations to answer, payments to confirm, and your payments awaiting a response.
    Act on them with the normal invitation and settlement endpoints."""
    return DashboardService(db).pending_actions(user)
