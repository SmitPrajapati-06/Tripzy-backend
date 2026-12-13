# Tripzy

Group trip expense management and bill splitting. This repository contains:

- **Phase 1: authentication and user management.** Registration, email verification, login with "Remember me", token refresh, logout, forgot/reset password, profile management, an avatar gallery, and the trip-level role and permission foundation.
- **Phase 2: trip creation and management.** Create trips with a cover from a local gallery; My Trips with search, filters, sorting and pagination; trip overview; editing; the status lifecycle (upcoming, active, completed, archived); archive and restore; and creator-only soft delete.
- **Phase 3: members and invitations.** Per-trip roles (Admin, Member, Viewer); email invitations with a branded email; shareable invitation links with expiry and usage limits; accept and decline; role changes; removing members and leaving a trip with last-admin protection; invitation management (resend, revoke, regenerate); and a membership history.
- **Phase 4: expense management.** Add, view, edit and soft-delete trip expenses: 12 categories, several payers whose contributions must add up to the total, individually chosen participants, and a stored split configuration (equal, custom amounts, percentages, shares). The expense list has summary cards, search, filters, sorting and pagination. Every change is recorded in the trip history. Money is stored as integer minor units (paise).
- **Phase 5: the expense-splitting engine.** The backend calculates every expense's split exactly, in integer paise: each person's share, what they paid and their **per-expense net position** (paid − share). It supports equal, custom-amount, percentage and share-based splits for any selection of members, and several payers. Remainders are distributed deterministically (largest remainder), so shares always add up to the total and nets to zero. Results are stored with a full revision history and recalculated when an edit changes the money. The form shows a live estimate; the expense page shows the saved breakdown.
- **Phase 6: balances and settlements.** A Settlements tab shows each member's trip-wide balance (paid, share, net, and what they still owe or get back after confirmed payments), suggested payments that settle everyone, and a payment history. Members report payments they made (the receiver confirms or rejects them) or record payments they received (confirmed at once). Only confirmed payments change balances. Every rejected, cancelled or reversed payment is kept with its reason. Balances are checked against the saved splits, and any mismatch is reported, never silently fixed. **Tripzy records reported payments; it doesn't move money or verify bank, UPI or cash transfers.**

- **Phase 7: dashboard and notifications.** A dashboard with backend-calculated totals, trips, pending actions and recent activity; persisted in-app notifications with a bell, a notification center and preferences; notification emails through a retrying outbox; and live updates over an authenticated WebSocket, with polling as the fallback.
- **Phase 8: activity history (audit trail).** A permanent, append-only record of what happened on every trip: who did it, when, and what changed, saved in the same transaction as the change. Each trip has an Activity tab with search, filters, paging and live updates; account events are private to their owner.
- **Phase 9: reports and analytics.** A Reports tab with spending by category, member, time and budget; date and other filters; and CSV and PDF exports. Every number comes from the saved expenses, splits and balances.

- **Phase 10: integration and production readiness.** A complete Trip settings page (general, members, permissions, archive and delete), one test of the whole product with four people, and hardening: request ids and structured logs, live/ready health checks, write rate limits, safe production configuration, crash and offline screens.

> **Status:** Phases 1–10 are implemented. The live Neon schema is at `0008_phase8_activity_history`; Phases 9 and 10 need no migration.
> Nothing is deployed. What stands between here and a launch is in [the Phase 10 audit](docs/audit-phase10.md).

## Documentation

| | |
|---|---|
| [Architecture](docs/architecture.md) | How the parts fit together; live updates and their limits |
| [Database and migrations](docs/database.md) | Rules, connections, changing the schema |
| [Deployment, backup and recovery](docs/deployment.md) | What to run, checklist, rollback, restoring |
| [Operations and troubleshooting](docs/operations.md) | Health checks, logs, common problems |
| [Privacy and data retention](docs/privacy.md) | What is stored, who sees it, for how long |
| [Phase 10 audit](docs/audit-phase10.md) | Findings, test results, load test, scorecard |
| This file | Setup, environment variables, API, design decisions, limitations |

---

## Tech stack

| Layer | Technology |
|---|---|
| Frontend | React 19, Redux Toolkit, React Router 8, Tailwind CSS 4, Axios, Lucide icons, Recharts 3, Vite 8 |
| Backend | Python 3.12+ (tested on 3.14), FastAPI, SQLAlchemy 2, Alembic, Pydantic 2, fpdf2 (PDF) |
| Database | Neon PostgreSQL (psycopg 3 driver) |
| Auth | Argon2id password hashing, JWT access tokens (PyJWT), rotating opaque refresh tokens in HttpOnly cookies |
| Tests | pytest (backend), Vitest + Testing Library (frontend), Playwright (end-to-end) |

## Project structure

```
Tripzy/
├── backend/
│   ├── app/
│   │   ├── api/               # HTTP layer: dependencies, cookies, v1 routes (auth, users, trips, members, expenses, splits)
│   │   ├── core/              # config, security (hashing/JWT), errors, rate limiting,
│   │   │                      #   validation rules, trip-role permissions, trip cover catalogue,
│   │   │                      #   expense categories, money formatting
│   │   ├── db/                # engine/session, declarative base, UTC datetime type
│   │   ├── models/            # SQLAlchemy models (users, tokens, trips, members, invitations, expenses)
│   │   ├── schemas/           # Pydantic request/response schemas
│   │   ├── repositories/      # data access (queries only)
│   │   ├── services/          # business logic: auth, user profile, email, trips, members, expenses,
│   │   │                      #   splitting/ (Phase 5 engine, pure) + split_service
│   │   ├── middleware/        # security headers
│   │   ├── scripts/           # inspect_db (pre-migration check), cleanup_tokens
│   │   └── main.py            # FastAPI application factory
│   ├── alembic/               # migrations (env.py reads DATABASE_URL)
│   ├── tests/                 # pytest suite
│   ├── .env.example
│   ├── requirements.txt / requirements-dev.txt
│   └── alembic.ini / pytest.ini
├── frontend/
│   ├── src/
│   │   ├── app/               # Redux store
│   │   ├── features/          # auth, user, notifications, trips, members, expenses slices
│   │   ├── services/          # Axios client (refresh handling), auth, user & trip API
│   │   ├── components/        # UI kit (Button, TextField, TextArea, Select, Dialog, Toaster…),
│   │   │                      #   avatars, trips/* (TripCard, CoverPicker, TripForm, …),
│   │   │                      #   expenses/* (summary cards, list items, form sections)
│   │   ├── layouts/           # AuthLayout (split screen), AppLayout (header + mobile tab bar)
│   │   ├── pages/             # auth/*, profile/*, trips/*, Dashboard, NotFound
│   │   ├── routes/            # route table + Protected/PublicOnly guards
│   │   ├── hooks/ utils/      # useForm, useTripQuery, validation, API errors, catalogues,
│   │   │                      #   money.js (exact minor-unit maths), expenseForm.js,
│   │   │                      #   splitEngine.js (live split estimate)
│   │   ├── assets/avatars/    # 25 local SVG avatars + catalog.json
│   │   ├── assets/covers/     # 15 local SVG trip covers + catalog.json
│   │   └── test/              # test setup and helpers
│   ├── e2e/                   # Playwright specs + isolated backend launcher
│   ├── brand/                 # logo source (tripzy-logo-source.png) + vector mark (tripzy-mark.svg)
│   ├── public/                # favicons, PWA icons, manifest, og-image, brand/ exports
│   ├── scripts/               # generate-avatars.mjs, generate-covers.mjs, generate-brand.mjs
│   └── .env.example
├── .gitignore
└── README.md
```

Each app has its own `.env.example` instead of one shared file at the root, because the two apps read different variables at different times: the backend at runtime, and Vite at build time.

---

## Getting started

### Prerequisites

- Python 3.12 or newer
- Node.js 20 or newer (tested on 24)
- A Neon PostgreSQL project (for running the real app)

### 1. Backend

```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env        # then edit .env (see "Remaining setup")
```

Generate a JWT secret for `.env`:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

### 2. Database (Neon)

Only after `DATABASE_URL` in `backend/.env` points to your Neon database:

```bash
cd backend
python -m app.scripts.inspect_db      # read-only: lists existing tables and the current revision
python -m alembic upgrade head        # applies 0001 (auth) … 0007 (notifications), 0008 (activity history)
python -m alembic current             # should print 0008_phase8_activity_history (head)
python -m app.scripts.backfill_splits # reports expenses saved before Phase 5; add --apply to calculate them
python -m app.scripts.reconcile_balances  # Phase 6 balance check (report only); --apply recalculates broken splits
```

All migrations are purely additive and never drop or recreate existing tables. `0002` only creates `trips` and `trip_members`; its downgrade refuses to run while any trip exists. `0003` creates `trip_invitations` and `trip_activities` and adds columns to `trip_members` (existing members become `active`, with `joined_at` set from `created_at`); its downgrade refuses to run while any invitation, activity entry or former member exists. `0004` creates `expense_categories` (seeded with the 12 categories), `expenses`, `expense_payers` and `expense_participants`, and adds a nullable `expense_id` column to `trip_activities`; its downgrade refuses to run while any expense or expense history exists. `0005` creates `expense_split_calculations` and `expense_splits`, and relaxes the `expense_participants.split_value` check from `> 0` to `>= 0` (every existing row satisfies both); its downgrade refuses to run while any calculation or zero split value exists. Existing expenses get their split from `backfill_splits`, which only fills in expenses that have none and never changes one that has a calculation. `0006` creates `settlements` and adds a nullable `settlement_id` column to `trip_activities`; nothing is backfilled (balances are calculated on request), and its downgrade refuses to run while any settlement or settlement activity exists.

> Use `python -m alembic` with the Tripzy virtual environment activated. A bare `alembic` command may resolve to another project's virtual environment on your `PATH` and fail with `ModuleNotFoundError: No module named 'app'`.

### 3. Run the backend

```bash
cd backend
uvicorn app.main:app --reload --port 8000
```

- Swagger UI: <http://localhost:8000/docs>
- ReDoc: <http://localhost:8000/redoc>
- Health checks: <http://localhost:8000/api/v1/health/live> (the process) and <http://localhost:8000/api/v1/health/ready> (and the database)

If configuration is missing, the backend refuses to start and lists exactly which variables are required.

### 4. Frontend

```bash
cd frontend
npm install
npm run dev            # http://localhost:5173
```

The Vite dev server proxies `/api` to `http://localhost:8000`, so the browser sees a single origin and the HttpOnly refresh cookie works with no extra CORS setup.

---

## Setup: Neon and SMTP

### Neon PostgreSQL (configured)

Neon is configured, and the schema is at `0008_phase8_activity_history`. To set up another environment:


1. In the Neon console, open the project, choose the database and role, and copy the **connection string** from *Connection Details*.
2. Put it in `backend/.env` as `DATABASE_URL=postgresql://USER:PASSWORD@HOST.neon.tech/DB?sslmode=require`. Keep `sslmode=require`. The `postgresql://` scheme is switched to the psycopg 3 driver automatically. Either the pooled or the direct endpoint works; use the **direct** endpoint for running migrations.
3. Run `python -m app.scripts.inspect_db`. If it warns about existing tables named `users`, `refresh_tokens`, `email_verification_tokens`, `password_reset_tokens`, `trips` or `trip_members` that are not under Alembic control, review them before migrating.
4. Run `alembic upgrade head`, then start the backend and open `/api/v1/health`, which should return `{"status":"ok","database":"ok"}`.
5. Optional: run the backend tests against PostgreSQL in a throwaway schema (see [Testing](#testing)).

### SMTP (required for real email delivery)

Set these in `backend/.env`:

```
MAIL_BACKEND=smtp
MAIL_FROM=no-reply@your-domain.com
MAIL_FROM_NAME=Tripzy
SMTP_HOST=smtp.your-provider.com
SMTP_PORT=587               # 587 + STARTTLS, or 465 + SSL
SMTP_USERNAME=...
SMTP_PASSWORD=...
SMTP_USE_STARTTLS=true
SMTP_USE_SSL=false
FRONTEND_URL=https://your-frontend-domain    # used to build links in emails
```

Any SMTP provider works (Amazon SES, SendGrid, Mailgun, Postmark, Gmail with an app password, and so on). Production (`ENVIRONMENT=production`) refuses to start unless `MAIL_BACKEND=smtp`.

**Local development without SMTP:** the default is `MAIL_BACKEND=file`. Emails are **not delivered**. Each one is saved as an `.eml` file in `backend/.dev_mail/`, and the backend logs a warning saying it was not delivered. Open the file to click the verification or reset link. To test real delivery locally without a provider, run a catch-all SMTP server such as [Mailpit](https://mailpit.axllent.org/) and set `MAIL_BACKEND=smtp`, `SMTP_HOST=localhost`, `SMTP_PORT=1025`, `SMTP_USE_STARTTLS=false`.

---

## Environment variables

### Backend (`backend/.env`)

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `DATABASE_URL` | **yes** | – | Neon connection string |
| `JWT_SECRET_KEY` | **yes** | – | HMAC secret for access tokens (at least 32 characters) |
| `ENVIRONMENT` | | `development` | `development`, `test` or `production` (production disables /docs, forces secure cookies and SMTP) |
| `FRONTEND_URL` | | `http://localhost:5173` | Base URL for links in emails |
| `CORS_ORIGINS` | | `http://localhost:5173` | Comma-separated list of allowed browser origins |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | | `15` | Access-token lifetime |
| `SESSION_REFRESH_TTL_HOURS` | | `12` | Session lifetime without "Remember me" |
| `REMEMBER_ME_REFRESH_TTL_DAYS` | | `30` | Session lifetime with "Remember me" |
| `EMAIL_VERIFICATION_TOKEN_EXPIRE_HOURS` | | `24` | Verification-link lifetime |
| `PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` | | `30` | Reset-link lifetime |
| `COOKIE_SECURE` | | `true` in production | Secure flag on the refresh cookie |
| `COOKIE_SAMESITE` | | `strict` | Set to `none` (with `COOKIE_SECURE=true`) only if the API is on a different site from the frontend |
| `COOKIE_DOMAIN` | | unset | Cookie domain |
| `MAIL_BACKEND` | | `file` | `smtp` or `file` (`memory` is for tests only) |
| `MAIL_FROM`, `MAIL_FROM_NAME`, `MAIL_OUTBOX_DIR` | | | Sender details; local outbox directory |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_USE_STARTTLS`, `SMTP_USE_SSL` | with `smtp` | | SMTP server settings |
| `INVITATION_EMAIL_EXPIRE_DAYS` | | `7` | Lifetime of an email invitation (1–30) |
| `INVITATION_LINK_DEFAULT_EXPIRE_DAYS` | | `7` | Documented default for shareable links; the admin picks 1–30 days per link |
| `INVITATION_LINK_DEFAULT_MAX_USES` | | `25` | Documented default usage limit for shareable links |
| `INVITATION_RESEND_COOLDOWN_SECONDS` | | `60` | Minimum time between two sends of the same email invitation (skipped after a failed send) |
| `INVITATION_MAX_SENDS` | | `5` | Maximum sends (first send plus resends) per email invitation |
| `EXPENSE_MAX_AMOUNT_MINOR` | | `1000000000` | Largest single expense in minor units (default ₹1,00,00,000.00). The frontend checks the same default; the backend is authoritative. |
| `NOTIFICATION_RETENTION_DAYS` | | `180` | Age at which `cleanup_tokens` deletes notifications |
| `REALTIME_BACKEND` | | `memory` | `memory` (one API process) or `postgres` (several, through LISTEN/NOTIFY) |
| `REALTIME_DATABASE_URL` | with `postgres` | – | A **direct** (non-pooler) connection string |
| `REALTIME_SESSION_CHECK_SECONDS` | | `60` | How often an open socket's session is re-checked |
| `RATE_LIMIT_ENABLED` | | `true` | All rate limits; must be on in production |
| `RATE_LIMIT_BACKEND` | | `memory` | `memory` (one process) or `database` (shared by all; needs migration 0009). Vercel requires `database` |
| `CRON_SECRET`, `PROXY_SECRET` | on Vercel | – | Protect the scheduled jobs and the client address passed on by the frontend. See [Deploying to Vercel](docs/deployment-vercel.md) |
| `LOG_LEVEL` | | `INFO` | Logging level |
| `LOG_FORMAT` | | `json` in production, else `text` | `json` is one object per line |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | | `5`, `5` | Database connections per process |
| `WEB_CONCURRENCY` | | `1` | Number of API workers. Above 1, production requires `REALTIME_BACKEND=postgres` |

### Frontend (`frontend/.env.local`, optional)

| Variable | Default | Purpose |
|---|---|---|
| `VITE_API_BASE_URL` | `/api/v1` | API base. Keep it relative when the API is served under the same site. |
| `VITE_API_PROXY_TARGET` | `http://localhost:8000` | Where the dev server proxies `/api` |

---

## Implementation decisions

### Sessions and tokens

- **Access token:** a JWT (HS256, 15 minutes) carrying `sub`, `sid` (session id), `ver` (the user's token version), `iss`, `exp` and `jti`. The SPA keeps it **in memory only** (Redux), never in localStorage, so cross-site scripting cannot lift a long-lived credential from storage.
- **Refresh token:** 256 random bits, sent as an `HttpOnly`, `SameSite=Strict` cookie (`Secure` in production) scoped to `Path=/api/v1/auth`, so it is never sent to other endpoints. Only its SHA-256 hash is stored.
- **Rotation and reuse detection:** every `/auth/refresh` call revokes the presented token and issues a new one in the same *family* (one family per login on one device). If an already-rotated token is presented again, the whole family is revoked (the token was likely stolen). The exception is a reuse within 10 seconds, which is treated as a harmless race between two tabs: the API returns `refresh_conflict` and the client retries once.
- **Instant invalidation:** access tokens are checked against the session family, so logout takes effect immediately rather than when the token expires. Changing or resetting the password increments `token_version`, which invalidates every outstanding access token.
- **Remember me:**
  - *Off:* the cookie has no `Max-Age`, so the browser drops it when it closes, and the server session expires after 12 hours of inactivity.
  - *On:* a persistent cookie and a 30-day sliding expiry, renewed on each refresh.
- **Session restore:** on page load the app calls `/auth/refresh` once, but only if a non-sensitive `tripzy.session` flag in localStorage says this browser has signed in before. That avoids a pointless request for first-time visitors. The flag holds no token.
- **Single-flight refresh:** concurrent 401 responses share one refresh request and then retry, so a rotated token is never sent twice.
- **CSRF:** the cookie-authenticated endpoints (`/auth/refresh`, `/auth/logout`) require an `X-Tripzy-Client` header. A cross-site page cannot send that header without a CORS preflight, which only trusted origins pass. This sits alongside the `SameSite=Strict` cookie.

### Email verification and password reset

- Tokens are 256-bit random values, stored hashed, single use and time limited. Requesting a new link invalidates the previous ones.
- Verification and reset links open frontend pages, which send the token to the API with `POST`. Link scanners that only issue `GET` requests therefore cannot consume tokens. The pages then remove the token from the address bar and history, and `<meta name="referrer" content="no-referrer">` keeps it out of `Referer` headers.
- Unverified accounts cannot sign in (403 `email_not_verified`, and the login screen offers to resend the link). Protected endpoints also reject unverified users.
- Forgot-password and resend-verification always return the same response, so they reveal nothing about which emails are registered. Login returns the same 401 for an unknown email and a wrong password, and spends the same hashing time on both.
- A password reset revokes every session. A password change keeps the current device signed in with a fresh session and signs out all other devices.
- Changing the email requires the current password plus a confirmation link sent to the **new** address. The old address gets a notice once the change completes.

### Rate limiting

An in-process sliding-window limiter covers both per-IP limits on every sensitive endpoint and per-account limits on login, forgot-password, resend-verification and re-authentication. With `RATE_LIMIT_BACKEND=memory` (the default) each API process counts for itself. With `database`, all processes share counters in the `rate_limits` table; those use fixed time windows, and a process falls back to its own counts if the table can't be reached.

### Trip-level roles and access control

`app/core/permissions.py` defines `TripRole` (admin, member, viewer), the `TripPermission` vocabulary, the role-to-permission policy, and `ensure_trip_permission()`, which fails closed: a non-member or an unknown role gets nothing. These are **per-trip** roles, and there is no global administrator account.

Each user's role per trip is stored in `trip_members` (Phase 2), and only **active** memberships count (Phase 3):

- **Membership gates everything.** Every trip query joins the caller's membership, so a trip someone is not a member of returns **404 `trip_not_found`**, the same as a trip that doesn't exist. Changing the ID in the URL reveals nothing.
- **Role gates actions.**
  - Viewers and members can view a trip.
  - Admins (`trip:manage_settings`) can edit it, change its status, and archive or restore it.
  - Delete needs `trip:delete` **and** being the trip's creator. Another admin can't delete it.
- **Ownership comes from the session.** The creator is taken from the access token, never from the request body. `TripCreate` forbids extra fields such as `created_by`.
- **The UI follows the backend.** Each trip response lists the caller's `permissions`, and the UI only uses them to show or hide buttons. The backend checks every request.

### Trips (Phase 2)

- **Status lifecycle:**

  | Status | How a trip gets there |
  |---|---|
  | `upcoming` | Created or edited with a start date after today. |
  | `active` | Set automatically once the start date is reached. Upcoming trips are promoted with one scoped `UPDATE` when they are read, so no scheduler is needed. |
  | `completed` | Set manually, and only from `active`. Trips are never completed automatically. |
  | `archived` | Set manually, from any other status. The previous status is saved in `status_before_archive`. |

  - **Reopen:** `PATCH /status` with `active` or `upcoming` on a completed trip. The server picks whichever of the two matches the dates.
  - **Restore:** returns the trip to its previous status. An upcoming or active trip is re-derived from its dates.
  - **Editing dates** on an upcoming or active trip re-derives its status.
  - **Archived trips** are read-only (409 `trip_archived`) and are **never archived automatically**.
  - **"Today" is UTC.**
- **Deletion:** soft delete only. `deleted_at` and `deleted_by` are set, and the row disappears from every query, but nothing is physically removed. Every foreign key to `trips` is `ON DELETE RESTRICT`, so expenses and settlements added in future phases can never be cascaded away. The UI asks the creator to type the trip name to confirm.
- **Concurrent edits:**
  - `trips.version` is SQLAlchemy's `version_id_col`. Two writers racing on the same row get 409 `trip_modified` instead of a lost update.
  - The edit form also sends the `version` it loaded. If someone saved in between, the user sees "Someone else changed this trip" with a **Load latest version** button.
  - Mutations lock the row (`SELECT … FOR UPDATE` on PostgreSQL).
- **Duplicate-safe creation:**
  - The create form sends a random `Idempotency-Key`, generated once per form.
  - Retrying with the same key, for example after a double click or a network blip, returns the original trip (200) instead of creating another.
  - Keys are unique per user: (`created_by`, `client_request_id`).
- **Validation and sanitisation:**
  - Pydantic schemas reject unknown fields.
  - Text is NFC-normalised, control characters are stripped, and whitespace is collapsed. The description keeps single blank lines.
  - Limits: name ≤ 100 characters, destination ≤ 120, description ≤ 2000. Dates are between 2000 and 2100, with the end date on or after the start.
  - The budget is a non-negative `NUMERIC(12,2)`, returned as a two-decimal string so no float rounding happens. The currency is `INR`.
  - The frontend mirrors these rules in `src/utils/tripForm.js`.
- **Covers:** 15 local SVG illustrations (`frontend/src/assets/covers/`, generated by `scripts/generate-covers.mjs`, 2–20 KB each, served as separate cacheable files). Only the cover ID (`cover-beach`, `cover-heritage`, `cover-friends`, `cover-trekking`, `cover-train`, `cover-chill`, …) is stored, and the backend validates it against `app/core/trip_covers.py`. A test keeps the two catalogues in sync. There are no uploads and no cloud storage.
- **Listing performance:**
  - One query returns a page of trips with the creator (joined), the caller's role and the real member count (a correlated subquery). A second query returns the total. Status counts are one grouped query.
  - Relationships are `lazy="raise"`, so an accidental N+1 query fails loudly in tests.
  - Search is a case-insensitive `LIKE` on the name, with `%` and `_` escaped. Destination works the same way.
  - Indexes: `trips(created_by)`, `trips(deleted_at)`, `trips(status, start_date)`, `trip_members(user_id, trip_id)`.
- **Frontend state:**
  - The `trips` Redux slice keeps one normalised cache, so an edit, status change or archive updates the list, the dashboard and the detail page at once.
  - Each list remembers its query. Lists are refetched only when the query changes or a mutation marks them stale. Duplicate in-flight requests are skipped, and responses for superseded queries are ignored.
  - List filters live in the URL (`?q=&destination=&status=&sort=&page=`), so they survive a refresh and work with the back button.

### Members and invitations (Phase 3)

**Role permissions.** Roles are per trip; the policy lives in `app/core/permissions.py`, and every check happens on the backend.

| Capability | Admin | Member | Viewer |
|---|:-:|:-:|:-:|
| View the trip, its members and roles, and the membership history | ✓ | ✓ | ✓ |
| See other members' email addresses | ✓ | – | – |
| Leave the trip | ✓ (not the last admin) | ✓ | ✓ |
| Add expenses (`expense:add`) | ✓ | ✓ | – |
| Invite by email, create, regenerate and revoke links, resend and revoke invitations | ✓ | – | – |
| Change roles, promote to or demote from Admin, remove members, view former members | ✓ | – | – |
| Edit, archive and restore the trip | ✓ | – | – |

- **At least one admin, always.** The last admin cannot be removed, downgraded, or leave (409 `last_admin`). Membership changes lock the trip row (`SELECT … FOR UPDATE` on PostgreSQL), so two admins demoting each other at the same moment can't both succeed.
- **Removal keeps history.** Removing a member, or a member leaving, sets `status` to `removed` or `left`, together with `removed_at` and `removed_by`; the row is never deleted. Access ends immediately, because every trip query joins only `active` memberships. Rejoining later re-activates the same row (one row per trip and user, enforced by a unique constraint), and the history keeps both events.
- **Email invitations:**
  1. An admin invites up to 10 addresses at once, as Member (the default), Viewer or Admin.
  2. Each address is validated on its own, and the response reports one outcome per address: `invited`, `email_failed`, `email_not_delivered`, `already_member`, `already_invited`, `invalid_email` or `duplicate`.
  3. A partial unique index allows only one pending invitation per trip and address.
  4. The invitation row is committed first. The email is then sent **synchronously**, and its real result is stored in `delivery_status` (`sent`, `not_delivered` with `MAIL_BACKEND=file`, or `failed`). The admin is never told an email was sent when it wasn't.
  5. **Resend** retries delivery. The raw token is never stored, so a resend issues a fresh link and the previous one stops working. The expiry date does **not** change. Resends have a 60-second cooldown (none after a failed send) and a cap of 5 sends.
- **Shareable links:**
  - The role is Member or Viewer only. Admin links are rejected by the schema *and* by a database check constraint.
  - Expiry is 1–30 days (default 7). The usage limit is optional, 1–500 (default 25).
  - A trip can have at most 10 active links.
  - The URL is returned **only** in the create or regenerate response. The UI keeps it in memory for the current session so it can be copied again. After that, **Regenerate** issues a new URL with the same settings, usage and expiry, and the old URL stops working.
  - A link whose last use is consumed is closed (shown as "Used up").
- **Tokens:**
  - 256-bit `secrets.token_urlsafe(32)` values. Only the SHA-256 digest is stored.
  - Tokens always travel in a POST body (`/invitations/preview`, `/accept`, `/decline`), never in a URL path, so they stay out of access logs.
  - The `/invite` page removes the token from the address bar. It keeps the token in `sessionStorage` (this tab only) while the visitor signs in, and clears it after accepting or declining.
  - Tokens never appear in logs, API listings or activity metadata. Tests check this.
- **Acceptance:**
  - Accepting requires a signed-in, verified account (Phase 1 rules).
  - An email invitation only works for the account whose verified email matches. The page explains a mismatch and offers **Switch account**.
  - Consumption is a single conditional `UPDATE … WHERE status = 'pending' AND expires_at > now [AND use_count < max_uses]`. Concurrent accepts therefore cannot accept twice or exceed a link's limit; tests check this against PostgreSQL with parallel requests.
  - Expired, revoked, used-up, declined and already-accepted invitations are rejected with specific codes. Expiry is checked on every use, and `cleanup_tokens` also marks stale invitations `expired`.
- **New users.** The invitation page offers **Create account**, which uses the normal Phase 1 registration and verification. After signing in in the same tab, the user returns to the invitation. Pending email invitations also appear on the dashboard ("Trip invitations"; `GET /invitations/mine`), so a user who verified in another tab can still accept.
- **Decline.**
  - An email invitation can be declined by whoever holds the emailed link, even without an account. If the decliner is signed in, the account must match.
  - Once declined, the invitation can't be accepted; the admin can send a new one.
  - Declining a shareable link changes nothing, because the link belongs to many people.
- **Archived or deleted trips.** Archived trips accept no invitations, joins or role changes (409 `trip_archived`). Invitations to deleted trips are invalid.
- **Activity history (`trip_activities`).** Every membership event is appended with the trip, actor, action, target user, invitation and safe metadata (role changes and similar):
  - invited, resent, revoked, accepted, declined;
  - link created, regenerated, revoked;
  - joined via link;
  - role changed, removed, left.

  Invitee email addresses in the feed are shown to admins only. Phase 8 extended this table into the [full activity history](#activity-history-phase-8).
- **Rate limits:**
  - Invitation preview: 60 per 15 minutes per IP.
  - Accept and decline: 30 per 15 minutes per IP.
  - Email invitation batches: 30 per hour per admin.
  - Link creation: 20 per hour per admin.
- **Frontend.**
  - A `members` Redux slice keeps a per-trip cache of members, former members, invitations, links and history. Mutations mark the affected lists stale so open views refetch.
  - Leaving a trip, being removed (a 404), logging out or an expired session drops the cached trip data.
  - Changing your own role refetches the trip, so its permissions update.
  - Copying uses the Clipboard API and falls back to `execCommand('copy')`. If both fail, the link is selected so it can be copied by hand.

### Expenses (Phase 4)

**Permissions.** These are enforced in `app/services/expense_service.py`; the UI only hides what the API would refuse anyway.

| Capability | Admin | Member | Viewer |
|---|:-:|:-:|:-:|
| View expenses, the summary, details and history | ✓ | ✓ | ✓ |
| Add an expense | ✓ | ✓ | – |
| Edit or delete an expense | any | only ones they created | – |
| View deleted expenses (`?status=deleted`, deleted details) | ✓ | – | – |
| View the calculated split and its revision history (Phase 5) | ✓ | ✓ | ✓ |
| Change the split configuration (by editing the expense) | any | only ones they created | – |
| Recalculate a split (Phase 5) | any | only ones they created | – |
| Preview a split (`split-preview`) | ✓ | ✓ | – |

Archived trips are read-only for everyone (409 `trip_archived`). A member's expenses stay on the trip after they leave or are removed. Admins can still edit them, and the departed person keeps their place as a payer or participant (shown as "Former member"). They can't be added to new expenses.

**Workflow.** The form has six sections:

1. **Expense information:** title and notes.
2. **Amount and category:** amount, date, optional time, and the category.
3. **Paid by:** one payer, or several. With several payers, each gets an amount box. A live "₹a of ₹b allocated" line shows what is still to assign (or how much is too much), and a button gives one payer the remaining amount.
4. **Participants:** members are picked one by one, with "All members" and "Clear" shortcuts.
5. **Split:** equal, custom amounts, percentages or shares, with a per-person input and a running total for the non-equal types.
6. **Review and save.**

The backend checks every rule again, whatever the client sends:

- Payer amounts must add up exactly to the total.
- No one can appear twice as a payer or twice as a participant.
- Payers and participants must be active members (people already on an expense may stay when it is edited).
- The currency must be the trip's currency.
- The category must exist and be active.
- The amount must be positive and at most `EXPENSE_MAX_AMOUNT_MINOR`.
- The date must be between 2000-01-01 and one year after the later of today and the trip's end date.
- The split values must be consistent with the split type.

**Money.**

- Amounts are `BIGINT` minor units (paise) in the database and integers (`StrictInt`) in the API. A JSON float such as `1250.75` or a string is rejected with 422.
- The frontend never uses floating-point maths for money: `src/utils/money.js` parses the typed text ("1,250.75") digit by digit into an integer number of paise and formats with `BigInt` and `Intl.NumberFormat` (`₹1,250.75`, with Indian grouping).
- Percentages are stored as basis points, so 33.33% is `3333` and the values must add up to exactly `10000`.

**Dates.**

- `expense_date` is a calendar `DATE` and `expense_time` is a timezone-free `TIME`, both stored exactly as entered. A dinner on 9 December stays on 9 December in every timezone.
- Audit timestamps (`created_at`, `updated_at`, `deleted_at`) are UTC.

**Safe writes.**

- Every write locks the trip row, and an edit or delete also locks the expense row (`SELECT … FOR UPDATE`).
- The expense row, its payers and participants, and the history entry are committed in **one transaction**.
- Edits are optimistic: the client sends the `version` it loaded, and a stale version returns 409 `expense_modified`. The UI then offers "Load latest version". SQLAlchemy's `version_id_col` is a second guard.
- Creating is idempotent. The form sends an `Idempotency-Key` header, stored as `client_request_id` and unique per creator, so a double-click or a retry after a timeout never creates a duplicate.
- Editing the amount, payers, participants or split asks for confirmation first.

**Soft delete.** Deleting sets `status = 'deleted'`, `deleted_at` and `deleted_by`; a CHECK constraint keeps these three consistent. The rows are never removed. Deleted expenses leave every list and total; admins can still open them from the "Deleted" view.

**History.** `trip_activities` gains `expense_id`. Three actions are recorded: `expense_created`, `expense_updated` and `expense_deleted`. An update stores a `changes` object with before and after values, payer snapshots, and the participants added or removed. Saving without changes records nothing. The history appears on the expense page and in the trip's activity feed.

**Out of scope for Phase 4:** balances, debt simplification, settlements, UPI, receipts, OCR, multiple currencies and offline sync. Share calculation was added in Phase 5 (below).

### Splitting engine (Phase 5)

**Where it lives.** The math is in `backend/app/services/splitting/`. It is made of pure functions with no database or HTTP access, and no floating point:

| Module | Role |
|---|---|
| `types.py` | Input and output value objects. Money is always `int` minor units. |
| `validators.py` | Structural rules: payer total, duplicates, split values. Raises `SplitError`, which becomes a 422. |
| `allocators.py` | The integer largest-remainder allocator, and the equal, exact, percentage and share methods. |
| `engine.py` | `calculate()`: validate, allocate, compute nets, then **re-verify** the invariants before returning. Also `input_fingerprint()`. |

`app/services/split_service.py` handles persistence, reading, the revision history, recalculation and preview. It also provides `trip_allocations()`, the read model that Phase 6 balances will sum.

**Who and how are independent.** The selected participants say *who* shares an expense. The split type says *how* it is divided. Every split type works with any selection of members. A payer doesn't have to be a participant, and a participant doesn't have to have paid. Each person involved gets one result row with `paid`, `share` and `net = paid − share`.

| Method | Input per participant | Allocation |
|---|---|---|
| Equally | none | `amount` split by weight 1 each |
| Custom amounts | minor units (0 allowed) | Exactly as entered. The values must add up to the amount; the error says how much is left or over. |
| Percentages | basis points (0–10 000, two decimals of a percent; 0 allowed) | Weighted by basis points. The values must total exactly 10 000 (100%). |
| Shares | whole number 0–1 000 000 | Weighted by shares. The total must be above 0. |

**Exact allocation: the largest-remainder method.**

1. Each exact share is `amount × wᵢ / W`, where `W` is the sum of all weights. The engine computes the integer part `⌊amount × wᵢ / W⌋` and the remainder `(amount × wᵢ) mod W`. Python integers are unbounded, so nothing is ever approximated.
2. The floors leave `leftover = amount − Σfloors` minor units unassigned, which is always fewer than the number of people.
3. Those units go out one at a time, to the people with the largest remainders. Ties are broken by **user id in ascending order**, so the same input always gives the same result whatever order people were listed in.

As a result, every share is within one paisa of its exact value, shares **always** add up to the amount, and a weight of 0 always gets 0. For example, ₹1,000 split equally three ways gives ₹333.34, ₹333.33 and ₹333.33, and the extra paisa goes to the participant whose id sorts first. Percentages use two decimals, so three *equal* percentages can't total exactly 100% (33.33 × 3 = 99.99). For exact thirds, use an equal split or equal shares.

**Invariants, checked on every calculation.** If any of these fails, the engine raises an error, nothing is saved and the API returns a generic 500. A wrong result is never returned.

- Σ share = amount.
- Σ paid = amount.
- Σ net = 0.
- No negative values.
- No share for a non-participant.
- Nobody appears twice.

The database repeats some of these as CHECK constraints: `net = paid − share`, `share ≥ 0`, and a share only for participants.

**Persistence and recalculation.**

- The split is calculated and saved **in the same transaction** as the expense create or edit, so an expense and its split can never disagree. Clients only send the configuration; any `share`, `net` or allocation field in a request is rejected with a 422.
- `expense_split_calculations` is append-only. Each revision stores the inputs, the full result, the engine version, the reason (`created`, `updated`, `recalculated` or `backfill`), who triggered it and when.
- `expense_splits` holds the current result: one row per person, updated in place. People no longer involved lose their current row, but their figures stay in the history.
- An input fingerprint (SHA-256 of the canonical inputs plus the engine version) means **unchanged input never writes a new revision**. Editing only the title or notes doesn't recalculate; changing the amount, payers, participants, split type or split values does.
- Concurrency: edits keep the Phase 4 optimistic `version` check and row locks. Recalculation locks the expense row, and `(expense_id, revision)` is unique, so two simultaneous recalculations write one revision; the other sees "already up to date".
- A split's `status` is `calculated`, `stale` (the stored result no longer matches its inputs or engine version) or `missing` (an expense saved before Phase 5). `POST …/recalculate` fixes both of the last two.
- Deleted expenses keep their split rows and history, but they are excluded from everything active. `trip_allocations()` only reads splits of active expenses, and members get a 404 for a deleted expense's split.
- Membership changes don't alter saved splits. A member who leaves keeps their place on existing expenses (shown as "Former member"), and editing such an expense recalculates correctly.

**Frontend.**

- The Split section of the add/edit form shows a **live estimate** of each person's share. `src/utils/splitEngine.js` mirrors the backend algorithm with `BigInt`, including the same tie-break, and says who receives a rounding paisa.
- Validation messages: "₹200.00 remaining to allocate", "Your percentages must total 100%" and "Enter valid share values". Saving is blocked until they're resolved.
- The estimate is labelled as such. After saving, the expense page shows the **Split breakdown** returned by the server: a table of Paid, Share and Net per person on wide screens, cards on phones. It includes totals, a rounding note, the revision, the calculation history and a Recalculate button for people who can edit.
- Net is labelled **for this expense only**: positive means the person receives money, negative means they owe, zero means they're settled. It is not a trip balance.
- Redux keeps splits in `expenses.splits` and the revision history in `expenses.splitHistory`, separate from list rows. The store is seeded from the server's create, update and detail responses and marked stale after edits and conflicts. A second recalculate request for the same expense is ignored while the first is still running. Nothing authoritative is kept only in the browser.

### Balances and settlements (Phase 6)

**Permissions.** Enforced in `app/services/settlement_service.py`; the UI only hides what the API would refuse.

| Capability | Admin | Member | Viewer |
|---|:-:|:-:|:-:|
| View balances, suggested payments and the payment history | ✓ | ✓ | ✓ |
| Report a payment you made (pending) / record one you received (confirmed) | ✓ | ✓ | – |
| Confirm or reject a payment reported to you | ✓ (own only) | ✓ (own only) | – |
| Cancel a pending payment | any | ones they reported | – |
| Reverse a confirmed payment (with a reason) | only as its receiver | only as its receiver | – |

Nobody, admins included, can record a payment between two other people or confirm on someone else's behalf. Archived trips are read-only.

**Balances.** For each person, from the saved Phase 5 rows of **active** expenses and **confirmed** settlements, summed in SQL (`GROUP BY`, a fixed number of queries per trip):

- Total paid and total share; expense net = paid − share.
- Adjusted balance = expense net + confirmed payments made − confirmed payments received. Above 0: gets back. Below 0: owes. 0: settled.
- Everyone's adjusted balances always sum to 0. `app/services/settlement_engine.py` checks it, along with the other invariants, before anything is shown.
- Pending payments are listed separately (`pending_outgoing_minor`, `pending_incoming_minor`) and never change a balance.
- Former members keep their balance and appear as "Left the trip".

**Integrity.** Every balance request compares each active expense with its saved split. It checks for a missing split, a stale one (the expense changed), split rows out of sync with the latest calculation, shares or payments not adding up to the amount, another engine version, the wrong currency, and trip balances not summing to 0. Problems are **reported, never corrected automatically**: `integrity.ok` is false and the issues are listed (the UI links each one to its expense). Suggestions and recording payments return 409 `balances_inconsistent` until it's fixed, either with the split's **Recalculate** button or with `python -m app.scripts.reconcile_balances --apply`, which recalculates the broken splits from their saved configuration and never edits a settlement or an amount.

**Suggested payments (debt simplification).** A greedy algorithm, deterministic and integer-only:

1. A debtor who owes exactly what a creditor is owed pays that creditor.
2. Then the largest debtor pays the largest creditor `min(owed, due)`, repeatedly.

Ties are broken by user id. Every payment is > 0 and following all of them brings everyone to 0. The result has at most *(people who owe + people owed − 1)* payments. It is practical, **not guaranteed to be the mathematical minimum** (finding that is NP-hard). Each suggestion also shows how much is already reported between that pair (`open`, `partly_reported` or `awaiting_confirmation`).

**Payment lifecycle.**

- *Report* (the caller is the payer): `pending`. The receiver confirms (`confirmed`) or rejects it with a reason (`rejected`). The payer, or a trip admin, can cancel it while it's pending (`cancelled`).
- *Record* (the caller is the receiver): `confirmed` straight away, since the receiver is the one who can vouch for it.
- *Reverse*: the receiver of a confirmed payment can undo it with a reason (stored as `cancelled` with `confirmed_at` kept; shown as "Reversed").
- The amount can't exceed what the payer still owes or the receiver is still owed, counting payments already awaiting confirmation. Confirming a payment is never blocked by later expense edits, because the money has already moved; balances simply recompute.
- Rows are never deleted. Every action writes a `settlement_*` entry to the trip activity log.

**Safety.**

- Integer paise only (`BIGINT`, `StrictInt`). The client never sends a balance.
- `Idempotency-Key` on create returns the original payment for a retried request, with no second row and no second email.
- Writes lock the trip row and then the settlement row, so two confirmations, or a confirm racing a cancel, can't both succeed. The loser gets 409 `settlement_not_pending`.
- CHECK constraints keep the status fields consistent: amount > 0, payer ≠ receiver, valid status and method, and status/timestamp consistency.

**Notifications.** The other person gets an email (through the existing mail backend, after the response is sent) when a payment is reported, recorded, confirmed, rejected, cancelled or reversed. Mail is only sent for a real state change, so replays and refused actions send nothing.

**Frontend.**

- The **Settlements** tab has:
  - summary tiles;
  - the integrity alert;
  - "Waiting for your confirmation";
  - suggested payments with a **Record payment** action;
  - member balance cards (avatar, name, role, paid, share, net, and Owes / Gets back / Settled in red, green or neutral, with the text and sign as well as the colour);
  - the payment history with search, member, status and date filters, sorting and pagination (the filters are kept in the URL).
- **Record payment** has two steps, details and then a review that says what will happen, and sends one idempotency key per dialog. Confirm, reject, cancel and reverse each have their own dialog, with a reason where one is needed.
- **Updates:** other members' changes arrive live (see Phase 7). Without a live connection it asks every 10 seconds whether anything changed while it's visible, refetches when the window regains focus, and has a manual **Refresh** button with an "Updated hh:mm" note. Redux (`settlementsSlice`) marks the trip's balances, suggestions and lists stale after any settlement action, and after expense create, edit or delete or a recalculation. A failed refresh keeps the last numbers and says how old they are.

### Dashboard and notifications (Phase 7)

**Dashboard architecture.** `dashboard_service.py` calculates everything with a fixed number of grouped queries, whatever the number of trips. The page has four independent sections (summary, trips, recent activity, pending actions), each with its own endpoint, skeleton, error and retry, so a slow or failing one never blanks the others. React only formats the numbers.

**What the numbers mean.** Amounts are integer minor units, one set per currency, never added across currencies. Archived and deleted trips are left out of every amount.

| Figure | Definition |
|---|---|
| Total trips / Active trips | Trips you're an active member of, without archived ones / those with status active |
| Total expenses | All active expenses on those trips, by everyone |
| Total paid / Your share | Your `paid` and `share` in the saved Phase 5 splits |
| You owe | The sum of your negative Phase 6 trip balances. Not netted against what others owe you on another trip. |
| You're owed | The sum of your positive Phase 6 trip balances |
| Outstanding | You owe + You're owed |
| Settled | Confirmed payments you made, and those you received |
| Pending settlements | Payments you must confirm + payments you reported that await confirmation. They never change a balance. |

If a trip's saved splits don't add up to its expenses, `balances_consistent` is false and the page says so.

**How a notification is created.** A service (trip, membership, expense, settlement, auth) calls `Notifier` in `notification_events.py` **inside the same transaction** as the change. So a rolled-back change leaves nothing behind, and a saved change always has its notifications.

1. The notifier picks the recipients. The actor and people who aren't concerned are left out (an expense only notifies its payers and participants).
2. `notification_service.py` applies preferences and inserts one row per recipient. The unique (`recipient_user_id`, `idempotency_key`) constraint makes a retried request harmless.
3. If the recipient wants email, the rendered message goes into `email_deliveries` in that same transaction.
4. After the commit, live events are published and due emails are sent in the background. A mail server that is down never fails a request: up to 5 attempts, with growing delays.

**Categories and events**

| Category | Events |
|---|---|
| `trip` | member joined, left or removed; role changed; trip updated, archived, restored or deleted |
| `expense` | expense added, updated or deleted; added to an expense; your share changed |
| `settlement` | payment reported, recorded, confirmed, rejected, cancelled or reversed |
| `invitation` | received, accepted, declined, expired |
| `system` | password changed, email changed |

**Reading them.** Opening a notification marks it read, and the server returns where it leads *now*: if you've lost access to the trip, there is no link and the details are hidden. Links are stored as in-app paths only (database check), and the page behind each one checks permissions again. Dismissing hides a notification for good. `cleanup_tokens` deletes notifications older than `NOTIFICATION_RETENTION_DAYS`.

**Preferences** (`/profile/notifications`): in-app and email switches for trips, expenses and settlements. Defaults: all in-app on; email only for settlements. Invitations, account and security notices, and verification, reset and invitation emails can't be turned off.

**Live updates.** Every signed-in tab opens one WebSocket to `/api/v1/ws`.

- *Authentication:* the first message carries the access token (never the URL). It gets the same checks as an HTTP request. The `Origin` header must be in `CORS_ORIGINS` or match the host. Signing out or changing the password ends the socket: the session is checked again before sending once `REALTIME_SESSION_CHECK_SECONDS` have passed.
- *Authorization:* you receive your own events, and a trip's events after subscribing to it, which needs active membership. Losing access ends the subscription.
- *Content:* events carry ids only (`notification.created`, `expense.updated`, `balance.updated`, …). The client then refetches over REST, where permissions are enforced.
- *Reconnection:* growing, jittered delays up to 30 s; an expired token is renewed first. After a gap the client refetches everything on screen, because events aren't replayed.
- *Limits:* 10 sockets per user, 20 trip subscriptions per socket, bounded queues.

| Close code | Meaning |
|---|---|
| 4401 | Not authenticated, or the session ended |
| (403) | Origin not allowed: the handshake itself is refused, and the client polls while retrying slowly |
| 4408 | No sign-in message in time |
| 4429 | Too many connections |

**Polling fallback.** While the socket is down: a small "has anything changed?" request (`GET /api/v1/updates`) every 10 seconds, which reloads only when something has, and everything once a minute. Every 5 minutes as a safety net while it's up. Never in a hidden tab; a tab that becomes visible or gets focus refreshes at once.

**Redux.** `dashboardSlice` (four sections), `inboxSlice` (bell count, panel, page; reading and dismissing are optimistic and rolled back on failure) and `preferencesSlice`. (`notificationSlice` was already taken by toasts.) Responses of superseded requests are ignored. `realtime/dataChanged` marks cached data stale in every slice, and only what's on screen is fetched again. An open edit form is never refreshed underneath you.

### Activity history (Phase 8)

**Architecture.** `activity_service.py` is the only place entries are written and read. Business services (trips, members, expenses, splits, settlements, accounts) call it inside their own transaction. `activity_text.py` holds the wording, `models/activity.py` the categories, action types and append-only protection. It extends the `trip_activities` table that Phase 3 started; there is no second event system.

**Categories and action types.**

| Category | Actions |
|---|---|
| `trip` | `trip_created`, `trip_updated`, `trip_completed`, `trip_reopened`, `trip_archived`, `trip_restored`, `trip_deleted` |
| `member` | `member_invited`, `invitation_resent`, `invitation_revoked`, `invitation_accepted`, `invitation_declined`, `invitation_expired`, `invitation_link_created`, `invitation_link_regenerated`, `invitation_link_revoked`, `member_joined_via_link`, `member_role_changed`, `member_removed`, `member_left` |
| `expense` | `expense_created`, `expense_updated`, `expense_deleted`, `expense_split_recalculated` |
| `settlement` | `settlement_reported`, `settlement_recorded`, `settlement_confirmed`, `settlement_rejected`, `settlement_cancelled`, `settlement_reversed` |
| `account` | `account_created`, `account_email_verified`, `account_email_changed`, `account_profile_updated`, `account_avatar_changed`, `account_password_changed`, `account_password_reset`, `account_session_revoked` |

**Database model.** One row in `trip_activities` per event (columns under [Database schema](#database-schema)). The names of the actor, target and entity are copied into the row, so an old entry still reads correctly after a rename or a deletion. `correlation_id` is the same for every entry written by one request.

**Transactional creation.** The service adds rows to the caller's database session; it never commits and never swallows an error. The change and its history are saved together or not at all. A unique `idempotency_key` stops an event from being recorded twice where that could happen.

**Before and after.** `old_values` and `new_values` hold only the fields that changed. Money is in integer minor units, dates are ISO, text is cut at 200 characters. An edited expense is one entry listing everything that changed: amount, title, payers, participants, shares.

**Append-only.** Three layers:

1. The API has no endpoint to edit or delete an entry.
2. SQLAlchemy hooks raise `ActivityIsImmutable` on an update or delete.
3. Database triggers refuse UPDATE and DELETE (and TRUNCATE on PostgreSQL), whichever program sends them.

A mistake is corrected by a new entry. This is **not** cryptographic tamper-proofing: whoever owns the database can drop a trigger.

**Who can see what.**

| | Trip history | Account entries |
|---|---|---|
| Admin, Member, Viewer (active) | All of it, read-only. Only admins see an invitee's email address. | Only their own |
| Removed, or left | Nothing (404) | Only their own |
| Not a member | Nothing (404) | Only their own |

**Historical access.** Access follows *current* membership: someone who leaves or is removed loses the whole trip history at once, and someone who joins sees all of it, including what came before. After losing access, people keep two kinds of entry in their own "My activity", both their own doing: that they left a trip, and that they deleted one. Neither shows values or links. When a trip is deleted its records stay in the database, but nobody can open them.

**Reading.** Filter by category, action, person and dates (in the reader's own time zone), search in descriptions and names, and sort by newest or oldest. Pages use a cursor (`created_at` + `id`), so entries that arrive while someone is reading cause no duplicates or gaps.

**Real time.** After the commit, `activity.created` goes to the trip's active members over the Phase 7 WebSocket (for account events, only to the owner). It carries ids, the category, the action type and the time: no names, amounts or text. The screen then asks the API, which checks access again. When the socket is down, the Phase 7 polling takes over.

**Security.** Recording a field whose name looks like a password, token, secret, hash or credential raises an error. Invitation tokens and links are never recorded. Entries someone may not see are a 404, the same as ones that don't exist. Requests are limited to 300 per minute per user.

**Retention.** Entries are kept indefinitely and nothing deletes them. Archiving old ones would be a deliberate job for a database administrator.

**Not the same as notifications.**

| | Activity history | Notifications |
|---|---|---|
| Purpose | What happened | What you should know |
| Audience | Everyone on the trip | One recipient |
| Read, dismissed, switched off | Never | Yes |
| Deleted | Never | Yes |

Neither reads the other's tables.

**Screens.** `/trips/:tripId/activity` (the Activity tab) and `/profile/activity` (My activity). The existing `GET /trips/{id}/activity` membership feed is unchanged.

### Reports and analytics (Phase 9)

Each trip has a Reports tab (`/trips/:tripId/reports`): summary cards, spending by category, member spending, spending over time, budget against actual spending, and the largest expenses. Every active member can open and export it, whatever their role.

**Architecture.** Reports are read-only and calculated on request. There are no report tables, no cache and no migration.

| Part | Where |
|---|---|
| Calculations | `backend/app/services/report_service.py` |
| CSV, PDF | `backend/app/services/report_csv.py`, `report_pdf.py` (fpdf2; fonts in `app/assets/fonts`) |
| Routes, response models | `backend/app/api/v1/routes/reports.py`, `app/schemas/report.py` |
| Page | `frontend/src/pages/trips/TripReportsPage.jsx`, `src/components/reports/*` (Recharts) |
| State | `src/features/reports/reportsSlice.js`; filters live in the URL (`src/hooks/useReportQuery.js`) |

Each report reads one snapshot of the database (REPEATABLE READ, read-only, on PostgreSQL), so its parts agree with each other even while someone is adding an expense. The open page reloads on the existing `realtime/dataChanged` signal: live events over the WebSocket, polling as the fallback. Nothing is calculated in the browser.

**What the numbers mean.** Four amounts that are never interchangeable:

| Term | Meaning | Source |
|---|---|---|
| Total expenses | What was spent | Active expenses (Phase 4). Deleted expenses are left out |
| Paid | Money a person handed over for expenses | Saved splits (Phase 5) |
| Share (allocated) | The part of the expenses that is theirs | Saved splits (Phase 5) |
| Balance (outstanding) | What they still owe or get back, after confirmed payments | Phase 6's `BalanceCalculator`, the one the Settlements tab uses |

- *Average:* total ÷ number of expenses, to the nearest paisa, halves up.
- *Percentages:* basis points, distributed by largest remainder, so a column always adds up to exactly 100%.
- *Budget used:* actual ÷ budget, rounded down, so it says 100% only when the budget is really used up. A trip without a budget, and one with a budget of zero, get their own states instead of a percentage.
- *Payments* made and received count confirmed ones only: never pending, rejected, cancelled or reversed.
- *Unusually high* (trend): at least twice the average of the periods that had spending, once there are three of those.
- All money is integer paise. The browser turns it into text with integer arithmetic.
- *Data check:* expenses whose saved split doesn't match their amount, expenses in another currency (left out) and balances that don't add up are reported at the top of the page, never hidden.

**Filters.** Period (all time, today, last 7 or 30 days, this or last month, custom), categories, who paid, who shares it, and minimum and maximum amount. They combine, and the server applies them. They choose a set of expenses, and every total, list and chart is about that set, **except** the budget, payments and balances: those always cover the whole trip, because a part of them would mean nothing. `expense_date` is a calendar date without a time zone; `timezone` only decides what "today" is.

**CSV.** UTF-8 with a byte-order mark, one header row, ISO dates, plain amounts (`1250.50`) with the currency in its own column. Text that a spreadsheet would run as a formula gets a leading apostrophe.

| Export | One row per |
|---|---|
| `expenses` | expense, with its payers and participants in one cell each |
| `transactions` | person per expense per role: the `Paid` rows of an expense add up to its amount, and so do its `Share` rows |
| `categories` | category: total, count, percentage |
| `members` | member: paid, share, net, payments, balance |
| `budget` | trip: budget, actual, remaining, percentage used, status |

**PDF.** A real document with selectable text, not a picture of the page: trip and period, summary, budget, categories, members, spending over time, the 10 largest expenses, confirmed payments, then every expense, with repeated table headings and page numbers. The embedded fonts cover Latin, Devanagari and Gujarati.

Both exports take the page's filters and are sent straight to the browser as `Tripzy_<kind>_<trip>_<date>.csv` or `.pdf`. Nothing is stored on the server.

**Authorization.** Reports and exports share one check, on the server: the `report:view` permission, which Admins, Members and Viewers all have. Anyone else, including former members, gets the same 404 as for a trip that doesn't exist; without a sign-in it's 401. A member's report is only available for people on that trip. Former members stay in the numbers, marked as having left.

### Intro, loading states and celebrations

- **Animated logo.** `src/brand/tripzy-animated.svg` is a layered vector of the official logo, and `tripzy-logo.css` animates it. Without animation every part rests where the official logo has it.
- **Intro.** `splashScreen()` in `vite.config.js` inlines the logo and its CSS into `index.html`, so it shows from the first paint, before any script. `src/services/splash.js` removes it after 2.3 s once the session check is over, or at 3 s at the latest, when the page's skeleton takes over. Nothing waits for it, and a tap or key ends it early. It shows once per full page load, never between pages.
- **Loading.** Skeletons are in `src/components/skeletons/`, built on `components/ui/Skeleton.jsx`. They appear only after 150 ms, so fast responses don't flicker. A background refresh keeps the content on screen.
- **Celebrations.** `src/features/celebrations/celebrationListener.js` decides what is celebrated, and only after the server has accepted the user's own request. `services/celebrationLog.js` remembers each event in `localStorage`, per user, so that it is celebrated once per browser. Amounts are never calculated here: "exactly on budget" and "everyone settled" come from the server.
- **Reduced motion.** The intro is a still logo, skeletons don't shimmer, spinners fade instead of turning, and celebrations are a message without confetti. The Playwright journeys of Phases 1–10 run in this mode; `e2e/premium-experience.spec.js` turns motion on.

### Brand assets

Run `node scripts/generate-brand.mjs` in `frontend/` to build everything from two sources in `frontend/brand/`:

- **`tripzy-logo-source.png`:** the official illustrated logo.
- **`tripzy-mark.svg`:** a hand-built vector of the logo's pin mark. The full logo is too detailed below about 64 px, so favicons and app icons use this mark.

The script renders with Playwright's Edge and, if Python and Pillow are installed, recompresses the PNGs losslessly. It writes these files:

| File | Use |
|---|---|
| `public/favicon.ico` (16/32/48), `favicon.svg`, `favicon-16x16.png`, `favicon-32x32.png` | Browser tab icons |
| `public/apple-touch-icon.png` (180) | iOS home screen |
| `public/icon-192.png`, `icon-512.png`, `icon-maskable-512.png`, `site.webmanifest` | Android and PWA install |
| `public/og-image.jpg` (1200×630) | Link previews. In production, change `og:image` in `index.html` to an absolute URL. |
| `public/brand/tripzy-logo.{png,jpg,webp}`, `tripzy-logo-512.png` | Full logo. The JPG has a white background because JPEG has no transparency. |
| `public/brand/tripzy-logo.svg` | An SVG wrapper around the logo (embedded WebP). It scales in any SVG slot, but it is not vector art. |
| `public/brand/tripzy-mark.svg`, `tripzy-mark-512.png` | The vector mark, used by the in-app `Logo` component |

### Avatars

There are 25 illustrated SVG avatars in `frontend/src/assets/avatars/`, produced by `scripts/generate-avatars.mjs`. `avatar-21` … `avatar-25` (five boys, in the original style) were added on 2026-12-09. Only the ID (`avatar-01` … `avatar-25`) is stored, and the backend validates it against the same list (`AVATAR_IDS`). The picker is a keyboard-accessible radio group: use the arrow keys, Home and End.

---

## API reference (v1)

All errors use one shape: `{"error": {"code": "...", "message": "...", "details": [{"field", "message"}]}}`.

| Method | Path | Auth | Description |
|---|---|---|---|
| POST | `/api/v1/auth/register` | – | Create an account and send the verification email (201; 409 `email_taken`) |
| POST | `/api/v1/auth/verify-email` | – | Consume a verification token (registration or email change) |
| POST | `/api/v1/auth/resend-verification` | – | Send a new verification link (202, always the same response) |
| POST | `/api/v1/auth/login` | – | Sign in; returns the access token and sets the refresh cookie |
| POST | `/api/v1/auth/refresh` | cookie + header | Rotate the refresh cookie and return a new access token |
| POST | `/api/v1/auth/logout` | cookie + header | Revoke this device's session and clear the cookie (idempotent) |
| POST | `/api/v1/auth/forgot-password` | – | Send a reset link (202, always the same response) |
| POST | `/api/v1/auth/reset-password` | – | Set a new password with a reset token; signs out all devices |
| GET | `/api/v1/users/me` | Bearer | Current user's profile |
| PATCH | `/api/v1/users/me` | Bearer | Update `full_name` and/or `avatar_id` |
| POST | `/api/v1/users/me/change-password` | Bearer | Change the password; returns a fresh session for this device |
| POST | `/api/v1/users/me/email-change` | Bearer | Start an email change (confirmation link sent to the new address) |
| GET | `/api/v1/health/live` | – | The process is up (no database) |
| GET | `/api/v1/health/ready` | – | 200, or 503 when the database can't be reached |
| GET | `/api/v1/health` | – | The earlier combined check, kept for compatibility |
| POST | `/api/v1/client-errors` | – | Browser error report (204; 20 per 5 minutes per IP; redacted and logged, not stored) |
| GET | `/api/v1/trip-roles` | Bearer | What each trip role may do |

Every response carries `X-Request-ID`. Changes to trips are limited to 120 a minute per person, and request bodies to 1 MB.

`email-change` is an addition to the suggested endpoint list. It implements the requirement that changing the email must go through verification.

**Trips (Phase 2).** Every trip endpoint needs a Bearer token from a verified account. A trip the caller is not a member of returns 404.

| Method | Path | Role | Description |
|---|---|---|---|
| POST | `/api/v1/trips` | any user | Create a trip. The caller becomes creator and admin. Returns 201, or 200 when replayed with the same `Idempotency-Key`. |
| GET | `/api/v1/trips` | member | Your non-archived trips, paginated. See the query parameters below. |
| GET | `/api/v1/trips/archived` | member | Your archived trips. Same parameters, except `status`. |
| GET | `/api/v1/trips/stats` | member | Counts per status (real data, used by the tabs and the dashboard) |
| GET | `/api/v1/trips/{id}` | member | One trip, with `member_count`, `my_role` and `permissions` |
| PATCH | `/api/v1/trips/{id}` | admin | Partial update. Send the `version` you loaded for conflict detection (409 `trip_modified`). |
| PATCH | `/api/v1/trips/{id}/status` | admin | `{"status": "completed"}` completes an active trip. `"active"` or `"upcoming"` reopens a completed one. |
| POST | `/api/v1/trips/{id}/archive` | admin | Archive (read-only, data kept) |
| POST | `/api/v1/trips/{id}/restore` | admin | Restore to the status the trip had before archiving |
| DELETE | `/api/v1/trips/{id}` | creator | Soft delete (204) |
| GET | `/api/v1/trip-covers` | any user | The cover catalogue: `id`, `name`, `category` |

Query parameters for the two list endpoints:

- `status`: repeatable.
- `q`: searches the trip name.
- `destination`: filters by destination.
- `sort`: `created_at` (default), `start_date` or `name`.
- `order`: `asc` or `desc` (default `desc`).
- `page` and `page_size`: `page_size` defaults to 12, maximum 50.

The response is `{items, total, page, page_size, pages}`.

The trip error codes are `trip_not_found` (404), `permission_denied` (403), `trip_archived`, `invalid_status_transition` and `trip_modified` (409), and `validation_error` (422).

**Members and invitations (Phase 3).** Trip-scoped endpoints return 404 to non-members, the same as the trip endpoints.

| Method | Path | Role | Description |
|---|---|---|---|
| GET | `/api/v1/trips/{id}/members` | any member | Active members (admins first) with `counts` per role. `?status=former` (admin only) lists removed members and those who left. `page`, `page_size` ≤ 100. |
| GET | `/api/v1/trips/{id}/members/{member_id}` | any member | One membership |
| PATCH | `/api/v1/trips/{id}/members/{member_id}/role` | admin | `{"role": "admin" \| "member" \| "viewer"}` (409 `last_admin`) |
| DELETE | `/api/v1/trips/{id}/members/{member_id}` | admin (or self) | Remove a member (204). The row is kept as `removed`. |
| POST | `/api/v1/trips/{id}/leave` | any member | Leave the trip (409 `last_admin` for the only admin) |
| GET | `/api/v1/trips/{id}/activity` | any member | Membership history, newest first, paginated |
| POST | `/api/v1/trips/{id}/invitations` | admin | `{"emails": [...≤10], "role": "member"}`. Returns one result per address (see above). |
| GET | `/api/v1/trips/{id}/invitations` | admin | Email invitations; `?status=`, paginated, with `counts` per status |
| POST | `/api/v1/trips/{id}/invitations/{inv_id}/resend` | admin | Send again with a fresh link (429 `resend_too_soon`, 409 `resend_limit_reached`) |
| POST | `/api/v1/trips/{id}/invitations/{inv_id}/revoke` | admin | Revoke a pending invitation |
| POST | `/api/v1/trips/{id}/invitation-links` | admin | `{"role": "member" \| "viewer", "expires_in_days": 1–30, "max_uses": 1–500 \| null}`. Returns 201 with `{invitation, url}`; this is the only time the URL is returned. |
| GET | `/api/v1/trips/{id}/invitation-links` | admin | Links with usage, expiry and status (never the URL) |
| POST | `/api/v1/trips/{id}/invitation-links/{inv_id}/regenerate` | admin | New URL, same settings; the old URL stops working |
| POST | `/api/v1/trips/{id}/invitation-links/{inv_id}/revoke` | admin | Revoke a link |
| POST | `/api/v1/invitations/preview` | public | `{"token"}`. Trip card, inviter, role, expiry, status and masked email. A signed-in caller also gets `viewer_email_matches` and `already_member`. |
| POST | `/api/v1/invitations/accept` | Bearer | `{"token"}`. Returns `{trip_id, role}`. |
| POST | `/api/v1/invitations/decline` | public or Bearer | `{"token"}` |
| GET | `/api/v1/invitations/mine` | Bearer | Pending email invitations for your verified address |
| POST | `/api/v1/invitations/mine/{inv_id}/accept` / `decline` | Bearer | The same as with a token, for invitations addressed to you |

Invitation error codes:

- `invitation_not_found` (404).
- `invitation_expired`, `invitation_revoked` and `invitation_used_up` (410).
- `invitation_declined`, `invitation_already_accepted`, `invitation_not_pending`, `already_member`, `last_admin`, `too_many_links`, `resend_limit_reached` and `trip_archived` (409).
- `invitation_email_mismatch` and `permission_denied` (403).
- `resend_too_soon` and `rate_limited` (429).

**Expenses (Phase 4).** All paths are under `/api/v1/trips/{id}`. Non-members get 404, as with the other trip endpoints.

| Method | Path | Role | Description |
|---|---|---|---|
| GET | `/expense-categories` | any member | The 12 active categories in display order: `{id, name, icon, sort_order}` |
| GET | `/expenses` | any member | Paginated list (see the parameters below) |
| GET | `/expenses/summary` | any member | `total_amount_minor`, `expense_count`, `contributor_count`, `latest` and `by_category`, counting active expenses only |
| POST | `/expenses` | admin, member | Create. Optional `Idempotency-Key` header: a replay returns the same expense with 200 instead of 201. |
| GET | `/expenses/{expense_id}` | any member | Full expense with payers, participants, `can_edit` and `can_delete`. A deleted expense is visible to admins only. |
| PATCH | `/expenses/{expense_id}` | admin, or member who created it | Partial update; `version` is required (409 `expense_modified` if stale) |
| DELETE | `/expenses/{expense_id}` | admin, or member who created it | Soft delete (204). The row and its history are kept. Deleting again returns 404. |
| GET | `/expenses/{expense_id}/history` | any member | Created, updated and deleted events, newest first |

Create body:

```json
{
  "title": "Dinner at Thalassa", "description": null,
  "amount_minor": 200000, "currency": "INR", "category_id": "food_dining",
  "expense_date": "2026-12-09", "expense_time": "20:30",
  "payers": [{"user_id": "…", "amount_minor": 150000}, {"user_id": "…", "amount_minor": 50000}],
  "split_type": "equal",
  "participants": [{"user_id": "…"}, {"user_id": "…", "split_value": null}]
}
```

- `split_value` depends on `split_type`. It is `null` for `equal`. For `exact` it is minor units, and the values must add up to `amount_minor`. For `percentage` it is basis points (`3333` = 33.33%), and the values must add up to `10000`. For `shares` it is a whole number of shares from 0 to 1,000,000 with a total above 0. Since Phase 5, zero is allowed for every non-equal type.
- Detail, create and update responses include `split`: the server-calculated result (see below). List rows don't include it.
- List parameters:
  - `q` searches the title, notes, payer names and category names.
  - `category` can be repeated.
  - Filters: `paid_by`, `participant`, `created_by`, `date_from` and `date_to`.
  - `sort` is one of `newest` (the default), `oldest`, `amount_desc`, `amount_asc` or `updated`.
  - `status=deleted` is admin only.
  - `page`, and `page_size` up to 100.
- Expense error codes:
  - `expense_not_found` (404).
  - `permission_denied` (403).
  - `expense_modified` and `trip_archived` (409).
  - `validation_error`, `currency_mismatch`, `duplicate_payer`, `duplicate_participant`, `invalid_member`, `payer_total_mismatch` and `invalid_split` (422). Each comes with field-level `details`.

**Expense splits (Phase 5).** All paths are under `/api/v1/trips/{id}/expenses`. The split *configuration* is part of the expense (POST and PATCH above), so there is deliberately no endpoint that accepts shares.

| Method | Path | Role | Description |
|---|---|---|---|
| GET | `/{expense_id}/split` | any member (deleted: admin) | The saved result: `status`, `revision`, `engine_version`, `reason`, `calculated_at` and `calculated_by`, the totals, `remainder_minor`, and per person `paid_amount_minor`, `share_amount_minor`, `net_amount_minor`, `rounding_adjustment_minor`, `configured_value`, `is_participant`, `is_payer` and `is_active_member` |
| GET | `/{expense_id}/split-history` | any member (deleted: admin) | Every revision, newest first, each with its full allocation snapshot. `page`, and `page_size` up to 50 (default 10). |
| POST | `/{expense_id}/recalculate` | admin, or member who created it | Recalculate from the stored configuration. Returns `{recalculated, split}`, and writes nothing when the split is already up to date. 404 for a deleted expense, 409 for an archived trip. |
| POST | `/split-preview` | admin, member | `{amount_minor, split_type, payers, participants, expense_id?}`. Runs the same engine and rules as a save, without saving. |

**Balances and settlements (Phase 6).** All paths are under `/api/v1/trips/{id}`. Every role can read; writes need `settlement:participate` (admins and members).

| Method | Path | Description |
|---|---|---|
| GET | `/balances` | Per person: `paid_minor`, `share_minor`, `expense_net_minor`, `settlements_paid_minor`, `settlements_received_minor`, `adjusted_minor`, `status`, and pending in/out; plus `summary`, `my_balance` and `integrity` (`ok`, `issues[]`) |
| GET | `/settlement-recommendations` | Suggested payments (`payer`, `receiver`, `amount_minor`, `pending_minor`, `remaining_minor`, `status`). 409 `balances_inconsistent` when the integrity check fails. |
| GET | `/settlements` | History. `q` (names, reference, note), `member_id`, `payer_id`, `receiver_id`, repeated `status` (pending, confirmed, rejected, cancelled, reversed), `date_from`/`date_to` (UTC dates), `sort` (newest, oldest, amount_desc, amount_asc), `page`, `page_size` ≤ 100. Also returns `awaiting_my_confirmation`. |
| POST | `/settlements` | `{payer_id, receiver_id, amount_minor, payment_method (cash, upi, bank_transfer, other), reference?, note?, currency?}`. The caller must be the payer (pending) or the receiver (confirmed). Optional `Idempotency-Key`; a replay returns 200 with the original. |
| GET | `/settlements/{sid}` | One payment, with `can_confirm`, `can_reject`, `can_cancel` and `can_reverse` for the caller |
| POST | `/settlements/{sid}/confirm` | Receiver only, while pending |
| POST | `/settlements/{sid}/reject` | Receiver only, while pending. `{reason}` (3–300 characters) is required. |
| POST | `/settlements/{sid}/cancel` | Pending: its payer or a trip admin, `{reason?}`. Confirmed: its receiver only, `{reason}` required (a reversal). |

Errors: `settlement_not_found` (404); `settlement_not_pending`, `balances_inconsistent` and `trip_archived` (409); `amount_exceeds_balance`, `payer_not_owing`, `receiver_not_owed` and `validation_error` (422); `permission_denied` (403).

**Dashboard and notifications (Phase 7).** All need a Bearer token and only ever return the caller's data; someone else's notification is a 404.

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/dashboard/summary` | Trip counts, totals per currency, pending counts |
| GET | `/api/v1/dashboard/trips` | `q`, `status`, `sort`, `page`, `page_size`: trips with total spend and your balance |
| GET | `/api/v1/dashboard/recent-activity` | The latest entries across your trips (`limit`) |
| GET | `/api/v1/dashboard/pending-actions` | Invitations, payments to confirm, payments awaiting others |
| GET | `/api/v1/notifications` | `category`, `unread`, `page`, `page_size`; includes `unread_count` |
| GET | `/api/v1/notifications/unread-count` | The bell's number |
| GET | `/api/v1/notifications/{id}` | One notification |
| PATCH | `/api/v1/notifications/{id}/read` | Mark read; returns it with its current link |
| PATCH | `/api/v1/notifications/read-all` | Mark all read (optionally one `category`) |
| DELETE | `/api/v1/notifications/{id}` | Dismiss (204) |
| GET, PATCH | `/api/v1/notification-preferences` | The six switches |
| WS | `/api/v1/ws` | Live events; the first message is `{"action":"auth","token":"…"}` |

**Activity history (Phase 8).** All need a Bearer token. There is deliberately nothing to edit or delete an entry.

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/trips/{id}/activities` | A trip's history: any active member |
| GET | `/api/v1/users/me/activities` | What you did, and what happened to your account |
| GET | `/api/v1/activities/{id}` | One entry |
| GET | `/api/v1/activities/categories` | The categories and action types |

The two lists take `category`, `action`, `member_id`, `search`, `date_from`, `date_to`, `timezone` (IANA), `sort` (`newest`, `oldest`), `limit` (1–100, default 30) and `cursor`, and return `{items, next_cursor}`. Errors: `activity_not_found` and `trip_not_found` (404); invalid filters or cursor (422).

**Reports (Phase 9).** All are `GET`, under `/api/v1/trips/{id}/reports`, and need a Bearer token and active membership (any role).

| Path | Description |
|---|---|
| `/overview` | Everything on the page, from one snapshot. Takes `granularity` |
| `/summary`, `/categories`, `/members`, `/budget` | One part of it |
| `/members/{user_id}` | One person's report: categories, expenses (`page`, `page_size`), confirmed payments |
| `/trends` | `granularity`: `auto`, `day`, `week`, `month` |
| `/top-expenses` | `sort`: `amount_desc`, `amount_asc`, `newest`, `oldest`; `page`, `page_size` (1–100) |
| `/export/csv` | `report`: `expenses`, `transactions`, `categories`, `members`, `budget` |
| `/export/pdf` | The whole report |

All take these filters: `period` (`all`, `today`, `last_7_days`, `last_30_days`, `this_month`, `last_month`, `custom`), `date_from` and `date_to` (with `custom`), `timezone` (IANA), `category` (repeatable), `paid_by`, `participant`, `min_amount_minor`, `max_amount_minor`. Errors: `trip_not_found` and `member_not_found` (404), `validation_error` and `export_too_large` (422). Limits per user: 120 requests a minute, of which 20 exports.

## Database schema

| Table | Key columns and constraints |
|---|---|
| `users` | `id` UUID PK; `email` unique index (stored lower-case); `password_hash` (Argon2id); `full_name`; `avatar_id`; `is_email_verified`, `email_verified_at`; `status` (check: active, suspended or deactivated); `token_version`; `password_changed_at`; `last_login_at`; `created_at`; `updated_at` |
| `refresh_tokens` | `id` PK; `user_id` FK → users, `ON DELETE CASCADE`; `family_id` (indexed); `token_hash` unique; `remember_me`; `expires_at`; `revoked_at`; `rotated_at`; `replaced_by_id` self-FK, `SET NULL`; `user_agent`; `ip_address`; index on (`user_id`, `revoked_at`) |
| `email_verification_tokens` | `id` PK; `user_id` FK, cascade (indexed); `token_hash` unique; `new_email` (set for email changes); `expires_at`; `used_at` |
| `password_reset_tokens` | `id` PK; `user_id` FK, cascade (indexed); `token_hash` unique; `expires_at`; `used_at`; `requested_ip` |

| `trips` | `id` UUID PK; `name` (100); `destination` (120); `description` text; `cover_id` (32); `start_date`, `end_date` date (check: end ≥ start); `estimated_budget` NUMERIC(12,2) (check ≥ 0, nullable); `currency` (3, default INR); `status` (check: upcoming, active, completed, archived); `status_before_archive`; `created_by` FK → users **RESTRICT** (indexed); `client_request_id` (unique with `created_by`); `version` (optimistic lock); `completed_at`, `archived_at`; `deleted_at` (indexed), `deleted_by` FK → users RESTRICT; `created_at`, `updated_at`; index on (`status`, `start_date`) |
| `trip_members` | `id` PK; `trip_id` FK → trips **RESTRICT**; `user_id` FK → users **RESTRICT**; `role` (check: admin, member, viewer); `status` (check: active, removed, left; default active); `joined_at`; `added_by`, `removed_by` FK → users RESTRICT; `invitation_id` FK → trip_invitations RESTRICT; `removed_at`; unique (`trip_id`, `user_id`); indexes on (`user_id`, `trip_id`) and (`trip_id`, `status`, `role`); timestamps |
| `trip_invitations` | `id` PK; `trip_id` FK → trips RESTRICT; `invitation_type` (check: email, shareable_link); `email` (lower-case, required for email); `invited_user_id`, `invited_by`, `accepted_by`, `revoked_by` FK → users RESTRICT; `role` (check; links can never be admin); `token_hash` unique (SHA-256, never the raw token); `status` (check: pending, accepted, declined, revoked, expired); `expires_at`; `max_uses` (> 0 or NULL); `use_count` (≤ `max_uses`); `accepted_at`, `declined_at`, `revoked_at`; `delivery_status` (sent, not_delivered, failed); `send_count`; `last_sent_at`; timestamps; **partial unique index** (`trip_id`, `email`) WHERE pending email; indexes on (`trip_id`, `invitation_type`, `status`) and (`email`, `status`) |
| `trip_activities` | `id` PK; `trip_id` FK → trips RESTRICT (NULL only for account entries); `category` (check), `action`; `actor_id` FK → users RESTRICT (NULL: the system), `actor_name`, `actor_avatar_id`; `target_user_id` FK → users RESTRICT, `target_name`; `entity_type`, `entity_id`, `entity_name`; `invitation_id`, `expense_id`, `settlement_id` FKs RESTRICT; `description` (500); `old_values`, `new_values`, `details` JSON (no secrets); `correlation_id`; `idempotency_key` (unique); `created_at`; indexes on `created_at` with each of trip, trip + category, trip + action, actor, target, expense and settlement; **append-only triggers** |
| `notifications` | `id` PK; `recipient_user_id` FK → users CASCADE; `trip_id` FK → trips RESTRICT; `actor_user_id` FK → users SET NULL; `notification_type`, `category` (check); `title`, `message`; `action_url` (check: an in-app path); `entity_type`, `entity_id`; `metadata` JSON (display data only); `is_read`, `read_at` (check: set together); `dismissed_at`; `created_at`, `expires_at`; `idempotency_key` (unique with the recipient); indexes on recipient + `created_at` and recipient + unread |
| `notification_preferences` | One row per user who changed a setting; six booleans |
| `email_deliveries` | The email outbox: recipient, `idempotency_key` (unique together), subject, bodies, status, attempts, next attempt |
| `expense_categories` | `id` string PK (e.g. `food_dining`); `name`; `icon` (identifier, mapped to an icon in the UI); `sort_order`; `is_active`; `created_at`. Seeded with 12 rows by migration 0004. |
| `expenses` | `id` UUID PK; `trip_id` FK → trips RESTRICT; `title` (120); `description` text; `amount_minor` **BIGINT** (check > 0); `currency` (3); `category_id` FK → expense_categories RESTRICT; `expense_date` DATE; `expense_time` TIME (nullable); `split_type` (check: equal, exact, percentage, shares); `status` (check: active, deleted); `created_by` (indexed), `updated_by`, `deleted_by` FK → users RESTRICT; `deleted_at` (check: set together with `deleted_by` exactly when status is deleted); `client_request_id` (unique with `created_by`); `version` (optimistic lock); timestamps; indexes on (`trip_id`, `status`, `expense_date`), (`trip_id`, `status`, `created_at`) and (`trip_id`, `category_id`) |
| `expense_payers` | `id` PK; `expense_id` FK → expenses RESTRICT; `user_id` FK → users RESTRICT (indexed); `paid_amount_minor` BIGINT (check > 0); unique (`expense_id`, `user_id`) |
| `expense_participants` | `id` PK; `expense_id` FK → expenses RESTRICT; `user_id` FK → users RESTRICT (indexed); `split_value` BIGINT, nullable (check NULL or ≥ 0 since Phase 5); unique (`expense_id`, `user_id`) |
| `expense_split_calculations` | `id` PK; `expense_id` FK → expenses RESTRICT; `revision` (> 0, unique with `expense_id`); `engine_version`; `split_type` (check); `amount_minor` BIGINT (> 0); `currency`; `input_hash` (SHA-256 fingerprint); `inputs` JSON; `allocations` JSON (full result snapshot, with names); `remainder_minor` (≥ 0); `reason` (check: created, updated, recalculated, backfill); `calculated_by` FK → users RESTRICT (nullable); `created_at`. Append-only. |
| `settlements` | `id` UUID PK; `trip_id` FK → trips RESTRICT; `payer_id`, `receiver_id`, `created_by`, `confirmed_by`, `rejected_by`, `cancelled_by` FK → users RESTRICT; `amount_minor` **BIGINT**; `currency`; `status`; `payment_method`; `reference` (100); `note` text (≤ 500 in the API); `client_request_id` (unique with `created_by`); `confirmed_at`, `rejected_at`, `rejection_reason`, `cancelled_at`, `cancellation_reason`; `version` (optimistic lock); timestamps. Checks: amount > 0; payer ≠ receiver; status and method valid; status/timestamp consistency; a reversal has a reason. Indexes on (`trip_id`, `status`, `created_at`), (`trip_id`, `created_at`), `payer_id` and `receiver_id`. `trip_activities.settlement_id` FK → settlements RESTRICT, indexed with `created_at`. |
| `expense_splits` | `id` PK; `expense_id` FK → expenses RESTRICT; `calculation_id` FK → expense_split_calculations RESTRICT (indexed); `user_id` FK → users RESTRICT (indexed); `is_participant`, `is_payer`; `configured_value` BIGINT; `paid_amount_minor`, `share_amount_minor`, `net_amount_minor`, `rounding_adjustment_minor` BIGINT; timestamps. Unique (`expense_id`, `user_id`). Checks: paid ≥ 0, share ≥ 0, `net = paid − share`, adjustment ≥ 0, share only for participants, `is_payer = (paid > 0)`, and the person is a participant or a payer. |

Migrations:

- `alembic/versions/20261208_0001_phase1_auth_tables.py` (revision `0001_phase1_auth`).
- `alembic/versions/20261208_0002_phase2_trips.py` (revision `0002_phase2_trips`):
  - Additive only: it creates the two tables above and touches no Phase 1 table.
  - Verified on SQLite with upgrade, `alembic check`, downgrade and upgrade again.
  - Applied to Neon (PostgreSQL 18) on 2026-12-08, after a read-only inspection.

- `alembic/versions/20261209_0003_phase3_members.py` (revision `0003_phase3_members`):
  - Additive only: it creates `trip_invitations` and `trip_activities` and adds columns, constraints and an index to `trip_members`. Existing rows are back-filled (`status = 'active'`, `joined_at = created_at`).
  - Verified on SQLite with existing data, followed by upgrade, `alembic check` (no drift), downgrade and upgrade again.
  - Applied to Neon on 2026-12-09, after a read-only inspection.

- `alembic/versions/20261209_0004_phase4_expenses.py` (revision `0004_phase4_expenses`):
  - Additive only: it creates the four expense tables, seeds the 12 categories, and adds the nullable `trip_activities.expense_id` column with its FK and index.
  - Verified on SQLite (upgrade, downgrade, upgrade) and in throwaway PostgreSQL schemas.
  - Applied to Neon on 2026-12-09 after `python -m app.scripts.inspect_db`. No existing rows were changed.

- `alembic/versions/20261209_0005_phase5_splits.py` (revision `0005_phase5_splits`):
  - Additive: it creates the two split tables and relaxes one CHECK (`split_value > 0` to `>= 0`). No rows are changed.
  - Verified on SQLite (upgrade, `alembic check` with no drift, downgrade, upgrade) and in throwaway PostgreSQL schemas.
  - Applied to Neon on 2026-12-09 after `inspect_db`. There were 0 expenses, so there was nothing to backfill.

- `alembic/versions/20261209_0006_phase6_settlements.py` (revision `0006_phase6_settlements`):
  - Additive: it creates `settlements` with its checks and indexes, and adds `trip_activities.settlement_id`. No rows are changed.
  - Verified on SQLite (the migration test upgrades to head, checks the new table, constraints and indexes, then downgrades) and by every E2E run, which migrates a fresh database to head.
  - Applied to Neon on 2026-12-09 after `inspect_db`. `alembic check` reports no drift; all 10 CHECK constraints and the indexes are present. `reconcile_balances` found nothing to fix.

To purge long-expired tokens and mark expired invitations, run `python -m app.scripts.cleanup_tokens` daily.

- `alembic/versions/20261210_0007_phase7_notifications.py` (revision `0007_phase7_notifications`):
  - Additive: it creates `notifications`, `notification_preferences` and `email_deliveries`. No existing table or row is changed. The downgrade refuses to run while those tables hold data.
  - Verified on a throwaway PostgreSQL schema: upgrade, `alembic check` (no drift), downgrade, upgrade.
  - Applied to Neon on 2026-12-10 after `inspect_db`. `alembic check` reports no drift; existing row counts are unchanged.

- `alembic/versions/20261210_0008_phase8_activity_history.py` (revision `0008_phase8_activity_history`):
  - Extends `trip_activities`: no row is deleted. Existing entries get a category, names and a description; each existing trip gets a `trip_created` entry from its real creator and creation time. Then it adds the checks, indexes and append-only triggers. The downgrade refuses to run while it would lose history.
  - Verified on throwaway PostgreSQL schemas: upgrade, `alembic check` (no drift), downgrade, upgrade; upgrade with existing data; and the triggers refusing UPDATE, DELETE and TRUNCATE.
  - Applied to Neon on 2026-12-10.

---

## Testing

The test suites **never touch Neon or any production data**.

```bash
# Backend: isolated in-memory database, rebuilt for every test
cd backend && python -m pytest

# Backend against PostgreSQL, option 1: a dedicated database whose name contains "test"
# (the suite drops and recreates its tables)
TEST_DATABASE_URL=postgresql://.../tripzy_test?sslmode=require python -m pytest

# Backend against PostgreSQL, option 2: a throwaway schema in any database (e.g. Neon).
# Every table lives in that schema, and the schema is dropped at the end. Public tables are
# never touched. Use the *direct* (non-pooler) endpoint: the search_path is set per connection.
TEST_DATABASE_URL=postgresql://...direct-host.../db?sslmode=require \
TEST_DATABASE_SCHEMA=tripzy_test_ci python -m pytest

# Frontend unit and integration tests
cd frontend && npm test

# End-to-end tests (Playwright, uses the installed Microsoft Edge)
cd frontend && npm run test:e2e
```

The end-to-end run never touches Neon. It starts its own backend on port 8001, with a **brand-new throwaway SQLite database** built by the real Alembic migrations and the file mail outbox (`frontend/e2e/.tmp/`). It also starts a Vite dev server on port 5174, which can run alongside your own `npm run dev`. Playwright reads the verification and reset links from the outbox. To use Playwright's bundled Chromium instead of Edge, run `npx playwright install chromium` and set `E2E_BROWSER_CHANNEL=`.

On Windows, run Vitest from PowerShell or cmd, which use an upper-case `C:` path. Under Git Bash, the lower-case `c:` drive path makes Vitest load modules twice and fail with "failed to find the current suite".

**End-to-end against PostgreSQL (optional).** Set `E2E_PG_URL` to a **direct** (non-pooler) PostgreSQL URL and `E2E_PG_SCHEMA` to a name starting with `tripzy_e2e_`. The E2E backend then runs the real migrations inside that throwaway schema instead of SQLite, the specs check rows in it, and the global teardown drops it. The `public` schema is never read or written. `frontend/e2e/db_tool.py` refuses any schema whose name does not start with `tripzy_e2e_`, and it only runs `SELECT` queries.

```powershell
$env:E2E_PG_URL = "postgresql://...direct-host.../db?sslmode=require"   # not committed anywhere
$env:E2E_PG_SCHEMA = "tripzy_e2e_local"
npx playwright test e2e/phase4-expenses.spec.js
```

**Latest run (2026-12-11), before the first Vercel release**

| Suite | Result |
|---|---|
| Backend, PostgreSQL 18 (local, throwaway) | 667 passed |
| Backend, SQLite | 658 passed, 9 skipped (PostgreSQL-only tests) |
| Frontend, Vitest | 420 passed |
| End-to-end | 98 tests. The full run had 2 failures and 6 tests not run; after the fix, those specs were re-run and passed |
| Load, 50 people at once (`backend/tests/load/people.py`, local PostgreSQL) | 4,157 requests, no errors, every balance exact |

To launch, follow [Deploying to Vercel](docs/deployment-vercel.md). `backend/tests/load/` refuses to run against anything but a test database. Earlier results: [Phase 10 audit](docs/audit-phase10.md#tests).

**Phase 9 run (2026-12-10)**

| Suite | Tests | Result |
|---|---|---|
| Backend, SQLite (`python -m pytest`) | 589 | 581 passed, 8 skipped (PostgreSQL-only tests) |
| Backend, Neon PostgreSQL in throwaway `tripzy_test_*` schemas | 589 | 589 passed |
| Frontend, Vitest (`npm test`, from PowerShell) | 315 in 22 files | 315 passed |
| End-to-end, SQLite (`npm run test:e2e`) | 57 | 57 passed (49 existing + 8 for Phase 9) |
| Production build (`npm run build`) | | OK |

Phase 9 adds `backend/tests/test_reports.py`, `frontend/src/pages/trips/reports.test.jsx` and `frontend/e2e/phase9-reports.spec.js` (which opens the downloaded CSV and PDF files). Phase 8 added `backend/tests/test_activities.py`, `frontend/src/pages/trips/activity.test.jsx` and `frontend/e2e/phase8-activity.spec.js` (several users in separate browser sessions). Phase 7 added `backend/tests/test_dashboard.py`, `test_notifications.py` and `test_realtime.py`; `frontend/src/pages/dashboard.test.jsx`, `notifications.test.jsx`, `src/services/realtimeClient.test.js` and `src/hooks/useRealtime.test.jsx`; and `frontend/e2e/phase7-dashboard.spec.js`.

Phase 6 adds the following tests.

- **`backend/tests/test_settlement_engine.py` (17 tests, no database):** the balance formula and statuses; invariant checks (unbalanced totals, non-zero sum, floats, booleans, negatives, duplicates); suggestions for 0, 2 and 4 people, exact matches first, largest-first greedy, the spec example in paise, determinism under shuffled input, and a plan checker. A **Hypothesis property test** over 400 generated zero-sum balance sets (up to 13 people, amounts up to 10¹²) checks that every plan settles everyone exactly, uses at most debtors + creditors − 1 positive integer payments, only has debtors paying creditors, and is deterministic.
- **`backend/tests/test_settlements_api.py` (32 tests):** the spec's four-member example compared with an independent calculation and the persisted `expense_splits` rows (E3 is 266.66/266.67/266.67, not "₹400 each"), followed through to everyone settled; deleted expenses excluded; report → pending (no balance change) → confirm, with emails and activity; only the receiver confirms (not the payer, an admin or a third member); double confirmation → 409; reject needs a reason and keeps the record; cancel by the payer or an admin, not the receiver; receiver-recorded payments are confirmed at once and can be reversed with a reason; nobody records payments between two other people; amount limits counting pending payments; validation (0, negative, float, string, boolean, method, lengths, currency, unknown fields); idempotency (one row, one email); viewers are read-only and can't be asked to confirm; other trips and former members get 404; former members keep their balance; archived trips are read-only; corrupted, stale and missing splits are reported (409 for suggestions and new payments) and fixed by Recalculate; history search, filters, sort and pagination; the reconcile script (dry run, then `--apply`); and on PostgreSQL, concurrent confirm/cancel (exactly one wins) and concurrent reports that can't overshoot the balance or duplicate an idempotency key.
- **`frontend/src/pages/trips/settlements.test.jsx` (16 tests):** the tab, member cards with Owes / Gets back / Settled, empty and error states, the integrity alert, recording a suggested payment (prefill, review step, one request with an integer amount and an idempotency key, refetch), client and server validation, confirming and rejecting (a reason is required, 409 handling), viewers, URL history filters, parameter serialisation, stale marking after expense changes, keeping the last data on a failed refresh, the outstanding hint, activity descriptions, and polling (pauses while hidden, refreshes on return and on focus).
- **`frontend/e2e/phase6-settlements.spec.js` (5 scenarios with database assertions):** the four-member example from the persisted allocations; report → pending → receiver confirms in another browser (balances unchanged until then, no self-confirmation, double confirm → 409); reject with a reason, plus idempotent retry and the history filter; receiver records cash, then everyone settles up; and no horizontal overflow at 320, 375, 768 and 1440 px.

Phase 5 adds the following tests.

- **`backend/tests/test_split_engine.py` (38 tests, no database):**
  - Every method on the spec's examples: ₹1,000 / 3, custom 500/700/800, percentages 50/30/20, shares 1:2:3, and ₹900 shared by 3 of 5.
  - Multiple payers with nets +1,000 / 0 / −1,000.
  - Payers who don't participate.
  - Rounding: 1, 2 and 100 paise / 3; 10,000 / 6; fractional percentages and weights.
  - Zero weights, tiny and huge amounts, 100 people.
  - Input-order independence and fingerprints.
  - Every validation message.
  - The invariant guard.
  - A **Hypothesis property test** over 400 generated inputs (any method, 1–25 people, payers inside or outside the group, amounts up to 10¹⁵), checking:
    - no negative values and nobody twice;
    - shares add up to the amount and nets to 0;
    - shuffled input gives an identical result;
    - every share is within one minor unit of its exact value.
- **`backend/tests/test_splits_api.py` (23 tests):**
  - Persistence on create and the database rows.
  - Every method through the API.
  - Selective splits with a non-participating payer.
  - Invalid configurations save nothing; client-sent shares are rejected.
  - Recalculation on edit with revision history; non-financial edits don't recalculate; stale-version conflicts keep the old split.
  - Deleted expenses are excluded but kept.
  - Recalculate: a no-op when up to date, and repairs missing or partial rows.
  - The engine-version stale flag.
  - Permissions (viewer, other member, outsider, cross-trip) and archived trips.
  - Preview.
  - Removed members, and 100-person groups.
  - An invariant failure saves nothing and leaks nothing.
  - Concurrent recalculations write one revision (PostgreSQL).
- **`frontend/src/utils/splitEngine.test.js` (12 tests):** the frontend estimate matches the backend algorithm, including rounding cases, tie-break, zero weights and nets.
- **Updated tests:** `money.test.js` (0% and 0 shares are now allowed; the new messages) and `expenses.test.jsx` (10 more):
  - the split breakdown table and nets;
  - the rounding note;
  - recalculate (up to date, and a new revision);
  - a missing split, and the calculation history;
  - viewer read-only, with a load-error retry;
  - a deleted expense's split;
  - live equal estimates, remaining custom amounts, share estimates and all-zero shares;
  - the payload contains configuration only.
- **`frontend/e2e/phase5-splits.spec.js` (6 scenarios), each checked against `expense_splits` and `expense_split_calculations`:**
  1. ₹1,000 split equally among 3 of 5 members, with the backend rows, the tie-break and the breakdown.
  2. Two payers with nets +₹1,000 / ₹0 / −₹1,000, at 1440, 375 and 320 px with no overflow.
  3. Custom amounts blocked at "₹200.00 remaining to allocate", then saved.
  4. 90% rejected by the UI and by the API, then 100% saved.
  5. An edit changing participants and method: the old allocation is inactive, revision 2 is saved, the history is shown, and a title-only edit adds no revision.
  6. A deleted expense is excluded from active splits, with its rows and history kept and recalculation refused.

Phase 4 added the following tests.

- **`backend/tests/test_expenses.py` (57 tests):**
  - Categories, and create with one or several payers.
  - Every validation rule: payer total, duplicates, non-members, currency, maximum amount, dates, float and string amounts, unknown fields, and every split type.
  - Idempotent replays.
  - The role matrix: admin, member (own expenses or not), viewer, stranger, former member.
  - Partial edits, stale versions (409), and no-op edits.
  - Soft delete and the admin-only deleted view.
  - History diffs.
  - Search, every filter, every sort and pagination; the summary.
  - Archived trips are read-only.
  - Concurrent edits on PostgreSQL: exactly one wins.
- **`frontend/src/utils/money.test.js` (36 cases):**
  - Exact parsing: "0.1" + "0.2" is exactly "0.3", with no float rounding.
  - Limits, Indian formatting, percentages and shares.
  - Building payloads and diffing edits.
- **`frontend/src/pages/trips/expenses.test.jsx` (16 tests):** the list with real API data, the empty and error states, filters in the URL, the summary cards, the viewer and archived restrictions, the payer and split validation messages, the payload, the idempotency key, the conflict flow, the financial-change confirmation, delete, and details with history.
- **`frontend/e2e/phase4-expenses.spec.js` (8 scenarios), each checked against the database:**
  1. A basic expense: add it, see it in the list, refresh, and find it in the database.
  2. Multiple payers must add up to the total.
  3. Selected participants (3 of 5 members).
  4. Editing the amount, payers and participants (persisted and recorded in the history).
  5. Delete: confirmation, hidden from the list, excluded from totals, history kept.
  6. Permissions enforced by the server.
  7. Financial accuracy: no rounding, and invalid input rejected.
  8. The responsive expense workflow, with screenshots in `frontend/e2e/.tmp/screens/p4-*.png`.

**Earlier phases in detail**
- **Backend (131 tests, Phases 1–2):** 67 from Phase 1 and 64 for trips. The per-cover test runs once for each of the 15 covers.
  - The full trip suite also passed against Neon PostgreSQL 18 in a throwaway `tripzy_test_*` schema, which was dropped afterwards.
  - The Phase 1 tests are listed below.
  - Accounts: registration, duplicate email, password hashing and policy.
  - Login: valid and invalid credentials, rate limiting, suspended accounts.
  - Verification: valid, expired, reused and resent tokens.
  - Recovery: forgot and reset password, single use, expiry.
  - Sessions: refresh rotation, reuse detection, the CSRF header, logout.
  - Unauthorized access: forged, expired and `alg=none` tokens.
  - Profile: profile updates, password change, email change.
  - Other: CORS, security headers, the permission matrix, migration upgrade and downgrade, token cleanup.
- **Trip backend tests (59):**
  - Create, with validation of every field (blank values, lengths, dates, budget, cover, currency, unknown fields) and sanitisation.
  - Idempotent replays, scoped per user.
  - Listing: own trips only, pagination, literal search (`%`, `_`), status and destination filters, all sorts, and stats.
  - Access: strangers get 404 on every route and verb; malformed IDs are rejected; members and viewers are view-only; only the creator can delete.
  - Editing: partial updates, clearing fields, stale-version 409, and date-driven status changes.
  - Status: auto-promotion, complete and reopen, invalid transitions, archive and restore, and read-only archived trips.
  - Deletion: soft delete keeps the rows.
  - Covers: the endpoint, and the backend and frontend catalogues are kept in sync.
- **Frontend (83 tests):**
  - Phase 1 (40): form validation messages, the password visibility toggle, the login and registration flows, Redux auth state, session bootstrap, single-flight refresh, protected routes, profile editing, avatar selection (including the keyboard), password change, and the verification screens.
  - Phase 2 (43):
    - My Trips: cards with real data, the empty and error states with retry, debounced search with a no-match state, the status, destination and sort filters, and pagination.
    - The archived list.
    - Create: validation, cover selection, the payload with no client-supplied owner, and idempotency-key reuse on retry.
    - Detail: future tabs disabled, viewers see no management controls, and 404 or malformed IDs show "Trip not found".
    - Edit: prepopulated form, only changed fields plus `version` sent, and the 409 reload flow.
    - Settings: complete and reopen, archive with confirmation and restore, rejected transitions, typed-name delete, and creator-only delete.
    - Dashboard stats.
    - The Redux slice: caching, dedupe, out-of-order responses, and stale marking.
    - The form helpers.
    - The route guards now cover the trip pages.
- **End-to-end (6 tests).** One of them checks that the favicons, manifest and logo files are served and linked.
  - **The Phase 2 journey:**
    1. Log in.
    2. Open the dashboard.
    3. Start creating a trip and check the validation.
    4. Select a cover.
    5. Enter the trip details.
    6. Save.
    7. Find the trip in My Trips, including search.
    8. Open its details.
    9. Edit it, with the dates moved so it becomes active.
    10. Change the cover.
    11. Change the status: complete, reopen, complete.
    12. Archive it, and find it in the archived list rather than My Trips.
    13. Restore it to its previous status.
    14. Confirm the data persists after a full refresh.
    15. Try to reach it from a second account: the UI shows "Trip not found", and the API returns 404 for GET, PATCH and DELETE.

    Finally, delete the trip as its creator, with the typed confirmation.
  - The complete journey: register, try to sign in unverified, verify, log in, dashboard, reload, profile, avatar, name, password change, logout, log in with the new password, forgot and reset password (single use), and unauthorized access.
  - The email-change flow.
  - Responsive checks of every screen, the trip pages included, at 320, 360, 375, 390, 430, 768, 1024, 1366, 1440, 1920 and 2560 px: no horizontal overflow, the correct navigation per breakpoint, and dialog sizing. Screenshots are saved to `frontend/e2e/.tmp/screens/`.

---

## Production checklist

See [Deployment, backup and recovery](docs/deployment.md).

## Known limitations

- **Reports are about one trip.** There is no report across trips.
- **An export holds at most 20,000 expenses** (narrow the filters), and the PDF lists at most 1,000 of them and 100 payments; it says so when it leaves any out. The CSV is always complete.
- **PDF text:** characters outside the embedded fonts (emoji, and scripts other than Latin, Devanagari and Gujarati) can't be printed: symbols are dropped and letters become "?". The CSV keeps them.
- **Reports are recalculated on every request.** That's fine for the trip sizes Tripzy is meant for; nothing is cached.
- **The activity history starts with Phase 8 for trip and account changes.** Trip edits and account events made before it weren't recorded. Earlier member, expense and settlement entries are kept, with whatever detail they had.
- **A trip becoming active on its start date isn't logged:** the status follows from the date, and nobody does anything.
- **The activity person filter lists current members.** Use search to find someone who has left.
- **Trip dates use UTC "today."** A trip becomes active when its start date is reached in UTC. In India (UTC+5:30) that is 05:30 local time on the start date. The overview's "Starts in N days" line uses the browser's local date.
- **Trip search uses `ILIKE` with B-tree indexes.** This is fine at per-user scale. For very large datasets, add a `pg_trgm` GIN index on `trips.name` and `trips.destination` (PostgreSQL only).
- **Expense search uses `ILIKE` and `EXISTS` subqueries** over title, notes, payer names and category names. This is fine at per-trip scale.
- **Percentages have two decimals (basis points).** Three equal percentages can't total exactly 100%; use an equal split or equal shares for exact thirds.
- **Rounding paisa tie-break is by user id.** It is deterministic and documented, but not "the first person listed". The UI marks who received it.
- **Tripzy doesn't verify payments.** It records what members report. A payment counts once its receiver confirms it, or when the receiver records it themselves; there is no UPI or bank integration.
- **Live events need one API process by default.** With `REALTIME_BACKEND=memory`, several workers or instances only reach their own sockets; the others' users fall back on polling. Use `postgres` for more than one.
- **`REALTIME_BACKEND=postgres` keeps a connection open,** so a Neon compute never scales to zero.
- **Notification emails are sent at least once.** A crash between the mail server accepting a message and the row being updated can repeat one email.
- **There are no system announcements:** Tripzy has no operator role to send them. The `system` category holds account and security notices.
- **Live updates don't cover browsers that are closed:** there are no push notifications.
- **Suggested payments are near-minimal, not optimal.** The greedy plan uses at most (people who owe + people owed − 1) payments; the true minimum can occasionally be lower.
- **People who have left a trip can't confirm payments.** A member can't report paying someone who has left. The other direction still works: if a former member paid someone, the receiver can record it.
- **History date filters use UTC dates** (`created_at`).
- **Expenses are single-currency.** Every expense uses the trip's currency; multi-currency is a later phase.
- **Invitation emails are sent inside the request,** so the admin sees the real result. That takes up to `SMTP_TIMEOUT_SECONDS` for each address on a slow SMTP server, which is why a batch is limited to 10 addresses. A queue-based outbox would be the next step at higher volume.
- **Shareable-link URLs can't be shown again later.** Only a hash is stored. Copy the link when it's created (it stays copyable for the rest of that browser session), or regenerate it.
- **New users who verify their email in a different tab** come back to an email invitation through the dashboard's "Trip invitations" card. For a shareable link, they open the link again after signing in.
- **Rate limiting is per process by default** (see above).
- **No self-service account deletion or data export.** See [privacy](docs/privacy.md).
- **Nothing works offline.** A banner says so, what you typed is kept on screen, and nothing is queued.
- **Registering with a taken email says so** (409), which reveals that the account exists. It's rate limited.
- **Signing out while offline** ends the session in this browser; on the server it lasts until it expires.
