"""The signed-in user's dashboard: everything across their trips, read-only.

Scope: trips the user is an **active** member of, not deleted. Archived trips
are counted separately and left out of every amount and list, because nothing
in them can change any more.

Money: the same numbers as a trip's Settlements tab
(``BalanceCalculator.user_positions``), summed per currency and never across
currencies. "You owe" and "You're owed" are summed separately: owing 500 on
one trip and being owed 500 on another is *not* "settled", because they are
different people's money.

Every method runs a fixed number of queries, however many trips there are.
"""

import math
import uuid
from datetime import date

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session, aliased, joinedload

from app.core.permissions import TripPermission, has_trip_permission
from app.models import (
    ActivityAction,
    ActivityCategory,
    MembershipStatus,
    Settlement,
    SettlementStatus,
    Trip,
    TripActivity,
    TripMember,
    TripStatus,
    User,
)
from app.repositories.trip_repository import TripRepository, TripRow, escape_like
from app.schemas.dashboard import (
    ActivityTrip,
    CurrencySummary,
    DashboardActivity,
    DashboardActivityList,
    DashboardSummary,
    DashboardTrip,
    DashboardTripList,
    PendingActions,
    PendingPayment,
    PendingSettlements,
    TripCounts,
)
from app.schemas.membership import UserSummary
from app.services.membership_service import MembershipService
from app.services.notification_service import NotificationService
from app.services.settlement_service import BalanceCalculator
from app.services.trip_service import to_read, today_utc

ACTIVE = MembershipStatus.ACTIVE.value
ARCHIVED = TripStatus.ARCHIVED.value
PENDING = SettlementStatus.PENDING.value
MAX_PENDING_ITEMS = 50

# Bookkeeping that isn't interesting at a glance (the trip's own log has it).
HIDDEN_ACTIVITY = (
    ActivityAction.INVITATION_RESENT.value,
    ActivityAction.INVITATION_REVOKED.value,
    ActivityAction.INVITATION_EXPIRED.value,
    ActivityAction.LINK_CREATED.value,
    ActivityAction.LINK_REGENERATED.value,
    ActivityAction.LINK_REVOKED.value,
    ActivityAction.EXPENSE_SPLIT_RECALCULATED.value,
)


def _person(user: User | None) -> UserSummary | None:
    return UserSummary(id=user.id, full_name=user.full_name, avatar_id=user.avatar_id) if user else None


def _mine(user_id: uuid.UUID):
    """JOIN condition: the user's active membership of a trip."""
    return and_(TripMember.trip_id == Trip.id, TripMember.user_id == user_id, TripMember.status == ACTIVE)


class DashboardService:
    def __init__(self, db: Session, today: date | None = None) -> None:
        self.db = db
        self.trips = TripRepository(db)
        self.calculator = BalanceCalculator(db)
        self.today = today or today_utc()

    def _promote(self, user: User) -> None:
        if self.trips.promote_started(self.today, user_id=user.id):
            self.db.commit()

    # --- Summary ---------------------------------------------------------------------------

    def summary(self, user: User) -> DashboardSummary:
        self._promote(user)
        counts = self.trips.status_counts(user.id)
        live = (TripStatus.UPCOMING.value, TripStatus.ACTIVE.value, TripStatus.COMPLETED.value)

        currency_of = dict(
            self.db.execute(
                select(Trip.id, Trip.currency)
                .join(TripMember, _mine(user.id))
                .where(Trip.deleted_at.is_(None), Trip.status != ARCHIVED)
            ).all()
        )
        positions = self.calculator.user_positions(user.id, list(currency_of))
        finances: dict[str, CurrencySummary] = {}
        for trip_id, currency in currency_of.items():
            p = positions[trip_id]
            f = finances.get(currency)
            if f is None:
                f = finances[currency] = CurrencySummary(
                    currency=currency, trip_count=0, expense_count=0, total_expenses_minor=0, paid_minor=0, share_minor=0,
                    you_owe_minor=0, youre_owed_minor=0, outstanding_minor=0, settled_paid_minor=0,
                    settled_received_minor=0, pending_paid_minor=0, pending_received_minor=0,
                )
            balance = p.ledger.adjusted_minor
            f.trip_count += 1
            f.expense_count += p.expense_count
            f.total_expenses_minor += p.total_expenses_minor
            f.paid_minor += p.ledger.paid_minor
            f.share_minor += p.ledger.share_minor
            f.you_owe_minor += max(0, -balance)
            f.youre_owed_minor += max(0, balance)
            f.outstanding_minor += abs(balance)
            f.settled_paid_minor += p.ledger.settled_paid_minor
            f.settled_received_minor += p.ledger.settled_received_minor
            f.pending_paid_minor += p.pending_paid_minor
            f.pending_received_minor += p.pending_received_minor

        to_confirm, awaiting = self._pending_counts(user)
        return DashboardSummary(
            trips=TripCounts(
                total=sum(counts.get(s, 0) for s in live), archived=counts.get(ARCHIVED, 0),
                **{s: counts.get(s, 0) for s in live},
            ),
            finances=sorted(finances.values(), key=lambda f: (-f.trip_count, f.currency)),
            pending_settlements=PendingSettlements(to_confirm=to_confirm, awaiting_others=awaiting, total=to_confirm + awaiting),
            pending_invitations=len(MembershipService(self.db).my_invitations(user)),
            unread_notifications=NotificationService(self.db).get_unread_count(user.id),
            balances_consistent=all(p.consistent for p in positions.values()),
        )

    # --- Trips --------------------------------------------------------------------------------

    def list_trips(
        self, user: User, *, search: str | None, status: str | None, sort: str, page: int, page_size: int
    ) -> DashboardTripList:
        self._promote(user)
        last_logged = (
            select(func.max(TripActivity.created_at)).where(TripActivity.trip_id == Trip.id).correlate(Trip).scalar_subquery()
        )
        # Editing a trip isn't logged as an activity, so its own timestamp counts too.
        last_activity = case((last_logged > Trip.updated_at, last_logged), else_=Trip.updated_at).label("last_activity")
        filters = [Trip.status == status] if status else [Trip.status != ARCHIVED]
        if search:
            pattern = f"%{escape_like(search)}%"
            filters.append(or_(Trip.name.ilike(pattern, escape="\\"), Trip.destination.ilike(pattern, escape="\\")))
        base = self.trips.visible(user.id).where(*filters)
        total = self.db.scalar(select(func.count()).select_from(base.with_only_columns(Trip.id).subquery())) or 0
        ordering = {
            "recent_activity": last_activity.desc(),
            "start_date": Trip.start_date.asc(),
            "name": func.lower(Trip.name).asc(),
            "created_at": Trip.created_at.desc(),
        }[sort]
        rows = self.db.execute(
            base.add_columns(last_activity)
            .options(joinedload(Trip.creator, innerjoin=True))
            .order_by(ordering, Trip.created_at.desc(), Trip.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        positions = self.calculator.user_positions(user.id, [r[0].id for r in rows])
        return DashboardTripList(
            items=[
                DashboardTrip(
                    # model_dump would serialise the budget: pass the fields through as they are.
                    **dict(to_read(TripRow(trip, role, members), user.id)),
                    total_expenses_minor=positions[trip.id].total_expenses_minor,
                    my_balance_minor=positions[trip.id].ledger.adjusted_minor,
                    last_activity_at=last,
                )
                for trip, role, members, last in rows
            ],
            total=total,
            page=page,
            page_size=page_size,
            pages=math.ceil(total / page_size) if total else 0,
        )

    # --- Recent activity ----------------------------------------------------------------------------

    def recent_activity(self, user: User, limit: int) -> DashboardActivityList:
        """A preview: the newest entries of the trips' activity history."""
        in_scope = (Trip.deleted_at.is_(None), Trip.status != ARCHIVED)
        logged = self.db.execute(
            select(TripActivity, Trip)
            .join(Trip, Trip.id == TripActivity.trip_id)
            .join(TripMember, _mine(user.id))
            .where(*in_scope, TripActivity.action.not_in(HIDDEN_ACTIVITY))
            .options(joinedload(TripActivity.actor), joinedload(TripActivity.target))
            .order_by(TripActivity.created_at.desc(), TripActivity.id)
            .limit(limit)
        ).all()
        items = [
            DashboardActivity(
                id=a.id, action=a.action, actor=_person(a.actor), target=_person(a.target), trip=self._trip(trip),
                expense_id=a.expense_id, settlement_id=a.settlement_id,
                # Invitees' addresses are personal data; the dashboard doesn't need them.
                details={k: v for k, v in (a.details or {}).items() if k != "email"},
                url=self._activity_url(a), created_at=a.created_at,
            )
            for a, trip in logged
        ]
        return DashboardActivityList(items=items)

    @staticmethod
    def _trip(trip: Trip) -> ActivityTrip:
        return ActivityTrip(id=trip.id, name=trip.name, cover_id=trip.cover_id)

    @staticmethod
    def _activity_url(a: TripActivity) -> str:
        base = f"/trips/{a.trip_id}"
        if a.settlement_id:
            return f"{base}/settlements"
        if a.expense_id:
            deleted = a.action == ActivityAction.EXPENSE_DELETED.value
            return f"{base}/expenses" if deleted else f"{base}/expenses/{a.expense_id}"
        return f"{base}/members" if a.category == ActivityCategory.MEMBER.value else base

    # --- Pending actions -----------------------------------------------------------------------------

    def _pending_scope(self, user: User) -> tuple:
        return (
            Settlement.status == PENDING,
            or_(Settlement.receiver_id == user.id, Settlement.payer_id == user.id),
            Trip.deleted_at.is_(None),
            Trip.status != ARCHIVED,
        )

    def _pending_counts(self, user: User) -> tuple[int, int]:
        """(to confirm, awaiting others). Viewers can't confirm, so theirs aren't actions."""
        to_confirm = awaiting = 0
        for receiver_id, role, count in self.db.execute(
            select(Settlement.receiver_id, TripMember.role, func.count(Settlement.id))
            .join(Trip, Trip.id == Settlement.trip_id)
            .join(TripMember, _mine(user.id))
            .where(*self._pending_scope(user))
            .group_by(Settlement.receiver_id, TripMember.role)
        ):
            if receiver_id != user.id:
                awaiting += count
            elif has_trip_permission(role, TripPermission.PARTICIPATE_IN_SETTLEMENTS):
                to_confirm += count
        return to_confirm, awaiting

    def pending_actions(self, user: User) -> PendingActions:
        payer, receiver = aliased(User), aliased(User)
        rows = self.db.execute(
            select(Settlement, Trip, TripMember.role, payer, receiver)
            .join(Trip, Trip.id == Settlement.trip_id)
            .join(TripMember, _mine(user.id))
            .join(payer, payer.id == Settlement.payer_id)
            .join(receiver, receiver.id == Settlement.receiver_id)
            .where(*self._pending_scope(user))
            .order_by(Settlement.created_at.desc(), Settlement.id)
            .limit(MAX_PENDING_ITEMS * 2)
        ).all()
        confirm: list[PendingPayment] = []
        awaiting: list[PendingPayment] = []
        for s, trip, role, paid_by, paid_to in rows:
            mine_to_confirm = s.receiver_id == user.id
            if mine_to_confirm and not has_trip_permission(role, TripPermission.PARTICIPATE_IN_SETTLEMENTS):
                continue
            (confirm if mine_to_confirm else awaiting).append(
                PendingPayment(
                    id=s.id, kind="confirm_payment" if mine_to_confirm else "awaiting_response", trip=self._trip(trip),
                    other=_person(paid_by if mine_to_confirm else paid_to), amount_minor=s.amount_minor,
                    currency=s.currency, payment_method=s.payment_method, created_at=s.created_at,
                    url=f"/trips/{trip.id}/settlements",
                )
            )
        invitations = MembershipService(self.db).my_invitations(user)
        return PendingActions(
            total=len(invitations) + len(confirm),
            invitations=invitations,
            confirm_payments=confirm[:MAX_PENDING_ITEMS],
            awaiting_response=awaiting[:MAX_PENDING_ITEMS],
        )
