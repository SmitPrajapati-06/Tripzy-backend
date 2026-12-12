import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.membership import MyInvitationRead, UserSummary
from app.schemas.trip import TripRead


class TripCounts(BaseModel):
    total: int = Field(description="Every trip you're an active member of, except archived ones")
    upcoming: int
    active: int
    completed: int
    archived: int = Field(description="Not part of total, nor of any amount below")


class CurrencySummary(BaseModel):
    """All amounts in minor units of ``currency``; currencies are never added together."""

    currency: str
    trip_count: int
    expense_count: int
    total_expenses_minor: int = Field(description="Everything spent on your trips, by everyone")
    paid_minor: int = Field(description="What you paid for expenses")
    share_minor: int = Field(description="Your share of expenses")
    you_owe_minor: int = Field(description="Sum of your negative trip balances (as a positive number)")
    youre_owed_minor: int = Field(description="Sum of your positive trip balances")
    outstanding_minor: int = Field(description="you_owe + youre_owed: what isn't settled yet, either way")
    settled_paid_minor: int = Field(description="Confirmed payments you made")
    settled_received_minor: int = Field(description="Confirmed payments you received")
    pending_paid_minor: int = Field(description="Payments you reported that await confirmation (not in any balance)")
    pending_received_minor: int = Field(description="Payments reported to you that await your confirmation")


class PendingSettlements(BaseModel):
    to_confirm: int = Field(description="Payments reported to you that you need to confirm")
    awaiting_others: int = Field(description="Payments you reported that others need to confirm")
    total: int


class DashboardSummary(BaseModel):
    trips: TripCounts
    finances: list[CurrencySummary] = Field(description="One entry per trip currency; empty without trips")
    pending_settlements: PendingSettlements
    pending_invitations: int
    unread_notifications: int
    balances_consistent: bool = Field(description="False if a trip's saved splits don't add up to its expenses")


class DashboardTrip(TripRead):
    total_expenses_minor: int
    my_balance_minor: int = Field(description="> 0 you get back, < 0 you owe, 0 settled")
    last_activity_at: datetime


class DashboardTripList(BaseModel):
    items: list[DashboardTrip]
    total: int
    page: int
    page_size: int
    pages: int


class ActivityTrip(BaseModel):
    id: uuid.UUID
    name: str
    cover_id: str


class DashboardActivity(BaseModel):
    id: uuid.UUID
    action: str
    actor: UserSummary | None
    target: UserSummary | None
    trip: ActivityTrip
    expense_id: uuid.UUID | None
    settlement_id: uuid.UUID | None
    details: dict[str, Any]
    url: str
    created_at: datetime


class DashboardActivityList(BaseModel):
    items: list[DashboardActivity]


class PendingPayment(BaseModel):
    id: uuid.UUID
    kind: Literal["confirm_payment", "awaiting_response"]
    trip: ActivityTrip
    other: UserSummary = Field(description="Who paid you (confirm_payment) or whom you paid (awaiting_response)")
    amount_minor: int
    currency: str
    payment_method: str
    created_at: datetime
    url: str


class PendingActions(BaseModel):
    total: int = Field(description="What needs *you*: invitations + payments to confirm")
    invitations: list[MyInvitationRead]
    confirm_payments: list[PendingPayment]
    awaiting_response: list[PendingPayment]
