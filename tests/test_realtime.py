"""Phase 7: WebSocket — authentication, authorization, isolation, delivery."""

import json
import os
import queue
import threading
import time
import uuid

import pytest
from starlette.websockets import WebSocketDisconnect

from app.api.v1.routes import realtime
from app.core.config import get_settings
from app.realtime import broker as broker_module
from app.realtime.hub import Connection, Hub, hub
from tests.helpers import API
from tests.test_expenses import TRIP, add_to_trip, body, created, person
from tests.test_settlements_api import act, settled

WS = f"{API}/ws"
WAIT = 5


class Socket:
    """A connected client. A background thread reads, so waiting can time out."""

    def __init__(self, session) -> None:
        self.session = session
        self.inbox: queue.Queue = queue.Queue()
        self.close_code: int | None = None
        self.seen: list[dict] = []
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        try:
            while True:
                self.inbox.put(json.loads(self.session.receive_text()))
        except WebSocketDisconnect as exc:
            self.close_code = exc.code
            self.inbox.put(None)
        except Exception:  # noqa: BLE001 - the test is over
            self.inbox.put(None)

    def send(self, **message) -> None:
        self.session.send_text(json.dumps(message))

    def wait(self, name: str) -> dict:
        while True:
            message = self.inbox.get(timeout=WAIT)
            assert message is not None, f"closed ({self.close_code}) while waiting for {name}"
            self.seen.append(message)
            if message["event"] == name:
                return message

    def wait_closed(self) -> int:
        while self.inbox.get(timeout=WAIT) is not None:
            pass
        return self.close_code

    def drain(self) -> list[dict]:
        """Everything received so far. Events are ordered, so once the pong to
        our ping arrives, whatever was sent before it has arrived as well."""
        self.seen = []
        self.send(action="ping")
        self.wait("pong")
        out, self.seen = self.seen[:-1], []
        return out


@pytest.fixture
def connect(client):
    open_sockets = []

    def _connect(who=None, *, token: str | None = None, headers: dict | None = None, subscribe: str | None = None) -> Socket:
        manager = client.websocket_connect(WS, headers=headers or {})
        session = manager.__enter__()
        open_sockets.append(manager)
        socket = Socket(session)
        if who or token:
            socket.send(action="auth", token=token or who.headers["Authorization"].removeprefix("Bearer "))
            if who:
                socket.wait("ready")
        if subscribe:
            socket.send(action="subscribe", trip_id=subscribe)
            socket.wait("subscribed")
        return socket

    yield _connect
    for manager in open_sockets:
        try:
            manager.__exit__(None, None, None)
        except BaseException:  # noqa: BLE001 - already closed by the server
            pass


@pytest.fixture
def trio(client):
    """Asha and Bina share a trip; Eve has nothing to do with it."""
    asha = person(client, "asha@example.com", "Asha Admin")
    bina = person(client, "bina@example.com", "Bina Member")
    eve = person(client, "eve@example.com", "Eve Stranger")
    trip_id = client.post(f"{API}/trips", json=TRIP, headers=asha.headers).json()["id"]
    add_to_trip(client, asha, trip_id, bina, "bina@example.com")
    return {"trip_id": trip_id, "a": asha, "b": bina, "e": eve}


def names(messages: list[dict]) -> list[str]:
    return [m["event"] for m in messages]


# --- Connecting ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("token", ["nonsense", "", "a.b.c"])
def test_bad_tokens_are_refused(connect, token):
    socket = connect()
    socket.send(action="auth", token=token)
    assert socket.wait_closed() == 4401


@pytest.mark.parametrize("message", [{"action": "subscribe", "trip_id": str(uuid.uuid4())}, {"action": "ping"}, {"action": "auth"}, {}])
def test_nothing_works_before_authenticating(connect, message):
    socket = connect()
    socket.send(**message)
    assert socket.wait_closed() == 4401


def test_silence_is_closed(connect, monkeypatch):
    monkeypatch.setattr(realtime, "AUTH_TIMEOUT_SECONDS", 0.1)
    assert connect().wait_closed() == 4408


def test_a_token_in_the_url_is_ignored(client, trio):
    token = trio["a"].headers["Authorization"].removeprefix("Bearer ")
    with client.websocket_connect(f"{WS}?token={token}") as ws:
        ws.send_text(json.dumps({"action": "ping"}))
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
    assert closed.value.code == 4401


def test_other_sites_cannot_connect(client, trio, connect):
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(WS, headers={"origin": "https://evil.example"}):
        pass
    connect(trio["a"], headers={"origin": "http://localhost:5173"})


def test_a_logged_out_session_receives_nothing_more(client, trio, connect, monkeypatch):
    monkeypatch.setattr(get_settings(), "realtime_session_check_seconds", 0)
    a, b = trio["a"], trio["b"]
    socket = connect(b)
    from app.db.session import SessionLocal
    from app.db.types import utcnow
    from app.models import RefreshToken

    with SessionLocal() as db:  # Bina signs out
        db.query(RefreshToken).filter(RefreshToken.user_id == uuid.UUID(b.id)).update({"revoked_at": utcnow()})
        db.commit()
    created(client, a, trio["trip_id"], body(a, [a, b]))
    assert socket.wait_closed() == 4401
    assert "notification.created" not in names(socket.seen)


def test_expired_access_token_closes_unless_renewed(connect, trio, monkeypatch):
    original = realtime.access.authenticate

    def short_lived(token):
        auth = original(token)
        if auth:
            import time

            auth.expires_at = time.time() + 0.3
        return auth

    monkeypatch.setattr(realtime.access, "authenticate", short_lived)
    socket = connect(trio["a"])
    assert socket.wait_closed() == 4401


def test_cannot_switch_user_on_an_open_socket(connect, trio):
    socket = connect(trio["a"])
    socket.send(action="auth", token=trio["b"].headers["Authorization"].removeprefix("Bearer "))
    assert socket.wait_closed() == 4401


def test_reauthenticating_keeps_the_socket(connect, trio):
    socket = connect(trio["a"])
    socket.send(action="auth", token=trio["a"].headers["Authorization"].removeprefix("Bearer "))
    socket.wait("ready")
    assert socket.drain() == []


def test_abuse_limits(connect, trio, monkeypatch):
    socket = connect(trio["a"])
    socket.send(action="x" * 9000)
    assert socket.wait_closed() == 1009
    monkeypatch.setattr(realtime, "MAX_MESSAGES_PER_MINUTE", 3)
    socket = connect(trio["a"])
    for _ in range(5):
        socket.send(action="ping")
    assert socket.wait_closed() == 4429


def test_connections_per_user_are_capped(connect, trio, monkeypatch):
    monkeypatch.setattr("app.realtime.hub.MAX_CONNECTIONS_PER_USER", 2)
    connect(trio["a"])
    connect(trio["a"])
    token = trio["a"].headers["Authorization"].removeprefix("Bearer ")
    assert connect(token=token).wait_closed() == 4429
    connect(trio["b"])  # others aren't affected


def test_malformed_messages_do_not_kill_the_connection(connect, trio):
    socket = connect(trio["a"])
    for raw in ("not json", "[]", "42", '{"action": 5}', '{"action": "subscribe", "trip_id": "nope"}'):
        socket.session.send_text(raw)
    errors = [m["data"]["code"] for m in socket.drain()]
    assert errors == ["unknown_action"] * 4 + ["invalid_trip"]


def test_closing_removes_the_connection(client, trio):
    token = trio["a"].headers["Authorization"].removeprefix("Bearer ")
    with client.websocket_connect(WS) as ws:
        ws.send_text(json.dumps({"action": "auth", "token": token}))
        assert json.loads(ws.receive_text())["event"] == "ready"
        assert hub.connection_count == 1
        # Let the server finish closing: leaving the block cancels it wherever it is.
        ws.close()
        deadline = time.monotonic() + WAIT
        while hub.connection_count and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.1)
        assert hub.connection_count == 0


# --- Subscriptions and isolation ---------------------------------------------------------------------------------


def test_only_members_can_subscribe(connect, trio):
    eve = connect(trio["e"])
    for trip_id in (trio["trip_id"], str(uuid.uuid4())):  # someone else's, and one that doesn't exist
        eve.send(action="subscribe", trip_id=trip_id)
        assert eve.wait("error")["data"] == {"code": "trip_not_found", "trip_id": trip_id}


def test_events_reach_the_right_people_only(client, connect, trio):
    a, b, trip = trio["a"], trio["b"], trio["trip_id"]
    asha, bina, eve = connect(a, subscribe=trip), connect(b, subscribe=trip), connect(trio["e"])
    expense = created(client, a, trip, body(a, [a, b]))

    got = bina.drain()
    assert sorted(names(got)) == sorted(["notification.created", "expense.created", "balance.updated", "dashboard.summary.updated", "activity.created"])
    by_name = {m["event"]: m for m in got}
    assert by_name["expense.created"]["data"] == {"trip_id": trip, "expense_id": expense["id"]}
    assert len({m["id"] for m in got}) == len(got)
    # The actor's devices learn that data changed, but get no notification about themselves.
    assert sorted(names(asha.drain())) == sorted(["expense.created", "balance.updated", "dashboard.summary.updated", "activity.created"])
    assert eve.drain() == []
    # Ids only: no amounts, titles or names travel over the socket.
    keys = {key for m in got for key in m["data"]}
    assert keys == {"id", "category", "trip_id", "expense_id", "activity_id", "action_type", "created_at"}


def test_trip_events_need_a_subscription_but_notifications_do_not(client, connect, trio):
    a, b, trip = trio["a"], trio["b"], trio["trip_id"]
    socket = connect(b)
    created(client, a, trip, body(a, [a, b]))
    assert sorted(names(socket.drain())) == ["dashboard.summary.updated", "notification.created"]
    socket.send(action="subscribe", trip_id=trip)
    socket.wait("subscribed")
    socket.send(action="unsubscribe", trip_id=trip)
    socket.wait("unsubscribed")
    created(client, a, trip, body(a, [a, b]))
    assert "expense.created" not in names(socket.drain())


def test_every_device_of_a_user_is_told(client, connect, trio):
    a, b = trio["a"], trio["b"]
    phone, laptop = connect(b), connect(b)
    created(client, a, trio["trip_id"], body(a, [a, b]))
    one, two = phone.wait("notification.created"), laptop.wait("notification.created")
    assert one == two
    nid = one["data"]["id"]
    client.patch(f"{API}/notifications/{nid}/read", headers=b.headers)
    assert laptop.wait("notification.read")["data"] == {"id": nid}


def test_removed_members_are_cut_off(client, connect, trio):
    a, b, trip = trio["a"], trio["b"], trio["trip_id"]
    socket = connect(b, subscribe=trip)
    members = client.get(f"{API}/trips/{trip}/members", headers=a.headers).json()["items"]
    member = next(m for m in members if m["user"]["id"] == b.id)
    assert client.delete(f"{API}/trips/{trip}/members/{member['id']}", headers=a.headers).status_code == 204
    assert socket.wait("trip.updated")["data"] == {"trip_id": trip, "change": "access_lost"}
    socket.drain()
    created(client, a, trip, body(a, [a]))
    assert socket.drain() == []
    socket.send(action="subscribe", trip_id=trip)
    assert socket.wait("error")["data"]["code"] == "trip_not_found"


def test_deleted_trip(client, connect, trio):
    socket = connect(trio["b"], subscribe=trio["trip_id"])
    assert client.delete(f"{API}/trips/{trio['trip_id']}", headers=trio["a"].headers).status_code == 204
    assert socket.wait("trip.updated")["data"]["change"] == "deleted"


def test_settlement_and_invitation_events(client, connect, trio):
    a, b, e, trip = trio["a"], trio["b"], trio["e"], trio["trip_id"]
    created(client, a, trip, body(a, [a, b]))
    asha, bina, eve = connect(a, subscribe=trip), connect(b, subscribe=trip), connect(e)
    s = settled(client, b, trip, b, a, 1_000)
    assert asha.wait("settlement.created")["data"] == {"trip_id": trip, "settlement_id": s["id"], "status": "reported"}
    asha.drain()
    act(client, a, trip, s["id"], "confirm")
    bina.wait("settlement.updated")
    assert "notification.read" in names(asha.drain())  # the request to confirm was dealt with

    client.post(f"{API}/trips/{trip}/invitations", json={"emails": ["eve@example.com"], "role": "member"}, headers=a.headers)
    got = eve.drain()
    assert sorted(names(got)) == ["dashboard.summary.updated", "invitation.updated", "notification.created"]


def test_expense_update_and_delete_events(client, connect, trio):
    a, b, trip = trio["a"], trio["b"], trio["trip_id"]
    expense = created(client, a, trip, body(a, [a, b]))
    socket = connect(b, subscribe=trip)
    path = f"{API}/trips/{trip}/expenses/{expense['id']}"
    assert client.patch(path, json={"title": "Lunch", "version": expense["version"]}, headers=a.headers).status_code == 200
    socket.wait("expense.updated")
    assert client.delete(path, headers=a.headers).status_code == 204
    socket.wait("expense.deleted")


def test_failed_requests_publish_nothing(client, connect, trio):
    a, b, trip = trio["a"], trio["b"], trio["trip_id"]
    socket = connect(b, subscribe=trip)
    assert client.post(f"{API}/trips/{trip}/expenses", json=body(a, [a, b], amount=-5), headers=a.headers).status_code == 422
    assert client.post(f"{API}/trips/{trip}/expenses", json=body(a, [a, b]), headers=trio["e"].headers).status_code == 404
    assert socket.drain() == []


# --- Hub and brokers ---------------------------------------------------------------------------------------------


def test_a_client_too_slow_is_dropped_not_buffered_forever():
    connection = Connection(uuid.uuid4(), uuid.uuid4(), "t", 0)
    for i in range(250):
        connection.push({"event": "x", "data": {"i": i}})
    assert connection.overflowed.is_set() and connection.queue.qsize() == 200


def test_publishing_without_a_running_loop_is_harmless():
    Hub().publish([{"id": "1", "event": "x", "data": {}, "users": ["u"], "scope": None, "revoke": False}])


def test_a_broken_broker_never_breaks_a_saved_change(client, trio, monkeypatch):
    monkeypatch.setattr(broker_module.broker(), "after_commit", lambda _: 1 / 0)
    created(client, trio["a"], trio["trip_id"], body(trio["a"], [trio["a"], trio["b"]]))


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL", "").startswith("postgres"), reason="needs PostgreSQL")
def test_postgres_broker_carries_events_between_processes(client, trio, monkeypatch):
    """Two listeners stand for two API processes: both get an event committed through either one."""
    received: list[queue.Queue] = [queue.Queue(), queue.Queue()]
    channel = f"tripzy_test_{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(broker_module, "CHANNEL", channel)
    brokers = []
    for q in received:
        b = broker_module.PostgresBroker(get_settings().database_url)
        b._receive = lambda payload, q=q: q.put(json.loads(payload))
        b.start()
        brokers.append(b)
    import time

    time.sleep(5)  # let both LISTEN
    from app.db.session import SessionLocal

    event = {"id": "1", "event": "x", "data": {}, "users": [str(uuid.uuid4()) for _ in range(150)], "scope": None, "revoke": False}
    with SessionLocal() as db:
        brokers[0].in_transaction(db, [event])
        db.rollback()  # never delivered
        brokers[0].in_transaction(db, [event])
        db.commit()
    for q in received:
        got = [q.get(timeout=15), q.get(timeout=15)]  # 150 users: two messages
        assert sorted(u for g in got for u in g["users"]) == sorted(event["users"])
        assert q.empty()
    for b in brokers:
        b.stop()


# --- The whole story -----------------------------------------------------------------------------------------------


def test_complete_workflow_between_two_live_sessions(client, connect):
    def dash(who):
        return client.get(f"{API}/dashboard/summary", headers=who.headers).json()

    def notes(who):
        return client.get(f"{API}/notifications", headers=who.headers).json()

    a = person(client, "asha@example.com", "Asha Admin")
    b = person(client, "bina@example.com", "Bina Member")
    live_a, live_b = connect(a), connect(b)

    # 1-3. Asha creates a trip and invites Bina, who is told at once.
    trip = client.post(f"{API}/trips", json=TRIP, headers=a.headers).json()["id"]
    client.post(f"{API}/trips/{trip}/invitations", json={"emails": ["bina@example.com"], "role": "member"}, headers=a.headers)
    live_b.wait("notification.created")
    assert dash(b)["pending_invitations"] == 1 and dash(b)["trips"]["total"] == 0
    assert notes(b)["items"][0]["type"] == "invitation_received"

    # 4-5. Bina accepts; Asha is told.
    [invitation] = client.get(f"{API}/dashboard/pending-actions", headers=b.headers).json()["invitations"]
    live_a.drain()
    assert client.post(f"{API}/invitations/mine/{invitation['id']}/accept", headers=b.headers).status_code == 200
    live_a.wait("notification.created")
    assert notes(a)["items"][0]["type"] == "invitation_accepted"
    assert dash(b)["pending_invitations"] == 0 and dash(b)["trips"]["total"] == 1

    # 6-8. Bina adds an expense; Asha is told and both dashboards move.
    live_a.drain(), live_b.drain()
    created(client, b, trip, body(b, [a, b], amount=100_000))
    live_a.wait("notification.created")
    assert "dashboard.summary.updated" in names(live_b.drain())
    assert dash(a)["finances"][0]["you_owe_minor"] == 50_000
    assert dash(b)["finances"][0]["youre_owed_minor"] == 50_000
    assert [dash(w)["finances"][0]["total_expenses_minor"] for w in (a, b)] == [100_000, 100_000]

    # 9-10. Asha (who owes) reports a payment; Bina is asked to confirm. No balance moves yet.
    live_b.drain()
    s = settled(client, a, trip, a, b, 50_000)
    live_b.wait("notification.created")
    top = notes(b)["items"][0]
    assert top["type"] == "settlement_reported" and top["action"]["kind"] == "confirm_payment"
    assert dash(b)["pending_settlements"]["to_confirm"] == 1 and dash(a)["pending_settlements"]["awaiting_others"] == 1
    assert dash(a)["finances"][0]["you_owe_minor"] == 50_000

    # 11-13. Bina confirms: both see settled balances and the right counts.
    before = dash(a)["unread_notifications"]
    live_a.drain()
    assert act(client, b, trip, s["id"], "confirm").status_code == 200
    live_a.wait("notification.created")
    for who in (a, b):
        assert dash(who)["finances"][0]["outstanding_minor"] == 0
        assert dash(who)["pending_settlements"]["total"] == 0
    assert dash(a)["unread_notifications"] == before + 1 == notes(a)["unread_count"]
    assert notes(b)["unread_count"] == 0  # both of Bina's were dealt with by acting on them
