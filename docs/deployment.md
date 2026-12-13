# Deployment, backup and recovery

Tripzy has no hosting, domain or pipeline configured yet. This guide works with any host that can run Python, serve static files and keep WebSocket connections open.

## What to run

| Part | How |
|---|---|
| API | `uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-access-log --proxy-headers --forwarded-allow-ips <proxy address>` from `backend/` |
| Frontend | `npm ci && npm run build`, then serve `frontend/dist` |
| Every 2-5 minutes | `python -m app.scripts.deliver_notification_emails` |
| Daily | `python -m app.scripts.cleanup_tokens` |

- **`--no-access-log`:** Tripzy writes its own access log; uvicorn's includes query strings.
- **`--forwarded-allow-ips` must name only your proxy.** With `*` anyone could fake their address and avoid the rate limits. Without it, everybody shares the proxy's address and therefore one limit.
- **One worker, one instance** unless you set `REALTIME_BACKEND=postgres` and `WEB_CONCURRENCY`. Then set `RATE_LIMIT_BACKEND=database` too, or each extra process multiplies the rate limits. For Vercel, follow [deployment-vercel.md](deployment-vercel.md) instead.
- Keep the total of (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`) across processes below the database's connection limit.

Serve the app and the API from the same site, or the `SameSite=Strict` sign-in cookie isn't sent. An nginx example:

```nginx
server {
  listen 443 ssl;
  server_name app.example.com;
  root /srv/tripzy/dist;
  client_max_body_size 1m;

  add_header Strict-Transport-Security "max-age=63072000" always;
  add_header X-Content-Type-Options nosniff always;
  add_header X-Frame-Options DENY always;
  add_header Referrer-Policy no-referrer always;

  location /assets/ { expires 1y; try_files $uri =404; }   # file names contain a hash
  location / { try_files $uri /index.html; }               # index.html must not be cached for long

  location /api/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;         # replace, don't append
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_http_version 1.1;                                # WebSocket
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $http_connection;
    proxy_read_timeout 90s;                                # clients ping every 25 s
  }
}
```

This configuration hasn't been run. Test it in staging. (An `add_header` inside a `location` drops the server's ones; `expires` doesn't.)

## Production settings

In the host's secret store, never in the repository: `ENVIRONMENT=production`, `DATABASE_URL`, a new `JWT_SECRET_KEY` (not the development one), `MAIL_BACKEND=smtp` with the `SMTP_*` values, `FRONTEND_URL` and `CORS_ORIGINS` (exact https addresses). Every variable is described in the [README](../README.md#environment-variables) and [.env.example](../backend/.env.example).

With `ENVIRONMENT=production` the API refuses to start if the secret is weak or a placeholder, email isn't SMTP, the addresses aren't https, the cookie isn't secure, rate limiting is off, or several workers use the in-memory event backend.

## First deployment

1. Commit the code to a private repository. Check that `backend/.env` isn't in it: `git check-ignore backend/.env`.
2. Create separate **staging** and **production** databases.
3. In staging: set the variables, migrate, start, and go through the checklist below.
4. Repeat in production.

## Each release

1. Tests pass: `python -m pytest`, `npm test`, `npm run build`, `npm run test:e2e`.
2. Make a restore point (a Neon branch, or `pg_dump`).
3. If there are migrations, read them, run `python -m app.scripts.inspect_db` (read-only), then `python -m alembic upgrade head`, on the **direct** database address.
4. Deploy the API; wait for `GET /api/v1/health/ready` to return 200.
5. Deploy the frontend. Keep the previous build's `assets/` for a day so that open tabs still load; a tab that can't asks to be reloaded.
6. Sign in, open a trip, watch the error rate for 15 minutes.

## Rolling back

- **Frontend or API:** redeploy the previous build. Migrations so far only add things, so the previous API runs on the newer schema.
- **Database:** don't run `alembic downgrade` in production. Downgrades drop tables, and refuse if they hold data. Fix forward, or restore.
- **Leaked `JWT_SECRET_KEY`:** replace it and restart. Access tokens stop working at once; people with a valid sign-in cookie just get a new one. To sign everybody out, revoke the rows in `refresh_tokens` too.

## Checklist before launch

Application
- [ ] Code committed, private remote, no secrets in it
- [ ] Full test run passes, including the backend on PostgreSQL
- [ ] `alembic current` in production says `0008_phase8_activity_history (head)`

Infrastructure
- [ ] Host, domain and TLS certificate; http redirects to https
- [ ] `/docs` returns 404 in production; a deep link such as `/trips` loads
- [ ] A WebSocket stays open over two minutes (browser developer tools, `/api/v1/ws`)
- [ ] Rate limits see real addresses: 21 wrong sign-ins from one network are blocked, and another network isn't
- [ ] Both scheduled jobs run
- [ ] Logs are collected; alerts are set ([operations.md](operations.md))

Email
- [ ] Real delivery works to Gmail and Outlook; SPF, DKIM and DMARC are set for the sending domain
- [ ] Links in the emails open the production site

Data
- [ ] Backups confirmed in the database provider's console, retention written down
- [ ] A restore has been **rehearsed**
- [ ] Privacy policy and contact published ([privacy.md](privacy.md))

## Backup and recovery

**Nothing about backups has been verified.** It depends on the Neon plan, which only the console shows. The database holds everything worth backing up; Tripzy stores no uploaded files.

| | Proposed target | To confirm |
|---|---|---|
| RPO (data you may lose) | 1 hour | Neon's point-in-time history covers it, and for how many days |
| RTO (time to be back) | 4 hours | A rehearsed restore takes less |

Keep a second copy outside Neon, so a lost account isn't lost data. Weekly, on the direct address, with the connection details in the environment rather than on the command line:

```bash
pg_dump --format=custom --no-owner --file=tripzy-$(date +%F).dump   # uses PGHOST, PGUSER, PGPASSWORD, PGDATABASE
```

Encrypt it: it contains names, emails and password hashes. `pg_dump` must be at least the server's version (18).

**To restore**
1. Stop the API, so nothing is written in the meantime.
2. Create a Neon branch at a time before the problem, or `pg_restore --no-owner` into an **empty** database. Never restore over the live one.
3. Point a staging API at it. Check `python -m alembic current`, then `python -m app.scripts.reconcile_balances` (it only reports unless given `--apply`).
4. Switch `DATABASE_URL`, start the API, check `/health/ready` and sign in.
5. Write down what was lost.

Rehearse it before launch and every quarter.
