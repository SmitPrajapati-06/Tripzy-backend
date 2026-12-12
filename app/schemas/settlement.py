"""Schemas for Phase 6 balances and settlements. All money is integer minor units.

Clients never send balances: every balance, suggestion and limit in these
responses is calculated by the server from the saved expense splits and the
confirmed settlements.
"""

import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictInt

from app.core.validation import normalize_multiline, normalize_single_line
from app.schemas.expense import HARD_AMOUNT_LIMIT
from app.schemas.membership import UserSummary

SettlementStatusValue = Literal["pending", "confirmed", "rejected", "cancelled"]
SettlementDisplayStatus = Literal["pending", "confirmed", "rejected", "cancelled", "reversed"]
PaymentMethodValue = Literal["cash", "upi", "bank_transfer", "other"]
SettlementSortValue = Literal["newest", "oldest", "amount_desc", "amount_asc"]
BalanceStatus = Literal["owes", "gets_back", "settled"]
SuggestionStatus = Literal["open", "partly_reported", "awaiting_confirmation"]

REFERENCE_MAX = 100
NOTE_MAX = 500
REASON_MAX = 300


def _reference(value: str | None) -> str | None:
    if value is None:
        return None
    value = " ".join(value.split())
    return normalize_single_line(value, field="Reference", max_length=REFERENCE_MAX) if value else None


Reference = Annotated[str | None, Field(max_length=400), AfterValidator(_reference)]
Note = Annotated[
    str | None, Field(max_length=2000), AfterValidator(lambda v: normalize_multiline(v, field="Note", max_length=NOTE_MAX))
]
Reason = Annotated[
    str, Field(max_length=1200), AfterValidator(lambda v: normalize_single_line(v, field="Reason", min_length=3, max_length=REASON_MAX))
]
OptionalReason = Annotated[
    str | None,
    Field(max_length=1200),
    AfterValidator(lambda v: normalize_single_line(v, field="Reason", max_length=REASON_MAX) if v and v.strip() else None),
]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- Balances ----------------------------------------------------------------------------------


class IntegrityIssue(BaseModel):
    code: str
    message: str
    expense_id: uuid.UUID | None = None
    expense_title: str | None = None


class IntegrityReport(BaseModel):
    ok: bool
    checked_expenses: int
    issues: list[IntegrityIssue]


class MemberBalance(BaseModel):
    user: UserSummary
    role: str | None = Field(description="Trip role; null for someone who has left the trip")
    is_active_member: bool
    paid_minor: int = Field(description="Total this person paid for active expenses")
    share_minor: int = Field(description="Total of this person's shares of active expenses")
    expense_net_minor: int = Field(description="paid - share")
    settlements_paid_minor: int = Field(description="Confirmed payments this person made")
    settlements_received_minor: int = Field(description="Confirmed payments this person received")
    adjusted_minor: int = Field(
        description="expense_net + settlements_paid - settlements_received. > 0: gets back; < 0: owes; 0: settled"
    )
    status: BalanceStatus
    pending_outgoing_minor: int = Field(description="Reported payments by this person still awaiting confirmation")
    pending_incoming_minor: int = Field(description="Reported payments to this person still awaiting their confirmation")


class BalanceSummary(BaseModel):
    expense_count: int
    total_expenses_minor: int
    confirmed_settlement_count: int
    confirmed_settled_minor: int
    pending_count: int
    pending_minor: int
    outstanding_minor: int = Field(description="Sum of what everyone who owes still owes (= sum still to get back)")
    members_settled: int
    people_count: int
    all_settled: bool


class TripBalancesRead(BaseModel):
    trip_id: uuid.UUID
    currency: str
    generated_at: datetime
    integrity: IntegrityReport
    summary: BalanceSummary
    members: list[MemberBalance]
    my_balance: MemberBalance | None = Field(description="The caller's own row, when they have one")


class SettlementSuggestion(BaseModel):
    payer: UserSummary
    receiver: UserSummary
    amount_minor: int
    pending_minor: int = Field(description="Already reported from this payer to this receiver, awaiting confirmation")
    remaining_minor: int = Field(description="amount - pending, never below 0")
    status: SuggestionStatus
    payer_is_active_member: bool
    receiver_is_active_member: bool


class SettlementSuggestionsRead(BaseModel):
    trip_id: uuid.UUID
    currency: str
    generated_at: datetime
    algorithm: str = Field(
        description="Greedy debt simplification: exact matches first, then largest debtor pays largest creditor. "
        "At most (people who owe + people owed - 1) payments; practical, not guaranteed minimal."
    )
    items: list[SettlementSuggestion]
    all_settled: bool


# --- Settlements ---------------------------------------------------------------------------------


class SettlementCreate(StrictModel):
    payer_id: uuid.UUID
    receiver_id: uuid.UUID
    amount_minor: Annotated[StrictInt, Field(ge=1, le=HARD_AMOUNT_LIMIT, description="Integer minor units (paise), > 0")]
    currency: Annotated[str, Field(min_length=3, max_length=3)] | None = Field(
        default=None, description="Must equal the trip's currency; defaults to it"
    )
    payment_method: PaymentMethodValue
    reference: Reference = None
    note: Note = None


class SettlementReject(StrictModel):
    reason: Reason


class SettlementCancel(StrictModel):
    reason: OptionalReason = Field(default=None, description="Required to reverse a confirmed payment")


class SettlementRead(BaseModel):
    id: uuid.UUID
    trip_id: uuid.UUID
    payer: UserSummary
    receiver: UserSummary
    amount_minor: int
    currency: str
    status: SettlementStatusValue
    display_status: SettlementDisplayStatus = Field(description="'reversed' = confirmed, then undone by the receiver")
    payment_method: PaymentMethodValue
    reference: str | None
    note: str | None
    created_by: UserSummary
    recorded_by_receiver: bool = Field(description="True when the receiver recorded it (confirmed on creation)")
    created_at: datetime
    updated_at: datetime
    confirmed_by: UserSummary | None
    confirmed_at: datetime | None
    rejected_by: UserSummary | None
    rejected_at: datetime | None
    rejection_reason: str | None
    cancelled_by: UserSummary | None
    cancelled_at: datetime | None
    cancellation_reason: str | None
    version: int
    can_confirm: bool
    can_reject: bool
    can_cancel: bool
    can_reverse: bool


class SettlementListResponse(BaseModel):
    items: list[SettlementRead]
    total: int
    page: int
    page_size: int
    pages: int
    awaiting_my_confirmation: int = Field(description="Pending payments to the caller (in this trip)")


class SettlementListQuery(BaseModel):
    q: str | None = None
    member_id: uuid.UUID | None = None
    payer_id: uuid.UUID | None = None
    receiver_id: uuid.UUID | None = None
    statuses: list[SettlementDisplayStatus] | None = None
    date_from: date | None = None
    date_to: date | None = None
    sort: SettlementSortValue = "newest"
    page: int = 1
    page_size: int = 20
