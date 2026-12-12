"""Phase 9: reports on one trip's expenses. Read-only.

Where the numbers come from
---------------------------
Nothing is calculated here that another phase already calculates:

* what was spent: the trip's **active** expenses (Phase 4), summed in SQL;
* who paid what and whose share it is: the saved ``expense_splits`` (Phase 5);
* who owes whom now: ``BalanceCalculator`` (Phase 6), so a report can never
  show another balance than the Settlements tab.

Four different amounts, never interchangeable: **total expenses** (what was
spent), **paid** (who handed the money over), **allocated** (whose share it
is) and **outstanding balance** (what's still to settle, after confirmed
payments).

Filters
-------
The filters choose a set of expenses; totals, categories, members' paid and
share, trends and lists are all about that set. Two things are always about
the whole trip, because a part of them would mean nothing: the **budget** and
the **outstanding balances**.

``expense_date`` is a calendar date without a time zone, so a date filter
compares dates and can't lose an expense near midnight. The reader's time zone
only decides what "today" is.

Consistency: every report reads one snapshot (REPEATABLE READ on PostgreSQL),
so its parts agree even while someone is adding expenses.

Access: active members, any role (``report:view``). Everyone else gets 404.
"""

import math
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import cached_property
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import status as http_status
from sqlalchemy import Select, and_, case, exists, func, or_, select
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import AppError
from app.core.money import MINOR_DIGITS
from app.core.permissions import TripPermission, ensure_trip_permission
from app.db.types import utcnow
from app.models import (
    Expense,
    ExpenseCategory,
    ExpenseParticipant,
    ExpensePayer,
    ExpenseSplit,
    ExpenseStatus,
    MembershipStatus,
    Trip,
    TripMember,
    User,
)
from app.repositories.trip_repository import TripRepository
from app.schemas.expense import CategoryRead
from app.schemas.membership import UserSummary
from app.schemas.report import (
    BudgetReport,
    BudgetResponse,
    CategoriesResponse,
    CategoryRow,
    DataCheck,
    MemberCategoryRow,
    MemberContribution,
    MemberReport,
    MemberRow,
    MemberSettlement,
    MembersResponse,
    ReportExpense,
    ReportOverview,
    ReportParticipant,
    ReportPayer,
    ReportPeriod,
    ReportScope,
    SummaryReport,
    SummaryResponse,
    TopExpensesResponse,
    TrendPoint,
    TrendReport,
    TrendsResponse,
)
from app.schemas.settlement import SettlementListQuery
from app.services.expense_service import _full_load, _sort_order
from app.services.settlement_engine import Ledger
from app.services.settlement_service import BalanceCalculator, SettlementService, TripLedger
from app.services.splitting.allocators import largest_remainder
from app.services.trip_service import TripNotFound

ACTIVE = ExpenseStatus.ACTIVE.value
MAX_EXPORT_EXPENSES = 20_000
SETTLEMENTS_SHOWN = 20
BATCH = 500

# --- Errors and parameters ------------------------------------------------------------------------


class ReportFilterInvalid(AppError):
    status_code = http_status.HTTP_422_UNPROCESSABLE_CONTENT

    def __init__(self, name: str, message: str) -> None:
        super().__init__(message, code="validation_error", details=[{"field": name, "message": message}])


class ReportMemberNotFound(AppError):
    status_code = http_status.HTTP_404_NOT_FOUND
    code = "member_not_found"
    message = "This person isn't on this trip."


class ExportTooLarge(AppError):
    status_code = http_status.HTTP_422_UNPROCESSABLE_CONTENT
    code = "export_too_large"
    message = f"An export can hold at most {MAX_EXPORT_EXPENSES:,} expenses. Narrow the filters and try again."


@dataclass(frozen=True)
class ReportQuery:
    period: str | None = None  # None: custom if a date is given, otherwise all
    date_from: date | None = None
    date_to: date | None = None
    timezone: str = "UTC"
    categories: tuple[str, ...] = ()
    paid_by: uuid.UUID | None = None
    participant: uuid.UUID | None = None
    min_amount_minor: int | None = None
    max_amount_minor: int | None = None

    @property
    def zone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except (ValueError, OSError, KeyError) as exc:  # ZoneInfoNotFoundError is a KeyError
            raise ReportFilterInvalid("timezone", "Unknown time zone.") from exc


# --- Pure calculations ----------------------------------------------------------------------------


def resolve_period(q: ReportQuery, today: date) -> ReportPeriod:
    """The first and last day a report covers (both included)."""
    preset = q.period or ("custom" if q.date_from or q.date_to else "all")
    start, end = q.date_from, q.date_to
    if preset == "custom":
        if start is None and end is None:
            raise ReportFilterInvalid("date_from", "Choose a start or an end date.")
        if start and end and start > end:
            raise ReportFilterInvalid("date_to", "The end date can't be before the start date.")
    elif start or end:
        raise ReportFilterInvalid("period", "Dates can only be used with a custom period.")
    elif preset == "today":
        start = end = today
    elif preset == "last_7_days":
        start, end = today - timedelta(days=6), today
    elif preset == "last_30_days":
        start, end = today - timedelta(days=29), today
    elif preset == "this_month":
        start = today.replace(day=1)
        end = _next_month(start) - timedelta(days=1)
    elif preset == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
    return ReportPeriod(preset=preset, date_from=start, date_to=end, timezone=q.timezone)


def _next_month(day: date) -> date:
    return date(day.year + day.month // 12, day.month % 12 + 1, 1)


def rounded_average(total: int, count: int) -> int | None:
    """To the nearest minor unit, halves up. Integers only."""
    return (2 * total + count) // (2 * count) if count else None


def percentages(amounts: dict[Any, int]) -> dict[Any, int]:
    """Basis points adding up to exactly 10 000 (or all 0 when there is nothing)."""
    if sum(amounts.values()) <= 0:
        return dict.fromkeys(amounts, 0)
    return {key: bp for key, (bp, _) in largest_remainder(10_000, list(amounts.items())).items()}


def to_minor(amount: Decimal, currency: str) -> int:
    return int((amount * 10 ** MINOR_DIGITS.get(currency, 2)).to_integral_exact())


def build_budget(budget_minor: int | None, actual: int, selected: int) -> BudgetReport:
    if budget_minor is None:
        return BudgetReport(
            status="not_set", budget_minor=None, actual_minor=actual, remaining_minor=None, over_minor=0,
            utilization_bp=None, selected_minor=selected,
        )
    if budget_minor == 0:
        status = "zero"
    elif actual == budget_minor:
        status = "exact"
    else:
        status = "over" if actual > budget_minor else "under"
    return BudgetReport(
        status=status,
        budget_minor=budget_minor,
        actual_minor=actual,
        remaining_minor=budget_minor - actual,
        over_minor=max(0, actual - budget_minor),
        # Rounded down: 100% only once the budget is really used up.
        utilization_bp=actual * 10_000 // budget_minor if budget_minor else None,
        selected_minor=selected,
    )


def _bucket(day: date, granularity: str) -> tuple[date, date]:
    if granularity == "week":  # Monday to Sunday
        start = day - timedelta(days=day.weekday())
        return start, start + timedelta(days=6)
    if granularity == "month":
        start = day.replace(day=1)
        return start, _next_month(start) - timedelta(days=1)
    return day, day


def build_trend(
    days: list[tuple[date, int, int]], choice: str, date_from: date | None = None, date_to: date | None = None
) -> TrendReport:
    """``days``: (date, total, number of expenses), one per date with spending."""
    if not days:
        return TrendReport(granularity="day", available=["day"], points=[], average_per_period_minor=None, highest=None)
    days = sorted(days)
    first, last = days[0][0], days[-1][0]
    # Show the quiet days of a chosen range too, unless it is long.
    low, high = min(date_from or first, first), max(date_to or last, last)
    if (high - low).days > 92:
        low, high = first, last
    span = (high - low).days + 1
    available = []
    if span <= 366:
        available.append("day")
    if 7 < span <= 1100:
        available.append("week")
    if span > 31:
        available.append("month")
    if choice in available:
        granularity = choice
    else:
        granularity = "day" if span <= 31 else "week" if span <= 182 else "month"

    sums: dict[date, list[int]] = {}
    for day, total, count in days:
        entry = sums.setdefault(_bucket(day, granularity)[0], [0, 0])
        entry[0] += total
        entry[1] += count
    spent = [total for total, _ in sums.values()]
    points = []
    start, end = _bucket(low, granularity)
    while start <= high:
        total, count = sums.get(start, (0, 0))
        points.append(
            TrendPoint(
                start=start, end=end, total_minor=total, expense_count=count,
                average_expense_minor=rounded_average(total, count),
                is_high=len(spent) >= 3 and total * len(spent) >= 2 * sum(spent),
            )
        )
        start, end = _bucket(end + timedelta(days=1), granularity)
    return TrendReport(
        granularity=granularity,
        available=available,
        points=points,
        average_per_period_minor=rounded_average(sum(spent), len(points)),
        highest=max(points, key=lambda p: p.total_minor),
    )


def _summary(user: User) -> UserSummary:
    return UserSummary(id=user.id, full_name=user.full_name, avatar_id=user.avatar_id)


# --- One report -----------------------------------------------------------------------------------


@dataclass
class Report:
    """One trip and one set of filters. Each part is queried when asked for."""

    db: Session
    trip: Trip
    period: ReportPeriod
    query: ReportQuery
    generated_at: datetime = field(default_factory=utcnow)

    def __post_init__(self) -> None:
        q, whole = self.query, self._whole_trip()
        self.where = list(whole)
        if self.period.date_from:
            self.where.append(Expense.expense_date >= self.period.date_from)
        if self.period.date_to:
            self.where.append(Expense.expense_date <= self.period.date_to)
        if q.categories:
            self.where.append(Expense.category_id.in_(q.categories))
        if q.paid_by:
            self.where.append(exists().where(ExpensePayer.expense_id == Expense.id, ExpensePayer.user_id == q.paid_by))
        if q.participant:
            self.where.append(
                exists().where(ExpenseParticipant.expense_id == Expense.id, ExpenseParticipant.user_id == q.participant)
            )
        if q.min_amount_minor is not None and q.max_amount_minor is not None and q.min_amount_minor > q.max_amount_minor:
            raise ReportFilterInvalid("max_amount_minor", "The highest amount can't be below the lowest.")
        if q.min_amount_minor is not None:
            self.where.append(Expense.amount_minor >= q.min_amount_minor)
        if q.max_amount_minor is not None:
            self.where.append(Expense.amount_minor <= q.max_amount_minor)
        self.filtered = len(self.where) > len(whole)

    def _whole_trip(self) -> list:
        # Never adds different currencies together (DataCheck counts what this leaves out).
        return [Expense.trip_id == self.trip.id, Expense.status == ACTIVE, Expense.currency == self.trip.currency]

    @property
    def scope(self) -> ReportScope:
        return ReportScope(
            trip_id=self.trip.id, currency=self.trip.currency, period=self.period, filtered=self.filtered,
            generated_at=self.generated_at,
        )

    @cached_property
    def category_index(self) -> dict[str, CategoryRead]:
        return {c.id: CategoryRead.model_validate(c) for c in self.db.scalars(select(ExpenseCategory))}

    @cached_property
    def ledger(self) -> TripLedger:
        return BalanceCalculator(self.db).ledger(self.trip.id)

    @cached_property
    def summary(self) -> SummaryReport:
        total, count, largest, smallest = self.db.execute(
            select(
                func.sum(Expense.amount_minor), func.count(Expense.id), func.max(Expense.amount_minor), func.min(Expense.amount_minor)
            ).where(*self.where)
        ).one()
        total = int(total or 0)
        splits = self._member_sums.values()
        return SummaryReport(
            total_expenses_minor=total,
            expense_count=count,
            average_expense_minor=rounded_average(total, count),
            largest_expense_minor=largest,
            smallest_expense_minor=smallest,
            total_paid_minor=sum(s[0] for s in splits),
            total_allocated_minor=sum(s[1] for s in splits),
            payer_count=sum(1 for s in splits if s[0]),
        )

    @cached_property
    def check(self) -> DataCheck:
        """Do the saved splits add up to the expenses? Reported, never corrected."""
        wrong = (
            select(Expense.id)
            .outerjoin(ExpenseSplit, ExpenseSplit.expense_id == Expense.id)
            .where(*self.where)
            .group_by(Expense.id, Expense.amount_minor)
            .having(
                or_(
                    func.coalesce(func.sum(ExpenseSplit.paid_amount_minor), 0) != Expense.amount_minor,
                    func.coalesce(func.sum(ExpenseSplit.share_amount_minor), 0) != Expense.amount_minor,
                )
            )
        )
        unreconciled = self.db.scalar(select(func.count()).select_from(wrong.subquery())) or 0
        other = self.db.scalar(
            select(func.count(Expense.id)).where(
                Expense.trip_id == self.trip.id, Expense.status == ACTIVE, Expense.currency != self.trip.currency
            )
        ) or 0
        balances_ok = self.ledger.problem is None
        return DataCheck(
            ok=not unreconciled and not other and balances_ok,
            unreconciled_expenses=unreconciled, other_currency_expenses=other, balances_ok=balances_ok,
        )

    @cached_property
    def categories(self) -> list[CategoryRow]:
        rows = self.db.execute(
            select(Expense.category_id, func.sum(Expense.amount_minor), func.count(Expense.id))
            .where(*self.where)
            .group_by(Expense.category_id)
        ).all()
        percent = percentages({cid: int(total) for cid, total, _ in rows})
        return sorted(
            (
                CategoryRow(category=self.category_index[cid], total_minor=int(total), expense_count=n, percent_bp=percent[cid])
                for cid, total, n in rows
            ),
            key=lambda c: (-c.total_minor, c.category.sort_order),
        )

    @cached_property
    def _member_sums(self) -> dict[uuid.UUID, tuple[int, int, int, int]]:
        """{user: (paid, share, expenses paid for, expenses taken part in)}"""
        return {
            uid: (int(paid), int(share), int(payer), int(participant))
            for uid, paid, share, payer, participant in self.db.execute(
                select(
                    ExpenseSplit.user_id,
                    func.sum(ExpenseSplit.paid_amount_minor),
                    func.sum(ExpenseSplit.share_amount_minor),
                    func.sum(case((ExpenseSplit.is_payer, 1), else_=0)),
                    func.sum(case((ExpenseSplit.is_participant, 1), else_=0)),
                )
                .join(Expense, Expense.id == ExpenseSplit.expense_id)
                .where(*self.where)
                .group_by(ExpenseSplit.user_id)
            )
        }

    @cached_property
    def members(self) -> list[MemberRow]:
        """Active members, and former ones the trip's money is still about."""
        sums = self._member_sums
        paid_bp = percentages({uid: s[0] for uid, s in sums.items()})
        share_bp = percentages({uid: s[1] for uid, s in sums.items()})
        rows = []
        for user, role, status in self.db.execute(
            select(User, TripMember.role, TripMember.status)
            .join(TripMember, TripMember.user_id == User.id)
            .where(TripMember.trip_id == self.trip.id)
        ):
            active = status == MembershipStatus.ACTIVE.value
            if not active and user.id not in sums and user.id not in self.ledger.ledgers:
                continue
            paid, share, paid_count, part_count = sums.get(user.id, (0, 0, 0, 0))
            balance = self.ledger.ledgers.get(user.id, Ledger(user_id=user.id))
            rows.append(
                MemberRow(
                    user=_summary(user),
                    role=role if active else None,
                    is_active_member=active,
                    paid_minor=paid,
                    paid_percent_bp=paid_bp.get(user.id, 0),
                    share_minor=share,
                    share_percent_bp=share_bp.get(user.id, 0),
                    net_minor=paid - share,
                    paid_count=paid_count,
                    participated_count=part_count,
                    settlements_paid_minor=balance.settled_paid_minor,
                    settlements_received_minor=balance.settled_received_minor,
                    outstanding_minor=balance.adjusted_minor,
                    status=balance.status,
                )
            )
        return sorted(rows, key=lambda m: (-m.paid_minor, -m.share_minor, m.user.full_name.lower(), str(m.user.id)))

    def trend(self, granularity: str = "auto") -> TrendReport:
        rows = self.db.execute(
            select(Expense.expense_date, func.sum(Expense.amount_minor), func.count(Expense.id))
            .where(*self.where)
            .group_by(Expense.expense_date)
        ).all()
        return build_trend(
            [(day, int(total), n) for day, total, n in rows], granularity, self.period.date_from, self.period.date_to
        )

    @cached_property
    def budget(self) -> BudgetReport:
        actual = selected = self.summary.total_expenses_minor
        if self.filtered:
            actual = int(self.db.scalar(select(func.sum(Expense.amount_minor)).where(*self._whole_trip())) or 0)
        planned = self.trip.estimated_budget
        return build_budget(None if planned is None else to_minor(planned, self.trip.currency), actual, selected)

    # --- Lists --------------------------------------------------------------------------------------

    def _read(self, stmt: Select) -> list[ReportExpense]:
        expenses = self.db.scalars(_full_load(stmt)).unique().all()
        shares = {
            (expense_id, user_id): share
            for expense_id, user_id, share in self.db.execute(
                select(ExpenseSplit.expense_id, ExpenseSplit.user_id, ExpenseSplit.share_amount_minor).where(
                    ExpenseSplit.expense_id.in_([e.id for e in expenses]), ExpenseSplit.is_participant
                )
            )
        }

        def by_name(p: ExpensePayer | ExpenseParticipant) -> tuple[str, str]:
            return p.user.full_name.lower(), str(p.user_id)

        return [
            ReportExpense(
                id=e.id,
                title=e.title,
                category=CategoryRead.model_validate(e.category),
                amount_minor=e.amount_minor,
                expense_date=e.expense_date,
                payers=[
                    ReportPayer(user=_summary(p.user), amount_minor=p.paid_amount_minor)
                    for p in sorted(e.payers, key=lambda p: (-p.paid_amount_minor, *by_name(p)))
                ],
                participants=[
                    ReportParticipant(user=_summary(p.user), share_minor=shares.get((e.id, p.user_id)))
                    for p in sorted(e.participants, key=by_name)
                ],
                created_by=_summary(e.creator),
            )
            for e in expenses
        ]

    def expenses(self, sort: str, offset: int, limit: int) -> list[ReportExpense]:
        return self._read(select(Expense).where(*self.where).order_by(*_sort_order(sort)).offset(offset).limit(limit))

    def every_expense(self, sort: str = "oldest") -> Iterator[ReportExpense]:
        """For exports: in batches, all from the same snapshot."""
        count = self.summary.expense_count
        if count > MAX_EXPORT_EXPENSES:
            raise ExportTooLarge()
        for offset in range(0, count, BATCH):
            yield from self.expenses(sort, offset, BATCH)

    def member_categories(self, user_id: uuid.UUID) -> list[MemberCategoryRow]:
        rows = self.db.execute(
            select(
                Expense.category_id,
                func.sum(ExpenseSplit.share_amount_minor),
                func.sum(ExpenseSplit.paid_amount_minor),
                func.count(Expense.id),
            )
            .join(ExpenseSplit, and_(ExpenseSplit.expense_id == Expense.id, ExpenseSplit.user_id == user_id))
            .where(*self.where)
            .group_by(Expense.category_id)
        ).all()
        percent = percentages({r[0]: int(r[1]) for r in rows})
        return sorted(
            (
                MemberCategoryRow(
                    category=self.category_index[cid], share_minor=int(share), paid_minor=int(paid), expense_count=n,
                    percent_bp=percent[cid],
                )
                for cid, share, paid, n in rows
            ),
            key=lambda c: (-c.share_minor, -c.paid_minor, c.category.sort_order),
        )

    def contributions(self, user_id: uuid.UUID, page: int, page_size: int) -> tuple[list[MemberContribution], int]:
        involved = and_(ExpenseSplit.expense_id == Expense.id, ExpenseSplit.user_id == user_id)
        total = self.db.scalar(select(func.count(Expense.id)).join(ExpenseSplit, involved).where(*self.where)) or 0
        rows = self.db.execute(
            select(Expense, ExpenseSplit)
            .join(ExpenseSplit, involved)
            .where(*self.where)
            .options(joinedload(Expense.category, innerjoin=True))
            .order_by(*_sort_order("newest"))
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        return [
            MemberContribution(
                expense_id=e.id, title=e.title, category=CategoryRead.model_validate(e.category), expense_date=e.expense_date,
                amount_minor=e.amount_minor, paid_minor=s.paid_amount_minor, share_minor=s.share_amount_minor,
                net_minor=s.net_amount_minor,
            )
            for e, s in rows
        ], total


# --- Service --------------------------------------------------------------------------------------


def _pages(total: int, page_size: int) -> int:
    return math.ceil(total / page_size) if total else 0


class ReportService:
    def __init__(self, db: Session, today: date | None = None) -> None:
        self.db = db
        self._today = today

    def open(self, user: User, trip_id: uuid.UUID, query: ReportQuery) -> Report:
        """Check access and the filters, and start reading one snapshot."""
        period = resolve_period(query, self._today or datetime.now(query.zone).date())
        self._snapshot()
        row = TripRepository(self.db).get_for_user(trip_id, user.id)
        if row is None:
            raise TripNotFound()
        ensure_trip_permission(row.role, TripPermission.VIEW_REPORTS)
        return Report(db=self.db, trip=row.trip, period=period, query=query)

    def _snapshot(self) -> None:
        # Signing in already opened a transaction at the default isolation level: end it first.
        self.db.commit()
        if self.db.get_bind().dialect.name == "postgresql":
            self.db.connection(execution_options={"isolation_level": "REPEATABLE READ", "postgresql_readonly": True})

    def overview(self, user: User, trip_id: uuid.UUID, query: ReportQuery, granularity: str) -> ReportOverview:
        r = self.open(user, trip_id, query)
        return ReportOverview(
            scope=r.scope, summary=r.summary, categories=r.categories, members=r.members, trend=r.trend(granularity),
            budget=r.budget, check=r.check,
        )

    def summary(self, user: User, trip_id: uuid.UUID, query: ReportQuery) -> SummaryResponse:
        r = self.open(user, trip_id, query)
        return SummaryResponse(scope=r.scope, summary=r.summary, check=r.check)

    def categories(self, user: User, trip_id: uuid.UUID, query: ReportQuery) -> CategoriesResponse:
        r = self.open(user, trip_id, query)
        return CategoriesResponse(scope=r.scope, categories=r.categories)

    def members(self, user: User, trip_id: uuid.UUID, query: ReportQuery) -> MembersResponse:
        r = self.open(user, trip_id, query)
        return MembersResponse(scope=r.scope, members=r.members)

    def trends(self, user: User, trip_id: uuid.UUID, query: ReportQuery, granularity: str) -> TrendsResponse:
        r = self.open(user, trip_id, query)
        return TrendsResponse(scope=r.scope, trend=r.trend(granularity))

    def budget(self, user: User, trip_id: uuid.UUID, query: ReportQuery) -> BudgetResponse:
        r = self.open(user, trip_id, query)
        return BudgetResponse(scope=r.scope, budget=r.budget)

    def top_expenses(
        self, user: User, trip_id: uuid.UUID, query: ReportQuery, *, sort: str, page: int, page_size: int
    ) -> TopExpensesResponse:
        r = self.open(user, trip_id, query)
        total = r.summary.expense_count
        return TopExpensesResponse(
            scope=r.scope, items=r.expenses(sort, (page - 1) * page_size, page_size), total=total, page=page,
            page_size=page_size, pages=_pages(total, page_size),
        )

    def member(
        self, user: User, trip_id: uuid.UUID, member_user_id: uuid.UUID, query: ReportQuery, *, page: int, page_size: int
    ) -> MemberReport:
        r = self.open(user, trip_id, query)
        member = next((m for m in r.members if m.user.id == member_user_id), None)
        if member is None:
            raise ReportMemberNotFound()
        contributions, total = r.contributions(member_user_id, page, page_size)
        payments, payment_count = self.settlements(user, trip_id, member_user_id, SETTLEMENTS_SHOWN)
        return MemberReport(
            scope=r.scope, member=member, categories=r.member_categories(member_user_id),
            contributions=contributions, contributions_total=total, page=page, page_size=page_size,
            pages=_pages(total, page_size), settlements=payments, settlements_total=payment_count,
        )

    def settlements(
        self, user: User, trip_id: uuid.UUID, member_user_id: uuid.UUID | None, limit: int
    ) -> tuple[list[MemberSettlement], int]:
        """Confirmed payments only. Leaves out notes and references: reports get passed around."""
        found = SettlementService(self.db).list(
            user, trip_id, SettlementListQuery(member_id=member_user_id, statuses=["confirmed"], page_size=limit)
        )
        return [
            MemberSettlement(
                id=s.id, payer=s.payer, receiver=s.receiver, amount_minor=s.amount_minor, payment_method=s.payment_method,
                confirmed_at=s.confirmed_at,
            )
            for s in found.items
        ], found.total
