"""How does Tripzy hold up with N people using it at once? Run it by hand::

    python tests/load/people.py --pg-url postgresql://.../tripzy_test_load [--users 5 10 30 40 50] [--seconds 60]

* The database must be disposable: its name must contain "test". IT IS EMPTIED.
* Starts its own API processes ("--instances", default 2) with the settings used on
  Vercel: shared rate limits in the database, live updates off, pooled connections.
* Each simulated person signs in, then does what a person does, pausing 1-4 seconds
  between actions, while the app checks for changes every 10 seconds.
* Every expense is sent twice at the same moment, to different processes (a double
  click or a retry); payments are confirmed twice at once. Nothing may happen twice.
* Afterwards the data is compared with what the simulated people did.
"""

import argparse
import asyncio
import os
import random
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

BACKEND = Path(__file__).resolve().parents[2]
FIRST_PORT = 8031
PASSWORD = "L0ad-test-only!"
GROUP = 5  # people per trip
EXPENSES = 60  # already in every trip
TODAY = date.today().isoformat()


def environment(url: str, mail: str) -> dict[str, str]:
    return os.environ | {
        "ENVIRONMENT": "development", "DATABASE_URL": url, "JWT_SECRET_KEY": "load-test-only-secret-not-used-anywhere-else-0123456789",
        "MAIL_BACKEND": "file", "MAIL_OUTBOX_DIR": mail, "FRONTEND_URL": "http://localhost:5199", "CORS_ORIGINS": "http://localhost:5199",
        "RATE_LIMIT_ENABLED": "true", "RATE_LIMIT_BACKEND": "database", "REALTIME_BACKEND": "off", "LOG_LEVEL": "ERROR",
        "PYTHONPATH": str(BACKEND),
        "TRIPZY_LOAD_TEST": "test",
    }


def seed(users: int) -> None:
    """In a child process: accounts, trips and expenses, through the app's own services."""
    from sqlalchemy import text

    from app.core.security import hash_password
    from app.db.base import Base
    from app.db.session import SessionLocal, engine
    from app.db.types import utcnow
    from app.models import TripMember, User
    from app.schemas.expense import ExpenseCreate
    from app.schemas.trip import TripCreate
    from app.services.expense_service import ExpenseService
    from app.services.trip_service import TripService

    # This empties a database. Never the app's own, whatever the environment says.
    if "test" not in (engine.url.database or "") or engine.url.host not in ("127.0.0.1", "localhost") and "test" not in os.environ.get("TRIPZY_LOAD_TEST", ""):
        sys.exit("Refusing: not a disposable test database.")
    with engine.begin() as connection:
        # DDL instead of TRUNCATE: the activity table refuses to be emptied.
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=BACKEND, check=True, stderr=subprocess.DEVNULL)
    assert Base.metadata.tables
    hashed = hash_password(PASSWORD)
    with SessionLocal() as db:
        people = [
            User(full_name=f"Load User {n}", email=f"load{n}@example.com", password_hash=hashed, is_email_verified=True, email_verified_at=utcnow())
            for n in range(users)
        ]
        db.add_all(people)
        db.commit()
        for start in range(0, users, GROUP):
            group = people[start : start + GROUP]
            trip, _ = TripService(db).create_trip(group[0], TripCreate(name=f"Trip {start}", destination="Goa, India", cover_id="cover-beach", start_date=TODAY, end_date=TODAY, estimated_budget="50000"))
            for member in group[1:]:
                db.add(TripMember(trip_id=trip.id, user_id=member.id, role="member"))
            db.commit()
            for n in range(EXPENSES):
                amount, payer = random.randint(100, 500_000), group[n % len(group)]
                ExpenseService(db).create_expense(payer, trip.id, ExpenseCreate.model_validate({
                    "title": f"Seed {n}", "amount_minor": amount, "category_id": "food_dining", "expense_date": TODAY,
                    "payers": [{"user_id": str(payer.id), "amount_minor": amount}], "participants": [{"user_id": str(m.id)} for m in group],
                }))


class Stats:
    def __init__(self) -> None:
        self.ms: dict[str, list[float]] = defaultdict(list)
        self.status: Counter = Counter()
        self.unexpected: Counter = Counter()

    def add(self, kind: str, ms: float, status, ok: bool) -> None:
        self.ms[kind].append(ms)
        self.status[status] += 1
        if not ok:
            self.unexpected[f"{kind}: {status}"] += 1


def at(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(len(ordered) * q))]) if ordered else 0


class Person:
    def __init__(self, n: int, clients, stats: Stats) -> None:
        self.n, self.clients, self.stats = n, clients, stats
        self.headers = {"X-Forwarded-For": f"203.0.{n // 250}.{n % 250 + 1}", "X-Tripzy-Client": "web"}
        self.trip = self.id = None
        self.added: dict[str, int] = {}  # title -> amount: expenses the server accepted
        self.confirmed: list[str] = []
        self.group: list["Person"] = []

    async def call(self, kind: str, method: str, path: str, *, expect=(), instance=None, **kwargs):
        client = self.clients[instance if instance is not None else random.randrange(len(self.clients))]
        began = time.perf_counter()
        try:
            r = await client.request(method, f"/api/v1{path}", headers=self.headers | kwargs.pop("headers", {}), **kwargs)
            status = r.status_code
        except Exception as exc:  # noqa: BLE001 - every failure is counted
            r, status = None, type(exc).__name__
        ok = isinstance(status, int) and (status < 400 or status in expect)
        self.stats.add(kind, (time.perf_counter() - began) * 1000, status, ok)
        if r is not None:
            for c in self.clients:
                c.cookies.clear()
        return r

    async def get(self, kind: str, path: str, **kwargs):
        return await self.call(kind, "GET", path, **kwargs)

    async def sign_in(self) -> bool:
        r = await self.call("sign in", "POST", "/auth/login", json={"email": f"load{self.n}@example.com", "password": PASSWORD, "remember_me": False})
        if r is None or r.status_code != 200:
            return False
        self.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
        self.id = r.json()["user"]["id"]
        return True

    # --- What people do ----------------------------------------------------------------

    async def dashboard(self):
        began = time.perf_counter()
        await asyncio.gather(*(self.get("dashboard part", p) for p in ("/dashboard/summary", "/dashboard/trips", "/dashboard/recent-activity", "/dashboard/pending-actions", "/notifications/unread-count")))
        self.stats.ms["DASHBOARD (all of it)"].append((time.perf_counter() - began) * 1000)

    async def open_trip(self):
        await self.get("trip", f"/trips/{self.trip}")
        await self.get("members", f"/trips/{self.trip}/members")

    async def expenses(self):
        await asyncio.gather(self.get("expense list", f"/trips/{self.trip}/expenses"), self.get("expense totals", f"/trips/{self.trip}/expenses/summary"))

    async def search(self):
        await self.get("search trips", "/trips", params={"search": "Trip"})
        await self.get("search expenses", f"/trips/{self.trip}/expenses", params={"q": "seed"})

    async def balances(self):
        await asyncio.gather(
            self.get("balances", f"/trips/{self.trip}/balances"),
            self.get("suggested payments", f"/trips/{self.trip}/settlement-recommendations"),
            self.get("payments", f"/trips/{self.trip}/settlements"),
        )

    async def notifications(self):
        await self.get("notifications", "/notifications")

    async def report(self):
        await self.get("report", f"/trips/{self.trip}/reports/overview")

    async def csv(self):
        await self.get("CSV export", f"/trips/{self.trip}/reports/export/csv")

    async def add_expense(self):
        title, amount = f"Load {uuid.uuid4().hex}", random.randint(1, 300_000)
        body = {
            "title": title, "amount_minor": amount, "category_id": "food_dining", "expense_date": TODAY,
            "payers": [{"user_id": self.id, "amount_minor": amount}], "participants": [{"user_id": p.id} for p in self.group],
        }
        key = {"Idempotency-Key": uuid.uuid4().hex}
        twice = await asyncio.gather(*(self.call("add expense", "POST", f"/trips/{self.trip}/expenses", json=body, headers=key, instance=i % len(self.clients), expect=(409,)) for i in range(2)))
        good = [r.json()["id"] for r in twice if r is not None and r.status_code in (200, 201)]
        if good:
            self.added[title] = amount
        if len(set(good)) > 1:
            self.stats.unexpected["DUPLICATE EXPENSE"] += 1

    async def edit_expense(self):
        r = await self.get("expense list", f"/trips/{self.trip}/expenses", params={"created_by": self.id, "q": "Load"})
        mine = [e for e in (r.json()["items"] if r is not None and r.status_code == 200 else []) if e["title"] in self.added]
        if not mine:
            return await self.add_expense()
        e, amount = random.choice(mine), random.randint(1, 300_000)
        changes = {"version": e["version"], "amount_minor": amount, "payers": [{"user_id": self.id, "amount_minor": amount}]}
        r = await self.call("edit expense", "PATCH", f"/trips/{self.trip}/expenses/{e['id']}", json=changes, expect=(409,))
        if r is not None and r.status_code == 200:
            self.added[e["title"]] = amount

    async def settle(self):
        """Report the payment Tripzy suggests; its receiver confirms, twice at once, on different processes."""
        r = await self.get("suggested payments", f"/trips/{self.trip}/settlement-recommendations")
        mine = [s for s in (r.json()["items"] if r is not None and r.status_code == 200 else []) if s["payer"]["id"] == self.id and s["remaining_minor"] > 0]
        if not mine:
            return await self.balances()
        s = mine[0]
        # 422: somebody changed the balances in between, and the server noticed.
        r = await self.call(
            "report payment", "POST", f"/trips/{self.trip}/settlements", expect=(409, 422), headers={"Idempotency-Key": uuid.uuid4().hex},
            json={"payer_id": self.id, "receiver_id": s["receiver"]["id"], "amount_minor": max(1, s["remaining_minor"] // 2), "payment_method": "upi"},
        )
        if r is None or r.status_code not in (200, 201):
            return
        receiver = next(p for p in self.group if p.id == s["receiver"]["id"])
        path = f"/trips/{self.trip}/settlements/{r.json()['id']}/confirm"
        twice = await asyncio.gather(*(receiver.call("confirm payment", "POST", path, instance=i % len(self.clients), expect=(409,)) for i in range(2)))
        if sum(1 for x in twice if x is not None and x.status_code == 200) == 1:
            self.confirmed.append(r.json()["id"])
        else:
            self.stats.unexpected["PAYMENT CONFIRMED NOT EXACTLY ONCE"] += 1

    async def create_trip(self):
        await self.call("create trip", "POST", "/trips", json={"name": f"New {uuid.uuid4().hex[:6]}", "destination": "Ooty", "cover_id": "cover-beach", "start_date": TODAY, "end_date": TODAY})

    async def invite(self):
        # 429: thirty invitations an hour per person, as designed.
        await self.call("invite", "POST", f"/trips/{self.trip}/invitations", json={"emails": [f"{uuid.uuid4().hex[:10]}@example.com"], "role": "member"}, expect=(403, 429))

    async def snoop(self):
        """Somebody else's trip: must look as if it didn't exist."""
        for path in (f"/trips/{self.other}", f"/trips/{self.other}/balances", f"/trips/{self.other}/expenses"):
            r = await self.get("other people's trip", path, expect=(404,))
            if r is not None and r.status_code != 404:
                self.stats.unexpected["DATA LEAK"] += 1

    ACTIONS = (
        ("dashboard", 14), ("open_trip", 16), ("expenses", 16), ("balances", 12), ("notifications", 8), ("report", 5), ("search", 6),
        ("add_expense", 10), ("edit_expense", 5), ("settle", 8), ("create_trip", 2), ("invite", 1), ("csv", 1), ("snoop", 1),
    )

    async def live(self, until: float, ramp: float) -> None:
        async def check_for_changes():
            while time.perf_counter() < until:
                await asyncio.sleep(10)
                await self.get("check for changes", "/updates")

        await asyncio.sleep(random.random() * ramp)
        checks = asyncio.create_task(check_for_changes())
        await self.dashboard()
        names, weights = zip(*self.ACTIONS, strict=True)
        while time.perf_counter() < until:
            await asyncio.sleep(random.uniform(1, 4))
            await getattr(self, random.choices(names, weights)[0])()
        checks.cancel()
        await asyncio.gather(checks, return_exceptions=True)


async def scenario(count: int, seconds: float, bases: list[str], sql) -> bool:
    import httpx2 as httpx

    stats = Stats()
    limits = httpx.Limits(max_connections=300, max_keepalive_connections=300)
    clients = [httpx.AsyncClient(base_url=b, timeout=30, limits=limits, trust_env=False) for b in bases]
    people = [Person(n, clients, stats) for n in range(count)]
    trips = [r[0] for r in sql("SELECT id FROM trips ORDER BY created_at")]
    signed_in = await asyncio.gather(*(p.sign_in() for p in people))  # everybody in the same moment: the worst case
    for n, p in enumerate(people):
        p.trip, p.other = str(trips[n // GROUP]), str(trips[(n // GROUP + 1) % len(trips)])
        p.group = people[n // GROUP * GROUP : (n // GROUP + 1) * GROUP]

    peak = 0

    async def watch_connections():
        nonlocal peak
        while True:
            peak = max(peak, (await asyncio.to_thread(sql, "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"))[0][0] - 1)
            await asyncio.sleep(0.5)

    watcher = asyncio.create_task(watch_connections())
    began = time.perf_counter()
    await asyncio.gather(*(p.live(began + seconds, seconds * 0.15) for p in people))
    took = time.perf_counter() - began
    watcher.cancel()

    # --- Is everything exactly as the people left it? --------------------------------------
    wrong: list[str] = []
    rows = {r[0]: r[1] for r in sql("SELECT title, amount_minor FROM expenses WHERE title LIKE 'Load %'")}
    doubled = sql("SELECT title FROM expenses WHERE title LIKE 'Load %' GROUP BY title HAVING count(*) > 1")
    if doubled:
        wrong.append(f"{len(doubled)} duplicate expenses")
    for p in people:
        for title, amount in p.added.items():
            if rows.get(title) != amount:
                wrong.append(f"expense lost or different: {title}")
    confirmed = {str(r[0]) for r in sql("SELECT id FROM settlements WHERE status = 'confirmed'")}
    wrong += [f"payment not confirmed: {s}" for p in people for s in p.confirmed if s not in confirmed]
    for p in people[::GROUP]:
        b = (await clients[0].get(f"/api/v1/trips/{p.trip}/balances", headers=p.headers)).json()
        if sum(m["adjusted_minor"] for m in b["members"]) != 0:
            wrong.append(f"balances of {p.trip} don't add up to zero")
        if not b["integrity"]["ok"]:
            wrong.append(f"integrity check failed: {b['integrity']['issues'][:2]}")
    if sql("SELECT 1 FROM expenses e JOIN (SELECT expense_id, sum(share_amount_minor) s, sum(paid_amount_minor) p FROM expense_splits GROUP BY 1) x ON x.expense_id = e.id WHERE e.status = 'active' AND (x.s <> e.amount_minor OR x.p <> e.amount_minor)"):
        wrong.append("shares don't add up to their expense")
    for c in clients:
        await c.aclose()

    requests = sum(stats.status.values())
    everything = [m for k, v in stats.ms.items() if not k.startswith("DASHBOARD") for m in v]
    bad = sum(stats.unexpected.values())
    five = sum(n for s, n in stats.status.items() if isinstance(s, int) and s >= 500)
    print(f"\n=== {count} people, {took:.0f} s: {requests} requests ({requests / took:.0f}/s), p50 {at(everything, .5)} ms, p95 {at(everything, .95)} ms, p99 {at(everything, .99)} ms")
    print(f"    statuses {dict(sorted(stats.status.items(), key=str))}; 5xx {five}; unexpected {bad} ({bad / requests:.2%}) {dict(stats.unexpected) or ''}")
    print(f"    signed in {sum(signed_in)}/{count}; database connections at most {peak}; expenses saved {sum(len(p.added) for p in people)}, payments confirmed {sum(len(p.confirmed) for p in people)}")
    print(f"    data check: {'EXACT' if not wrong else wrong[:5]}")
    for kind, ms in sorted(stats.ms.items(), key=lambda x: -at(x[1], .95)):
        print(f"      {kind:24} n={len(ms):5} p50={at(ms, .5):5} p95={at(ms, .95):5} p99={at(ms, .99):5} max={round(max(ms)):5} ms")
    sys.stdout.flush()
    return not wrong and not bad


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pg-url", required=False)
    parser.add_argument("--users", type=int, nargs="+", default=[5, 10, 30, 40, 50])
    parser.add_argument("--seconds", type=float, default=60)
    parser.add_argument("--instances", type=int, default=2)
    parser.add_argument("--seed", type=int)
    options = parser.parse_args()
    if options.seed:
        seed(options.seed)
        return
    if not options.pg_url or "test" not in urlparse(options.pg_url).path:
        sys.exit("--pg-url must name a disposable database whose name contains 'test'. It will be emptied.")
    import psycopg

    def sql(statement: str):
        with psycopg.connect(options.pg_url, autocommit=True) as connection:
            return connection.execute(statement).fetchall()

    ok = True
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        env = environment(options.pg_url, folder)
        for users in options.users:
            subprocess.run([sys.executable, __file__, "--seed", str(max(users, GROUP * 2))], cwd=BACKEND, env=env, check=True)
            ports = range(FIRST_PORT, FIRST_PORT + options.instances)
            servers = [
                subprocess.Popen(
                    [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--no-access-log", "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1"],
                    cwd=BACKEND, env=env, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                )
                for port in ports
            ]
            try:
                import urllib.request

                for port in ports:
                    for _ in range(100):
                        try:
                            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/health/ready", timeout=1)
                            break
                        except OSError:
                            time.sleep(0.2)
                ok = asyncio.run(scenario(users, options.seconds, [f"http://127.0.0.1:{p}" for p in ports], sql)) and ok
            finally:
                for server in servers:
                    server.terminate()
                for server in servers:
                    server.wait(10)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
