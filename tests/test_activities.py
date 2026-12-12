"""Phase 8: activity history — creation, before/after values, security, reading, live events."""

import json
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, func, inspect, select, text
from sqlalchemy.exc import DBAPIError

from app.db.session import SessionLocal, engine
from app.models import ActivityAction, Trip, TripActivity, TripInvitation, User
from app.models.activity import ActivityIsImmutable
from app.services.activity_service import ActivityDraft, ActivityService, changed_values
from app.services.expense_service import Notifier
from app.services.membership_service import expire_invitations
from tests.helpers import API, CLIENT_HEADERS, PASSWORD, register, token_from_last_email
from tests.test_expenses import add_to_trip, body, created, error, person
from tests.test_expenses import url as expense_url
from tests.test_realtime import Socket, connect, names  # noqa: F401 - fixture
from tests.test_security_and_permissions import BACKEND_DIR
from tests.test_settlements_api import act, settle, settled

TODAY = date.today()
TRIP = {
    "name": "Goa Getaway",
    "destination": "Goa, India",
    "cover_id": "cover-beach",
    "start_date": (TODAY - timedelta(days=1)).isoformat(),
    "end_date": (TODAY + timedelta(days=5)).isoformat(),
}


# --- Helpers ---------------------------------------------------------------------------------


@pytest.fixture
def party(client):
    """An admin (Asha), a member (Bina), a viewer (Chirag) and someone else (Eve)."""
    asha = person(client, "asha@example.com", "Asha Admin")
    bina = person(client, "bina@example.com", "Bina Member")
    chirag = person(client, "chirag@example.com", "Chirag Viewer")
    eve = person(client, "eve@example.com", "Eve Stranger")
    trip_id = client.post(f"{API}/trips", json=TRIP, headers=asha.headers).json()["id"]
    add_to_trip(client, asha, trip_id, bina, "bina@example.com")
    add_to_trip(client, asha, trip_id, chirag, "chirag@example.com", role="viewer")
    return {"trip_id": trip_id, "a": asha, "b": bina, "c": chirag, "e": eve}


@pytest.fixture
def solo(client):
    asha = person(client, "asha@example.com", "Asha Admin")
    trip = client.post(f"{API}/trips", json=TRIP, headers=asha.headers).json()
    return {"trip_id": trip["id"], "a": asha}


def history(client, who, trip_id, **params):
    return client.get(f"{API}/trips/{trip_id}/activities", params=params, headers=who.headers)


def items(client, who, trip_id, **params) -> list[dict]:
    response = history(client, who, trip_id, **{"limit": 100, **params})
    assert response.status_code == 200, response.text
    return response.json()["items"]


def actions(entries: list[dict]) -> list[str]:
    return [e["action"] for e in entries]


def latest(client, who, trip_id, action: str) -> dict:
    return next(e for e in items(client, who, trip_id) if e["action"] == action)


def diff(entry: dict) -> dict:
    return {c["field"]: (c["old"], c["new"]) for c in entry["changes"]}


def mine(client, who, **params) -> list[dict]:
    response = client.get(f"{API}/users/me/activities", params={"limit": 100, **params}, headers=who.headers)
    assert response.status_code == 200, response.text
    return response.json()["items"]


def detail(client, who, activity_id):
    return client.get(f"{API}/activities/{activity_id}", headers=who.headers)


def total(db) -> int:
    db.expire_all()
    return db.scalar(select(func.count(TripActivity.id)))


def member_id(client, who, trip_id, person_) -> str:
    members = client.get(f"{API}/trips/{trip_id}/members", headers=who.headers).json()["items"]
    return next(m["id"] for m in members if m["user"]["id"] == person_.id)


def patch_trip(client, who, trip_id, **changes):
    return client.patch(f"{API}/trips/{trip_id}", json=changes, headers=who.headers)


def seed(trip_id: str, actor_id: str, count: int, at: datetime | None = None) -> None:
    """Many entries, through the real service."""
    with SessionLocal() as db:
        service = ActivityService(db)
        entries = service.create_bulk_activities(
            ActivityDraft(
                action=ActivityAction.EXPENSE_CREATED, actor_id=uuid.UUID(actor_id), trip_id=uuid.UUID(trip_id),
                entity_name=f"Seed {n}", details={"title": f"Seed {n}", "amount_minor": 100, "currency": "INR"},
            )
            for n in range(count)
        )
        if at:
            for entry in entries:
                entry.created_at = at
        db.commit()


# --- A. Creation ---------------------------------------------------------------------------------


def test_trip_lifecycle_is_recorded(client, solo):
    a, trip_id = solo["a"], solo["trip_id"]
    base = f"{API}/trips/{trip_id}"
    assert patch_trip(client, a, trip_id, name="Goa Again").status_code == 200
    for method, path, payload in (
        ("patch", "/status", {"status": "completed"}),
        ("patch", "/status", {"status": "active"}),
        ("post", "/archive", None),
        ("post", "/restore", None),
    ):
        assert getattr(client, method)(base + path, json=payload, headers=a.headers).status_code == 200
    assert actions(items(client, a, trip_id)) == [
        "trip_restored", "trip_archived", "trip_reopened", "trip_completed", "trip_updated", "trip_created",
    ]
    entry = latest(client, a, trip_id, "trip_created")
    assert entry["category"] == "trip"
    assert entry["actor"] == {"id": a.id, "full_name": "Asha Admin", "avatar_id": None}
    assert entry["description"] == "created the trip “Goa Getaway”"
    assert entry["entity"] == {"type": "trip", "id": trip_id, "name": "Goa Getaway", "url": f"/trips/{trip_id}", "deleted": False}
    assert diff(entry)["name"] == (None, "Goa Getaway")
    assert "description" not in diff(entry)  # it was empty
    assert diff(latest(client, a, trip_id, "trip_archived")) == {"status": ("active", "archived")}
    assert abs(datetime.now(UTC) - datetime.fromisoformat(entry["created_at"])) < timedelta(minutes=5)


def test_members_are_recorded(client, party):
    a, b, c, trip_id = party["a"], party["b"], party["c"], party["trip_id"]
    row = member_id(client, a, trip_id, b)
    client.patch(f"{API}/trips/{trip_id}/members/{row}/role", json={"role": "viewer"}, headers=a.headers)
    client.post(f"{API}/trips/{trip_id}/leave", headers=c.headers)
    client.delete(f"{API}/trips/{trip_id}/members/{row}", headers=a.headers)
    entries = items(client, a, trip_id, category="member")
    assert actions(entries) == [
        "member_removed", "member_left", "member_role_changed",
        "invitation_accepted", "member_invited", "invitation_accepted", "member_invited",
    ]
    assert entries[0]["description"] == "removed Bina Member from the trip"
    assert diff(entries[0]) == {"access": ("viewer", "none")}
    assert entries[1]["actor"]["id"] == c.id
    assert diff(entries[2]) == {"role": ("member", "viewer")}
    assert entries[2]["target"]["full_name"] == "Bina Member"
    assert diff(entries[3]) == {"access": ("none", "viewer")}
    assert all(e["entity"]["url"] == f"/trips/{trip_id}/members" for e in entries)


def test_links_declines_and_expiry_are_recorded(client, party, db):
    a, e, trip_id = party["a"], party["e"], party["trip_id"]
    link = client.post(f"{API}/trips/{trip_id}/invitation-links", json={"role": "member", "expires_in_days": 7}, headers=a.headers)
    assert link.status_code in (200, 201), link.text
    token = link.json()["url"].rsplit("=", 1)[-1]
    assert client.post(f"{API}/invitations/accept", json={"token": token}, headers=e.headers).status_code == 200
    client.post(f"{API}/trips/{trip_id}/invitations", json={"emails": ["no@example.com", "late@example.com"], "role": "member"}, headers=a.headers)
    no = token_from_last_email("invited you", to="no@example.com")
    assert client.post(f"{API}/invitations/decline", json={"token": no}).status_code == 200
    with SessionLocal() as s:
        s.query(TripInvitation).filter(TripInvitation.email == "late@example.com").update(
            {"expires_at": datetime.now(UTC) - timedelta(days=1), "created_at": datetime.now(UTC) - timedelta(days=9)}
        )
        s.commit()
        assert expire_invitations(s) == 1
        assert expire_invitations(s) == 0
        s.commit()
    entries = items(client, a, trip_id)
    assert actions(entries)[:6] == [
        "invitation_expired", "invitation_declined", "member_invited", "member_invited", "member_joined_via_link", "invitation_link_created",
    ]
    assert entries[0]["actor"] is None and entries[1]["actor"] is None
    assert token not in json.dumps(entries) and no not in json.dumps(entries)


def test_expenses_are_recorded(client, party):
    a, b, trip_id = party["a"], party["b"], party["trip_id"]
    expense = created(client, a, trip_id, body(a, [a, b], title="Dinner", amount=60_000))
    entry = latest(client, a, trip_id, "expense_created")
    assert entry["description"] == "added “Dinner” (₹600.00)"
    values = {k: new for k, (old, new) in diff(entry).items()}
    assert values["amount_minor"] == 60_000 and values["split_type"] == "equal"
    assert [(s["name"], s["amount_minor"]) for s in values["shares"]] == [("Asha Admin", 30_000), ("Bina Member", 30_000)]
    assert entry["entity"]["url"] == f"/trips/{trip_id}/expenses/{expense['id']}"
    assert client.delete(expense_url(trip_id, f"/{expense['id']}"), headers=a.headers).status_code == 204
    entries = items(client, a, trip_id, category="expense")
    assert actions(entries) == ["expense_deleted", "expense_created"]
    # What it was stays readable after it's gone, and nothing links to a dead page.
    assert diff(entries[0])["amount_minor"] == (60_000, None)
    assert all(e["entity"] == {"type": "expense", "id": expense["id"], "name": "Dinner", "url": None, "deleted": True} for e in entries)


def test_settlements_are_recorded(client, party):
    a, b, trip_id = party["a"], party["b"], party["trip_id"]
    created(client, a, trip_id, body(a, [a, b], amount=100_000))
    client.get(f"{API}/trips/{trip_id}/settlement-recommendations", headers=b.headers)
    assert items(client, a, trip_id, category="settlement") == []  # a suggestion is not a payment
    first = settled(client, b, trip_id, b, a, 10_000, note="cash at the beach", reference="UPI-REF-12345")
    assert act(client, a, trip_id, first["id"], "confirm").status_code == 200
    assert act(client, a, trip_id, first["id"], "cancel", {"reason": "Wrong person paid"}).status_code == 200
    second = settled(client, b, trip_id, b, a, 20_000)
    assert act(client, a, trip_id, second["id"], "reject", {"reason": "Never arrived"}).status_code == 200
    third = settled(client, b, trip_id, b, a, 30_000)
    assert act(client, b, trip_id, third["id"], "cancel").status_code == 200
    settled(client, a, trip_id, b, a, 5_000)
    entries = items(client, a, trip_id, category="settlement", sort="oldest")
    assert actions(entries) == [
        "settlement_reported", "settlement_confirmed", "settlement_reversed", "settlement_reported", "settlement_rejected",
        "settlement_reported", "settlement_cancelled", "settlement_recorded",
    ]
    assert diff(entries[0]) == {"status": (None, "pending"), "amount_minor": (None, 10_000), "payment_method": (None, "upi")}
    assert diff(entries[1]) == {"status": ("pending", "confirmed")}
    assert diff(entries[2]) == {"status": ("confirmed", "reversed")} and entries[2]["reason"] == "Wrong person paid"
    assert entries[0]["description"] == "reported paying Asha Admin ₹100.00"
    assert diff(entries[7])["status"] == (None, "confirmed")
    assert "UPI-REF" not in json.dumps(entries)


def test_account_events_are_recorded_for_the_owner_only(client, party, db):
    a, b = party["a"], party["b"]
    client.patch(f"{API}/users/me", json={"full_name": "Asha Sharma", "avatar_id": None}, headers=a.headers)
    response = client.post(
        f"{API}/users/me/change-password",
        json={"current_password": PASSWORD, "new_password": "N3w$ecret!pass", "confirm_password": "N3w$ecret!pass"},
        headers={**a.headers, **CLIENT_HEADERS},
    )
    assert response.status_code == 200, response.text
    a.headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    entries = mine(client, a, category="account")
    assert actions(entries) == ["account_password_changed", "account_profile_updated", "account_email_verified", "account_created"]
    assert diff(entries[1]) == {"full_name": ("Asha Admin", "Asha Sharma")}
    assert entries[0]["changes"] == [] and entries[0]["trip"] is None
    for entry in entries:
        assert detail(client, a, entry["id"]).status_code == 200
        assert error(detail(client, b, entry["id"])) == (404, "activity_not_found")
    assert not {e["id"] for e in entries} & {e["id"] for e in mine(client, b)}
    assert not any(e["category"] == "account" for e in items(client, a, party["trip_id"]))
    # The past keeps the name people had then.
    assert latest(client, b, party["trip_id"], "trip_created")["actor"]["full_name"] == "Asha Admin"


def test_password_reset_and_stolen_sessions_are_recorded(client, solo, db):
    a = solo["a"]
    old = client.cookies.get("tripzy_refresh") or next(iter(client.cookies.values()))
    name = next(c.name for c in client.cookies.jar)
    path = next(c.path for c in client.cookies.jar)
    assert client.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS).status_code == 200
    from app.models import RefreshToken

    with SessionLocal() as s:
        s.query(RefreshToken).filter(RefreshToken.rotated_at.is_not(None)).update({"rotated_at": datetime.now(UTC) - timedelta(hours=1)})
        s.commit()
    for _ in range(2):
        client.cookies.clear()
        client.cookies.set(name, old, path=path)
        assert client.post(f"{API}/auth/refresh", headers=CLIENT_HEADERS).status_code == 401
    client.post(f"{API}/auth/forgot-password", json={"email": "asha@example.com"})
    token = token_from_last_email("reset", to="asha@example.com")
    new = "N3w$ecret!pass"
    reset = client.post(f"{API}/auth/reset-password", json={"token": token, "new_password": new, "confirm_password": new})
    assert reset.status_code == 200, reset.text
    rows = db.execute(
        select(TripActivity.action, TripActivity.actor_id).where(TripActivity.target_user_id == uuid.UUID(a.id)).order_by(TripActivity.created_at)
    ).all()
    assert [r.action for r in rows] == ["account_created", "account_email_verified", "account_session_revoked", "account_password_reset"]
    assert rows[2].actor_id is None


def test_failed_operations_record_nothing(client, party, db):
    a, b, c, e, trip_id = party["a"], party["b"], party["c"], party["e"], party["trip_id"]
    expense = created(client, a, trip_id, body(a, [a, b], amount=100_000))
    before = total(db)
    assert patch_trip(client, b, trip_id, name="Mine now").status_code == 403
    assert patch_trip(client, a, trip_id, start_date="2031-01-01", end_date="2030-01-01").status_code == 422
    assert patch_trip(client, a, trip_id, version=99, name="Stale").status_code == 409
    assert client.post(expense_url(trip_id), json=body(c, [c]), headers=c.headers).status_code == 403
    assert client.post(expense_url(trip_id), json=body(a, [a, e]), headers=a.headers).status_code == 422
    assert client.patch(expense_url(trip_id, f"/{expense['id']}"), json={"title": "x", "version": 99}, headers=a.headers).status_code == 409
    assert settle(client, b, trip_id, b, a, 9_999_999).status_code == 422
    assert client.delete(f"{API}/trips/{trip_id}/members/{member_id(client, a, trip_id, a)}", headers=a.headers).status_code == 409
    assert register(client, email="asha@example.com").status_code == 409
    assert total(db) == before


def test_activity_and_change_are_saved_together_or_not_at_all(client, solo, db, monkeypatch):
    a, trip_id = solo["a"], solo["trip_id"]
    before = total(db)

    def boom(*_args, **_kwargs):
        raise RuntimeError("after the history was written")

    monkeypatch.setattr(Notifier, "trip_changed", boom)
    with pytest.raises(RuntimeError):
        patch_trip(client, a, trip_id, name="Half saved")
    assert total(db) == before
    monkeypatch.undo()
    # And the other way round: no history, no change.
    monkeypatch.setattr(ActivityService, "create_bulk_activities", boom)
    with pytest.raises(RuntimeError):
        patch_trip(client, a, trip_id, name="Unrecorded")
    db.expire_all()
    assert db.scalar(select(Trip.name)) == "Goa Getaway"


def test_retries_record_once(client, party, db):
    a, b, trip_id = party["a"], party["b"], party["trip_id"]
    headers = {**a.headers, "Idempotency-Key": "same-request-1"}
    for _ in range(3):
        client.post(expense_url(trip_id), json=body(a, [a, b], amount=100_000), headers=headers)
        settle(client, b, trip_id, b, a, 1_000, key="same-payment-1")
    assert actions(items(client, a, trip_id)).count("expense_created") == 1
    assert actions(items(client, a, trip_id)).count("settlement_reported") == 1
    payment = settled(client, b, trip_id, b, a, 1_000)
    assert [act(client, a, trip_id, payment["id"], "confirm").status_code for _ in range(2)] == [200, 409]
    assert actions(items(client, a, trip_id)).count("settlement_confirmed") == 1
    with SessionLocal() as s:
        service = ActivityService(s)
        one, two = (
            service.create_activity(ActivityAction.TRIP_ARCHIVED, actor_id=uuid.UUID(a.id), trip_id=uuid.UUID(trip_id), key="k1")
            for _ in range(2)
        )
        assert one.id == two.id


def test_history_does_not_depend_on_notifications(client, party, db, monkeypatch):
    a, b, trip_id = party["a"], party["b"], party["trip_id"]
    created(client, a, trip_id, body(a, [a, b]))
    note = client.get(f"{API}/notifications", headers=b.headers).json()["items"][0]
    before = items(client, b, trip_id)
    assert client.delete(f"{API}/notifications/{note['id']}", headers=b.headers).status_code == 204
    assert items(client, b, trip_id) == before
    assert db.scalar(select(func.count(TripActivity.id)).where(TripActivity.action.like("%notif%"))) == 0


# --- B. Before and after ------------------------------------------------------------------------------


def test_trip_changes_show_only_what_changed(client, solo):
    a, trip_id = solo["a"], solo["trip_id"]
    patch_trip(client, a, trip_id, estimated_budget="15000.50", name="Goa Getaway", destination="Goa, India")
    entry = items(client, a, trip_id)[0]
    assert diff(entry) == {"estimated_budget_minor": (None, 1_500_050)}
    assert entry["description"] == "changed the trip's budget"
    end = (TODAY + timedelta(days=9)).isoformat()
    patch_trip(client, a, trip_id, end_date=end, description="Beaches", cover_id="cover-mountains")
    entry = items(client, a, trip_id)[0]
    assert diff(entry) == {
        "end_date": (TRIP["end_date"], end), "description": (None, "Beaches"), "cover_id": ("cover-beach", "cover-mountains"),
    }
    before = len(items(client, a, trip_id))
    patch_trip(client, a, trip_id, name="Goa Getaway", estimated_budget="15000.5")  # nothing new
    assert len(items(client, a, trip_id)) == before


def test_long_text_is_shortened(client, solo):
    a, trip_id = solo["a"], solo["trip_id"]
    assert patch_trip(client, a, trip_id, description="x" * 900).status_code == 200
    old, new = diff(items(client, a, trip_id)[0])["description"]
    assert old is None and len(new) == 200 and new.endswith("…")


def test_expense_changes(client, party):
    a, b, trip_id = party["a"], party["b"], party["trip_id"]
    expense = created(client, a, trip_id, body(a, [a, b], title="Dinner", amount=60_000))
    one = expense_url(trip_id, f"/{expense['id']}")

    def update(**changes):
        version = client.get(one, headers=a.headers).json()["version"]
        response = client.patch(one, json={"version": version, **changes}, headers=a.headers)
        assert response.status_code == 200, response.text
        return items(client, a, trip_id)[0]

    entry = update(title="Late dinner")
    assert diff(entry) == {"title": ("Dinner", "Late dinner")}
    assert entry["entity"]["name"] == "Late dinner"

    entry = update(amount_minor=100_000, payers=[{"user_id": a.id, "amount_minor": 70_000}, {"user_id": b.id, "amount_minor": 30_000}])
    changed = diff(entry)
    assert set(changed) == {"amount_minor", "payers", "shares"}
    assert changed["amount_minor"] == (60_000, 100_000)
    assert [(p["name"], p["amount_minor"]) for p in changed["payers"][0]] == [("Asha Admin", 60_000)]
    assert [(p["name"], p["amount_minor"]) for p in changed["payers"][1]] == [("Asha Admin", 70_000), ("Bina Member", 30_000)]
    assert [p["amount_minor"] for p in changed["shares"][1]] == [50_000, 50_000]
    assert entry["description"] == "changed the amount and payers of “Late dinner”"

    entry = update(participants=[{"user_id": a.id}])
    assert set(diff(entry)) == {"participants", "shares"}

    entry = update(
        split_type="percentage",
        participants=[{"user_id": a.id, "split_value": 2_500}, {"user_id": b.id, "split_value": 7_500}],
    )
    changed = diff(entry)
    assert changed["split_type"] == ("equal", "percentage")
    assert [p["split_value"] for p in changed["participants"][1]] == [2_500, 7_500]

    entry = update(category_id="transportation" if "transportation" in _category_ids(client, a, trip_id) else "other")
    assert set(diff(entry)) == {"category"} and diff(entry)["category"][0] == "Food & Dining"
    assert all(e["currency"] == "INR" for e in items(client, a, trip_id, category="expense"))


def _category_ids(client, who, trip_id) -> set[str]:
    return {c["id"] for c in client.get(f"{API}/trips/{trip_id}/expense-categories", headers=who.headers).json()["items"]}


def test_secrets_are_never_recorded(client, party, db):
    a, b, trip_id = party["a"], party["b"], party["trip_id"]
    created(client, a, trip_id, body(a, [a, b]))
    rows = db.scalars(select(TripActivity)).all()
    dump = " ".join(str((r.description, r.details, r.old_values, r.new_values, r.entity_name)) for r in rows).lower()
    hashes = [u.password_hash.lower() for u in db.scalars(select(User))] + [i.token_hash for i in db.scalars(select(TripInvitation))]
    for secret in (PASSWORD.lower(), "token", "bearer", "password_hash", *hashes):
        assert secret not in dump
    for key in ("password", "new_password", "refresh_token", "invitation_token", "client_secret", "token_hash"):
        with pytest.raises(ValueError):
            changed_values({"nested": {key: "x"}}, {"other": 1})
        with pytest.raises(ValueError), SessionLocal() as s:
            ActivityService(s).create_activity(
                ActivityAction.TRIP_UPDATED, actor_id=uuid.UUID(a.id), trip_id=uuid.UUID(trip_id), details={key: "x"}
            )


# --- C. Security ----------------------------------------------------------------------------------------


def test_every_member_can_read_and_nobody_else(client, party):
    a, b, c, e, trip_id = (party[k] for k in ("a", "b", "c", "e", "trip_id"))
    seen = [items(client, who, trip_id) for who in (a, b, c)]
    assert len({len(s) for s in seen}) == 1 and seen[0]
    entry = seen[0][0]["id"]
    assert all(detail(client, who, entry).status_code == 200 for who in (a, b, c))
    assert error(history(client, e, trip_id)) == (404, "trip_not_found")
    assert error(detail(client, e, entry)) == (404, "activity_not_found")
    assert error(detail(client, a, uuid.uuid4())) == (404, "activity_not_found")
    assert history(client, a, uuid.uuid4()).status_code == 404
    for path in (f"trips/{trip_id}/activities", f"activities/{entry}", "users/me/activities", "activities/categories"):
        assert client.get(f"{API}/{path}").status_code == 401
        assert client.get(f"{API}/{path}", headers={"Authorization": "Bearer nonsense"}).status_code == 401


def test_one_trip_never_shows_another(client, party):
    a, b, e = party["a"], party["b"], party["e"]
    other = client.post(f"{API}/trips", json={**TRIP, "name": "Private Plans"}, headers=e.headers).json()["id"]
    secret = items(client, e, other)[0]["id"]
    for who in (a, b):
        assert detail(client, who, secret).status_code == 404
        assert "Private Plans" not in json.dumps(items(client, who, party["trip_id"], search="Private"))
        # Asking for someone else's entries through the filters finds nothing.
        assert items(client, who, party["trip_id"], member_id=e.id) == []
        assert not any(i["id"] == secret for i in mine(client, who, member_id=e.id))


def test_no_endpoint_changes_history(client, party, db):
    a, trip_id = party["a"], party["trip_id"]
    entry = items(client, a, trip_id)[0]["id"]
    before = total(db)
    for path in (f"activities/{entry}", f"trips/{trip_id}/activities", f"trips/{trip_id}/activities/{entry}", "users/me/activities"):
        for method in ("post", "put", "patch", "delete"):
            assert getattr(client, method)(f"{API}/{path}", headers=a.headers).status_code in (404, 405)
    spec = client.get("/openapi.json").json()["paths"]
    for path, operations in spec.items():
        if "activit" in path:
            assert set(operations) == {"get"}, path
    assert total(db) == before


def test_the_database_refuses_changes(client, solo):
    for statement in ("UPDATE trip_activities SET description = 'forged'", "DELETE FROM trip_activities"):
        with pytest.raises(DBAPIError, match="append-only"), engine.begin() as conn:
            conn.execute(text(statement))
    if engine.dialect.name == "postgresql":
        with pytest.raises(DBAPIError, match="append-only"), engine.begin() as conn:
            conn.execute(text("TRUNCATE trip_activities"))
    with SessionLocal() as db:
        entry = db.scalars(select(TripActivity)).first()
        entry.description = "forged"
        with pytest.raises(ActivityIsImmutable):
            db.commit()
        db.rollback()
        db.delete(db.scalars(select(TripActivity)).first())
        with pytest.raises(ActivityIsImmutable):
            db.commit()


@pytest.mark.parametrize(
    "fields",
    [
        {"category": "nonsense"},
        {"category": "account", "target_user_id": None},  # nobody's
        {"category": "trip", "trip_id": None},
    ],
)
def test_the_database_refuses_inconsistent_rows(client, solo, fields):
    with SessionLocal() as db:
        values = {
            "trip_id": None if fields["category"] == "account" else uuid.UUID(solo["trip_id"]),
            "action": "x", "entity_type": "x", "description": "x", **fields,
        }
        db.add(TripActivity(**values))
        with pytest.raises(DBAPIError):
            db.commit()


def test_former_members_lose_access_but_stay_in_the_history(client, party):
    a, b, trip_id = party["a"], party["b"], party["trip_id"]
    created(client, b, trip_id, body(b, [a, b], title="Bina's lunch"))
    entry = latest(client, b, trip_id, "expense_created")["id"]
    client.post(f"{API}/trips/{trip_id}/leave", headers=b.headers)
    assert history(client, b, trip_id).status_code == 404
    assert detail(client, b, entry).status_code == 404
    # Only their own farewell remains theirs to see, without values or links.
    trip_entries = [e for e in mine(client, b) if e["category"] != "account"]
    assert actions(trip_entries) == ["member_left"]
    assert trip_entries[0]["changes"] == [] and trip_entries[0]["entity"]["url"] is None
    assert detail(client, b, trip_entries[0]["id"]).status_code == 200
    # The others still see everything they did.
    assert [e["actor"]["full_name"] for e in items(client, a, trip_id, member_id=b.id)] == ["Bina Member"] * 3
    # Coming back restores access.
    add_to_trip(client, a, trip_id, b, "bina@example.com")
    assert detail(client, b, entry).status_code == 200


def test_removed_member_loses_access(client, party):
    a, b, trip_id = party["a"], party["b"], party["trip_id"]
    client.delete(f"{API}/trips/{trip_id}/members/{member_id(client, a, trip_id, b)}", headers=a.headers)
    assert history(client, b, trip_id).status_code == 404
    assert [e for e in mine(client, b) if e["category"] != "account"] == []


def test_deleted_trip(client, party, db):
    a, b, trip_id = party["a"], party["b"], party["trip_id"]
    entry = items(client, b, trip_id)[0]["id"]
    before = total(db)
    assert client.delete(f"{API}/trips/{trip_id}", headers=a.headers).status_code == 204
    assert total(db) == before + 1  # kept, and the deletion itself recorded
    for who in (a, b):
        assert history(client, who, trip_id).status_code == 404
        assert detail(client, who, entry).status_code == 404
    farewell = next(e for e in mine(client, a) if e["action"] == "trip_deleted")
    assert farewell["entity"] == {"type": "trip", "id": trip_id, "name": "Goa Getaway", "url": None, "deleted": True}
    assert detail(client, b, farewell["id"]).status_code == 404


def test_invited_addresses_are_for_admins_only(client, party):
    a, b, c, trip_id = party["a"], party["b"], party["c"], party["trip_id"]
    client.post(f"{API}/trips/{trip_id}/invitations", json={"emails": ["secret@example.com"], "role": "member"}, headers=a.headers)
    entry = items(client, a, trip_id)[0]
    assert entry["invited_email"] == "secret@example.com" and "secret" not in entry["description"]
    for who in (b, c):
        assert "secret@example.com" not in json.dumps(items(client, who, trip_id))
        assert "secret@example.com" not in detail(client, who, entry["id"]).text
        assert items(client, who, trip_id, search="secret@example") == []  # searching can't reveal it either
    assert "secret@example.com" not in client.get(f"{API}/dashboard/recent-activity", headers=b.headers).text


def test_archived_trips_stay_readable(client, party):
    client.post(f"{API}/trips/{party['trip_id']}/archive", headers=party["a"].headers)
    assert items(client, party["c"], party["trip_id"])[0]["action"] == "trip_archived"


# --- D. Pagination and filters -------------------------------------------------------------------------------


def walk(client, who, trip_id, **params) -> list[str]:
    seen, cursor, pages = [], None, 0
    while True:
        response = history(client, who, trip_id, **params, **({"cursor": cursor} if cursor else {}))
        assert response.status_code == 200, response.text
        page = response.json()
        seen += [e["id"] for e in page["items"]]
        cursor = page["next_cursor"]
        pages += 1
        assert pages < 100
        if not cursor:
            return seen


def test_empty_results(client, solo):
    page = history(client, solo["a"], solo["trip_id"], category="settlement").json()
    assert page == {"items": [], "next_cursor": None}


def test_paging_in_both_directions(client, solo):
    a, trip_id = solo["a"], solo["trip_id"]
    seed(trip_id, a.id, 45)
    newest = walk(client, a, trip_id, limit=7)
    assert len(newest) == len(set(newest)) == 46
    assert walk(client, a, trip_id, limit=10, sort="oldest") == newest[::-1]
    stamps = [e["created_at"] for e in items(client, a, trip_id)]
    assert stamps == sorted(stamps, reverse=True)
    assert len(walk(client, a, trip_id, limit=46)) == 46  # exactly one full page: no empty second one
    assert history(client, a, trip_id, limit=46).json()["next_cursor"] is None


def test_paging_with_identical_timestamps(client, solo):
    a, trip_id = solo["a"], solo["trip_id"]
    seed(trip_id, a.id, 25, at=datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    newest = walk(client, a, trip_id, limit=4)
    assert len(newest) == len(set(newest)) == 26
    assert walk(client, a, trip_id, limit=3, sort="oldest") == newest[::-1]


def test_new_entries_do_not_shift_pages(client, solo):
    a, trip_id = solo["a"], solo["trip_id"]
    seed(trip_id, a.id, 20)
    expected = walk(client, a, trip_id, limit=5)
    first = history(client, a, trip_id, limit=5).json()
    seed(trip_id, a.id, 6)
    second = history(client, a, trip_id, limit=5, cursor=first["next_cursor"]).json()
    assert [e["id"] for e in second["items"]] == expected[5:10]


def test_filters(client, party):
    a, b, trip_id = party["a"], party["b"], party["trip_id"]
    created(client, a, trip_id, body(a, [a, b], title="Scuba 100% fun", amount=100_000))
    created(client, b, trip_id, body(b, [a, b], title="Taxi", amount=10_000))
    settled(client, b, trip_id, b, a, 1_000)
    for category in ("trip", "member", "expense", "settlement"):
        got = items(client, a, trip_id, category=category)
        assert got and {e["category"] for e in got} == {category}
    assert items(client, a, trip_id, category="account") == []
    assert actions(items(client, a, trip_id, action="expense_created")) == ["expense_created"] * 2
    # About Bina: what they did, and what was done to them.
    about = items(client, a, trip_id, member_id=b.id)
    assert all(b.id in (e["actor"]["id"], (e["target"] or {}).get("id")) for e in about)
    assert {"invitation_accepted", "expense_created", "settlement_reported"} == set(actions(about))
    assert [e["entity"]["name"] for e in items(client, a, trip_id, search="scuba")] == ["Scuba 100% fun"]
    assert [e["entity"]["name"] for e in items(client, a, trip_id, search="100%")] == ["Scuba 100% fun"]
    assert items(client, a, trip_id, search="%%%") == [] and items(client, a, trip_id, search="_axi_") == []
    assert items(client, a, trip_id, search="'; DROP TABLE users; --") == []
    assert set(actions(items(client, a, trip_id, search="BINA"))) >= {"expense_created", "settlement_reported"}
    both = items(client, a, trip_id, category="expense", member_id=b.id, search="taxi")
    assert actions(both) == ["expense_created"]


def test_date_filter_uses_the_readers_days(client, solo):
    a, trip_id = solo["a"], solo["trip_id"]
    seed(trip_id, a.id, 1, at=datetime(2026, 3, 1, 20, 0, tzinfo=UTC))  # 1 March in UTC, 2 March in India

    def found(**params):
        return len(items(client, a, trip_id, category="expense", **params))

    assert found(date_from="2026-03-01", date_to="2026-03-01") == 1
    assert found(date_from="2026-03-02", date_to="2026-03-02") == 0
    assert found(date_from="2026-03-02", date_to="2026-03-02", timezone="Asia/Kolkata") == 1
    assert found(date_from="2026-03-01", date_to="2026-03-01", timezone="Asia/Kolkata") == 0
    assert found(date_from="2026-02-01") == 1 and found(date_to="2026-02-28") == 0


@pytest.mark.parametrize(
    "params",
    [
        {"category": "nonsense"}, {"action": "nonsense"}, {"member_id": "me"}, {"sort": "sideways"},
        {"limit": 0}, {"limit": 101}, {"date_from": "yesterday"}, {"date_from": "2026-02-30"},
        {"date_from": "2026-03-02", "date_to": "2026-03-01"}, {"date_to": "9999-12-31"}, {"date_from": "0001-01-01"},
        {"timezone": "Mars/Olympus"}, {"timezone": "../../etc/passwd"}, {"timezone": ""}, {"search": "x" * 101},
        {"cursor": "nonsense"}, {"cursor": "ZHxub3R8YXxjdXJzb3I"}, {"cursor": "é"},
    ],
)
def test_bad_filters_are_refused(client, solo, params):
    assert error(history(client, solo["a"], solo["trip_id"], **params)) == (422, "validation_error")


def test_a_cursor_belongs_to_its_direction(client, solo):
    seed(solo["trip_id"], solo["a"].id, 5)
    cursor = history(client, solo["a"], solo["trip_id"], limit=2).json()["next_cursor"]
    assert history(client, solo["a"], solo["trip_id"], limit=2, cursor=cursor, sort="oldest").status_code == 422


def test_a_stolen_cursor_grants_nothing(client, party):
    cursor = history(client, party["a"], party["trip_id"], limit=1).json()["next_cursor"]
    assert history(client, party["e"], party["trip_id"], cursor=cursor).status_code == 404
    other = client.post(f"{API}/trips", json=TRIP, headers=party["e"].headers).json()["id"]
    page = items(client, party["e"], other, cursor=cursor)
    assert all(e["trip"]["id"] == other for e in page)


def test_the_number_of_queries_does_not_grow(client, solo):
    a, trip_id = solo["a"], solo["trip_id"]

    def count(limit: int) -> int:
        statements = []
        listener = lambda *args: statements.append(args[2])  # noqa: E731
        event.listen(engine, "before_cursor_execute", listener)
        try:
            assert history(client, a, trip_id, limit=limit).status_code == 200
        finally:
            event.remove(engine, "before_cursor_execute", listener)
        return len([s for s in statements if s.lstrip().upper().startswith("SELECT")])

    seed(trip_id, a.id, 40)
    assert count(2) == count(40)


def test_categories_endpoint(client, solo):
    got = client.get(f"{API}/activities/categories", headers=solo["a"].headers).json()
    assert got["categories"] == ["trip", "member", "expense", "settlement", "account"]
    assert {"value": "member_invited", "category": "member"} in got["actions"]
    assert {"value": "invitation_link_created", "category": "member"} in got["actions"]
    assert len(got["actions"]) == len(ActivityAction)


def test_entries_of_one_request_share_an_id(client, solo):
    a, trip_id = solo["a"], solo["trip_id"]
    client.post(f"{API}/trips/{trip_id}/invitations", json={"emails": ["x@example.com", "y@example.com"], "role": "member"}, headers=a.headers)
    patch_trip(client, a, trip_id, name="Later")
    later, one, two, *_ = (detail(client, a, e["id"]).json()["correlation_id"] for e in items(client, a, trip_id))
    assert one == two and one and later != one


# --- E. Live ------------------------------------------------------------------------------------------------


def events_of(socket: Socket) -> list[dict]:
    return [m for m in socket.drain() if m["event"] == "activity.created"]


def test_activity_created_reaches_members_only(client, connect, party):  # noqa: F811
    a, b, trip_id = party["a"], party["b"], party["trip_id"]
    bina, eve, closed = connect(b, subscribe=trip_id), connect(party["e"]), connect(party["c"])
    created(client, a, trip_id, body(a, [a, b], title="Very secret dinner"))
    [message] = events_of(bina)
    entry = items(client, b, trip_id)[0]
    assert set(message["data"]) == {"activity_id", "trip_id", "category", "action_type", "created_at"}
    assert message["data"]["activity_id"] == entry["id"] and message["data"]["action_type"] == "expense_created"
    assert datetime.fromisoformat(message["data"]["created_at"]) == datetime.fromisoformat(entry["created_at"])
    assert "secret" not in json.dumps(message)
    assert eve.drain() == []
    assert events_of(closed) == []  # a member who doesn't have the trip open
    # A refused change tells nobody anything.
    client.post(expense_url(trip_id), json=body(a, [party["e"]]), headers=a.headers)
    assert bina.drain() == []


def test_account_activity_goes_to_the_owner_only(client, connect, party):  # noqa: F811
    asha, bina = connect(party["a"], subscribe=party["trip_id"]), connect(party["b"], subscribe=party["trip_id"])
    client.patch(f"{API}/users/me", json={"full_name": "Asha Sharma"}, headers=party["a"].headers)
    [message] = events_of(asha)
    assert message["data"]["trip_id"] is None and message["data"]["category"] == "account"
    assert bina.drain() == []


def test_removed_member_gets_no_more(client, connect, party):  # noqa: F811
    a, b, trip_id = party["a"], party["b"], party["trip_id"]
    row = member_id(client, a, trip_id, b)
    bina, asha = connect(b, subscribe=trip_id), connect(a, subscribe=trip_id)
    client.delete(f"{API}/trips/{trip_id}/members/{row}", headers=a.headers)
    patch_trip(client, a, trip_id, name="Without Bina")
    assert events_of(bina) == []
    assert [m["data"]["action_type"] for m in events_of(asha)] == ["member_removed", "trip_updated"]  # in order, once each


def test_missed_entries_are_found_after_reconnecting(client, connect, party):  # noqa: F811
    a, b, trip_id = party["a"], party["b"], party["trip_id"]
    newest = items(client, b, trip_id)[0]["id"]
    patch_trip(client, a, trip_id, name="While away")  # nobody connected
    socket = connect(b, subscribe=trip_id)
    assert events_of(socket) == []  # not replayed: the client refetches
    entries = items(client, b, trip_id)
    assert [e["id"] for e in entries].index(newest) == 1 and entries[0]["action"] == "trip_updated"


# --- Migration ---------------------------------------------------------------------------------------------------


def test_migration_keeps_and_describes_existing_history(tmp_path):
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "0007_phase7_notifications")
    old = create_engine(url)
    uid, trip, joined = uuid.uuid4().hex, uuid.uuid4().hex, uuid.uuid4().hex
    at = "2026-12-01 10:00:00"
    with old.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, full_name, email, password_hash, status, is_email_verified, token_version, created_at, updated_at)"
                " VALUES (:u, 'Asha', 'a@example.com', 'x', 'active', 1, 0, :at, :at)"
            ),
            {"u": uid, "at": at},
        )
        conn.execute(
            text(
                "INSERT INTO trips (id, name, destination, cover_id, start_date, end_date, currency, status, created_by, version, created_at, updated_at)"
                " VALUES (:t, 'Old trip', 'Goa', 'cover-beach', '2026-01-01', '2026-01-02', 'INR', 'upcoming', :u, 1, :at, :at)"
            ),
            {"t": trip, "u": uid, "at": at},
        )
        conn.execute(
            text(
                "INSERT INTO trip_activities (id, trip_id, actor_id, action, target_user_id, details, created_at)"
                " VALUES (:i, :t, :u, 'invitation_link_created', NULL, '{\"role\": \"member\"}', '2026-12-02 10:00:00')"
            ),
            {"i": joined, "t": trip, "u": uid},
        )
    command.upgrade(config, "head")
    with old.begin() as conn:
        rows = conn.execute(text("SELECT * FROM trip_activities ORDER BY created_at")).mappings().all()
        assert [(r["action"], r["category"], r["actor_name"]) for r in rows] == [
            ("trip_created", "trip", "Asha"), ("invitation_link_created", "member", "Asha"),
        ]
        assert rows[0]["created_at"].startswith(at) and rows[0]["trip_id"] == trip and rows[0]["old_values"] is None
        assert rows[1]["id"] == joined and json.loads(rows[1]["details"]) == {"role": "member"}
    for statement in ("UPDATE trip_activities SET action = 'x'", "DELETE FROM trip_activities"):
        with pytest.raises(DBAPIError, match="append-only"), old.begin() as conn:
            conn.execute(text(statement))
    with pytest.raises(RuntimeError, match="Refusing"):
        command.downgrade(config, "0007_phase7_notifications")
    assert "uq_trip_activities_idempotency_key" in {i["name"] for i in inspect(old).get_indexes("trip_activities")}
    old.dispose()
