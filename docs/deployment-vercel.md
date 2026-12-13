# Launching Tripzy on Vercel

Two Vercel projects from one repository, and one Neon database:

```
browser ── https://tripzy…  ── frontend project (static files)
                              └─ /api/*  middleware.js ── backend project (FastAPI, Singapore) ── Neon (Singapore)
```

The browser only ever talks to the frontend's address. `middleware.js` passes `/api` on to the backend, so the sign-in cookie works in every browser, including Safari, which blocks cookies from other sites.

> **Nothing is deployed yet.** This configuration follows Vercel's documentation and its Python runtime's source code, but hasn't run on Vercel. Go through [After deploying](#5-after-deploying) before telling anyone the address.

## What is different on Vercel

Vercel runs any number of short-lived copies of the backend. The API refuses to start there with settings that only work in a single process.

| Concern | What Tripzy does |
|---|---|
| Rate limits | Counted in PostgreSQL, shared by every copy |
| Live updates | Off. Every 10 seconds, while its tab is visible, the app asks `GET /updates` whether anything changed, and re-reads only that. (Vercel does support WebSockets, but an open one keeps a function running and billed. To use them: `REALTIME_BACKEND=postgres`, `REALTIME_DATABASE_URL`, `VITE_REALTIME_URL`.) |
| Email after a response | Vercel's Python runtime ends a request only when FastAPI's background tasks have finished. Notification emails are also stored in the database first |
| Scheduled work | `GET /api/v1/cron/daily`, once a day: deletes what has expired, retries unsent email. On a Pro plan, also schedule `/api/v1/cron/emails` every 5 minutes |
| Database connections | Neon's pooled address. At most 15 per copy |
| Files on disk | None are written |
| Limits | 60 seconds a request (Vercel allows 300); Tripzy refuses bodies above 1 MB (Vercel: 4.5 MB) |

## 1. Before you start

- The code in a **private** Git repository. Check first: `git check-ignore backend/.env` must print the path.
- A Vercel plan. **Hobby is for non-commercial use only**; a public product needs Pro.
- An SMTP provider whose sender address you own, with SPF and DKIM set up.
- Two Neon branches: `production`, and one for previews and staging. **Never give the Preview environment the production address**: previews would then change real data.

## 2. Environment variables

*Project > Settings > Environment Variables.* Generate each secret with `python -c "import secrets; print(secrets.token_urlsafe(48))"`.

### Backend project

| Variable | Secret | Development (`backend/.env`) | Preview | Production |
|---|---|---|---|---|
| `ENVIRONMENT` | | `development` | `production` | `production` |
| `DATABASE_URL` | **yes** | Neon development branch | Neon preview branch, pooled | Neon production branch, **pooled** (`-pooler`) |
| `JWT_SECRET_KEY` | **yes** | its own | its own | its own |
| `FRONTEND_URL` | | `http://localhost:5173` | the frontend's preview address | the frontend's address |
| `CORS_ORIGINS` | | `http://localhost:5173` | same as `FRONTEND_URL` | same as `FRONTEND_URL` |
| `MAIL_BACKEND` | | `file` | `smtp` | `smtp` |
| `MAIL_FROM`, `MAIL_FROM_NAME` | | anything | your sender | your sender |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_USE_STARTTLS`, `SMTP_USE_SSL` | | not needed | from your provider | from your provider |
| `SMTP_PASSWORD` | **yes** | not needed | from your provider | from your provider |
| `RATE_LIMIT_BACKEND` | | `memory` | `database` | `database` |
| `REALTIME_BACKEND` | | `memory` | `off` | `off` |
| `PROXY_SECRET` | **yes** | not needed | generate; same in both projects | generate; same in both projects |
| `CRON_SECRET` | **yes** | not needed | generate | generate |

Everything else has a safe default: see [backend/.env.example](../backend/.env.example).

### Frontend project

| Variable | Secret | Development | Preview | Production |
|---|---|---|---|---|
| `BACKEND_ORIGIN` | | not needed | the backend's preview or staging address | the backend's production address |
| `PROXY_SECRET` | **yes** | not needed | as in the backend's Preview | as in the backend's Production |
| `VITE_REALTIME` | public | not needed | `off` | `off` |

`VITE_API_BASE_URL` keeps its default, `/api/v1`. Never create a `VITE_` variable for a secret: it would be readable by every visitor.

## 3. Create the two projects

*Add New > Project > import the repository*, twice.

| Setting | Backend project | Frontend project |
|---|---|---|
| Root Directory | `backend` | `frontend` |
| Framework Preset | FastAPI | Vite |
| Build, install and output | from `vercel.json` | from `vercel.json` (`npm ci`, `npm run build`, `dist`) |
| Runtime | Python 3.14 (`.python-version`) | Node.js 24.x |
| Function region | Singapore, `sin1` (`vercel.json`), next to the database | |
| Deployment Protection | **Off for Production**, or the frontend can't reach it. For Preview, add a bypass or turn it off | as you like |

## 4. Deploy

1. Run every test: see the [README](../README.md#testing).
2. **Back up**: in Neon, create a branch from `production` called `before-<date>`.
3. **Migrate**, from your computer, with the production branch's **direct** address. One change is waiting, `0009_rate_limits`: it adds a table and alters nothing.

   ```powershell
   cd backend
   $env:DATABASE_URL = "<production address WITHOUT -pooler>"
   .venv\Scripts\python -m app.scripts.inspect_db      # read-only: what is there now
   .venv\Scripts\python -m alembic current             # expect 0008_phase8_activity_history
   .venv\Scripts\python -m alembic upgrade head
   .venv\Scripts\python -m alembic current             # expect 0009_rate_limits (head)
   Remove-Item Env:DATABASE_URL
   ```
4. **Backend**: push to the main branch, or

   ```powershell
   cd backend; vercel link; vercel            # a preview, to look at first
   vercel --prod
   ```
   Open `https://<backend>/api/v1/health/ready`: `{"status":"ok","database":"ok"}`. `/docs` must give 404. If it doesn't start, the function's log names the setting that's wrong.
5. **Frontend**: the same in `frontend`.

## 5. After deploying

Use two accounts and two browsers, one of them a phone.

- [ ] `https://<frontend>/api/v1/health/ready` answers: the proxy works
- [ ] Register: the email arrives, and its link opens the **frontend's** address
- [ ] Sign in, reload: still signed in. **Also in Safari on an iPhone**
- [ ] Open `/trips` directly in a new tab
- [ ] Create a trip, invite the second person, accept on the phone
- [ ] Add an expense: the second person sees it within about 10 seconds
- [ ] Settle up; balances and activity agree. Download the CSV and the PDF
- [ ] The response headers of `/api/v1/trips` contain `cache-control: no-store`
- [ ] Two networks: 21 wrong sign-ins from one are refused (429), and the other can still sign in. If both are refused, `PROXY_SECRET` differs between the projects
- [ ] *Backend > Settings > Cron Jobs*: run `daily` once; it returns 200
- [ ] Response times in *Backend > Observability*
- [ ] An uptime monitor on `/api/v1/health/ready`, and an alert on 5xx responses

## 6. Rolling back

- **Frontend or backend:** Vercel project > Deployments > the previous one > *Instant Rollback* (or `vercel rollback`). Takes seconds. Roll back both if the change touched both.
- **Migration 0009:** leave it. The previous version ignores the new table.
- **Data:** never `alembic downgrade` in production. Restore the Neon branch from step 2, or a point in time, and change `DATABASE_URL`; then redeploy, because variables only apply to new deployments. More in [deployment.md](deployment.md#backup-and-recovery).

## Monitoring

Every response carries an `X-Request-ID`, and every log line has the same id. Logs are in *Project > Logs*: search `tripzy.request` for slow or failed requests, `tripzy.client` for errors in people's browsers, and `tripzy.email` for mail that couldn't be sent. Vercel keeps logs briefly; add a log drain to keep them longer. Neon's *Monitoring* page shows connections. No error-tracking service is connected.
