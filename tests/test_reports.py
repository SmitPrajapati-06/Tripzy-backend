"""Phase 9: reports — calculations, filters, access, CSV and PDF exports."""

import csv
import io
import threading
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from pypdf import PdfReader
from sqlalchemy import event, func, select, update

from app.db.session import SessionLocal, engine
from app.models import Expense, ExpenseSplit, Trip, User
from app.services import report_csv, report_pdf, report_service
from app.services.report_service import (
    ReportFilterInvalid,
    ReportQuery,
    ReportService,
    build_budget,
    build_trend,
    percentages,
    resolve_period,
    rounded_average,
    to_minor,
)
from tests.helpers import API
from tests.test_expenses import add_to_trip, body, create, created, error, person, url
from tests.test_settlements_api import act, balances, settle, settled

TODAY = datetime.now(UTC).date()
TRIP = {
    "name": "Goa Getaway",
    "destination": "Goa, India",
    "cover_id": "cover-beach",
    "start_date": (TODAY - timedelta(days=20)).isoformat(),
    "end_date": (TODAY + timedelta(days=5)).isoformat(),
    "estimated_budget": "10000.00",
}
REPORTS = ["overview", "summary", "categories", "members", "trends", "budget", "top-expenses", "export/csv", "export/pdf"]


def ago(days: int) -> str:
    return (TODAY - timedelta(days=days)).isoformat()


@pytest.fixture
def party(client):
    """An admin (Asha), a member (Bina), a viewer (Chirag) and someone else (Eve)."""
    asha = person(client, "asha@example.com", "Asha Admin")
    bina = person(client, "bina@example.com", "Bina Member")
    chirag = person(client, "chirag@example.com", "Chirag Viewer")
    eve = person(client, "eve@example.com", "Eve Stranger")
    response = client.post(f"{API}/trips", json=TRIP, headers=asha.headers)
    assert response.status_code == 201, response.text
    trip_id = response.json()["id"]
    add_to_trip(client, asha, trip_id, bina, "bina@example.com")
    add_to_trip(client, asha, trip_id, chirag, "chirag@example.com", role="viewer")
    return {"trip_id": trip_id, "a": asha, "b": bina, "c": chirag, "e": eve}


@pytest.fixture
def spent(client, party):
    """Every split type, one and several payers, on different days:

    hotel   5,000.00  10 days ago  Asha 3,000 + Bina 2,000   equally by three
    dinner  1,000.00   3 days ago  Asha                      25% Asha, 75% Bina
    taxi      333.33   3 days ago  Bina                      2 shares Asha, 1 share Chirag
    snacks    100.00   today       Bina                      exactly 40 Bina, 60 Chirag
    (and one deleted expense of 9,999.00)
    """
    a, b, c, trip = party["a"], party["b"], party["c"], party["trip_id"]

    def part(who, value):
        return {"user_id": who.id, "split_value": value}

    out = {
        "hotel": created(client, a, trip, body(
            a, [a, b, c], 500_000, title="Hotel", category_id="accommodation", expense_date=ago(10),
            payers=[{"user_id": a.id, "amount_minor": 300_000}, {"user_id": b.id, "amount_minor": 200_000}],
        )),
        "dinner": created(client, a, trip, body(
            a, [], 100_000, title="Dinner", expense_date=ago(3), split_type="percentage",
            participants=[part(a, 2500), part(b, 7500)],
        )),
        "taxi": created(client, b, trip, body(
            b, [], 33_333, title="Taxi", category_id="transportation", expense_date=ago(3), split_type="shares",
            participants=[part(a, 2), part(c, 1)],
        )),
        "snacks": created(client, b, trip, body(
            b, [], 10_000, title="Snacks", expense_date=ago(0), split_type="exact", participants=[part(b, 4_000), part(c, 6_000)],
        )),
    }
    gone = created(client, a, trip, body(a, [a, b], 999_900, title="Mistake", category_id="shopping"))
    assert client.delete(url(trip, f"/{gone['id']}"), headers=a.headers).status_code == 204
    return {**party, **out}


TOTAL = 643_333


def get(client, who, trip_id, report="overview", /, **params):
    return client.get(f"{API}/trips/{trip_id}/reports/{report}", params=params, headers=who.headers)


def ok(client, who, trip_id, report="overview", /, **params) -> dict:
    response = get(client, who, trip_id, report, **params)
    assert response.status_code == 200, response.text
    return response.json()


def by_name(members: list[dict]) -> dict[str, dict]:
    return {m["user"]["full_name"].split()[0]: m for m in members}


def table(client, who, trip_id, kind="expenses", **params) -> list[dict]:
    response = get(client, who, trip_id, "export/csv", report=kind, **params)
    assert response.status_code == 200, response.text
    assert response.content.startswith(b"\xef\xbb\xbf")
    return list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"), newline="")))


def pdf(client, who, trip_id, **params) -> tuple[PdfReader, str]:
    response = get(client, who, trip_id, "export/pdf", **params)
    assert response.status_code == 200, response.text[:300]
    reader = PdfReader(io.BytesIO(response.content))
    return reader, "\n".join(page.extract_text() for page in reader.pages)


def flat(text: str) -> str:
    return "".join(text.split())


def seed(trip_id: str, user_id: str, count: int, amount: int = 1000, title: str = "Seed") -> None:
    """Many expenses, through the real service (an HTTP request each would be slow)."""
    from app.schemas.expense import ExpenseCreate
    from app.services.expense_service import ExpenseService

    with SessionLocal() as db:
        user = db.get(User, uuid.UUID(user_id))
        for n in range(count):
            ExpenseService(db).create_expense(user, uuid.UUID(trip_id), ExpenseCreate(
                title=f"{title} {n}", amount_minor=amount, category_id="other", expense_date=TODAY,
                payers=[{"user_id": user_id, "amount_minor": amount}], participants=[{"user_id": user_id}],
            ))


# --- Calculations --------------------------------------------------------------------------------


def test_average_is_exact_and_rounds_halves_up():
    assert rounded_average(0, 0) is None
    assert rounded_average(100, 3) == 33
    assert rounded_average(200, 3) == 67
    assert rounded_average(5, 2) == 3
    assert rounded_average(10**18 + 1, 2) == 5 * 10**17 + 1  # a float would lose this


def test_percentages_always_add_up_to_a_hundred():
    assert percentages({}) == {}
    assert percentages({"a": 0, "b": 0}) == {"a": 0, "b": 0}
    assert percentages({"a": 1, "b": 1, "c": 1}) == {"a": 3334, "b": 3333, "c": 3333}
    for amounts in ([7, 13, 29, 1], [10**14, 1, 1], [1] * 12):
        result = percentages(dict(enumerate(amounts)))
        assert sum(result.values()) == 10_000


@pytest.mark.parametrize(
    ("budget", "actual", "status", "remaining", "over", "used"),
    [
        (None, 500, "not_set", None, 0, None),
        (0, 0, "zero", 0, 0, None),
        (0, 500, "zero", -500, 500, None),
        (1000, 0, "under", 1000, 0, 0),
        (1000, 999, "under", 1, 0, 9990),
        (1000, 1000, "exact", 0, 0, 10_000),
        (1000, 1500, "over", -500, 500, 15_000),
        (1_000_000, 999_999, "under", 1, 0, 9999),  # not 100% until it is
    ],
)
def test_budget(budget, actual, status, remaining, over, used):
    b = build_budget(budget, actual, 0)
    assert (b.status, b.remaining_minor, b.over_minor, b.utilization_bp) == (status, remaining, over, used)


def test_budget_is_converted_exactly():
    assert to_minor(Decimal("9999999999.99"), "INR") == 999_999_999_999
    assert to_minor(Decimal("0.10"), "INR") == 10


@pytest.mark.parametrize(
    ("preset", "start", "end"),
    [
        ("all", None, None),
        ("today", date(2028, 3, 1), date(2028, 3, 1)),
        ("last_7_days", date(2028, 2, 24), date(2028, 3, 1)),
        ("last_30_days", date(2028, 2, 1), date(2028, 3, 1)),
        ("this_month", date(2028, 3, 1), date(2028, 3, 31)),
        ("last_month", date(2028, 2, 1), date(2028, 2, 29)),  # leap year
    ],
)
def test_periods(preset, start, end):
    p = resolve_period(ReportQuery(period=preset), date(2028, 3, 1))
    assert (p.date_from, p.date_to) == (start, end)


def test_month_periods_across_a_new_year():
    january = resolve_period(ReportQuery(period="last_month"), date(2027, 1, 15))
    assert (january.date_from, january.date_to) == (date(2026, 12, 1), date(2026, 12, 31))
    december = resolve_period(ReportQuery(period="this_month"), date(2026, 12, 31))
    assert (december.date_from, december.date_to) == (date(2026, 12, 1), date(2026, 12, 31))


def test_trend_by_day_fills_quiet_days_and_marks_high_ones():
    t = build_trend([(date(2026, 1, 1), 100, 1), (date(2026, 1, 4), 900, 2), (date(2026, 1, 5), 110, 1)], "auto")
    assert t.granularity == "day"
    assert [p.total_minor for p in t.points] == [100, 0, 0, 900, 110]
    assert [p.is_high for p in t.points] == [False, False, False, True, False]
    assert t.points[3].average_expense_minor == 450 and t.points[1].average_expense_minor is None
    assert t.highest.start == date(2026, 1, 4) and t.average_per_period_minor == 222


def test_trend_by_week_and_month_loses_nothing():
    days = [(date(2026, 1, 1) + timedelta(days=n), n + 1, 1) for n in range(100)]
    for choice in ("auto", "day", "week", "month"):
        t = build_trend(days, choice)
        assert sum(p.total_minor for p in t.points) == 5050 and sum(p.expense_count for p in t.points) == 100
        for p, following in zip(t.points, t.points[1:], strict=False):
            assert following.start == p.end + timedelta(days=1)
    assert build_trend(days, "auto").granularity == "week"
    week = build_trend(days, "week").points[0]
    assert (week.start, week.end) == (date(2025, 12, 29), date(2026, 1, 4))  # Monday to Sunday, over New Year
    assert [p.start.month for p in build_trend(days, "month").points] == [1, 2, 3, 4]


def test_trend_never_draws_thousands_of_points():
    t = build_trend([(date(2000, 1, 1), 1, 1), (date(2027, 1, 1), 1, 1)], "day")
    assert t.granularity == "month" and t.available == ["month"] and len(t.points) == 325
    chosen = build_trend([(date(2026, 1, 5), 1, 1)], "auto", date(2000, 1, 1), date(2100, 1, 1))
    assert len(chosen.points) == 1
    assert len(build_trend([(date(2026, 1, 5), 1, 1)], "auto", date(2026, 1, 1), date(2026, 1, 7)).points) == 7
    assert build_trend([], "auto").points == []


# --- The overview, against independent sums ------------------------------------------------------


def test_summary(client, spent):
    s = ok(client, spent["a"], spent["trip_id"], "summary")["summary"]
    assert s == {
        "total_expenses_minor": TOTAL, "expense_count": 4, "average_expense_minor": 160_833,
        "largest_expense_minor": 500_000, "smallest_expense_minor": 10_000,
        "total_paid_minor": TOTAL, "total_allocated_minor": TOTAL, "payer_count": 2,
    }


def test_categories(client, spent):
    rows = ok(client, spent["b"], spent["trip_id"], "categories")["categories"]
    assert [(r["category"]["id"], r["total_minor"], r["expense_count"]) for r in rows] == [
        ("accommodation", 500_000, 1), ("food_dining", 110_000, 2), ("transportation", 33_333, 1),
    ]  # highest first; nothing for "shopping", whose only expense was deleted
    assert [r["percent_bp"] for r in rows] == [7772, 1710, 518]
    assert sum(r["percent_bp"] for r in rows) == 10_000


def test_members(client, spent, db):
    rows = by_name(ok(client, spent["c"], spent["trip_id"], "members")["members"])
    saved = {
        str(uid): (int(paid), int(share))
        for uid, paid, share in db.execute(
            select(ExpenseSplit.user_id, func.sum(ExpenseSplit.paid_amount_minor), func.sum(ExpenseSplit.share_amount_minor))
            .join(Expense, Expense.id == ExpenseSplit.expense_id)
            .where(Expense.status == "active")
            .group_by(ExpenseSplit.user_id)
        )
    }
    for row in rows.values():
        assert (row["paid_minor"], row["share_minor"]) == saved.get(row["user"]["id"], (0, 0))
        assert row["net_minor"] == row["paid_minor"] - row["share_minor"]
    asha, bina, chirag = rows["Asha"], rows["Bina"], rows["Chirag"]
    assert (asha["paid_minor"], bina["paid_minor"], chirag["paid_minor"]) == (400_000, 243_333, 0)
    assert (asha["paid_count"], bina["paid_count"], chirag["paid_count"]) == (2, 3, 0)
    assert (asha["participated_count"], bina["participated_count"], chirag["participated_count"]) == (3, 3, 3)
    assert sum(m["share_minor"] for m in rows.values()) == TOTAL
    assert sum(m["net_minor"] for m in rows.values()) == 0
    assert sum(m["paid_percent_bp"] for m in rows.values()) == sum(m["share_percent_bp"] for m in rows.values()) == 10_000
    assert "email" not in asha["user"] or asha["user"]["email"] is None


def test_paying_is_not_consuming(client, party):
    """Asha pays ₹5,000 but only ₹2,000 of it is hers."""
    a, b = party["a"], party["b"]
    created(client, a, party["trip_id"], body(a, [], 500_000, split_type="exact", participants=[
        {"user_id": a.id, "split_value": 200_000}, {"user_id": b.id, "split_value": 300_000},
    ]))
    asha = by_name(ok(client, a, party["trip_id"])["members"])["Asha"]
    assert (asha["paid_minor"], asha["share_minor"], asha["net_minor"]) == (500_000, 200_000, 300_000)


def test_outstanding_is_the_phase_6_balance(client, spent):
    a, b, trip = spent["a"], spent["b"], spent["trip_id"]

    def same_as_settlements():
        rows = ok(client, a, trip, "members")["members"]
        expected = {m["user"]["id"]: m["adjusted_minor"] for m in balances(client, a, trip)["members"]}
        assert {m["user"]["id"]: m["outstanding_minor"] for m in rows} == expected
        return by_name(rows)

    before = same_as_settlements()
    debt = before["Chirag"]["outstanding_minor"], before["Bina"]["outstanding_minor"], before["Asha"]["outstanding_minor"]
    assert sum(debt) == 0
    payer, receiver = (b, a) if debt[1] < 0 else (a, b)
    pending = settled(client, payer, trip, payer, receiver, 1_000)
    assert same_as_settlements() == before  # reported, not confirmed: nothing moves
    assert act(client, receiver, trip, pending["id"], "reject", {"reason": "Never arrived"}).status_code == 200
    assert same_as_settlements() == before
    again = settled(client, payer, trip, payer, receiver, 2_000)
    assert act(client, receiver, trip, again["id"], "confirm").status_code == 200
    after = same_as_settlements()
    name = payer.name.split()[0]
    assert after[name]["settlements_paid_minor"] == 2_000
    assert after[name]["outstanding_minor"] == before[name]["outstanding_minor"] + 2_000
    assert after[name]["net_minor"] == before[name]["net_minor"]  # a payment isn't an expense


def test_trends_use_the_expense_date(client, spent):
    t = ok(client, spent["a"], spent["trip_id"], "trends")["trend"]
    assert t["granularity"] == "day" and len(t["points"]) == 11
    totals = {p["start"]: (p["total_minor"], p["expense_count"]) for p in t["points"] if p["total_minor"]}
    assert totals == {ago(10): (500_000, 1), ago(3): (133_333, 2), ago(0): (10_000, 1)}
    assert t["highest"]["start"] == ago(10)
    weekly = ok(client, spent["a"], spent["trip_id"], "trends", granularity="week")["trend"]
    assert weekly["granularity"] == "week" and sum(p["total_minor"] for p in weekly["points"]) == TOTAL


def test_budget_report(client, spent):
    b = ok(client, spent["a"], spent["trip_id"], "budget")["budget"]
    assert b == {
        "status": "under", "budget_minor": 1_000_000, "actual_minor": TOTAL, "remaining_minor": 356_667, "over_minor": 0,
        "utilization_bp": 6433, "selected_minor": TOTAL,
    }
    part = ok(client, spent["a"], spent["trip_id"], "budget", period="today")["budget"]
    assert part["actual_minor"] == TOTAL and part["selected_minor"] == 10_000  # the budget is the whole trip's


def test_budget_set_to_the_exact_amount_then_exceeded_then_cleared(client, spent):
    a, trip = spent["a"], spent["trip_id"]

    def set_budget(value):
        assert client.patch(f"{API}/trips/{trip}", json={"estimated_budget": value}, headers=a.headers).status_code == 200
        return ok(client, a, trip, "budget")["budget"]

    assert set_budget("6433.33")["status"] == "exact"
    over = set_budget("6000.00")
    assert (over["status"], over["over_minor"], over["remaining_minor"]) == ("over", 43_333, -43_333)
    assert set_budget("0")["status"] == "zero"
    assert set_budget(None)["status"] == "not_set"


def test_top_expenses(client, spent):
    a, trip = spent["a"], spent["trip_id"]

    def titles(**params):
        return [e["title"] for e in ok(client, a, trip, "top-expenses", **params)["items"]]

    assert titles() == ["Hotel", "Dinner", "Taxi", "Snacks"]
    assert titles(sort="amount_asc") == ["Snacks", "Taxi", "Dinner", "Hotel"]
    assert titles(sort="newest")[0] == "Snacks" and titles(sort="oldest")[0] == "Hotel"
    page = ok(client, a, trip, "top-expenses", page=2, page_size=3)
    assert [e["title"] for e in page["items"]] == ["Snacks"] and (page["total"], page["pages"]) == (4, 2)
    hotel = ok(client, a, trip, "top-expenses")["items"][0]
    assert hotel["id"] == spent["hotel"]["id"]
    assert [(p["user"]["full_name"], p["amount_minor"]) for p in hotel["payers"]] == [
        ("Asha Admin", 300_000), ("Bina Member", 200_000),
    ]
    assert sum(p["share_minor"] for p in hotel["participants"]) == 500_000


def test_overview_says_the_same_as_its_parts(client, spent):
    a, trip = spent["a"], spent["trip_id"]
    whole = ok(client, a, trip, "overview")
    assert whole["check"] == {"ok": True, "unreconciled_expenses": 0, "other_currency_expenses": 0, "balances_ok": True}
    for report, key in [
        ("summary", "summary"), ("categories", "categories"), ("members", "members"), ("trends", "trend"), ("budget", "budget"),
    ]:
        assert ok(client, a, trip, report)[key] == whole[key]


def test_changes_show_up_at_once(client, spent):
    a, trip, dinner = spent["a"], spent["trip_id"], spent["dinner"]
    changed = client.patch(
        url(trip, f"/{dinner['id']}"),
        json={"version": dinner["version"], "amount_minor": 50_000, "payers": [{"user_id": a.id, "amount_minor": 50_000}]},
        headers=a.headers,
    )
    assert changed.status_code == 200, changed.text
    assert ok(client, a, trip, "summary")["summary"]["total_expenses_minor"] == TOTAL - 50_000
    assert client.delete(url(trip, f"/{dinner['id']}"), headers=a.headers).status_code == 204
    after = ok(client, a, trip)
    assert after["summary"]["total_expenses_minor"] == TOTAL - 100_000
    assert sum(m["share_minor"] for m in after["members"]) == TOTAL - 100_000


def test_large_amounts_stay_exact(client, party, db):
    a, trip = party["a"], party["trip_id"]
    expense = created(client, a, trip, body(a, [a], 100))
    big = 9_007_199_254_740_993  # 2**53 + 1: a float can't hold it
    eid = uuid.UUID(expense["id"])
    db.execute(update(Expense).where(Expense.id == eid).values(amount_minor=big))
    db.execute(
        update(ExpenseSplit).where(ExpenseSplit.expense_id == eid).values(
            paid_amount_minor=big, share_amount_minor=big, net_amount_minor=0
        )
    )
    db.commit()
    report = ok(client, a, trip)
    assert report["summary"]["total_expenses_minor"] == report["summary"]["average_expense_minor"] == big
    assert by_name(report["members"])["Asha"]["paid_minor"] == big
    assert table(client, a, trip, "categories")[0]["Total"] == "90071992547409.93"


def test_empty_trip(client, party):
    r = ok(client, party["a"], party["trip_id"])
    assert r["summary"] == {
        "total_expenses_minor": 0, "expense_count": 0, "average_expense_minor": None, "largest_expense_minor": None,
        "smallest_expense_minor": None, "total_paid_minor": 0, "total_allocated_minor": 0, "payer_count": 0,
    }
    assert r["categories"] == [] and r["trend"]["points"] == [] and r["trend"]["highest"] is None
    assert len(r["members"]) == 3 and {m["status"] for m in r["members"]} == {"settled"}
    assert r["budget"]["status"] == "under" and r["check"]["ok"] and not r["scope"]["filtered"]
    assert ok(client, party["a"], party["trip_id"], "top-expenses")["items"] == []


def test_wrong_splits_are_reported_not_hidden(client, spent, db):
    db.execute(
        update(ExpenseSplit)
        .where(ExpenseSplit.expense_id == uuid.UUID(spent["snacks"]["id"]), ExpenseSplit.share_amount_minor == 6_000)
        .values(share_amount_minor=5_000, net_amount_minor=-5_000)
    )
    db.commit()
    r = ok(client, spent["a"], spent["trip_id"])
    assert r["check"] == {"ok": False, "unreconciled_expenses": 1, "other_currency_expenses": 0, "balances_ok": False}
    assert r["summary"]["total_expenses_minor"] == TOTAL and r["summary"]["total_allocated_minor"] == TOTAL - 1_000
    assert "doesn't add up" in pdf(client, spent["a"], spent["trip_id"])[1].replace("\n", " ").replace("’", "'")


def test_currencies_are_never_mixed(client, spent, db):
    db.execute(update(Expense).where(Expense.id == uuid.UUID(spent["snacks"]["id"])).values(currency="USD"))
    db.commit()
    r = ok(client, spent["a"], spent["trip_id"])
    assert r["summary"]["total_expenses_minor"] == TOTAL - 10_000 == r["summary"]["total_paid_minor"]
    assert r["check"]["other_currency_expenses"] == 1 and not r["check"]["ok"]
    assert r["scope"]["currency"] == "INR"


# --- Filters -----------------------------------------------------------------------------------------


def total(client, spent, **params) -> int:
    r = ok(client, spent["a"], spent["trip_id"], **params)
    assert sum(c["total_minor"] for c in r["categories"]) == r["summary"]["total_expenses_minor"]
    assert sum(m["paid_minor"] for m in r["members"]) == r["summary"]["total_expenses_minor"]
    assert sum(m["share_minor"] for m in r["members"]) == r["summary"]["total_expenses_minor"]
    assert sum(p["total_minor"] for p in r["trend"]["points"]) == r["summary"]["total_expenses_minor"]
    return r["summary"]["total_expenses_minor"]


def test_filters(client, spent):
    a, b, c = spent["a"], spent["b"], spent["c"]
    assert total(client, spent) == TOTAL
    assert total(client, spent, period="today") == 10_000
    assert total(client, spent, period="last_7_days") == 143_333
    assert total(client, spent, period="last_30_days") == TOTAL
    assert total(client, spent, date_from=ago(10), date_to=ago(10)) == 500_000  # both days included
    assert total(client, spent, date_from=ago(9)) == 143_333
    assert total(client, spent, date_to=ago(4)) == 500_000
    assert total(client, spent, category="food_dining") == 110_000
    assert total(client, spent, category=["food_dining", "transportation"]) == 143_333
    assert total(client, spent, category="fuel") == 0
    assert total(client, spent, paid_by=a.id) == 600_000
    assert total(client, spent, paid_by=b.id) == 543_333
    assert total(client, spent, paid_by=c.id) == 0
    assert total(client, spent, participant=c.id) == 543_333
    assert total(client, spent, min_amount_minor=33_333) == 633_333
    assert total(client, spent, max_amount_minor=33_333) == 43_333
    assert total(client, spent, min_amount_minor=20_000, max_amount_minor=200_000) == 133_333
    # The spec's example: food, paid by one person, in the last 7 days.
    assert total(client, spent, category="food_dining", paid_by=b.id, period="last_7_days") == 10_000
    scope = ok(client, a, spent["trip_id"], period="last_7_days")["scope"]
    assert scope["filtered"] and scope["period"] == {
        "preset": "last_7_days", "date_from": ago(6), "date_to": ago(0), "timezone": "UTC",
    }


def test_balances_do_not_follow_the_filters(client, spent):
    a, trip = spent["a"], spent["trip_id"]
    whole = {m["user"]["id"]: m["outstanding_minor"] for m in ok(client, a, trip)["members"]}
    today = {m["user"]["id"]: m["outstanding_minor"] for m in ok(client, a, trip, period="today")["members"]}
    assert today == whole


@pytest.mark.parametrize(
    "params",
    [
        {"date_from": ago(1), "date_to": ago(2)},
        {"period": "custom"},
        {"period": "today", "date_from": ago(1)},
        {"period": "yesterday"},
        {"date_from": "2026-02-30"},
        {"timezone": "Mars/Olympus"},
        {"timezone": "../../etc/passwd"},
        {"min_amount_minor": -1},
        {"min_amount_minor": "1.5"},
        {"min_amount_minor": 200, "max_amount_minor": 100},
        {"paid_by": "nobody"},
        {"granularity": "year"},
    ],
)
def test_bad_filters_are_refused(client, party, params):
    assert error(get(client, party["a"], party["trip_id"], **params)) == (422, "validation_error")
    if "granularity" not in params:
        assert get(client, party["a"], party["trip_id"], "export/csv", **params).status_code == 422
        assert get(client, party["a"], party["trip_id"], "export/pdf", **params).status_code == 422


def test_hostile_filter_text_is_just_text(client, spent):
    assert total(client, spent, category="' OR 1=1 --") == 0


def test_today_is_the_readers_today():
    moment = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)  # already the 11th in India
    assert moment.astimezone(ZoneInfo("Asia/Kolkata")).date() == date(2026, 12, 11)
    india = resolve_period(ReportQuery(period="today", timezone="Asia/Kolkata"), date(2026, 12, 11))
    assert india.date_from == date(2026, 12, 11)


def test_the_time_zone_decides_what_today_is(client, party):
    """Somewhere it's always already tomorrow (UTC+14) or still yesterday (UTC-11)."""
    for zone in ("Pacific/Kiritimati", "Pacific/Pago_Pago", "Asia/Kolkata"):
        period = ok(client, party["a"], party["trip_id"], "summary", period="today", timezone=zone)["scope"]["period"]
        assert period["date_from"] in {
            (datetime.now(ZoneInfo(zone)) + timedelta(seconds=s)).date().isoformat() for s in (-60, 0)
        }


def test_expenses_near_midnight_are_kept(client, party):
    a, trip = party["a"], party["trip_id"]
    created(client, a, trip, body(a, [a], 100, expense_date=ago(2), expense_time="00:00"))
    created(client, a, trip, body(a, [a], 200, expense_date=ago(2), expense_time="23:59"))
    for zone in ("UTC", "Asia/Kolkata", "Pacific/Kiritimati", "America/Los_Angeles"):
        s = ok(client, a, trip, "summary", date_from=ago(2), date_to=ago(2), timezone=zone)["summary"]
        assert s["total_expenses_minor"] == 300


# --- One member --------------------------------------------------------------------------------------


def test_member_report(client, spent):
    a, b, trip = spent["a"], spent["b"], spent["trip_id"]
    r = ok(client, spent["c"], trip, f"members/{b.id}")
    assert r["member"] == next(m for m in ok(client, a, trip)["members"] if m["user"]["id"] == b.id)
    assert [x["title"] for x in r["contributions"]] == ["Snacks", "Taxi", "Dinner", "Hotel"]
    taxi = r["contributions"][1]
    assert (taxi["paid_minor"], taxi["share_minor"], taxi["net_minor"]) == (33_333, 0, 33_333)  # paid, didn't take part
    assert sum(x["share_minor"] for x in r["contributions"]) == r["member"]["share_minor"]
    assert sum(c["share_minor"] for c in r["categories"]) == r["member"]["share_minor"]
    assert sum(c["paid_minor"] for c in r["categories"]) == r["member"]["paid_minor"]
    assert sum(c["percent_bp"] for c in r["categories"]) == 10_000
    page = ok(client, a, trip, f"members/{b.id}", page=2, page_size=3)
    assert [x["title"] for x in page["contributions"]] == ["Hotel"] and page["pages"] == 2
    today = ok(client, a, trip, f"members/{b.id}", period="today")
    assert today["contributions_total"] == 1 and today["member"]["share_minor"] == 4_000


def test_member_settlements_are_confirmed_ones_only(client, spent):
    a, b, trip = spent["a"], spent["b"], spent["trip_id"]
    rows = by_name(ok(client, a, trip)["members"])
    payer, receiver = (b, a) if rows["Bina"]["outstanding_minor"] < 0 else (a, b)
    settled(client, payer, trip, payer, receiver, 100, note="private note", reference="UTR-SECRET")
    assert ok(client, a, trip, f"members/{b.id}")["settlements"] == []
    confirmed = settled(client, payer, trip, payer, receiver, 250, reference="UTR-SECRET")
    act(client, receiver, trip, confirmed["id"], "confirm")
    response = get(client, spent["c"], trip, f"members/{b.id}")
    (only,) = response.json()["settlements"]
    assert (only["amount_minor"], response.json()["settlements_total"]) == (250, 1)
    assert "UTR-SECRET" not in response.text and "private note" not in response.text
    assert ok(client, a, trip, f"members/{spent['c'].id}")["settlements"] == []


def test_member_must_be_on_this_trip(client, spent):
    a, trip, eve = spent["a"], spent["trip_id"], spent["e"]
    assert error(get(client, a, trip, f"members/{eve.id}")) == (404, "member_not_found")
    assert error(get(client, a, trip, f"members/{uuid.uuid4()}")) == (404, "member_not_found")
    assert error(get(client, a, trip, "members/not-an-id")) == (422, "validation_error")


def test_former_members_stay_in_the_numbers(client, spent):
    a, b, trip = spent["a"], spent["b"], spent["trip_id"]
    before = by_name(ok(client, a, trip)["members"])
    assert client.post(f"{API}/trips/{trip}/leave", headers=b.headers).status_code in (200, 204)
    bina = by_name(ok(client, a, trip)["members"])["Bina"]
    assert not bina["is_active_member"] and bina["role"] is None
    assert bina["paid_minor"] == before["Bina"]["paid_minor"] and bina["outstanding_minor"] == before["Bina"]["outstanding_minor"]
    assert ok(client, a, trip, f"members/{b.id}")["member"]["paid_minor"] == bina["paid_minor"]
    for report in REPORTS:
        assert get(client, b, trip, report).status_code == 404


# --- Access ------------------------------------------------------------------------------------------


def test_every_member_can_read_everything(client, spent):
    for who in (spent["a"], spent["b"], spent["c"]):
        for report in [*REPORTS, f"members/{spent['a'].id}"]:
            assert get(client, who, spent["trip_id"], report).status_code == 200, (who.name, report)


def test_nobody_else_can(client, spent):
    eve, trip = spent["e"], spent["trip_id"]
    own = client.post(f"{API}/trips", json={**TRIP, "name": "Eve's own"}, headers=eve.headers).json()["id"]
    for report in [*REPORTS, f"members/{spent['a'].id}"]:
        assert error(get(client, eve, trip, report)) == (404, "trip_not_found"), report
        assert error(get(client, eve, str(uuid.uuid4()), report)) == (404, "trip_not_found")
        assert get(client, eve, "not-a-trip", report).status_code == 422
        assert client.get(f"{API}/trips/{trip}/reports/{report}").status_code == 401
    # Someone else's trip through her own: she sees hers only.
    assert error(get(client, eve, own, f"members/{spent['a'].id}")) == (404, "member_not_found")
    assert ok(client, eve, own)["summary"]["expense_count"] == 0
    assert ok(client, eve, own, paid_by=spent["a"].id)["summary"]["expense_count"] == 0


def test_removed_members_lose_access_at_once(client, spent):
    a, b, trip = spent["a"], spent["b"], spent["trip_id"]
    members = client.get(f"{API}/trips/{trip}/members", headers=a.headers).json()["items"]
    mid = next(m["id"] for m in members if m["user"]["id"] == b.id)
    assert client.delete(f"{API}/trips/{trip}/members/{mid}", headers=a.headers).status_code == 204
    for report in REPORTS:
        assert get(client, b, trip, report).status_code == 404


def test_archived_trips_can_be_read_and_deleted_ones_not(client, spent):
    a, trip = spent["a"], spent["trip_id"]
    assert client.post(f"{API}/trips/{trip}/archive", headers=a.headers).status_code == 200
    assert ok(client, spent["c"], trip)["summary"]["total_expenses_minor"] == TOTAL
    assert get(client, a, trip, "export/pdf").status_code == 200
    assert client.delete(f"{API}/trips/{trip}", headers=a.headers).status_code in (200, 204)
    for report in REPORTS:
        assert get(client, a, trip, report).status_code == 404


def test_reports_are_read_only(client, spent, db):
    trip, a = spent["trip_id"], spent["a"]
    for method in ("post", "put", "patch", "delete"):
        assert getattr(client, method)(f"{API}/trips/{trip}/reports/overview", headers=a.headers).status_code == 405
    before = db.scalar(select(Trip.version).where(Trip.id == uuid.UUID(trip)))
    for report in REPORTS:
        get(client, a, trip, report)
    db.expire_all()
    trip_row = db.get(Trip, uuid.UUID(trip))
    assert trip_row.version == before and trip_row.estimated_budget == Decimal("10000.00")


def test_exports_are_rate_limited(client, party):
    codes = [get(client, party["a"], party["trip_id"], "export/csv").status_code for _ in range(21)]
    assert codes == [200] * 20 + [429]


# --- CSV ---------------------------------------------------------------------------------------------


def test_csv_expenses(client, spent):
    response = get(client, spent["c"], spent["trip_id"], "export/csv")
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["content-disposition"] == f'attachment; filename="Tripzy_Trip_Report_Goa_Getaway_{TODAY}.csv"'
    assert response.headers["cache-control"] == "no-store"
    rows = table(client, spent["c"], spent["trip_id"])
    assert [r["Title"] for r in rows] == ["Hotel", "Dinner", "Taxi", "Snacks"]
    hotel = rows[0]
    assert hotel["Expense ID"] == spent["hotel"]["id"] and hotel["Date"] == ago(10) and hotel["Category"] == "Accommodation"
    assert (hotel["Amount"], hotel["Currency"], hotel["Created by"]) == ("5000.00", "INR", "Asha Admin")
    assert hotel["Payers (amount paid)"] == "Asha Admin (3000.00); Bina Member (2000.00)"
    assert (hotel["Payer count"], hotel["Participant count"]) == ("2", "3")
    assert sum(Decimal(r["Amount"]) for r in rows) == Decimal("6433.33")


def test_csv_transactions_add_up_per_expense(client, spent):
    rows = table(client, spent["a"], spent["trip_id"], "transactions")
    ids = {r["Expense ID"] for r in rows}
    assert len(ids) == 4
    for eid in ids:
        mine = [r for r in rows if r["Expense ID"] == eid]
        for kind in ("Paid", "Share"):
            assert sum(Decimal(r["Person amount"]) for r in mine if r["Entry type"] == kind) == Decimal(mine[0]["Expense amount"])
    hotel = [r for r in rows if r["Title"] == "Hotel"]
    assert [(r["Person"], r["Person amount"]) for r in hotel if r["Entry type"] == "Paid"] == [
        ("Asha Admin", "3000.00"), ("Bina Member", "2000.00"),
    ]
    assert len([r for r in hotel if r["Entry type"] == "Share"]) == 3


def test_csv_categories_members_and_budget(client, spent):
    a, trip = spent["a"], spent["trip_id"]
    assert table(client, a, trip, "categories")[0] == {
        "Category": "Accommodation", "Total": "5000.00", "Currency": "INR", "Expenses": "1", "Percent of spending": "77.72",
    }
    members = {m["Member"]: m for m in table(client, a, trip, "members")}
    expected = by_name(ok(client, a, trip)["members"])
    for first, m in expected.items():
        row = next(r for name, r in members.items() if name.startswith(first))
        assert Decimal(row["Paid"]) * 100 == m["paid_minor"] and Decimal(row["Share of expenses"]) * 100 == m["share_minor"]
        assert Decimal(row["Net (paid - share)"]) * 100 == m["net_minor"]
        assert Decimal(row["Current balance (whole trip)"]) * 100 == m["outstanding_minor"]
    assert members["Chirag Viewer"]["Net (paid - share)"].startswith("-")  # a number, not escaped text
    (b,) = table(client, a, trip, "budget")
    assert (b["Estimated budget"], b["Actual spending (whole trip)"], b["Remaining"], b["Used (%)"], b["Status"]) == (
        "10000.00", "6433.33", "3566.67", "64.33", "Within budget",
    )


def test_csv_follows_the_filters(client, spent):
    rows = table(client, spent["a"], spent["trip_id"], period="last_7_days", category="food_dining")
    assert [r["Title"] for r in rows] == ["Dinner", "Snacks"]
    (b,) = table(client, spent["a"], spent["trip_id"], "budget", date_from=ago(3), date_to=ago(3))
    assert (b["Report from"], b["Report to"], b["Spending in this report"]) == (ago(3), ago(3), "1333.33")


@pytest.mark.parametrize("kind", ["expenses", "transactions", "categories"])
def test_empty_csv_still_has_headings(client, party, kind):
    response = get(client, party["a"], party["trip_id"], "export/csv", report=kind)
    lines = response.content.decode("utf-8-sig").split("\r\n")
    assert len(lines) == 2 and lines[0].count(",") >= 4 and lines[1] == ""


def test_csv_unknown_report(client, party):
    assert get(client, party["a"], party["trip_id"], "export/csv", report="passwords").status_code == 422


@pytest.mark.parametrize(
    "title", ['=HYPERLINK("http://evil.example","x")', "+1+1", "-2+3", "@SUM(A1)", "＝cmd|calc", "=1‑1"]
)
def test_csv_formulas_are_disarmed(client, party, title):
    created(client, party["a"], party["trip_id"], body(party["a"], [party["a"]], title=title))
    for kind in ("expenses", "transactions"):
        for row in table(client, party["a"], party["trip_id"], kind):
            assert row["Title"] == f"'{title}"


def test_csv_text_helpers():
    assert report_csv.safe_text("  =1+1") == "'  =1+1"
    assert report_csv.safe_text("\t=1") == "'\t=1"
    assert report_csv.safe_text("Tea - 2 cups") == "Tea - 2 cups"
    assert report_csv.safe_text(None) == ""
    assert report_csv.plain_amount(-5, "INR") == "-0.05"
    assert report_csv.plain_amount(100_000_000_000_001, "INR") == "1000000000000.01"


def test_csv_special_characters(client, party):
    title = 'Café, "चाय" और 🍛; નાસ્તો'
    created(client, party["a"], party["trip_id"], body(party["a"], [party["a"]], title=title))
    assert table(client, party["a"], party["trip_id"])[0]["Title"] == title


def test_file_names_are_safe(client, party):
    for name, expected in [
        ("Goa: \"Beach\"/Party; filename=x.exe", "Goa_Beach_Party_filename_x_exe"),
        ("गोवा", "Trip"),
        ("Café Été", "Cafe_Ete"),
        ("x" * 100, "x" * 40),
    ]:
        client.patch(f"{API}/trips/{party['trip_id']}", json={"name": name}, headers=party["a"].headers)
        header = get(client, party["a"], party["trip_id"], "export/csv").headers["content-disposition"]
        assert header == f'attachment; filename="Tripzy_Trip_Report_{expected}_{TODAY}.csv"'


def test_too_large_an_export_is_refused(client, spent, monkeypatch):
    monkeypatch.setattr(report_service, "MAX_EXPORT_EXPENSES", 3)
    assert error(get(client, spent["a"], spent["trip_id"], "export/csv")) == (422, "export_too_large")
    assert get(client, spent["a"], spent["trip_id"], "export/csv", period="today").status_code == 200


def test_exports_in_batches_miss_and_repeat_nothing(client, party, monkeypatch):
    monkeypatch.setattr(report_service, "BATCH", 7)
    seed(party["trip_id"], party["a"].id, 23)
    titles = [r["Title"] for r in table(client, party["a"], party["trip_id"])]
    assert sorted(titles) == sorted(f"Seed {n}" for n in range(23))


# --- PDF ---------------------------------------------------------------------------------------------


def test_pdf(client, spent):
    response = get(client, spent["c"], spent["trip_id"], "export/pdf")
    assert response.headers["content-type"] == "application/pdf" and response.content.startswith(b"%PDF-")
    assert response.headers["content-disposition"] == f'attachment; filename="Tripzy_Trip_Report_Goa_Getaway_{TODAY}.pdf"'
    reader, text = pdf(client, spent["c"], spent["trip_id"])
    assert reader.metadata.title == "Goa Getaway – Expense report" and reader.metadata.author == "Tripzy"
    words = flat(text)
    for expected in [
        "Tripzy", "Expense report", "Goa Getaway", "Goa, India", "All time",
        "₹6,433.33",  # total
        "₹1,608.33",  # average
        "₹10,000.00", "₹3,566.67 left", "64.33% of",
        "Accommodation", "₹5,000.00", "77.72%", "Food & Dining", "₹1,100.00",
        "Asha Admin", "Bina Member", "Chirag Viewer", "₹4,000.00", "₹2,433.33",
        "Spending over time", "Largest expenses", "All expenses",
        "Hotel", "Dinner", "Taxi", "Snacks", "Asha Admin ₹3,000.00; Bina Member ₹2,000.00",
        f"Page 1 of {len(reader.pages)}", f"Page {len(reader.pages)} of {len(reader.pages)}",
    ]:
        assert flat(expected) in words, expected
    assert "Mistake" not in text and "@example.com" not in text
    assert {"Budget", "Members", "Spending by category"} <= {o.title for o in reader.outline}


def test_pdf_follows_the_filters(client, spent):
    _, text = pdf(client, spent["a"], spent["trip_id"], category="food_dining", paid_by=spent["b"].id, date_from=ago(3))
    words = flat(text)
    assert "Snacks" in words and "Dinner" not in words and "Hotel" not in words
    assert flat("Filters: category Food & Dining; paid by Bina Member") in words and "Period:from" in words


def test_pdf_confirmed_settlements_only(client, spent):
    a, b, trip = spent["a"], spent["b"], spent["trip_id"]
    rows = by_name(ok(client, a, trip)["members"])
    payer, receiver = (b, a) if rows["Bina"]["outstanding_minor"] < 0 else (a, b)
    assert "Settlements" not in pdf(client, a, trip)[1]
    settled(client, payer, trip, payer, receiver, 111)
    done = settled(client, payer, trip, payer, receiver, 222, reference="UTR-SECRET")
    act(client, receiver, trip, done["id"], "confirm")
    words = flat(pdf(client, a, trip)[1])
    assert "Settlements" in words and "₹2.22" in words and "₹1.11" not in words and "UTR-SECRET" not in words


def test_pdf_of_an_empty_trip(client, party):
    client.patch(f"{API}/trips/{party['trip_id']}", json={"estimated_budget": None}, headers=party["a"].headers)
    reader, text = pdf(client, party["a"], party["trip_id"])
    words = flat(text)
    assert flat("No expenses have been added to this trip yet.") in words
    assert flat("No budget has been set for this trip.") in words and "Notset" in words
    assert flat("There are no expenses in this period.") in flat(pdf(client, party["a"], party["trip_id"], period="today")[1])


def test_pdf_over_several_pages(client, party, monkeypatch):
    a, trip = party["a"], party["trip_id"]
    seed(trip, a.id, 120)
    reader, text = pdf(client, a, trip)
    assert len(reader.pages) >= 4
    for n in range(120):
        assert f"Seed {n}" in text
    for number, page in enumerate(reader.pages, 1):
        content = page.extract_text()
        assert flat(f"Page {number} of {len(reader.pages)}") in flat(content)
        if number > 3:
            assert "Category" in content and "Amount" in content  # the table's headings again
    monkeypatch.setattr(report_pdf, "MAX_TRANSACTIONS", 10)
    assert flat("The first 10 of 120 expenses. The CSV export has all of them.") in flat(pdf(client, a, trip)[1])


def test_pdf_long_and_unusual_text(client, party):
    a, trip = party["a"], party["trip_id"]
    client.patch(f"{API}/trips/{trip}", json={"name": "W" * 100, "destination": "गोवा, India"}, headers=a.headers)
    titles = ["W" * 120, "Long words " * 10, "चाय और नाश्ता", "ચા નાસ્તો", "Żółć Ærø Привет Γειά", "🍛🏖️ <b>**x**</b> {nb} %s \\", "東京"]
    for title in titles:
        created(client, a, trip, body(a, [a], 999_999_999, title=title.strip()))
    reader, text = pdf(client, a, trip)
    words = flat(text)
    assert words.count("W") >= 220 and flat("Long words " * 10) in words and "Żółć" in words and "Привет" in words
    assert "<b>**x**</b>" in words and "₹99,99,999.99" in words
    for page in reader.pages:  # nothing sticks out of the page
        page.extract_text(visitor_text=lambda t, _cm, tm, *_: t.strip() and _inside(tm, page))


def _inside(tm, page) -> None:
    assert 0 <= tm[4] <= float(page.mediabox.width) and 0 <= tm[5] <= float(page.mediabox.height)


def test_pdf_text_that_cant_be_printed():
    assert report_pdf.printable("Goa 🌴 Trip") == "Goa Trip"
    assert report_pdf.printable("東京 trip") == "?? trip"
    assert report_pdf.printable("a\n\tb") == "a b"
    assert report_pdf.printable("🌴") == ""


# --- Performance and consistency ---------------------------------------------------------------------


def _queries(run) -> int:
    seen = []

    def count(conn, cursor, statement, *_):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        run()
    finally:
        event.remove(engine, "before_cursor_execute", count)
    return len(seen)


def test_the_number_of_queries_does_not_grow(client, party):
    a, trip = party["a"], party["trip_id"]
    reports = ["overview", "top-expenses", f"members/{a.id}", "export/csv", "export/pdf"]
    seed(trip, a.id, 2)
    few = [_queries(lambda r=r: ok_bytes(client, a, trip, r)) for r in reports]
    seed(trip, a.id, 40)
    many = [_queries(lambda r=r: ok_bytes(client, a, trip, r)) for r in reports]
    assert many == few and max(many) <= 30


def ok_bytes(client, who, trip_id, report) -> None:
    assert get(client, who, trip_id, report).status_code == 200


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="needs real transaction isolation")
def test_a_report_reads_one_snapshot(client, party):
    """An expense saved half-way through a report must not appear in part of it."""
    a, trip = party["a"], party["trip_id"]
    created(client, a, trip, body(a, [a], 1_000))
    with SessionLocal() as db:
        user = db.get(User, uuid.UUID(a.id))
        report = ReportService(db).open(user, uuid.UUID(trip), ReportQuery())
        assert report.summary.total_expenses_minor == 1_000
        done = []
        worker = threading.Thread(target=lambda: done.append(create(client, a, trip, body(a, [a], 5_000)).status_code))
        worker.start()
        worker.join(60)
        assert done == [201]
        assert sum(c.total_minor for c in report.categories) == 1_000
        assert sum(m.paid_minor for m in report.members) == 1_000
    assert ok(client, a, trip)["summary"]["total_expenses_minor"] == 6_000


def test_settings_of_the_snapshot_do_not_leak(client, party):
    """The connection goes back to the pool able to write."""
    a, trip = party["a"], party["trip_id"]
    for _ in range(3):
        ok(client, a, trip)
        created(client, a, trip, body(a, [a], 100))


def test_service_checks_its_filters_too():
    with pytest.raises(ReportFilterInvalid):
        resolve_period(ReportQuery(date_from=date(2026, 1, 2), date_to=date(2026, 1, 1)), TODAY)


def test_paying_someone_is_refused_to_viewers_as_before(client, spent):
    """Reports didn't loosen anything: the viewer still can't record payments."""
    assert settle(client, spent["c"], spent["trip_id"], spent["c"], spent["a"], 100).status_code == 403
