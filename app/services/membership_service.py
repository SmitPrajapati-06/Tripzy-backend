"""Trip membership, invitations, shareable links and the membership activity log.

Authorization
-------------
Every operation first resolves the caller's *active* membership of the trip
(non-members get 404, exactly like the trip endpoints) and then checks the
role policy in :mod:`app.core.permissions`. Nothing the client sends (roles,
user ids, invitation status) is trusted.

Safety rules
------------
* A trip always keeps at least one active admin: the last admin can neither
  be removed, nor downgraded, nor leave. Membership mutations lock the trip row
  (``SELECT … FOR UPDATE`` on PostgreSQL) so two admins acting at the same time
  cannot both pass the check.
* Invitations are consumed with *conditional* ``UPDATE`` statements
  (``WHERE status = 'pending' AND expires_at > now [AND use_count < max_uses]``),
  so concurrent accepts can never accept twice or exceed a link's use limit.
* The unique (trip_id, user_id) constraint makes duplicate memberships
  impossible; a former member who rejoins re-activates their existing row.
* Only SHA-256 digests of invitation tokens are stored. Raw tokens appear only
  in the emailed link or in the response that created a shareable link, and
  are never logged or written to the activity log.
"""

import logging
import math
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from email_validator import EmailNotValidError, validate_email
from fastapi import status as http_status
from sqlalchemy import and_, case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.core.config import get_settings
from app.core.exceptions import AppError, Conflict, PermissionDenied
from app.core.permissions import TripPermission, TripRole, ensure_trip_permission, has_trip_permission
from app.core.rate_limit import enforce
from app.core.security import generate_opaque_token, hash_token
from app.db.types import utcnow
from app.models import (
    ActivityAction,
    ActivityCategory,
    DeliveryStatus,
    InvitationStatus,
    InvitationType,
    MembershipStatus,
    Trip,
    TripActivity,
    TripInvitation,
    TripMember,
    TripStatus,
    User,
)
from app.repositories.trip_repository import TripRepository, TripRow
from app.schemas.membership import (
    AcceptResponse,
    ActivityListResponse,
    ActivityRead,
    DeclineResponse,
    InvitationBatchResponse,
    InvitationCreate,
    InvitationLinkCreate,
    InvitationLinkCreated,
    InvitationListResponse,
    InvitationPreview,
    InvitationRead,
    InvitationTrip,
    InviteResult,
    MemberListResponse,
    MemberRead,
    MyInvitationRead,
    ResendResponse,
    RoleCounts,
    UserSummary,
)
from app.services import email_service
from app.services.activity_service import ActivityDraft, ActivityService
from app.services.notification_events import Notifier
from app.services.trip_service import TripArchived, TripNotFound

logger = logging.getLogger("tripzy.membership")

ACTIVE = MembershipStatus.ACTIVE.value
PENDING = InvitationStatus.PENDING.value
EMAIL = InvitationType.EMAIL.value
LINK = InvitationType.SHAREABLE_LINK.value
MAX_PENDING_LINKS = 10


# --- Errors ----------------------------------------------------------------------------


class MemberNotFound(AppError):
    status_code = http_status.HTTP_404_NOT_FOUND
    code = "member_not_found"
    message = "This person is not a member of the trip."


class InvitationNotFound(AppError):
    status_code = http_status.HTTP_404_NOT_FOUND
    code = "invitation_not_found"
    message = "This invitation link is invalid. Ask the trip admin for a new one."


class InvitationGone(AppError):
    status_code = http_status.HTTP_410_GONE


class InvitationExpired(InvitationGone):
    code = "invitation_expired"
    message = "This invitation has expired. Ask the trip admin to send a new one."


class InvitationRevoked(InvitationGone):
    code = "invitation_revoked"
    message = "This invitation was cancelled by the trip admin."


class InvitationUsedUp(InvitationGone):
    code = "invitation_used_up"
    message = "This invitation link has reached its maximum number of uses."


class InvitationAlreadyAccepted(Conflict):
    code = "invitation_already_accepted"
    message = "This invitation has already been accepted."


class InvitationDeclined(Conflict):
    code = "invitation_declined"
    message = "This invitation was declined. Ask the trip admin for a new invitation if you changed your mind."


class InvitationNotPending(Conflict):
    code = "invitation_not_pending"
    message = "This invitation is no longer pending."


class InvitationEmailMismatch(PermissionDenied):
    code = "invitation_email_mismatch"
    message = "This invitation was sent to a different email address. Sign in with that account to accept it."


class AlreadyMember(Conflict):
    code = "already_member"
    message = "You're already a member of this trip."


class LastAdmin(Conflict):
    code = "last_admin"
    message = "A trip must always have at least one admin. Make someone else an admin first."


class ResendTooSoon(AppError):
    status_code = http_status.HTTP_429_TOO_MANY_REQUESTS
    code = "resend_too_soon"
    message = "This invitation was just sent. Please wait a minute before resending it."


class ResendLimitReached(Conflict):
    code = "resend_limit_reached"
    message = "This invitation has been sent the maximum number of times. Revoke it and invite again if needed."


class TooManyLinks(Conflict):
    code = "too_many_links"
    message = f"A trip can have at most {MAX_PENDING_LINKS} active invitation links. Revoke one first."


# --- Helpers -----------------------------------------------------------------------------


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    visible = local[:1] if len(local) <= 3 else local[:2]
    return f"{visible}{'*' * 3}@{domain}"


def invitation_url(raw_token: str) -> str:
    return f"{get_settings().frontend_url}/invite?{urlencode({'token': raw_token})}"


def normalize_email(raw: str) -> str | None:
    try:
        result = validate_email(raw.strip(), check_deliverability=False)
    except EmailNotValidError:
        return None
    return result.normalized.lower()


def _summary(user: User | None, *, with_email: bool = False) -> UserSummary | None:
    if user is None:
        return None
    return UserSummary(
        id=user.id, full_name=user.full_name, avatar_id=user.avatar_id, email=user.email if with_email else None
    )


def _pages(total: int, page_size: int) -> int:
    return math.ceil(total / page_size) if total else 0


DELIVERY_MESSAGES = {
    DeliveryStatus.SENT.value: "Invitation email sent.",
    DeliveryStatus.NOT_DELIVERED.value: (
        "Invitation created, but email delivery is not configured on this server "
        "(MAIL_BACKEND=file), so the email was saved locally and NOT delivered."
    ),
    DeliveryStatus.FAILED.value: (
        "Invitation created, but the email couldn't be sent right now. Use Resend from the pending invitations to retry."
    ),
}


def expire_invitations(db: Session, trip_id: uuid.UUID | None = None) -> int:
    """Mark overdue pending invitations EXPIRED and tell their senders (doesn't
    commit). Validation never depends on this having run: every consuming query
    also checks ``expires_at``."""
    stmt = (
        update(TripInvitation)
        .where(TripInvitation.status == PENDING, TripInvitation.expires_at <= utcnow())
        .values(status=InvitationStatus.EXPIRED.value)
        .returning(TripInvitation.id)
        .execution_options(synchronize_session=False)
    )
    if trip_id is not None:
        stmt = stmt.where(TripInvitation.trip_id == trip_id)
    expired = list(db.scalars(stmt))
    if expired:
        record_expired(db, expired)
    return len(expired)


def record_expired(db: Session, invitation_ids: list[uuid.UUID]) -> None:
    """History and notices for invitations that were just marked expired."""
    ActivityService(db).create_bulk_activities(
        ActivityDraft(
            action=ActivityAction.INVITATION_EXPIRED, actor_id=None, trip_id=inv.trip_id, entity_type="invitation",
            entity_id=inv.id, invitation_id=inv.id, details={"email": inv.email, "role": inv.role},
            key=f"invitation_expired:{inv.id}",
        )
        for inv in db.scalars(select(TripInvitation).where(TripInvitation.id.in_(invitation_ids)))
    )
    Notifier(db).invitations_expired(invitation_ids)


class MembershipService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.trips = TripRepository(db)
        self.settings = get_settings()

    # --- Access ------------------------------------------------------------------------

    def _load(self, user: User, trip_id: uuid.UUID, *, for_update: bool = False) -> TripRow:
        row = self.trips.get_for_user(trip_id, user.id, for_update=for_update)
        if row is None:
            raise TripNotFound()
        return row

    @staticmethod
    def _require(row: TripRow, *permissions: TripPermission) -> None:
        ensure_trip_permission(row.role, permissions)

    @staticmethod
    def _writable(row: TripRow) -> None:
        if row.trip.status == TripStatus.ARCHIVED.value:
            raise TripArchived("Archived trips are read-only. Restore the trip to manage its members.")

    def _log(
        self,
        trip_id: uuid.UUID,
        actor_id: uuid.UUID | None,
        action: ActivityAction,
        *,
        target_user_id: uuid.UUID | None = None,
        invitation_id: uuid.UUID | None = None,
        **details: Any,
    ) -> None:
        old: dict[str, Any] | None = None
        new: dict[str, Any] | None = None
        if action == ActivityAction.MEMBER_ROLE_CHANGED:
            old, new = {"role": details["from_role"]}, {"role": details["to_role"]}
        elif action in (ActivityAction.MEMBER_REMOVED, ActivityAction.MEMBER_LEFT):
            old, new = {"access": details["role"]}, {"access": "none"}
        elif action in (ActivityAction.INVITATION_ACCEPTED, ActivityAction.MEMBER_JOINED_VIA_LINK):
            old, new = {"access": "none"}, {"access": details["role"]}
        person = self.db.get(User, target_user_id) if target_user_id else None
        ActivityService(self.db).create_activity(
            action,
            actor_id=actor_id,
            trip_id=trip_id,
            target_user_id=target_user_id,
            entity_type="member" if person else "invitation",
            entity_id=target_user_id or invitation_id,
            entity_name=person.full_name if person else None,
            invitation_id=invitation_id,
            old=old,
            new=new,
            details=details,
        )

    def _active_admin_count(self, trip_id: uuid.UUID) -> int:
        return self.db.scalar(
            select(func.count(TripMember.id)).where(
                TripMember.trip_id == trip_id, TripMember.status == ACTIVE, TripMember.role == TripRole.ADMIN.value
            )
        ) or 0

    def _member(self, trip_id: uuid.UUID, member_id: uuid.UUID, *, active_only: bool = True) -> TripMember:
        stmt = (
            select(TripMember)
            .where(TripMember.id == member_id, TripMember.trip_id == trip_id)
            .options(joinedload(TripMember.user, innerjoin=True), joinedload(TripMember.adder))
        )
        if active_only:
            stmt = stmt.where(TripMember.status == ACTIVE)
        member = self.db.scalar(stmt)
        if member is None:
            raise MemberNotFound()
        return member

    def _expire_stale(self, trip_id: uuid.UUID | None = None) -> None:
        if expire_invitations(self.db, trip_id):
            self.db.commit()

    # --- Serialisation -------------------------------------------------------------------

    def _member_read(self, member: TripMember, viewer: User, row: TripRow) -> MemberRead:
        show_email = has_trip_permission(row.role, TripPermission.MANAGE_MEMBERS) or member.user_id == viewer.id
        return MemberRead(
            id=member.id,
            user=_summary(member.user, with_email=show_email),
            role=member.role,
            status=member.status,
            joined_at=member.joined_at,
            added_by=_summary(member.adder),
            removed_at=member.removed_at,
            is_me=member.user_id == viewer.id,
            is_creator=member.user_id == row.trip.created_by,
        )

    def _invitation_read(self, inv: TripInvitation) -> InvitationRead:
        now = utcnow()
        can_resend = (
            inv.invitation_type == EMAIL
            and inv.status == PENDING
            and inv.expires_at > now
            and inv.send_count < self.settings.invitation_max_sends
        )
        return InvitationRead(
            id=inv.id,
            invitation_type=inv.invitation_type,
            email=inv.email,
            role=inv.role,
            status=InvitationStatus.EXPIRED.value if inv.status == PENDING and inv.expires_at <= now else inv.status,
            invited_by=_summary(inv.inviter),
            expires_at=inv.expires_at,
            created_at=inv.created_at,
            accepted_at=inv.accepted_at,
            declined_at=inv.declined_at,
            revoked_at=inv.revoked_at,
            max_uses=inv.max_uses,
            use_count=inv.use_count,
            delivery_status=inv.delivery_status,
            send_count=inv.send_count,
            last_sent_at=inv.last_sent_at,
            can_resend=can_resend,
        )

    def _reload_invitation(self, invitation_id: uuid.UUID) -> TripInvitation:
        self.db.expire_all()
        return self.db.scalar(
            select(TripInvitation)
            .where(TripInvitation.id == invitation_id)
            .options(joinedload(TripInvitation.inviter, innerjoin=True))
        )

    # --- Members ------------------------------------------------------------------------------

    def list_members(
        self, user: User, trip_id: uuid.UUID, *, former: bool = False, page: int = 1, page_size: int = 50
    ) -> MemberListResponse:
        row = self._load(user, trip_id)
        self._require(row, TripPermission.VIEW_MEMBERS)
        if former:  # membership history is admin-only
            self._require(row, TripPermission.MANAGE_MEMBERS)
        statuses = [MembershipStatus.REMOVED.value, MembershipStatus.LEFT.value] if former else [ACTIVE]
        where = and_(TripMember.trip_id == trip_id, TripMember.status.in_(statuses))
        total = self.db.scalar(select(func.count(TripMember.id)).where(where)) or 0
        role_order = case({"admin": 0, "member": 1, "viewer": 2}, value=TripMember.role, else_=3)
        ordering = (TripMember.removed_at.desc(),) if former else (role_order, TripMember.joined_at, TripMember.id)
        members = self.db.scalars(
            select(TripMember)
            .where(where)
            .options(joinedload(TripMember.user, innerjoin=True), joinedload(TripMember.adder))
            .order_by(*ordering)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        counts = RoleCounts()
        for role, count in self.db.execute(
            select(TripMember.role, func.count(TripMember.id))
            .where(TripMember.trip_id == trip_id, TripMember.status == ACTIVE)
            .group_by(TripMember.role)
        ).all():
            setattr(counts, role, count)
        counts.total = counts.admin + counts.member + counts.viewer
        return MemberListResponse(
            items=[self._member_read(m, user, row) for m in members],
            total=total,
            page=page,
            page_size=page_size,
            pages=_pages(total, page_size),
            counts=counts,
        )

    def get_member(self, user: User, trip_id: uuid.UUID, member_id: uuid.UUID) -> MemberRead:
        row = self._load(user, trip_id)
        self._require(row, TripPermission.VIEW_MEMBERS)
        admin = has_trip_permission(row.role, TripPermission.MANAGE_MEMBERS)
        return self._member_read(self._member(trip_id, member_id, active_only=not admin), user, row)

    def change_role(self, user: User, trip_id: uuid.UUID, member_id: uuid.UUID, new_role: str) -> MemberRead:
        row = self._load(user, trip_id, for_update=True)
        self._require(row, TripPermission.MANAGE_MEMBERS)
        self._writable(row)
        member = self._member(trip_id, member_id)
        old_role = member.role
        if new_role == old_role:
            return self._member_read(member, user, row)
        if TripRole.ADMIN.value in (new_role, old_role):
            self._require(row, TripPermission.PROMOTE_ADMINS)
        if old_role == TripRole.ADMIN.value and self._active_admin_count(trip_id) <= 1:
            raise LastAdmin(
                "You're the only admin. Make someone else an admin before changing your role."
                if member.user_id == user.id
                else LastAdmin.message
            )
        member.role = new_role
        self._log(
            trip_id, user.id, ActivityAction.MEMBER_ROLE_CHANGED, target_user_id=member.user_id,
            from_role=old_role, to_role=new_role,
        )
        Notifier(self.db).role_changed(row.trip, user, member, new_role)
        self.db.commit()
        # Re-read with the caller's (possibly just changed) role.
        return self._member_read(self._member(trip_id, member_id), user, self._load(user, trip_id))

    def remove_member(self, user: User, trip_id: uuid.UUID, member_id: uuid.UUID) -> None:
        row = self._load(user, trip_id, for_update=True)
        member = self._member(trip_id, member_id)
        if member.user_id == user.id:
            self._leave(row, member, user)
            return
        self._require(row, TripPermission.MANAGE_MEMBERS)
        self._writable(row)
        if member.role == TripRole.ADMIN.value:
            self._require(row, TripPermission.PROMOTE_ADMINS)
            if self._active_admin_count(trip_id) <= 1:  # pragma: no cover - the caller is an admin too
                raise LastAdmin()
        now = utcnow()
        member.status = MembershipStatus.REMOVED.value
        member.removed_at = now
        member.removed_by = user.id
        self.db.flush()  # from here on they're not told about the trip any more
        self._log(trip_id, user.id, ActivityAction.MEMBER_REMOVED, target_user_id=member.user_id, role=member.role)
        Notifier(self.db).member_gone(row.trip, user, member)
        self.db.commit()

    def leave(self, user: User, trip_id: uuid.UUID) -> None:
        row = self._load(user, trip_id, for_update=True)
        member = self.db.scalar(
            select(TripMember).where(TripMember.trip_id == trip_id, TripMember.user_id == user.id, TripMember.status == ACTIVE)
        )
        if member is None:  # pragma: no cover - _load already proved membership
            raise TripNotFound()
        self._leave(row, member, user)

    def _leave(self, row: TripRow, member: TripMember, user: User) -> None:
        if member.role == TripRole.ADMIN.value and self._active_admin_count(row.trip.id) <= 1:
            raise LastAdmin("You're the only admin. Make someone else an admin before leaving this trip.")
        member.status = MembershipStatus.LEFT.value
        member.removed_at = utcnow()
        member.removed_by = user.id
        self.db.flush()  # from here on they're not told about the trip any more
        self._log(row.trip.id, user.id, ActivityAction.MEMBER_LEFT, target_user_id=user.id, role=member.role)
        Notifier(self.db).member_gone(row.trip, user, member)
        self.db.commit()

    # --- Email invitations --------------------------------------------------------------------

    def _new_invitation(self, **fields: Any) -> tuple[TripInvitation, str]:
        raw = generate_opaque_token()
        invitation = TripInvitation(token_hash=hash_token(raw), status=PENDING, **fields)
        self.db.add(invitation)
        return invitation, raw

    @staticmethod
    def _invitation_email(inv: TripInvitation, raw: str, trip: Trip, inviter: User) -> email_service.OutgoingEmail:
        return email_service.trip_invitation_email(
            to=inv.email,
            inviter_name=inviter.full_name,
            trip_name=trip.name,
            destination=trip.destination,
            role=inv.role,
            url=invitation_url(raw),
            expires_at=inv.expires_at,
        )

    @staticmethod
    def _deliver(mail: email_service.OutgoingEmail) -> str:
        try:
            return email_service.deliver_email(mail)
        except email_service.EmailDeliveryError:
            return DeliveryStatus.FAILED.value

    def _send_invitation_email(self, inv: TripInvitation, raw: str, trip: Trip, inviter: User) -> str:
        return self._record_delivery(inv, self._deliver(self._invitation_email(inv, raw, trip, inviter)))

    @staticmethod
    def _record_delivery(inv: TripInvitation, outcome: str) -> str:
        inv.delivery_status = outcome
        inv.send_count += 1
        inv.last_sent_at = utcnow()
        return outcome

    def create_invitations(self, user: User, trip_id: uuid.UUID, data: InvitationCreate) -> InvitationBatchResponse:
        row = self._load(user, trip_id)
        self._require(row, TripPermission.INVITE_MEMBERS)
        if data.role == TripRole.ADMIN.value:
            self._require(row, TripPermission.PROMOTE_ADMINS)
        self._writable(row)
        enforce(f"invite:user:{user.id}", limit=30, window_seconds=3600)
        self._expire_stale(trip_id)

        results: list[InviteResult | None] = []
        wanted: dict[str, int] = {}  # normalised email -> index in results
        for raw_email in data.emails:
            email = normalize_email(raw_email)
            display = raw_email.strip()[:254]
            if email is None:
                results.append(InviteResult(email=display, outcome="invalid_email", message="This isn't a valid email address."))
            elif email in wanted:
                results.append(InviteResult(email=email, outcome="duplicate", message="Listed more than once."))
            else:
                wanted[email] = len(results)
                results.append(None)

        members = set(
            self.db.scalars(
                select(User.email)
                .join(TripMember, TripMember.user_id == User.id)
                .where(TripMember.trip_id == trip_id, TripMember.status == ACTIVE, User.email.in_(wanted))
            )
        ) if wanted else set()
        pending = {
            inv.email: inv
            for inv in self.db.scalars(
                select(TripInvitation)
                .where(
                    TripInvitation.trip_id == trip_id,
                    TripInvitation.invitation_type == EMAIL,
                    TripInvitation.status == PENDING,
                    TripInvitation.email.in_(wanted),
                )
                .options(joinedload(TripInvitation.inviter, innerjoin=True))
            )
        } if wanted else {}
        existing_users = dict(self.db.execute(select(User.email, User.id).where(User.email.in_(wanted))).all()) if wanted else {}

        expires_at = utcnow() + timedelta(days=self.settings.invitation_email_expire_days)
        created: list[tuple[int, TripInvitation, str]] = []
        for email, index in wanted.items():
            if email in members:
                results[index] = InviteResult(email=email, outcome="already_member", message="Already a member of this trip.")
            elif email in pending:
                results[index] = InviteResult(
                    email=email,
                    outcome="already_invited",
                    message="Already has a pending invitation. Use Resend if they didn't get it.",
                    invitation=self._invitation_read(pending[email]),
                )
            else:
                inv, raw = self._new_invitation(
                    trip_id=trip_id,
                    invitation_type=EMAIL,
                    email=email,
                    invited_user_id=existing_users.get(email),
                    invited_by=user.id,
                    role=data.role,
                    expires_at=expires_at,
                )
                created.append((index, inv, raw))
        try:
            self.db.flush()
            for _, inv, _ in created:
                self._log(trip_id, user.id, ActivityAction.MEMBER_INVITED, invitation_id=inv.id, email=inv.email, role=inv.role)
            if created:
                Notifier(self.db).invitations_sent([inv for _, inv, _ in created], row.trip, user)
            self.db.commit()  # the invitations exist before any email goes out
        except IntegrityError as exc:
            self.db.rollback()
            raise Conflict("Someone else just invited one of these people. Refresh and try again.") from exc

        # The admin waits for the real outcome, so several go out at once. No thread touches the session.
        mails = [self._invitation_email(inv, raw, row.trip, user) for _, inv, raw in created]
        with ThreadPoolExecutor(max_workers=5) as pool:
            outcomes = list(pool.map(self._deliver, mails))
        for (_, inv, _), outcome in zip(created, outcomes, strict=True):
            self._record_delivery(inv, outcome)
        self.db.commit()
        for (index, inv, _), outcome in zip(created, outcomes, strict=True):
            results[index] = InviteResult(
                email=inv.email,
                outcome={"sent": "invited", "not_delivered": "email_not_delivered", "failed": "email_failed"}[outcome],
                message=DELIVERY_MESSAGES[outcome],
                invitation=self._invitation_read(self._reload_invitation(inv.id)),
            )
        final = [r for r in results if r is not None]
        return InvitationBatchResponse(
            results=final,
            invited=sum(1 for r in final if r.outcome == "invited"),
            failed=sum(1 for r in final if r.outcome not in ("invited", "already_invited", "already_member")),
        )

    def list_invitations(
        self, user: User, trip_id: uuid.UUID, invitation_type: str, *, status: str | None = None, page: int = 1, page_size: int = 50
    ) -> InvitationListResponse:
        row = self._load(user, trip_id)
        self._require(row, TripPermission.MANAGE_MEMBERS)
        self._expire_stale(trip_id)
        where = [TripInvitation.trip_id == trip_id, TripInvitation.invitation_type == invitation_type]
        if status:
            where.append(TripInvitation.status == status)
        total = self.db.scalar(select(func.count(TripInvitation.id)).where(*where)) or 0
        pending_first = case((TripInvitation.status == PENDING, 0), else_=1)
        items = self.db.scalars(
            select(TripInvitation)
            .where(*where)
            .options(joinedload(TripInvitation.inviter, innerjoin=True))
            .order_by(pending_first, TripInvitation.created_at.desc(), TripInvitation.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        counts = dict(
            self.db.execute(
                select(TripInvitation.status, func.count(TripInvitation.id))
                .where(TripInvitation.trip_id == trip_id, TripInvitation.invitation_type == invitation_type)
                .group_by(TripInvitation.status)
            ).all()
        )
        return InvitationListResponse(
            items=[self._invitation_read(i) for i in items],
            total=total,
            page=page,
            page_size=page_size,
            pages=_pages(total, page_size),
            counts=counts,
        )

    def _admin_invitation(self, user: User, trip_id: uuid.UUID, invitation_id: uuid.UUID, invitation_type: str) -> tuple[TripRow, TripInvitation]:
        row = self._load(user, trip_id, for_update=True)
        self._require(row, TripPermission.MANAGE_MEMBERS)
        self._writable(row)
        inv = self.db.scalar(
            select(TripInvitation)
            .where(
                TripInvitation.id == invitation_id,
                TripInvitation.trip_id == trip_id,
                TripInvitation.invitation_type == invitation_type,
            )
            .options(joinedload(TripInvitation.inviter, innerjoin=True))
        )
        if inv is None:
            raise AppError("Invitation not found.", code="invitation_not_found", status_code=http_status.HTTP_404_NOT_FOUND)
        if inv.status == PENDING and inv.expires_at <= utcnow():
            inv.status = InvitationStatus.EXPIRED.value
            record_expired(self.db, [inv.id])
            self.db.commit()
        return row, inv

    def resend(self, user: User, trip_id: uuid.UUID, invitation_id: uuid.UUID) -> ResendResponse:
        row, inv = self._admin_invitation(user, trip_id, invitation_id, EMAIL)
        if inv.status != PENDING:
            raise InvitationNotPending(f"Only pending invitations can be resent (this one is {inv.status}).")
        if inv.send_count >= self.settings.invitation_max_sends:
            raise ResendLimitReached()
        cooldown = self.settings.invitation_resend_cooldown_seconds
        if inv.last_sent_at and inv.delivery_status != DeliveryStatus.FAILED.value:
            wait = (inv.last_sent_at + timedelta(seconds=cooldown) - utcnow()).total_seconds()
            if wait > 0:
                raise ResendTooSoon(headers={"Retry-After": str(math.ceil(wait))})
        # The raw token was never stored, so a resend issues a fresh token; the
        # previous link stops working. The expiry date is deliberately unchanged.
        raw = generate_opaque_token()
        inv.token_hash = hash_token(raw)
        self._log(trip_id, user.id, ActivityAction.INVITATION_RESENT, invitation_id=inv.id, email=inv.email)
        self.db.commit()
        inviter = self.db.get(User, inv.invited_by)
        outcome = self._send_invitation_email(inv, raw, row.trip, inviter)
        self.db.commit()
        message = "Invitation email sent again." if outcome == DeliveryStatus.SENT.value else DELIVERY_MESSAGES[outcome]
        return ResendResponse(
            invitation=self._invitation_read(self._reload_invitation(inv.id)), delivery_status=outcome, message=message
        )

    def revoke(self, user: User, trip_id: uuid.UUID, invitation_id: uuid.UUID, invitation_type: str) -> InvitationRead:
        _, inv = self._admin_invitation(user, trip_id, invitation_id, invitation_type)
        now = utcnow()
        changed = self.db.execute(
            update(TripInvitation)
            .where(TripInvitation.id == inv.id, TripInvitation.status == PENDING)
            .values(status=InvitationStatus.REVOKED.value, revoked_at=now, revoked_by=user.id, updated_at=now)
            .execution_options(synchronize_session=False)
        ).rowcount
        if not changed:
            self.db.rollback()
            raise InvitationNotPending(f"Only pending invitations can be revoked (this one is {inv.status}).")
        action = ActivityAction.INVITATION_REVOKED if invitation_type == EMAIL else ActivityAction.LINK_REVOKED
        self._log(trip_id, user.id, action, invitation_id=inv.id, email=inv.email, role=inv.role)
        Notifier(self.db).invitation_revoked(inv)
        self.db.commit()
        return self._invitation_read(self._reload_invitation(inv.id))

    # --- Shareable links -------------------------------------------------------------------------

    def create_link(self, user: User, trip_id: uuid.UUID, data: InvitationLinkCreate) -> InvitationLinkCreated:
        row = self._load(user, trip_id, for_update=True)
        self._require(row, TripPermission.INVITE_MEMBERS)
        self._writable(row)
        enforce(f"invite-link:user:{user.id}", limit=20, window_seconds=3600)
        self._expire_stale(trip_id)
        open_links = self.db.scalar(
            select(func.count(TripInvitation.id)).where(
                TripInvitation.trip_id == trip_id, TripInvitation.invitation_type == LINK, TripInvitation.status == PENDING
            )
        )
        if open_links >= MAX_PENDING_LINKS:
            raise TooManyLinks()
        inv, raw = self._new_invitation(
            trip_id=trip_id,
            invitation_type=LINK,
            invited_by=user.id,
            role=data.role,  # schema only allows member/viewer; the DB also forbids admin links
            expires_at=utcnow() + timedelta(days=data.expires_in_days),
            max_uses=data.max_uses,
        )
        self.db.flush()
        self._log(
            trip_id, user.id, ActivityAction.LINK_CREATED, invitation_id=inv.id, role=inv.role,
            expires_in_days=data.expires_in_days, max_uses=data.max_uses,
        )
        self.db.commit()
        return InvitationLinkCreated(invitation=self._invitation_read(self._reload_invitation(inv.id)), url=invitation_url(raw))

    def regenerate_link(self, user: User, trip_id: uuid.UUID, invitation_id: uuid.UUID) -> InvitationLinkCreated:
        """Issue a new URL for an active link (same role, limits, usage and
        expiry). The previous URL stops working immediately."""
        _, inv = self._admin_invitation(user, trip_id, invitation_id, LINK)
        if inv.status != PENDING:
            raise InvitationNotPending("Only active links can be regenerated. Create a new link instead.")
        raw = generate_opaque_token()
        inv.token_hash = hash_token(raw)
        self._log(trip_id, user.id, ActivityAction.LINK_REGENERATED, invitation_id=inv.id, role=inv.role)
        self.db.commit()
        return InvitationLinkCreated(invitation=self._invitation_read(self._reload_invitation(inv.id)), url=invitation_url(raw))

    # --- Invitee side ------------------------------------------------------------------------------

    def _by_token(self, raw_token: str, *, for_update: bool = False) -> TripInvitation:
        stmt = (
            select(TripInvitation)
            .join(Trip, Trip.id == TripInvitation.trip_id)
            .where(TripInvitation.token_hash == hash_token(raw_token), Trip.deleted_at.is_(None))
        )
        if for_update:
            stmt = stmt.with_for_update(of=TripInvitation)
        inv = self.db.scalar(stmt)
        if inv is None:
            raise InvitationNotFound()
        return inv

    def _effective_status(self, inv: TripInvitation) -> str:
        if inv.status == PENDING and inv.expires_at <= utcnow():
            inv.status = InvitationStatus.EXPIRED.value
            record_expired(self.db, [inv.id])
            self.db.commit()
        if inv.invitation_type == LINK and inv.status == InvitationStatus.ACCEPTED.value:
            return "used_up"
        return inv.status

    def _active_membership(self, trip_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        return self.db.scalar(
            select(TripMember.id).where(TripMember.trip_id == trip_id, TripMember.user_id == user_id, TripMember.status == ACTIVE)
        ) is not None

    def _trip_card(self, trip: Trip) -> InvitationTrip:
        count = self.db.scalar(
            select(func.count(TripMember.id)).where(TripMember.trip_id == trip.id, TripMember.status == ACTIVE)
        ) or 0
        return InvitationTrip(
            name=trip.name, destination=trip.destination, cover_id=trip.cover_id,
            start_date=trip.start_date, end_date=trip.end_date, member_count=count,
        )

    def preview(self, raw_token: str, user: User | None) -> InvitationPreview:
        inv = self._by_token(raw_token)
        status = self._effective_status(inv)
        trip = self.db.get(Trip, inv.trip_id)
        inviter = self.db.get(User, inv.invited_by)
        preview = InvitationPreview(
            invitation_type=inv.invitation_type,
            status=status,
            role=inv.role,
            expires_at=inv.expires_at,
            trip=self._trip_card(trip),
            invited_by=_summary(inviter),
            email_hint=mask_email(inv.email) if inv.email else None,
        )
        if user is not None:
            member = self._active_membership(trip.id, user.id)
            preview.already_member = member
            preview.trip_id = trip.id if member else None
            preview.viewer_email_matches = (user.email == inv.email) if inv.invitation_type == EMAIL else True
        return preview

    @staticmethod
    def _raise_unusable(inv: TripInvitation, status: str, user: User) -> None:
        if status == PENDING:
            return
        if status == InvitationStatus.EXPIRED.value:
            raise InvitationExpired()
        if status == InvitationStatus.REVOKED.value:
            raise InvitationRevoked()
        if status == "used_up":
            raise InvitationUsedUp()
        if status == InvitationStatus.DECLINED.value:
            raise InvitationDeclined()
        if status == InvitationStatus.ACCEPTED.value:
            raise InvitationAlreadyAccepted(
                "You've already accepted this invitation." if inv.accepted_by == user.id else InvitationAlreadyAccepted.message
            )
        raise InvitationNotPending()  # pragma: no cover

    def accept(self, raw_token: str, user: User) -> AcceptResponse:
        return self._accept(self._by_token(raw_token, for_update=True), user)

    def accept_mine(self, user: User, invitation_id: uuid.UUID) -> AcceptResponse:
        return self._accept(self._my_invitation(user, invitation_id), user)

    def _accept(self, inv: TripInvitation, user: User) -> AcceptResponse:
        self._raise_unusable(inv, self._effective_status(inv), user)
        if inv.invitation_type == EMAIL and user.email != inv.email:
            raise InvitationEmailMismatch()
        trip = self.db.get(Trip, inv.trip_id)
        if trip.status == TripStatus.ARCHIVED.value:
            raise TripArchived("This trip is archived and isn't accepting new members right now.")
        existing = self.db.scalar(select(TripMember).where(TripMember.trip_id == trip.id, TripMember.user_id == user.id))
        if existing is not None and existing.status == ACTIVE:
            raise AlreadyMember()

        now = utcnow()
        # 1. Consume the invitation atomically (safe under concurrency).
        consume = update(TripInvitation).where(
            TripInvitation.id == inv.id, TripInvitation.status == PENDING, TripInvitation.expires_at > now
        )
        if inv.invitation_type == EMAIL:
            consume = consume.values(
                status=InvitationStatus.ACCEPTED.value, accepted_at=now, accepted_by=user.id,
                invited_user_id=user.id, updated_at=now,
            )
        else:
            consume = consume.where(
                (TripInvitation.max_uses.is_(None)) | (TripInvitation.use_count < TripInvitation.max_uses)
            ).values(use_count=TripInvitation.use_count + 1, updated_at=now)
        if not self.db.execute(consume.execution_options(synchronize_session=False)).rowcount:
            self.db.rollback()
            self.db.expire_all()
            fresh = self.db.get(TripInvitation, inv.id)
            if fresh.invitation_type == LINK and fresh.status == PENDING and fresh.max_uses is not None and fresh.use_count >= fresh.max_uses:
                raise InvitationUsedUp()
            self._raise_unusable(fresh, self._effective_status(fresh), user)
            raise InvitationNotPending()  # pragma: no cover
        if inv.invitation_type == LINK:
            # The use that reaches the limit closes the link.
            self.db.execute(
                update(TripInvitation)
                .where(
                    TripInvitation.id == inv.id,
                    TripInvitation.max_uses.is_not(None),
                    TripInvitation.use_count >= TripInvitation.max_uses,
                )
                .values(status=InvitationStatus.ACCEPTED.value, accepted_at=now)
                .execution_options(synchronize_session=False)
            )

        # 2. Create or re-activate the membership (one row per trip/user).
        fields = dict(
            role=inv.role, status=ACTIVE, joined_at=now, added_by=inv.invited_by, invitation_id=inv.id,
            removed_at=None, removed_by=None, updated_at=now,
        )
        try:
            if existing is None:
                self.db.add(TripMember(trip_id=trip.id, user_id=user.id, **fields))
                self.db.flush()
            elif not self.db.execute(
                update(TripMember)
                .where(TripMember.id == existing.id, TripMember.status != ACTIVE)
                .values(**fields)
                .execution_options(synchronize_session=False)
            ).rowcount:
                raise AlreadyMember()
        except IntegrityError as exc:  # a concurrent accept by the same user won
            self.db.rollback()
            raise AlreadyMember() from exc
        except AlreadyMember:
            self.db.rollback()
            raise

        action = ActivityAction.INVITATION_ACCEPTED if inv.invitation_type == EMAIL else ActivityAction.MEMBER_JOINED_VIA_LINK
        self._log(trip.id, user.id, action, target_user_id=user.id, invitation_id=inv.id, role=inv.role,
                  rejoined=True if existing is not None else None)
        Notifier(self.db).member_joined(trip, user, inv)
        self.db.commit()
        return AcceptResponse(trip_id=trip.id, role=inv.role, message=f"Welcome aboard! You joined {trip.name}.")

    def decline(self, raw_token: str, user: User | None) -> DeclineResponse:
        return self._decline(self._by_token(raw_token, for_update=True), user)

    def decline_mine(self, user: User, invitation_id: uuid.UUID) -> DeclineResponse:
        return self._decline(self._my_invitation(user, invitation_id), user)

    def _decline(self, inv: TripInvitation, user: User | None) -> DeclineResponse:
        status = self._effective_status(inv)
        if inv.invitation_type == LINK:
            # A shareable link belongs to many people: declining just means not joining.
            return DeclineResponse(message="No problem, you haven't joined this trip.")
        if user is not None and user.email != inv.email:
            raise InvitationEmailMismatch("This invitation was sent to a different email address.")
        if status == InvitationStatus.DECLINED.value:
            return DeclineResponse(message="You've already declined this invitation.")
        if user is not None:
            self._raise_unusable(inv, status, user)
        elif status != PENDING:
            raise InvitationNotPending()
        now = utcnow()
        if not self.db.execute(
            update(TripInvitation)
            .where(TripInvitation.id == inv.id, TripInvitation.status == PENDING)
            .values(status=InvitationStatus.DECLINED.value, declined_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        ).rowcount:
            self.db.rollback()
            raise InvitationNotPending()
        self._log(
            inv.trip_id, user.id if user else None, ActivityAction.INVITATION_DECLINED,
            target_user_id=user.id if user else inv.invited_user_id, invitation_id=inv.id, email=inv.email,
        )
        Notifier(self.db).invitation_declined(inv, user)
        self.db.commit()
        return DeclineResponse(message="Invitation declined. The trip admin will see that you said no.")

    # --- "My invitations" (email invitations addressed to the signed-in user) ------------------------

    def _my_invitation(self, user: User, invitation_id: uuid.UUID) -> TripInvitation:
        inv = self.db.scalar(
            select(TripInvitation)
            .join(Trip, Trip.id == TripInvitation.trip_id)
            .where(
                TripInvitation.id == invitation_id,
                TripInvitation.invitation_type == EMAIL,
                TripInvitation.email == user.email,  # only invitations addressed to this verified account
                Trip.deleted_at.is_(None),
            )
            .with_for_update(of=TripInvitation)
        )
        if inv is None:
            raise AppError("Invitation not found.", code="invitation_not_found", status_code=http_status.HTTP_404_NOT_FOUND)
        return inv

    def my_invitations(self, user: User) -> list[MyInvitationRead]:
        rows = self.db.execute(
            select(TripInvitation, Trip, User)
            .join(Trip, Trip.id == TripInvitation.trip_id)
            .join(User, User.id == TripInvitation.invited_by)
            .where(
                TripInvitation.invitation_type == EMAIL,
                TripInvitation.email == user.email,
                TripInvitation.status == PENDING,
                TripInvitation.expires_at > utcnow(),
                Trip.deleted_at.is_(None),
                Trip.status != TripStatus.ARCHIVED.value,
            )
            .order_by(TripInvitation.created_at.desc())
            .limit(50)
        ).all()
        trip_ids = [trip.id for _, trip, _ in rows]
        counts = dict(
            self.db.execute(
                select(TripMember.trip_id, func.count(TripMember.id))
                .where(TripMember.trip_id.in_(trip_ids), TripMember.status == ACTIVE)
                .group_by(TripMember.trip_id)
            ).all()
        ) if trip_ids else {}
        mine = set(
            self.db.scalars(
                select(TripMember.trip_id).where(
                    TripMember.trip_id.in_(trip_ids), TripMember.user_id == user.id, TripMember.status == ACTIVE
                )
            )
        ) if trip_ids else set()
        return [
            MyInvitationRead(
                id=inv.id,
                role=inv.role,
                expires_at=inv.expires_at,
                created_at=inv.created_at,
                trip=InvitationTrip(
                    name=trip.name, destination=trip.destination, cover_id=trip.cover_id,
                    start_date=trip.start_date, end_date=trip.end_date, member_count=counts.get(trip.id, 0),
                ),
                invited_by=_summary(inviter),
            )
            for inv, trip, inviter in rows
            if trip.id not in mine
        ]

    # --- Activity --------------------------------------------------------------------------------------

    def activity(self, user: User, trip_id: uuid.UUID, *, page: int = 1, page_size: int = 30) -> ActivityListResponse:
        row = self._load(user, trip_id)
        self._require(row, TripPermission.VIEW_ACTIVITY)
        admin = has_trip_permission(row.role, TripPermission.MANAGE_MEMBERS)
        # Phase 8's history (activity_service) has the trip's own changes too.
        where = (TripActivity.trip_id == trip_id, TripActivity.category != ActivityCategory.TRIP.value)
        total = self.db.scalar(select(func.count(TripActivity.id)).where(*where)) or 0
        items = self.db.scalars(
            select(TripActivity)
            .where(*where)
            .options(joinedload(TripActivity.actor), joinedload(TripActivity.target))
            .order_by(TripActivity.created_at.desc(), TripActivity.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()

        def details(entry: TripActivity) -> dict[str, Any]:
            data = dict(entry.details or {})
            if not admin:  # invitees' addresses are personal data: admins only
                data.pop("email", None)
            return data

        return ActivityListResponse(
            items=[
                ActivityRead(
                    id=a.id, action=a.action, actor=_summary(a.actor), target=_summary(a.target),
                    expense_id=a.expense_id, settlement_id=a.settlement_id, details=details(a),
                    created_at=a.created_at,
                )
                for a in items
            ],
            total=total,
            page=page,
            page_size=page_size,
            pages=_pages(total, page_size),
        )
