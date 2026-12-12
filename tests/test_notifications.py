"""Phase 7: notifications — who gets what, duplicates, preferences, privacy, emails."""

import uuid
from types import SimpleNamespace
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.db.types import utcnow
from app.models import EmailDelivery, Notification, NotificationType, TripInvitation
from app.realtime import events
from app.realtime.broker import broker
from app.services import email_outbox, email_service
from app.services.email_service import EmailDeliveryError, memory_outbox
from app.services.notification_service import Draft, NotificationService, clean_text
from tests.helpers import API, PASSWORD
from tests.test_expenses import TRIP, add_to_trip, body, created, person, url
from tests.test_settlements_api import act, crew, mails_to, settle, settled, spend  # noqa: F401 - crew is a fixture

NOTES = f"{API}/notifications"
PREFS = f"{API}/notification-preferences"


def inbox(client, who, **params) -> dict:
    response = client.get(NOTES, headers=who.headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def items(client, who, *types: str) -> list[dict]:
    return [n for n in inbox(client, who, page_size=50)["items"] if not types or n["type"] in types]


def types(client, who) -> list[str]:
    return [n["type"] for n in items(client, who)]


def unread(client, who) -> int:
    return client.get(f"{NOTES}/unread-count", headers=who.headers).json()["unread_count"]


def clear(client, *people) -> None:
    """Forget what the fixtures caused."""
    for who in people:
        for n in items(client, who):
            assert client.delete(f"{NOTES}/{n['id']}", headers=who.headers).status_code == 204


@pytest.fixture
def quiet(client, crew):  # noqa: F811
    clear(client, crew["a"], crew["b"], crew["c"], crew["d"])
    return crew


@pytest.fixture
def pair(client):
    """A trip (Asha, admin) with Bina (member): two sign-ups."""
    asha = person(client, "asha@example.com", "Asha Admin")
    bina = person(client, "bina@example.com", "Bina Member")
    trip_id = client.post(f"{API}/trips", json=TRIP, headers=asha.headers).json()["id"]
    add_to_trip(client, asha, trip_id, bina, "bina@example.com")
    clear(client, asha, bina)
    return {"trip_id": trip_id, "a": asha, "b": bina}


# --- Expenses ------------------------------------------------------------------------------------


def test_expense_added_notifies_only_the_other_people_on_it(client, quiet):
    a, b, c, d = (quiet[k] for k in "abcd")
    expense = spend(client, quiet, a, [a, b, c], 90_000)

    assert items(client, a) == []  # never about your own action
    assert items(client, d) == []  # a member, but not part of this expense
    for who in (b, c):
        [n] = items(client, who)
        assert n["type"] == "expense_added" and n["category"] == "expense" and n["is_read"] is False
        assert n["title"] == "Asha Admin added “Dinner at Fisherman's Wharf”"
        assert "₹900.00" in n["message"] and "Your share is ₹300.00" in n["message"]
        assert n["actor"] == {"id": a.id, "full_name": "Asha Admin", "avatar_id": None, "email": None}
        assert n["trip"] == {"id": quiet["trip_id"], "name": "Goa Getaway", "accessible": True}
        assert n["action"] == {
            "kind": "open", "label": "View expense", "url": f"/trips/{quiet['trip_id']}/expenses/{expense['id']}",
        }


def test_a_retried_request_does_not_notify_twice(client, pair):
    a, b = pair["a"], pair["b"]
    headers = {**a.headers, "Idempotency-Key": "same-request-1"}
    payload = body(a, [a, b])
    assert client.post(url(pair["trip_id"]), json=payload, headers=headers).status_code == 201
    assert client.post(url(pair["trip_id"]), json=payload, headers=headers).status_code == 200
    assert types(client, b) == ["expense_added"]


def test_expense_edits_say_what_changed_for_each_person(client, quiet):
    a, b, c, d = (quiet[k] for k in "abcd")
    expense = spend(client, quiet, a, [a, b, c], 90_000)
    clear(client, b, c)
    edit = body(a, [a, b, d], amount=90_000, version=expense["version"])
    response = client.patch(url(quiet["trip_id"], f"/{expense['id']}"), json=edit, headers=a.headers)
    assert response.status_code == 200, response.text
    assert types(client, b) == ["expense_updated"]  # still 300 each
    assert types(client, c) == ["expense_allocation_changed"]
    assert types(client, d) == ["expense_participant_added"]
    assert "took you off" in items(client, c)[0]["title"]
    assert items(client, a) == []

    version = response.json()["version"]
    edit = {"amount_minor": 60_000, "payers": [{"user_id": a.id, "amount_minor": 60_000}], "version": version}
    response = client.patch(url(quiet["trip_id"], f"/{expense['id']}"), json=edit, headers=a.headers)
    assert response.status_code == 200, response.text
    assert types(client, b) == ["expense_allocation_changed", "expense_updated"]
    assert "Your share is ₹200.00" in items(client, b)[0]["message"]


def test_an_edit_that_changes_nothing_notifies_nobody(client, pair):
    a, b = pair["a"], pair["b"]
    expense = created(client, a, pair["trip_id"], body(a, [a, b]))
    clear(client, b)
    same = {"title": expense["title"], "version": expense["version"]}
    assert client.patch(url(pair["trip_id"], f"/{expense['id']}"), json=same, headers=a.headers).status_code == 200
    assert items(client, b) == []


def test_deleted_expense_notifies_and_older_links_fall_back_to_the_list(client, pair):
    a, b = pair["a"], pair["b"]
    expense = created(client, a, pair["trip_id"], body(a, [a, b]))
    assert client.delete(url(pair["trip_id"], f"/{expense['id']}"), headers=a.headers).status_code == 204
    assert types(client, b) == ["expense_deleted", "expense_added"]
    assert {n["action"]["url"] for n in items(client, b)} == {f"/trips/{pair['trip_id']}/expenses"}


def test_a_failed_write_leaves_no_notification(client, pair, db, monkeypatch):
    a, b = pair["a"], pair["b"]
    before = db.scalar(select(func.count(Notification.id)))
    monkeypatch.setattr("app.services.notification_events.Notifier._money_changed", lambda *_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        client.post(url(pair["trip_id"]), json=body(a, [a, b]), headers=a.headers)
    assert db.scalar(select(func.count(Notification.id))) == before
    assert client.get(url(pair["trip_id"]), headers=a.headers).json()["total"] == 0


# --- Settlements -----------------------------------------------------------------------------------


def test_settlement_lifecycle_notifications(client, quiet):
    a, b, d, trip = quiet["a"], quiet["b"], quiet["d"], quiet["trip_id"]
    spend(client, quiet, a, [a, b], 100_000)
    clear(client, a, b)

    s = settled(client, b, trip, b, a, 20_000)
    [n] = items(client, a)
    assert n["type"] == "settlement_reported" and n["category"] == "settlement"
    assert n["title"] == "Bina Member says they paid you ₹200.00"
    assert n["action"]["kind"] == "confirm_payment" and n["action"]["url"] == f"/trips/{trip}/settlements"
    assert items(client, b) == [] and items(client, d) == []

    assert act(client, a, trip, s["id"], "confirm").status_code == 200
    assert [n["type"] for n in items(client, b)] == ["settlement_confirmed"]
    [n] = items(client, a)  # handled: no longer unread, nothing left to review
    assert n["is_read"] is True and n["action"]["kind"] == "open"

    assert act(client, a, trip, s["id"], "cancel", {"reason": "It bounced"}).status_code == 200
    assert types(client, b)[0] == "settlement_reversed" and "It bounced" in items(client, b)[0]["message"]


def test_rejected_cancelled_and_recorded_payments(client, quiet):
    a, b, trip = quiet["a"], quiet["b"], quiet["trip_id"]
    spend(client, quiet, a, [a, b], 100_000)
    clear(client, a, b)
    s = settled(client, b, trip, b, a, 10_000)
    assert act(client, a, trip, s["id"], "reject", {"reason": "Nothing arrived"}).status_code == 200
    [n] = items(client, b)
    assert n["type"] == "settlement_rejected" and "Nothing arrived" in n["message"]

    clear(client, a, b)
    s = settled(client, b, trip, b, a, 10_000)
    assert act(client, b, trip, s["id"], "cancel").status_code == 200
    assert types(client, a) == ["settlement_cancelled", "settlement_reported"] and items(client, b) == []

    clear(client, a)
    settled(client, a, trip, b, a, 10_000)  # the receiver records it
    assert types(client, b) == ["settlement_recorded"] and items(client, a) == []


def test_replayed_and_repeated_settlement_requests_do_not_repeat_anything(client, quiet):
    a, b, trip = quiet["a"], quiet["b"], quiet["trip_id"]
    spend(client, quiet, a, [a, b], 100_000)
    clear(client, a, b)
    memory_outbox.clear()
    first = settle(client, b, trip, b, a, 10_000, key="pay-once-please")
    again = settle(client, b, trip, b, a, 10_000, key="pay-once-please")
    assert (first.status_code, again.status_code) == (201, 200)
    assert types(client, a) == ["settlement_reported"] and len(mails_to("asha@example.com")) == 1
    sid = first.json()["id"]
    assert act(client, a, trip, sid, "confirm").status_code == 200
    assert act(client, a, trip, sid, "confirm").status_code == 409
    assert types(client, b) == ["settlement_confirmed"] and len(mails_to("bina@example.com")) == 1


def test_payment_references_never_reach_notifications(client, quiet, db):
    a, b, trip = quiet["a"], quiet["b"], quiet["trip_id"]
    spend(client, quiet, a, [a, b], 100_000)
    settled(client, b, trip, b, a, 10_000, reference="UTR-SECRET-99", note="private note")
    for n in db.scalars(select(Notification)):
        stored = f"{n.title}{n.message}{n.meta}{n.action_url}{n.idempotency_key}"
        assert "UTR-SECRET-99" not in stored and "private note" not in stored


# --- Trips and members --------------------------------------------------------------------------------


def test_trip_edits_and_status_changes(client, pair):
    a, b, trip = pair["a"], pair["b"], f"{API}/trips/{pair['trip_id']}"
    assert client.patch(trip, json={"name": "Goa 2030", "end_date": "2030-03-20"}, headers=a.headers).status_code == 200
    [n] = items(client, b)
    assert n["type"] == "trip_updated" and n["title"] == "Goa 2030 was updated"
    assert n["message"] == "Asha Admin changed the trip's name and dates."
    # No real change, or only a new cover: nothing to tell.
    assert client.patch(trip, json={"name": "Goa 2030"}, headers=a.headers).status_code == 200
    assert client.patch(trip, json={"cover_id": "cover-mountains"}, headers=a.headers).status_code == 200
    assert len(items(client, b)) == 1

    assert client.post(f"{trip}/archive", headers=a.headers).status_code == 200
    assert client.post(f"{trip}/restore", headers=a.headers).status_code == 200
    assert types(client, b) == ["trip_restored", "trip_archived", "trip_updated"]
    assert items(client, a) == []


def test_deleted_trip_keeps_only_the_news_that_it_was_deleted(client, pair):
    a, b = pair["a"], pair["b"]
    created(client, a, pair["trip_id"], body(a, [a, b]))
    assert client.delete(f"{API}/trips/{pair['trip_id']}", headers=a.headers).status_code == 204
    [n] = items(client, b)
    assert n["type"] == "trip_deleted" and n["action"] is None
    assert n["trip"] == {"id": None, "name": "Goa Getaway", "accessible": False}
    assert unread(client, b) == 1


def test_removed_member_is_told_and_loses_the_trips_other_notifications(client, pair):
    a, b = pair["a"], pair["b"]
    created(client, a, pair["trip_id"], body(a, [a, b]))
    [expense_note] = items(client, b)
    members = client.get(f"{API}/trips/{pair['trip_id']}/members", headers=a.headers).json()["items"]
    member = next(m for m in members if m["user"]["id"] == b.id)
    assert client.delete(f"{API}/trips/{pair['trip_id']}/members/{member['id']}", headers=a.headers).status_code == 204

    [n] = items(client, b)
    assert n["type"] == "member_removed" and n["action"] is None and n["trip"]["id"] is None
    assert unread(client, b) == 1
    for response in (
        client.get(f"{NOTES}/{expense_note['id']}", headers=b.headers),
        client.patch(f"{NOTES}/{expense_note['id']}/read", headers=b.headers),
        client.delete(f"{NOTES}/{expense_note['id']}", headers=b.headers),
    ):
        assert response.status_code == 404
    # ... and gets no new ones.
    created(client, a, pair["trip_id"], body(a, [a]))
    assert len(items(client, b)) == 1


def test_role_change_and_leaving(client, quiet):
    a, b, c, trip = quiet["a"], quiet["b"], quiet["c"], f"{API}/trips/{quiet['trip_id']}"
    members = client.get(f"{trip}/members", headers=a.headers).json()["items"]
    bina = next(m for m in members if m["user"]["id"] == b.id)
    response = client.patch(f"{trip}/members/{bina['id']}/role", json={"role": "viewer"}, headers=a.headers)
    assert response.status_code == 200, response.text
    [n] = items(client, b)
    assert n["type"] == "role_changed" and n["message"] == "Asha Admin made you a viewer."
    assert client.post(f"{trip}/leave", headers=b.headers).status_code == 200
    assert types(client, a) == ["member_left"] and items(client, c) == []


# --- Invitations ----------------------------------------------------------------------------------------


def test_invitation_received_accepted_and_others_informed(client, pair):
    a, b = pair["a"], pair["b"]
    c = person(client, "chirag@example.com", "Chirag New")
    d = person(client, "dev@example.com", "Dev New")
    invite = f"{API}/trips/{pair['trip_id']}/invitations"
    response = client.post(invite, json={"emails": ["chirag@example.com", "dev@example.com"], "role": "member"}, headers=a.headers)
    assert response.status_code == 200
    [n] = items(client, c)
    assert n["type"] == "invitation_received" and n["category"] == "invitation"
    assert n["title"] == "You're invited to Goa Getaway" and n["trip"]["id"] is None  # not a member yet
    assert n["action"] == {"kind": "respond_invitation", "label": "View invitation", "url": "/dashboard#invitations"}

    [mine] = client.get(f"{API}/invitations/mine", headers=c.headers).json()
    assert client.post(f"{API}/invitations/mine/{mine['id']}/accept", headers=c.headers).status_code == 200
    assert types(client, a) == ["invitation_accepted"] and types(client, b) == ["member_joined"]
    [n] = items(client, c)
    assert n["is_read"] is True and n["action"]["url"] == f"/trips/{pair['trip_id']}"

    [theirs] = client.get(f"{API}/invitations/mine", headers=d.headers).json()
    assert client.post(f"{API}/invitations/mine/{theirs['id']}/decline", headers=d.headers).status_code == 200
    assert types(client, a) == ["invitation_declined", "invitation_accepted"]
    [n] = items(client, d)
    assert n["is_read"] is True and n["action"] is None
    assert "invitation_declined" not in types(client, b)  # admins only


def test_invitation_sent_before_signing_up_appears_once_verified(client):
    asha = person(client, "asha@example.com", "Asha Admin")
    trip_id = client.post(f"{API}/trips", json=TRIP, headers=asha.headers).json()["id"]
    client.post(f"{API}/trips/{trip_id}/invitations", json={"emails": ["late@example.com"], "role": "viewer"}, headers=asha.headers)
    late = person(client, "late@example.com", "Late Comer")
    assert types(client, late) == ["invitation_received"]


def test_expired_invitation_tells_the_sender_once(client, pair, db):
    a = pair["a"]
    base = f"{API}/trips/{pair['trip_id']}/invitations"
    client.post(base, json={"emails": ["slow@example.com"], "role": "member"}, headers=a.headers)
    db.execute(update(TripInvitation).where(TripInvitation.email == "slow@example.com").values(expires_at=utcnow() - timedelta(minutes=1)))
    db.commit()
    for _ in range(2):
        assert client.get(base, headers=a.headers).status_code == 200
    # The list may expire it lazily; the daily script certainly does.
    from app.services.membership_service import expire_invitations

    expire_invitations(db)
    db.commit()
    [n] = items(client, a, "invitation_expired")
    assert "slow@example.com" in n["message"]


# --- Account ---------------------------------------------------------------------------------------------


def test_password_change_is_always_announced(client, pair):
    a = pair["a"]
    client.patch(PREFS, json={"in_app_trip": False, "in_app_expense": False, "in_app_settlement": False}, headers=a.headers)
    response = client.post(
        f"{API}/users/me/change-password",
        json={"current_password": PASSWORD, "new_password": "N3w$ecret!!", "confirm_password": "N3w$ecret!!"},
        headers=a.headers,
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    [n] = client.get(NOTES, headers=headers).json()["items"]
    assert n["type"] == "password_changed" and n["category"] == "system" and n["action"]["url"] == "/profile"


# --- Reading, privacy, pagination ---------------------------------------------------------------------------


def test_mark_read_mark_all_dismiss_and_counts(client, pair):
    a, b = pair["a"], pair["b"]
    for _ in range(3):
        created(client, a, pair["trip_id"], body(a, [a, b]))
    assert unread(client, b) == 3
    first = items(client, b)[0]
    for _ in range(2):  # idempotent
        read = client.patch(f"{NOTES}/{first['id']}/read", headers=b.headers)
        assert read.status_code == 200 and read.json()["is_read"] is True and read.json()["read_at"]
    assert unread(client, b) == 2
    assert inbox(client, b, unread=True)["total"] == 2

    assert client.delete(f"{NOTES}/{items(client, b)[1]['id']}", headers=b.headers).status_code == 204
    assert (unread(client, b), inbox(client, b)["total"]) == (1, 2)

    response = client.patch(f"{NOTES}/read-all", params={"category": "trip"}, headers=b.headers)
    assert response.json() == {"updated": 0, "unread_count": 1}
    response = client.patch(f"{NOTES}/read-all", headers=b.headers)
    assert response.json() == {"updated": 1, "unread_count": 0}


def test_filters_and_pagination(client, quiet):
    a, b, trip = quiet["a"], quiet["b"], quiet["trip_id"]
    for _ in range(5):
        spend(client, quiet, a, [a, b], 10_000)
    settled(client, a, trip, b, a, 1_000)
    assert inbox(client, b, category="settlement")["total"] == 1
    assert inbox(client, b, category="expense")["total"] == 5
    pages = [inbox(client, b, page=p, page_size=4) for p in (1, 2)]
    ids = [n["id"] for page in pages for n in page["items"]]
    assert len(ids) == len(set(ids)) == 6 and pages[0]["pages"] == 2
    stamps = [n["created_at"] for page in pages for n in page["items"]]
    assert stamps == sorted(stamps, reverse=True)
    for bad in ({"category": "nope"}, {"page": 0}, {"page_size": 51}):
        assert client.get(NOTES, headers=b.headers, params=bad).status_code == 422


def test_nobody_can_touch_someone_elses_notifications(client, quiet):
    a, b, c = quiet["a"], quiet["b"], quiet["c"]
    spend(client, quiet, a, [a, b], 10_000)
    [n] = items(client, b)
    for other in (a, c):  # even the trip's admin, who caused it
        assert client.get(f"{NOTES}/{n['id']}", headers=other.headers).status_code == 404
        assert client.patch(f"{NOTES}/{n['id']}/read", headers=other.headers).status_code == 404
        assert client.delete(f"{NOTES}/{n['id']}", headers=other.headers).status_code == 404
        client.patch(f"{NOTES}/read-all", headers=other.headers)
    assert unread(client, b) == 1
    # "doesn't exist" looks exactly the same
    missing = client.get(f"{NOTES}/{uuid.uuid4()}", headers=a.headers)
    theirs = client.get(f"{NOTES}/{n['id']}", headers=a.headers)
    assert missing.json() == theirs.json()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/notifications"), ("get", "/notifications/unread-count"), ("get", f"/notifications/{uuid.uuid4()}"),
        ("patch", f"/notifications/{uuid.uuid4()}/read"), ("patch", "/notifications/read-all"),
        ("delete", f"/notifications/{uuid.uuid4()}"), ("get", "/notification-preferences"),
        ("patch", "/notification-preferences"), ("get", "/dashboard/summary"), ("get", "/dashboard/trips"),
        ("get", "/dashboard/recent-activity"), ("get", "/dashboard/pending-actions"),
    ],
)
def test_everything_needs_a_session(client, method, path):
    assert getattr(client, method)(f"{API}{path}").status_code == 401
    bad = getattr(client, method)(f"{API}{path}", headers={"Authorization": "Bearer nonsense"})
    assert bad.status_code == 401


def test_rate_limit(client, pair, monkeypatch):
    # Freeze the limiter's clock: on a remote database 310 requests outlast its one-minute window.
    monkeypatch.setattr("app.core.rate_limit.time", SimpleNamespace(monotonic=lambda: 1_000_000.0))
    codes = {client.get(f"{NOTES}/unread-count", headers=pair["b"].headers).status_code for _ in range(310)}
    assert 429 in codes


# --- Service -------------------------------------------------------------------------------------------------


def _draft(user_id: str, key: str = "k1", **extra) -> Draft:
    return Draft(
        recipient_id=uuid.UUID(user_id), type=NotificationType.TRIP_UPDATED, key=key, title="T", message="M", **extra
    )


def test_idempotency_key_survives_dismissal(client, pair, db):
    b, service = pair["b"], NotificationService(db)
    assert service.create_notification(_draft(b.id)) is True
    assert service.create_notification(_draft(b.id)) is False
    db.commit()
    [n] = items(client, b)
    client.delete(f"{NOTES}/{n['id']}", headers=b.headers)
    assert service.create_notification(_draft(b.id)) is False
    db.commit()
    assert items(client, b) == []
    # The same key for someone else is a different notification.
    assert service.create_bulk_notifications([_draft(b.id), _draft(pair["a"].id)]) == 1


def test_database_enforces_the_rules(pair, db):
    def row(**extra):
        values = dict(
            recipient_user_id=uuid.UUID(pair["b"].id), notification_type="x", category="trip", title="t", message="m",
        )
        return Notification(**{**values, **extra})

    for bad in (
        {"category": "spam"},
        {"action_url": "https://evil.example"},
        {"action_url": "//evil.example"},
        {"is_read": True},  # without read_at
        {"recipient_user_id": uuid.uuid4()},
    ):
        db.add(row(**bad))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
    db.add_all([row(idempotency_key="dup"), row(idempotency_key="dup")])
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_expired_notifications_disappear_and_are_cleaned_up(client, pair, db):
    a, b = pair["a"], pair["b"]
    created(client, a, pair["trip_id"], body(a, [a, b]))
    db.execute(update(Notification).where(Notification.recipient_user_id == uuid.UUID(b.id)).values(expires_at=utcnow() - timedelta(days=1)))
    db.commit()
    assert items(client, b) == [] and unread(client, b) == 0
    assert NotificationService(db).delete_expired() >= 1
    db.rollback()


def test_text_is_cleaned():
    assert clean_text("a‮b\x00c\n  d", 50) == "a b c d"
    assert clean_text("x" * 20, 10) == "x" * 9 + "…"


# --- Preferences -----------------------------------------------------------------------------------------------


def test_preferences_defaults_update_and_validation(client, pair):
    a, b = pair["a"], pair["b"]
    defaults = client.get(PREFS, headers=b.headers).json()
    assert defaults == {
        "in_app_trip": True, "in_app_expense": True, "in_app_settlement": True,
        "email_trip": False, "email_expense": False, "email_settlement": True,
    }
    response = client.patch(PREFS, json={"in_app_expense": False, "email_trip": True}, headers=b.headers)
    assert response.status_code == 200
    assert response.json() == {**defaults, "in_app_expense": False, "email_trip": True}
    assert client.patch(PREFS, json={"email_trip": False}, headers=b.headers).json()["in_app_expense"] is False
    assert client.get(PREFS, headers=a.headers).json() == defaults  # mine only
    for bad in ({"in_app_system": False}, {"in_app_trip": "yes"}, {"user_id": a.id}):
        assert client.patch(PREFS, json=bad, headers=b.headers).status_code == 422


def test_preferences_are_enforced_by_the_server(client, quiet):
    a, b, trip = quiet["a"], quiet["b"], quiet["trip_id"]
    client.patch(PREFS, json={"in_app_expense": False, "email_settlement": False, "email_expense": True}, headers=b.headers)
    memory_outbox.clear()
    spend(client, quiet, a, [a, b], 100_000)
    assert items(client, b) == []  # in-app off ...
    [mail] = mails_to("bina@example.com")  # ... email on
    assert "added" in mail.subject and "Your share is ₹500.00" in mail.text and f"/trips/{trip}/expenses/" in mail.text

    memory_outbox.clear()
    settled(client, a, trip, b, a, 1_000)
    assert types(client, b) == ["settlement_recorded"] and mails_to("bina@example.com") == []
    # Invitations can't be turned off, nor are their emails affected.


# --- Email outbox ------------------------------------------------------------------------------------------------


@pytest.fixture
def broken_mail(monkeypatch):
    def fail(_):
        raise OSError("mail server down")

    monkeypatch.setattr(email_service, "_deliver_memory", fail)


def test_mail_server_down_never_fails_a_payment_and_is_retried(client, quiet, db, monkeypatch):
    a, b, trip = quiet["a"], quiet["b"], quiet["trip_id"]
    spend(client, quiet, a, [a, b], 100_000)
    working = email_service._deliver_memory
    monkeypatch.setattr(email_service, "_deliver_memory", lambda _: (_ for _ in ()).throw(OSError("down")))
    settled(client, b, trip, b, a, 10_000)  # 201
    row = db.scalar(select(EmailDelivery).where(EmailDelivery.idempotency_key.like("settlement_reported%")))
    assert (row.status, row.attempts) == ("pending", 1) and row.next_attempt_at > utcnow()
    assert types(client, a)[0] == "settlement_reported"

    monkeypatch.setattr(email_service, "_deliver_memory", working)
    memory_outbox.clear()
    db.rollback()
    assert email_outbox.deliver_due() == 0  # not due yet
    db.execute(update(EmailDelivery).values(next_attempt_at=utcnow() - timedelta(seconds=1)).where(EmailDelivery.id == row.id))
    db.commit()
    assert email_outbox.deliver_due() == 1 and email_outbox.deliver_due() == 0
    assert len(mails_to("asha@example.com")) == 1
    db.expire_all()
    assert db.get(EmailDelivery, row.id).status == "sent"


def test_gives_up_after_five_attempts(client, quiet, db, broken_mail):
    a, b, trip = quiet["a"], quiet["b"], quiet["trip_id"]
    spend(client, quiet, a, [a, b], 100_000)
    settled(client, b, trip, b, a, 10_000)
    for _ in range(6):
        db.execute(update(EmailDelivery).where(EmailDelivery.status == "pending").values(next_attempt_at=utcnow() - timedelta(seconds=1)))
        db.commit()
        email_outbox.deliver_due()
    db.expire_all()
    row = db.scalar(select(EmailDelivery))
    assert (row.status, row.attempts) == ("failed", email_outbox.MAX_ATTEMPTS)
    with pytest.raises(EmailDeliveryError):
        email_service.deliver_email(email_service.OutgoingEmail("x@example.com", "s", "t", "h"))


def test_rolled_back_transactions_queue_no_email_and_publish_nothing(pair, db, monkeypatch):
    published = []
    monkeypatch.setattr(broker(), "after_commit", published.extend)
    user_id = uuid.UUID(pair["b"].id)
    email_outbox.queue_email(db, user_id, "k", email_service.OutgoingEmail("b@example.com", "s", "t", "h"))
    events.emit(db, events.DASHBOARD_UPDATED, {}, [user_id])
    db.rollback()
    db.commit()
    assert email_outbox.take_queued(db) == [] and published == []
    assert db.scalar(select(func.count(EmailDelivery.id))) == 0
