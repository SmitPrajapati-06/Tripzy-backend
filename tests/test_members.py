"""Phase 3: members, email invitations, shareable links, permissions and safety rules."""

import hashlib
import logging
import threading
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.db.session import engine
from app.db.types import utcnow
from app.models import TripActivity, TripInvitation, TripMember
from app.services import email_service
from app.services.email_service import memory_outbox
from tests.helpers import API, signup, token_from_last_email

TRIP = {
    "name": "Goa Getaway",
    "destination": "Goa, India",
    "cover_id": "cover-beach",
    "start_date": "2030-03-10",
    "end_date": "2030-03-14",
}
INVITE_SUBJECT = "invited you"


# --- Fixtures / helpers ------------------------------------------------------------------------


@pytest.fixture
def owner(client):
    return signup(client, "owner@example.com")


@pytest.fixture
def trip_id(client, owner):
    response = client.post(f"{API}/trips", json=TRIP, headers=owner)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def invite(client, headers, trip_id, *emails, role="member"):
    return client.post(f"{API}/trips/{trip_id}/invitations", json={"emails": list(emails), "role": role}, headers=headers)


def invite_token(client, headers, trip_id, email, role="member") -> str:
    response = invite(client, headers, trip_id, email, role=role)
    assert response.status_code == 200, response.text
    assert response.json()["results"][0]["outcome"] == "invited", response.text
    return token_from_last_email(INVITE_SUBJECT, to=email)


def accept(client, headers, token):
    return client.post(f"{API}/invitations/accept", json={"token": token}, headers=headers)


def join(client, owner, trip_id, email, role="member") -> dict[str, str]:
    """Sign up `email`, invite them by email and accept; return their headers."""
    headers = signup(client, email)
    token = invite_token(client, owner, trip_id, email, role)
    response = accept(client, headers, token)
    assert response.status_code == 200, response.text
    return headers


def members(client, headers, trip_id, **params):
    response = client.get(f"{API}/trips/{trip_id}/members", headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def member_id(client, headers, trip_id, email) -> str:
    owner_view = members(client, headers, trip_id)
    return next(m["id"] for m in owner_view["items"] if m["user"]["email"] == email)


def create_link(client, headers, trip_id, **body):
    return client.post(f"{API}/trips/{trip_id}/invitation-links", json=body, headers=headers)


def link_token(url: str) -> str:
    return url.split("token=", 1)[1]


# --- Membership basics -------------------------------------------------------------------------------


def test_creator_is_active_admin_and_listed(client, owner, trip_id, db):
    data = members(client, owner, trip_id)
    assert data["total"] == 1 and data["counts"] == {"admin": 1, "member": 0, "viewer": 0, "total": 1}
    me = data["items"][0]
    assert me["role"] == "admin" and me["status"] == "active" and me["is_me"] and me["is_creator"]
    assert me["user"]["email"] == "owner@example.com" and me["added_by"] is None and me["joined_at"]
    row = db.scalar(select(TripMember))
    assert row.status == "active" and row.joined_at is not None


def test_members_endpoints_require_authentication(client, trip_id):
    for method, path in [
        ("get", f"/trips/{trip_id}/members"),
        ("post", f"/trips/{trip_id}/invitations"),
        ("post", f"/trips/{trip_id}/invitation-links"),
        ("post", f"/trips/{trip_id}/leave"),
        ("get", f"/trips/{trip_id}/activity"),
        ("get", "/invitations/mine"),
        ("post", "/invitations/accept"),
    ]:
        response = client.request(method.upper(), f"{API}{path}", json={"token": "A" * 43} if method == "post" else None)
        assert response.status_code == 401, (path, response.text)


def test_non_members_get_404_everywhere(client, owner, trip_id):
    stranger = signup(client, "stranger@example.com")
    fake_member = str(uuid.uuid4())
    for method, path, body in [
        ("get", f"/trips/{trip_id}/members", None),
        ("get", f"/trips/{trip_id}/members/{fake_member}", None),
        ("patch", f"/trips/{trip_id}/members/{fake_member}/role", {"role": "admin"}),
        ("delete", f"/trips/{trip_id}/members/{fake_member}", None),
        ("post", f"/trips/{trip_id}/leave", None),
        ("post", f"/trips/{trip_id}/invitations", {"emails": ["x@example.com"]}),
        ("get", f"/trips/{trip_id}/invitations", None),
        ("post", f"/trips/{trip_id}/invitation-links", {}),
        ("get", f"/trips/{trip_id}/invitation-links", None),
        ("get", f"/trips/{trip_id}/activity", None),
    ]:
        kwargs = {"headers": stranger}
        if body is not None:
            kwargs["json"] = body
        response = client.request(method.upper(), f"{API}{path}", **kwargs)
        assert response.status_code == 404, (path, response.text)
        assert response.json()["error"]["code"] == "trip_not_found"


# --- Email invitations ----------------------------------------------------------------------------------


def test_email_invitation_end_to_end(client, owner, trip_id, db):
    bob = signup(client, "bob@example.com")
    response = invite(client, owner, trip_id, "  Bob@Example.com ", role="viewer")
    body = response.json()
    assert response.status_code == 200 and body["invited"] == 1 and body["failed"] == 0
    result = body["results"][0]
    assert result["outcome"] == "invited" and result["email"] == "bob@example.com"
    inv = result["invitation"]
    assert inv["status"] == "pending" and inv["role"] == "viewer" and inv["delivery_status"] == "sent" and inv["send_count"] == 1
    assert "token" not in str(inv).lower()

    mail = memory_outbox[-1]
    assert mail.to == "bob@example.com" and "Goa Getaway" in mail.subject
    for expected in ("Goa Getaway", "Viewer", "Accept invitation", "expires on", "/invite?token=", "tripzy-mark-512.png"):
        assert expected in mail.html, expected
    token = token_from_last_email(INVITE_SUBJECT, to="bob@example.com")

    # Only the hash is stored.
    stored = db.scalar(select(TripInvitation))
    assert stored.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in str([getattr(stored, c.key) for c in TripInvitation.__table__.columns])

    preview = client.post(f"{API}/invitations/preview", json={"token": token}).json()
    assert preview["trip"]["name"] == "Goa Getaway" and preview["role"] == "viewer" and preview["status"] == "pending"
    assert preview["email_hint"] == "b***@example.com" and preview["trip_id"] is None
    assert preview["invited_by"]["full_name"] and preview["invited_by"]["email"] is None

    authed = client.post(f"{API}/invitations/preview", json={"token": token}, headers=bob).json()
    assert authed["viewer_email_matches"] is True and authed["already_member"] is False

    accepted = accept(client, bob, token)
    assert accepted.status_code == 200 and accepted.json()["role"] == "viewer" and accepted.json()["trip_id"] == trip_id
    trip = client.get(f"{API}/trips/{trip_id}", headers=bob).json()
    assert trip["my_role"] == "viewer" and trip["member_count"] == 2
    assert "expense:add" not in trip["permissions"] and "member:invite" not in trip["permissions"]

    listed = members(client, owner, trip_id)
    bob_row = next(m for m in listed["items"] if m["user"]["email"] == "bob@example.com")
    assert bob_row["role"] == "viewer" and bob_row["added_by"]["full_name"]
    assert db.scalar(select(TripInvitation.status)) == "accepted"

    # Replay: the same token can never be used again.
    again = accept(client, bob, token)
    assert again.status_code == 409 and again.json()["error"]["code"] == "invitation_already_accepted"
    assert again.json()["error"]["message"] == "You've already accepted this invitation."
    stranger = signup(client, "stranger@example.com")
    assert accept(client, stranger, token).json()["error"]["code"] in ("invitation_already_accepted", "invitation_email_mismatch")
    actions = set(db.scalars(select(TripActivity.action)))
    assert {"member_invited", "invitation_accepted"} <= actions


def test_invitation_for_another_email_cannot_be_accepted(client, owner, trip_id, db):
    token = invite_token(client, owner, trip_id, "bob@example.com")
    mallory = signup(client, "mallory@example.com")
    response = accept(client, mallory, token)
    assert response.status_code == 403 and response.json()["error"]["code"] == "invitation_email_mismatch"
    preview = client.post(f"{API}/invitations/preview", json={"token": token}, headers=mallory).json()
    assert preview["viewer_email_matches"] is False
    assert db.scalar(select(func.count()).select_from(TripMember)) == 1
    assert db.scalar(select(TripInvitation.status)) == "pending"


def test_new_user_registers_then_accepts(client, owner, trip_id):
    token = invite_token(client, owner, trip_id, "newbie@example.com")
    preview = client.post(f"{API}/invitations/preview", json={"token": token})
    assert preview.status_code == 200  # visible before having an account
    assert accept(client, {}, token).status_code == 401  # must sign in first
    newbie = signup(client, "newbie@example.com")  # Phase 1 registration + verification + login
    mine = client.get(f"{API}/invitations/mine", headers=newbie).json()
    assert len(mine) == 1 and mine[0]["trip"]["name"] == "Goa Getaway"
    assert accept(client, newbie, token).status_code == 200
    assert client.get(f"{API}/invitations/mine", headers=newbie).json() == []


def test_my_invitations_accept_and_decline_by_id(client, owner, trip_id, db):
    second = client.post(f"{API}/trips", json={**TRIP, "name": "Ladakh Ride"}, headers=owner).json()["id"]
    bob = signup(client, "bob@example.com")
    invite(client, owner, trip_id, "bob@example.com")
    invite(client, owner, second, "bob@example.com")
    mine = client.get(f"{API}/invitations/mine", headers=bob).json()
    assert {i["trip"]["name"] for i in mine} == {"Goa Getaway", "Ladakh Ride"}
    goa = next(i for i in mine if i["trip"]["name"] == "Goa Getaway")
    ladakh = next(i for i in mine if i["trip"]["name"] == "Ladakh Ride")

    eve = signup(client, "eve@example.com")  # someone else can't use bob's invitation id
    assert client.post(f"{API}/invitations/mine/{goa['id']}/accept", headers=eve).status_code == 404

    assert client.post(f"{API}/invitations/mine/{goa['id']}/accept", headers=bob).status_code == 200
    assert client.post(f"{API}/invitations/mine/{ladakh['id']}/decline", headers=bob).status_code == 200
    assert client.get(f"{API}/trips/{trip_id}", headers=bob).status_code == 200
    assert client.get(f"{API}/trips/{second}", headers=bob).status_code == 404
    again = client.post(f"{API}/invitations/mine/{ladakh['id']}/accept", headers=bob)
    assert again.status_code == 409 and again.json()["error"]["code"] == "invitation_declined"


def test_decline_blocks_later_acceptance(client, owner, trip_id, db):
    token = invite_token(client, owner, trip_id, "bob@example.com")
    # Possession of the emailed link is enough to decline without an account.
    declined = client.post(f"{API}/invitations/decline", json={"token": token})
    assert declined.status_code == 200
    assert db.scalar(select(TripInvitation.status)) == "declined"
    bob = signup(client, "bob@example.com")
    response = accept(client, bob, token)
    assert response.status_code == 409 and response.json()["error"]["code"] == "invitation_declined"
    assert db.scalar(select(func.count()).select_from(TripMember)) == 1
    # A new invitation can be issued afterwards.
    assert invite(client, owner, trip_id, "bob@example.com").json()["results"][0]["outcome"] == "invited"


def test_signed_in_user_cannot_decline_someone_elses_invitation(client, owner, trip_id, db):
    token = invite_token(client, owner, trip_id, "bob@example.com")
    eve = signup(client, "eve@example.com")
    response = client.post(f"{API}/invitations/decline", json={"token": token}, headers=eve)
    assert response.status_code == 403
    assert db.scalar(select(TripInvitation.status)) == "pending"


@pytest.mark.parametrize(
    ("token", "status", "code"),
    [
        ("A" * 43, 404, "invitation_not_found"),  # well-formed but unknown
        ("not a token!", 422, "validation_error"),
        ("short", 422, "validation_error"),
    ],
)
def test_invalid_tokens_are_rejected(client, owner, trip_id, token, status, code):
    bob = signup(client, "bob@example.com")
    for path in ("preview", "accept", "decline"):
        response = client.post(f"{API}/invitations/{path}", json={"token": token}, headers=bob)
        assert response.status_code == status and response.json()["error"]["code"] == code


def test_modified_token_is_rejected(client, owner, trip_id, db):
    token = invite_token(client, owner, trip_id, "bob@example.com")
    bob = signup(client, "bob@example.com")
    tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
    assert accept(client, bob, tampered).status_code == 404
    assert db.scalar(select(func.count()).select_from(TripMember)) == 1


def test_expired_invitation_is_rejected_and_marked(client, owner, trip_id, db):
    token = invite_token(client, owner, trip_id, "bob@example.com")
    inv = db.scalar(select(TripInvitation))
    inv.expires_at = utcnow() - timedelta(minutes=1)
    db.commit()
    bob = signup(client, "bob@example.com")
    assert client.post(f"{API}/invitations/preview", json={"token": token}).json()["status"] == "expired"
    response = accept(client, bob, token)
    assert response.status_code == 410 and response.json()["error"]["code"] == "invitation_expired"
    db.expire_all()
    assert db.scalar(select(TripInvitation.status)) == "expired"
    assert db.scalar(select(func.count()).select_from(TripMember)) == 1
    # An expired invitation no longer blocks a fresh one.
    assert invite(client, owner, trip_id, "bob@example.com").json()["results"][0]["outcome"] == "invited"


def test_revoked_invitation_is_rejected(client, owner, trip_id):
    token = invite_token(client, owner, trip_id, "bob@example.com")
    inv_id = client.get(f"{API}/trips/{trip_id}/invitations", headers=owner).json()["items"][0]["id"]
    revoked = client.post(f"{API}/trips/{trip_id}/invitations/{inv_id}/revoke", headers=owner)
    assert revoked.status_code == 200 and revoked.json()["status"] == "revoked" and revoked.json()["revoked_at"]
    bob = signup(client, "bob@example.com")
    response = accept(client, bob, token)
    assert response.status_code == 410 and response.json()["error"]["code"] == "invitation_revoked"
    again = client.post(f"{API}/trips/{trip_id}/invitations/{inv_id}/revoke", headers=owner)
    assert again.status_code == 409


def test_batch_invite_reports_each_address(client, owner, trip_id, db):
    join(client, owner, trip_id, "member@example.com")
    invite(client, owner, trip_id, "pending@example.com")
    response = invite(
        client, owner, trip_id,
        "new@example.com", "not-an-email", "member@example.com", "pending@example.com", "NEW@example.com", "owner@example.com",
    )
    assert response.status_code == 200, response.text
    outcomes = [(r["email"], r["outcome"]) for r in response.json()["results"]]
    assert outcomes == [
        ("new@example.com", "invited"),
        ("not-an-email", "invalid_email"),
        ("member@example.com", "already_member"),
        ("pending@example.com", "already_invited"),
        ("new@example.com", "duplicate"),
        ("owner@example.com", "already_member"),
    ]
    assert response.json()["invited"] == 1
    pending = db.scalar(
        select(func.count()).select_from(TripInvitation).where(TripInvitation.email == "pending@example.com")
    )
    assert pending == 1  # no duplicate invitation created


def test_invite_request_validation(client, owner, trip_id):
    assert invite(client, owner, trip_id).status_code == 422  # no emails
    too_many = [f"user{i}@example.com" for i in range(11)]
    assert invite(client, owner, trip_id, *too_many).status_code == 422
    assert invite(client, owner, trip_id, "a@example.com", role="owner").status_code == 422
    response = client.post(
        f"{API}/trips/{trip_id}/invitations", json={"emails": ["a@example.com"], "status": "accepted"}, headers=owner
    )
    assert response.status_code == 422  # unknown fields (e.g. client-provided status) are rejected


def test_archived_trip_cannot_invite(client, owner, trip_id):
    assert client.post(f"{API}/trips/{trip_id}/archive", headers=owner).status_code == 200
    response = invite(client, owner, trip_id, "bob@example.com")
    assert response.status_code == 409 and response.json()["error"]["code"] == "trip_archived"
    assert create_link(client, owner, trip_id).status_code == 409


# --- Email delivery failure, retry and resend -------------------------------------------------------------


def test_email_failure_is_reported_and_retry_works(client, owner, trip_id, db, monkeypatch):
    def broken(_mail):
        raise ConnectionRefusedError("smtp down")

    monkeypatch.setattr(email_service, "_deliver_memory", broken)
    response = invite(client, owner, trip_id, "bob@example.com")
    result = response.json()["results"][0]
    assert result["outcome"] == "email_failed" and "couldn't be sent" in result["message"]
    assert response.json()["failed"] == 1 and response.json()["invited"] == 0
    assert result["invitation"]["status"] == "pending" and result["invitation"]["delivery_status"] == "failed"
    inv_id = result["invitation"]["id"]
    expires_before = db.scalar(select(TripInvitation.expires_at))

    # Retrying the same address doesn't create a duplicate.
    assert invite(client, owner, trip_id, "bob@example.com").json()["results"][0]["outcome"] == "already_invited"

    monkeypatch.undo()
    resent = client.post(f"{API}/trips/{trip_id}/invitations/{inv_id}/resend", headers=owner)
    assert resent.status_code == 200, resent.text
    assert resent.json()["delivery_status"] == "sent" and resent.json()["invitation"]["send_count"] == 2
    db.expire_all()
    assert db.scalar(select(TripInvitation.expires_at)) == expires_before  # expiry unchanged
    assert db.scalar(select(func.count()).select_from(TripInvitation)) == 1
    token = token_from_last_email(INVITE_SUBJECT, to="bob@example.com")
    bob = signup(client, "bob@example.com")
    assert accept(client, bob, token).status_code == 200


def test_resend_rotates_token_and_respects_cooldown_and_limit(client, owner, trip_id, db, monkeypatch):
    old_token = invite_token(client, owner, trip_id, "bob@example.com")
    inv_id = client.get(f"{API}/trips/{trip_id}/invitations", headers=owner).json()["items"][0]["id"]
    too_soon = client.post(f"{API}/trips/{trip_id}/invitations/{inv_id}/resend", headers=owner)
    assert too_soon.status_code == 429 and too_soon.json()["error"]["code"] == "resend_too_soon"
    assert too_soon.headers["Retry-After"]

    monkeypatch.setattr(get_settings(), "invitation_resend_cooldown_seconds", 0)
    assert client.post(f"{API}/trips/{trip_id}/invitations/{inv_id}/resend", headers=owner).status_code == 200
    new_token = token_from_last_email(INVITE_SUBJECT, to="bob@example.com")
    assert new_token != old_token
    bob = signup(client, "bob@example.com")
    assert accept(client, bob, old_token).status_code == 404  # the previous link stopped working

    monkeypatch.setattr(get_settings(), "invitation_max_sends", 2)
    limited = client.post(f"{API}/trips/{trip_id}/invitations/{inv_id}/resend", headers=owner)
    assert limited.status_code == 409 and limited.json()["error"]["code"] == "resend_limit_reached"
    assert accept(client, bob, new_token).status_code == 200
    done = client.post(f"{API}/trips/{trip_id}/invitations/{inv_id}/resend", headers=owner)
    assert done.status_code == 409


def test_file_backend_reports_not_delivered(client, owner, trip_id, monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "mail_backend", "file")
    monkeypatch.setattr(get_settings(), "mail_outbox_dir", str(tmp_path))
    result = invite(client, owner, trip_id, "bob@example.com").json()["results"][0]
    assert result["outcome"] == "email_not_delivered" and "NOT delivered" in result["message"]
    assert result["invitation"]["delivery_status"] == "not_delivered"
    assert len(list(tmp_path.glob("*.eml"))) == 1


def test_invitation_tokens_are_never_logged(client, owner, trip_id, caplog):
    caplog.set_level(logging.DEBUG)
    token = invite_token(client, owner, trip_id, "bob@example.com")
    bob = signup(client, "bob@example.com")
    accept(client, bob, token)
    link = create_link(client, owner, trip_id).json()["url"]
    assert token not in caplog.text and link_token(link) not in caplog.text


# --- Role permissions -------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["member", "viewer"])
def test_non_admins_cannot_manage(client, owner, trip_id, role):
    them = join(client, owner, trip_id, f"{role}@example.com", role=role)
    owner_member = member_id(client, owner, trip_id, "owner@example.com")
    inv_id = str(uuid.uuid4())
    for method, path, body in [
        ("post", f"/trips/{trip_id}/invitations", {"emails": ["x@example.com"]}),
        ("get", f"/trips/{trip_id}/invitations", None),
        ("post", f"/trips/{trip_id}/invitations/{inv_id}/resend", None),
        ("post", f"/trips/{trip_id}/invitations/{inv_id}/revoke", None),
        ("post", f"/trips/{trip_id}/invitation-links", {}),
        ("get", f"/trips/{trip_id}/invitation-links", None),
        ("post", f"/trips/{trip_id}/invitation-links/{inv_id}/revoke", None),
        ("patch", f"/trips/{trip_id}/members/{owner_member}/role", {"role": "viewer"}),
        ("delete", f"/trips/{trip_id}/members/{owner_member}", None),
        ("get", f"/trips/{trip_id}/members?status=former", None),
    ]:
        kwargs = {"headers": them}
        if body is not None:
            kwargs["json"] = body
        response = client.request(method.upper(), f"{API}{path}", **kwargs)
        assert response.status_code == 403, (role, path, response.text)

    # ...but they can view the trip, the member list (without others' emails) and the activity.
    listed = members(client, them, trip_id)
    assert listed["total"] == 2
    others = [m for m in listed["items"] if not m["is_me"]]
    assert all(m["user"]["email"] is None for m in others)
    assert next(m for m in listed["items"] if m["is_me"])["user"]["email"] == f"{role}@example.com"
    activity = client.get(f"{API}/trips/{trip_id}/activity", headers=them).json()
    assert activity["total"] >= 2 and all("email" not in a["details"] for a in activity["items"])
    trip = client.get(f"{API}/trips/{trip_id}", headers=them).json()
    assert ("expense:add" in trip["permissions"]) is (role == "member")


def test_member_promoted_to_admin_gains_permissions(client, owner, trip_id, db):
    """Scenario 3: a member is rejected, then promoted, then succeeds."""
    member = join(client, owner, trip_id, "member@example.com")
    assert invite(client, member, trip_id, "friend@example.com").status_code == 403
    mid = member_id(client, owner, trip_id, "member@example.com")
    response = client.patch(f"{API}/trips/{trip_id}/members/{mid}/role", json={"role": "admin"}, headers=owner)
    assert response.status_code == 200 and response.json()["role"] == "admin"
    assert invite(client, member, trip_id, "friend@example.com").json()["results"][0]["outcome"] == "invited"
    change = db.scalar(select(TripActivity).where(TripActivity.action == "member_role_changed"))
    assert change.details == {"from_role": "member", "to_role": "admin"}


def test_role_changes_between_member_and_viewer(client, owner, trip_id):
    join(client, owner, trip_id, "v@example.com", role="viewer")
    mid = member_id(client, owner, trip_id, "v@example.com")
    path = f"{API}/trips/{trip_id}/members/{mid}/role"
    assert client.patch(path, json={"role": "member"}, headers=owner).json()["role"] == "member"
    assert client.patch(path, json={"role": "viewer"}, headers=owner).json()["role"] == "viewer"
    assert client.patch(path, json={"role": "superadmin"}, headers=owner).status_code == 422
    assert client.patch(f"{API}/trips/{trip_id}/members/{uuid.uuid4()}/role", json={"role": "member"}, headers=owner).status_code == 404


def test_admin_can_invite_admins_by_email_but_links_never_grant_admin(client, owner, trip_id):
    response = invite(client, owner, trip_id, "co@example.com", role="admin")
    assert response.json()["results"][0]["invitation"]["role"] == "admin"
    assert create_link(client, owner, trip_id, role="admin").status_code == 422


# --- Last-admin protection ----------------------------------------------------------------------------------


def test_last_admin_protection(client, owner, trip_id):
    """Scenario 6."""
    me = member_id(client, owner, trip_id, "owner@example.com")
    removed = client.delete(f"{API}/trips/{trip_id}/members/{me}", headers=owner)
    assert removed.status_code == 409 and removed.json()["error"]["code"] == "last_admin"
    downgraded = client.patch(f"{API}/trips/{trip_id}/members/{me}/role", json={"role": "member"}, headers=owner)
    assert downgraded.status_code == 409 and downgraded.json()["error"]["code"] == "last_admin"
    left = client.post(f"{API}/trips/{trip_id}/leave", headers=owner)
    assert left.status_code == 409 and left.json()["error"]["code"] == "last_admin"

    # With a second admin, the first may step down or leave.
    co = join(client, owner, trip_id, "co@example.com", role="admin")
    assert client.patch(f"{API}/trips/{trip_id}/members/{me}/role", json={"role": "member"}, headers=owner).status_code == 200
    # Now `co` is the last admin.
    co_id = member_id(client, co, trip_id, "co@example.com")
    assert client.patch(f"{API}/trips/{trip_id}/members/{co_id}/role", json={"role": "viewer"}, headers=co).status_code == 409
    assert client.post(f"{API}/trips/{trip_id}/leave", headers=co).status_code == 409
    assert client.post(f"{API}/trips/{trip_id}/leave", headers=owner).status_code == 200


# --- Removal, leaving and rejoining ---------------------------------------------------------------------------


def test_remove_member_revokes_access_and_keeps_history(client, owner, trip_id, db):
    bob = join(client, owner, trip_id, "bob@example.com")
    mid = member_id(client, owner, trip_id, "bob@example.com")
    assert client.delete(f"{API}/trips/{trip_id}/members/{mid}", headers=owner).status_code == 204

    assert client.get(f"{API}/trips/{trip_id}", headers=bob).status_code == 404
    assert client.get(f"{API}/trips", headers=bob).json()["total"] == 0
    assert client.get(f"{API}/trips/{trip_id}/members", headers=bob).status_code == 404
    assert client.get(f"{API}/trips/{trip_id}", headers=owner).json()["member_count"] == 1

    row = db.scalar(select(TripMember).where(TripMember.id == uuid.UUID(mid)))
    assert row.status == "removed" and row.removed_at and row.removed_by  # row kept
    former = members(client, owner, trip_id, status="former")
    assert former["total"] == 1 and former["items"][0]["status"] == "removed"
    assert client.delete(f"{API}/trips/{trip_id}/members/{mid}", headers=owner).status_code == 404

    # Re-inviting reuses the same row without violating the unique constraint.
    token = invite_token(client, owner, trip_id, "bob@example.com", role="viewer")
    assert accept(client, bob, token).status_code == 200
    db.expire_all()
    rows = db.scalars(select(TripMember).where(TripMember.trip_id == uuid.UUID(trip_id))).all()
    assert len(rows) == 2
    bob_row = next(r for r in rows if r.id == uuid.UUID(mid))
    assert bob_row.status == "active" and bob_row.role == "viewer" and bob_row.removed_at is None
    assert client.get(f"{API}/trips/{trip_id}", headers=bob).json()["my_role"] == "viewer"


def test_member_can_leave(client, owner, trip_id, db):
    bob = join(client, owner, trip_id, "bob@example.com")
    response = client.post(f"{API}/trips/{trip_id}/leave", headers=bob)
    assert response.status_code == 200
    assert client.get(f"{API}/trips/{trip_id}", headers=bob).status_code == 404
    assert db.scalar(select(TripMember.status).where(TripMember.role == "member")) == "left"
    assert "member_left" in set(db.scalars(select(TripActivity.action)))


def test_admin_cannot_remove_member_of_another_trip(client, owner, trip_id):
    """IDOR: a membership id from trip B can't be used through trip A."""
    other_owner = signup(client, "other@example.com")
    other_trip = client.post(f"{API}/trips", json=TRIP, headers=other_owner).json()["id"]
    victim = member_id(client, other_owner, other_trip, "other@example.com")
    assert client.delete(f"{API}/trips/{trip_id}/members/{victim}", headers=owner).status_code == 404
    assert client.patch(f"{API}/trips/{trip_id}/members/{victim}/role", json={"role": "viewer"}, headers=owner).status_code == 404
    assert client.get(f"{API}/trips/{other_trip}", headers=other_owner).status_code == 200


# --- Shareable links -----------------------------------------------------------------------------------------------


def test_shareable_link_flow(client, owner, trip_id, db):
    """Scenario 2."""
    response = create_link(client, owner, trip_id, max_uses=2, expires_in_days=3)
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["url"].startswith("http://localhost:5173/invite?token=")
    inv = data["invitation"]
    assert inv["role"] == "member" and inv["max_uses"] == 2 and inv["use_count"] == 0 and inv["email"] is None
    token = link_token(data["url"])
    assert db.scalar(select(TripInvitation.token_hash)) == hashlib.sha256(token.encode()).hexdigest()

    listed = client.get(f"{API}/trips/{trip_id}/invitation-links", headers=owner).json()
    assert listed["total"] == 1 and token not in str(listed) and "url" not in listed["items"][0]

    preview = client.post(f"{API}/invitations/preview", json={"token": token}).json()
    assert preview["invitation_type"] == "shareable_link" and preview["email_hint"] is None

    a, b, c = (signup(client, f"{n}@example.com") for n in "abc")
    assert accept(client, a, token).status_code == 200
    duplicate = accept(client, a, token)
    assert duplicate.status_code == 409 and duplicate.json()["error"]["code"] == "already_member"
    assert accept(client, b, token).status_code == 200
    used_up = accept(client, c, token)
    assert used_up.status_code == 410 and used_up.json()["error"]["code"] == "invitation_used_up"

    link = client.get(f"{API}/trips/{trip_id}/invitation-links", headers=owner).json()["items"][0]
    assert link["use_count"] == 2 and link["status"] == "accepted"
    assert members(client, owner, trip_id)["counts"] == {"admin": 1, "member": 2, "viewer": 0, "total": 3}
    assert db.scalar(select(func.count()).select_from(TripActivity).where(TripActivity.action == "member_joined_via_link")) == 2


def test_link_defaults_revoke_and_expiry(client, owner, trip_id, db):
    created = create_link(client, owner, trip_id).json()
    assert created["invitation"]["max_uses"] == 25 and created["invitation"]["role"] == "member"
    days = (created["invitation"]["expires_at"][:10], (utcnow() + timedelta(days=7)).isoformat()[:10])
    assert days[0] == days[1]
    viewer_link = create_link(client, owner, trip_id, role="viewer", max_uses=None).json()
    assert viewer_link["invitation"]["max_uses"] is None

    user = signup(client, "u@example.com")
    link_id = created["invitation"]["id"]
    assert client.post(f"{API}/trips/{trip_id}/invitation-links/{link_id}/revoke", headers=owner).status_code == 200
    revoked = accept(client, user, link_token(created["url"]))
    assert revoked.status_code == 410 and revoked.json()["error"]["code"] == "invitation_revoked"

    inv = db.get(TripInvitation, uuid.UUID(viewer_link["invitation"]["id"]))
    inv.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    expired = accept(client, user, link_token(viewer_link["url"]))
    assert expired.status_code == 410 and expired.json()["error"]["code"] == "invitation_expired"
    assert client.get(f"{API}/trips/{trip_id}", headers=user).status_code == 404
    for bad in ({"expires_in_days": 0}, {"expires_in_days": 31}, {"max_uses": 0}, {"max_uses": 501}):
        assert create_link(client, owner, trip_id, **bad).status_code == 422


def test_regenerate_link_invalidates_old_url(client, owner, trip_id):
    created = create_link(client, owner, trip_id, max_uses=5).json()
    link_id = created["invitation"]["id"]
    regenerated = client.post(f"{API}/trips/{trip_id}/invitation-links/{link_id}/regenerate", headers=owner)
    assert regenerated.status_code == 200 and regenerated.json()["url"] != created["url"]
    assert regenerated.json()["invitation"]["id"] == link_id
    user = signup(client, "u@example.com")
    assert accept(client, user, link_token(created["url"])).status_code == 404
    assert accept(client, user, link_token(regenerated.json()["url"])).status_code == 200


def test_link_race_cannot_exceed_max_uses(client, owner, trip_id, db):
    """Simulates the state a concurrent request would leave behind between our
    checks and the consuming UPDATE: the guarded UPDATE must still refuse."""
    created = create_link(client, owner, trip_id, max_uses=1).json()
    inv = db.get(TripInvitation, uuid.UUID(created["invitation"]["id"]))
    inv.use_count = 1  # another request consumed the last use, status not yet closed
    db.commit()
    user = signup(client, "u@example.com")
    response = accept(client, user, link_token(created["url"]))
    assert response.status_code == 410 and response.json()["error"]["code"] == "invitation_used_up"
    assert client.get(f"{API}/trips/{trip_id}", headers=user).status_code == 404


@pytest.mark.skipif(engine.dialect.name == "sqlite", reason="needs a real multi-connection database (PostgreSQL)")
def test_concurrent_link_acceptance_respects_limit(client, owner, trip_id):
    created = create_link(client, owner, trip_id, max_uses=1).json()
    token = link_token(created["url"])
    # 4 racers: with the owner that is 5 sign-ups, the per-IP registration limit.
    users = [signup(client, f"racer{i}@example.com") for i in range(4)]
    results: list[int] = []
    barrier = threading.Barrier(len(users))

    def go(headers):
        barrier.wait()
        results.append(accept(client, headers, token).status_code)

    threads = [threading.Thread(target=go, args=(h,)) for h in users]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results).count(200) == 1, results
    assert members(client, owner, trip_id)["total"] == 2


@pytest.mark.skipif(engine.dialect.name == "sqlite", reason="needs a real multi-connection database (PostgreSQL)")
def test_concurrent_acceptance_of_one_email_invitation(client, owner, trip_id):
    bob = signup(client, "bob@example.com")
    token = invite_token(client, owner, trip_id, "bob@example.com")
    results: list[int] = []
    barrier = threading.Barrier(4)

    def go():
        barrier.wait()
        results.append(accept(client, bob, token).status_code)

    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(200) == 1, results
    assert members(client, owner, trip_id)["total"] == 2


def test_too_many_active_links(client, owner, trip_id):
    for _ in range(10):
        assert create_link(client, owner, trip_id).status_code == 201
    response = create_link(client, owner, trip_id)
    assert response.status_code == 409 and response.json()["error"]["code"] == "too_many_links"


def test_archived_trip_rejects_acceptance(client, owner, trip_id):
    created = create_link(client, owner, trip_id).json()
    client.post(f"{API}/trips/{trip_id}/archive", headers=owner)
    user = signup(client, "u@example.com")
    response = accept(client, user, link_token(created["url"]))
    assert response.status_code == 409 and response.json()["error"]["code"] == "trip_archived"


def test_deleted_trip_invalidates_invitations(client, owner, trip_id):
    created = create_link(client, owner, trip_id).json()
    assert client.delete(f"{API}/trips/{trip_id}", headers=owner).status_code == 204
    user = signup(client, "u@example.com")
    assert accept(client, user, link_token(created["url"])).status_code == 404
    assert client.post(f"{API}/invitations/preview", json={"token": link_token(created["url"])}).status_code == 404


# --- Activity, listing and housekeeping -----------------------------------------------------------------------------


def test_activity_log_records_events_without_secrets(client, owner, trip_id, db):
    token = invite_token(client, owner, trip_id, "bob@example.com")
    bob = signup(client, "bob@example.com")
    accept(client, bob, token)
    link = create_link(client, owner, trip_id).json()
    client.post(f"{API}/trips/{trip_id}/invitation-links/{link['invitation']['id']}/revoke", headers=owner)
    mid = member_id(client, owner, trip_id, "bob@example.com")
    client.patch(f"{API}/trips/{trip_id}/members/{mid}/role", json={"role": "viewer"}, headers=owner)
    client.delete(f"{API}/trips/{trip_id}/members/{mid}", headers=owner)

    feed = client.get(f"{API}/trips/{trip_id}/activity", headers=owner).json()
    actions = [a["action"] for a in feed["items"]]
    assert actions == [
        "member_removed",
        "member_role_changed",
        "invitation_link_revoked",
        "invitation_link_created",
        "invitation_accepted",
        "member_invited",
    ]
    assert feed["items"][-1]["details"]["email"] == "bob@example.com"  # admins see addresses
    dump = str([(a.details, a.action) for a in db.scalars(select(TripActivity))])
    assert token not in dump and link_token(link["url"]) not in dump


def test_invitation_list_pagination_and_status_filter(client, owner, trip_id):
    invite(client, owner, trip_id, *[f"p{i}@example.com" for i in range(5)])
    first = client.get(f"{API}/trips/{trip_id}/invitations", params={"page_size": 2}, headers=owner).json()
    assert first["total"] == 5 and first["pages"] == 3 and len(first["items"]) == 2
    assert first["counts"] == {"pending": 5}
    inv_id = first["items"][0]["id"]
    client.post(f"{API}/trips/{trip_id}/invitations/{inv_id}/revoke", headers=owner)
    revoked = client.get(f"{API}/trips/{trip_id}/invitations", params={"status": "revoked"}, headers=owner).json()
    assert revoked["total"] == 1 and revoked["items"][0]["id"] == inv_id


def test_member_list_pagination_orders_admins_first(client, owner, trip_id):
    for i in range(3):
        join(client, owner, trip_id, f"m{i}@example.com", role="viewer" if i == 0 else "member")
    page1 = members(client, owner, trip_id, page_size=2)
    assert page1["total"] == 4 and page1["pages"] == 2
    roles = [m["role"] for m in page1["items"] + members(client, owner, trip_id, page=2, page_size=2)["items"]]
    assert roles == ["admin", "member", "member", "viewer"]


def test_get_member_detail(client, owner, trip_id):
    bob = join(client, owner, trip_id, "bob@example.com")
    mid = member_id(client, owner, trip_id, "bob@example.com")
    detail = client.get(f"{API}/trips/{trip_id}/members/{mid}", headers=bob).json()
    assert detail["is_me"] and detail["user"]["email"] == "bob@example.com"


def test_cleanup_script_marks_expired_invitations(client, owner, trip_id, db):
    from app.scripts.cleanup_tokens import main

    invite(client, owner, trip_id, "a@example.com", "b@example.com")
    first = db.scalars(select(TripInvitation)).first()
    first.expires_at = utcnow() - timedelta(days=1)
    db.commit()
    main()
    db.expire_all()
    assert sorted(db.scalars(select(TripInvitation.status))) == ["expired", "pending"]
