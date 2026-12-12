import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.schemas.membership import UserSummary

NotificationCategoryValue = Literal["trip", "expense", "settlement", "invitation", "system"]


class NotificationTrip(BaseModel):
    id: uuid.UUID | None = Field(description="null when you no longer have access")
    name: str
    accessible: bool


class NotificationAction(BaseModel):
    kind: Literal["open", "confirm_payment", "respond_invitation"]
    label: str
    url: str = Field(description="In-app path. Where it leads checks your access again.")


class NotificationRead(BaseModel):
    id: uuid.UUID
    type: str
    category: NotificationCategoryValue
    title: str
    message: str
    actor: UserSummary | None
    trip: NotificationTrip | None
    entity_type: str | None
    entity_id: uuid.UUID | None
    action: NotificationAction | None = Field(description="null when there's nothing left to open")
    is_read: bool
    read_at: datetime | None
    created_at: datetime


class NotificationListResponse(BaseModel):
    items: list[NotificationRead]
    total: int
    page: int
    page_size: int
    pages: int
    unread_count: int


class UnreadCount(BaseModel):
    unread_count: int


class ReadAllResponse(BaseModel):
    updated: int
    unread_count: int


class PreferencesRead(BaseModel):
    in_app_trip: bool
    in_app_expense: bool
    in_app_settlement: bool
    email_trip: bool
    email_expense: bool
    email_settlement: bool


class PreferencesUpdate(BaseModel):
    """Send only what changes. Invitations and account/security notices can't be turned off."""

    model_config = ConfigDict(extra="forbid")

    in_app_trip: StrictBool | None = None
    in_app_expense: StrictBool | None = None
    in_app_settlement: StrictBool | None = None
    email_trip: StrictBool | None = None
    email_expense: StrictBool | None = None
    email_settlement: StrictBool | None = None
