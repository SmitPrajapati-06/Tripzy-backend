"""Phase 8: the activity history. Read-only by design: entries can't be edited or deleted."""

import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query

from app.api.deps import CurrentUser, DbSession, user_rate_limit
from app.models import ActivityAction, ActivityCategory
from app.schemas.activity import (
    ActivityActionRead,
    ActivityCategoriesRead,
    ActivityCategoryValue,
    ActivityDetail,
    ActivityPage,
)
from app.services.activity_service import ActivityQuery, ActivityService

router = APIRouter(
    tags=["Activity history"],
    dependencies=[Depends(user_rate_limit("activities", limit=300))],
    responses={401: {"description": "Not authenticated"}, 429: {"description": "Too many requests"}},
)


def _query(
    category: ActivityCategoryValue | None = None,
    action: Annotated[ActivityAction | None, Query(description="One action type, e.g. `expense_updated`")] = None,
    member_id: Annotated[uuid.UUID | None, Query(description="What this person did, or what was done to them")] = None,
    search: Annotated[str | None, Query(max_length=100)] = None,
    date_from: date | None = None,
    date_to: Annotated[date | None, Query(description="Inclusive")] = None,
    timezone: Annotated[str, Query(max_length=64, description="IANA zone the two dates are in")] = "UTC",
    sort: Literal["newest", "oldest"] = "newest",
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> ActivityQuery:
    return ActivityQuery(
        category=category, action=action.value if action else None, member_id=member_id, search=search,
        date_from=date_from, date_to=date_to, timezone=timezone, oldest_first=sort == "oldest", cursor=cursor, limit=limit,
    )


Filters = Annotated[ActivityQuery, Depends(_query)]


@router.get(
    "/trips/{trip_id}/activities",
    response_model=ActivityPage,
    responses={404: {"description": "Trip not found, or you're not (any longer) a member"}},
)
def trip_activities(trip_id: uuid.UUID, filters: Filters, user: CurrentUser, db: DbSession) -> ActivityPage:
    """The trip's history. Any active member, including viewers."""
    return ActivityService(db).get_trip_activities(user, trip_id, filters)


@router.get("/users/me/activities", response_model=ActivityPage)
def my_activities(filters: Filters, user: CurrentUser, db: DbSession) -> ActivityPage:
    """What you did, and what happened to your account."""
    return ActivityService(db).get_user_activities(user, filters)


@router.get("/activities/categories", response_model=ActivityCategoriesRead)
def categories(_: CurrentUser) -> ActivityCategoriesRead:
    return ActivityCategoriesRead(
        categories=[c.value for c in ActivityCategory],
        actions=[ActivityActionRead(value=a.value, category=a.category.value) for a in ActivityAction],
    )


@router.get(
    "/activities/{activity_id}",
    response_model=ActivityDetail,
    responses={404: {"description": "Not found, or not yours to see"}},
)
def activity_details(activity_id: uuid.UUID, user: CurrentUser, db: DbSession) -> ActivityDetail:
    return ActivityService(db).get_activity_details(user, activity_id)
