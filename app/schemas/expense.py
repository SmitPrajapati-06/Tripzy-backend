"""Schemas for Phase 4 expenses.

Money crosses the API only as **integers in minor units** (``amount_minor``:
paise for INR). ``StrictInt`` rejects floats, numeric strings and booleans, so
a value like ``100.255`` or ``"1e3"`` can never be silently rounded. Clients
convert the decimal text the user typed into minor units with string/integer
arithmetic (see frontend src/utils/money.js).

Structural rules that need the trip (membership, currency, the configured
maximum) and cross-field totals are checked in the expense service, so that
they also apply to partial updates.
"""

import uuid
from datetime import date, datetime, time
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictInt

from app.core.validation import normalize_multiline, normalize_single_line
from app.schemas.membership import ActivityRead, UserSummary

TITLE_MAX = 120
DESCRIPTION_MAX = 2000
MAX_PAYERS = 20
MAX_PARTICIPANTS = 100
HARD_AMOUNT_LIMIT = 100_000_000_000_000  # sanity bound; the real limit is a setting

SplitTypeValue = Literal["equal", "exact", "percentage", "shares"]
ExpenseStatusValue = Literal["active", "deleted"]
ExpenseSortValue = Literal["newest", "oldest", "amount_desc", "amount_asc", "updated"]


def _time(value: time | None) -> time | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        raise ValueError("Time must be a local wall-clock time without a timezone")
    return value.replace(second=0, microsecond=0)


Title = Annotated[
    str, Field(max_length=500), AfterValidator(lambda v: normalize_single_line(v, field="Title", max_length=TITLE_MAX))
]
Description = Annotated[
    str | None,
    Field(max_length=6000),
    AfterValidator(lambda v: normalize_multiline(v, field="Notes", max_length=DESCRIPTION_MAX)),
]
AmountMinor = Annotated[StrictInt, Field(ge=1, le=HARD_AMOUNT_LIMIT, description="Integer minor units (paise), > 0")]
CategoryId = Annotated[str, Field(min_length=1, max_length=32, pattern=r"^[a-z_]+$")]
ExpenseTime = Annotated[time | None, AfterValidator(_time)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PayerIn(StrictModel):
    user_id: uuid.UUID
    amount_minor: AmountMinor


class ParticipantIn(StrictModel):
    user_id: uuid.UUID
    split_value: Annotated[StrictInt, Field(ge=0, le=HARD_AMOUNT_LIMIT)] | None = Field(
        default=None,
        description="exact: minor units; percentage: basis points (1% = 100); shares: weight; equal: omit. "
        "Zero is allowed; the server calculates the actual shares.",
    )


class ExpenseCreate(StrictModel):
    title: Title
    description: Description = None
    amount_minor: AmountMinor
    currency: Annotated[str, Field(min_length=3, max_length=3)] | None = Field(
        default=None, description="Must equal the trip's currency; defaults to it"
    )
    category_id: CategoryId
    expense_date: date
    expense_time: ExpenseTime = None
    payers: Annotated[list[PayerIn], Field(min_length=1, max_length=MAX_PAYERS)]
    participants: Annotated[list[ParticipantIn], Field(min_length=1, max_length=MAX_PARTICIPANTS)]
    split_type: SplitTypeValue = "equal"


class ExpenseUpdate(StrictModel):
    """Partial update. ``version`` is required: it must equal the version you
    loaded, otherwise the update is rejected with 409 ``expense_modified``."""

    version: Annotated[StrictInt, Field(ge=1)]
    title: Title | None = None
    description: Description = None
    amount_minor: AmountMinor | None = None
    currency: Annotated[str, Field(min_length=3, max_length=3)] | None = None
    category_id: CategoryId | None = None
    expense_date: date | None = None
    expense_time: ExpenseTime = None
    payers: Annotated[list[PayerIn], Field(min_length=1, max_length=MAX_PAYERS)] | None = None
    participants: Annotated[list[ParticipantIn], Field(min_length=1, max_length=MAX_PARTICIPANTS)] | None = None
    split_type: SplitTypeValue | None = None


# --- Responses ----------------------------------------------------------------------------


class CategoryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    icon: str = Field(description="Icon identifier, mapped to an icon by the frontend")
    sort_order: int


class CategoryListResponse(BaseModel):
    items: list[CategoryRead]


class PayerRead(BaseModel):
    user: UserSummary
    amount_minor: int
    is_active_member: bool


class ParticipantRead(BaseModel):
    user: UserSummary
    split_value: int | None
    is_active_member: bool


class ExpenseRead(BaseModel):
    id: uuid.UUID
    trip_id: uuid.UUID
    title: str
    description: str | None
    amount_minor: int
    currency: str
    category: CategoryRead
    expense_date: date
    expense_time: time | None
    split_type: SplitTypeValue
    payers: list[PayerRead]
    participants: list[ParticipantRead]
    participant_count: int
    status: ExpenseStatusValue
    created_by: UserSummary
    created_at: datetime
    updated_by: UserSummary | None
    updated_at: datetime
    deleted_by: UserSummary | None
    deleted_at: datetime | None
    version: int
    can_edit: bool = Field(description="UI hint; the server re-checks on every write")
    can_delete: bool
    split: "ExpenseSplitRead | None" = Field(
        default=None, description="Server-calculated split (detail, create and update responses; omitted in lists)"
    )


class ExpenseListResponse(BaseModel):
    items: list[ExpenseRead]
    total: int
    page: int
    page_size: int
    pages: int


class LatestExpense(BaseModel):
    id: uuid.UUID
    title: str
    amount_minor: int
    expense_date: date
    category: CategoryRead


class CategoryTotal(BaseModel):
    category: CategoryRead
    total_amount_minor: int
    count: int


class ExpenseSummary(BaseModel):
    """Recorded-expense totals only. Not balances: trip-wide balances are Phase 6."""

    currency: str
    total_amount_minor: int
    expense_count: int
    contributor_count: int = Field(description="Distinct people who paid for at least one expense")
    latest: LatestExpense | None
    by_category: list[CategoryTotal]


class ExpenseHistoryResponse(BaseModel):
    items: list[ActivityRead]
    total: int
    page: int
    page_size: int
    pages: int


from app.schemas.split import ExpenseSplitRead  # noqa: E402  (forward reference)

ExpenseRead.model_rebuild()
ExpenseListResponse.model_rebuild()
