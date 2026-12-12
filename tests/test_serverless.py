"""Running as several short-lived copies: shared limits, polling, scheduled work, Vercel settings."""

import threading
import uuid
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from starlette.websockets import WebSocketDisconnect

from app.core import rate_limit
from app.core.config import Settings, get_settings
from app.core.exceptions import RateLimited
from app.db.session import engine
from app.models import RateLimitCounter
from app.realtime import broker as broker_module
from app.services import email_service
from tests.helpers import API
from tests.test_expenses import TRIP, add_to_trip, body, created, person
from tests.test_production_readiness import GOOD


@pytest.fixture
def settings(monkeypatch):
    """Change settings for one test."""
    real = get_settings()
    return lambda **changes: [monkeypatch.setattr(real, name, value) for name, value in changes.items()]


# --- Shared rate limits ---------------------------------------------------------------------


@pytest.fixture
def shared_limits(settings, monkeypatch):
    settings(rate_limit_backend="database")
    monkeypatch.setattr(rate_limit, "_shared", rate_limit.DatabaseStore(engine))


def test_copies_of_the_api_share_one_count(shared_limits, monkeypatch, db):
    for _ in range(2):  # a new copy: empty memory, same database
        rate_limit.reset_rate_limits()
        monkeypatch.setattr(rate_limit, "_shared", rate_limit.DatabaseStore(engine))
        rate_limit.enforce("login:email:a@example.com", 2, 3600)
    with pytest.raises(RateLimited) as refused:
        rate_limit.enforce("login:email:a@example.com", 2, 3600)
    assert 0 < int(refused.value.headers["Retry-After"]) <= 3600
    rate_limit.enforce("login:email:b@example.com", 2, 3600)  # somebody else is unaffected
    assert "a@example.com" not in str(db.scalars(select(RateLimitCounter.key)).all())


def test_the_count_starts_again_in_the_next_window(shared_limits, monkeypatch):
    now = SimpleNamespace(value=1_000_000.0)
    monkeypatch.setattr(rate_limit, "time", SimpleNamespace(time=lambda: now.value, monotonic=lambda: now.value))
    rate_limit.enforce("k", 1, 60)
    with pytest.raises(RateLimited):
        rate_limit.enforce("k", 1, 60)
    now.value += 60
    rate_limit.enforce("k", 1, 60)


@pytest.mark.skipif(engine.dialect.name == "sqlite", reason="needs real concurrent connections")
def test_simultaneous_requests_cannot_slip_past_the_shared_limit(shared_limits):
    allowed = []

    def attempt():
        try:
            rate_limit.enforce("burst", 5, 3600)
            allowed.append(1)
        except RateLimited:
            pass

    threads = [threading.Thread(target=attempt) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(allowed) == 5


def test_a_broken_shared_store_still_limits(settings, monkeypatch):
    settings(rate_limit_backend="database")

    class Broken:
        def hit(self, *args):
            raise OSError

    monkeypatch.setattr(rate_limit, "_shared", Broken())
    rate_limit.enforce("k", 1, 60)
    with pytest.raises(RateLimited):
        rate_limit.enforce("k", 1, 60)


def test_wrong_passwords_are_limited_across_copies(client, shared_limits):
    attempt = {"email": "victim@example.com", "password": "wrong", "remember_me": False}
    codes = []
    for _ in range(11):
        rate_limit.reset_rate_limits()
        codes.append(client.post(f"{API}/auth/login", json=attempt).status_code)
    assert codes[:10] == [401] * 10 and codes[10] == 429


# --- Who is calling ----------------------------------------------------------------------------


def _request(**headers):
    return SimpleNamespace(client=SimpleNamespace(host="10.0.0.1"), headers={k.replace("_", "-"): v for k, v in headers.items()})


def test_the_visitors_address_is_believed_only_from_the_proxy(settings):
    secret = "s" * 40
    claim = {"x_tripzy_client_ip": "203.0.113.9"}
    assert rate_limit.client_ip(_request(**claim, x_tripzy_proxy_secret=secret)) == "10.0.0.1"  # not configured
    settings(proxy_secret=secret)
    assert rate_limit.client_ip(_request(**claim, x_tripzy_proxy_secret=secret)) == "203.0.113.9"
    assert rate_limit.client_ip(_request(**claim, x_tripzy_proxy_secret="guess")) == "10.0.0.1"
    assert rate_limit.client_ip(_request(**claim)) == "10.0.0.1"
    assert rate_limit.client_ip(_request(x_tripzy_client_ip="<script>", x_tripzy_proxy_secret=secret)) == "10.0.0.1"


# --- Scheduled work --------------------------------------------------------------------------------


@pytest.mark.parametrize("job", ["emails", "daily"])
def test_scheduled_work_needs_its_secret(client, settings, job):
    path = f"{API}/cron/{job}"
    assert client.get(path).status_code == 404
    settings(cron_secret="c" * 20)
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
    for _ in range(2):  # running twice is harmless
        assert client.get(path, headers={"Authorization": "Bearer " + "c" * 20}).status_code == 200


def test_the_daily_job_forgets_old_counters(client, settings, db):
    settings(cron_secret="c" * 20)
    db.add(RateLimitCounter(key="old", window_start=0, hits=1, expires_at=60))
    db.add(RateLimitCounter(key="new", window_start=0, hits=1, expires_at=9_999_999_999))
    db.commit()
    response = client.get(f"{API}/cron/daily", headers={"Authorization": "Bearer " + "c" * 20})
    assert response.json()["rate_limits"] == 1
    assert db.scalar(select(func.count()).select_from(RateLimitCounter)) == 1


# --- Updates without a live connection -----------------------------------------------------------------


def test_updates_change_exactly_when_something_changes_for_you(client):
    asha, bina, eve = (person(client, f"{n}@example.com", n.title()) for n in ("asha", "bina", "eve"))
    trips = [client.post(f"{API}/trips", json=TRIP, headers=asha.headers).json()["id"] for _ in range(2)]
    look = lambda who: client.get(f"{API}/updates", headers=who.headers).json()  # noqa: E731

    before = look(asha)
    assert set(before["trips"]) == set(trips)
    assert look(asha) == before  # nothing happened
    assert look(eve)["trips"] == {}

    for trip in trips:
        add_to_trip(client, asha, trip, bina, "bina@example.com")
    asha_before, bina_before = look(asha), look(bina)
    expense = created(client, asha, trips[0], body(asha, [asha, bina], 100))
    asha_after, bina_after = look(asha), look(bina)
    assert bina_after["trips"][trips[0]] != bina_before["trips"][trips[0]]
    assert bina_after["trips"][trips[1]] == bina_before["trips"][trips[1]]
    assert bina_after["inbox"] != bina_before["inbox"]  # "Asha added an expense"
    assert asha_after["inbox"] == asha_before["inbox"]  # her own

    def changed(action) -> bool:
        was = look(bina)["trips"].get(trips[0])
        response = action()
        assert response.status_code < 300, response.text
        return look(bina)["trips"].get(trips[0]) != was

    at = f"{API}/trips/{trips[0]}"
    assert changed(lambda: client.patch(f"{at}/expenses/{expense['id']}", json={"title": "Lunch", "version": expense["version"]}, headers=asha.headers))
    assert changed(
        lambda: client.post(
            f"{at}/settlements",
            json={"payer_id": bina.id, "receiver_id": asha.id, "amount_minor": 50, "payment_method": "upi"},
            headers=asha.headers,
        )
    )
    version = client.get(at, headers=asha.headers).json()["version"]
    assert changed(lambda: client.patch(at, json={"name": "Renamed", "version": version}, headers=asha.headers))
    member = next(m for m in client.get(f"{at}/members", headers=asha.headers).json()["items"] if m["user"]["id"] == bina.id)
    assert changed(lambda: client.delete(f"{at}/members/{member['id']}", headers=asha.headers))
    assert trips[0] not in look(bina)["trips"]  # no longer hers to know about


def test_reading_a_notification_elsewhere_changes_the_inbox(client):
    asha, bina = person(client, "asha@example.com", "Asha"), person(client, "bina@example.com", "Bina")
    trip = client.post(f"{API}/trips", json=TRIP, headers=asha.headers).json()["id"]
    add_to_trip(client, asha, trip, bina, "bina@example.com")
    was = client.get(f"{API}/updates", headers=asha.headers).json()["inbox"]
    client.patch(f"{API}/notifications/read-all", headers=asha.headers)
    assert client.get(f"{API}/updates", headers=asha.headers).json()["inbox"] != was


def test_updates_need_a_sign_in(client):
    assert client.get(f"{API}/updates").status_code == 401


def test_with_live_updates_off_the_browser_is_told_to_poll(client, settings):
    settings(realtime_backend="off")
    broker_module.broker.cache_clear()
    try:
        with client.websocket_connect(f"{API}/ws") as socket, pytest.raises(WebSocketDisconnect) as closed:
            socket.receive_text()
        assert closed.value.code == 4403
        asha = person(client, "asha@example.com", "Asha")
        assert client.post(f"{API}/trips", json=TRIP, headers=asha.headers).status_code == 201
    finally:
        broker_module.broker.cache_clear()


# --- Invitations -----------------------------------------------------------------------------------------


def test_invitation_emails_go_out_together_and_report_their_own_outcome(client, monkeypatch):
    asha = person(client, "asha@example.com", "Asha")
    trip = client.post(f"{API}/trips", json=TRIP, headers=asha.headers).json()["id"]
    together = threading.Barrier(3, timeout=5)  # three must be sending at the same moment

    def deliver(mail):
        together.wait()
        if mail.to.startswith("broken"):
            raise email_service.EmailDeliveryError("SMTPException")
        return "sent"

    monkeypatch.setattr(email_service, "deliver_email", deliver)
    emails = ["one@example.com", "broken@example.com", "two@example.com"]
    response = client.post(f"{API}/trips/{trip}/invitations", json={"emails": emails, "role": "member"}, headers=asha.headers).json()
    assert [(r["email"], r["outcome"]) for r in response["results"]] == list(zip(emails, ["invited", "email_failed", "invited"], strict=True))
    assert (response["invited"], response["failed"]) == (2, 1)


# --- Vercel -------------------------------------------------------------------------------------------------


VERCEL = {
    **GOOD, "vercel": True, "realtime_backend": "off", "rate_limit_backend": "database",
    "database_url": "postgresql://u:p@ep-x-pooler.ap-southeast-1.aws.neon.tech/db",
}


def test_vercel_configuration_is_accepted():
    for realtime in ("off", "postgres"):
        Settings(_env_file=None, **{**VERCEL, "realtime_backend": realtime, "proxy_secret": "", "cron_secret": ""})


@pytest.mark.parametrize(
    "bad",
    [
        {"realtime_backend": "memory"},
        {"rate_limit_backend": "memory"},
        {"database_url": "postgresql://u:p@ep-x.ap-southeast-1.aws.neon.tech/db"},
        {"proxy_secret": "short"},
        {"cron_secret": "short"},
    ],
)
def test_vercel_refuses_what_only_works_in_one_process(bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{**VERCEL, **bad})


def test_unknown_trips_stay_unknown(client):
    asha = person(client, "asha@example.com", "Asha")
    assert str(uuid.uuid4()) not in client.get(f"{API}/updates", headers=asha.headers).text
