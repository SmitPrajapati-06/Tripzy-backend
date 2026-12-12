"""Phase 3: trip members, invitations, shareable links and activity."""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import CurrentUser, DbSession, OptionalUser
from app.core.rate_limit import RateLimit
from app.models import InvitationType
from app.schemas.membership import (
    AcceptResponse,
    ActivityListResponse,
    DeclineResponse,
    InvitationBatchResponse,
    InvitationCreate,
    InvitationLinkCreate,
    InvitationLinkCreated,
    InvitationListResponse,
    InvitationPreview,
    InvitationRead,
    InvitationStatusValue,
    LeaveTripResponse,
    MemberListResponse,
    MemberRead,
    MemberRoleUpdate,
    MyInvitationRead,
    ResendResponse,
    TokenBody,
)
from app.services.membership_service import MembershipService

COMMON = {
    401: {"description": "Not authenticated"},
    403: {"description": "Your trip role does not allow this"},
    404: {"description": "Trip (or member/invitation) not found, or you are not a member"},
}

router = APIRouter(prefix="/trips/{trip_id}", tags=["Members & invitations"], responses=COMMON)
public_router = APIRouter(prefix="/invitations", tags=["Members & invitations"])

PageQ = Annotated[int, Query(ge=1, le=10_000)]
PageSizeQ = Annotated[int, Query(ge=1, le=100)]


# --- Members ----------------------------------------------------------------------------


@router.get("/members", response_model=MemberListResponse)
def list_members(
    trip_id: uuid.UUID,
    user: CurrentUser,
    db: DbSession,
    status_filter: Annotated[
        Literal["active", "former"], Query(alias="status", description="`former` (removed/left) is admin-only")
    ] = "active",
    page: PageQ = 1,
    page_size: PageSizeQ = 50,
) -> MemberListResponse:
    """Members of the trip (admins first). Any member can list; email addresses
    are only included for admins (and for your own row)."""
    return MembershipService(db).list_members(user, trip_id, former=status_filter == "former", page=page, page_size=page_size)


@router.get("/members/{member_id}", response_model=MemberRead)
def get_member(trip_id: uuid.UUID, member_id: uuid.UUID, user: CurrentUser, db: DbSession) -> MemberRead:
    return MembershipService(db).get_member(user, trip_id, member_id)


@router.patch("/members/{member_id}/role", response_model=MemberRead, responses={409: {"description": "Last admin / archived trip"}})
def change_member_role(
    trip_id: uuid.UUID, member_id: uuid.UUID, body: MemberRoleUpdate, user: CurrentUser, db: DbSession
) -> MemberRead:
    """Admins only. The last remaining admin cannot be downgraded."""
    return MembershipService(db).change_role(user, trip_id, member_id, body.role)


@router.delete("/members/{member_id}", status_code=status.HTTP_204_NO_CONTENT, responses={409: {"description": "Last admin"}})
def remove_member(trip_id: uuid.UUID, member_id: uuid.UUID, user: CurrentUser, db: DbSession) -> Response:
    """Admins remove other members; anyone may remove themself (same as leaving).
    The membership row is kept with status `removed` for history."""
    MembershipService(db).remove_member(user, trip_id, member_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/leave", response_model=LeaveTripResponse, responses={409: {"description": "You are the last admin"}})
def leave_trip(trip_id: uuid.UUID, user: CurrentUser, db: DbSession) -> LeaveTripResponse:
    MembershipService(db).leave(user, trip_id)
    return LeaveTripResponse(message="You left the trip.")


@router.get("/activity", response_model=ActivityListResponse)
def trip_activity(
    trip_id: uuid.UUID, user: CurrentUser, db: DbSession, page: PageQ = 1, page_size: PageSizeQ = 30
) -> ActivityListResponse:
    """Membership history (newest first). Any member can read it; invitee email
    addresses are only shown to admins."""
    return MembershipService(db).activity(user, trip_id, page=page, page_size=page_size)


# --- Email invitations (admins) ----------------------------------------------------------------


@router.post("/invitations", response_model=InvitationBatchResponse, responses={429: {"description": "Rate limited"}})
def create_invitations(trip_id: uuid.UUID, body: InvitationCreate, user: CurrentUser, db: DbSession) -> InvitationBatchResponse:
    """Invite up to 10 addresses at once. Each address gets its own outcome
    (`invited`, `email_failed`, `email_not_delivered`, `already_member`,
    `already_invited`, `invalid_email`, `duplicate`); the request succeeds even
    when some addresses fail. Inviting someone as admin requires being an admin."""
    return MembershipService(db).create_invitations(user, trip_id, body)


@router.get("/invitations", response_model=InvitationListResponse)
def list_invitations(
    trip_id: uuid.UUID,
    user: CurrentUser,
    db: DbSession,
    status_filter: Annotated[InvitationStatusValue | None, Query(alias="status")] = None,
    page: PageQ = 1,
    page_size: PageSizeQ = 50,
) -> InvitationListResponse:
    return MembershipService(db).list_invitations(
        user, trip_id, InvitationType.EMAIL.value, status=status_filter, page=page, page_size=page_size
    )


@router.post("/invitations/{invitation_id}/resend", response_model=ResendResponse, responses={409: {}, 429: {}})
def resend_invitation(trip_id: uuid.UUID, invitation_id: uuid.UUID, user: CurrentUser, db: DbSession) -> ResendResponse:
    """Send a pending invitation again with a fresh link (the old link stops
    working). The expiry date does not change. Limited by a cooldown and a
    maximum number of sends."""
    return MembershipService(db).resend(user, trip_id, invitation_id)


@router.post("/invitations/{invitation_id}/revoke", response_model=InvitationRead, responses={409: {}})
def revoke_invitation(trip_id: uuid.UUID, invitation_id: uuid.UUID, user: CurrentUser, db: DbSession) -> InvitationRead:
    return MembershipService(db).revoke(user, trip_id, invitation_id, InvitationType.EMAIL.value)


# --- Shareable links (admins) ------------------------------------------------------------------------


@router.post("/invitation-links", response_model=InvitationLinkCreated, status_code=status.HTTP_201_CREATED)
def create_invitation_link(
    trip_id: uuid.UUID, body: InvitationLinkCreate, user: CurrentUser, db: DbSession
) -> InvitationLinkCreated:
    """Create a shareable link (member or viewer role, never admin). The URL is
    returned **only** in this response; the server keeps just a hash."""
    return MembershipService(db).create_link(user, trip_id, body)


@router.get("/invitation-links", response_model=InvitationListResponse)
def list_invitation_links(
    trip_id: uuid.UUID,
    user: CurrentUser,
    db: DbSession,
    status_filter: Annotated[InvitationStatusValue | None, Query(alias="status")] = None,
    page: PageQ = 1,
    page_size: PageSizeQ = 50,
) -> InvitationListResponse:
    return MembershipService(db).list_invitations(
        user, trip_id, InvitationType.SHAREABLE_LINK.value, status=status_filter, page=page, page_size=page_size
    )


@router.post("/invitation-links/{invitation_id}/regenerate", response_model=InvitationLinkCreated)
def regenerate_invitation_link(
    trip_id: uuid.UUID, invitation_id: uuid.UUID, user: CurrentUser, db: DbSession
) -> InvitationLinkCreated:
    """New URL for an active link (same settings and usage); the old URL stops working."""
    return MembershipService(db).regenerate_link(user, trip_id, invitation_id)


@router.post("/invitation-links/{invitation_id}/revoke", response_model=InvitationRead)
def revoke_invitation_link(trip_id: uuid.UUID, invitation_id: uuid.UUID, user: CurrentUser, db: DbSession) -> InvitationRead:
    return MembershipService(db).revoke(user, trip_id, invitation_id, InvitationType.SHAREABLE_LINK.value)


# --- Invitee side ------------------------------------------------------------------------------------
# Tokens travel in the POST body (never in the URL path), so they can't end up
# in access logs, browser history of API calls or Referer headers.


@public_router.post(
    "/preview",
    response_model=InvitationPreview,
    dependencies=[Depends(RateLimit("invite-preview", limit=60, window_seconds=900))],
    responses={404: {"description": "Invalid token"}, 429: {"description": "Rate limited"}},
)
def preview_invitation(body: TokenBody, user: OptionalUser, db: DbSession) -> InvitationPreview:
    """What the invitation is for. Works signed out; signed-in callers also learn
    whether the invitation matches their account and if they're already a member."""
    return MembershipService(db).preview(body.token, user)


@public_router.post(
    "/accept",
    response_model=AcceptResponse,
    dependencies=[Depends(RateLimit("invite-accept", limit=30, window_seconds=900))],
    responses={401: {}, 403: {"description": "Invitation is for another email"}, 404: {}, 409: {}, 410: {"description": "Expired, revoked or used up"}},
)
def accept_invitation(body: TokenBody, user: CurrentUser, db: DbSession) -> AcceptResponse:
    return MembershipService(db).accept(body.token, user)


@public_router.post(
    "/decline",
    response_model=DeclineResponse,
    dependencies=[Depends(RateLimit("invite-decline", limit=30, window_seconds=900))],
    responses={403: {}, 404: {}, 409: {}},
)
def decline_invitation(body: TokenBody, user: OptionalUser, db: DbSession) -> DeclineResponse:
    """Decline an email invitation (possession of the emailed link is enough;
    if signed in, the account must match). For shareable links nothing changes."""
    return MembershipService(db).decline(body.token, user)


@public_router.get("/mine", response_model=list[MyInvitationRead])
def my_invitations(user: CurrentUser, db: DbSession) -> list[MyInvitationRead]:
    """Pending email invitations addressed to your verified email address."""
    return MembershipService(db).my_invitations(user)


@public_router.post("/mine/{invitation_id}/accept", dependencies=[Depends(RateLimit("invite-accept", limit=30, window_seconds=900))], response_model=AcceptResponse, responses={404: {}, 409: {}, 410: {}})
def accept_my_invitation(invitation_id: uuid.UUID, user: CurrentUser, db: DbSession) -> AcceptResponse:
    return MembershipService(db).accept_mine(user, invitation_id)


@public_router.post("/mine/{invitation_id}/decline", dependencies=[Depends(RateLimit("invite-decline", limit=30, window_seconds=900))], response_model=DeclineResponse, responses={404: {}, 409: {}})
def decline_my_invitation(invitation_id: uuid.UUID, user: CurrentUser, db: DbSession) -> DeclineResponse:
    return MembershipService(db).decline_mine(user, invitation_id)
