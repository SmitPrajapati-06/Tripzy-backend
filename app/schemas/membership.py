"""Schemas for trip members, invitations, shareable links and trip activity."""

import uuid
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

TripRoleValue = Literal["admin", "member", "viewer"]
LinkRoleValue = Literal["member", "viewer"]  # a public link can never grant admin
MembershipStatusValue = Literal["active", "removed", "left"]
InvitationStatusValue = Literal["pending", "accepted", "declined", "revoked", "expired"]
InvitationTypeValue = Literal["email", "shareable_link"]

MAX_EMAILS_PER_REQUEST = 10
TOKEN_PATTERN = r"^[A-Za-z0-9_\-]{20,128}$"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UserSummary(BaseModel):
    """Public profile of another user. Email is only included where the caller
    is allowed to see it (trip admins, or the user themself)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    full_name: str
    avatar_id: str | None
    email: str | None = None


# --- Members -------------------------------------------------------------------------


class MemberRead(BaseModel):
    id: uuid.UUID = Field(description="Membership id (use it in member endpoints)")
    user: UserSummary
    role: TripRoleValue
    status: MembershipStatusValue
    joined_at: datetime
    added_by: UserSummary | None
    removed_at: datetime | None
    is_me: bool
    is_creator: bool


class RoleCounts(BaseModel):
    admin: int = 0
    member: int = 0
    viewer: int = 0
    total: int = 0


class MemberListResponse(BaseModel):
    items: list[MemberRead]
    total: int
    page: int
    page_size: int
    pages: int
    counts: RoleCounts = Field(description="Active members per role")


class MemberRoleUpdate(StrictModel):
    role: TripRoleValue


class LeaveTripResponse(BaseModel):
    message: str


# --- Email invitations -------------------------------------------------------------------


class InvitationCreate(StrictModel):
    emails: list[str] = Field(min_length=1, max_length=MAX_EMAILS_PER_REQUEST)
    role: TripRoleValue = "member"

    @field_validator("emails")
    @classmethod
    def _limit_lengths(cls, value: list[str]) -> list[str]:
        # Each address is validated individually by the service so one typo
        # doesn't reject the whole batch; here we only bound the input size.
        if any(len(item) > 320 for item in value):
            raise ValueError("Email addresses must be at most 320 characters")
        return value


class InvitationRead(BaseModel):
    """An invitation as seen by trip admins. Never contains the token or its hash."""

    id: uuid.UUID
    invitation_type: InvitationTypeValue
    email: str | None
    role: TripRoleValue
    status: InvitationStatusValue
    invited_by: UserSummary
    expires_at: datetime
    created_at: datetime
    accepted_at: datetime | None
    declined_at: datetime | None
    revoked_at: datetime | None
    max_uses: int | None
    use_count: int
    delivery_status: Literal["sent", "not_delivered", "failed"] | None
    send_count: int
    last_sent_at: datetime | None
    can_resend: bool


class InvitationListResponse(BaseModel):
    items: list[InvitationRead]
    total: int
    page: int
    page_size: int
    pages: int
    counts: dict[str, int] = Field(description="Invitations of this type per status")


InviteOutcome = Literal["invited", "email_failed", "email_not_delivered", "already_member", "already_invited", "invalid_email", "duplicate"]


class InviteResult(BaseModel):
    email: str
    outcome: InviteOutcome
    message: str
    invitation: InvitationRead | None = None


class InvitationBatchResponse(BaseModel):
    results: list[InviteResult]
    invited: int = Field(description="Invitations created in this request")
    failed: int = Field(description="Addresses that were not invited, or whose email could not be sent")


class ResendResponse(BaseModel):
    invitation: InvitationRead
    delivery_status: Literal["sent", "not_delivered", "failed"]
    message: str


# --- Shareable links ---------------------------------------------------------------------------


class InvitationLinkCreate(StrictModel):
    role: LinkRoleValue = "member"
    expires_in_days: int = Field(default=7, ge=1, le=30)
    max_uses: int | None = Field(default=25, ge=1, le=500, description="null = unlimited until it expires")


class InvitationLinkCreated(BaseModel):
    """The only response that ever contains the raw link token."""

    invitation: InvitationRead
    url: str


# --- Public / invitee side ---------------------------------------------------------------------


class TokenBody(StrictModel):
    token: str = Field(pattern=TOKEN_PATTERN)


class InvitationTrip(BaseModel):
    name: str
    destination: str
    cover_id: str
    start_date: date
    end_date: date
    member_count: int


class InvitationPreview(BaseModel):
    invitation_type: InvitationTypeValue
    status: InvitationStatusValue | Literal["used_up"]
    role: TripRoleValue
    expires_at: datetime
    trip: InvitationTrip
    invited_by: UserSummary
    email_hint: str | None = Field(description="Masked invited address (email invitations only)")
    # Only present when the request is authenticated.
    viewer_email_matches: bool | None = None
    already_member: bool | None = None
    trip_id: uuid.UUID | None = Field(default=None, description="Only revealed to current members")


class AcceptResponse(BaseModel):
    trip_id: uuid.UUID
    role: TripRoleValue
    message: str


class DeclineResponse(BaseModel):
    message: str


class MyInvitationRead(BaseModel):
    id: uuid.UUID
    role: TripRoleValue
    expires_at: datetime
    created_at: datetime
    trip: InvitationTrip
    invited_by: UserSummary


# --- Activity ------------------------------------------------------------------------------------


class ActivityRead(BaseModel):
    id: uuid.UUID
    action: str
    actor: UserSummary | None
    target: UserSummary | None
    expense_id: uuid.UUID | None = None  # set on expense_* events (Phase 4)
    settlement_id: uuid.UUID | None = None  # set on settlement_* events (Phase 6)
    details: dict[str, Any]
    created_at: datetime


class ActivityListResponse(BaseModel):
    items: list[ActivityRead]
    total: int
    page: int
    page_size: int
    pages: int
