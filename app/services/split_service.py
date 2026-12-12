"""Phase 5: persisting, reading and recalculating expense splits.

The math lives in ``app.services.splitting`` (pure functions). This module
adds the database side:

* ``SplitStore.save`` writes a calculation inside the *caller's* transaction:
  the expense write and its split commit together or not at all. If the input
  fingerprint equals the latest revision's (e.g. only the title changed), it
  writes nothing, so unchanged input never produces a new revision.
* Each saved calculation appends a row to ``expense_split_calculations``
  (inputs + full result, never modified) and brings ``expense_splits`` (one
  current row per person) in line with it.
* ``SplitService`` exposes the read, history, preview and recalculate
  operations with the same authorization as expenses.
* ``SplitService.trip_allocations`` is the read model Phase 6 balances build on:
  only splits of **active** expenses count.
"""

import math
import uuid
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.core.exceptions import Conflict
from app.core.permissions import TripPermission
from app.models import (
    ActivityAction,
    Expense,
    ExpenseSplit,
    ExpenseSplitCalculation,
    ExpenseStatus,
    SplitReason,
    User,
)
from app.schemas.membership import UserSummary
from app.schemas.split import (
    ExpenseSplitRead,
    RecalculateResponse,
    SplitAllocationRead,
    SplitCalculationRead,
    SplitHistoryResponse,
    SplitPreviewRead,
    SplitPreviewRequest,
    SplitSnapshotRow,
)
from app.services.notification_events import Notifier
from app.services.splitting import (
    ParticipantInput,
    PayerInput,
    SplitError,
    SplitInput,
    SplitResult,
    calculate,
    input_fingerprint,
)

ACTIVE = ExpenseStatus.ACTIVE.value


def split_input(expense: Expense) -> SplitInput:
    """The engine input for an expense's *stored* configuration (payers and
    participants must be loaded)."""
    return SplitInput(
        amount_minor=expense.amount_minor,
        currency=expense.currency,
        split_type=expense.split_type,
        payers=tuple(PayerInput(p.user_id, p.paid_amount_minor) for p in expense.payers),
        participants=tuple(ParticipantInput(p.user_id, p.split_value) for p in expense.participants),
    )


def _summary(user: User | None) -> UserSummary | None:
    if user is None:
        return None
    return UserSummary(id=user.id, full_name=user.full_name, avatar_id=user.avatar_id)


@dataclass(frozen=True)
class TripAllocation:
    """One person's result for one active expense (the Phase 6 input)."""

    expense_id: uuid.UUID
    user_id: uuid.UUID
    paid_amount_minor: int
    share_amount_minor: int
    net_amount_minor: int


class SplitStore:
    def __init__(self, db: Session) -> None:
        self.db = db

    def latest(self, expense_id: uuid.UUID) -> ExpenseSplitCalculation | None:
        return self.db.scalar(
            select(ExpenseSplitCalculation)
            .where(ExpenseSplitCalculation.expense_id == expense_id)
            .options(joinedload(ExpenseSplitCalculation.calculator))
            .order_by(ExpenseSplitCalculation.revision.desc())
            .limit(1)
        )

    def rows(self, expense_id: uuid.UUID) -> list[ExpenseSplit]:
        return list(
            self.db.scalars(
                select(ExpenseSplit).where(ExpenseSplit.expense_id == expense_id).options(joinedload(ExpenseSplit.user))
            )
        )

    def amounts(self, expense_id: uuid.UUID) -> dict[uuid.UUID, tuple[int, int]]:
        """{user: (paid, share)} as currently saved."""
        return {r.user_id: (r.paid_amount_minor, r.share_amount_minor) for r in self.rows(expense_id)}

    @staticmethod
    def _rows_match(rows: list[ExpenseSplit], result: SplitResult, calculation_id: uuid.UUID) -> bool:
        expected = {
            a.user_id: (a.is_participant, a.is_payer, a.configured_value, a.paid_minor, a.share_minor, a.net_minor)
            for a in result.allocations
        }
        actual = {
            r.user_id: (r.is_participant, r.is_payer, r.configured_value, r.paid_amount_minor, r.share_amount_minor, r.net_amount_minor)
            for r in rows
            if r.calculation_id == calculation_id
        }
        return len(actual) == len(rows) and actual == expected

    def save(
        self, expense: Expense, result: SplitResult, reason: SplitReason, actor_id: uuid.UUID | None
    ) -> tuple[ExpenseSplitCalculation, bool]:
        """Persist ``result`` for ``expense`` (flushes, doesn't commit).

        Returns ``(calculation, written)``; ``written`` is False when the
        latest revision already holds exactly this result.
        """
        latest = self.latest(expense.id)
        rows = self.rows(expense.id)
        if latest is not None and latest.input_hash == result.fingerprint and self._rows_match(rows, result, latest.id):
            return latest, False

        names = dict(
            self.db.execute(
                select(User.id, User.full_name).where(User.id.in_([a.user_id for a in result.allocations]))
            ).all()
        )
        calculation = ExpenseSplitCalculation(
            expense_id=expense.id,
            revision=(latest.revision + 1) if latest else 1,
            engine_version=result.engine_version,
            split_type=result.split_type,
            amount_minor=result.amount_minor,
            currency=result.currency,
            input_hash=result.fingerprint,
            inputs={
                "amount_minor": expense.amount_minor,
                "split_type": expense.split_type,
                "payers": [{"user_id": str(p.user_id), "amount_minor": p.paid_amount_minor} for p in expense.payers],
                "participants": [{"user_id": str(p.user_id), "split_value": p.split_value} for p in expense.participants],
            },
            allocations=result.snapshot(names),
            remainder_minor=result.remainder_minor,
            reason=reason.value,
            calculated_by=actor_id,
        )
        self.db.add(calculation)
        self.db.flush()

        # Bring the current rows in line: update in place, add new people,
        # remove people no longer involved (their old figures stay in history).
        wanted = result.by_user()
        for row in rows:
            if row.user_id not in wanted:
                self.db.delete(row)
        self.db.flush()
        existing = {r.user_id: r for r in rows if r.user_id in wanted}
        for user_id, a in wanted.items():
            row = existing.get(user_id)
            if row is None:
                row = ExpenseSplit(expense_id=expense.id, user_id=user_id)
                self.db.add(row)
            row.calculation_id = calculation.id
            row.is_participant = a.is_participant
            row.is_payer = a.is_payer
            row.configured_value = a.configured_value
            row.paid_amount_minor = a.paid_minor
            row.share_amount_minor = a.share_minor
            row.net_amount_minor = a.net_minor
            row.rounding_adjustment_minor = a.rounding_adjustment_minor
        self.db.flush()
        return calculation, True

    # --- Reading -------------------------------------------------------------------------------

    def read(self, expense: Expense, active_ids: set[uuid.UUID]) -> ExpenseSplitRead:
        latest = self.latest(expense.id)
        rows = self.rows(expense.id) if latest else []
        if latest is None:
            status = "missing"
        elif latest.input_hash != input_fingerprint(split_input(expense)):
            status = "stale"
        else:
            status = "calculated"
        rows.sort(key=lambda r: (not r.is_participant, r.user.full_name.lower(), str(r.user_id)))
        allocations = [
            SplitAllocationRead(
                user=_summary(r.user),
                is_active_member=r.user_id in active_ids,
                is_participant=r.is_participant,
                is_payer=r.is_payer,
                configured_value=r.configured_value,
                paid_amount_minor=r.paid_amount_minor,
                share_amount_minor=r.share_amount_minor,
                net_amount_minor=r.net_amount_minor,
                rounding_adjustment_minor=r.rounding_adjustment_minor,
            )
            for r in rows
        ]
        return ExpenseSplitRead(
            expense_id=expense.id,
            status=status,
            expense_active=expense.status == ACTIVE,
            split_type=latest.split_type if latest else expense.split_type,
            amount_minor=latest.amount_minor if latest else expense.amount_minor,
            currency=expense.currency,
            revision=latest.revision if latest else None,
            engine_version=latest.engine_version if latest else None,
            reason=latest.reason if latest else None,
            calculated_at=latest.created_at if latest else None,
            calculated_by=_summary(latest.calculator) if latest else None,
            participant_count=sum(1 for a in allocations if a.is_participant),
            remainder_minor=latest.remainder_minor if latest else 0,
            total_share_minor=sum(a.share_amount_minor for a in allocations),
            total_paid_minor=sum(a.paid_amount_minor for a in allocations),
            total_net_minor=sum(a.net_amount_minor for a in allocations),
            allocations=allocations,
        )


class SplitService:
    """API operations. Authorization mirrors expenses (see expense_service)."""

    def __init__(self, db: Session) -> None:
        from app.services.expense_service import ExpenseService  # avoid an import cycle

        self.db = db
        self.expenses = ExpenseService(db)
        self.store = SplitStore(db)

    def get_split(self, user: User, trip_id: uuid.UUID, expense_id: uuid.UUID) -> ExpenseSplitRead:
        row = self.expenses._load(user, trip_id)
        self.expenses._require(row, TripPermission.VIEW_EXPENSES)
        expense = self.expenses._visible_expense(row, expense_id)
        return self.store.read(expense, self.expenses._active_member_ids(trip_id))

    def history(
        self, user: User, trip_id: uuid.UUID, expense_id: uuid.UUID, *, page: int = 1, page_size: int = 20
    ) -> SplitHistoryResponse:
        row = self.expenses._load(user, trip_id)
        self.expenses._require(row, TripPermission.VIEW_EXPENSES)
        self.expenses._visible_expense(row, expense_id)
        where = ExpenseSplitCalculation.expense_id == expense_id
        total = self.db.scalar(select(func.count(ExpenseSplitCalculation.id)).where(where)) or 0
        current = self.db.scalar(select(func.max(ExpenseSplitCalculation.revision)).where(where))
        items = self.db.scalars(
            select(ExpenseSplitCalculation)
            .where(where)
            .options(joinedload(ExpenseSplitCalculation.calculator))
            .order_by(ExpenseSplitCalculation.revision.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        return SplitHistoryResponse(
            items=[
                SplitCalculationRead(
                    id=c.id,
                    revision=c.revision,
                    engine_version=c.engine_version,
                    reason=c.reason,
                    split_type=c.split_type,
                    amount_minor=c.amount_minor,
                    currency=c.currency,
                    remainder_minor=c.remainder_minor,
                    calculated_at=c.created_at,
                    calculated_by=_summary(c.calculator),
                    is_current=c.revision == current,
                    allocations=[SplitSnapshotRow.model_validate(a) for a in c.allocations],
                )
                for c in items
            ],
            total=total,
            page=page,
            page_size=page_size,
            pages=math.ceil(total / page_size) if total else 0,
        )

    def recalculate(self, user: User, trip_id: uuid.UUID, expense_id: uuid.UUID) -> RecalculateResponse:
        """Recompute from the stored configuration. Admins: any expense; members:
        their own; viewers: never. Writes a revision only if the result differs."""
        row = self.expenses._load(user, trip_id, for_update=True)
        self.expenses._require(row, TripPermission.VIEW_EXPENSES)
        expense = self.expenses._expense(trip_id, expense_id, for_update=True)
        if expense.status != ACTIVE:
            from app.services.expense_service import ExpenseNotFound

            raise ExpenseNotFound()
        self.expenses._ensure_can_manage(row, expense, user, "recalculate")
        self.expenses._writable(row)
        try:
            result = calculate(split_input(expense))
        except SplitError as exc:
            # Stored data that no longer validates is a data problem, not user input.
            raise Conflict(f"This expense's split can't be calculated: {exc.message} Edit the expense to fix it.") from exc
        previous = self.store.latest(expense.id)
        before = self.store.amounts(expense.id)
        calculation, written = self.store.save(expense, result, SplitReason.RECALCULATED, user.id)
        if written:
            self.expenses._log(
                trip_id, user.id, ActivityAction.EXPENSE_SPLIT_RECALCULATED, expense.id,
                {
                    "title": expense.title,
                    "revision": calculation.revision,
                    "previous_revision": previous.revision if previous else None,
                },
                old={"shares": self.expenses.shares_snapshot({uid: share for uid, (_, share) in before.items()})},
                new={"shares": self.expenses.shares_snapshot({uid: a.share_minor for uid, a in result.by_user().items()})},
            )
            Notifier(self.db).expense_updated(
                expense, row.trip, user, before=before, after=result.by_user(), key=f"r{calculation.revision}"
            )
        try:
            self.db.commit()
        except IntegrityError as exc:  # a concurrent recalculation took this revision number
            self.db.rollback()
            raise Conflict("The split was recalculated at the same moment by someone else. Reload to see it.") from exc
        self.db.expire_all()
        expense = self.expenses._expense(trip_id, expense_id)
        return RecalculateResponse(
            recalculated=written, split=self.store.read(expense, self.expenses._active_member_ids(trip_id))
        )

    def preview(self, user: User, trip_id: uuid.UUID, body: SplitPreviewRequest) -> SplitPreviewRead:
        """Validate and calculate without saving: the same engine and rules as a real save."""
        row = self.expenses._load(user, trip_id)
        self.expenses._require(row, TripPermission.ADD_EXPENSE)
        active_ids = self.expenses._active_member_ids(trip_id)
        allowed = set(active_ids)
        if body.expense_id is not None:
            expense = self.expenses._visible_expense(row, body.expense_id)
            allowed |= {p.user_id for p in expense.payers} | {p.user_id for p in expense.participants}
        result = self.expenses._calculate(
            body.amount_minor, row.trip.currency, body.payers, body.participants, body.split_type, allowed
        )
        users = {u.id: u for u in self.db.scalars(select(User).where(User.id.in_([a.user_id for a in result.allocations])))}
        allocations = sorted(result.allocations, key=lambda a: (not a.is_participant, users[a.user_id].full_name.lower(), str(a.user_id)))
        return SplitPreviewRead(
            split_type=result.split_type,
            amount_minor=result.amount_minor,
            currency=result.currency,
            engine_version=result.engine_version,
            remainder_minor=result.remainder_minor,
            allocations=[
                SplitAllocationRead(
                    user=_summary(users[a.user_id]),
                    is_active_member=a.user_id in active_ids,
                    is_participant=a.is_participant,
                    is_payer=a.is_payer,
                    configured_value=a.configured_value,
                    paid_amount_minor=a.paid_minor,
                    share_amount_minor=a.share_minor,
                    net_amount_minor=a.net_minor,
                    rounding_adjustment_minor=a.rounding_adjustment_minor,
                )
                for a in allocations
            ],
        )

    def trip_allocations(self, trip_id: uuid.UUID) -> list[TripAllocation]:
        """Every current allocation of the trip's **active** expenses (Phase 6
        sums ``net_amount_minor`` per person). Deleted expenses are excluded."""
        rows = self.db.execute(
            select(
                ExpenseSplit.expense_id,
                ExpenseSplit.user_id,
                ExpenseSplit.paid_amount_minor,
                ExpenseSplit.share_amount_minor,
                ExpenseSplit.net_amount_minor,
            )
            .join(Expense, Expense.id == ExpenseSplit.expense_id)
            .where(Expense.trip_id == trip_id, Expense.status == ACTIVE)
            .order_by(ExpenseSplit.expense_id, ExpenseSplit.user_id)
        ).all()
        return [TripAllocation(*r) for r in rows]
