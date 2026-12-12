"""Schemas for Phase 5 split results. All money is integer minor units.

Clients send only the split *configuration* (with the expense); every share,
paid total and net position in these responses is calculated by the server.
"""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.membership import UserSummary

SplitStatusValue = Literal["calculated", "stale", "missing"]
SplitReasonValue = Literal["created", "updated", "recalculated", "backfill"]


class SplitAllocationRead(BaseModel):
    user: UserSummary
    is_active_member: bool
    is_participant: bool
    is_payer: bool
    configured_value: int | None = Field(description="The split input as entered (minor units, basis points or shares)")
    paid_amount_minor: int
    share_amount_minor: int
    net_amount_minor: int = Field(description="paid - share, for this expense only (not a trip balance)")
    rounding_adjustment_minor: int = Field(description="Minor units received from remainder distribution")


class ExpenseSplitRead(BaseModel):
    expense_id: uuid.UUID
    status: SplitStatusValue = Field(
        description="calculated: up to date. stale: the expense changed since (recalculate). "
        "missing: never calculated (saved before Phase 5)."
    )
    expense_active: bool = Field(description="False for a deleted expense: its split no longer counts anywhere")
    split_type: str
    amount_minor: int
    currency: str
    revision: int | None
    engine_version: str | None
    reason: SplitReasonValue | None
    calculated_at: datetime | None
    calculated_by: UserSummary | None
    participant_count: int
    remainder_minor: int = Field(description="Minor units distributed by the largest-remainder rule")
    total_share_minor: int
    total_paid_minor: int
    total_net_minor: int = Field(description="Always 0 for a calculated split")
    allocations: list[SplitAllocationRead]


class SplitSnapshotRow(BaseModel):
    user_id: uuid.UUID
    name: str | None
    is_participant: bool
    is_payer: bool
    configured_value: int | None
    paid_minor: int
    share_minor: int
    net_minor: int
    rounding_adjustment_minor: int


class SplitCalculationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    revision: int
    engine_version: str
    reason: SplitReasonValue
    split_type: str
    amount_minor: int
    currency: str
    remainder_minor: int
    calculated_at: datetime
    calculated_by: UserSummary | None
    is_current: bool
    allocations: list[SplitSnapshotRow]


class SplitHistoryResponse(BaseModel):
    items: list[SplitCalculationRead]
    total: int
    page: int
    page_size: int
    pages: int


class RecalculateResponse(BaseModel):
    recalculated: bool = Field(description="False when the saved split was already up to date (nothing written)")
    split: ExpenseSplitRead


class SplitPreviewRequest(BaseModel):
    """Calculate a split without saving it (the expense form's server check)."""

    model_config = ConfigDict(extra="forbid")

    amount_minor: Annotated[int, Field(strict=True, ge=1, le=100_000_000_000_000)]
    split_type: Literal["equal", "exact", "percentage", "shares"]
    payers: Annotated[list["PayerIn"], Field(min_length=1, max_length=20)]
    participants: Annotated[list["ParticipantIn"], Field(min_length=1, max_length=100)]
    expense_id: uuid.UUID | None = Field(
        default=None, description="When editing: people already on this expense may stay even if they left the trip"
    )


class SplitPreviewRead(BaseModel):
    split_type: str
    amount_minor: int
    currency: str
    engine_version: str
    remainder_minor: int
    allocations: list[SplitAllocationRead]


from app.schemas.expense import ParticipantIn, PayerIn  # noqa: E402

SplitPreviewRequest.model_rebuild()
