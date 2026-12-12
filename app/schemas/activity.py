import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

ActivityCategoryValue = Literal["trip", "member", "expense", "settlement", "account"]


class ActivityPerson(BaseModel):
    """As they were when it happened."""

    id: uuid.UUID
    full_name: str
    avatar_id: str | None = None


class ActivityTripRef(BaseModel):
    id: uuid.UUID
    name: str


class ActivityEntity(BaseModel):
    type: str
    id: uuid.UUID | None
    name: str | None
    url: str | None = Field(description="Where to see it now; null if it no longer exists or you can't open it")
    deleted: bool


class ActivityChange(BaseModel):
    """Fields named ``*_minor`` are money, in minor units of the entry's currency."""

    field: str
    old: Any = None
    new: Any = None


class ActivityItem(BaseModel):
    id: uuid.UUID
    category: ActivityCategoryValue
    action: str
    description: str = Field(description="What was done, without the actor's name")
    actor: ActivityPerson | None = Field(description="Null: the system, or someone who wasn't signed in")
    target: ActivityPerson | None
    trip: ActivityTripRef | None
    entity: ActivityEntity
    changes: list[ActivityChange]
    currency: str | None
    reason: str | None = None
    invited_email: str | None = Field(None, description="Only for the trip's admins")
    created_at: datetime


class ActivityDetail(ActivityItem):
    correlation_id: uuid.UUID | None


class ActivityPage(BaseModel):
    items: list[ActivityItem]
    next_cursor: str | None = Field(description="Send it back as `cursor`, with the same filters, for the next page")


class ActivityActionRead(BaseModel):
    value: str
    category: ActivityCategoryValue


class ActivityCategoriesRead(BaseModel):
    categories: list[ActivityCategoryValue]
    actions: list[ActivityActionRead]
