"""Phase 9: reports. Money is integer minor units; percentages are basis points
(1% = 100), so nothing is ever a float."""

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.expense import CategoryRead
from app.schemas.membership import UserSummary
from app.schemas.settlement import BalanceStatus, PaymentMethodValue

PeriodValue = Literal["all", "today", "last_7_days", "last_30_days", "this_month", "last_month", "custom"]
GranularityValue = Literal["day", "week", "month"]
GranularityChoice = Literal["auto", "day", "week", "month"]
ReportSortValue = Literal["amount_desc", "amount_asc", "newest", "oldest"]
CsvReportValue = Literal["expenses", "transactions", "categories", "members", "budget"]
BudgetStatus = Literal["not_set", "zero", "under", "exact", "over"]


class ReportPeriod(BaseModel):
    preset: PeriodValue
    date_from: date | None = Field(description="First day included; null: no limit")
    date_to: date | None = Field(description="Last day included; null: no limit")
    timezone: str


class ReportScope(BaseModel):
    """What a report is about. Every response carries it."""

    trip_id: uuid.UUID
    currency: str
    period: ReportPeriod
    filtered: bool = Field(description="True if anything narrows the report down")
    generated_at: datetime


class DataCheck(BaseModel):
    ok: bool
    unreconciled_expenses: int = Field(description="Expenses whose saved split doesn't add up to their amount")
    other_currency_expenses: int = Field(description="Left out: they aren't in the trip's currency")
    balances_ok: bool


class SummaryReport(BaseModel):
    total_expenses_minor: int
    expense_count: int
    average_expense_minor: int | None = Field(description="To the nearest minor unit; null without expenses")
    largest_expense_minor: int | None
    smallest_expense_minor: int | None
    total_paid_minor: int = Field(description="What members paid towards these expenses")
    total_allocated_minor: int = Field(description="What was assigned to members as their shares")
    payer_count: int


class CategoryRow(BaseModel):
    category: CategoryRead
    total_minor: int
    expense_count: int
    percent_bp: int


class MemberRow(BaseModel):
    user: UserSummary
    role: str | None = Field(description="Null for someone who has left the trip")
    is_active_member: bool
    paid_minor: int
    paid_percent_bp: int
    share_minor: int
    share_percent_bp: int
    net_minor: int = Field(description="paid - share, for the expenses in this report")
    paid_count: int
    participated_count: int
    settlements_paid_minor: int = Field(description="Confirmed payments made, whole trip")
    settlements_received_minor: int = Field(description="Confirmed payments received, whole trip")
    outstanding_minor: int = Field(description="Current balance, whole trip. > 0: gets back; < 0: owes")
    status: BalanceStatus


class TrendPoint(BaseModel):
    start: date
    end: date
    total_minor: int
    expense_count: int
    average_expense_minor: int | None
    is_high: bool = Field(description="At least twice the average of the periods with spending")


class TrendReport(BaseModel):
    granularity: GranularityValue
    available: list[GranularityValue]
    points: list[TrendPoint]
    average_per_period_minor: int | None = Field(description="Total divided by the number of periods, empty ones included")
    highest: TrendPoint | None


class BudgetReport(BaseModel):
    """Against the *whole* trip's spending, whatever the filters: a trip's
    budget covers all of it."""

    status: BudgetStatus
    budget_minor: int | None
    actual_minor: int
    remaining_minor: int | None = Field(description="Negative when over budget")
    over_minor: int
    utilization_bp: int | None = Field(description="Null without a budget, or with a budget of 0")
    selected_minor: int = Field(description="The part of the spending this report's filters select")


class ReportPayer(BaseModel):
    user: UserSummary
    amount_minor: int


class ReportParticipant(BaseModel):
    user: UserSummary
    share_minor: int | None = Field(description="Null if the expense has no saved split")


class ReportExpense(BaseModel):
    id: uuid.UUID
    title: str
    category: CategoryRead
    amount_minor: int
    expense_date: date
    payers: list[ReportPayer]
    participants: list[ReportParticipant]
    created_by: UserSummary


class SummaryResponse(BaseModel):
    scope: ReportScope
    summary: SummaryReport
    check: DataCheck


class CategoriesResponse(BaseModel):
    scope: ReportScope
    categories: list[CategoryRow]


class MembersResponse(BaseModel):
    scope: ReportScope
    members: list[MemberRow]


class TrendsResponse(BaseModel):
    scope: ReportScope
    trend: TrendReport


class BudgetResponse(BaseModel):
    scope: ReportScope
    budget: BudgetReport


class TopExpensesResponse(BaseModel):
    scope: ReportScope
    items: list[ReportExpense]
    total: int
    page: int
    page_size: int
    pages: int


class ReportOverview(BaseModel):
    """The main report. Every number comes from one database snapshot."""

    scope: ReportScope
    summary: SummaryReport
    categories: list[CategoryRow]
    members: list[MemberRow]
    trend: TrendReport
    budget: BudgetReport
    check: DataCheck


class MemberCategoryRow(BaseModel):
    category: CategoryRead
    share_minor: int
    paid_minor: int
    expense_count: int
    percent_bp: int = Field(description="Of this person's total share")


class MemberContribution(BaseModel):
    expense_id: uuid.UUID
    title: str
    category: CategoryRead
    expense_date: date
    amount_minor: int
    paid_minor: int
    share_minor: int
    net_minor: int


class MemberSettlement(BaseModel):
    id: uuid.UUID
    payer: UserSummary
    receiver: UserSummary
    amount_minor: int
    payment_method: PaymentMethodValue
    confirmed_at: datetime


class MemberReport(BaseModel):
    scope: ReportScope
    member: MemberRow
    categories: list[MemberCategoryRow]
    contributions: list[MemberContribution]
    contributions_total: int
    page: int
    page_size: int
    pages: int
    settlements: list[MemberSettlement] = Field(description="The latest confirmed payments, whole trip")
    settlements_total: int
