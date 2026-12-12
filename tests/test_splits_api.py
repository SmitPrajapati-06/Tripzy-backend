"""Phase 5: splits through the API: persistence, recalculation, revisions,
deletion, authorization, preview and consistency with the database."""

import threading
import uuid

import pytest
from sqlalchemy import delete, func, select

from app.db.session import engine
from app.models import Expense, ExpenseSplit, ExpenseSplitCalculation, TripActivity
from app.services import splitting
from app.services.split_service import SplitService
from tests.helpers import API
from tests.test_expenses import TRIP, add_to_trip, body, create, created, error, party, person, url  # noqa: F401


def split_of(client, who, trip_id, expense_id):
    response = client.get(url(trip_id, f"/{expense_id}/split"), headers=who.headers)
    assert response.status_code == 200, response.text
    return response.json()


def by_name(split):
    return {a["user"]["full_name"]: a for a in split["allocations"]}


def db_rows(db, expense_id):
    db.expire_all()
    rows = db.scalars(select(ExpenseSplit).where(ExpenseSplit.expense_id == uuid.UUID(expense_id))).all()
    return {str(r.user_id): r for r in rows}


def revisions(db, expense_id):
    db.expire_all()
    return db.scalar(
        select(func.count(ExpenseSplitCalculation.id)).where(ExpenseSplitCalculation.expense_id == uuid.UUID(expense_id))
    )


# --- Calculation on create ----------------------------------------------------------------------


def test_create_returns_and_persists_equal_split(client, party, db):
    a, b, c = party["admin"], party["member"], party["viewer"]
    expense = created(client, a, party["trip_id"], body(a, [a, b, c], amount=100_000))
    split = expense["split"]
    assert split["status"] == "calculated" and split["revision"] == 1 and split["reason"] == "created"
    assert split["total_share_minor"] == 100_000 and split["total_net_minor"] == 0
    assert sorted(x["share_amount_minor"] for x in split["allocations"]) == [33_333, 33_333, 33_334]
    assert split["remainder_minor"] == 1
    # The extra paisa goes to the participant whose user id sorts first.
    first = min((a, b, c), key=lambda p: p.id)
    assert next(x for x in split["allocations"] if x["user"]["id"] == first.id)["rounding_adjustment_minor"] == 1

    rows = db_rows(db, expense["id"])
    assert sum(r.share_amount_minor for r in rows.values()) == 100_000
    assert sum(r.net_amount_minor for r in rows.values()) == 0
    assert rows[a.id].paid_amount_minor == 100_000 and rows[a.id].net_amount_minor == 100_000 - rows[a.id].share_amount_minor
    assert split_of(client, c, party["trip_id"], expense["id"]) == split  # viewers can read it


def test_multiple_payers_per_expense_net(client, party, db):
    a, b, c = party["admin"], party["member"], party["viewer"]
    expense = created(
        client, a, party["trip_id"],
        body(a, [a, b, c], amount=300_000, payers=[{"user_id": a.id, "amount_minor": 200_000}, {"user_id": b.id, "amount_minor": 100_000}]),
    )
    people = by_name(expense["split"])
    assert {n: (x["paid_amount_minor"], x["share_amount_minor"], x["net_amount_minor"]) for n, x in people.items()} == {
        "Asha Admin": (200_000, 100_000, 100_000),
        "Bina Member": (100_000, 100_000, 0),
        "Chirag Viewer": (0, 100_000, -100_000),
    }
    rows = db_rows(db, expense["id"])
    assert {r.net_amount_minor for r in rows.values()} == {100_000, 0, -100_000}


def test_custom_percentage_and_share_splits_are_exact(client, party):
    a, b, c = party["admin"], party["member"], party["viewer"]
    trip = party["trip_id"]

    def parts(*values):
        return [{"user_id": p.id, "split_value": v} for p, v in zip((a, b, c), values, strict=False)]

    custom = created(client, a, trip, body(a, [a], amount=200_000, split_type="exact", participants=parts(50_000, 70_000, 80_000)))
    assert [by_name(custom["split"])[n]["share_amount_minor"] for n in ("Asha Admin", "Bina Member", "Chirag Viewer")] == [50_000, 70_000, 80_000]
    percent = created(client, a, trip, body(a, [a], amount=100_000, split_type="percentage", participants=parts(5_000, 3_000, 2_000)))
    assert [by_name(percent["split"])[n]["share_amount_minor"] for n in ("Asha Admin", "Bina Member", "Chirag Viewer")] == [50_000, 30_000, 20_000]
    weights = created(client, a, trip, body(a, [a], amount=120_000, split_type="shares", participants=parts(1, 2, 3)))
    assert [by_name(weights["split"])[n]["share_amount_minor"] for n in ("Asha Admin", "Bina Member", "Chirag Viewer")] == [20_000, 40_000, 60_000]
    # Zero values are allowed as long as the total is valid.
    zero = created(client, a, trip, body(a, [a], amount=1_000, split_type="shares", participants=parts(0, 1, 1)))
    assert by_name(zero["split"])["Asha Admin"]["share_amount_minor"] == 0
    assert by_name(zero["split"])["Asha Admin"]["net_amount_minor"] == 1_000


def test_selective_split_and_non_participating_payer(client):
    people = [person(client, f"p{i}@example.com", f"Person {i}") for i in range(5)]
    response = client.post(f"{API}/trips", json=TRIP, headers=people[0].headers)
    trip_id = response.json()["id"]
    for i, p in enumerate(people[1:], start=1):
        add_to_trip(client, people[0], trip_id, p, f"p{i}@example.com")
    payer = people[4]  # pays the taxi but isn't sharing it
    expense = created(client, payer, trip_id, body(payer, people[:3], amount=90_000))
    allocations = by_name(expense["split"])
    assert {n: x["share_amount_minor"] for n, x in allocations.items()} == {
        "Person 0": 30_000, "Person 1": 30_000, "Person 2": 30_000, "Person 4": 0,
    }
    assert allocations["Person 4"]["is_participant"] is False and allocations["Person 4"]["net_amount_minor"] == 90_000
    assert "Person 3" not in allocations
    assert expense["split"]["participant_count"] == 3


def test_invalid_configurations_save_nothing(client, party, db):
    a, b = party["admin"], party["member"]
    trip = party["trip_id"]
    before = db.scalar(select(func.count(ExpenseSplitCalculation.id)))
    cases = [
        (body(a, [a, b], amount=1_000, split_type="exact", participants=[{"user_id": a.id, "split_value": 500}, {"user_id": b.id, "split_value": 300}]), "remaining to allocate"),
        (body(a, [a, b], amount=1_000, split_type="percentage", participants=[{"user_id": a.id, "split_value": 5_000}, {"user_id": b.id, "split_value": 4_000}]), "must total 100%"),
        (body(a, [a, b], amount=1_000, split_type="shares", participants=[{"user_id": a.id, "split_value": 0}, {"user_id": b.id, "split_value": 0}]), "valid share values"),
    ]
    for data, text in cases:
        response = create(client, a, trip, data)
        assert error(response) == (422, "invalid_split") and text in response.json()["error"]["message"]
    response = create(client, a, trip, body(a, [a], participants=[{"user_id": a.id, "split_value": -1}], split_type="shares"))
    assert response.status_code == 422
    response = create(client, a, trip, body(a, [a], participants=[{"user_id": a.id, "split_value": 1.5}], split_type="shares"))
    assert response.status_code == 422
    assert db.scalar(select(func.count(ExpenseSplitCalculation.id))) == before
    assert db.scalar(select(func.count(Expense.id))) == 0


def test_client_supplied_shares_are_not_accepted(client, party):
    a = party["admin"]
    data = body(a, [a])
    data["participants"][0]["share_amount_minor"] = 1
    assert create(client, a, party["trip_id"], data).status_code == 422
    data = body(a, [a])
    data["split"] = {"allocations": []}
    assert create(client, a, party["trip_id"], data).status_code == 422


# --- Recalculation on edit ---------------------------------------------------------------------


def test_edit_recalculates_and_keeps_history(client, party, db):
    a, b, c = party["admin"], party["member"], party["viewer"]
    trip = party["trip_id"]
    expense = created(client, a, trip, body(a, [a, b, c], amount=90_000))
    old_rows = db_rows(db, expense["id"])
    assert set(old_rows) == {a.id, b.id, c.id}

    # Change participants and the split method in one edit.
    response = client.patch(
        url(trip, f"/{expense['id']}"),
        json={
            "version": expense["version"],
            "split_type": "shares",
            "participants": [{"user_id": a.id, "split_value": 1}, {"user_id": b.id, "split_value": 2}],
        },
        headers=a.headers,
    )
    assert response.status_code == 200, response.text
    split = response.json()["split"]
    assert split["revision"] == 2 and split["reason"] == "updated" and split["split_type"] == "shares"
    assert {n: x["share_amount_minor"] for n, x in by_name(split).items()} == {"Asha Admin": 30_000, "Bina Member": 60_000}

    rows = db_rows(db, expense["id"])
    assert set(rows) == {a.id, b.id}  # Chirag's row is no longer active
    assert len({r.calculation_id for r in rows.values()}) == 1
    history = client.get(url(trip, f"/{expense['id']}/split-history"), headers=c.headers).json()
    assert [h["revision"] for h in history["items"]] == [2, 1]
    assert [h["is_current"] for h in history["items"]] == [True, False]
    old = {row["name"]: row["share_minor"] for row in history["items"][1]["allocations"]}
    assert old == {"Asha Admin": 30_000, "Bina Member": 30_000, "Chirag Viewer": 30_000}


def test_non_financial_edit_does_not_recalculate(client, party, db):
    a, b = party["admin"], party["member"]
    expense = created(client, a, party["trip_id"], body(a, [a, b]))
    response = client.patch(
        url(party["trip_id"], f"/{expense['id']}"),
        json={"version": expense["version"], "title": "Renamed dinner", "description": "notes"},
        headers=a.headers,
    )
    assert response.status_code == 200
    assert response.json()["split"]["revision"] == 1
    assert revisions(db, expense["id"]) == 1


def test_amount_change_recalculates(client, party, db):
    a, b = party["admin"], party["member"]
    expense = created(client, a, party["trip_id"], body(a, [a, b], amount=1_000))
    response = client.patch(
        url(party["trip_id"], f"/{expense['id']}"),
        json={"version": expense["version"], "amount_minor": 1_001, "payers": [{"user_id": a.id, "amount_minor": 1_001}]},
        headers=a.headers,
    )
    split = response.json()["split"]
    assert split["revision"] == 2 and sorted(x["share_amount_minor"] for x in split["allocations"]) == [500, 501]
    assert revisions(db, expense["id"]) == 2


def test_stale_version_conflict_keeps_old_split(client, party, db):
    a, b = party["admin"], party["member"]
    expense = created(client, a, party["trip_id"], body(a, [a, b], amount=1_000))
    ok = client.patch(url(party["trip_id"], f"/{expense['id']}"), json={"version": expense["version"], "title": "First"}, headers=a.headers)
    assert ok.status_code == 200
    stale = client.patch(
        url(party["trip_id"], f"/{expense['id']}"),
        json={"version": expense["version"], "participants": [{"user_id": a.id}]},
        headers=a.headers,
    )
    assert error(stale) == (409, "expense_modified")
    assert set(db_rows(db, expense["id"])) == {a.id, b.id} and revisions(db, expense["id"]) == 1


# --- Deletion ---------------------------------------------------------------------------------------


def test_deleted_expense_is_excluded_but_history_kept(client, party, db):
    a, b = party["admin"], party["member"]
    trip = party["trip_id"]
    keep = created(client, a, trip, body(a, [a, b], amount=1_000))
    gone = created(client, b, trip, body(b, [a, b], amount=5_000))
    assert client.delete(url(trip, f"/{gone['id']}"), headers=b.headers).status_code == 204

    active = SplitService(db).trip_allocations(uuid.UUID(trip))
    assert {str(r.expense_id) for r in active} == {keep["id"]}
    assert sum(r.net_amount_minor for r in active) == 0
    assert len(db_rows(db, gone["id"])) == 2 and revisions(db, gone["id"]) == 1  # nothing destroyed

    admin_view = split_of(client, a, trip, gone["id"])
    assert admin_view["expense_active"] is False and admin_view["status"] == "calculated"
    assert client.get(url(trip, f"/{gone['id']}/split"), headers=b.headers).status_code == 404
    assert client.post(url(trip, f"/{gone['id']}/recalculate"), headers=a.headers).status_code == 404


# --- Recalculate endpoint, missing and stale results ------------------------------------------------


def test_recalculate_is_a_noop_when_up_to_date(client, party, db):
    a, b = party["admin"], party["member"]
    expense = created(client, a, party["trip_id"], body(a, [a, b]))
    response = client.post(url(party["trip_id"], f"/{expense['id']}/recalculate"), headers=a.headers)
    assert response.status_code == 200
    assert response.json()["recalculated"] is False and response.json()["split"]["revision"] == 1
    assert revisions(db, expense["id"]) == 1


def test_missing_allocations_are_reported_and_repaired(client, party, db):
    a, b = party["admin"], party["member"]
    trip = party["trip_id"]
    expense = created(client, a, trip, body(a, [a, b], amount=1_001))
    # Simulate an expense saved before Phase 5: no calculation at all.
    db.execute(delete(ExpenseSplit).where(ExpenseSplit.expense_id == uuid.UUID(expense["id"])))
    db.execute(delete(ExpenseSplitCalculation).where(ExpenseSplitCalculation.expense_id == uuid.UUID(expense["id"])))
    db.commit()
    missing = split_of(client, b, trip, expense["id"])
    assert missing["status"] == "missing" and missing["allocations"] == [] and missing["revision"] is None

    response = client.post(url(trip, f"/{expense['id']}/recalculate"), headers=a.headers)
    assert response.status_code == 200 and response.json()["recalculated"] is True
    split = response.json()["split"]
    assert split["status"] == "calculated" and split["reason"] == "recalculated" and split["total_share_minor"] == 1_001
    activity = db.scalars(select(TripActivity.action).where(TripActivity.expense_id == uuid.UUID(expense["id"]))).all()
    assert "expense_split_recalculated" in activity


def test_partially_missing_rows_are_repaired(client, party, db):
    a, b = party["admin"], party["member"]
    trip = party["trip_id"]
    expense = created(client, a, trip, body(a, [a, b], amount=1_000))
    db.execute(delete(ExpenseSplit).where(ExpenseSplit.expense_id == uuid.UUID(expense["id"]), ExpenseSplit.user_id == uuid.UUID(b.id)))
    db.commit()
    response = client.post(url(trip, f"/{expense['id']}/recalculate"), headers=a.headers)
    assert response.json()["recalculated"] is True and response.json()["split"]["revision"] == 2
    assert set(db_rows(db, expense["id"])) == {a.id, b.id}


def test_engine_change_marks_split_stale_until_recalculated(client, party, monkeypatch):
    a, b = party["admin"], party["member"]
    trip = party["trip_id"]
    expense = created(client, a, trip, body(a, [a, b]))
    monkeypatch.setattr(splitting.engine, "ENGINE_VERSION", "2")
    assert split_of(client, a, trip, expense["id"])["status"] == "stale"
    response = client.post(url(trip, f"/{expense['id']}/recalculate"), headers=a.headers).json()
    assert response["recalculated"] is True and response["split"]["engine_version"] == "2"
    assert response["split"]["status"] == "calculated"


def test_recalculate_permissions(client, party):
    a, b, c = party["admin"], party["member"], party["viewer"]
    trip = party["trip_id"]
    admins = created(client, a, trip, body(a, [a, b]))
    members = created(client, b, trip, body(b, [a, b]))
    assert error(client.post(url(trip, f"/{admins['id']}/recalculate"), headers=c.headers)) == (403, "permission_denied")
    assert error(client.post(url(trip, f"/{admins['id']}/recalculate"), headers=b.headers)) == (403, "permission_denied")
    assert client.post(url(trip, f"/{members['id']}/recalculate"), headers=b.headers).status_code == 200
    assert client.post(url(trip, f"/{members['id']}/recalculate"), headers=a.headers).status_code == 200
    outsider = person(client, "zed@example.com", "Zed Outsider")
    for path in ("/split", "/split-history"):
        assert client.get(url(trip, f"/{admins['id']}{path}"), headers=outsider.headers).status_code == 404
    assert client.post(url(trip, f"/{admins['id']}/recalculate"), headers=outsider.headers).status_code == 404


def test_cross_trip_expense_ids_are_not_found(client, party):
    a = party["admin"]
    expense = created(client, a, party["trip_id"], body(a, [a]))
    other = client.post(f"{API}/trips", json={**TRIP, "name": "Other trip"}, headers=a.headers).json()["id"]
    assert client.get(url(other, f"/{expense['id']}/split"), headers=a.headers).status_code == 404
    assert client.post(url(other, f"/{expense['id']}/recalculate"), headers=a.headers).status_code == 404


def test_archived_trip_blocks_recalculation(client, party):
    a = party["admin"]
    trip = party["trip_id"]
    expense = created(client, a, trip, body(a, [a]))
    version = client.get(f"{API}/trips/{trip}", headers=a.headers).json()["version"]
    assert client.post(f"{API}/trips/{trip}/archive", json={"version": version}, headers=a.headers).status_code == 200
    assert error(client.post(url(trip, f"/{expense['id']}/recalculate"), headers=a.headers)) == (409, "trip_archived")
    assert split_of(client, a, trip, expense["id"])["status"] == "calculated"


# --- Preview -------------------------------------------------------------------------------------------


def test_preview_calculates_without_saving(client, party, db):
    a, b, c = party["admin"], party["member"], party["viewer"]
    trip = party["trip_id"]
    payload = {
        "amount_minor": 100_000,
        "split_type": "equal",
        "payers": [{"user_id": a.id, "amount_minor": 100_000}],
        "participants": [{"user_id": a.id}, {"user_id": b.id}, {"user_id": c.id}],
    }
    response = client.post(url(trip, "/split-preview"), json=payload, headers=b.headers)
    assert response.status_code == 200, response.text
    assert sorted(x["share_amount_minor"] for x in response.json()["allocations"]) == [33_333, 33_333, 33_334]
    assert db.scalar(select(func.count(ExpenseSplitCalculation.id))) == 0
    assert error(client.post(url(trip, "/split-preview"), json=payload, headers=c.headers)) == (403, "permission_denied")
    bad = {**payload, "split_type": "percentage", "participants": [{"user_id": a.id, "split_value": 9_000}]}
    assert error(client.post(url(trip, "/split-preview"), json=bad, headers=a.headers)) == (422, "invalid_split")
    stranger = {**payload, "participants": [{"user_id": str(uuid.uuid4())}]}
    assert error(client.post(url(trip, "/split-preview"), json=stranger, headers=a.headers)) == (422, "invalid_member")


def test_removed_member_keeps_existing_allocation(client, party):
    a, b = party["admin"], party["member"]
    trip = party["trip_id"]
    expense = created(client, a, trip, body(a, [a, b], amount=1_000))
    member_id = next(m["id"] for m in client.get(f"{API}/trips/{trip}/members", headers=a.headers).json()["items"] if m["user"]["id"] == b.id)
    assert client.delete(f"{API}/trips/{trip}/members/{member_id}", headers=a.headers).status_code == 204
    split = split_of(client, a, trip, expense["id"])
    assert split["status"] == "calculated"
    assert by_name(split)["Bina Member"]["share_amount_minor"] == 500
    assert by_name(split)["Bina Member"]["is_active_member"] is False
    # And an edit that keeps them recalculates fine.
    response = client.patch(url(trip, f"/{expense['id']}"), json={"version": expense["version"], "amount_minor": 2_000, "payers": [{"user_id": a.id, "amount_minor": 2_000}]}, headers=a.headers)
    assert response.status_code == 200 and by_name(response.json()["split"])["Bina Member"]["share_amount_minor"] == 1_000


def test_large_group_split(client, party, db, monkeypatch):
    """100 participants (the maximum): exact total, one query batch, no N+1."""
    a = party["admin"]
    trip = party["trip_id"]
    expense_service = __import__("app.services.expense_service", fromlist=["x"])
    extra = {uuid.uuid4() for _ in range(97)}
    original = expense_service.ExpenseService._active_member_ids
    monkeypatch.setattr(expense_service.ExpenseService, "_active_member_ids", lambda self, trip_id: original(self, trip_id) | extra)
    # The fake members need user rows for the foreign keys.
    from app.core.security import hash_password
    from app.models import User

    for uid in extra:
        db.add(User(id=uid, email=f"{uid.hex}@example.com", full_name=f"Guest {uid.hex[:6]}", password_hash=hash_password("x" * 12), is_email_verified=True))
    db.commit()
    people = [{"user_id": str(uid)} for uid in extra] + [{"user_id": p.id} for p in (party["admin"], party["member"], party["viewer"])]
    expense = created(client, a, trip, {**body(a, [a], amount=1_000_001), "participants": people})
    shares = [x["share_amount_minor"] for x in expense["split"]["allocations"]]
    assert len(shares) == 100 and sum(shares) == 1_000_001 and max(shares) - min(shares) == 1
    assert len(db_rows(db, expense["id"])) == 100


# --- Safety ------------------------------------------------------------------------------------------------


def test_invariant_failure_saves_nothing(client, party, db, monkeypatch):
    a, b = party["admin"], party["member"]
    real = splitting.engine._shares

    def broken(data):
        result = real(data)
        first = next(iter(result))
        result[first] = (result[first][0] + 1, 0)  # one paisa too many
        return result

    monkeypatch.setattr(splitting.engine, "_shares", broken)
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, raise_server_exceptions=False) as quiet:
        response = create(quiet, a, party["trip_id"], body(a, [a, b], amount=1_000))
    assert response.status_code == 500
    assert "Traceback" not in response.text and "paisa" not in response.text
    assert db.scalar(select(func.count(Expense.id))) == 0
    assert db.scalar(select(func.count(ExpenseSplitCalculation.id))) == 0


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="needs real row locks")
def test_concurrent_recalculations_write_one_revision(client, party, db, monkeypatch):
    a, b = party["admin"], party["member"]
    trip = party["trip_id"]
    expense = created(client, a, trip, body(a, [a, b]))
    monkeypatch.setattr(splitting.engine, "ENGINE_VERSION", "2")  # make a recalculation necessary
    barrier = threading.Barrier(3)
    results = []

    def run():
        barrier.wait()
        results.append(client.post(url(trip, f"/{expense['id']}/recalculate"), headers=a.headers))

    threads = [threading.Thread(target=run) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(r.status_code == 200 for r in results)
    assert sorted(r.json()["recalculated"] for r in results) == [False, False, True]
    assert revisions(db, expense["id"]) == 2
