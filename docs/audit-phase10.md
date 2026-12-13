# Phase 10 audit

11 December 2026. Covers the code in this repository and a read-only look at the Neon database. **Nothing is deployed**, so nothing here describes a production environment.

## Findings

### Critical

| Finding | Status |
|---|---|
| None of the code has been committed, and there is no remote copy. A disk failure loses the project | **Open** |

### High

| Finding | Status |
|---|---|
| A brief network failure signed people out | Fixed: only a 401 or 403 ends a session |
| A crash, or an old tab after a release, left a raw error screen | Fixed: recovery page, and the error is reported |
| A role change made at the same moment as a write could be missed, letting a demoted person's change through | Fixed: the trip is locked before the role is read |
| A database outage gave 500, and the only health check couldn't tell a dead process from a dead database | Fixed: 503, with `/health/live` and `/health/ready` |
| Production would start with unsafe settings (http addresses, rate limits off, several workers without shared events) | Fixed: it refuses to start |
| Prepared statements can fail behind Neon's pooler | Fixed, but not tried against Neon |
| Trip settings had no details form, members or permissions | Fixed |
| No hosting, backups, monitoring or scheduled jobs | **Open**: [deployment.md](deployment.md) |
| Concurrent changes weren't retested on PostgreSQL after this phase's locking change; SQLite can't prove them | **Open** |

### Medium

| Finding | Status |
|---|---|
| No request ids, structured logs, body-size limit or limit on changes | Fixed |
| A long name made the expense form 405 px wide on a 320 px phone | Fixed; the page is now in the automatic screen check |
| Accepting or declining an invitation from the dashboard had no rate limit | Fixed |
| The balance check rereads every expense: 71 ms at 300 expenses, and it grows with them | Open. Fine for normal trips. It protects the figures, so it wasn't changed |
| Rate limits are per process | Open. Run one process, or use a shared store |
| Invitation emails are sent while the admin waits. Ten slow ones outlast the browser's 20-second timeout | Open |
| No account deletion or data export | Open: [privacy.md](privacy.md) |
| `backend/.env` sets `MAIL_BACKEND` twice (`file`, then `smtp`; the last wins) | Open: remove one |

### Low

| Finding | Status |
|---|---|
| Registering reveals whether an email is taken | Open; rate limited |
| Ten wrong passwords lock that email's sign-in for 15 minutes, for its owner too | Open; a deliberate trade |
| Signing out offline leaves the server session until it expires | Open |
| The main JavaScript file is 511 kB (163 kB compressed); reports add 456 kB when opened | Open |

## Tests

| Suite | Passed | Failed | Skipped |
|---|---|---|---|
| Backend, SQLite | 638 | 0 | 8, which need PostgreSQL |
| Frontend | 336 | 0 | 0 |
| End-to-end, in Edge (12 new in Phase 10; all earlier phases included) | 69 | 0 | 0 |
| Production build; `npm audit` | OK; no known vulnerabilities | | |

The new end-to-end tests follow four people through the whole product against the database, then cover a lost reply, double clicks, being offline, an unreachable server, an expired session, simultaneous edits, archiving and removal.

An earlier complete run had two failures, both a sign-in that took longer than five seconds to save. They passed in two later runs. The most likely cause is the test computer's disk: a separate program doing nothing but small saves also stalled, for up to 1.7 seconds. That wasn't proved.

## Load test

`backend/tests/load/loadtest.py`: one API process, **a temporary SQLite database**, client and server on the same Windows PC, rate limits off, one trip with 8 members and 300 expenses, 5 seconds per row. Each virtual user sends requests back to back with no pause, so ten are far busier than ten people.

| | 1 user: typical (p50) | 1 user: p95 | 10 users: requests/s | 10 users: p95 |
|---|---|---|---|---|
| Liveness check | 2 ms | 3 ms | 918 | 14 ms |
| Trip list | 7 ms | 8 ms | 170 | 194 ms |
| One trip | 5 ms | 7 ms | 198 | 161 ms |
| Dashboard summary | 11 ms | 13 ms | 90 | 603 ms |
| Expense list | 16 ms | 19 ms | 46 | 287 ms |
| Notifications | 10 ms | 11 ms | 103 | 110 ms |
| Activity | 9 ms | 11 ms | 109 | 104 ms |
| Report | 16 ms | 17 ms | 97 | 125 ms |
| **Balances** | 71 ms | 136 ms | **8** | **1,290 ms** |
| **Suggested payments** | 72 ms | 147 ms | **8** | **1,353 ms** |
| CSV export | 118 ms | 192 ms | 4 | 2,674 ms |
| PDF export | 314 ms | 388 ms | 2 | 5,711 ms |

| | 1 user: typical | 5 users: requests/s | 5 users: p95 |
|---|---|---|---|
| Sign in (password hashing is slow on purpose) | 60 ms | 27 | 216 ms |
| Create a trip | 14 ms | 60 | 295 ms |
| Add an expense | 40 ms | 20 | 510 ms |

| Mixed use, 5% changes | Requests/s | Typical | p95 | Errors |
|---|---|---|---|---|
| 10 users | 33 | 82 ms | 1.8 s | 0 |
| 25 users | 29 | 499 ms | 3.2 s | 0 |
| 50 users | 10 | 5.6 s | 11.3 s | **7 of 121 (503)** |

| Live connections | Opened | Received one event | From sending the expense: typical | Slowest |
|---|---|---|---|---|
| 20 | 20 | 20 | 36 ms | 39 ms |
| 50 | 50 | 50 | 40 ms | 43 ms |
| 80 | 80 | 80 | 45 ms | 50 ms |

Balances added up to zero afterwards.

**What this shows.** The one-user times and the cost of balances are real. One process saturates at about 30 mixed requests a second on this machine with a large trip. **What it doesn't show** is production capacity: SQLite lets one writer in at a time, and opening a trip runs a small UPDATE (to activate trips whose date has come), so under SQLite even reading queues for the write lock. PostgreSQL doesn't work that way, but it adds network time. No claim is made about 100, 1,000 or 10,000 users. Repeat it on a disposable PostgreSQL database with `--pg-url`.

## Scorecard

PASS: verified this phase by running it. PARTIAL: works, with a stated gap. NOT VERIFIED: needs something that wasn't available.

| Area | Result | Evidence and gap |
|---|---|---|
| Authentication | PASS | Register, verify, sign in, renew, revoke; end-to-end |
| Authorization | PASS | Every trip endpoint refuses strangers; viewers change nothing; members refused settings |
| Trip management | PASS | |
| Invitations | PASS | With emails saved to files; real delivery isn't included |
| Expenses | PASS | Database rows checked; no duplicates on retry or double click |
| Splitting engine | PASS | Property tests; to the paisa |
| Balances | PASS | Equal the sum of the rows at every step |
| Settlements | PASS | Pending never counts; only the receiver confirms |
| Notifications | PARTIAL | In-app PASS; real email not sent |
| Activity history | PASS | |
| Reports | PASS | |
| Exports | PASS | CSV and PDF opened and compared |
| Trip settings | PASS | New this phase |
| Real-time | PARTIAL | PASS with one process; several processes weren't run together |
| Database | PARTIAL | Neon is at the latest revision (read-only check). Concurrency on PostgreSQL wasn't retested |
| Performance | PARTIAL | Measured on SQLite only; balances are slow on big trips |
| Security | PARTIAL | No known serious hole; `npm audit` clean. Python dependencies weren't scanned, and no outside test was done |
| Responsive UI | PASS | 11 sizes, 320 to 2560 px. Screen readers and real phones weren't tried |
| Monitoring | PARTIAL | Logs and health checks exist; nothing is watching them |
| Backups | NOT VERIFIED | Needs the Neon console |
| Deployment | NOT VERIFIED | No host exists |
