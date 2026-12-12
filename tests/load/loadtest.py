"""Load test for the Tripzy API. Not collected by pytest; run it by hand::

    cd backend
    python tests/load/loadtest.py [--seconds 8] [--pg-url URL_OF_A_DISPOSABLE_DATABASE]

It always starts its OWN server on 127.0.0.1 with its OWN database (a temporary
SQLite file unless --pg-url names a disposable PostgreSQL database whose name
contains "test"), and never reads backend/.env for the database. It cannot be
pointed at a running deployment.

Closed loop: each virtual user sends a request, waits for the reply, sends the
next, with no thinking time. So 25 virtual users are far more demanding than 25
people. Rate limits are off, because one machine plays everybody. Client and
server share the machine, which makes the numbers pessimistic.
"""

import argparse
import asyncio
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

BACKEND = Path(__file__).resolve().parents[2]
PORT = 8021
BASE = f"http://127.0.0.1:{PORT}/api/v1"
PASSWORD = "L0ad-test-only!"
USERS = 60
MEMBERS = 8  # people in the big trip
EXPENSES = 300  # expenses in the big trip


def environment(database_url: str, mail: Path) -> dict[str, str]:
    return os.environ | {
        "ENVIRONMENT": "development",
        "DATABASE_URL": database_url,
        "JWT_SECRET_KEY": "load-test-only-secret-not-used-anywhere-else-0123456789",
        "MAIL_BACKEND": "file",
        "MAIL_OUTBOX_DIR": str(mail),
        "FRONTEND_URL": "http://localhost:5199",
        "CORS_ORIGINS": "http://localhost:5199",
        "RATE_LIMIT_ENABLED": "false",
        "REALTIME_BACKEND": "memory",
        "LOG_LEVEL": "ERROR",
    }


def seed() -> None:
    """Runs in a child process with the test environment: users straight into the database."""
    from app.core.security import hash_password
    from app.db.session import SessionLocal
    from app.db.types import utcnow
    from app.models.user import User

    hashed = hash_password(PASSWORD)
    with SessionLocal() as db:
        for n in range(USERS):
            db.add(User(full_name=f"Load User {n}", email=f"load{n}@example.com", password_hash=hashed, is_email_verified=True, email_verified_at=utcnow()))
        db.commit()


def add_members(trip_id: str) -> None:
    from sqlalchemy import select

    from app.db.session import SessionLocal
    from app.models.trip import TripMember
    from app.models.user import User

    with SessionLocal() as db:
        for n in range(1, MEMBERS):
            user = db.scalar(select(User).where(User.email == f"load{n}@example.com"))
            db.add(TripMember(trip_id=uuid.UUID(trip_id), user_id=user.id, role="member"))
        db.commit()


class Result:
    def __init__(self) -> None:
        self.ms: list[float] = []
        self.errors: dict[str, int] = {}

    def line(self, seconds: float) -> dict:
        ms = sorted(self.ms)
        at = lambda q: round(ms[min(len(ms) - 1, int(len(ms) * q))], 1) if ms else None  # noqa: E731
        total = len(ms) + sum(self.errors.values())
        return {
            "requests": total, "rps": round(total / seconds, 1), "p50_ms": at(0.5), "p95_ms": at(0.95), "p99_ms": at(0.99),
            "max_ms": round(ms[-1], 1) if ms else None, "errors": self.errors or 0,
        }


async def closed_loop(call, users: int, seconds: float) -> dict:
    result = Result()
    started = time.perf_counter()
    end = started + seconds

    async def one(n: int) -> None:
        while time.perf_counter() < end:
            began = time.perf_counter()
            try:
                response = await call(n)
                if response.status_code < 400:
                    result.ms.append((time.perf_counter() - began) * 1000)
                else:
                    key = str(response.status_code)
                    result.errors[key] = result.errors.get(key, 0) + 1
            except Exception as exc:  # noqa: BLE001 - every failure is counted
                result.errors[type(exc).__name__] = result.errors.get(type(exc).__name__, 0) + 1

    await asyncio.gather(*(one(n) for n in range(users)))
    return result.line(time.perf_counter() - started)


async def sockets(tokens: list[str], trip_id: str, count: int, act) -> dict:
    import websockets

    arrivals: list[float] = []
    failures = 0
    opened = []
    sent_at = 0.0

    async def connect(n: int):
        ws = await websockets.connect(f"ws://127.0.0.1:{PORT}/api/v1/ws", open_timeout=20)
        await ws.send(json.dumps({"action": "auth", "token": tokens[n % len(tokens)]}))
        assert json.loads(await asyncio.wait_for(ws.recv(), 20))["event"] == "ready"
        await ws.send(json.dumps({"action": "subscribe", "trip_id": trip_id}))
        assert json.loads(await asyncio.wait_for(ws.recv(), 20))["event"] == "subscribed"
        return ws

    began = time.perf_counter()
    for outcome in await asyncio.gather(*(connect(n) for n in range(count)), return_exceptions=True):
        if isinstance(outcome, BaseException):
            failures += 1
        else:
            opened.append(outcome)
    connect_seconds = time.perf_counter() - began

    async def listen(ws) -> None:
        while True:
            message = json.loads(await ws.recv())
            if (message.get("data") or {}).get("trip_id") == trip_id:
                arrivals.append((time.perf_counter() - sent_at) * 1000)
                return

    listeners = [asyncio.create_task(listen(ws)) for ws in opened]
    sent_at = time.perf_counter()
    await act()
    await asyncio.wait(listeners, timeout=10)
    for task in listeners:
        task.cancel()
    await asyncio.gather(*listeners, return_exceptions=True)
    await asyncio.gather(*(ws.close() for ws in opened), return_exceptions=True)
    arrivals.sort()
    return {
        "opened": len(opened), "failed": failures, "connect_s": round(connect_seconds, 2), "reached": len(arrivals),
        "p50_ms": round(statistics.median(arrivals), 1) if arrivals else None, "max_ms": round(arrivals[-1], 1) if arrivals else None,
    }


async def run(seconds: float, env: dict[str, str], sockets_only: bool) -> None:
    import httpx2 as httpx

    limits = httpx.Limits(max_connections=200, max_keepalive_connections=200)
    async with httpx.AsyncClient(base_url=BASE, timeout=60, limits=limits, trust_env=False) as client:
        tokens, ids = [], []
        for n in range(USERS):
            r = await client.post("/auth/login", json={"email": f"load{n}@example.com", "password": PASSWORD, "remember_me": False})
            r.raise_for_status()
            tokens.append(r.json()["access_token"])
            ids.append(r.json()["user"]["id"])
        client.cookies.clear()
        auth = [{"Authorization": f"Bearer {t}"} for t in tokens]
        today = date.today().isoformat()

        def trip_body() -> dict:
            return {"name": f"Load {uuid.uuid4().hex[:8]}", "destination": "Goa, India", "cover_id": "cover-beach", "start_date": today, "end_date": today}

        r = await client.post("/trips", headers=auth[0], json=trip_body())
        r.raise_for_status()
        trip = r.json()["id"]
        child("members", env, trip)

        def expense(n: int):
            amount = random.randint(1_000, 500_000)
            payer = n % MEMBERS
            return client.post(
                f"/trips/{trip}/expenses", headers=auth[payer],
                json={"title": f"Expense {uuid.uuid4().hex[:6]}", "amount_minor": amount, "category_id": "food_dining", "expense_date": today,
                      "payers": [{"user_id": ids[payer], "amount_minor": amount}], "participants": [{"user_id": i} for i in ids[:MEMBERS]]},
            )

        for n in range(EXPENSES):
            (await expense(n)).raise_for_status()
        print(f"seeded: {USERS} users, one trip with {MEMBERS} members and {EXPENSES} expenses; {seconds:g} s per row\n")

        def read(path: str):
            return lambda n: client.get(path, headers=auth[n % MEMBERS])

        T = f"/trips/{trip}"
        reads = {
            "health/live": read("/health/live"),
            "trip list": read("/trips"),
            "trip": read(T),
            "dashboard summary": read("/dashboard/summary"),
            "expense list": read(f"{T}/expenses"),
            "balances": read(f"{T}/balances"),
            "suggested payments": read(f"{T}/settlement-recommendations"),
            "notifications": read("/notifications"),
            "activity": read(f"{T}/activity"),
            "report overview": read(f"{T}/reports/overview"),
            "CSV export": read(f"{T}/reports/export/csv"),
            "PDF export": read(f"{T}/reports/export/pdf"),
        }
        writes = {
            "login": lambda n: client.post("/auth/login", json={"email": f"load{n % USERS}@example.com", "password": PASSWORD, "remember_me": False}),
            "create trip": lambda n: client.post("/trips", headers=auth[n % USERS], json=trip_body()),
            "add expense (one trip)": expense,
        }

        async def mixed(n: int):
            """Roughly what people do: mostly looking, sometimes adding."""
            p = random.random()
            if p < 0.05:
                return await expense(n)
            names = ["trip list", "trip", "dashboard summary", "expense list", "balances", "notifications", "activity", "report overview"]
            return await reads[random.choice(names)](n)

        def show(name: str, users: int, row: dict) -> None:
            print(f"{name:24} {users:3} users  " + "  ".join(f"{k}={v}" for k, v in row.items()), flush=True)

        if sockets_only:
            reads, writes, crowds = {}, {}, ()
        else:
            crowds = (10, 25, 50)
        for name, call in reads.items():
            for users in (1, 10):
                show(name, users, await closed_loop(call, users, seconds))
        for name, call in writes.items():
            for users in (1, 5):
                show(name, users, await closed_loop(call, users, seconds))
                client.cookies.clear()
        for users in crowds:
            show("mixed (5% writes)", users, await closed_loop(mixed, users, seconds * 2))
        for count in (20, 50, 80):  # 8 members x at most 10 sockets each
            show("sockets, one event", count, await sockets(tokens[:MEMBERS], trip, count, lambda: expense(0)))

        balances = (await client.get(f"{T}/balances", headers=auth[0])).json()
        total = sum(m["adjusted_minor"] for m in balances["members"])
        print(f"\nafter all that, the balances add up to {total}")


def child(task: str, env: dict[str, str], *args: str) -> None:
    subprocess.run([sys.executable, __file__, "--child", task, *args], cwd=BACKEND, env=env | {"PYTHONPATH": str(BACKEND)}, check=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=8)
    parser.add_argument("--pg-url")
    parser.add_argument("--sockets-only", action="store_true")
    parser.add_argument("--child", nargs="+")
    options = parser.parse_args()
    if options.child:
        sys.path.insert(0, str(BACKEND))
        seed() if options.child[0] == "seed" else add_members(options.child[1])
        return
    if options.pg_url and "test" not in urlparse(options.pg_url).path:
        sys.exit("--pg-url must name a disposable database whose name contains 'test'.")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        url = options.pg_url or f"sqlite:///{(Path(folder) / 'load.db').as_posix()}"
        env = environment(url, Path(folder) / "mail")
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=BACKEND, env=env, check=True, stderr=subprocess.DEVNULL)
        child("seed", env)
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--no-access-log"],
            cwd=BACKEND, env=env, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        )
        try:
            import urllib.request

            for _ in range(100):
                try:
                    urllib.request.urlopen(f"{BASE}/health/live", timeout=1)
                    break
                except OSError:
                    time.sleep(0.2)
            print(f"database: {'PostgreSQL' if options.pg_url else 'SQLite (temporary file)'}; one uvicorn process")
            asyncio.run(run(options.seconds, env, options.sockets_only))
        finally:
            server.terminate()
            server.wait(10)


if __name__ == "__main__":
    main()
