"""Phase 7: the dashboard — the numbers equal the trips' own, nobody else's leak in."""

from datetime import date, timedelta

import pytest
from sqlalchemy import event, select, update

from app.db.session import engine
from app.models import ExpenseSplit, Trip
from tests.helpers import API
from tests.test_expenses import TRIP, add_to_trip, body, created, person
from tests.test_settlements_api import act, balances, crew, settled, spend  # noqa: F401 - crew is a fixture

DASH = f"{API}/dashboard"


def summary(client, who) -> dict:
    response = client.get(f"{DASH}/summary", headers=who.headers)
    assert response.status_code == 200, response.text
    return response.json()


def inr(client, who) -> dict:
    return next(f for f in summary(client, who)["finances"] if f["currency"] == "INR")


def trips(client, who, **params) -> dict:
    response = client.get(f"{DASH}/trips", headers=who.headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def new_trip(client, who, **extra) -> str:
    response = client.post(f"{API}/trips", json={**TRIP, **extra}, headers=who.headers)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_a_new_user_sees_zeros(client):
    alex = person(client, "alex@example.com", "Alex Rivera")
    data = summary(client, alex)
    assert data["trips"] == {"total": 0, "upcoming": 0, "active": 0, "completed": 0, "archived": 0}
    assert data["finances"] == [] and data["pending_invitations"] == 0 and data["unread_notifications"] == 0
    assert data["pending_settlements"] == {"to_confirm": 0, "awaiting_others": 0, "total": 0}
    assert trips(client, alex)["items"] == []
    assert client.get(f"{DASH}/recent-activity", headers=alex.headers).json() == {"items": []}
    assert client.get(f"{DASH}/pending-actions", headers=alex.headers).json() == {
        "total": 0, "invitations": [], "confirm_payments": [], "awaiting_response": [],
    }


def test_numbers_match_every_trips_own_balances(client, crew):  # noqa: F811
    a, b, c = crew["a"], crew["b"], crew["c"]
    spend(client, crew, a, [a, b, c], 100_001)  # doesn't divide evenly
    spend(client, crew, b, [a, b], 5_000)
    second = new_trip(client, b, name="Second")
    add_to_trip(client, b, second, a, "asha@example.com")
    created(client, b, second, body(b, [a, b], amount=70_000))
    s = settled(client, c, crew["trip_id"], c, a, 10_000)
    assert act(client, a, crew["trip_id"], s["id"], "confirm").status_code == 200
    settled(client, c, crew["trip_id"], c, a, 5_000)  # stays pending

    for who in (a, b, c):
        ids = [crew["trip_id"], second] if who is not c else [crew["trip_id"]]
        mine = [balances(client, who, t)["my_balance"] for t in ids]
        f = inr(client, who)
        assert f["trip_count"] == len(ids)
        assert f["you_owe_minor"] == sum(max(0, -m["adjusted_minor"]) for m in mine)
        assert f["youre_owed_minor"] == sum(max(0, m["adjusted_minor"]) for m in mine)
        assert f["outstanding_minor"] == f["you_owe_minor"] + f["youre_owed_minor"]
        assert f["paid_minor"] == sum(m["paid_minor"] for m in mine)
        assert f["share_minor"] == sum(m["share_minor"] for m in mine)
        listed = {t["id"]: t["my_balance_minor"] for t in trips(client, who)["items"]}
        assert listed == {t: m["adjusted_minor"] for t, m in zip(ids, mine, strict=True)}

    f = inr(client, a)
    assert f["total_expenses_minor"] == 175_001 and f["expense_count"] == 3
    assert f["settled_received_minor"] == 10_000 and f["pending_received_minor"] == 5_000
    # Asha is owed on one trip and owes on the other: never netted against each other.
    assert f["you_owe_minor"] == 35_000 and f["youre_owed_minor"] > 0
    assert inr(client, c)["pending_paid_minor"] == 5_000
    assert summary(client, a)["pending_settlements"] == {"to_confirm": 1, "awaiting_others": 0, "total": 1}
    assert summary(client, c)["pending_settlements"] == {"to_confirm": 0, "awaiting_others": 1, "total": 1}
    assert inr(client, crew["d"])["outstanding_minor"] == 0
    assert summary(client, a)["balances_consistent"] is True


def test_currencies_are_never_mixed(client, db):
    alex = person(client, "alex@example.com", "Alex Rivera")
    first, second = new_trip(client, alex), new_trip(client, alex, name="Paris")
    created(client, alex, first, body(alex, [alex], amount=10_000))
    db.execute(update(Trip).where(Trip.name == "Paris").values(currency="EUR"))  # not offered by the app yet
    db.commit()
    created(client, alex, second, body(alex, [alex], amount=7_000))
    totals = {f["currency"]: f["total_expenses_minor"] for f in summary(client, alex)["finances"]}
    assert totals == {"INR": 10_000, "EUR": 7_000}


def test_deleted_expenses_and_archived_and_deleted_trips_do_not_count(client):
    alex = person(client, "alex@example.com", "Alex Rivera")
    keep, archive, remove = (new_trip(client, alex, name=n) for n in ("Keep", "Archive", "Remove"))
    for trip in (keep, archive, remove):
        created(client, alex, trip, body(alex, [alex], amount=10_000))
    gone = created(client, alex, keep, body(alex, [alex], amount=99_000))
    client.delete(f"{API}/trips/{keep}/expenses/{gone['id']}", headers=alex.headers)
    assert client.post(f"{API}/trips/{archive}/archive", headers=alex.headers).status_code == 200
    assert client.delete(f"{API}/trips/{remove}", headers=alex.headers).status_code == 204

    data = summary(client, alex)
    assert (data["trips"]["total"], data["trips"]["archived"]) == (1, 1)
    assert inr(client, alex)["total_expenses_minor"] == 10_000
    assert [t["name"] for t in trips(client, alex)["items"]] == ["Keep"]
    assert [t["name"] for t in trips(client, alex, status="archived")["items"]] == ["Archive"]
    names = {i["trip"]["name"] for i in client.get(f"{DASH}/recent-activity", headers=alex.headers).json()["items"]}
    assert names == {"Keep"}


def test_trip_list_search_filter_sort_and_pages(client):
    alex = person(client, "alex@example.com", "Alex Rivera")
    today = date.today()
    started = {"start_date": (today - timedelta(days=1)).isoformat(), "end_date": (today + timedelta(days=1)).isoformat()}
    goa = new_trip(client, alex, name="Goa")
    new_trip(client, alex, name="Alps 100%", destination="Zermatt", **started)
    new_trip(client, alex, name="Beach", destination="Kerala")
    created(client, alex, goa, body(alex, [alex], amount=12_300))

    data = trips(client, alex)
    assert [t["name"] for t in data["items"]] == ["Goa", "Beach", "Alps 100%"]  # most recent activity first
    first = data["items"][0]
    assert (first["total_expenses_minor"], first["my_balance_minor"], first["my_role"], first["member_count"]) == (12_300, 0, "admin", 1)
    assert [t["name"] for t in trips(client, alex, sort="name")["items"]] == ["Alps 100%", "Beach", "Goa"]
    assert [t["name"] for t in trips(client, alex, q="kerala")["items"]] == ["Beach"]
    assert [t["name"] for t in trips(client, alex, q="100%")["items"]] == ["Alps 100%"]  # % isn't a wildcard
    assert [t["name"] for t in trips(client, alex, status="active")["items"]] == ["Alps 100%"]
    page = trips(client, alex, page=2, page_size=2)
    assert (page["total"], page["pages"], len(page["items"])) == (3, 2, 1)
    assert client.get(f"{DASH}/trips", params={"sort": "evil"}, headers=alex.headers).status_code == 422


def test_strangers_and_former_members_see_nothing(client, crew):  # noqa: F811
    a, b = crew["a"], crew["b"]
    spend(client, crew, a, [a, b], 10_000)
    stranger = person(client, "eve@example.com", "Eve Stranger")
    assert client.post(f"{API}/trips/{crew['trip_id']}/leave", headers=b.headers).status_code == 200
    for who in (stranger, b):
        assert summary(client, who)["trips"]["total"] == 0 and summary(client, who)["finances"] == []
        assert trips(client, who)["total"] == 0
        assert client.get(f"{DASH}/recent-activity", headers=who.headers).json()["items"] == []
        assert trips(client, who, q="Goa")["total"] == 0


def test_recent_activity_is_real_and_hides_invitees_addresses(client, crew):  # noqa: F811
    a, b = crew["a"], crew["b"]
    expense = spend(client, crew, a, [a, b], 10_000)
    client.post(f"{API}/trips/{crew['trip_id']}/invitations", json={"emails": ["secret@example.com"], "role": "member"}, headers=a.headers)
    response = client.get(f"{DASH}/recent-activity", params={"limit": 30}, headers=b.headers)
    entries = response.json()["items"]
    assert "secret@example.com" not in response.text
    assert [e["action"] for e in entries[:2]] == ["member_invited", "expense_created"]
    assert entries[-1]["action"] == "trip_created"
    assert entries[1]["url"] == f"/trips/{crew['trip_id']}/expenses/{expense['id']}"
    assert entries[1]["actor"]["full_name"] == "Asha Admin" and entries[1]["trip"]["name"] == "Goa Getaway"
    assert len(client.get(f"{DASH}/recent-activity", params={"limit": 2}, headers=b.headers).json()["items"]) == 2


def test_pending_actions(client, crew):  # noqa: F811
    a, b, c = crew["a"], crew["b"], crew["c"]
    spend(client, crew, a, [a, b, c], 90_000)
    s = settled(client, b, crew["trip_id"], b, a, 30_000)
    other = new_trip(client, c, name="Hampi")
    client.post(f"{API}/trips/{other}/invitations", json={"emails": ["asha@example.com"], "role": "viewer"}, headers=c.headers)

    data = client.get(f"{DASH}/pending-actions", headers=a.headers).json()
    assert data["total"] == 2
    [invitation] = data["invitations"]
    assert invitation["trip"]["name"] == "Hampi"
    [payment] = data["confirm_payments"]
    assert (payment["id"], payment["amount_minor"], payment["other"]["full_name"]) == (s["id"], 30_000, "Bina Member")
    waiting = client.get(f"{DASH}/pending-actions", headers=b.headers).json()
    assert waiting["total"] == 0  # nothing for *them* to do
    assert waiting["awaiting_response"][0]["other"]["full_name"] == "Asha Admin"
    assert client.get(f"{DASH}/pending-actions", headers=c.headers).json()["confirm_payments"] == []  # not their payment

    assert act(client, a, crew["trip_id"], s["id"], "confirm").status_code == 200
    client.post(f"{API}/invitations/mine/{invitation['id']}/decline", headers=a.headers)
    assert client.get(f"{DASH}/pending-actions", headers=a.headers).json()["total"] == 0


def test_inconsistent_splits_are_reported_not_hidden(client, crew, db):  # noqa: F811
    spend(client, crew, crew["a"], [crew["a"], crew["b"]], 10_000)
    row = db.scalar(select(ExpenseSplit))
    row.share_amount_minor += 1
    row.net_amount_minor -= 1
    db.commit()
    assert summary(client, crew["a"])["balances_consistent"] is False


@pytest.mark.parametrize("path", ["/summary", "/trips?page_size=50", "/recent-activity", "/pending-actions"])
def test_query_count_does_not_grow_with_the_number_of_trips(client, path):
    alex = person(client, "alex@example.com", "Alex Rivera")

    def count() -> int:
        statements = []
        listener = lambda *args: statements.append(args[2])  # noqa: E731
        event.listen(engine, "before_cursor_execute", listener)
        try:
            assert client.get(f"{DASH}{path}", headers=alex.headers).status_code == 200
        finally:
            event.remove(engine, "before_cursor_execute", listener)
        return len(statements)

    def add(n: int) -> None:
        for i in range(n):
            trip = new_trip(client, alex, name=f"Trip {i}")
            created(client, alex, trip, body(alex, [alex], amount=1_000))

    add(1)
    one = count()
    add(6)
    assert count() == one <= 14


def test_trip_statuses_and_roles(client):
    alex = person(client, "alex@example.com", "Alex Rivera")
    bo = person(client, "bo@example.com", "Bo Viewer")
    today = date.today()
    running = {"start_date": (today - timedelta(days=3)).isoformat(), "end_date": (today + timedelta(days=3)).isoformat()}
    new_trip(client, alex, name="Later")
    active = new_trip(client, alex, name="Now", **running)
    done = new_trip(client, alex, name="Done", **running)
    assert client.patch(f"{API}/trips/{done}/status", json={"status": "completed"}, headers=alex.headers).status_code == 200
    add_to_trip(client, alex, active, bo, "bo@example.com", role="viewer")
    assert summary(client, alex)["trips"] == {"total": 3, "upcoming": 1, "active": 1, "completed": 1, "archived": 0}
    assert summary(client, bo)["trips"] == {"total": 1, "upcoming": 0, "active": 1, "completed": 0, "archived": 0}
    [seen] = trips(client, bo)["items"]
    assert seen["my_role"] == "viewer" and "expense:add" not in seen["permissions"]


def test_large_account(client, db):
    """120 trips and 1,000 notifications: still right, still paged."""
    import uuid

    from app.models import NotificationType, TripMember
    from app.services.notification_service import Draft, NotificationService

    alex = person(client, "alex@example.com", "Alex Rivera")
    uid = uuid.UUID(alex.id)
    for i in range(120):
        trip = Trip(
            name=f"Trip {i:03}", destination="X", cover_id="cover-beach", start_date=date(2030, 1, 1),
            end_date=date(2030, 1, 2), currency="INR", status="upcoming", created_by=uid,
        )
        db.add(trip)
        db.flush()
        db.add(TripMember(trip_id=trip.id, user_id=uid, role="admin"))
    service = NotificationService(db)
    for start in range(0, 1000, 100):
        service.create_bulk_notifications(
            [Draft(uid, NotificationType.PASSWORD_CHANGED, f"k{i}", "T", "M") for i in range(start, start + 100)]
        )
    db.commit()
    data = summary(client, alex)
    assert data["trips"]["total"] == 120 and data["unread_notifications"] == 1000
    assert inr(client, alex)["trip_count"] == 120
    assert (trips(client, alex, page_size=50)["pages"], len(trips(client, alex, page=3, page_size=50)["items"])) == (3, 20)
    page = client.get(f"{API}/notifications", params={"page": 20, "page_size": 50}, headers=alex.headers).json()
    assert page["pages"] == 20 and len(page["items"]) == 50
