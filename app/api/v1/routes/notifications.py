"""Phase 7: the signed-in user's notifications and notification preferences.

A notification that isn't yours answers 404, exactly like one that doesn't exist.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.api.deps import CurrentUser, DbSession, user_rate_limit
from app.schemas.notification import (
    NotificationCategoryValue,
    NotificationListResponse,
    NotificationRead,
    PreferencesRead,
    PreferencesUpdate,
    ReadAllResponse,
    UnreadCount,
)
from app.services import update_service
from app.services.notification_service import NotificationService

router = APIRouter(
    tags=["Notifications"],
    dependencies=[Depends(user_rate_limit("notifications", limit=300))],
    responses={401: {"description": "Not authenticated"}, 429: {"description": "Too many requests"}},
)
NOT_FOUND = {404: {"description": "Notification not found (or not yours)"}}


@router.get("/notifications", response_model=NotificationListResponse)
def list_notifications(
    user: CurrentUser,
    db: DbSession,
    category: NotificationCategoryValue | None = None,
    unread: bool = False,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> NotificationListResponse:
    """Newest first."""
    return NotificationService(db).get_user_notifications(
        user.id, category=category, unread_only=unread, page=page, page_size=page_size
    )


@router.get("/updates", tags=["Real-time"])
def updates(user: CurrentUser, db: DbSession) -> dict[str, dict[str, str] | str]:
    """A fingerprint of each of your trips and of your inbox. One that differs from
    last time has changed: re-read it. For browsers without a live connection."""
    return update_service.snapshot(db, user)


@router.get("/notifications/unread-count", response_model=UnreadCount)
def unread_count(user: CurrentUser, db: DbSession) -> UnreadCount:
    return UnreadCount(unread_count=NotificationService(db).get_unread_count(user.id))


@router.patch("/notifications/read-all", response_model=ReadAllResponse)
def mark_all_read(
    user: CurrentUser, db: DbSession, category: NotificationCategoryValue | None = None
) -> ReadAllResponse:
    service = NotificationService(db)
    updated = service.mark_all_notifications_read(user.id, category)
    return ReadAllResponse(updated=updated, unread_count=service.get_unread_count(user.id))


@router.get("/notifications/{notification_id}", response_model=NotificationRead, responses=NOT_FOUND)
def get_notification(notification_id: uuid.UUID, user: CurrentUser, db: DbSession) -> NotificationRead:
    return NotificationService(db).get(user.id, notification_id)


@router.patch("/notifications/{notification_id}/read", response_model=NotificationRead, responses=NOT_FOUND)
def mark_read(notification_id: uuid.UUID, user: CurrentUser, db: DbSession) -> NotificationRead:
    """Idempotent. The answer's ``action`` says where it leads *now*, or null if you can't open it."""
    return NotificationService(db).mark_notification_read(user.id, notification_id)


@router.delete("/notifications/{notification_id}", status_code=status.HTTP_204_NO_CONTENT, responses=NOT_FOUND)
def dismiss_notification(notification_id: uuid.UUID, user: CurrentUser, db: DbSession) -> None:
    NotificationService(db).dismiss(user.id, notification_id)


@router.get("/notification-preferences", response_model=PreferencesRead)
def get_preferences(user: CurrentUser, db: DbSession) -> PreferencesRead:
    return NotificationService(db).preferences(user.id)


@router.patch("/notification-preferences", response_model=PreferencesRead)
def update_preferences(body: PreferencesUpdate, user: CurrentUser, db: DbSession) -> PreferencesRead:
    """Send only the switches to change. Applies to events from now on."""
    return NotificationService(db).update_preferences(user.id, body)
