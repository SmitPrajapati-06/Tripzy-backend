"""Phase 4: trip expenses — create, read, update, soft delete, search and history.

Authorization (always on the server)
------------------------------------
* Non-members get **404** for everything (the trip's existence isn't revealed).
* View: every active member (``expense:view``).
* Add: admins and members (``expense:add``); viewers are read-only.
* Edit/delete: admins any expense (``expense:manage_all``); members only the
  expenses they created (``expense:manage_own``). Admins keep managing an
  expense after its creator has left the trip.
* Archived trips are read-only (409 ``trip_archived``).

Financial safety
----------------
* Integer minor units only; the configured maximum is enforced.
* Payer contributions must add up to exactly the expense amount; each payer and
  participant appears once and must be an active member of the trip (on edit,
  people already recorded on the expense may stay even if they've since left,
  so history is never rewritten).
* The currency must be the trip's currency (no conversion in this phase).
* Each write is one transaction: the expense, its payers, its participants and
  the activity entry are committed together or not at all.
* Writes lock the trip row (as membership changes do), so an expense can't be
  saved for someone who is being removed at that moment. Updates also lock the
  expense row and require the ``version`` the client loaded (409
  ``expense_modified`` otherwise); the ORM's version counter is a second guard.
* ``Idempotency-Key`` on create: a retried request returns the original expense.

Splitting (Phase 5)
-------------------
Payer totals and the split configuration are validated by the splitting
engine (``app.services.splitting``), which also calculates every person's
share and net position. The result is saved by ``SplitStore`` in the same
transaction as the expense, so an expense and its split can never disagree.
Only the configuration is accepted from clients, never calculated shares.
"""

import math
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import status as http_status
from sqlalchemy import Select, and_, distinct, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload
from sqlalchemy.orm.exc import StaleDataError

from app.core.config import get_settings
from app.core.exceptions import AppError, Conflict, PermissionDenied
from app.core.money import format_minor
from app.core.permissions import TripPermission, ensure_trip_permission, has_trip_permission
from app.db.types import utcnow
from app.models import (
    ActivityAction,
    Expense,
    ExpenseCategory,
    ExpenseParticipant,
    ExpensePayer,
    ExpenseStatus,
    MembershipStatus,
    SplitReason,
    TripActivity,
    TripMember,
    TripStatus,
    User,
)
from app.repositories.trip_repository import TripRepository, TripRow
from app.schemas.expense import (
    CategoryListResponse,
    CategoryRead,
    CategoryTotal,
    ExpenseCreate,
    ExpenseHistoryResponse,
    ExpenseListResponse,
    ExpenseRead,
    ExpenseSummary,
    ExpenseUpdate,
    LatestExpense,
    ParticipantIn,
    ParticipantRead,
    PayerIn,
    PayerRead,
)
from app.schemas.membership import ActivityRead, UserSummary
from app.services.activity_service import ActivityService
from app.services.notification_events import Notifier
from app.services.split_service import SplitStore
from app.services.splitting import ParticipantInput as EngineParticipant
from app.services.splitting import PayerInput as EnginePayer
from app.services.splitting import SplitError, SplitInput, SplitResult, calculate
from app.services.trip_service import TripArchived, TripNotFound

ACTIVE = ExpenseStatus.ACTIVE.value
DELETED = ExpenseStatus.DELETED.value
MIN_EXPENSE_DATE = date(2000, 1, 1)
MAX_FUTURE_DAYS = 366

# --- Errors -------------------------------------------------------------------------------


class ExpenseNotFound(AppError):
    status_code = http_status.HTTP_404_NOT_FOUND
    code = "expense_not_found"
    message = "Expense not found."


class ExpenseModified(Conflict):
    code = "expense_modified"
    message = "This expense was changed by someone else. Reload it to see the latest version, then try again."


class ExpenseInvalid(AppError):
    """422 with a field-level detail, in the standard validation-error shape."""

    status_code = http_status.HTTP_422_UNPROCESSABLE_CONTENT

    def __init__(self, field: str, message: str, *, code: str = "validation_error") -> None:
        super().__init__(message, code=code, details=[{"field": field, "message": message}])


# --- List parameters ------------------------------------------------------------------------


class ExpenseListParams:
    def __init__(
        self,
        *,
        q: str | None = None,
        categories: list[str] | None = None,
        paid_by: uuid.UUID | None = None,
        participant: uuid.UUID | None = None,
        created_by: uuid.UUID | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        sort: str = "newest",
        status: str = ACTIVE,
        page: int = 1,
        page_size: int = 20,
    ) -> None:
        self.q = q
        self.categories = categories
        self.paid_by = paid_by
        self.participant = participant
        self.created_by = created_by
        self.date_from = date_from
        self.date_to = date_to
        self.sort = sort
        self.status = status
        self.page = page
        self.page_size = page_size


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _pages(total: int, page_size: int) -> int:
    return math.ceil(total / page_size) if total else 0


def _summary(user: User | None) -> UserSummary | None:
    if user is None:
        return None
    return UserSummary(id=user.id, full_name=user.full_name, avatar_id=user.avatar_id)


def _sort_order(sort: str) -> list:
    if sort == "oldest":
        return [Expense.expense_date.asc(), Expense.expense_time.asc().nulls_first(), Expense.created_at.asc(), Expense.id.asc()]
    if sort == "amount_desc":
        return [Expense.amount_minor.desc(), Expense.expense_date.desc(), Expense.created_at.desc(), Expense.id.desc()]
    if sort == "amount_asc":
        return [Expense.amount_minor.asc(), Expense.expense_date.desc(), Expense.created_at.desc(), Expense.id.desc()]
    if sort == "updated":
        return [Expense.updated_at.desc(), Expense.id.desc()]
    # newest (default): by the date the money was spent, then entry time.
    return [Expense.expense_date.desc(), Expense.expense_time.desc().nulls_last(), Expense.created_at.desc(), Expense.id.desc()]


def _full_load(stmt: Select) -> Select:
    """Everything an ExpenseRead needs, in a fixed number of queries (no N+1)."""
    return stmt.options(
        joinedload(Expense.category, innerjoin=True),
        joinedload(Expense.creator, innerjoin=True),
        joinedload(Expense.updater),
        joinedload(Expense.deleter),
        selectinload(Expense.payers).joinedload(ExpensePayer.user, innerjoin=True),
        selectinload(Expense.participants).joinedload(ExpenseParticipant.user, innerjoin=True),
    )


class ExpenseService:
    def __init__(self, db: Session, today: date | None = None) -> None:
        self.db = db
        self.trips = TripRepository(db)
        self.settings = get_settings()
        self.today = today or datetime.now(UTC).date()

    # --- Access ------------------------------------------------------------------------------

    def _load(self, user: User, trip_id: uuid.UUID, *, for_update: bool = False) -> TripRow:
        row = self.trips.get_for_user(trip_id, user.id, for_update=for_update)
        if row is None:
            raise TripNotFound()
        return row

    @staticmethod
    def _require(row: TripRow, permission: TripPermission) -> None:
        ensure_trip_permission(row.role, permission)

    @staticmethod
    def _writable(row: TripRow) -> None:
        if row.trip.status == TripStatus.ARCHIVED.value:
            raise TripArchived("Archived trips are read-only. Restore the trip to change its expenses.")

    @staticmethod
    def _can_manage(row: TripRow, expense: Expense, user: User) -> bool:
        if has_trip_permission(row.role, TripPermission.MANAGE_ALL_EXPENSES):
            return True
        return has_trip_permission(row.role, TripPermission.MANAGE_OWN_EXPENSES) and expense.created_by == user.id

    def _ensure_can_manage(self, row: TripRow, expense: Expense, user: User, verb: str) -> None:
        if not self._can_manage(row, expense, user):
            if has_trip_permission(row.role, TripPermission.MANAGE_OWN_EXPENSES):
                raise PermissionDenied(f"Only trip admins and the person who added an expense can {verb} it.")
            raise PermissionDenied(f"Viewers can't {verb} expenses.")

    def _active_member_ids(self, trip_id: uuid.UUID) -> set[uuid.UUID]:
        return set(
            self.db.scalars(
                select(TripMember.user_id).where(
                    TripMember.trip_id == trip_id, TripMember.status == MembershipStatus.ACTIVE.value
                )
            )
        )

    def _expense(self, trip_id: uuid.UUID, expense_id: uuid.UUID, *, for_update: bool = False) -> Expense:
        if for_update:
            # Lock just the expense row (no joins: FOR UPDATE can't apply to outer joins).
            locked = self.db.scalar(
                select(Expense.id).where(Expense.id == expense_id, Expense.trip_id == trip_id).with_for_update()
            )
            if locked is None:
                raise ExpenseNotFound()
        expense = self.db.scalar(
            _full_load(select(Expense).where(Expense.id == expense_id, Expense.trip_id == trip_id))
        )
        if expense is None:
            raise ExpenseNotFound()
        return expense

    def _visible_expense(self, row: TripRow, expense_id: uuid.UUID) -> Expense:
        expense = self._expense(row.trip.id, expense_id)
        # Deleted expenses stay visible to admins only (deletion history).
        if expense.status == DELETED and not has_trip_permission(row.role, TripPermission.MANAGE_ALL_EXPENSES):
            raise ExpenseNotFound()
        return expense

    # --- Serialisation -------------------------------------------------------------------------

    def _read(
        self, expense: Expense, row: TripRow, user: User, active_ids: set[uuid.UUID], *, with_split: bool = False
    ) -> ExpenseRead:
        manage = expense.status == ACTIVE and row.trip.status != TripStatus.ARCHIVED.value and self._can_manage(row, expense, user)
        payers = sorted(expense.payers, key=lambda p: (-p.paid_amount_minor, p.user.full_name.lower(), str(p.user_id)))
        participants = sorted(expense.participants, key=lambda p: (p.user.full_name.lower(), str(p.user_id)))
        return ExpenseRead(
            id=expense.id,
            trip_id=expense.trip_id,
            title=expense.title,
            description=expense.description,
            amount_minor=expense.amount_minor,
            currency=expense.currency,
            category=CategoryRead.model_validate(expense.category),
            expense_date=expense.expense_date,
            expense_time=expense.expense_time,
            split_type=expense.split_type,
            payers=[
                PayerRead(user=_summary(p.user), amount_minor=p.paid_amount_minor, is_active_member=p.user_id in active_ids)
                for p in payers
            ],
            participants=[
                ParticipantRead(user=_summary(p.user), split_value=p.split_value, is_active_member=p.user_id in active_ids)
                for p in participants
            ],
            participant_count=len(participants),
            status=expense.status,
            created_by=_summary(expense.creator),
            created_at=expense.created_at,
            updated_by=_summary(expense.updater),
            updated_at=expense.updated_at,
            deleted_by=_summary(expense.deleter),
            deleted_at=expense.deleted_at,
            version=expense.version,
            can_edit=manage,
            can_delete=manage,
            split=SplitStore(self.db).read(expense, active_ids) if with_split else None,
        )

    def _reload(self, row: TripRow, user: User, expense_id: uuid.UUID) -> ExpenseRead:
        self.db.expire_all()
        expense = self._expense(row.trip.id, expense_id)
        return self._read(expense, row, user, self._active_member_ids(row.trip.id), with_split=True)

    # --- Validation -----------------------------------------------------------------------------

    def _check_category(self, category_id: str, *, allow_inactive: bool = False) -> ExpenseCategory:
        category = self.db.get(ExpenseCategory, category_id)
        if category is None or (not category.is_active and not allow_inactive):
            raise ExpenseInvalid("category_id", "Choose one of the available categories.")
        return category

    def _check_amount(self, amount_minor: int, currency: str) -> None:
        limit = self.settings.expense_max_amount_minor
        if amount_minor > limit:
            raise ExpenseInvalid("amount_minor", f"An expense can be at most {format_minor(limit, currency)}.")

    @staticmethod
    def _check_currency(requested: str | None, trip_currency: str) -> None:
        if requested is not None and requested.upper() != trip_currency:
            raise ExpenseInvalid(
                "currency",
                f"This trip uses {trip_currency}. Expenses must be recorded in the trip's currency.",
                code="currency_mismatch",
            )

    def _check_date(self, value: date, trip_end: date) -> None:
        """Any date from 2000 up to a year past the later of today and the trip's
        end (bookings are often paid long before a trip)."""
        if value < MIN_EXPENSE_DATE:
            raise ExpenseInvalid("expense_date", "Expense date must be in the year 2000 or later.")
        if value > max(self.today, trip_end) + timedelta(days=MAX_FUTURE_DAYS):
            raise ExpenseInvalid("expense_date", "Expense date can't be more than a year after the trip ends.")

    def _calculate(
        self,
        amount_minor: int,
        currency: str,
        payers: list[PayerIn],
        participants: list[ParticipantIn],
        split_type: str,
        allowed: set[uuid.UUID],
    ) -> SplitResult:
        """Validate people and money, and return the engine's calculated split."""
        payer_ids = [p.user_id for p in payers]
        if len(set(payer_ids)) != len(payer_ids):
            raise ExpenseInvalid("payers", "Each person can be listed as a payer only once.", code="duplicate_payer")
        participant_ids = [p.user_id for p in participants]
        if len(set(participant_ids)) != len(participant_ids):
            raise ExpenseInvalid(
                "participants", "Each person can be included only once.", code="duplicate_participant"
            )
        if any(uid not in allowed for uid in payer_ids):
            raise ExpenseInvalid("payers", "Payers must be active members of this trip.", code="invalid_member")
        if any(uid not in allowed for uid in participant_ids):
            raise ExpenseInvalid(
                "participants", "Participants must be active members of this trip.", code="invalid_member"
            )
        try:
            return calculate(
                SplitInput(
                    amount_minor=amount_minor,
                    currency=currency,
                    split_type=split_type,
                    payers=tuple(EnginePayer(p.user_id, p.amount_minor) for p in payers),
                    participants=tuple(EngineParticipant(p.user_id, p.split_value) for p in participants),
                )
            )
        except SplitError as exc:
            raise ExpenseInvalid(exc.field, exc.message, code=exc.code) from exc

    # --- Queries -----------------------------------------------------------------------------------

    def categories(self, user: User, trip_id: uuid.UUID) -> CategoryListResponse:
        row = self._load(user, trip_id)
        self._require(row, TripPermission.VIEW_EXPENSES)
        items = self.db.scalars(
            select(ExpenseCategory).where(ExpenseCategory.is_active.is_(True)).order_by(ExpenseCategory.sort_order)
        ).all()
        return CategoryListResponse(items=[CategoryRead.model_validate(c) for c in items])

    def _filters(self, trip_id: uuid.UUID, params: ExpenseListParams) -> list:
        filters: list[Any] = [Expense.trip_id == trip_id, Expense.status == params.status]
        if params.q:
            like = f"%{_escape_like(params.q)}%"
            payer_match = (
                select(ExpensePayer.id)
                .join(User, User.id == ExpensePayer.user_id)
                .where(ExpensePayer.expense_id == Expense.id, User.full_name.ilike(like, escape="\\"))
                .exists()
            )
            category_match = (
                select(ExpenseCategory.id)
                .where(ExpenseCategory.id == Expense.category_id, ExpenseCategory.name.ilike(like, escape="\\"))
                .exists()
            )
            filters.append(
                or_(
                    Expense.title.ilike(like, escape="\\"),
                    Expense.description.ilike(like, escape="\\"),
                    payer_match,
                    category_match,
                )
            )
        if params.categories:
            filters.append(Expense.category_id.in_(params.categories))
        if params.paid_by:
            filters.append(
                select(ExpensePayer.id)
                .where(ExpensePayer.expense_id == Expense.id, ExpensePayer.user_id == params.paid_by)
                .exists()
            )
        if params.participant:
            filters.append(
                select(ExpenseParticipant.id)
                .where(ExpenseParticipant.expense_id == Expense.id, ExpenseParticipant.user_id == params.participant)
                .exists()
            )
        if params.created_by:
            filters.append(Expense.created_by == params.created_by)
        if params.date_from:
            filters.append(Expense.expense_date >= params.date_from)
        if params.date_to:
            filters.append(Expense.expense_date <= params.date_to)
        return filters

    def list_expenses(self, user: User, trip_id: uuid.UUID, params: ExpenseListParams) -> ExpenseListResponse:
        row = self._load(user, trip_id)
        self._require(row, TripPermission.VIEW_EXPENSES)
        if params.status == DELETED and not has_trip_permission(row.role, TripPermission.MANAGE_ALL_EXPENSES):
            raise PermissionDenied("Only trip admins can view deleted expenses.")
        if params.date_from and params.date_to and params.date_from > params.date_to:
            raise ExpenseInvalid("date_to", "The end date must be on or after the start date.")

        filters = self._filters(trip_id, params)
        total = self.db.scalar(select(func.count(Expense.id)).where(*filters)) or 0
        order = [Expense.deleted_at.desc(), Expense.id.desc()] if params.status == DELETED else _sort_order(params.sort)
        expenses = (
            self.db.scalars(
                _full_load(select(Expense).where(*filters))
                .order_by(*order)
                .offset((params.page - 1) * params.page_size)
                .limit(params.page_size)
            )
            .unique()
            .all()
        )
        active_ids = self._active_member_ids(trip_id)
        return ExpenseListResponse(
            items=[self._read(e, row, user, active_ids) for e in expenses],
            total=total,
            page=params.page,
            page_size=params.page_size,
            pages=_pages(total, params.page_size),
        )

    def summary(self, user: User, trip_id: uuid.UUID) -> ExpenseSummary:
        row = self._load(user, trip_id)
        self._require(row, TripPermission.VIEW_EXPENSES)
        live = and_(Expense.trip_id == trip_id, Expense.status == ACTIVE)
        total_minor, count = self.db.execute(
            select(func.coalesce(func.sum(Expense.amount_minor), 0), func.count(Expense.id)).where(live)
        ).one()
        contributors = self.db.scalar(
            select(func.count(distinct(ExpensePayer.user_id))).join(Expense, Expense.id == ExpensePayer.expense_id).where(live)
        )
        latest = self.db.scalar(
            select(Expense).where(live).options(joinedload(Expense.category, innerjoin=True)).order_by(*_sort_order("newest")).limit(1)
        )
        categories = {c.id: c for c in self.db.scalars(select(ExpenseCategory))}
        grouped = self.db.execute(
            select(Expense.category_id, func.sum(Expense.amount_minor), func.count(Expense.id))
            .where(live)
            .group_by(Expense.category_id)
        ).all()
        by_category = sorted(
            (
                CategoryTotal(category=CategoryRead.model_validate(categories[cid]), total_amount_minor=int(total), count=n)
                for cid, total, n in grouped
            ),
            key=lambda c: (-c.total_amount_minor, c.category.sort_order),
        )
        return ExpenseSummary(
            currency=row.trip.currency,
            total_amount_minor=int(total_minor),
            expense_count=count,
            contributor_count=contributors or 0,
            latest=(
                LatestExpense(
                    id=latest.id, title=latest.title, amount_minor=latest.amount_minor,
                    expense_date=latest.expense_date, category=CategoryRead.model_validate(latest.category),
                )
                if latest
                else None
            ),
            by_category=by_category,
        )

    def get_expense(self, user: User, trip_id: uuid.UUID, expense_id: uuid.UUID) -> ExpenseRead:
        row = self._load(user, trip_id)
        self._require(row, TripPermission.VIEW_EXPENSES)
        expense = self._visible_expense(row, expense_id)
        return self._read(expense, row, user, self._active_member_ids(trip_id), with_split=True)

    def history(
        self, user: User, trip_id: uuid.UUID, expense_id: uuid.UUID, *, page: int = 1, page_size: int = 20
    ) -> ExpenseHistoryResponse:
        row = self._load(user, trip_id)
        self._require(row, TripPermission.VIEW_EXPENSES)
        self._visible_expense(row, expense_id)
        where = and_(TripActivity.trip_id == trip_id, TripActivity.expense_id == expense_id)
        total = self.db.scalar(select(func.count(TripActivity.id)).where(where)) or 0
        entries = self.db.scalars(
            select(TripActivity)
            .where(where)
            .options(joinedload(TripActivity.actor))
            .order_by(TripActivity.created_at.desc(), TripActivity.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        return ExpenseHistoryResponse(
            items=[
                ActivityRead(
                    id=a.id, action=a.action, actor=_summary(a.actor), target=None,
                    expense_id=a.expense_id, details=a.details or {}, created_at=a.created_at,
                )
                for a in entries
            ],
            total=total,
            page=page,
            page_size=page_size,
            pages=_pages(total, page_size),
        )

    # --- Activity --------------------------------------------------------------------------------

    def _log(
        self,
        trip_id: uuid.UUID,
        actor_id: uuid.UUID,
        action: ActivityAction,
        expense_id: uuid.UUID,
        details: dict,
        *,
        old: dict[str, Any] | None = None,
        new: dict[str, Any] | None = None,
    ) -> None:
        key = f"{action.value}:{expense_id}" if action in (ActivityAction.EXPENSE_CREATED, ActivityAction.EXPENSE_DELETED) else None
        ActivityService(self.db).create_activity(
            action, actor_id=actor_id, trip_id=trip_id, expense_id=expense_id, entity_id=expense_id,
            entity_name=details["title"], details=details, old=old, new=new, key=key,
        )

    def _people(self, amounts: dict[uuid.UUID, Any], field: str) -> list[dict[str, Any]]:
        names = self._names(set(amounts))
        people = [{"user_id": str(uid), "name": names.get(uid), field: value} for uid, value in amounts.items()]
        return sorted(people, key=lambda p: (p["name"] or "", p["user_id"]))

    def shares_snapshot(self, shares: dict[uuid.UUID, int]) -> list[dict[str, Any]]:
        return self._people({uid: share for uid, share in shares.items() if share}, "amount_minor")

    def _snapshot(self, expense: Expense, category: str, shares: dict[uuid.UUID, int]) -> dict[str, Any]:
        """What the activity history records of an expense, as plain values."""
        return {
            "title": expense.title,
            "description": expense.description,
            "amount_minor": expense.amount_minor,
            "category": category,
            "expense_date": expense.expense_date,
            "expense_time": expense.expense_time.strftime("%H:%M") if expense.expense_time else None,
            "payers": self._people({p.user_id: p.paid_amount_minor for p in expense.payers}, "amount_minor"),
            "participants": [
                # What a split value means depends on the kind of split.
                {**p, "split_type": expense.split_type} if p["split_value"] is not None else p
                for p in self._people({p.user_id: p.split_value for p in expense.participants}, "split_value")
            ],
            "split_type": expense.split_type,
            "shares": self.shares_snapshot(shares),
        }

    def _names(self, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        return dict(self.db.execute(select(User.id, User.full_name).where(User.id.in_(ids))).all())

    # --- Create --------------------------------------------------------------------------------------

    def create_expense(
        self, user: User, trip_id: uuid.UUID, data: ExpenseCreate, client_request_id: str | None = None
    ) -> tuple[ExpenseRead, bool]:
        """Return ``(expense, created)``. Replaying ``client_request_id`` returns the first result."""
        row = self._load(user, trip_id, for_update=True)
        self._require(row, TripPermission.ADD_EXPENSE)
        self._writable(row)
        if client_request_id:
            existing = self.db.scalar(
                select(Expense.id).where(Expense.created_by == user.id, Expense.client_request_id == client_request_id)
            )
            if existing is not None:
                self.db.rollback()
                return self._replayed(user, trip_id, existing), False

        trip = row.trip
        self._check_currency(data.currency, trip.currency)
        self._check_amount(data.amount_minor, trip.currency)
        category = self._check_category(data.category_id)
        self._check_date(data.expense_date, trip.end_date)
        split = self._calculate(
            data.amount_minor, trip.currency, data.payers, data.participants, data.split_type,
            self._active_member_ids(trip_id),
        )

        expense = Expense(
            trip_id=trip_id,
            title=data.title,
            description=data.description,
            amount_minor=data.amount_minor,
            currency=trip.currency,
            category_id=category.id,
            expense_date=data.expense_date,
            expense_time=data.expense_time,
            split_type=data.split_type,
            status=ACTIVE,
            created_by=user.id,  # always the authenticated user, never client-supplied
            client_request_id=client_request_id,
        )
        expense.payers = [ExpensePayer(user_id=p.user_id, paid_amount_minor=p.amount_minor) for p in data.payers]
        expense.participants = [ExpenseParticipant(user_id=p.user_id, split_value=p.split_value) for p in data.participants]
        self.db.add(expense)
        try:
            self.db.flush()
            self._log(
                trip_id, user.id, ActivityAction.EXPENSE_CREATED, expense.id,
                {
                    "title": expense.title,
                    "amount_minor": expense.amount_minor,
                    "currency": expense.currency,
                    "category": category.name,
                    "payer_count": len(data.payers),
                    "participant_count": len(data.participants),
                },
                new=self._snapshot(expense, category.name, {uid: a.share_minor for uid, a in split.by_user().items()}),
            )
            SplitStore(self.db).save(expense, split, SplitReason.CREATED, user.id)
            Notifier(self.db).expense_created(expense, trip, user, split.by_user())
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            if client_request_id:  # an identical concurrent request won the race
                existing = self.db.scalar(
                    select(Expense.id).where(Expense.created_by == user.id, Expense.client_request_id == client_request_id)
                )
                if existing is not None:
                    return self._replayed(user, trip_id, existing), False
            raise Conflict("The expense couldn't be saved. Please try again.") from exc
        return self._reload(row, user, expense.id), True

    def _replayed(self, user: User, trip_id: uuid.UUID, expense_id: uuid.UUID) -> ExpenseRead:
        row = self._load(user, trip_id)
        expense = self._expense(trip_id, expense_id)
        if expense.status == DELETED:
            raise Conflict("This request was already used for an expense that has since been deleted.")
        return self._read(expense, row, user, self._active_member_ids(trip_id), with_split=True)

    # --- Update ----------------------------------------------------------------------------------------

    def update_expense(self, user: User, trip_id: uuid.UUID, expense_id: uuid.UUID, data: ExpenseUpdate) -> ExpenseRead:
        row = self._load(user, trip_id, for_update=True)
        self._require(row, TripPermission.VIEW_EXPENSES)
        expense = self._expense(trip_id, expense_id, for_update=True)
        if expense.status == DELETED:
            raise ExpenseNotFound()
        self._ensure_can_manage(row, expense, user, "edit")
        self._writable(row)
        if data.version != expense.version:
            raise ExpenseModified()

        fields = data.model_fields_set - {"version"}
        for required in ("title", "amount_minor", "category_id", "expense_date", "payers", "participants", "split_type"):
            if required in fields and getattr(data, required) is None:
                raise ExpenseInvalid(required, "This field can't be empty.")

        trip = row.trip
        self._check_currency(data.currency if "currency" in fields else None, trip.currency)
        amount = data.amount_minor if "amount_minor" in fields else expense.amount_minor
        split_type = data.split_type if "split_type" in fields else expense.split_type
        payers = data.payers if "payers" in fields else [
            PayerIn(user_id=p.user_id, amount_minor=p.paid_amount_minor) for p in expense.payers
        ]
        participants = data.participants if "participants" in fields else [
            ParticipantIn(user_id=p.user_id, split_value=p.split_value) for p in expense.participants
        ]
        if "amount_minor" in fields:
            self._check_amount(amount, trip.currency)
        category = expense.category
        if "category_id" in fields and data.category_id != expense.category_id:
            category = self._check_category(data.category_id)
        if "expense_date" in fields and data.expense_date != expense.expense_date:
            self._check_date(data.expense_date, trip.end_date)
        # People already on this expense may stay even if they've left the trip.
        allowed = self._active_member_ids(trip_id) | {p.user_id for p in expense.payers} | {
            p.user_id for p in expense.participants
        }
        split = self._calculate(amount, trip.currency, payers, participants, split_type, allowed)

        store = SplitStore(self.db)
        before = store.amounts(expense.id)
        old_values = self._snapshot(expense, expense.category.name, {uid: share for uid, (_, share) in before.items()})
        changes = self._apply(expense, data, fields, category, amount, split_type, payers, participants)
        if not changes:
            self.db.rollback()
            return self._reload(row, user, expense_id)
        expense.updated_by = user.id
        expense.updated_at = utcnow()
        try:
            self._log(
                trip_id, user.id, ActivityAction.EXPENSE_UPDATED, expense.id,
                {"title": expense.title, "currency": trip.currency, "changes": changes},
                old=old_values,
                new=self._snapshot(expense, category.name, {uid: a.share_minor for uid, a in split.by_user().items()}),
            )
            # Same transaction: a new split revision only if the money inputs changed.
            store.save(expense, split, SplitReason.UPDATED, user.id)
            Notifier(self.db).expense_updated(
                expense, trip, user, before=before, after=split.by_user(), key=f"v{data.version}"
            )
            self.db.commit()
        except StaleDataError as exc:  # version moved underneath us
            self.db.rollback()
            raise ExpenseModified() from exc
        except IntegrityError as exc:
            self.db.rollback()
            raise Conflict("The expense couldn't be saved. Please try again.") from exc
        return self._reload(row, user, expense_id)

    def _apply(
        self,
        expense: Expense,
        data: ExpenseUpdate,
        fields: set[str],
        category: ExpenseCategory,
        amount: int,
        split_type: str,
        payers: list[PayerIn],
        participants: list[ParticipantIn],
    ) -> dict[str, Any]:
        """Apply the update in place and return a diff for the audit history."""
        changes: dict[str, Any] = {}

        def track(field: str, new: Any, *, show: Any = None) -> None:
            old = getattr(expense, field)
            if old != new:
                render = show or (lambda v: v.isoformat() if hasattr(v, "isoformat") else v)
                changes[field] = {"old": render(old), "new": render(new)}
                setattr(expense, field, new)

        if "title" in fields:
            track("title", data.title)
        if "description" in fields and expense.description != data.description:
            changes["description"] = {"changed": True}
            expense.description = data.description
        track("amount_minor", amount)
        if category.id != expense.category_id:
            changes["category"] = {"old": expense.category.name, "new": category.name}
            expense.category_id = category.id
        if "expense_date" in fields:
            track("expense_date", data.expense_date)
        if "expense_time" in fields:
            track("expense_time", data.expense_time, show=lambda v: v.strftime("%H:%M") if v else None)
        track("split_type", split_type)

        names = self._names(
            {p.user_id for p in expense.payers} | {p.user_id for p in payers}
            | {p.user_id for p in expense.participants} | {p.user_id for p in participants}
        )

        # Payers: update in place (keeps row ids, avoids unique-constraint churn).
        old_payers = {p.user_id: p.paid_amount_minor for p in expense.payers}
        new_payers = {p.user_id: p.amount_minor for p in payers}
        if old_payers != new_payers:
            snapshot = lambda m: [  # noqa: E731
                {"user_id": str(uid), "name": names.get(uid), "amount_minor": amt}
                for uid, amt in sorted(m.items(), key=lambda kv: (-kv[1], names.get(kv[0], "")))
            ]
            changes["payers"] = {"old": snapshot(old_payers), "new": snapshot(new_payers)}
            for payer in list(expense.payers):
                if payer.user_id not in new_payers:
                    expense.payers.remove(payer)
                elif payer.paid_amount_minor != new_payers[payer.user_id]:
                    payer.paid_amount_minor = new_payers[payer.user_id]
            for uid, amt in new_payers.items():
                if uid not in old_payers:
                    expense.payers.append(ExpensePayer(user_id=uid, paid_amount_minor=amt))

        old_parts = {p.user_id: p.split_value for p in expense.participants}
        new_parts = {p.user_id: p.split_value for p in participants}
        if old_parts != new_parts:
            added = [uid for uid in new_parts if uid not in old_parts]
            removed = [uid for uid in old_parts if uid not in new_parts]
            entry: dict[str, Any] = {"old_count": len(old_parts), "new_count": len(new_parts)}
            if added:
                entry["added"] = [{"user_id": str(uid), "name": names.get(uid)} for uid in added]
            if removed:
                entry["removed"] = [{"user_id": str(uid), "name": names.get(uid)} for uid in removed]
            if any(old_parts[uid] != new_parts[uid] for uid in old_parts.keys() & new_parts.keys()):
                entry["split_values_changed"] = True
            changes["participants"] = entry
            for part in list(expense.participants):
                if part.user_id not in new_parts:
                    expense.participants.remove(part)
                elif part.split_value != new_parts[part.user_id]:
                    part.split_value = new_parts[part.user_id]
            for uid in added:
                expense.participants.append(ExpenseParticipant(user_id=uid, split_value=new_parts[uid]))
        return changes

    # --- Delete -------------------------------------------------------------------------------------------

    def delete_expense(self, user: User, trip_id: uuid.UUID, expense_id: uuid.UUID) -> None:
        row = self._load(user, trip_id, for_update=True)
        self._require(row, TripPermission.VIEW_EXPENSES)
        expense = self._expense(trip_id, expense_id, for_update=True)
        if expense.status == DELETED:
            raise ExpenseNotFound()
        self._ensure_can_manage(row, expense, user, "delete")
        self._writable(row)
        amounts = SplitStore(self.db).amounts(expense.id)
        now = utcnow()
        expense.status = DELETED
        expense.deleted_at = now
        expense.deleted_by = user.id
        expense.updated_at = now
        self._log(
            trip_id, user.id, ActivityAction.EXPENSE_DELETED, expense.id,
            {
                "title": expense.title,
                "amount_minor": expense.amount_minor,
                "currency": expense.currency,
                "category": expense.category.name,
            },
            old=self._snapshot(expense, expense.category.name, {uid: share for uid, (_, share) in amounts.items()}),
        )
        Notifier(self.db).expense_deleted(expense, row.trip, user, amounts)
        try:
            self.db.commit()
        except StaleDataError as exc:
            self.db.rollback()
            raise ExpenseModified() from exc
