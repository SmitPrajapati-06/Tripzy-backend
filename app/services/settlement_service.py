"""Phase 6: trip balances, settlement suggestions and the settlement lifecycle.

Where the numbers come from
---------------------------
* Expense side: the saved Phase 5 rows in ``expense_splits`` of the trip's
  **active** expenses, summed per person in SQL (``GROUP BY user_id``).
  Nothing is recalculated here and nothing is accepted from the client.
* Settlement side: **confirmed** settlements only, summed per person in SQL.
  Pending ones are reported separately and never change a balance.

Integrity
---------
Before balances are trusted, :meth:`BalanceCalculator.integrity` checks every
active expense against its split (missing, stale, out of sync, totals wrong,
other engine version or currency). Problems are **never corrected
silently**: balances still show what is saved, with ``integrity.ok = false``
and the issues; suggestions and recording a payment answer 409
``balances_inconsistent`` until someone recalculates (the split
"Recalculate" action, ``app.scripts.backfill_splits`` or
``app.scripts.reconcile_balances``).

Lifecycle and authorization
---------------------------
* Report (payer): the caller is the payer; the payment is **pending** until the
  receiver confirms it. Record (receiver): the caller is the receiver; it is
  **confirmed** at once (the receiver is the one who can vouch for it).
  Nobody records a payment between two other people, admins included.
* Confirm / reject: the receiver only, while pending. A payer can never
  confirm their own report.
* Cancel a pending payment: its payer, or a trip admin (``settlement:manage``).
* Reverse a confirmed payment: the receiver only, with a reason.
* Viewers are read-only; archived trips are read-only (409 ``trip_archived``).
* The amount must not exceed what the payer still owes or what the receiver is
  still owed, counting payments already awaiting confirmation.

Concurrency: every write locks the trip row, then the settlement row, so two
confirmations (or a confirm and a cancel) can't both succeed; the loser gets
409 ``settlement_not_pending``. ``Idempotency-Key`` on create returns the
original settlement for a retried request. Rows are never deleted.

Tripzy records reported payments; it does not verify bank or UPI transfers.
"""

import math
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from fastapi import status as http_status
from sqlalchemy import and_, case, func, literal, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased
from sqlalchemy.orm.exc import StaleDataError

from app.core.config import get_settings
from app.core.exceptions import AppError, Conflict, PermissionDenied
from app.core.money import format_minor
from app.core.permissions import TripPermission, ensure_trip_permission, has_trip_permission
from app.db.types import utcnow
from app.models import (
    ActivityAction,
    Expense,
    ExpenseParticipant,
    ExpensePayer,
    ExpenseSplit,
    ExpenseSplitCalculation,
    ExpenseStatus,
    MembershipStatus,
    Settlement,
    SettlementStatus,
    TripMember,
    TripStatus,
    User,
)
from app.repositories.trip_repository import TripRepository, TripRow
from app.schemas.membership import UserSummary
from app.schemas.settlement import (
    BalanceSummary,
    IntegrityIssue,
    IntegrityReport,
    MemberBalance,
    SettlementCancel,
    SettlementCreate,
    SettlementListQuery,
    SettlementListResponse,
    SettlementRead,
    SettlementReject,
    SettlementSuggestion,
    SettlementSuggestionsRead,
    TripBalancesRead,
)
from app.services.activity_service import ActivityService
from app.services.notification_events import Notifier
from app.services.settlement_engine import BalanceInvariantError, Ledger, suggest_transfers, verify_balances
from app.services.splitting import ENGINE_VERSION, ParticipantInput, PayerInput, SplitInput, input_fingerprint
from app.services.trip_service import TripArchived, TripNotFound

ACTIVE_EXPENSE = ExpenseStatus.ACTIVE.value
PENDING = SettlementStatus.PENDING.value
CONFIRMED = SettlementStatus.CONFIRMED.value
REJECTED = SettlementStatus.REJECTED.value
CANCELLED = SettlementStatus.CANCELLED.value
ALGORITHM = "greedy-v1"

# --- Errors ----------------------------------------------------------------------------------


class SettlementNotFound(AppError):
    status_code = http_status.HTTP_404_NOT_FOUND
    code = "settlement_not_found"
    message = "Payment not found."


class SettlementNotPending(Conflict):
    code = "settlement_not_pending"


class BalancesInconsistent(Conflict):
    code = "balances_inconsistent"
    message = (
        "Some expense splits don't match their expenses, so balances can't be trusted right now. "
        "Recalculate the affected expenses (see the balance check on the Settlements tab), then try again."
    )


class SettlementInvalid(AppError):
    status_code = http_status.HTTP_422_UNPROCESSABLE_CONTENT

    def __init__(self, field_name: str, message: str, *, code: str = "validation_error") -> None:
        super().__init__(message, code=code, details=[{"field": field_name, "message": message}])


# --- Balance calculation -----------------------------------------------------------------------


@dataclass
class PairTotals:
    """Settlement sums by (payer, receiver) for one status."""

    by_pair: dict[tuple[uuid.UUID, uuid.UUID], int] = field(default_factory=dict)
    count: int = 0

    def paid_by(self) -> dict[uuid.UUID, int]:
        out: dict[uuid.UUID, int] = defaultdict(int)
        for (payer, _), amount in self.by_pair.items():
            out[payer] += amount
        return out

    def received_by(self) -> dict[uuid.UUID, int]:
        out: dict[uuid.UUID, int] = defaultdict(int)
        for (_, receiver), amount in self.by_pair.items():
            out[receiver] += amount
        return out

    @property
    def total(self) -> int:
        return sum(self.by_pair.values())


@dataclass
class TripLedger:
    ledgers: dict[uuid.UUID, Ledger]
    confirmed: PairTotals
    pending: PairTotals
    expense_count: int
    total_expenses_minor: int
    problem: str | None = None  # a broken invariant (reported, never corrected)

    def balances(self) -> dict[uuid.UUID, int]:
        return {uid: ledger.adjusted_minor for uid, ledger in self.ledgers.items()}

    def available(self, payer_id: uuid.UUID, receiver_id: uuid.UUID) -> tuple[int, int]:
        """(what the payer still owes, what the receiver is still owed), both
        net of payments already awaiting confirmation; never below 0."""
        balances = self.balances()
        pending_out = self.pending.paid_by().get(payer_id, 0)
        pending_in = self.pending.received_by().get(receiver_id, 0)
        owes = max(0, -balances.get(payer_id, 0)) - pending_out
        owed = max(0, balances.get(receiver_id, 0)) - pending_in
        return max(0, owes), max(0, owed)


@dataclass
class UserPosition:
    """One person's standing in one trip."""

    ledger: Ledger
    expense_count: int = 0
    total_expenses_minor: int = 0
    pending_paid_minor: int = 0
    pending_received_minor: int = 0
    consistent: bool = True  # the trip's saved splits add up to its expenses


class BalanceCalculator:
    """Aggregates in SQL (a fixed number of queries, no N+1)."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def ledger(self, trip_id: uuid.UUID) -> TripLedger:
        split_rows = self.db.execute(
            select(
                ExpenseSplit.user_id,
                func.coalesce(func.sum(ExpenseSplit.paid_amount_minor), 0),
                func.coalesce(func.sum(ExpenseSplit.share_amount_minor), 0),
            )
            .join(Expense, Expense.id == ExpenseSplit.expense_id)
            .where(Expense.trip_id == trip_id, Expense.status == ACTIVE_EXPENSE)
            .group_by(ExpenseSplit.user_id)
        ).all()
        expense_count, expense_total = self.db.execute(
            select(func.count(Expense.id), func.coalesce(func.sum(Expense.amount_minor), 0)).where(
                Expense.trip_id == trip_id, Expense.status == ACTIVE_EXPENSE
            )
        ).one()
        settlement_rows = self.db.execute(
            select(
                Settlement.payer_id,
                Settlement.receiver_id,
                Settlement.status,
                func.sum(Settlement.amount_minor),
                func.count(Settlement.id),
            )
            .where(Settlement.trip_id == trip_id, Settlement.status.in_((PENDING, CONFIRMED)))
            .group_by(Settlement.payer_id, Settlement.receiver_id, Settlement.status)
        ).all()

        confirmed, pending = PairTotals(), PairTotals()
        for payer, receiver, status, amount, count in settlement_rows:
            target = confirmed if status == CONFIRMED else pending
            target.by_pair[(payer, receiver)] = int(amount)
            target.count += int(count)

        paid_set, received_set = confirmed.paid_by(), confirmed.received_by()
        people = {r[0] for r in split_rows} | set(paid_set) | set(received_set)
        sums = {uid: (int(paid), int(share)) for uid, paid, share in split_rows}
        ledgers = {
            uid: Ledger(
                user_id=uid,
                paid_minor=sums.get(uid, (0, 0))[0],
                share_minor=sums.get(uid, (0, 0))[1],
                settled_paid_minor=paid_set.get(uid, 0),
                settled_received_minor=received_set.get(uid, 0),
            )
            for uid in people
        }
        try:
            verify_balances(ledgers.values())
            problem = None
        except BalanceInvariantError as exc:
            problem = str(exc)
        return TripLedger(ledgers, confirmed, pending, int(expense_count), int(expense_total), problem)

    def user_positions(self, user_id: uuid.UUID, trip_ids: list[uuid.UUID]) -> dict[uuid.UUID, UserPosition]:
        """One person's numbers in many trips, in three queries. The same rows
        and the same formula (``Ledger``) as :meth:`ledger`, for the dashboard."""
        if not trip_ids:
            return {}
        in_scope = (Expense.trip_id.in_(trip_ids), Expense.status == ACTIVE_EXPENSE)
        spent = {
            trip_id: (int(count), int(total))
            for trip_id, count, total in self.db.execute(
                select(Expense.trip_id, func.count(Expense.id), func.sum(Expense.amount_minor))
                .where(*in_scope)
                .group_by(Expense.trip_id)
            )
        }
        mine = ExpenseSplit.user_id == user_id
        zero = literal(0)
        split = {
            row[0]: tuple(int(v) for v in row[1:])
            for row in self.db.execute(
                select(
                    Expense.trip_id,
                    func.sum(case((mine, ExpenseSplit.paid_amount_minor), else_=zero)),
                    func.sum(case((mine, ExpenseSplit.share_amount_minor), else_=zero)),
                    func.sum(ExpenseSplit.paid_amount_minor),
                    func.sum(ExpenseSplit.share_amount_minor),
                )
                .join(Expense, Expense.id == ExpenseSplit.expense_id)
                .where(*in_scope)
                .group_by(Expense.trip_id)
            )
        }
        payments: dict[tuple[uuid.UUID, str, bool], int] = defaultdict(int)
        for trip_id, status, payer_id, amount in self.db.execute(
            select(Settlement.trip_id, Settlement.status, Settlement.payer_id, func.sum(Settlement.amount_minor))
            .where(
                Settlement.trip_id.in_(trip_ids),
                Settlement.status.in_((PENDING, CONFIRMED)),
                or_(Settlement.payer_id == user_id, Settlement.receiver_id == user_id),
            )
            .group_by(Settlement.trip_id, Settlement.status, Settlement.payer_id)
        ):
            payments[(trip_id, status, payer_id == user_id)] += int(amount)

        out: dict[uuid.UUID, UserPosition] = {}
        for trip_id in trip_ids:
            count, total = spent.get(trip_id, (0, 0))
            my_paid, my_share, all_paid, all_share = split.get(trip_id, (0, 0, 0, 0))
            out[trip_id] = UserPosition(
                ledger=Ledger(
                    user_id=user_id,
                    paid_minor=my_paid,
                    share_minor=my_share,
                    settled_paid_minor=payments[(trip_id, CONFIRMED, True)],
                    settled_received_minor=payments[(trip_id, CONFIRMED, False)],
                ),
                expense_count=count,
                total_expenses_minor=total,
                pending_paid_minor=payments[(trip_id, PENDING, True)],
                pending_received_minor=payments[(trip_id, PENDING, False)],
                consistent=all_paid == all_share == total,
            )
        return out

    def integrity(self, trip_id: uuid.UUID, currency: str) -> IntegrityReport:
        """Compare every active expense with its saved split. Reports, never fixes.

        Reads plain columns, not objects: this runs on every balance and it has to
        look at the whole trip."""
        in_trip = (Expense.trip_id == trip_id, Expense.status == ACTIVE_EXPENSE)
        expenses = self.db.execute(
            select(Expense.id, Expense.title, Expense.amount_minor, Expense.currency, Expense.split_type)
            .where(*in_trip)
            .order_by(Expense.expense_date, Expense.created_at, Expense.id)
        ).all()
        if not expenses:
            return IntegrityReport(ok=True, checked_expenses=0, issues=[])
        ids = select(Expense.id).where(*in_trip)
        payers: dict[uuid.UUID, list[PayerInput]] = defaultdict(list)
        for expense_id, user_id, amount in self.db.execute(
            select(ExpensePayer.expense_id, ExpensePayer.user_id, ExpensePayer.paid_amount_minor)
            .where(ExpensePayer.expense_id.in_(ids))
        ):
            payers[expense_id].append(PayerInput(user_id, amount))
        participants: dict[uuid.UUID, list[ParticipantInput]] = defaultdict(list)
        for expense_id, user_id, value in self.db.execute(
            select(ExpenseParticipant.expense_id, ExpenseParticipant.user_id, ExpenseParticipant.split_value)
            .where(ExpenseParticipant.expense_id.in_(ids))
        ):
            participants[expense_id].append(ParticipantInput(user_id, value))

        def fingerprint(expense) -> str:
            return input_fingerprint(
                SplitInput(
                    amount_minor=expense.amount_minor,
                    currency=expense.currency,
                    split_type=expense.split_type,
                    payers=tuple(payers[expense.id]),
                    participants=tuple(participants[expense.id]),
                )
            )

        latest_rev = (
            select(ExpenseSplitCalculation.expense_id, func.max(ExpenseSplitCalculation.revision).label("rev"))
            .where(ExpenseSplitCalculation.expense_id.in_(ids))
            .group_by(ExpenseSplitCalculation.expense_id)
            .subquery()
        )
        latest = {
            row.expense_id: row
            for row in self.db.execute(
                select(
                    ExpenseSplitCalculation.expense_id,
                    ExpenseSplitCalculation.id,
                    ExpenseSplitCalculation.input_hash,
                    ExpenseSplitCalculation.engine_version,
                ).join(
                    latest_rev,
                    and_(
                        latest_rev.c.expense_id == ExpenseSplitCalculation.expense_id,
                        latest_rev.c.rev == ExpenseSplitCalculation.revision,
                    ),
                )
            )
        }
        sums = {
            row.expense_id: row
            for row in self.db.execute(
                select(
                    ExpenseSplit.expense_id,
                    func.count(ExpenseSplit.id).label("rows"),
                    func.sum(ExpenseSplit.paid_amount_minor).label("paid"),
                    func.sum(ExpenseSplit.share_amount_minor).label("share"),
                    func.sum(ExpenseSplit.net_amount_minor).label("net"),
                    func.count(func.distinct(ExpenseSplit.calculation_id)).label("calcs"),
                )
                .where(ExpenseSplit.expense_id.in_(ids))
                .group_by(ExpenseSplit.expense_id)
            )
        }

        # Rows that belong to their expense's latest calculation (no MIN(uuid): PostgreSQL has none).
        latest_ids = {row.id for row in latest.values()}
        current_rows: dict[uuid.UUID, int] = defaultdict(int)
        for expense_id, calculation_id, count in self.db.execute(
            select(ExpenseSplit.expense_id, ExpenseSplit.calculation_id, func.count(ExpenseSplit.id))
            .where(ExpenseSplit.expense_id.in_(ids))
            .group_by(ExpenseSplit.expense_id, ExpenseSplit.calculation_id)
        ):
            if calculation_id in latest_ids:
                current_rows[expense_id] += count

        issues: list[IntegrityIssue] = []

        def issue(code: str, message: str, expense) -> None:
            issues.append(IntegrityIssue(code=code, message=message, expense_id=expense.id, expense_title=expense.title))

        for expense in expenses:
            calc, agg = latest.get(expense.id), sums.get(expense.id)
            if expense.currency != currency:
                issue("currency_mismatch", f"Recorded in {expense.currency}, but the trip uses {currency}.", expense)
            if calc is None or agg is None:
                issue("split_missing", "This expense has no saved split yet.", expense)
                continue
            if agg.calcs != 1 or current_rows.get(expense.id, 0) != agg.rows:
                issue("split_out_of_sync", "The saved split rows don't match the latest calculation.", expense)
            if int(agg.share) != expense.amount_minor or int(agg.paid) != expense.amount_minor or int(agg.net) != 0:
                issue(
                    "split_totals_mismatch",
                    f"Saved shares add up to {format_minor(int(agg.share), currency)} and payments to "
                    f"{format_minor(int(agg.paid), currency)}, but the expense is "
                    f"{format_minor(expense.amount_minor, currency)}.",
                    expense,
                )
            if calc.engine_version != ENGINE_VERSION:
                issue(
                    "engine_version_mismatch",
                    f"Calculated with splitting engine v{calc.engine_version}; the current engine is v{ENGINE_VERSION}.",
                    expense,
                )
            elif calc.input_hash != fingerprint(expense):
                issue("split_stale", "The expense changed after its split was calculated.", expense)
        return IntegrityReport(ok=not issues, checked_expenses=len(expenses), issues=issues)


# --- Helpers --------------------------------------------------------------------------------------


def _summary(user: User | None) -> UserSummary | None:
    if user is None:
        return None
    return UserSummary(id=user.id, full_name=user.full_name, avatar_id=user.avatar_id)


def _pages(total: int, page_size: int) -> int:
    return math.ceil(total / page_size) if total else 0


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _start_of(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


def settlements_url(trip_id: uuid.UUID) -> str:
    return f"{get_settings().frontend_url}/trips/{trip_id}/settlements"


@dataclass
class Membership:
    role: str | None  # None: not an active member
    active: bool


@dataclass
class Outcome:
    """A write's result; ``created`` is False for a replayed request."""

    settlement: SettlementRead
    created: bool = True


class SettlementService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.trips = TripRepository(db)
        self.calculator = BalanceCalculator(db)

    # --- Access -------------------------------------------------------------------------------

    def _load(self, user: User, trip_id: uuid.UUID, *, for_update: bool = False) -> TripRow:
        row = self.trips.get_for_user(trip_id, user.id, for_update=for_update)
        if row is None:
            raise TripNotFound()
        return row

    @staticmethod
    def _writable(row: TripRow) -> None:
        if row.trip.status == TripStatus.ARCHIVED.value:
            raise TripArchived("Archived trips are read-only. Restore the trip to record or change payments.")

    def _memberships(self, trip_id: uuid.UUID) -> dict[uuid.UUID, Membership]:
        """Everyone who has ever been on the trip: active members with their role."""
        out: dict[uuid.UUID, Membership] = {}
        for user_id, role, status in self.db.execute(
            select(TripMember.user_id, TripMember.role, TripMember.status).where(TripMember.trip_id == trip_id)
        ):
            active = status == MembershipStatus.ACTIVE.value
            if active or user_id not in out:
                out[user_id] = Membership(role=role if active else None, active=active)
        return out

    def _users(self, ids: set[uuid.UUID]) -> dict[uuid.UUID, User]:
        if not ids:
            return {}
        return {u.id: u for u in self.db.scalars(select(User).where(User.id.in_(ids)))}

    # --- Balances -------------------------------------------------------------------------------

    def balances(self, user: User, trip_id: uuid.UUID) -> TripBalancesRead:
        row = self._load(user, trip_id)
        ensure_trip_permission(row.role, TripPermission.VIEW_BALANCES)
        ledger = self.calculator.ledger(trip_id)
        integrity = self.calculator.integrity(trip_id, row.trip.currency)
        if ledger.problem:
            integrity.issues.append(
                IntegrityIssue(code="balances_unbalanced", message=f"Trip balances don't add up: {ledger.problem}.")
            )
            integrity.ok = False
        memberships = self._memberships(trip_id)

        people = set(ledger.ledgers) | {uid for uid, m in memberships.items() if m.active}
        users = self._users(people)
        pending_out, pending_in = ledger.pending.paid_by(), ledger.pending.received_by()
        members = []
        for uid in people:
            l = ledger.ledgers.get(uid, Ledger(user_id=uid))
            membership = memberships.get(uid, Membership(role=None, active=False))
            members.append(
                MemberBalance(
                    user=_summary(users[uid]),
                    role=membership.role,
                    is_active_member=membership.active,
                    paid_minor=l.paid_minor,
                    share_minor=l.share_minor,
                    expense_net_minor=l.expense_net_minor,
                    settlements_paid_minor=l.settled_paid_minor,
                    settlements_received_minor=l.settled_received_minor,
                    adjusted_minor=l.adjusted_minor,
                    status=l.status,
                    pending_outgoing_minor=pending_out.get(uid, 0),
                    pending_incoming_minor=pending_in.get(uid, 0),
                )
            )
        members.sort(key=lambda m: (not m.is_active_member, m.user.full_name.lower(), str(m.user.id)))
        outstanding = sum(-m.adjusted_minor for m in members if m.adjusted_minor < 0)
        settled = sum(1 for m in members if m.status == "settled")
        return TripBalancesRead(
            trip_id=trip_id,
            currency=row.trip.currency,
            generated_at=utcnow(),
            integrity=integrity,
            summary=BalanceSummary(
                expense_count=ledger.expense_count,
                total_expenses_minor=ledger.total_expenses_minor,
                confirmed_settlement_count=ledger.confirmed.count,
                confirmed_settled_minor=ledger.confirmed.total,
                pending_count=ledger.pending.count,
                pending_minor=ledger.pending.total,
                outstanding_minor=outstanding,
                members_settled=settled,
                people_count=len(members),
                all_settled=outstanding == 0,
            ),
            members=members,
            my_balance=next((m for m in members if m.user.id == user.id), None),
        )

    def suggestions(self, user: User, trip_id: uuid.UUID) -> SettlementSuggestionsRead:
        row = self._load(user, trip_id)
        ensure_trip_permission(row.role, TripPermission.VIEW_BALANCES)
        if not self.calculator.integrity(trip_id, row.trip.currency).ok:
            raise BalancesInconsistent()
        ledger = self.calculator.ledger(trip_id)
        if ledger.problem:
            raise BalancesInconsistent()
        transfers = suggest_transfers(ledger.balances())
        memberships = self._memberships(trip_id)
        users = self._users({t.payer_id for t in transfers} | {t.receiver_id for t in transfers})
        items = []
        for t in transfers:
            pending = min(t.amount_minor, ledger.pending.by_pair.get((t.payer_id, t.receiver_id), 0))
            remaining = t.amount_minor - pending
            items.append(
                SettlementSuggestion(
                    payer=_summary(users[t.payer_id]),
                    receiver=_summary(users[t.receiver_id]),
                    amount_minor=t.amount_minor,
                    pending_minor=pending,
                    remaining_minor=remaining,
                    status="open" if pending == 0 else "awaiting_confirmation" if remaining == 0 else "partly_reported",
                    payer_is_active_member=memberships.get(t.payer_id, Membership(None, False)).active,
                    receiver_is_active_member=memberships.get(t.receiver_id, Membership(None, False)).active,
                )
            )
        return SettlementSuggestionsRead(
            trip_id=trip_id,
            currency=row.trip.currency,
            generated_at=utcnow(),
            algorithm=ALGORITHM,
            items=items,
            all_settled=not transfers,
        )

    # --- Reading settlements -----------------------------------------------------------------

    def _flags(self, s: Settlement, row: TripRow, user: User) -> dict[str, bool]:
        writable = row.trip.status != TripStatus.ARCHIVED.value
        participates = has_trip_permission(row.role, TripPermission.PARTICIPATE_IN_SETTLEMENTS)
        manages = has_trip_permission(row.role, TripPermission.MANAGE_SETTLEMENTS)
        is_receiver = participates and user.id == s.receiver_id
        pending = s.status == PENDING
        return {
            "can_confirm": writable and pending and is_receiver,
            "can_reject": writable and pending and is_receiver,
            "can_cancel": writable and pending and (manages or (participates and user.id in (s.payer_id, s.created_by))),
            "can_reverse": writable and s.status == CONFIRMED and is_receiver,
        }

    def _serialize(self, items: list[Settlement], row: TripRow, user: User) -> list[SettlementRead]:
        ids: set[uuid.UUID] = set()
        for s in items:
            ids |= {s.payer_id, s.receiver_id, s.created_by}
            ids |= {i for i in (s.confirmed_by, s.rejected_by, s.cancelled_by) if i}
        users = self._users(ids)
        get = lambda uid: _summary(users.get(uid)) if uid else None  # noqa: E731
        return [
            SettlementRead(
                id=s.id,
                trip_id=s.trip_id,
                payer=get(s.payer_id),
                receiver=get(s.receiver_id),
                amount_minor=s.amount_minor,
                currency=s.currency,
                status=s.status,
                display_status=s.display_status,
                payment_method=s.payment_method,
                reference=s.reference,
                note=s.note,
                created_by=get(s.created_by),
                recorded_by_receiver=s.created_by == s.receiver_id,
                created_at=s.created_at,
                updated_at=s.updated_at,
                confirmed_by=get(s.confirmed_by),
                confirmed_at=s.confirmed_at,
                rejected_by=get(s.rejected_by),
                rejected_at=s.rejected_at,
                rejection_reason=s.rejection_reason,
                cancelled_by=get(s.cancelled_by),
                cancelled_at=s.cancelled_at,
                cancellation_reason=s.cancellation_reason,
                version=s.version,
                **self._flags(s, row, user),
            )
            for s in items
        ]

    def _settlement(self, trip_id: uuid.UUID, settlement_id: uuid.UUID, *, for_update: bool = False) -> Settlement:
        stmt = select(Settlement).where(Settlement.id == settlement_id, Settlement.trip_id == trip_id)
        if for_update:
            stmt = stmt.with_for_update()
        settlement = self.db.scalar(stmt)
        if settlement is None:
            raise SettlementNotFound()
        return settlement

    def get(self, user: User, trip_id: uuid.UUID, settlement_id: uuid.UUID) -> SettlementRead:
        row = self._load(user, trip_id)
        ensure_trip_permission(row.role, TripPermission.VIEW_BALANCES)
        return self._serialize([self._settlement(trip_id, settlement_id)], row, user)[0]

    def list(self, user: User, trip_id: uuid.UUID, query: SettlementListQuery) -> SettlementListResponse:
        row = self._load(user, trip_id)
        ensure_trip_permission(row.role, TripPermission.VIEW_BALANCES)
        filters = [Settlement.trip_id == trip_id]
        if query.member_id:
            filters.append(or_(Settlement.payer_id == query.member_id, Settlement.receiver_id == query.member_id))
        if query.payer_id:
            filters.append(Settlement.payer_id == query.payer_id)
        if query.receiver_id:
            filters.append(Settlement.receiver_id == query.receiver_id)
        if query.statuses:
            wanted = []
            for value in set(query.statuses):
                if value == "reversed":
                    wanted.append(and_(Settlement.status == CANCELLED, Settlement.confirmed_at.is_not(None)))
                elif value == CANCELLED:
                    wanted.append(and_(Settlement.status == CANCELLED, Settlement.confirmed_at.is_(None)))
                else:
                    wanted.append(Settlement.status == value)
            filters.append(or_(*wanted))
        if query.date_from:
            filters.append(Settlement.created_at >= _start_of(query.date_from))
        if query.date_to:
            filters.append(Settlement.created_at < _start_of(query.date_to + timedelta(days=1)))
        if query.q:
            payer, receiver = aliased(User), aliased(User)
            term = f"%{_escape_like(query.q.lower())}%"
            matching = (
                select(Settlement.id)
                .join(payer, payer.id == Settlement.payer_id)
                .join(receiver, receiver.id == Settlement.receiver_id)
                .where(
                    Settlement.trip_id == trip_id,
                    or_(
                        func.lower(payer.full_name).like(term, escape="\\"),
                        func.lower(receiver.full_name).like(term, escape="\\"),
                        func.lower(func.coalesce(Settlement.reference, "")).like(term, escape="\\"),
                        func.lower(func.coalesce(Settlement.note, "")).like(term, escape="\\"),
                    ),
                )
            )
            filters.append(Settlement.id.in_(matching))

        order = {
            "oldest": [Settlement.created_at.asc(), Settlement.id.asc()],
            "amount_desc": [Settlement.amount_minor.desc(), Settlement.created_at.desc(), Settlement.id.desc()],
            "amount_asc": [Settlement.amount_minor.asc(), Settlement.created_at.desc(), Settlement.id.desc()],
        }.get(query.sort, [Settlement.created_at.desc(), Settlement.id.desc()])
        total = self.db.scalar(select(func.count(Settlement.id)).where(*filters)) or 0
        items = list(
            self.db.scalars(
                select(Settlement)
                .where(*filters)
                .order_by(*order)
                .offset((query.page - 1) * query.page_size)
                .limit(query.page_size)
            )
        )
        waiting = self.db.scalar(
            select(func.count(Settlement.id)).where(
                Settlement.trip_id == trip_id, Settlement.status == PENDING, Settlement.receiver_id == user.id
            )
        ) or 0
        return SettlementListResponse(
            items=self._serialize(items, row, user),
            total=total,
            page=query.page,
            page_size=query.page_size,
            pages=_pages(total, query.page_size),
            awaiting_my_confirmation=waiting if has_trip_permission(row.role, TripPermission.PARTICIPATE_IN_SETTLEMENTS) else 0,
        )

    # --- Writes ----------------------------------------------------------------------------------

    def _log(self, s: Settlement, actor_id: uuid.UUID, action: ActivityAction, extra: dict | None = None) -> None:
        details = {"amount_minor": s.amount_minor, "currency": s.currency, "payment_method": s.payment_method}
        details.update(extra or {})
        target = s.receiver_id if actor_id == s.payer_id else s.payer_id
        before, after = {
            ActivityAction.SETTLEMENT_REPORTED: (None, PENDING),
            ActivityAction.SETTLEMENT_RECORDED: (None, CONFIRMED),
            ActivityAction.SETTLEMENT_CONFIRMED: (PENDING, CONFIRMED),
            ActivityAction.SETTLEMENT_REJECTED: (PENDING, REJECTED),
            ActivityAction.SETTLEMENT_CANCELLED: (PENDING, CANCELLED),
            ActivityAction.SETTLEMENT_REVERSED: (CONFIRMED, "reversed"),
        }[action]
        new: dict = {"status": after}
        if before is None:
            new |= {"amount_minor": s.amount_minor, "payment_method": s.payment_method}
        ActivityService(self.db).create_activity(
            action, actor_id=actor_id, trip_id=s.trip_id, target_user_id=target, settlement_id=s.id, entity_id=s.id,
            old={"status": before} if before else None, new=new, details=details,
            key=f"{action.value}:{s.id}",  # each of these happens to a payment at most once
        )

    def _replay(self, user: User, trip_id: uuid.UUID, settlement_id: uuid.UUID) -> Outcome:
        row = self._load(user, trip_id)
        settlement = self._settlement(trip_id, settlement_id)
        return Outcome(self._serialize([settlement], row, user)[0], created=False)

    def _existing(self, user: User, key: str) -> uuid.UUID | None:
        return self.db.scalar(
            select(Settlement.id).where(Settlement.created_by == user.id, Settlement.client_request_id == key)
        )

    def create(self, user: User, trip_id: uuid.UUID, data: SettlementCreate, client_request_id: str | None = None) -> Outcome:
        row = self._load(user, trip_id, for_update=True)
        if client_request_id:
            existing = self._existing(user, client_request_id)
            if existing is not None:
                self.db.rollback()
                return self._replay(user, trip_id, existing)
        if not has_trip_permission(row.role, TripPermission.PARTICIPATE_IN_SETTLEMENTS):
            raise PermissionDenied("Viewers can't record payments.")
        self._writable(row)
        trip = row.trip

        if data.payer_id == data.receiver_id:
            raise SettlementInvalid("receiver_id", "The payer and the receiver must be different people.")
        if user.id not in (data.payer_id, data.receiver_id):
            raise PermissionDenied(
                "You can only record payments you made or received. Ask the people involved to record it themselves."
            )
        if data.currency is not None and data.currency.upper() != trip.currency:
            raise SettlementInvalid(
                "currency", f"Payments in this trip are in {trip.currency}. Currency conversion isn't supported."
            )
        reporting = user.id == data.payer_id  # else: the receiver records a payment they got
        counterparty_id = data.receiver_id if reporting else data.payer_id
        counter_field = "receiver_id" if reporting else "payer_id"
        memberships = self._memberships(trip_id)
        counterparty = self.db.get(User, counterparty_id)
        membership = memberships.get(counterparty_id)
        if counterparty is None or membership is None:
            raise SettlementInvalid(counter_field, "That person isn't part of this trip.")
        if reporting:
            if not membership.active:
                raise SettlementInvalid(
                    counter_field,
                    f"{counterparty.full_name} has left the trip, so they can't confirm a payment. "
                    "They can still record it as received if they rejoin.",
                )
            if not has_trip_permission(membership.role, TripPermission.PARTICIPATE_IN_SETTLEMENTS):
                raise SettlementInvalid(
                    counter_field,
                    f"{counterparty.full_name} is a viewer and can't confirm payments. "
                    "A trip admin can change their role.",
                )

        if not self.calculator.integrity(trip_id, trip.currency).ok:
            raise BalancesInconsistent()
        ledger = self.calculator.ledger(trip_id)
        if ledger.problem:
            raise BalancesInconsistent()
        owes, owed = ledger.available(data.payer_id, data.receiver_id)
        users = self._users({data.payer_id, data.receiver_id})
        payer_name, receiver_name = users[data.payer_id].full_name, users[data.receiver_id].full_name
        you = lambda uid, name: "You" if uid == user.id else name  # noqa: E731
        if owes <= 0:
            raise SettlementInvalid(
                "amount_minor",
                f"{you(data.payer_id, payer_name)} {'don' if data.payer_id == user.id else 'doesn'}'t owe anything "
                "right now (counting payments waiting for confirmation).",
                code="payer_not_owing",
            )
        if owed <= 0:
            raise SettlementInvalid(
                "amount_minor",
                f"{you(data.receiver_id, receiver_name)} {'aren' if data.receiver_id == user.id else 'isn'}'t owed "
                "anything right now (counting payments waiting for confirmation).",
                code="receiver_not_owed",
            )
        limit = min(owes, owed)
        if data.amount_minor > limit:
            raise SettlementInvalid(
                "amount_minor",
                f"The most you can record is {format_minor(limit, trip.currency)}: that's what is still outstanding "
                f"between {payer_name} and {receiver_name}, counting payments waiting for confirmation.",
                code="amount_exceeds_balance",
            )

        now = utcnow()
        settlement = Settlement(
            trip_id=trip_id,
            payer_id=data.payer_id,
            receiver_id=data.receiver_id,
            amount_minor=data.amount_minor,
            currency=trip.currency,
            status=PENDING if reporting else CONFIRMED,
            payment_method=data.payment_method,
            reference=data.reference,
            note=data.note,
            created_by=user.id,
            client_request_id=client_request_id,
            confirmed_by=None if reporting else user.id,
            confirmed_at=None if reporting else now,
        )
        self.db.add(settlement)
        try:
            self.db.flush()
            self._log(settlement, user.id, ActivityAction.SETTLEMENT_REPORTED if reporting else ActivityAction.SETTLEMENT_RECORDED)
            Notifier(self.db).settlement(settlement, trip, user, "reported" if reporting else "recorded")
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            if client_request_id:  # an identical concurrent request won the race
                existing = self._existing(user, client_request_id)
                if existing is not None:
                    return self._replay(user, trip_id, existing)
            raise Conflict("The payment couldn't be saved. Please try again.") from exc
        return Outcome(self._serialize([settlement], row, user)[0])

    def _transition(self, user: User, trip_id: uuid.UUID, settlement_id: uuid.UUID) -> tuple[TripRow, Settlement]:
        row = self._load(user, trip_id, for_update=True)
        if not has_trip_permission(row.role, TripPermission.PARTICIPATE_IN_SETTLEMENTS):
            raise PermissionDenied("Viewers can't change payments.")
        self._writable(row)
        return row, self._settlement(trip_id, settlement_id, for_update=True)

    @staticmethod
    def _not_pending(s: Settlement) -> SettlementNotPending:
        messages = {
            CONFIRMED: "This payment was already confirmed.",
            REJECTED: "This payment was already rejected.",
            CANCELLED: "This payment was cancelled.",
        }
        if s.display_status == "reversed":
            return SettlementNotPending("This payment was reversed.")
        return SettlementNotPending(messages.get(s.status, "This payment can no longer be changed."))

    def _commit(self) -> None:
        try:
            self.db.commit()
        except (StaleDataError, IntegrityError) as exc:
            self.db.rollback()
            raise SettlementNotPending("This payment was changed at the same time. Reload and try again.") from exc

    def confirm(self, user: User, trip_id: uuid.UUID, settlement_id: uuid.UUID) -> Outcome:
        row, s = self._transition(user, trip_id, settlement_id)
        if user.id != s.receiver_id:
            if user.id == s.payer_id:
                raise PermissionDenied("You can't confirm a payment you reported: the person you paid needs to confirm it.")
            raise PermissionDenied("Only the person who received a payment can confirm it.")
        if s.status != PENDING:
            raise self._not_pending(s)
        s.status = CONFIRMED
        s.confirmed_by = user.id
        s.confirmed_at = utcnow()
        self._log(s, user.id, ActivityAction.SETTLEMENT_CONFIRMED)
        Notifier(self.db).settlement(s, row.trip, user, "confirmed")
        self._commit()
        return Outcome(self._serialize([s], row, user)[0])

    def reject(self, user: User, trip_id: uuid.UUID, settlement_id: uuid.UUID, body: SettlementReject) -> Outcome:
        row, s = self._transition(user, trip_id, settlement_id)
        if user.id != s.receiver_id:
            raise PermissionDenied("Only the person a payment was reported to can reject it.")
        if s.status != PENDING:
            raise self._not_pending(s)
        s.status = REJECTED
        s.rejected_by = user.id
        s.rejected_at = utcnow()
        s.rejection_reason = body.reason
        self._log(s, user.id, ActivityAction.SETTLEMENT_REJECTED, {"reason": body.reason})
        Notifier(self.db).settlement(s, row.trip, user, "rejected", body.reason)
        self._commit()
        return Outcome(self._serialize([s], row, user)[0])

    def cancel(self, user: User, trip_id: uuid.UUID, settlement_id: uuid.UUID, body: SettlementCancel) -> Outcome:
        """Cancel a pending payment (payer or admin) or reverse a confirmed one (receiver)."""
        row, s = self._transition(user, trip_id, settlement_id)
        if s.status == CONFIRMED:
            if user.id != s.receiver_id:
                raise PermissionDenied(
                    "Only the person who received a confirmed payment can reverse it."
                )
            if not body.reason:
                raise SettlementInvalid("reason", "Give a reason for reversing a confirmed payment (at least 3 characters).")
            s.status = CANCELLED
            s.cancelled_by = user.id
            s.cancelled_at = utcnow()
            s.cancellation_reason = body.reason
            self._log(s, user.id, ActivityAction.SETTLEMENT_REVERSED, {"reason": body.reason})
            Notifier(self.db).settlement(s, row.trip, user, "reversed", body.reason)
            self._commit()
            return Outcome(self._serialize([s], row, user)[0])
        if s.status != PENDING:
            raise self._not_pending(s)
        is_admin = has_trip_permission(row.role, TripPermission.MANAGE_SETTLEMENTS)
        if user.id not in (s.payer_id, s.created_by) and not is_admin:
            if user.id == s.receiver_id:
                raise PermissionDenied("You can't cancel a payment reported to you. Reject it instead.")
            raise PermissionDenied("Only the person who reported a payment, or a trip admin, can cancel it.")
        s.status = CANCELLED
        s.cancelled_by = user.id
        s.cancelled_at = utcnow()
        s.cancellation_reason = body.reason
        self._log(s, user.id, ActivityAction.SETTLEMENT_CANCELLED, {"reason": body.reason} if body.reason else None)
        Notifier(self.db).settlement(s, row.trip, user, "cancelled", body.reason)
        self._commit()
        return Outcome(self._serialize([s], row, user)[0])
