# Operations and troubleshooting

## Watching it

| Check | Meaning | Use it for |
|---|---|---|
| `GET /api/v1/health/live` | The process answers. Doesn't touch the database | Restarting a stuck process |
| `GET /api/v1/health/ready` | 200, or 503 when the database can't be reached | Load balancer, uptime monitor |

Don't restart on `ready`: a database outage would then restart the API endlessly.

Logs go to the standard error stream; in production, one JSON object per line. Every line has the request id, which the browser also receives as `X-Request-ID`. Passwords, tokens and connection strings are masked.

| Logger | What it says | Alert when |
|---|---|---|
| `tripzy.request` | Method, path, status, duration. A slow request is a warning | 5xx above 1% for 5 minutes; a 95th percentile above 1 s |
| `tripzy.client` | Errors in people's browsers | A sudden rise, especially after a release |
| `tripzy.email` | Mail that couldn't be sent | Any repeated failure |

No monitoring service is connected. Any uptime checker on `/health/ready` and any log collector will do. Also watch the number of database connections, and rows stuck in the email outbox.

## Troubleshooting

| What you see | Likely reason | What to do |
|---|---|---|
| The API won't start and lists variables | Missing or unsafe configuration | Set what it names |
| 503 `database_unavailable` | Database down, or all connections in use | Database provider's status; connection count against `DB_POOL_SIZE` |
| `prepared statement … does not exist` | A transaction pooler whose host name doesn't contain `-pooler.` | Use Neon's own address; the API switches prepared statements off for it |
| Sign-in works but a reload signs you out | The cookie isn't sent: different sites, or http | Same site for both, https, or `COOKIE_SAMESITE=none` with `COOKIE_SECURE=true` |
| CORS error in the browser | `CORS_ORIGINS` doesn't match exactly | Correct it. Never use `*` |
| Everyone gets 429 together | The API sees the proxy's address | `--proxy-headers --forwarded-allow-ips <proxy>` |
| Changes take 10 seconds to appear | No WebSocket, so it's polling. Normal on Vercel, where live updates are off | Proxy must pass upgrades; check `FRONTEND_URL` and `CORS_ORIGINS`; with several processes use `REALTIME_BACKEND=postgres` |
| No notification emails | Scheduled job isn't running, or SMTP fails | Run `python -m app.scripts.deliver_notification_emails` and read its output |
| No emails at all, and no error | `MAIL_BACKEND=file` | Set `smtp`. If `.env` sets a variable twice, the last one wins |
| Inviting several people times out | Emails are sent five at a time while the admin waits | Check the SMTP server; invite fewer at once. The invitations may have been created: look at the list first |
| A blank page after a release | An old tab asked for files that are gone | Reload; keep the previous `assets/` for a day |
| A balance looks wrong | | `python -m app.scripts.reconcile_balances` (reports only) |
| `No module named 'app'` from alembic | Another project's alembic | `python -m alembic` from `backend/` with its own virtual environment |

## If something goes badly wrong

1. Stop the harm: roll back the release, or stop the API.
2. Keep the evidence: save logs before redeploying, and make a database branch.
3. If credentials may have leaked, replace the database password, `JWT_SECRET_KEY` and SMTP password, and revoke sessions.
4. Work out who was affected, using `trip_activities` and the logs. Tell them.
