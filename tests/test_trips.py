import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select, update

from app.core.trip_covers import TRIP_COVER_IDS
from app.models import Trip, TripMember, User
from tests.helpers import API, signup

TODAY = date.today()
FRONTEND_COVERS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "assets" / "covers" / "catalog.json"


def iso(d: date) -> str:
    return d.isoformat()


def payload(**overrides) -> dict:
    data = {
        "name": "Goa Getaway",
        "destination": "Goa, India",
        "description": "Beaches and seafood",
        "cover_id": "cover-beach",
        "start_date": iso(TODAY + timedelta(days=10)),
        "end_date": iso(TODAY + timedelta(days=15)),
        "estimated_budget": "45000.50",
        "currency": "INR",
    }
    data.update(overrides)
    return {k: v for k, v in data.items() if v is not ...}


@pytest.fixture
def owner(client):
    return signup(client, "owner@example.com")


@pytest.fixture
def stranger(client):
    return signup(client, "stranger@example.com")


def create(client, headers, **overrides):
    response = client.post(f"{API}/trips", json=payload(**overrides), headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def field_errors(response) -> set:
    return {d["field"] for d in response.json()["error"].get("details", [])}


# --- Create ----------------------------------------------------------------------------


def test_create_trip(client, db, owner):
    response = client.post(f"{API}/trips", json=payload(), headers=owner)
    assert response.status_code == 201
    trip = response.json()
    assert trip["name"] == "Goa Getaway"
    assert trip["status"] == "upcoming"
    assert trip["estimated_budget"] == "45000.50"
    assert trip["currency"] == "INR"
    assert trip["created_by"]["full_name"] == "Alex Rivera"
    assert "email" not in trip["created_by"]
    assert trip["my_role"] == "admin"
    assert trip["member_count"] == 1
    assert {"trip:manage_settings", "trip:delete"} <= set(trip["permissions"])
    assert trip["version"] == 1

    owner_id = db.scalar(select(User.id).where(User.email == "owner@example.com"))
    stored = db.scalar(select(Trip))
    assert stored.created_by == owner_id
    member = db.scalar(select(TripMember))
    assert (member.user_id, member.role) == (owner_id, "admin")


def test_trip_starting_today_is_active(client, owner):
    trip = create(client, owner, start_date=iso(TODAY), end_date=iso(TODAY + timedelta(days=2)))
    assert trip["status"] == "active"


def test_client_cannot_choose_owner_or_status(client, owner):
    response = client.post(f"{API}/trips", json=payload(created_by="00000000-0000-0000-0000-000000000000"), headers=owner)
    assert response.status_code == 422
    response = client.post(f"{API}/trips", json=payload(status="completed"), headers=owner)
    assert response.status_code == 422


def test_create_missing_required_fields(client, owner):
    response = client.post(f"{API}/trips", json={}, headers=owner)
    assert response.status_code == 422
    assert {"name", "destination", "cover_id", "start_date", "end_date"} <= field_errors(response)


def test_blank_name_and_destination_rejected(client, owner):
    response = client.post(f"{API}/trips", json=payload(name="   ", destination="\t"), headers=owner)
    assert response.status_code == 422
    messages = {d["message"] for d in response.json()["error"]["details"]}
    assert {"Trip name is required", "Destination is required"} <= messages


def test_end_date_before_start_date(client, owner):
    response = client.post(
        f"{API}/trips", json=payload(start_date=iso(TODAY), end_date=iso(TODAY - timedelta(days=1))), headers=owner
    )
    assert response.status_code == 422
    assert response.json()["error"]["message"] == "End date cannot be earlier than the start date"


@pytest.mark.parametrize("budget", ["-1", "-0.01", "12.345", "100000000000", "abc"])
def test_invalid_budget(client, owner, budget):
    response = client.post(f"{API}/trips", json=payload(estimated_budget=budget), headers=owner)
    assert response.status_code == 422
    assert "estimated_budget" in field_errors(response)


def test_budget_optional_and_zero_allowed(client, owner):
    assert create(client, owner, estimated_budget=...)["estimated_budget"] is None
    assert create(client, owner, estimated_budget="0")["estimated_budget"] == "0.00"


@pytest.mark.parametrize("cover_id", sorted(TRIP_COVER_IDS))
def test_every_cover_is_accepted(client, owner, cover_id):
    assert create(client, owner, cover_id=cover_id)["cover_id"] == cover_id


@pytest.mark.parametrize("cover_id", ["cover-unknown", "", "avatar-01", "x" * 40])
def test_invalid_cover_rejected(client, owner, cover_id):
    response = client.post(f"{API}/trips", json=payload(cover_id=cover_id), headers=owner)
    assert response.status_code == 422
    assert "cover_id" in field_errors(response)


def test_unsupported_currency_rejected(client, owner):
    response = client.post(f"{API}/trips", json=payload(currency="USD"), headers=owner)
    assert response.status_code == 422
    assert create(client, owner, currency="inr")["currency"] == "INR"


def test_text_is_sanitised(client, owner):
    trip = create(
        client,
        owner,
        name="  Goa​   Trip\x07 ",
        destination=" North   Goa ",
        description="Day 1:\r\n  beach  \r\n\r\n\r\n\r\nDay 2: <b>forts</b>\x00",
    )
    assert trip["name"] == "Goa Trip"
    assert trip["destination"] == "North Goa"
    # Stored as plain text (rendered escaped by the UI); controls removed, blank runs collapsed.
    assert trip["description"] == "Day 1:\n  beach\n\nDay 2: <b>forts</b>"


def test_too_long_values_rejected(client, owner):
    response = client.post(f"{API}/trips", json=payload(name="x" * 101, description="y" * 2001), headers=owner)
    assert response.status_code == 422
    assert {"name", "description"} <= field_errors(response)


def test_repeated_create_with_idempotency_key_is_not_duplicated(client, db, owner):
    headers = {**owner, "Idempotency-Key": "create-goa-123456"}
    first = client.post(f"{API}/trips", json=payload(), headers=headers)
    second = client.post(f"{API}/trips", json=payload(), headers=headers)
    assert first.status_code == 201 and second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    assert db.scalar(select(func.count()).select_from(Trip)) == 1
    other = client.post(f"{API}/trips", json=payload(), headers={**owner, "Idempotency-Key": "create-goa-999999"})
    assert other.status_code == 201
    assert db.scalar(select(func.count()).select_from(Trip)) == 2


def test_idempotency_key_is_scoped_per_user(client, owner, stranger):
    key = {"Idempotency-Key": "same-key-for-both"}
    a = client.post(f"{API}/trips", json=payload(), headers={**owner, **key})
    b = client.post(f"{API}/trips", json=payload(), headers={**stranger, **key})
    assert a.status_code == b.status_code == 201
    assert a.json()["id"] != b.json()["id"]


def test_trips_require_authentication(client):
    assert client.get(f"{API}/trips").status_code == 401
    assert client.post(f"{API}/trips", json=payload()).status_code == 401
    assert client.get(f"{API}/trip-covers").status_code == 401


# --- List, search, filter, sort, paginate ---------------------------------------------------


def test_list_returns_only_own_trips(client, owner, stranger):
    create(client, owner, name="Mine")
    create(client, stranger, name="Theirs")
    body = client.get(f"{API}/trips", headers=owner).json()
    assert [t["name"] for t in body["items"]] == ["Mine"]
    assert body["total"] == 1


def test_pagination(client, owner):
    for i in range(15):
        create(client, owner, name=f"Trip {i:02d}")
    page1 = client.get(f"{API}/trips", params={"page_size": 10}, headers=owner).json()
    page2 = client.get(f"{API}/trips", params={"page_size": 10, "page": 2}, headers=owner).json()
    assert (page1["total"], page1["pages"], len(page1["items"]), len(page2["items"])) == (15, 2, 10, 5)
    assert not {t["id"] for t in page1["items"]} & {t["id"] for t in page2["items"]}
    assert client.get(f"{API}/trips", params={"page_size": 51}, headers=owner).status_code == 422
    beyond = client.get(f"{API}/trips", params={"page": 5}, headers=owner).json()
    assert beyond["items"] == [] and beyond["total"] == 15


def test_search_by_name_is_case_insensitive_and_literal(client, owner):
    create(client, owner, name="Goa Getaway")
    create(client, owner, name="Manali Snow")
    create(client, owner, name="100% Fun")
    search = lambda q: [t["name"] for t in client.get(f"{API}/trips", params={"q": q}, headers=owner).json()["items"]]  # noqa: E731
    assert search("goa") == ["Goa Getaway"]
    assert search("SNOW") == ["Manali Snow"]
    assert search("%") == ["100% Fun"]  # wildcards are matched literally
    assert search("_") == []
    assert search("paris") == []


def test_filter_by_status_and_destination(client, db, owner):
    create(client, owner, name="Future", destination="Manali")
    create(client, owner, name="Now", destination="Goa", start_date=iso(TODAY), end_date=iso(TODAY))
    done = create(client, owner, name="Done", destination="Goa North", start_date=iso(TODAY), end_date=iso(TODAY))
    client.patch(f"{API}/trips/{done['id']}/status", json={"status": "completed"}, headers=owner)

    def names(**params):
        return sorted(t["name"] for t in client.get(f"{API}/trips", params=params, headers=owner).json()["items"])

    assert names(status="upcoming") == ["Future"]
    assert names(status="active") == ["Now"]
    assert names(status=["active", "completed"]) == ["Done", "Now"]
    assert names(destination="goa") == ["Done", "Now"]
    assert names(destination="goa", status="completed") == ["Done"]
    assert client.get(f"{API}/trips", params={"status": "bogus"}, headers=owner).status_code == 422


def test_sorting(client, owner):
    create(client, owner, name="banana", start_date=iso(TODAY + timedelta(days=30)), end_date=iso(TODAY + timedelta(days=31)))
    create(client, owner, name="Apple", start_date=iso(TODAY + timedelta(days=60)), end_date=iso(TODAY + timedelta(days=61)))
    create(client, owner, name="cherry", start_date=iso(TODAY + timedelta(days=5)), end_date=iso(TODAY + timedelta(days=6)))

    def names(**params):
        return [t["name"] for t in client.get(f"{API}/trips", params=params, headers=owner).json()["items"]]

    assert names() == ["cherry", "Apple", "banana"]  # newest first by default
    assert names(sort="name", order="asc") == ["Apple", "banana", "cherry"]
    assert names(sort="start_date", order="asc") == ["cherry", "banana", "Apple"]
    assert names(sort="created_at", order="asc") == ["banana", "Apple", "cherry"]
    assert client.get(f"{API}/trips", params={"sort": "budget"}, headers=owner).status_code == 422


def test_stats(client, owner):
    create(client, owner)
    create(client, owner, start_date=iso(TODAY), end_date=iso(TODAY))
    archived = create(client, owner)
    client.post(f"{API}/trips/{archived['id']}/archive", headers=owner)
    stats = client.get(f"{API}/trips/stats", headers=owner).json()
    assert stats == {"upcoming": 1, "active": 1, "completed": 0, "archived": 1, "total": 2}


# --- Details and authorization ------------------------------------------------------------


def test_get_trip(client, owner):
    trip = create(client, owner)
    response = client.get(f"{API}/trips/{trip['id']}", headers=owner)
    assert response.status_code == 200
    assert response.json()["description"] == "Beaches and seafood"


def test_other_users_cannot_see_or_change_a_trip(client, owner, stranger):
    trip_id = create(client, owner)["id"]
    for method, path, body in [
        ("get", f"/trips/{trip_id}", None),
        ("patch", f"/trips/{trip_id}", {"name": "Hijacked"}),
        ("patch", f"/trips/{trip_id}/status", {"status": "completed"}),
        ("post", f"/trips/{trip_id}/archive", None),
        ("post", f"/trips/{trip_id}/restore", None),
        ("delete", f"/trips/{trip_id}", None),
    ]:
        response = client.request(method.upper(), f"{API}{path}", json=body, headers=stranger)
        assert response.status_code == 404, (method, path)
        assert response.json()["error"]["code"] == "trip_not_found"
    assert client.get(f"{API}/trips/{trip_id}", headers=owner).json()["name"] == "Goa Getaway"


def test_unknown_and_malformed_trip_ids(client, owner):
    assert client.get(f"{API}/trips/00000000-0000-0000-0000-000000000000", headers=owner).status_code == 404
    assert client.get(f"{API}/trips/not-a-uuid", headers=owner).status_code == 422


def _add_member(db, client, trip_id, headers, role):
    me = client.get(f"{API}/users/me", headers=headers).json()
    import uuid

    db.add(TripMember(trip_id=uuid.UUID(trip_id), user_id=uuid.UUID(me["id"]), role=role))
    db.commit()


@pytest.mark.parametrize("role", ["member", "viewer"])
def test_non_admin_members_can_view_but_not_manage(client, db, owner, stranger, role):
    trip_id = create(client, owner)["id"]
    _add_member(db, client, trip_id, stranger, role)

    trip = client.get(f"{API}/trips/{trip_id}", headers=stranger).json()
    assert trip["my_role"] == role and trip["member_count"] == 2
    assert "trip:manage_settings" not in trip["permissions"]
    assert [t["id"] for t in client.get(f"{API}/trips", headers=stranger).json()["items"]] == [trip_id]

    for method, path, body in [
        ("PATCH", f"/trips/{trip_id}", {"name": "Nope"}),
        ("PATCH", f"/trips/{trip_id}/status", {"status": "completed"}),
        ("POST", f"/trips/{trip_id}/archive", None),
        ("DELETE", f"/trips/{trip_id}", None),
    ]:
        assert client.request(method, f"{API}{path}", json=body, headers=stranger).status_code == 403


def test_only_the_creator_can_delete_even_among_admins(client, db, owner, stranger):
    trip_id = create(client, owner)["id"]
    _add_member(db, client, trip_id, stranger, "admin")
    trip = client.get(f"{API}/trips/{trip_id}", headers=stranger).json()
    assert "trip:manage_settings" in trip["permissions"] and "trip:delete" not in trip["permissions"]
    assert client.patch(f"{API}/trips/{trip_id}", json={"name": "Co-admin edit"}, headers=stranger).status_code == 200
    response = client.delete(f"{API}/trips/{trip_id}", headers=stranger)
    assert response.status_code == 403


# --- Update ---------------------------------------------------------------------------------------


def test_update_trip(client, owner):
    trip = create(client, owner)
    response = client.patch(
        f"{API}/trips/{trip['id']}",
        json={"name": "Goa 2.0", "cover_id": "cover-party", "estimated_budget": "60000", "version": trip["version"]},
        headers=owner,
    )
    assert response.status_code == 200
    updated = response.json()
    assert (updated["name"], updated["cover_id"], updated["estimated_budget"]) == ("Goa 2.0", "cover-party", "60000.00")
    assert updated["destination"] == "Goa, India"  # untouched
    assert updated["version"] == trip["version"] + 1
    assert client.get(f"{API}/trips/{trip['id']}", headers=owner).json()["name"] == "Goa 2.0"


def test_update_can_clear_optional_fields(client, owner):
    trip = create(client, owner)
    updated = client.patch(
        f"{API}/trips/{trip['id']}", json={"description": None, "estimated_budget": None}, headers=owner
    ).json()
    assert updated["description"] is None and updated["estimated_budget"] is None


def test_update_validation(client, owner):
    trip = create(client, owner)  # start = today+10, end = today+15
    url = f"{API}/trips/{trip['id']}"
    assert client.patch(url, json={}, headers=owner).status_code == 422
    assert client.patch(url, json={"name": None}, headers=owner).status_code == 422
    assert client.patch(url, json={"name": "  "}, headers=owner).status_code == 422
    assert client.patch(url, json={"cover_id": "nope"}, headers=owner).status_code == 422
    assert client.patch(url, json={"estimated_budget": "-5"}, headers=owner).status_code == 422
    # New end date validated against the stored start date.
    response = client.patch(url, json={"end_date": iso(TODAY + timedelta(days=5))}, headers=owner)
    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "end_date"
    assert client.patch(url, json={"created_by": "someone"}, headers=owner).status_code == 422


def test_update_with_stale_version_conflicts(client, owner):
    trip = create(client, owner)
    url = f"{API}/trips/{trip['id']}"
    assert client.patch(url, json={"name": "First", "version": 1}, headers=owner).status_code == 200
    stale = client.patch(url, json={"name": "Second", "version": 1}, headers=owner)
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "trip_modified"
    assert client.get(url, headers=owner).json()["name"] == "First"


def test_editing_dates_rederives_upcoming_or_active(client, owner):
    trip = create(client, owner)
    url = f"{API}/trips/{trip['id']}"
    moved = client.patch(url, json={"start_date": iso(TODAY - timedelta(days=1))}, headers=owner).json()
    assert moved["status"] == "active"
    back = client.patch(url, json={"start_date": iso(TODAY + timedelta(days=3))}, headers=owner).json()
    assert back["status"] == "upcoming"


# --- Status management ---------------------------------------------------------------------------------


def test_upcoming_becomes_active_when_start_date_arrives(client, db, owner):
    trip = create(client, owner)
    assert trip["status"] == "upcoming"
    db.execute(update(Trip).values(start_date=TODAY - timedelta(days=1)))
    db.commit()
    assert client.get(f"{API}/trips/{trip['id']}", headers=owner).json()["status"] == "active"
    assert client.get(f"{API}/trips", params={"status": "active"}, headers=owner).json()["total"] == 1


def test_complete_and_reopen(client, owner):
    trip = create(client, owner, start_date=iso(TODAY - timedelta(days=5)), end_date=iso(TODAY - timedelta(days=1)))
    url = f"{API}/trips/{trip['id']}/status"
    assert trip["status"] == "active"  # past end date does NOT auto-complete

    completed = client.patch(url, json={"status": "completed"}, headers=owner)
    assert completed.status_code == 200
    assert completed.json()["status"] == "completed" and completed.json()["completed_at"]

    again = client.patch(url, json={"status": "completed"}, headers=owner)
    assert again.status_code == 409 and again.json()["error"]["code"] == "invalid_status_transition"

    reopened = client.patch(url, json={"status": "upcoming"}, headers=owner).json()
    assert reopened["status"] == "active"  # server picks the status matching the dates
    assert reopened["completed_at"] is None


def test_invalid_status_transitions(client, owner):
    upcoming = create(client, owner)
    url = f"{API}/trips/{upcoming['id']}/status"
    assert client.patch(url, json={"status": "completed"}, headers=owner).status_code == 409
    assert client.patch(url, json={"status": "active"}, headers=owner).status_code == 409
    assert client.patch(url, json={"status": "archived"}, headers=owner).status_code == 422
    assert client.patch(url, json={"status": "deleted"}, headers=owner).status_code == 422


# --- Archive / restore -------------------------------------------------------------------------------------


def test_archive_and_restore(client, owner):
    trip = create(client, owner, start_date=iso(TODAY), end_date=iso(TODAY))
    trip_id = trip["id"]
    client.patch(f"{API}/trips/{trip_id}/status", json={"status": "completed"}, headers=owner)

    archived = client.post(f"{API}/trips/{trip_id}/archive", headers=owner)
    assert archived.status_code == 200
    assert archived.json()["status"] == "archived" and archived.json()["archived_at"]

    # Hidden from the default listing, visible in the archived listing and by id.
    assert client.get(f"{API}/trips", headers=owner).json()["total"] == 0
    assert [t["id"] for t in client.get(f"{API}/trips/archived", headers=owner).json()["items"]] == [trip_id]
    assert client.get(f"{API}/trips/{trip_id}", headers=owner).status_code == 200

    # Archived trips are read-only.
    edit = client.patch(f"{API}/trips/{trip_id}", json={"name": "x y"}, headers=owner)
    assert edit.status_code == 409 and edit.json()["error"]["code"] == "trip_archived"
    assert client.patch(f"{API}/trips/{trip_id}/status", json={"status": "active"}, headers=owner).status_code == 409
    assert client.post(f"{API}/trips/{trip_id}/archive", headers=owner).status_code == 409

    restored = client.post(f"{API}/trips/{trip_id}/restore", headers=owner).json()
    assert restored["status"] == "completed"  # back to its pre-archive status
    assert restored["archived_at"] is None
    assert client.post(f"{API}/trips/{trip_id}/restore", headers=owner).status_code == 409
    assert client.get(f"{API}/trips", headers=owner).json()["total"] == 1


def test_restore_rederives_date_based_status(client, db, owner):
    trip = create(client, owner)  # upcoming
    client.post(f"{API}/trips/{trip['id']}/archive", headers=owner)
    db.execute(update(Trip).values(start_date=TODAY - timedelta(days=2)))
    db.commit()
    restored = client.post(f"{API}/trips/{trip['id']}/restore", headers=owner).json()
    assert restored["status"] == "active"


def test_archived_listing_supports_search(client, owner):
    for name in ("Old Goa", "Old Kerala"):
        trip = create(client, owner, name=name)
        client.post(f"{API}/trips/{trip['id']}/archive", headers=owner)
    body = client.get(f"{API}/trips/archived", params={"q": "kerala"}, headers=owner).json()
    assert [t["name"] for t in body["items"]] == ["Old Kerala"]


# --- Delete ------------------------------------------------------------------------------------------------------


def test_delete_is_soft_and_keeps_rows(client, db, owner):
    trip = create(client, owner)
    response = client.delete(f"{API}/trips/{trip['id']}", headers=owner)
    assert response.status_code == 204
    assert client.get(f"{API}/trips/{trip['id']}", headers=owner).status_code == 404
    assert client.get(f"{API}/trips", headers=owner).json()["total"] == 0
    assert client.get(f"{API}/trips/stats", headers=owner).json()["total"] == 0
    assert client.delete(f"{API}/trips/{trip['id']}", headers=owner).status_code == 404

    stored = db.scalar(select(Trip))
    assert stored.deleted_at is not None and stored.deleted_by == stored.created_by
    assert db.scalar(select(func.count()).select_from(TripMember)) == 1  # history preserved


def test_archived_trip_can_be_deleted(client, owner):
    trip = create(client, owner)
    client.post(f"{API}/trips/{trip['id']}/archive", headers=owner)
    assert client.delete(f"{API}/trips/{trip['id']}", headers=owner).status_code == 204


# --- Covers ----------------------------------------------------------------------------------------------------------


def test_trip_covers_endpoint(client, owner):
    covers = client.get(f"{API}/trip-covers", headers=owner).json()
    assert len(covers) == 15
    assert {c["id"] for c in covers} == TRIP_COVER_IDS
    assert {"Beach", "Mountains", "Road Trip", "Camping", "Party"} <= {c["category"] for c in covers}
    assert {"Heritage", "Friends Trip", "Trekking", "By Train", "Chill"} <= {c["category"] for c in covers}


@pytest.mark.skipif(not FRONTEND_COVERS.exists(), reason="frontend not present")
def test_backend_and_frontend_cover_catalogues_match():
    frontend_ids = {c["id"] for c in json.loads(FRONTEND_COVERS.read_text(encoding="utf-8"))}
    assert frontend_ids == TRIP_COVER_IDS
