"""Phase 6: trip balances, settlement suggestions and the settlement lifecycle (API)."""

import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update

from app.db.session import engine
from app.models import ExpenseParticipant, ExpenseSplit, Settlement, TripActivity
from app.services.email_service import memory_outbox
from tests.helpers import API
from tests.test_expenses import TRIP, add_to_trip, body, created, error, person, url

# --- Fixtures and helpers -----------------------------------------------------------------------


@pytest.fixture
def crew(client):
    """A trip with an admin (Asha) and three members (Bina, Chirag, Dev): four sign-ups."""
    asha = person(client, "asha@example.com", "Asha Admin")
    bina = person(client, "bina@example.com", "Bina Member")
    chirag = person(client, "chirag@example.com", "Chirag Member")
    dev = person(client, "dev@example.com", "Dev Member")
    response = client.post(f"{API}/trips", json=TRIP, headers=asha.headers)
    assert response.status_code == 201, response.text
    trip_id = response.json()["id"]
    for who, email in ((bina, "bina@example.com"), (chirag, "chirag@example.com"), (dev, "dev@example.com")):
        add_to_trip(client, asha, trip_id, who, email)
    return {"trip_id": trip_id, "a": asha, "b": bina, "c": chirag, "d": dev}


def spend(client, crew, payer, people, amount: int) -> dict:
    return created(client, payer, crew["trip_id"], body(payer, people, amount=amount))


def balances(client, who, trip_id: str) -> dict:
    response = client.get(f"{API}/trips/{trip_id}/balances", headers=who.headers)
    assert response.status_code == 200, response.text
    return response.json()


def adjusted(client, who, trip_id: str) -> dict[str, int]:
    return {m["user"]["id"]: m["adjusted_minor"] for m in balances(client, who, trip_id)["members"]}


def suggestions(client, who, trip_id: str):
    return client.get(f"{API}/trips/{trip_id}/settlement-recommendations", headers=who.headers)


def surl(trip_id: str, suffix: str = "") -> str:
    return f"{API}/trips/{trip_id}/settlements{suffix}"


def settle(client, who, trip_id: str, payer, receiver, amount: int, *, key: str | None = None, **extra):
    data = {"payer_id": payer.id, "receiver_id": receiver.id, "amount_minor": amount, "payment_method": "upi"}
    data.update(extra)
    headers = dict(who.headers)
    if key:
        headers["Idempotency-Key"] = key
    return client.post(surl(trip_id), json=data, headers=headers)


def settled(client, who, trip_id, payer, receiver, amount, **extra) -> dict:
    response = settle(client, who, trip_id, payer, receiver, amount, **extra)
    assert response.status_code == 201, response.text
    return response.json()


def act(client, who, trip_id: str, sid: str, action: str, payload: dict | None = None):
    return client.post(surl(trip_id, f"/{sid}/{action}"), json=payload, headers=who.headers)


def mails_to(email: str) -> list:
    return [m for m in memory_outbox if m.to == email]


@pytest.fixture
def owing(client, crew):
    """Asha paid ₹1,000 for herself and Bina: Bina owes Asha ₹500."""
    spend(client, crew, crew["a"], [crew["a"], crew["b"]], 100_000)
    return crew


# --- Balances -----------------------------------------------------------------------------------


def test_new_trip_everyone_is_settled(client, crew):
    data = balances(client, crew["b"], crew["trip_id"])
    assert data["integrity"] == {"ok": True, "checked_expenses": 0, "issues": []}
    assert data["summary"]["all_settled"] is True and data["summary"]["outstanding_minor"] == 0
    assert len(data["members"]) == 4
    assert {m["status"] for m in data["members"]} == {"settled"}
    assert data["my_balance"]["user"]["id"] == crew["b"].id
    response = suggestions(client, crew["b"], crew["trip_id"])
    assert response.status_code == 200 and response.json()["items"] == [] and response.json()["all_settled"]


def test_spec_four_member_example_uses_persisted_allocations(client, crew, db):
    a, b, c, d = crew["a"], crew["b"], crew["c"], crew["d"]
    spend(client, crew, a, [a, b, c, d], 200_000)  # E1 ₹2,000 for ABCD: 500 each
    spend(client, crew, b, [a, b, c], 120_000)  # E2 ₹1,200 for ABC: 400 each
    e3 = spend(client, crew, c, [a, c, d], 80_000)  # E3 ₹800 for ACD: 266.67 / 266.67 / 266.66
    e4 = spend(client, crew, d, [a, b, d], 200_000)  # E4 ₹2,000 for ABD: 666.67 / 666.67 / 666.66

    # Independent expectation: the extra paisa goes to the lowest user ids (engine tie-break).
    def thirds(amount, people):
        base, extra = divmod(amount, 3)
        ranked = sorted(people, key=lambda p: p.id)
        return {p.id: base + (1 if i < extra else 0) for i, p in enumerate(ranked)}

    share = {p.id: 0 for p in (a, b, c, d)}
    for p in (a, b, c, d):
        share[p.id] += 50_000
    for p in (a, b, c):
        share[p.id] += 40_000
    for uid, s in thirds(80_000, [a, c, d]).items():
        share[uid] += s
    for uid, s in thirds(200_000, [a, b, d]).items():
        share[uid] += s
    paid = {a.id: 200_000, b.id: 120_000, c.id: 80_000, d.id: 200_000}
    expected = {uid: paid[uid] - share[uid] for uid in share}

    # The persisted split rows agree with the independent calculation...
    persisted = dict(
        db.execute(
            select(ExpenseSplit.user_id, func.sum(ExpenseSplit.net_amount_minor)).group_by(ExpenseSplit.user_id)
        ).all()
    )
    assert {str(k): v for k, v in persisted.items()} == expected
    e3_shares = sorted(
        db.scalars(select(ExpenseSplit.share_amount_minor).where(ExpenseSplit.expense_id == uuid.UUID(e3["id"])))
    )
    assert e3_shares == [26_666, 26_667, 26_667]  # the spec's "₹400 each" would not add up to ₹800
    assert sum(db.scalars(select(ExpenseSplit.share_amount_minor).where(ExpenseSplit.expense_id == uuid.UUID(e4["id"])))) == 200_000

    # ...and the API returns exactly those balances.
    data = balances(client, b, crew["trip_id"])
    got = {m["user"]["id"]: m for m in data["members"]}
    assert {uid: m["adjusted_minor"] for uid, m in got.items()} == expected
    assert sum(expected.values()) == 0
    assert got[a.id]["paid_minor"] == 200_000 and got[a.id]["share_minor"] == share[a.id]
    assert got[a.id]["status"] == "gets_back" and got[b.id]["status"] == "owes"
    assert data["summary"]["total_expenses_minor"] == 600_000 and data["summary"]["expense_count"] == 4
    assert data["summary"]["outstanding_minor"] == -sum(v for v in expected.values() if v < 0)
    assert data["integrity"]["ok"] is True and data["integrity"]["checked_expenses"] == 4

    # Approximate shape from the spec: A ≈ +166.67, B ≈ -366.67, C ≈ -366.67, D ≈ +566.67.
    assert abs(expected[a.id] - 16_667) <= 1 and abs(expected[b.id] + 36_667) <= 1
    assert abs(expected[c.id] + 36_667) <= 1 and abs(expected[d.id] - 56_667) <= 1

    plan = suggestions(client, a, crew["trip_id"]).json()["items"]
    assert 1 <= len(plan) <= 3  # 2 debtors + 2 creditors - 1
    remaining = dict(expected)
    for item in plan:
        assert item["amount_minor"] > 0 and item["status"] == "open"
        remaining[item["payer"]["id"]] += item["amount_minor"]
        remaining[item["receiver"]["id"]] -= item["amount_minor"]
    assert set(remaining.values()) == {0}

    # Following the plan (report + confirm each payment) settles the trip.
    who = {p.id: p for p in (a, b, c, d)}
    for item in plan:
        payer, receiver = who[item["payer"]["id"]], who[item["receiver"]["id"]]
        s = settled(client, payer, crew["trip_id"], payer, receiver, item["amount_minor"])
        assert act(client, receiver, crew["trip_id"], s["id"], "confirm").status_code == 200
    final = balances(client, a, crew["trip_id"])
    assert final["summary"]["all_settled"] is True
    assert {m["status"] for m in final["members"]} == {"settled"}
    assert suggestions(client, a, crew["trip_id"]).json()["items"] == []


def test_deleted_expenses_dont_count(client, owing):
    a, b = owing["a"], owing["b"]
    extra = spend(client, owing, b, [a, b], 40_000)
    assert adjusted(client, a, owing["trip_id"])[b.id] == -50_000 + 20_000
    assert client.delete(url(owing["trip_id"], f"/{extra['id']}"), headers=b.headers).status_code == 204
    assert adjusted(client, a, owing["trip_id"])[b.id] == -50_000


# --- Lifecycle ------------------------------------------------------------------------------------


def test_report_confirm_flow_changes_balances_only_on_confirmation(client, owing, db):
    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    memory_outbox.clear()
    s = settled(client, b, trip, b, a, 30_000, reference="UPI-REF-123", note="Dinner share")
    assert s["status"] == "pending" and s["display_status"] == "pending"
    assert s["created_by"]["id"] == b.id and s["recorded_by_receiver"] is False
    assert s["can_cancel"] is True and s["can_confirm"] is False
    assert s["reference"] == "UPI-REF-123" and s["currency"] == "INR"

    data = balances(client, a, trip)
    mine = {m["user"]["id"]: m for m in data["members"]}
    assert mine[b.id]["adjusted_minor"] == -50_000  # pending: no change
    assert mine[b.id]["pending_outgoing_minor"] == 30_000 and mine[a.id]["pending_incoming_minor"] == 30_000
    assert data["summary"]["pending_count"] == 1 and data["summary"]["pending_minor"] == 30_000
    plan = suggestions(client, a, trip).json()["items"]
    assert plan == [plan[0]] and plan[0]["status"] == "partly_reported" and plan[0]["remaining_minor"] == 20_000

    [notice] = mails_to("asha@example.com")
    assert "says they paid you ₹300.00" in notice.subject and f"/trips/{trip}/settlements" in notice.text
    assert "doesn't move money" in notice.text

    as_receiver = client.get(surl(trip, f"/{s['id']}"), headers=a.headers).json()
    assert as_receiver["can_confirm"] and as_receiver["can_reject"]
    assert as_receiver["can_cancel"]  # Asha is also a trip admin (admins may cancel pending payments)
    listing = client.get(surl(trip), headers=a.headers).json()
    assert listing["awaiting_my_confirmation"] == 1

    response = act(client, a, trip, s["id"], "confirm")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "confirmed" and response.json()["confirmed_by"]["id"] == a.id
    after = {m["user"]["id"]: m for m in balances(client, a, trip)["members"]}
    assert after[b.id]["adjusted_minor"] == -20_000 and after[a.id]["adjusted_minor"] == 20_000
    assert after[b.id]["settlements_paid_minor"] == 30_000 and after[a.id]["settlements_received_minor"] == 30_000
    assert any("confirmed your payment" in m.subject for m in mails_to("bina@example.com"))

    actions = list(db.scalars(select(TripActivity.action).where(TripActivity.settlement_id == uuid.UUID(s["id"]))))
    assert sorted(actions) == ["settlement_confirmed", "settlement_reported"]
    feed = client.get(f"{API}/trips/{trip}/activity", headers=a.headers).json()["items"]
    assert feed[0]["action"] == "settlement_confirmed" and feed[0]["settlement_id"] == s["id"]


def test_only_the_receiver_can_confirm(client, owing):
    a, b, c, trip = owing["a"], owing["b"], owing["c"], owing["trip_id"]
    spend(client, owing, b, [b, c], 200_000)  # Chirag owes Bina ₹1,000; Bina is owed ₹500 overall
    s = settled(client, c, trip, c, b, 10_000)
    payer = act(client, c, trip, s["id"], "confirm")
    assert error(payer) == (403, "permission_denied") and "you reported" in payer.json()["error"]["message"]
    assert error(act(client, a, trip, s["id"], "confirm")) == (403, "permission_denied")  # admin can't confirm for Bina
    assert error(act(client, owing["d"], trip, s["id"], "confirm")) == (403, "permission_denied")
    assert act(client, b, trip, s["id"], "confirm").status_code == 200
    second = act(client, b, trip, s["id"], "confirm")
    assert error(second) == (409, "settlement_not_pending") and "already confirmed" in second.json()["error"]["message"]


def test_reject_keeps_the_record_with_a_reason(client, owing, db):
    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    s = settled(client, b, trip, b, a, 50_000)
    assert error(act(client, a, trip, s["id"], "reject", {"reason": " "})) == (422, "validation_error")
    assert error(act(client, a, trip, s["id"], "reject", {})) == (422, "validation_error")
    response = act(client, a, trip, s["id"], "reject", {"reason": "Not in my account yet"})
    assert response.status_code == 200
    rejected = response.json()
    assert rejected["status"] == "rejected" and rejected["rejection_reason"] == "Not in my account yet"
    assert rejected["rejected_by"]["id"] == a.id
    assert adjusted(client, a, trip)[b.id] == -50_000
    assert error(act(client, a, trip, s["id"], "confirm")) == (409, "settlement_not_pending")
    assert db.scalar(select(func.count(Settlement.id))) == 1  # never deleted
    assert any("didn't confirm" in m.subject and "Not in my account yet" in m.text for m in mails_to("bina@example.com"))


def test_cancel_pending_by_payer_or_admin_not_by_receiver(client, owing):
    a, b, c, trip = owing["a"], owing["b"], owing["c"], owing["trip_id"]
    spend(client, owing, b, [b, c], 200_000)  # Chirag owes Bina ₹1,000; Bina is owed ₹500 overall
    first = settled(client, c, trip, c, b, 5_000)
    receiver = act(client, b, trip, first["id"], "cancel")
    assert error(receiver) == (403, "permission_denied") and "Reject it instead" in receiver.json()["error"]["message"]
    assert error(act(client, owing["d"], trip, first["id"], "cancel")) == (403, "permission_denied")
    own = act(client, c, trip, first["id"], "cancel", {"reason": "Wrong amount"})
    assert own.status_code == 200 and own.json()["status"] == "cancelled"
    assert own.json()["cancellation_reason"] == "Wrong amount" and own.json()["display_status"] == "cancelled"

    second = settled(client, c, trip, c, b, 5_000)
    by_admin = client.post(surl(trip, f"/{second['id']}/cancel"), headers=a.headers)  # no body at all
    assert by_admin.status_code == 200 and by_admin.json()["cancelled_by"]["id"] == a.id
    assert error(act(client, c, trip, second["id"], "cancel")) == (409, "settlement_not_pending")


def test_receiver_records_a_payment_confirmed_at_once_and_can_reverse_it(client, owing, db):
    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    memory_outbox.clear()
    s = settled(client, a, trip, b, a, 50_000, payment_method="cash")
    assert s["status"] == "confirmed" and s["recorded_by_receiver"] is True and s["confirmed_by"]["id"] == a.id
    assert s["can_reverse"] is True
    assert adjusted(client, a, trip)[b.id] == 0
    assert balances(client, a, trip)["summary"]["all_settled"] is True
    assert any("recorded your payment" in m.subject for m in mails_to("bina@example.com"))
    assert mails_to("asha@example.com") == []  # the actor isn't notified about their own action

    assert error(act(client, b, trip, s["id"], "cancel", {"reason": "oops"})) == (403, "permission_denied")
    assert error(act(client, a, trip, s["id"], "cancel")) == (422, "validation_error")  # reason required
    reversed_ = act(client, a, trip, s["id"], "cancel", {"reason": "Counted twice"})
    assert reversed_.status_code == 200
    assert reversed_.json()["display_status"] == "reversed" and reversed_.json()["confirmed_at"] is not None
    assert adjusted(client, a, trip)[b.id] == -50_000
    assert error(act(client, a, trip, s["id"], "cancel", {"reason": "again"})) == (409, "settlement_not_pending")
    actions = sorted(db.scalars(select(TripActivity.action).where(TripActivity.settlement_id.is_not(None))))
    assert actions == ["settlement_recorded", "settlement_reversed"]


def test_nobody_records_payments_between_two_other_people(client, owing):
    a, b, c, trip = owing["a"], owing["b"], owing["c"], owing["trip_id"]
    response = settle(client, a, trip, b, c, 1_000)  # admin included
    assert error(response) == (403, "permission_denied")
    response = settle(client, c, trip, b, a, 1_000)
    assert error(response) == (403, "permission_denied")


# --- Limits and validation ---------------------------------------------------------------------------


def test_amount_cannot_exceed_what_is_outstanding(client, owing):
    a, b, c, trip = owing["a"], owing["b"], owing["c"], owing["trip_id"]
    too_much = settle(client, b, trip, b, a, 50_001)
    assert error(too_much) == (422, "amount_exceeds_balance")
    assert "₹500.00" in too_much.json()["error"]["message"]
    settled(client, b, trip, b, a, 30_000)  # pending counts towards the limit
    assert error(settle(client, b, trip, b, a, 20_001)) == (422, "amount_exceeds_balance")
    settled(client, b, trip, b, a, 20_000)
    assert error(settle(client, b, trip, b, a, 1)) == (422, "payer_not_owing")
    # Asha owes nobody and Chirag isn't owed anything.
    assert error(settle(client, a, trip, a, b, 100)) == (422, "payer_not_owing")
    spend(client, owing, c, [c, owing["d"]], 10_000)
    dev = owing["d"]  # owes Chirag ₹50; Bina isn't owed anything
    assert error(settle(client, dev, trip, dev, b, 100)) == (422, "receiver_not_owed")


@pytest.mark.parametrize(
    "change",
    [
        {"amount_minor": 0},
        {"amount_minor": -100},
        {"amount_minor": 100.5},
        {"amount_minor": "100"},
        {"amount_minor": True},
        {"payment_method": "crypto"},
        {"reference": "x" * 101},
        {"note": "n" * 501},
        {"currency": "USD"},
        {"balance_minor": 5},  # unknown fields are refused
    ],
)
def test_invalid_payments_are_rejected(client, owing, change, db):
    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    response = settle(client, b, trip, b, a, 10_000, **change)
    assert response.status_code == 422, response.text
    assert db.scalar(select(func.count(Settlement.id))) == 0


def test_payer_and_receiver_must_differ_and_be_on_the_trip(client, owing):
    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    assert error(settle(client, b, trip, b, b, 100)) == (422, "validation_error")
    stranger = type("P", (), {"id": str(uuid.uuid4())})()
    assert error(settle(client, b, trip, b, stranger, 100)) == (422, "validation_error")


def test_idempotency_key_never_records_twice(client, owing, db):
    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    memory_outbox.clear()
    first = settle(client, b, trip, b, a, 10_000, key="pay-asha-0001")
    again = settle(client, b, trip, b, a, 10_000, key="pay-asha-0001")
    assert first.status_code == 201 and again.status_code == 200
    assert first.json()["id"] == again.json()["id"]
    assert db.scalar(select(func.count(Settlement.id))) == 1
    assert len(mails_to("asha@example.com")) == 1  # no duplicate notification


# --- Roles, isolation and archived trips ---------------------------------------------------------------


def test_viewer_is_read_only_and_cant_be_asked_to_confirm(client, owing):
    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    viewer = person(client, "vani@example.com", "Vani Viewer")
    add_to_trip(client, a, trip, viewer, "vani@example.com", role="viewer")
    assert balances(client, viewer, trip)["summary"]["outstanding_minor"] == 50_000
    assert suggestions(client, viewer, trip).status_code == 200
    s = settled(client, b, trip, b, a, 10_000)
    assert client.get(surl(trip), headers=viewer.headers).json()["total"] == 1
    seen = client.get(surl(trip, f"/{s['id']}"), headers=viewer.headers).json()
    assert not any(seen[k] for k in ("can_confirm", "can_reject", "can_cancel", "can_reverse"))
    assert error(settle(client, viewer, trip, viewer, a, 100)) == (403, "permission_denied")
    assert error(act(client, viewer, trip, s["id"], "cancel")) == (403, "permission_denied")
    # The viewer shares an expense with Bina, then Bina tries to pay the viewer.
    created(client, a, trip, body(viewer, [viewer, b], amount=10_000))
    response = settle(client, b, trip, b, viewer, 1_000)
    assert error(response) == (422, "validation_error") and "viewer" in response.json()["error"]["message"]
    assert settle(client, viewer, trip, b, viewer, 1_000).status_code == 403  # viewers can't record either


def test_other_trips_and_non_members_see_nothing(client, owing):
    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    s = settled(client, b, trip, b, a, 10_000)
    other = client.post(f"{API}/trips", json={**TRIP, "name": "Other"}, headers=a.headers).json()["id"]
    assert error(client.get(surl(other, f"/{s['id']}"), headers=a.headers)) == (404, "settlement_not_found")
    assert error(act(client, a, other, s["id"], "confirm")) == (404, "settlement_not_found")
    assert client.get(surl(other), headers=a.headers).json()["total"] == 0
    outsider = owing["d"]
    assert client.post(f"{API}/trips/{trip}/leave", headers=outsider.headers).status_code == 200
    for response in (
        client.get(f"{API}/trips/{trip}/balances", headers=outsider.headers),
        suggestions(client, outsider, trip),
        client.get(surl(trip), headers=outsider.headers),
        client.get(surl(trip, f"/{s['id']}"), headers=outsider.headers),
    ):
        assert response.status_code == 404


def test_former_members_keep_their_balance_and_can_be_recorded_by_the_receiver(client, owing):
    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    assert client.post(f"{API}/trips/{trip}/leave", headers=b.headers).status_code == 200
    data = balances(client, a, trip)
    former = next(m for m in data["members"] if m["user"]["id"] == b.id)
    assert former["is_active_member"] is False and former["role"] is None and former["adjusted_minor"] == -50_000
    plan = suggestions(client, a, trip).json()["items"]
    assert plan[0]["payer_is_active_member"] is False
    s = settled(client, a, trip, b, a, 50_000, payment_method="cash")  # the receiver records it
    assert s["status"] == "confirmed"
    assert balances(client, a, trip)["summary"]["all_settled"] is True


def test_archived_trip_is_read_only(client, owing):
    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    s = settled(client, b, trip, b, a, 10_000)
    assert client.post(f"{API}/trips/{trip}/archive", headers=a.headers).status_code == 200
    assert error(settle(client, b, trip, b, a, 1_000)) == (409, "trip_archived")
    assert error(act(client, a, trip, s["id"], "confirm")) == (409, "trip_archived")
    assert balances(client, a, trip)["summary"]["pending_count"] == 1
    assert client.get(surl(trip, f"/{s['id']}"), headers=a.headers).json()["can_confirm"] is False


# --- Integrity ----------------------------------------------------------------------------------------


def test_corrupted_split_is_reported_never_silently_fixed(client, owing, db):
    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    expense_id = db.scalar(select(ExpenseSplit.expense_id).limit(1))
    db.execute(
        update(ExpenseSplit)
        .where(ExpenseSplit.expense_id == expense_id, ExpenseSplit.user_id == uuid.UUID(b.id))
        .values(share_amount_minor=40_000, net_amount_minor=-40_000)
    )
    db.commit()
    data = balances(client, a, trip)
    assert data["integrity"]["ok"] is False
    assert [i["code"] for i in data["integrity"]["issues"]] == ["split_totals_mismatch", "balances_unbalanced"]
    assert data["integrity"]["issues"][0]["expense_id"] == str(expense_id)
    assert error(suggestions(client, a, trip)) == (409, "balances_inconsistent")
    assert error(settle(client, b, trip, b, a, 1_000)) == (409, "balances_inconsistent")
    # Reconcile: recalculating the expense rewrites its split rows from the saved configuration.
    response = client.post(url(trip, f"/{expense_id}/recalculate"), headers=a.headers)
    assert response.status_code == 200 and response.json()["recalculated"] is True
    assert balances(client, a, trip)["integrity"]["ok"] is True
    assert adjusted(client, a, trip)[b.id] == -50_000


def test_stale_and_missing_splits_are_reported(client, owing, db):
    a, b, c, trip = owing["a"], owing["b"], owing["c"], owing["trip_id"]
    expense_id = db.scalar(select(ExpenseSplit.expense_id).limit(1))
    db.add(ExpenseParticipant(expense_id=expense_id, user_id=uuid.UUID(c.id)))  # config changed behind the split
    db.commit()
    codes = [i["code"] for i in balances(client, a, trip)["integrity"]["issues"]]
    assert codes == ["split_stale"]
    db.execute(ExpenseSplit.__table__.delete().where(ExpenseSplit.expense_id == expense_id))
    db.commit()
    codes = [i["code"] for i in balances(client, a, trip)["integrity"]["issues"]]
    assert codes == ["split_missing"]


# --- History ------------------------------------------------------------------------------------------


def test_history_search_filters_sort_and_pagination(client, owing, db):
    a, b, c, trip = owing["a"], owing["b"], owing["c"], owing["trip_id"]
    spend(client, owing, a, [a, c], 100_000)  # Chirag owes Asha ₹500 too
    one = settled(client, b, trip, b, a, 10_000, reference="UTR-ALPHA")
    two = settled(client, c, trip, c, a, 30_000, note="cab money")
    three = settled(client, b, trip, b, a, 20_000)
    assert act(client, a, trip, one["id"], "confirm").status_code == 200
    assert act(client, a, trip, three["id"], "reject", {"reason": "Not received"}).status_code == 200

    def ids(**params):
        response = client.get(surl(trip), params=params, headers=a.headers)
        assert response.status_code == 200, response.text
        return [s["id"] for s in response.json()["items"]]

    assert ids() == [three["id"], two["id"], one["id"]]
    assert ids(sort="oldest") == [one["id"], two["id"], three["id"]]
    assert ids(sort="amount_desc") == [two["id"], three["id"], one["id"]]
    assert ids(status="pending") == [two["id"]]
    assert ids(status=["confirmed", "rejected"]) == [three["id"], one["id"]]
    assert ids(member_id=c.id) == [two["id"]]
    assert ids(payer_id=b.id, sort="oldest") == [one["id"], three["id"]]
    assert ids(q="alpha") == [one["id"]]
    assert ids(q="CAB") == [two["id"]]
    assert ids(q="chirag") == [two["id"]]
    assert ids(q="100%") == []  # LIKE wildcards are escaped
    today = datetime.now(UTC).date()
    assert len(ids(date_from=today.isoformat(), date_to=today.isoformat())) == 3
    assert ids(date_from=(today + timedelta(days=1)).isoformat()) == []
    page = client.get(surl(trip), params={"page_size": 2, "page": 2}, headers=a.headers).json()
    assert page["total"] == 3 and page["pages"] == 2 and [s["id"] for s in page["items"]] == [one["id"]]
    assert client.get(surl(trip), params={"status": "lost"}, headers=a.headers).status_code == 422
    assert client.get(surl(trip), params={"page_size": 101}, headers=a.headers).status_code == 422


# --- Concurrency (PostgreSQL row locks) -------------------------------------------------------------


def _race(n: int, call) -> list:
    barrier = threading.Barrier(n)
    results = []

    def run(i):
        barrier.wait()
        results.append(call(i))

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="needs real row locks")
def test_concurrent_confirm_and_cancel_only_one_wins(client, owing, db):
    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    s = settled(client, b, trip, b, a, 10_000)
    results = _race(4, lambda i: act(client, a, trip, s["id"], "confirm") if i % 2 == 0 else act(client, b, trip, s["id"], "cancel"))
    codes = sorted(r.status_code for r in results)
    # Exactly one action wins. The losers see "not pending" (409); a payer's cancel that loses
    # to the confirmation becomes a reversal attempt, which only the receiver may make (403).
    assert codes.count(200) == 1 and set(codes) <= {200, 403, 409}, [r.text for r in results]
    final = db.scalar(select(Settlement.status).where(Settlement.id == uuid.UUID(s["id"])))
    winner = next(r for r in results if r.status_code == 200).json()["status"]
    assert final == winner
    assert db.scalar(select(func.count(TripActivity.id)).where(TripActivity.settlement_id == uuid.UUID(s["id"]))) == 2


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="needs real row locks")
def test_concurrent_reports_cannot_overshoot_the_balance(client, owing, db):
    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    results = _race(3, lambda i: settle(client, b, trip, b, a, 30_000))  # only one ₹300 fits in ₹500
    assert sorted(r.status_code for r in results) == [201, 422, 422]
    same_key = _race(3, lambda i: settle(client, b, trip, b, a, 10_000, key="race-key-0001"))
    assert sorted(r.status_code for r in same_key) == [200, 200, 201]
    assert len({r.json()["id"] for r in same_key}) == 1
    assert db.scalar(select(func.count(Settlement.id))) == 2


def test_reconcile_script_reports_then_repairs_from_saved_configuration(client, owing, db, capsys):
    from app.scripts import reconcile_balances

    a, b, trip = owing["a"], owing["b"], owing["trip_id"]
    s = settled(client, b, trip, b, a, 10_000)
    db.execute(
        update(ExpenseSplit).where(ExpenseSplit.user_id == uuid.UUID(b.id)).values(share_amount_minor=1, net_amount_minor=-1)
    )
    db.commit()
    assert reconcile_balances.main([]) == 0
    out = capsys.readouterr().out
    assert "split_totals_mismatch" in out and "Trips with problems: 1" in out
    assert balances(client, a, trip)["integrity"]["ok"] is False  # the dry run changed nothing

    assert reconcile_balances.main(["--apply", "--trip", trip]) == 0
    assert "Splits recalculated: 1" in capsys.readouterr().out
    assert balances(client, a, trip)["integrity"]["ok"] is True
    assert adjusted(client, a, trip)[b.id] == -50_000
    status = db.scalar(select(Settlement.status).where(Settlement.id == uuid.UUID(s["id"])))
    assert status == "pending"  # settlements are never touched
