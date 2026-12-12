import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_serializer, model_validator

from app.core.trip_covers import SUPPORTED_CURRENCIES, TRIP_COVER_IDS
from app.core.validation import normalize_multiline, normalize_single_line

NAME_MAX = 100
DESTINATION_MAX = 120
DESCRIPTION_MAX = 2000
BUDGET_MAX = Decimal("9999999999.99")  # fits NUMERIC(12, 2)
MIN_DATE = date(2000, 1, 1)
MAX_DATE = date(2100, 12, 31)


def _cover(value: str) -> str:
    if value not in TRIP_COVER_IDS:
        raise ValueError("Choose one of the available cover images")
    return value


def _currency(value: str) -> str:
    value = value.upper()
    if value not in SUPPORTED_CURRENCIES:
        raise ValueError(f"Currency must be one of: {', '.join(SUPPORTED_CURRENCIES)}")
    return value


def _date_in_range(value: date) -> date:
    if not MIN_DATE <= value <= MAX_DATE:
        raise ValueError(f"Date must be between {MIN_DATE.year} and {MAX_DATE.year}")
    return value


TripName = Annotated[
    str, Field(max_length=500), AfterValidator(lambda v: normalize_single_line(v, field="Trip name", max_length=NAME_MAX))
]
Destination = Annotated[
    str,
    Field(max_length=500),
    AfterValidator(lambda v: normalize_single_line(v, field="Destination", max_length=DESTINATION_MAX)),
]
Description = Annotated[
    str | None,
    Field(max_length=6000),
    AfterValidator(lambda v: normalize_multiline(v, field="Description", max_length=DESCRIPTION_MAX)),
]
CoverId = Annotated[str, Field(max_length=32), AfterValidator(_cover)]
Currency = Annotated[str, Field(min_length=3, max_length=3), AfterValidator(_currency)]
TripDate = Annotated[date, AfterValidator(_date_in_range)]
Budget = Annotated[
    Decimal,
    Field(ge=0, le=BUDGET_MAX, max_digits=12, decimal_places=2, description="Non-negative, up to 2 decimals"),
]
TripStatusValue = Literal["upcoming", "active", "completed", "archived"]


class TripCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: TripName
    destination: Destination
    description: Description = None
    cover_id: CoverId
    start_date: TripDate
    end_date: TripDate
    estimated_budget: Budget | None = None
    currency: Currency = "INR"

    @model_validator(mode="after")
    def _dates_ordered(self) -> "TripCreate":
        if self.end_date < self.start_date:
            raise ValueError("End date cannot be earlier than the start date")
        return self


class TripUpdate(BaseModel):
    """Partial update. Omitted fields stay unchanged; ``description`` and
    ``estimated_budget`` may be set to ``null`` to clear them."""

    model_config = ConfigDict(extra="forbid")

    name: TripName | None = None
    destination: Destination | None = None
    description: Description = None
    cover_id: CoverId | None = None
    start_date: TripDate | None = None
    end_date: TripDate | None = None
    estimated_budget: Budget | None = None
    currency: Currency | None = None
    version: int | None = Field(
        default=None, ge=1, description="Trip version the client edited; a mismatch returns 409 (lost-update protection)"
    )

    @model_validator(mode="after")
    def _check(self) -> "TripUpdate":
        changed = self.model_fields_set - {"version"}
        if not changed:
            raise ValueError("Provide at least one field to update")
        for required in ("name", "destination", "cover_id", "start_date", "end_date", "currency"):
            if required in changed and getattr(self, required) is None:
                raise ValueError(f"{required.replace('_', ' ').capitalize()} cannot be empty")
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("End date cannot be earlier than the start date")
        return self


class TripStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["upcoming", "active", "completed"] = Field(
        description=(
            "'completed' marks an active trip as done. 'active'/'upcoming' reopen a completed trip; "
            "the server sets whichever of the two matches the trip dates."
        )
    )


class TripCreator(BaseModel):
    """Public creator info. Email is deliberately not exposed."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    full_name: str
    avatar_id: str | None


class TripRead(BaseModel):
    id: uuid.UUID
    name: str
    destination: str
    description: str | None
    cover_id: str
    start_date: date
    end_date: date
    estimated_budget: Decimal | None
    currency: str
    status: TripStatusValue
    created_by: TripCreator
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    archived_at: datetime | None
    version: int
    member_count: int = Field(description="Number of trip members (real data from trip_members)")
    my_role: Literal["admin", "member", "viewer"]
    permissions: list[str] = Field(description="What the current user may do with this trip")

    @field_serializer("estimated_budget")
    def _money(self, value: Decimal | None) -> str | None:
        # Always a string with exactly two decimals, e.g. "45000.50" (no float rounding).
        return None if value is None else f"{value.quantize(Decimal('0.01'))}"


class TripListResponse(BaseModel):
    items: list[TripRead]
    total: int
    page: int
    page_size: int
    pages: int


class TripStats(BaseModel):
    upcoming: int = 0
    active: int = 0
    completed: int = 0
    archived: int = 0
    total: int = Field(0, description="All non-archived trips")


class TripRoleRead(BaseModel):
    role: Literal["admin", "member", "viewer"]
    permissions: list[str] = Field(description="What this role may do, as the backend enforces it")


class TripCoverRead(BaseModel):
    id: str
    name: str
    category: str
