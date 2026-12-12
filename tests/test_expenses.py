"""Phase 4: expenses — financial validation, permissions, search, history and safety rules."""

import threading
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from app.db.session import engine
from app.models import Expense, ExpenseParticipant, ExpensePayer, TripActivity
from app.services.expense_service import ExpenseService
from tests.helpers import API, PASSWORD, auth_headers, login, register, token_from_last_email

TRIP = {
    "name": "Goa Getaway",
    "destination": "Goa, India",
    "cover_id": "cover-beach",
    "start_date": "2030-03-10",
    "end_date": "2030-03-14",
}
TODAY = date.today().isoformat()


# --- Helpers ---------------------------------------------------------------------------------


class Person:
    def __init__(self, headers: dict[str, str], user_id: str, name: str) -> None:
        self.headers = headers
        self.id = user_id
        self.name = name


def person(client, email: str, name: str) -> Person:
    assert register(client, email=email, name=name).status_code == 201
    token = token_from_last_email("verify", to=email)
    assert client.post(f"{API}/auth/verify-email", json={"token": token}).status_code == 200
    response = login(client, email=email, password=PASSWORD)
    assert response.status_code == 200, response.text
    headers = auth_headers(response.json()["access_token"])
    me = client.get(f"{API}/users/me", headers=headers).json()
    return Person(headers, me["id"], name)


def add_to_trip(client, admin: Person, trip_id: str, who: Person, email: str, role: str = "member") -> None:
    response = client.post(f"{API}/trips/{trip_id}/invitations", json={"emails": [email], "role": role}, headers=admin.headers)
    assert response.status_code == 200 and response.json()["results"][0]["outcome"] == "invited", response.text
    token = token_from_last_email("invited you", to=email)
    assert client.post(f"{API}/invitations/accept", json={"token": token}, headers=who.headers).status_code == 200


@pytest.fixture
def party(client):
    """A trip with an admin (Asha), a member (Bina) and a viewer (Chirag)."""
    asha = person(client, "asha@example.com", "Asha Admin")
    bina = person(client, "bina@example.com", "Bina Member")
    chirag = person(client, "chirag@example.com", "Chirag Viewer")
    response = client.post(f"{API}/trips", json=TRIP, headers=asha.headers)
    assert response.status_code == 201, response.text
    trip_id = response.json()["id"]
    add_to_trip(client, asha, trip_id, bina, "bina@example.com")
    add_to_trip(client, asha, trip_id, chirag, "chirag@example.com", role="viewer")
    return {"trip_id": trip_id, "admin": asha, "member": bina, "viewer": chirag}


def url(trip_id: str, suffix: str = "") -> str:
    return f"{API}/trips/{trip_id}/expenses{suffix}"


def body(payer: Person, people: list[Person], amount: int = 200_000, **extra) -> dict:
    data = {
        "title": "Dinner at Fisherman's Wharf",
        "amount_minor": amount,
        "category_id": "food_dining",
        "expense_date": TODAY,
        "payers": [{"user_id": payer.id, "amount_minor": amount}],
        "participants": [{"user_id": p.id} for p in people],
    }
    data.update(extra)
    return data


def create(client, who: Person, trip_id: str, data: dict, **kwargs):
    return client.post(url(trip_id), json=data, headers=who.headers, **kwargs)


def created(client, who: Person, trip_id: str, data: dict) -> dict:
    response = create(client, who, trip_id, data)
    assert response.status_code == 201, response.text
    return response.json()


def error(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


def expense_count(db) -> int:
    return db.scalar(select(func.count(Expense.id)))


# --- Categories ------------------------------------------------------------------------------


def test_categories_are_predefined_and_ordered(client, party):
    response = client.get(f"{API}/trips/{party['trip_id']}/expense-categories", headers=party["viewer"].headers)
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 12
    assert items[0] == {"id": "food_dining", "name": "Food & Dining", "icon": "utensils", "sort_order": 10}
    assert items[-1]["id"] == "other"
    assert [i["sort_order"] for i in items] == sorted(i["sort_order"] for i in items)


def test_categories_require_membership(client, party):
    outsider = person(client, "out@example.com", "Olive Outsider")
    assert client.get(f"{API}/trips/{party['trip_id']}/expense-categories", headers=outsider.headers).status_code == 404


def test_unknown_category_rejected(client, party, db):
    a = party["admin"]
    response = create(client, a, party["trip_id"], body(a, [a], category_id="crypto"))
    assert error(response) == (422, "validation_error")
    assert response.json()["error"]["details"][0]["field"] == "category_id"
    assert expense_count(db) == 0


# --- Create --------------------------------------------------------------------------------------


def test_create_basic_expense_persists_everything(client, party, db):
    a, b, c = party["admin"], party["member"], party["viewer"]
    data = body(a, [a, b], description="  Seafood platter\n\n\n\nand drinks  ", expense_time="20:45")
    expense = created(client, a, party["trip_id"], data)

    assert expense["title"] == "Dinner at Fisherman's Wharf"
    assert expense["description"] == "Seafood platter\n\nand drinks"
    assert expense["amount_minor"] == 200_000 and expense["currency"] == "INR"
    assert expense["category"]["name"] == "Food & Dining"
    assert expense["expense_date"] == TODAY and expense["expense_time"] == "20:45:00"
    assert expense["split_type"] == "equal" and expense["status"] == "active"
    assert [p["user"]["id"] for p in expense["payers"]] == [a.id]
    assert {p["user"]["id"] for p in expense["participants"]} == {a.id, b.id}
    assert expense["participant_count"] == 2
    assert expense["created_by"]["id"] == a.id and expense["updated_by"] is None
    assert expense["version"] == 1 and expense["can_edit"] and expense["can_delete"]
    assert "email" not in expense["created_by"] or expense["created_by"]["email"] is None

    row = db.get(Expense, uuid.UUID(expense["id"]))
    assert row.amount_minor == 200_000 and row.created_by == uuid.UUID(a.id)
    payers = db.scalars(select(ExpensePayer).where(ExpensePayer.expense_id == row.id)).all()
    assert [(str(p.user_id), p.paid_amount_minor) for p in payers] == [(a.id, 200_000)]
    parts = db.scalars(select(ExpenseParticipant).where(ExpenseParticipant.expense_id == row.id)).all()
    assert {str(p.user_id) for p in parts} == {a.id, b.id}
    assert c.id not in {str(p.user_id) for p in parts}
    log = db.scalars(select(TripActivity).where(TripActivity.expense_id == row.id)).all()
    assert [entry.action for entry in log] == ["expense_created"]
    assert log[0].details["amount_minor"] == 200_000


def test_creator_is_not_assumed_to_be_payer(client, party):
    a, b = party["admin"], party["member"]
    expense = created(client, a, party["trip_id"], body(b, [a, b]))
    assert [p["user"]["id"] for p in expense["payers"]] == [b.id]
    assert expense["created_by"]["id"] == a.id


def test_multiple_payers_must_add_up(client, party, db):
    a, b = party["admin"], party["member"]
    payers = [{"user_id": a.id, "amount_minor": 300_000}, {"user_id": b.id, "amount_minor": 200_000}]
    expense = created(client, a, party["trip_id"], body(a, [a, b], amount=500_000, payers=payers))
    assert sorted(p["amount_minor"] for p in expense["payers"]) == [200_000, 300_000]
    assert sum(p["amount_minor"] for p in expense["payers"]) == expense["amount_minor"] == 500_000

    short = [{"user_id": a.id, "amount_minor": 300_000}, {"user_id": b.id, "amount_minor": 100_000}]
    response = create(client, a, party["trip_id"], body(a, [a], amount=500_000, payers=short))
    assert error(response) == (422, "payer_total_mismatch")
    assert "₹1,000.00 still to assign" in response.json()["error"]["message"]

    over = [{"user_id": a.id, "amount_minor": 300_000}, {"user_id": b.id, "amount_minor": 300_000}]
    response = create(client, a, party["trip_id"], body(a, [a], amount=500_000, payers=over))
    assert error(response) == (422, "payer_total_mismatch")
    assert "₹1,000.00 too much" in response.json()["error"]["message"]
    assert expense_count(db) == 1


def test_duplicate_payers_and_participants_rejected(client, party, db):
    a = party["admin"]
    dup_payers = [{"user_id": a.id, "amount_minor": 100}, {"user_id": a.id, "amount_minor": 100}]
    assert error(create(client, a, party["trip_id"], body(a, [a], amount=200, payers=dup_payers))) == (422, "duplicate_payer")
    response = create(client, a, party["trip_id"], {**body(a, [a]), "participants": [{"user_id": a.id}, {"user_id": a.id}]})
    assert error(response) == (422, "duplicate_participant")
    assert expense_count(db) == 0


def test_payers_and_participants_must_be_active_members(client, party, db):
    a = party["admin"]
    outsider = person(client, "out@example.com", "Olive Outsider")
    ghost = str(uuid.uuid4())
    assert error(create(client, a, party["trip_id"], body(outsider, [a]))) == (422, "invalid_member")
    assert error(create(client, a, party["trip_id"], {**body(a, [a]), "participants": [{"user_id": ghost}]})) == (
        422,
        "invalid_member",
    )
    assert error(create(client, a, party["trip_id"], {**body(a, [a]), "participants": [{"user_id": "not-a-uuid"}]}))[0] == 422
    assert expense_count(db) == 0


def test_viewer_can_be_a_participant_and_payer(client, party):
    # Viewers can't add expenses, but they did take part in the trip.
    a, c = party["admin"], party["viewer"]
    expense = created(client, a, party["trip_id"], body(c, [a, c]))
    assert expense["payers"][0]["user"]["id"] == c.id


@pytest.mark.parametrize(
    "amount",
    [0, -100, 100.5, 1.0, "100", True, None, 10**15],
    ids=["zero", "negative", "fraction", "float", "string", "bool", "null", "too-large"],
)
def test_invalid_amounts_rejected(client, party, db, amount):
    a = party["admin"]
    data = body(a, [a])
    data["amount_minor"] = amount
    data["payers"][0]["amount_minor"] = amount
    response = create(client, a, party["trip_id"], data)
    assert response.status_code == 422, response.text
    assert expense_count(db) == 0


def test_amount_above_configured_limit_rejected(client, party, db):
    a = party["admin"]
    limit = 1_000_000_000  # default EXPENSE_MAX_AMOUNT_MINOR (₹1 crore)
    response = create(client, a, party["trip_id"], body(a, [a], amount=limit + 1))
    assert error(response) == (422, "validation_error")
    assert "₹1,00,00,000.00" in response.json()["error"]["message"]
    assert create(client, a, party["trip_id"], body(a, [a], amount=limit)).status_code == 201


@pytest.mark.parametrize("amount", [1, 10_025, 100_050, 9_999_999, 1_000_000_000])
def test_amounts_round_trip_exactly(client, party, db, amount):
    """₹0.01, ₹100.25, ₹1,000.50, ₹99,999.99 and ₹1 crore are stored and returned without loss."""
    a = party["admin"]
    expense = created(client, a, party["trip_id"], body(a, [a], amount=amount))
    assert expense["amount_minor"] == amount
    fetched = client.get(url(party["trip_id"], f"/{expense['id']}"), headers=a.headers).json()
    assert fetched["amount_minor"] == amount and fetched["payers"][0]["amount_minor"] == amount
    assert db.get(Expense, uuid.UUID(expense["id"])).amount_minor == amount


def test_payer_split_down_to_one_paisa(client, party):
    a, b = party["admin"], party["member"]
    payers = [{"user_id": a.id, "amount_minor": 1}, {"user_id": b.id, "amount_minor": 10_024}]
    expense = created(client, a, party["trip_id"], body(a, [a, b], amount=10_025, payers=payers))
    assert sum(p["amount_minor"] for p in expense["payers"]) == 10_025


def test_currency_must_match_trip(client, party, db):
    a = party["admin"]
    assert error(create(client, a, party["trip_id"], body(a, [a], currency="USD"))) == (422, "currency_mismatch")
    assert created(client, a, party["trip_id"], body(a, [a], currency="INR"))["currency"] == "INR"
    assert expense_count(db) == 1


def test_expense_date_rules(client, party, db):
    a = party["admin"]
    too_far = (date(2030, 3, 14) + timedelta(days=367)).isoformat()  # a year after the trip ends
    assert error(create(client, a, party["trip_id"], body(a, [a], expense_date="1999-12-31")))[0] == 422
    assert error(create(client, a, party["trip_id"], body(a, [a], expense_date=too_far)))[0] == 422
    assert create(client, a, party["trip_id"], body(a, [a], expense_date="2026-02-30")).status_code == 422
    assert create(client, a, party["trip_id"], body(a, [a], expense_time="25:00")).status_code == 422
    assert create(client, a, party["trip_id"], body(a, [a], expense_time="10:00+05:30")).status_code == 422
    # Date-only values come back exactly as sent (no timezone shift).
    soon = (date.today() + timedelta(days=30)).isoformat()
    assert created(client, a, party["trip_id"], body(a, [a], expense_date=soon))["expense_date"] == soon
    assert created(client, a, party["trip_id"], body(a, [a], expense_date="2000-01-01"))["expense_time"] is None


def test_title_is_required_and_sanitised(client, party, db):
    a = party["admin"]
    assert create(client, a, party["trip_id"], body(a, [a], title="   ")).status_code == 422
    assert create(client, a, party["trip_id"], body(a, [a], title="x" * 121)).status_code == 422
    assert create(client, a, party["trip_id"], {**body(a, [a]), "created_by": a.id}).status_code == 422  # unknown field
    assert created(client, a, party["trip_id"], body(a, [a], title="  Taxi ​ to   airport "))["title"] == "Taxi to airport"


# --- Split configuration --------------------------------------------------------------------------


def test_split_configurations_validated(client, party, db):
    a, b, c = party["admin"], party["member"], party["viewer"]
    trip = party["trip_id"]

    def parts(*values):
        return [{"user_id": p.id, "split_value": v} for p, v in zip((a, b, c), values, strict=False)]

    assert error(create(client, a, trip, body(a, [a], participants=parts(100))))[1] == "invalid_split"  # equal + values
    exact = created(client, a, trip, body(a, [a], amount=1_000, split_type="exact", participants=parts(500, 300, 200)))
    assert {p["split_value"] for p in exact["participants"]} == {500, 300, 200}
    assert error(create(client, a, trip, body(a, [a], amount=1_000, split_type="exact", participants=parts(500, 300))))[1] == "invalid_split"
    assert created(client, a, trip, body(a, [a], split_type="percentage", participants=parts(3333, 3333, 3334)))["split_type"] == "percentage"
    response = create(client, a, trip, body(a, [a], split_type="percentage", participants=parts(3333, 3333, 3333)))
    assert error(response)[1] == "invalid_split" and "99.99%" in response.json()["error"]["message"]
    assert created(client, a, trip, body(a, [a], split_type="shares", participants=parts(2, 1, 1)))["split_type"] == "shares"
    assert error(create(client, a, trip, body(a, [a], split_type="shares", participants=[{"user_id": a.id}])))[1] == "invalid_split"
    assert create(client, a, trip, body(a, [a], split_type="shares", participants=parts(0))).status_code == 422
    assert create(client, a, trip, body(a, [a], split_type="magic")).status_code == 422
    assert expense_count(db) == 3


def test_selective_participants_only_stores_selected(client):
    """Scenario 3: five members, three participants."""
    people = [person(client, f"p{i}@example.com", f"Person {i}") for i in range(5)]
    admin = people[0]
    trip_id = client.post(f"{API}/trips", json=TRIP, headers=admin.headers).json()["id"]
    for i, p in enumerate(people[1:], start=1):
        add_to_trip(client, admin, trip_id, p, f"p{i}@example.com")
    selected = people[:3]
    expense = created(client, admin, trip_id, body(admin, selected))
    assert {p["user"]["id"] for p in expense["participants"]} == {p.id for p in selected}
    excluded = {p.id for p in people[3:]}
    assert not excluded & {p["user"]["id"] for p in expense["participants"]}
    listed = client.get(url(trip_id), headers=people[4].headers, params={"participant": people[4].id}).json()
    assert listed["total"] == 0


# --- Read ------------------------------------------------------------------------------------------


def test_get_and_cross_trip_access(client, party):
    a = party["admin"]
    expense = created(client, a, party["trip_id"], body(a, [a]))
    other_trip = client.post(f"{API}/trips", json={**TRIP, "name": "Other"}, headers=a.headers).json()["id"]
    assert client.get(url(other_trip, f"/{expense['id']}"), headers=a.headers).status_code == 404
    assert client.patch(url(other_trip, f"/{expense['id']}"), json={"version": 1, "title": "x"}, headers=a.headers).status_code == 404
    assert client.delete(url(other_trip, f"/{expense['id']}"), headers=a.headers).status_code == 404
    assert client.get(url(party["trip_id"], f"/{uuid.uuid4()}"), headers=a.headers).status_code == 404
    assert client.get(url(party["trip_id"], "/not-a-uuid"), headers=a.headers).status_code == 422
    assert client.get(url(party["trip_id"]), headers={}).status_code == 401
    outsider = person(client, "out@example.com", "Olive Outsider")
    assert client.get(url(party["trip_id"]), headers=outsider.headers).status_code == 404
    assert client.get(url(party["trip_id"], f"/{expense['id']}"), headers=outsider.headers).status_code == 404
    assert create(client, outsider, party["trip_id"], body(outsider, [outsider])).status_code == 404


def test_idempotency_key_prevents_duplicates(client, party, db):
    a = party["admin"]
    headers = {**a.headers, "Idempotency-Key": "expense-key-123"}
    first = client.post(url(party["trip_id"]), json=body(a, [a]), headers=headers)
    second = client.post(url(party["trip_id"]), json=body(a, [a]), headers=headers)
    assert first.status_code == 201 and second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    assert expense_count(db) == 1


def test_failed_write_rolls_back_everything(client, party, db, monkeypatch):
    a = party["admin"]

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated failure after the expense rows were flushed")

    monkeypatch.setattr(ExpenseService, "_log", boom)
    with pytest.raises(RuntimeError):
        create(client, a, party["trip_id"], body(a, [a]))
    db.expire_all()
    assert expense_count(db) == 0
    assert db.scalar(select(func.count(ExpensePayer.id))) == 0
    assert db.scalar(select(func.count(ExpenseParticipant.id))) == 0


# --- Update ----------------------------------------------------------------------------------------


def test_update_amount_payers_and_participants(client, party, db):
    """Scenario 4."""
    a, b, c = party["admin"], party["member"], party["viewer"]
    trip = party["trip_id"]
    payers = [{"user_id": a.id, "amount_minor": 100_000}, {"user_id": b.id, "amount_minor": 100_000}]
    expense = created(client, a, trip, body(a, [a, b], amount=200_000, payers=payers))

    # Changing the amount without fixing the payers would make them inconsistent.
    response = client.patch(url(trip, f"/{expense['id']}"), json={"version": 1, "amount_minor": 300_000}, headers=a.headers)
    assert error(response) == (422, "payer_total_mismatch")

    new_payers = [{"user_id": a.id, "amount_minor": 200_000}, {"user_id": b.id, "amount_minor": 100_000}]
    response = client.patch(
        url(trip, f"/{expense['id']}"),
        json={
            "version": 1,
            "amount_minor": 300_000,
            "payers": new_payers,
            "participants": [{"user_id": a.id}, {"user_id": c.id}],
            "category_id": "accommodation",
            "title": "Beach hut",
            "expense_time": "09:15",
        },
        headers=a.headers,
    )
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["version"] == 2 and updated["amount_minor"] == 300_000
    assert {(p["user"]["id"], p["amount_minor"]) for p in updated["payers"]} == {(a.id, 200_000), (b.id, 100_000)}
    assert {p["user"]["id"] for p in updated["participants"]} == {a.id, c.id}
    assert updated["updated_by"]["id"] == a.id and updated["category"]["id"] == "accommodation"

    # Persisted (a fresh read, as after a browser refresh).
    fresh = client.get(url(trip, f"/{expense['id']}"), headers=b.headers).json()
    assert fresh == {**updated, "can_edit": False, "can_delete": False}  # Bina didn't create it

    history = client.get(url(trip, f"/{expense['id']}/history"), headers=c.headers).json()
    assert [h["action"] for h in history["items"]] == ["expense_updated", "expense_created"]
    changes = history["items"][0]["details"]["changes"]
    assert changes["amount_minor"] == {"old": 200_000, "new": 300_000}
    assert changes["category"] == {"old": "Food & Dining", "new": "Accommodation"}
    assert changes["title"] == {"old": "Dinner at Fisherman's Wharf", "new": "Beach hut"}
    assert changes["expense_time"] == {"old": None, "new": "09:15"}
    assert [p["amount_minor"] for p in changes["payers"]["new"]] == [200_000, 100_000]
    assert changes["participants"]["added"][0]["name"] == "Chirag Viewer"
    assert changes["participants"]["removed"][0]["name"] == "Bina Member"


def test_update_requires_current_version(client, party):
    a = party["admin"]
    expense = created(client, a, party["trip_id"], body(a, [a]))
    path = url(party["trip_id"], f"/{expense['id']}")
    assert client.patch(path, json={"version": 1, "title": "First"}, headers=a.headers).status_code == 200
    assert error(client.patch(path, json={"version": 1, "title": "Second"}, headers=a.headers)) == (409, "expense_modified")
    assert client.patch(path, json={"title": "No version"}, headers=a.headers).status_code == 422
    assert client.get(path, headers=a.headers).json()["title"] == "First"


def test_noop_update_changes_nothing(client, party, db):
    a = party["admin"]
    expense = created(client, a, party["trip_id"], body(a, [a]))
    response = client.patch(
        url(party["trip_id"], f"/{expense['id']}"), json={"version": 1, "title": expense["title"]}, headers=a.headers
    )
    assert response.status_code == 200 and response.json()["version"] == 1
    assert db.scalar(select(func.count(TripActivity.id)).where(TripActivity.action == "expense_updated")) == 0


def test_update_rejects_nulls_for_required_fields(client, party):
    a = party["admin"]
    expense = created(client, a, party["trip_id"], body(a, [a]))
    for field in ("title", "amount_minor", "category_id", "payers"):
        response = client.patch(url(party["trip_id"], f"/{expense['id']}"), json={"version": 1, field: None}, headers=a.headers)
        assert response.status_code == 422, field


def test_split_values_must_follow_amount_change(client, party):
    a, b = party["admin"], party["member"]
    parts = [{"user_id": a.id, "split_value": 600}, {"user_id": b.id, "split_value": 400}]
    expense = created(client, a, party["trip_id"], body(a, [a], amount=1_000, split_type="exact", participants=parts))
    payers = [{"user_id": a.id, "amount_minor": 2_000}]
    response = client.patch(
        url(party["trip_id"], f"/{expense['id']}"), json={"version": 1, "amount_minor": 2_000, "payers": payers}, headers=a.headers
    )
    assert error(response) == (422, "invalid_split")


@pytest.mark.skipif(engine.dialect.name == "sqlite", reason="needs a real multi-connection database (PostgreSQL)")
def test_concurrent_updates_only_one_wins(client, party):
    a = party["admin"]
    expense = created(client, a, party["trip_id"], body(a, [a]))
    path = url(party["trip_id"], f"/{expense['id']}")
    results: list[int] = []
    barrier = threading.Barrier(4)

    def go(i):
        barrier.wait()
        results.append(client.patch(path, json={"version": 1, "title": f"Edit {i}"}, headers=a.headers).status_code)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [200, 409, 409, 409], results
    assert client.get(path, headers=a.headers).json()["version"] == 2


# --- Delete ----------------------------------------------------------------------------------------


def test_soft_delete_hides_expense_but_keeps_history(client, party, db):
    """Scenario 5."""
    a, b = party["admin"], party["member"]
    trip = party["trip_id"]
    keep = created(client, a, trip, body(a, [a, b], amount=50_000))
    gone = created(client, b, trip, body(b, [a, b], amount=70_000, title="Cab"))
    assert client.get(url(trip, "/summary"), headers=a.headers).json()["total_amount_minor"] == 120_000

    assert client.delete(url(trip, f"/{gone['id']}"), headers=b.headers).status_code == 204

    listed = client.get(url(trip), headers=a.headers).json()
    assert [e["id"] for e in listed["items"]] == [keep["id"]] and listed["total"] == 1
    summary = client.get(url(trip, "/summary"), headers=a.headers).json()
    assert summary["total_amount_minor"] == 50_000 and summary["expense_count"] == 1  # excluded from calculations
    assert client.get(url(trip, f"/{gone['id']}"), headers=b.headers).status_code == 404
    assert client.delete(url(trip, f"/{gone['id']}"), headers=a.headers).status_code == 404
    assert client.patch(url(trip, f"/{gone['id']}"), json={"version": 1, "title": "x"}, headers=a.headers).status_code == 404

    # The row and its history remain; admins can review deletions.
    row = db.get(Expense, uuid.UUID(gone["id"]))
    assert row.status == "deleted" and row.deleted_by == uuid.UUID(b.id) and row.deleted_at is not None
    admin_view = client.get(url(trip, f"/{gone['id']}"), headers=a.headers).json()
    assert admin_view["status"] == "deleted" and admin_view["deleted_by"]["id"] == b.id
    assert not admin_view["can_edit"]
    deleted = client.get(url(trip), headers=a.headers, params={"status": "deleted"}).json()
    assert [e["id"] for e in deleted["items"]] == [gone["id"]]
    assert client.get(url(trip), headers=b.headers, params={"status": "deleted"}).status_code == 403
    history = client.get(url(trip, f"/{gone['id']}/history"), headers=a.headers).json()
    assert [h["action"] for h in history["items"]] == ["expense_deleted", "expense_created"]
    assert history["items"][0]["details"]["amount_minor"] == 70_000


# --- Permissions -----------------------------------------------------------------------------------


def test_role_permissions(client, party):
    """Scenario 6."""
    a, b, c = party["admin"], party["member"], party["viewer"]
    trip = party["trip_id"]
    admin_expense = created(client, a, trip, body(a, [a, b]))
    member_expense = created(client, b, trip, body(b, [a, b], title="Snacks"))

    # Viewer: can read, cannot write (even by calling the API directly).
    assert client.get(url(trip), headers=c.headers).json()["total"] == 2
    viewer_view = client.get(url(trip, f"/{admin_expense['id']}"), headers=c.headers).json()
    assert viewer_view["can_edit"] is False and viewer_view["can_delete"] is False
    assert error(create(client, c, trip, body(c, [c]))) == (403, "permission_denied")
    assert client.patch(url(trip, f"/{member_expense['id']}"), json={"version": 1, "title": "x"}, headers=c.headers).status_code == 403
    assert client.delete(url(trip, f"/{member_expense['id']}"), headers=c.headers).status_code == 403

    # Member: own expenses only.
    assert client.patch(url(trip, f"/{admin_expense['id']}"), json={"version": 1, "title": "x"}, headers=b.headers).status_code == 403
    assert client.delete(url(trip, f"/{admin_expense['id']}"), headers=b.headers).status_code == 403
    assert client.patch(url(trip, f"/{member_expense['id']}"), json={"version": 1, "title": "Chips"}, headers=b.headers).status_code == 200

    # Admin: any expense.
    response = client.patch(url(trip, f"/{member_expense['id']}"), json={"version": 2, "title": "Chips & dip"}, headers=a.headers)
    assert response.status_code == 200 and response.json()["updated_by"]["id"] == a.id
    assert client.patch(url(trip, f"/{admin_expense['id']}"), json={"version": 1, "title": "Dinner"}, headers=a.headers).status_code == 200


def test_admin_manages_expense_after_creator_leaves(client, party):
    a, b = party["admin"], party["member"]
    trip = party["trip_id"]
    expense = created(client, b, trip, body(b, [a, b]))
    assert client.post(f"{API}/trips/{trip}/leave", headers=b.headers).status_code == 200

    view = client.get(url(trip, f"/{expense['id']}"), headers=a.headers).json()
    assert view["created_by"]["id"] == b.id and view["can_edit"]
    assert view["payers"][0]["is_active_member"] is False
    # Bina stays on the expense (history), but can't be added to new ones.
    response = client.patch(url(trip, f"/{expense['id']}"), json={"version": 1, "title": "Edited by admin"}, headers=a.headers)
    assert response.status_code == 200, response.text
    assert error(create(client, a, trip, body(b, [a]))) == (422, "invalid_member")
    assert client.get(url(trip), headers=b.headers).status_code == 404  # she lost access


def test_archived_trip_is_read_only(client, party):
    a = party["admin"]
    trip = party["trip_id"]
    expense = created(client, a, trip, body(a, [a]))
    assert client.post(f"{API}/trips/{trip}/archive", headers=a.headers).status_code == 200
    assert error(create(client, a, trip, body(a, [a]))) == (409, "trip_archived")
    assert error(client.patch(url(trip, f"/{expense['id']}"), json={"version": 1, "title": "x"}, headers=a.headers)) == (409, "trip_archived")
    assert error(client.delete(url(trip, f"/{expense['id']}"), headers=a.headers)) == (409, "trip_archived")
    view = client.get(url(trip, f"/{expense['id']}"), headers=a.headers).json()
    assert view["can_edit"] is False


# --- Search, filters, sorting, pagination ----------------------------------------------------------


@pytest.fixture
def ledger(client, party):
    a, b, c = party["admin"], party["member"], party["viewer"]
    trip = party["trip_id"]
    specs = [
        ("Thali lunch", "food_dining", "2030-03-10", 45_000, a, [a, b], a, "Veg and non-veg"),
        ("Hotel night 1", "accommodation", "2030-03-10", 600_000, b, [a, b, c], b, None),
        ("Scooter rental", "transportation", "2030-03-11", 80_000, a, [a, c], a, "Two scooters"),
        ("Parasailing", "activities", "2030-03-12", 250_000, b, [b], b, "Calangute beach"),
        ("Dinner by the sea", "food_dining", "2030-03-12", 120_050, c, [a, b, c], a, "Seafood"),
    ]
    ids = {}
    for title, cat, day, amount, payer, parts, author, notes in specs:
        expense = created(
            client, author, trip,
            body(payer, parts, amount=amount, title=title, category_id=cat, expense_date=day, description=notes),
        )
        ids[title] = expense["id"]
    return ids


def titles(client, party, **params) -> list[str]:
    response = client.get(url(party["trip_id"]), headers=party["viewer"].headers, params=params)
    assert response.status_code == 200, response.text
    return [e["title"] for e in response.json()["items"]]


def test_search(client, party, ledger):
    assert titles(client, party, q="hotel") == ["Hotel night 1"]  # title, case-insensitive
    assert titles(client, party, q="calangute") == ["Parasailing"]  # description
    assert set(titles(client, party, q="bina")) == {"Hotel night 1", "Parasailing"}  # payer name
    assert set(titles(client, party, q="dining")) == {"Thali lunch", "Dinner by the sea"}  # category
    assert titles(client, party, q="100%") == []  # LIKE wildcards are literal
    assert titles(client, party, q="zzz") == []


def test_filters_combine(client, party, ledger):
    a, b = party["admin"], party["member"]
    assert set(titles(client, party, category="food_dining")) == {"Thali lunch", "Dinner by the sea"}
    assert set(titles(client, party, category=["food_dining", "activities"])) == {"Thali lunch", "Dinner by the sea", "Parasailing"}
    assert set(titles(client, party, paid_by=b.id)) == {"Hotel night 1", "Parasailing"}
    assert set(titles(client, party, participant=party["viewer"].id)) == {"Hotel night 1", "Scooter rental", "Dinner by the sea"}
    assert set(titles(client, party, created_by=b.id)) == {"Hotel night 1", "Parasailing"}
    assert set(titles(client, party, date_from="2030-03-11", date_to="2030-03-11")) == {"Scooter rental"}
    assert titles(client, party, category="food_dining", paid_by=a.id, date_from="2030-03-11") == []
    assert titles(client, party, category="food_dining", created_by=a.id, date_from="2030-03-11") == ["Dinner by the sea"]
    assert len(titles(client, party)) == 5  # reset: no filters, full list


def test_sorting(client, party, ledger):
    assert titles(client, party, sort="amount_desc")[0] == "Hotel night 1"
    assert titles(client, party, sort="amount_asc")[0] == "Thali lunch"
    newest = titles(client, party)
    assert newest[0] in {"Parasailing", "Dinner by the sea"} and newest[-1] in {"Thali lunch", "Hotel night 1"}
    assert titles(client, party, sort="oldest") == list(reversed(newest))
    client.patch(
        url(party["trip_id"], f"/{ledger['Thali lunch']}"), json={"version": 1, "title": "Thali lunch!"}, headers=party["admin"].headers
    )
    assert titles(client, party, sort="updated")[0] == "Thali lunch!"


def test_pagination_has_no_gaps_or_duplicates(client, party, ledger):
    seen = []
    for page in (1, 2, 3):
        response = client.get(url(party["trip_id"]), headers=party["admin"].headers, params={"page": page, "page_size": 2})
        data = response.json()
        assert data["total"] == 5 and data["pages"] == 3
        seen += [e["id"] for e in data["items"]]
    assert sorted(seen) == sorted(ledger.values()) and len(seen) == 5
    empty = client.get(url(party["trip_id"]), headers=party["admin"].headers, params={"page": 9, "page_size": 2}).json()
    assert empty["items"] == []


@pytest.mark.parametrize(
    "params",
    [
        {"sort": "random"},
        {"page_size": 500},
        {"page": 0},
        {"paid_by": "nobody"},
        {"date_from": "2030-13-01"},
        {"status": "purged"},
        {"q": "x" * 101},
        {"date_from": "2030-03-12", "date_to": "2030-03-10"},
    ],
)
def test_invalid_query_parameters(client, party, params):
    assert client.get(url(party["trip_id"]), headers=party["admin"].headers, params=params).status_code == 422


def test_summary(client, party, ledger):
    summary = client.get(url(party["trip_id"], "/summary"), headers=party["viewer"].headers).json()
    assert summary["currency"] == "INR"
    assert summary["total_amount_minor"] == 45_000 + 600_000 + 80_000 + 250_000 + 120_050
    assert summary["expense_count"] == 5
    assert summary["contributor_count"] == 3
    assert summary["latest"]["title"] in {"Parasailing", "Dinner by the sea"}
    by_cat = {c["category"]["id"]: (c["total_amount_minor"], c["count"]) for c in summary["by_category"]}
    assert by_cat["food_dining"] == (165_050, 2) and by_cat["accommodation"] == (600_000, 1)
    assert summary["by_category"][0]["category"]["id"] == "accommodation"  # largest first
    assert "balances" not in summary


def test_empty_summary(client, party):
    summary = client.get(url(party["trip_id"], "/summary"), headers=party["admin"].headers).json()
    assert summary == {
        "currency": "INR", "total_amount_minor": 0, "expense_count": 0, "contributor_count": 0, "latest": None, "by_category": [],
    }


def test_expense_events_appear_in_trip_activity(client, party):
    a = party["admin"]
    expense = created(client, a, party["trip_id"], body(a, [a]))
    feed = client.get(f"{API}/trips/{party['trip_id']}/activity", headers=party["viewer"].headers).json()
    entry = feed["items"][0]
    assert entry["action"] == "expense_created" and entry["expense_id"] == expense["id"]
    assert entry["details"]["title"] == expense["title"]
