"""Phase 10: health, request ids, limits, safe errors, configuration and access checks."""

import json
import logging
import uuid

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DataError, OperationalError

from app.core.config import Settings
from app.core.logging_config import JsonFormatter, redact
from app.core.permissions import ROLE_PERMISSIONS, TripRole
from app.db.session import build_engine
from app.main import app
from app.middleware.request_context import MAX_BODY_BYTES
from app.models import TripMember
from app.repositories.trip_repository import TripRepository
from app.services.trip_service import TripService
from tests.helpers import API, signup

TRIP = {
    "name": "Goa", "destination": "Goa, India", "cover_id": "cover-beach", "start_date": "2030-03-10", "end_date": "2030-03-14",
}


def make_trip(client, headers, **extra):
    response = client.post(f"{API}/trips", json={**TRIP, **extra}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def join(client, db, trip, headers, role="member"):
    me = client.get(f"{API}/users/me", headers=headers).json()
    db.add(TripMember(trip_id=uuid.UUID(trip["id"]), user_id=uuid.UUID(me["id"]), role=role))
    db.commit()
    return me["id"]


# --- Health --------------------------------------------------------------------------------


class _Down:
    def connect(self):
        raise OperationalError("SELECT 1", {}, Exception("host db.internal refused, password=hunter2"))


def test_health_checks(client):
    assert client.get(f"{API}/health/live").json() == {"status": "ok"}
    for path in ("health", "health/ready"):
        assert client.get(f"{API}/{path}").json() == {"status": "ok", "database": "ok"}


def test_liveness_survives_a_database_outage_and_readiness_reports_it(client, monkeypatch):
    monkeypatch.setattr("app.api.v1.routes.system.engine", _Down())
    assert client.get(f"{API}/health/live").status_code == 200
    response = client.get(f"{API}/health/ready")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "database_unavailable"
    assert "hunter2" not in response.text and "db.internal" not in response.text


# --- Errors ------------------------------------------------------------------------------------


def failing(monkeypatch, exc):
    def fail(*_, **__):
        raise exc

    monkeypatch.setattr(TripService, "list_trips", fail)


def test_database_outage_is_a_503_that_says_nothing_was_saved(client, logged_in, monkeypatch):
    failing(monkeypatch, OperationalError("SELECT secret", {}, Exception("connection refused")))
    response = client.get(f"{API}/trips", headers={"Authorization": f"Bearer {logged_in['access_token']}"})
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"
    assert "SELECT" not in response.text


def test_value_the_database_rejects_is_a_422(client, logged_in, monkeypatch):
    failing(monkeypatch, DataError("SELECT secret", {}, Exception("NUL")))
    response = client.get(f"{API}/trips", headers={"Authorization": f"Bearer {logged_in['access_token']}"})
    assert response.status_code == 422 and "SELECT" not in response.text


def test_unexpected_error_hides_details_and_keeps_cors_and_security_headers(client, logged_in, monkeypatch, caplog):
    failing(monkeypatch, RuntimeError("secret detail"))
    with TestClient(app, raise_server_exceptions=False) as quiet:
        response = quiet.get(
            f"{API}/trips",
            headers={"Authorization": f"Bearer {logged_in['access_token']}", "Origin": "http://localhost:5173"},
        )
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "secret detail" not in response.text
    # Without these a browser on another origin would report a network failure instead.
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-request-id"]


# --- Request ids, size, logs ----------------------------------------------------------------------


def test_request_id_is_echoed_or_replaced(client):
    assert client.get(f"{API}/health/live", headers={"X-Request-ID": "abc-12345678"}).headers["x-request-id"] == "abc-12345678"
    forged = client.get(f"{API}/health/live", headers={"X-Request-ID": "bad id <x>"}).headers["x-request-id"]
    assert len(forged) == 32


def test_oversized_bodies_are_refused(client):
    big = b"x" * (MAX_BODY_BYTES + 1)
    assert client.post(f"{API}/auth/login", content=big).status_code == 413

    def chunks():  # no Content-Length
        for _ in range(MAX_BODY_BYTES // 50_000 + 2):
            yield b"x" * 50_000

    # Cut off while being read; FastAPI reports a body it couldn't finish reading as 400.
    assert client.post(f"{API}/auth/login", content=chunks()).status_code in (400, 413)


def test_access_log_has_no_query_string(client, caplog):
    with caplog.at_level(logging.INFO, logger="tripzy.request"):
        client.get(f"{API}/health/live?token=supersecret")
    assert any("/health/live" in r.getMessage() for r in caplog.records if r.name == "tripzy.request")
    assert "supersecret" not in " ".join(r.getMessage() for r in caplog.records if r.name == "tripzy.request")


@pytest.mark.parametrize("text", ["?token=abc123secret", "Bearer abc123secret", "password='abc123secret'", '"token": "abc123secret"'])
def test_secrets_are_redacted(text):
    assert "abc123secret" not in redact(text)


def test_json_logs_are_json():
    record = logging.LogRecord("x", logging.ERROR, __file__, 1, "token=%s", ("abc123secret",), None)
    entry = json.loads(JsonFormatter().format(record))
    assert entry["level"] == "ERROR" and "abc123secret" not in entry["message"]


def test_browser_errors_are_logged_on_one_line_without_secrets_and_limited(client, caplog):
    body = {"message": "boom\nFAKE LOG LINE", "path": "/invite?token=supersecret", "stack": "at x"}
    with caplog.at_level(logging.ERROR, logger="tripzy.client"):
        assert client.post(f"{API}/client-errors", json=body).status_code == 204
    line = next(r.getMessage() for r in caplog.records if r.name == "tripzy.client")
    assert "supersecret" not in line and "\n" not in line
    assert client.post(f"{API}/client-errors", json={"message": "x" * 501}).status_code == 422
    codes = [client.post(f"{API}/client-errors", json={"message": "x"}).status_code for _ in range(25)]
    assert codes[-1] == 429


# --- Rate limit on writes ------------------------------------------------------------------------------


def test_writes_are_limited_per_person_and_reads_are_not(client):
    headers = signup(client, "a@example.com")
    codes = [client.post(f"{API}/trips", json={}, headers=headers).status_code for _ in range(121)]
    assert codes[0] == 422 and codes[-1] == 429
    assert client.get(f"{API}/trips", headers=headers).status_code == 200
    assert client.post(f"{API}/trips", json=TRIP, headers=signup(client, "b@example.com")).status_code == 201


# --- Configuration -----------------------------------------------------------------------------------------


GOOD = {
    "environment": "production", "database_url": "postgresql://u:p@h.example/db", "jwt_secret_key": "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY",
    "frontend_url": "https://tripzy.example", "cors_origins": ["https://tripzy.example"], "mail_backend": "smtp", "smtp_host": "smtp.example",
    "cookie_secure": None, "rate_limit_enabled": True, "web_concurrency": 1, "realtime_backend": "memory",
}


def test_production_configuration_is_accepted():
    assert Settings(_env_file=None, **GOOD).cookie_secure is True


@pytest.mark.parametrize(
    "bad",
    [
        {"frontend_url": "http://localhost:5173"},
        {"cors_origins": ["*"]},
        {"cors_origins": ["https://*.example"]},
        {"cors_origins": ["http://tripzy.example"]},
        {"cors_origins": ["https://tripzy.example/"]},
        {"cookie_secure": False},
        {"rate_limit_enabled": False},
        {"jwt_secret_key": "a" * 40},
        {"mail_backend": "file"},
        {"database_url": "sqlite:///x.db"},
        {"web_concurrency": 2},
    ],
)
def test_unsafe_production_configuration_is_refused(bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{**GOOD, **bad})


def test_several_workers_are_fine_with_the_shared_broker():
    Settings(_env_file=None, **{**GOOD, "web_concurrency": 4, "realtime_backend": "postgres"})


@pytest.mark.parametrize(("host", "disabled"), [("ep-x-pooler.eu.neon.tech", True), ("ep-x.eu.neon.tech", False)])
def test_prepared_statements_are_off_behind_neons_pooler(host, disabled):
    engine = build_engine(f"postgresql+psycopg://u:p@{host}/db")
    args = engine.dialect.create_connect_args(engine.url)[1]
    captured = {}
    engine.dialect.connect = lambda *a, **k: captured.update(k)  # never connects
    try:
        engine.raw_connection()
    except Exception:  # noqa: BLE001 - there is no connection to hand out
        pass
    assert captured["connect_timeout"] == 10, args
    assert ("prepare_threshold" in captured) is disabled


# --- Roles -----------------------------------------------------------------------------------------------------


def test_role_summary_is_the_enforced_policy(client):
    assert client.get(f"{API}/trip-roles").status_code == 401
    data = client.get(f"{API}/trip-roles", headers=signup(client, "a@example.com")).json()
    assert [r["role"] for r in data] == ["admin", "member", "viewer"]
    for row in data:
        assert set(row["permissions"]) == {p.value for p in ROLE_PERMISSIONS[TripRole(row["role"])]}


def test_role_is_read_after_the_trip_is_locked(db, client):
    """On PostgreSQL one locking query could return the role from before it waited."""
    headers = signup(client, "a@example.com")
    trip = make_trip(client, headers)
    me = client.get(f"{API}/users/me", headers=headers).json()
    statements = []
    original = db.execute

    def record(statement, *args, **kwargs):
        statements.append(str(statement.compile(dialect=postgresql.dialect())))
        return original(statement, *args, **kwargs)

    db.execute = record
    original_scalar = db.scalar

    def scalar(statement, *args, **kwargs):
        statements.append(str(statement.compile(dialect=postgresql.dialect())))
        return original_scalar(statement, *args, **kwargs)

    db.scalar = scalar
    row = TripRepository(db).get_for_user(uuid.UUID(trip["id"]), uuid.UUID(me["id"]), for_update=True)
    assert row.role == "admin"
    assert "FOR UPDATE" in statements[0] and "role" not in statements[0].split("FROM")[0]
    assert "FOR UPDATE" not in statements[1] and "trip_members.role" in statements[1]


def test_role_change_applies_to_the_very_next_request(client, db):
    admin, other = signup(client, "a@example.com"), signup(client, "b@example.com")
    trip = make_trip(client, admin)
    join(client, db, trip, other, "admin")
    base = f"{API}/trips/{trip['id']}"
    assert client.patch(base, json={"name": "By B"}, headers=other).status_code == 200
    member = next(m for m in client.get(f"{base}/members", headers=admin).json()["items"] if not m["is_me"])
    assert client.patch(f"{base}/members/{member['id']}/role", json={"role": "viewer"}, headers=admin).status_code == 200
    # The same access token, issued while B was an admin.
    assert client.patch(base, json={"name": "Again"}, headers=other).status_code == 403
    assert client.post(f"{base}/archive", headers=other).status_code == 403
    assert client.post(f"{base}/invitations", json={"emails": ["x@example.com"], "role": "member"}, headers=other).status_code == 403
    assert client.patch(f"{base}/members/{member['id']}/role", json={"role": "admin"}, headers=other).status_code == 403


# --- Access to other people's trips: every trip endpoint, from the route table -------------------------------------


def trip_routes():
    spec = app.openapi()["paths"]
    return sorted(
        (method.upper(), path)
        for path, operations in spec.items()
        if path.startswith(f"{API}/trips/{{trip_id}}")
        for method in operations
    )


BODIES = {
    "/status": {"status": "completed"},
    "/role": {"role": "admin"},
    "/invitations": {"emails": ["x@example.com"], "role": "member"},
    "/invitation-links": {"role": "member", "expires_in_days": 7, "max_uses": 5},
    "/reject": {"reason": "not received"},
    "/cancel": {"reason": "mistake"},
}
PERSON = str(uuid.uuid4())
EXPENSE = {
    "title": "x", "amount_minor": 100, "category_id": "food_dining", "expense_date": "2030-03-10",
    "payers": [{"user_id": PERSON, "amount_minor": 100}], "participants": [{"user_id": PERSON}],
}


def body_for(method, path):
    if method == "GET" or method == "DELETE":
        return None
    for suffix, body in BODIES.items():
        if path.endswith(suffix):
            return body
    if path.endswith("/split-preview"):
        return {k: EXPENSE[k] for k in ("amount_minor", "payers", "participants")} | {"split_type": "equal"}
    if path.endswith("/expenses"):
        return EXPENSE
    if path.endswith("{expense_id}"):
        return {"title": "y", "version": 1}
    if path.endswith("/settlements"):
        return {"payer_id": PERSON, "receiver_id": str(uuid.uuid4()), "amount_minor": 100, "payment_method": "cash"}
    if path.endswith("{trip_id}"):
        return {"name": "Hijacked"}
    return {}


def test_every_trip_endpoint_is_closed_to_strangers_and_anonymous_callers(client):
    owner, stranger = signup(client, "a@example.com"), signup(client, "x@example.com")
    trip = make_trip(client, owner)
    routes = trip_routes()
    assert len(routes) > 35, "the route table was not read"
    for method, path in routes:
        url = path.replace("{trip_id}", trip["id"])
        for part in ("member_id", "invitation_id", "expense_id", "settlement_id", "user_id"):
            url = url.replace("{%s}" % part, PERSON)
        assert "{" not in url, url
        if url.endswith("/export/csv"):
            url += "?report=expenses"
        body = body_for(method, path)
        label = f"{method} {path}"
        assert client.request(method, url, json=body).status_code == 401, label
        answer = client.request(method, url, json=body, headers=stranger)
        assert answer.status_code == 404, f"{label}: {answer.status_code} {answer.text}"
        assert "Goa" not in answer.text, label
    assert client.get(f"{API}/trips/{trip['id']}", headers=owner).json()["name"] == "Goa"


def test_viewer_can_change_nothing(client, db):
    owner, viewer = signup(client, "a@example.com"), signup(client, "v@example.com")
    trip = make_trip(client, owner)
    join(client, db, trip, viewer, "viewer")
    for method, path in trip_routes():
        if method == "GET" or path.endswith("/leave"):
            continue
        url = path.replace("{trip_id}", trip["id"])
        for part in ("member_id", "invitation_id", "expense_id", "settlement_id", "user_id"):
            url = url.replace("{%s}" % part, PERSON)
        answer = client.request(method, url, json=body_for(method, path), headers=viewer)
        # 404: the record itself doesn't exist; either way nothing happens.
        assert answer.status_code in (403, 404), f"{method} {path}: {answer.status_code} {answer.text}"


@pytest.mark.parametrize("field", ["id", "created_by", "status", "deleted_at", "archived_at", "my_role", "permissions", "member_count"])
def test_trip_settings_reject_fields_that_are_not_settings(client, field):
    headers = signup(client, "a@example.com")
    trip = make_trip(client, headers)
    response = client.patch(f"{API}/trips/{trip['id']}", json={"name": "ok", field: "x"}, headers=headers)
    assert response.status_code == 422


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "   "}, {"name": None}, {"name": "x" * 101}, {"destination": ""}, {"cover_id": "cover-nope"},
        {"cover_id": "https://evil.example/x.png"}, {"start_date": "2030-02-30"}, {"end_date": "2030-03-09"},
        {"start_date": "2030-03-20"}, {"estimated_budget": -1}, {"estimated_budget": "1.001"}, {"currency": "XYZ"}, {},
    ],
)
def test_invalid_trip_settings_change_nothing(client, changes):
    headers = signup(client, "a@example.com")
    trip = make_trip(client, headers, estimated_budget="500")
    response = client.patch(f"{API}/trips/{trip['id']}", json=changes, headers=headers)
    assert response.status_code == 422, response.text
    assert client.get(f"{API}/trips/{trip['id']}", headers=headers).json() == trip


def test_trip_settings_persist(client):
    headers = signup(client, "a@example.com")
    trip = make_trip(client, headers)
    changes = {
        "name": "Kerala", "destination": "Kochi", "description": "Boats", "cover_id": "cover-mountains",
        "start_date": "2030-04-01", "end_date": "2030-04-05", "estimated_budget": "1234.50", "currency": "INR",
    }
    assert client.patch(f"{API}/trips/{trip['id']}", json={**changes, "version": trip["version"]}, headers=headers).status_code == 200
    saved = client.get(f"{API}/trips/{trip['id']}", headers=headers).json()
    assert {k: saved[k] for k in changes} == changes
    stale = client.patch(f"{API}/trips/{trip['id']}", json={"name": "Old tab", "version": trip["version"]}, headers=headers)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "trip_modified"
