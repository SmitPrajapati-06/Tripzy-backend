"""What each business event notifies, whom, and which live updates it sends.

One method per event, called by the owning service *inside its transaction*,
just before it commits. Nothing here commits.

Who is notified: only people the event concerns who are active members of the
trip, never the person who did it. Live "something changed" events go to all
active members (including the actor's other devices).
"""

import uuid
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.money import format_minor
from app.core.permissions import TripRole
from app.db.types import utcnow
from app.models import (
    Expense,
    InvitationStatus,
    InvitationType,
    MembershipStatus,
    Settlement,
    Trip,
    TripInvitation,
    TripMember,
    TripStatus,
    User,
)
from app.models import NotificationType as T
from app.realtime import events
from app.services import email_service
from app.services.notification_service import Draft, NotificationService, clean_text

if TYPE_CHECKING:
    from app.services.splitting import PersonAllocation

Ids = Iterable[uuid.UUID]
ADMIN = TripRole.ADMIN.value
EMAIL_INVITATION = InvitationType.EMAIL.value
ROLE_LABELS = {"admin": "an admin", "member": "a member", "viewer": "a viewer"}

# Which edits of a trip are worth telling people about (a new cover isn't).
TRIP_FIELD_LABELS = (
    ("name", {"name"}),
    ("destination", {"destination"}),
    ("dates", {"start_date", "end_date"}),
    ("details", {"description", "estimated_budget", "currency"}),
)


def _short(text: str, limit: int = 80) -> str:
    return clean_text(text, limit)


def _listed(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


class Notifier:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.notifications = NotificationService(db)

    # --- Helpers ------------------------------------------------------------------------

    def _members(self, trip_id: uuid.UUID) -> dict[uuid.UUID, str]:
        """Active members and their roles, as of the last flush."""
        return dict(
            self.db.execute(
                select(TripMember.user_id, TripMember.role).where(
                    TripMember.trip_id == trip_id, TripMember.status == MembershipStatus.ACTIVE.value
                )
            ).all()
        )

    def _admins(self, trip_id: uuid.UUID) -> set[uuid.UUID]:
        return {uid for uid, role in self._members(trip_id).items() if role == ADMIN}

    def _send(self, drafts: list[Draft]) -> None:
        self.notifications.create_bulk_notifications(drafts)

    def _dashboards(self, users: Ids) -> None:
        events.emit(self.db, events.DASHBOARD_UPDATED, {}, users)

    def _trip_changed(self, trip_id: uuid.UUID, users: Ids, change: str) -> None:
        users = list(users)
        events.emit(self.db, events.TRIP_UPDATED, {"trip_id": str(trip_id), "change": change}, users)
        self._dashboards(users)

    def _access_lost(self, trip_id: uuid.UUID, users: Ids, change: str) -> None:
        users = list(users)
        events.emit(self.db, events.TRIP_UPDATED, {"trip_id": str(trip_id), "change": change}, users, revoke=True)
        self._dashboards(users)

    def _money_changed(self, trip_id: uuid.UUID, users: Ids, name: str, data: dict[str, str]) -> None:
        users = list(users)
        trip = {"trip_id": str(trip_id)}
        events.emit(self.db, name, {**trip, **data}, users, trip_scope=trip_id)
        events.emit(self.db, events.BALANCE_UPDATED, trip, users, trip_scope=trip_id)
        self._dashboards(users)

    # --- Trips ----------------------------------------------------------------------------

    def trip_created(self, trip: Trip, actor: User) -> None:
        self._trip_changed(trip.id, [actor.id], "created")

    def trip_changed(self, trip: Trip, actor: User, change: str, fields: Iterable[str] = ()) -> None:
        """``change``: updated, completed, reopened, archived, restored or deleted."""
        members = self._members(trip.id)
        name, who = _short(trip.name), _short(actor.full_name)
        fields = set(fields)
        labels = [label for label, names in TRIP_FIELD_LABELS if fields & names]
        texts: dict[str, tuple[T, str, str]] = {
            "completed": (T.TRIP_UPDATED, f"{name} is complete", f"{who} marked the trip as completed."),
            "reopened": (T.TRIP_UPDATED, f"{name} was reopened", f"{who} reopened the trip."),
            "archived": (T.TRIP_ARCHIVED, f"{name} was archived", f"{who} archived the trip. It's now read-only."),
            "restored": (T.TRIP_RESTORED, f"{name} was restored", f"{who} restored the trip. It can be edited again."),
            "deleted": (T.TRIP_DELETED, f"{name} was deleted", f"{who} deleted this trip. You no longer have access to it."),
        }
        if labels:
            texts["updated"] = (T.TRIP_UPDATED, f"{name} was updated", f"{who} changed the trip's {_listed(labels)}.")
        deleted = change == "deleted"
        if change in texts:
            kind, title, message = texts[change]
            self._send(
                [
                    Draft(
                        recipient_id=uid, type=kind, key=f"trip_{change}:{trip.id}:v{trip.version}",
                        title=title, message=message, trip_id=trip.id, actor_id=actor.id,
                        action_url=None if deleted else f"/trips/{trip.id}",
                        entity_type="trip", entity_id=trip.id, meta={"trip_name": name},
                    )
                    for uid in members
                ]
            )
        (self._access_lost if deleted else self._trip_changed)(trip.id, members, change)

    # --- Members -----------------------------------------------------------------------------

    def member_joined(self, trip: Trip, user: User, inv: TripInvitation) -> None:
        members = self._members(trip.id)
        name, who = _short(trip.name), _short(user.full_name)
        key = f"member_joined:{trip.id}:{user.id}:{int(utcnow().timestamp())}"
        drafts = []
        for uid, role in members.items():
            # Whoever runs the invitations hears about the answer; everyone else, about the new person.
            answered = inv.invitation_type == EMAIL_INVITATION and (uid == inv.invited_by or role == ADMIN)
            drafts.append(
                Draft(
                    recipient_id=uid,
                    type=T.INVITATION_ACCEPTED if answered else T.MEMBER_JOINED,
                    key=key,
                    title=f"{who} joined {name}",
                    message=f"{who} accepted the invitation and is now {ROLE_LABELS[inv.role]}."
                    if answered
                    else f"{who} is now {ROLE_LABELS[inv.role]} of the trip.",
                    trip_id=trip.id, actor_id=user.id, action_url=f"/trips/{trip.id}/members",
                    entity_type="user", entity_id=user.id, meta={"trip_name": name},
                )
            )
        self._send(drafts)
        self.notifications.resolve(user.id, T.INVITATION_RECEIVED, inv.id)
        everyone = {user.id, *members}
        self._invitation_changed(inv, "accepted", everyone)
        self._trip_changed(trip.id, everyone, "members")

    def role_changed(self, trip: Trip, actor: User, member: TripMember, new_role: str) -> None:
        name = _short(trip.name)
        self._send(
            [
                Draft(
                    recipient_id=member.user_id, type=T.ROLE_CHANGED, key=f"role_changed:{member.id}:{uuid.uuid4().hex}",
                    title=f"Your role in {name} changed",
                    message=f"{_short(actor.full_name)} made you {ROLE_LABELS[new_role]}.",
                    trip_id=trip.id, actor_id=actor.id, action_url=f"/trips/{trip.id}/members",
                    entity_type="trip", entity_id=trip.id, meta={"trip_name": name, "role": new_role},
                )
            ]
        )
        self._trip_changed(trip.id, self._members(trip.id), "members")

    def member_gone(self, trip: Trip, actor: User, member: TripMember) -> None:
        """Removed by ``actor``, or left (``actor`` is the member)."""
        others = {uid: role for uid, role in self._members(trip.id).items() if uid != member.user_id}
        name, who = _short(trip.name), _short(actor.full_name)
        key = f"{member.id}:{int(member.joined_at.timestamp())}"
        common = dict(trip_id=trip.id, actor_id=actor.id, entity_type="trip", entity_id=trip.id, meta={"trip_name": name})
        if member.user_id == actor.id:
            drafts = [
                Draft(
                    recipient_id=uid, type=T.MEMBER_LEFT, key=f"member_left:{key}", title=f"{who} left {name}",
                    message="Their expenses and payments are kept.", action_url=f"/trips/{trip.id}/members", **common,
                )
                for uid, role in others.items()
                if role == ADMIN
            ]
        else:
            drafts = [
                Draft(
                    recipient_id=member.user_id, type=T.MEMBER_REMOVED, key=f"member_removed:{key}",
                    title=f"You were removed from {name}",
                    message=f"{who} removed you from the trip. You no longer have access to it.", **common,
                )
            ]
        self._send(drafts)
        self._access_lost(trip.id, [member.user_id], "access_lost")
        self._trip_changed(trip.id, others, "members")

    # --- Invitations ---------------------------------------------------------------------------

    def _invitation_changed(self, inv: TripInvitation, status: str, users: Ids) -> None:
        events.emit(self.db, events.INVITATION_UPDATED, {"invitation_id": str(inv.id), "status": status}, users)

    def _invitation_received(self, inv: TripInvitation, trip: Trip, inviter: User, invitee_id: uuid.UUID) -> None:
        name = _short(trip.name)
        self._send(
            [
                Draft(
                    recipient_id=invitee_id, type=T.INVITATION_RECEIVED, key=f"invitation_received:{inv.id}",
                    title=f"You're invited to {name}",
                    message=f"{_short(inviter.full_name)} invited you to join as {ROLE_LABELS[inv.role]}.",
                    trip_id=trip.id, actor_id=inviter.id, action_url="/dashboard#invitations",
                    entity_type="invitation", entity_id=inv.id, meta={"trip_name": name},
                )
            ]
        )
        self._invitation_changed(inv, "pending", [invitee_id])
        self._dashboards([invitee_id])

    def invitations_sent(self, invitations: Iterable[TripInvitation], trip: Trip, inviter: User) -> None:
        """New email invitations: people who already have an account get a notification."""
        for inv in invitations:
            if inv.invited_user_id is not None:
                self._invitation_received(inv, trip, inviter, inv.invited_user_id)
        self._trip_changed(trip.id, self._admins(trip.id), "invitations")

    def account_verified(self, user: User) -> None:
        """A newly verified address: invitations waiting for it become visible."""
        rows = self.db.execute(
            select(TripInvitation, Trip, User)
            .join(Trip, Trip.id == TripInvitation.trip_id)
            .join(User, User.id == TripInvitation.invited_by)
            .where(
                TripInvitation.invitation_type == EMAIL_INVITATION,
                TripInvitation.email == user.email,
                TripInvitation.status == InvitationStatus.PENDING.value,
                TripInvitation.expires_at > utcnow(),
                Trip.deleted_at.is_(None),
                Trip.status != TripStatus.ARCHIVED.value,
            )
        ).all()
        for inv, trip, inviter in rows:
            inv.invited_user_id = user.id
            self._invitation_received(inv, trip, inviter, user.id)

    def invitation_declined(self, inv: TripInvitation, user: User | None) -> None:
        trip = self.db.get(Trip, inv.trip_id)
        admins = self._admins(trip.id)  # only admins may see an invitee's address
        name = _short(trip.name)
        who = _short(user.full_name if user else inv.email or "Someone")
        self._send(
            [
                Draft(
                    recipient_id=uid, type=T.INVITATION_DECLINED, key=f"invitation_declined:{inv.id}",
                    title=f"{who} declined to join {name}", message="You can invite them again from the members page.",
                    trip_id=trip.id, actor_id=user.id if user else None, action_url=f"/trips/{trip.id}/members",
                    entity_type="invitation", entity_id=inv.id, meta={"trip_name": name},
                )
                for uid in admins
            ]
        )
        self._closed(inv, "declined", admins, user.id if user else inv.invited_user_id)

    def invitation_revoked(self, inv: TripInvitation) -> None:
        self._closed(inv, "revoked", self._admins(inv.trip_id), inv.invited_user_id)

    def _closed(self, inv: TripInvitation, status: str, admins: set[uuid.UUID], invitee: uuid.UUID | None) -> None:
        if invitee:
            self.notifications.resolve(invitee, T.INVITATION_RECEIVED, inv.id)
            self._dashboards([invitee])
        self._invitation_changed(inv, status, admins | ({invitee} if invitee else set()))
        self._trip_changed(inv.trip_id, admins, "invitations")

    def invitations_expired(self, invitation_ids: Iterable[uuid.UUID]) -> None:
        """Tell whoever sent an email invitation that nobody answered it in time."""
        rows = self.db.execute(
            select(TripInvitation, Trip)
            .join(Trip, Trip.id == TripInvitation.trip_id)
            .where(
                TripInvitation.id.in_(list(invitation_ids)),
                TripInvitation.invitation_type == EMAIL_INVITATION,
                Trip.deleted_at.is_(None),
            )
        ).all()
        for inv, trip in rows:
            admins = self._admins(trip.id)
            name = _short(trip.name)
            if inv.invited_by in admins:
                self._send(
                    [
                        Draft(
                            recipient_id=inv.invited_by, type=T.INVITATION_EXPIRED, key=f"invitation_expired:{inv.id}",
                            title=f"An invitation to {name} expired",
                            message=f"{_short(inv.email or 'Someone')} didn't respond in time. You can invite them again.",
                            trip_id=trip.id, action_url=f"/trips/{trip.id}/members",
                            entity_type="invitation", entity_id=inv.id, meta={"trip_name": name},
                        )
                    ]
                )
            self._closed(inv, "expired", admins, inv.invited_user_id)

    # --- Expenses ----------------------------------------------------------------------------------

    @staticmethod
    def _share(allocation: "PersonAllocation | None", currency: str) -> str:
        return f"Your share is {format_minor(allocation.share_minor, currency)}." if allocation else ""

    @staticmethod
    def _expense(expense: Expense, trip: Trip, actor: User, uid: uuid.UUID, kind: T, key: str, verb: str, tail: str) -> Draft:
        title, trip_name = _short(expense.title), _short(trip.name)
        return Draft(
            recipient_id=uid, type=kind, key=key,
            title=f"{_short(actor.full_name)} {verb} “{title}”",
            message=f"{format_minor(expense.amount_minor, expense.currency)} in {trip_name}. {tail}",
            trip_id=trip.id, actor_id=actor.id, action_url=f"/trips/{trip.id}/expenses/{expense.id}",
            entity_type="expense", entity_id=expense.id, meta={"trip_name": trip_name, "expense_title": title},
        )

    def expense_created(
        self, expense: Expense, trip: Trip, actor: User, split: Mapping[uuid.UUID, "PersonAllocation"]
    ) -> None:
        members = self._members(trip.id)
        self._send(
            [
                self._expense(
                    expense, trip, actor, uid, T.EXPENSE_ADDED, f"expense_added:{expense.id}", "added",
                    self._share(split[uid], expense.currency),
                )
                for uid in split
                if uid in members
            ]
        )
        self._money_changed(trip.id, members, events.EXPENSE_CREATED, {"expense_id": str(expense.id)})

    def expense_updated(
        self,
        expense: Expense,
        trip: Trip,
        actor: User,
        *,
        before: Mapping[uuid.UUID, tuple[int, int]],
        after: Mapping[uuid.UUID, "PersonAllocation"],
        key: str,
    ) -> None:
        """``before``: (paid, share) per person as saved until now; ``key`` identifies this edit."""
        members = self._members(trip.id)
        drafts = []
        for uid in (before.keys() | after.keys()) & members.keys():
            now = after.get(uid)
            tail = self._share(now, expense.currency)
            if uid not in before:
                kind, verb = T.EXPENSE_PARTICIPANT_ADDED, "added you to"
            elif now is None:
                kind, verb, tail = T.EXPENSE_ALLOCATION_CHANGED, "took you off", "You're no longer part of this expense."
            elif before[uid] != (now.paid_minor, now.share_minor):
                kind, verb = T.EXPENSE_ALLOCATION_CHANGED, "changed your part of"
            else:
                kind, verb = T.EXPENSE_UPDATED, "edited"
            drafts.append(self._expense(expense, trip, actor, uid, kind, f"expense_updated:{expense.id}:{key}", verb, tail))
        self._send(drafts)
        self._money_changed(trip.id, members, events.EXPENSE_UPDATED, {"expense_id": str(expense.id)})

    def expense_deleted(self, expense: Expense, trip: Trip, actor: User, people: Ids) -> None:
        members = self._members(trip.id)
        self._send(
            [
                self._expense(
                    expense, trip, actor, uid, T.EXPENSE_DELETED, f"expense_deleted:{expense.id}", "deleted",
                    "It no longer counts towards your balance.",
                )
                for uid in set(people) & members.keys()
            ]
        )
        self._money_changed(trip.id, members, events.EXPENSE_DELETED, {"expense_id": str(expense.id)})

    # --- Settlements -----------------------------------------------------------------------------------

    def settlement(self, s: Settlement, trip: Trip, actor: User, change: str, reason: str | None = None) -> None:
        """``change``: reported, recorded, confirmed, rejected, cancelled or reversed."""
        amount = format_minor(s.amount_minor, s.currency)
        name, who = _short(trip.name), _short(actor.full_name)
        because = f" Reason: {_short(reason, 200)}" if reason else ""
        title, message = {
            "reported": (f"{who} says they paid you {amount}", f"Check that you received it, then confirm it in {name}."),
            "recorded": (f"{who} recorded your payment of {amount}", f"It now counts towards your balance in {name}."),
            "confirmed": (f"{who} confirmed your payment of {amount}", f"Your balance in {name} is updated."),
            "rejected": (f"{who} didn't confirm your payment of {amount}", f"In {name}.{because}"),
            "cancelled": (f"{who} cancelled a payment of {amount}", f"It no longer needs confirmation in {name}.{because}"),
            "reversed": (f"{who} reversed your payment of {amount}", f"It no longer counts in {name}.{because}"),
        }[change]
        recipients = {s.receiver_id} if change == "reported" else {s.payer_id}
        if change == "cancelled":
            recipients.add(s.receiver_id)

        def email(user: User) -> email_service.OutgoingEmail:
            from app.services.settlement_service import settlements_url

            return email_service.settlement_email(
                to=user.email, name=user.full_name, event=change, actor_name=actor.full_name, amount=amount,
                trip_name=trip.name, url=settlements_url(trip.id), reason=reason,
            )

        self._send(
            [
                Draft(
                    recipient_id=uid, type=T(f"settlement_{change}"), key=f"settlement_{change}:{s.id}",
                    title=title, message=message, trip_id=trip.id, actor_id=actor.id,
                    action_url=f"/trips/{trip.id}/settlements", entity_type="settlement", entity_id=s.id,
                    meta={"trip_name": name}, email=email,
                )
                for uid in recipients
            ]
        )
        created = change in ("reported", "recorded")
        if not created:  # whatever was asked of the receiver has been dealt with
            self.notifications.resolve(s.receiver_id, T.SETTLEMENT_REPORTED, s.id)
        self._money_changed(
            trip.id,
            self._members(trip.id),
            events.SETTLEMENT_CREATED if created else events.SETTLEMENT_UPDATED,
            {"settlement_id": str(s.id), "status": change},
        )

    # --- Account ------------------------------------------------------------------------------------------

    def account(self, user: User, kind: T, title: str, message: str) -> None:
        """Security notices: always delivered in the app."""
        self._send(
            [
                Draft(
                    recipient_id=user.id, type=kind, key=f"{kind.value}:{uuid.uuid4().hex}",
                    title=title, message=message, action_url="/profile",
                )
            ]
        )
