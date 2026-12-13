# Database and migrations

PostgreSQL (Neon), 20 tables, newest revision `0009_rate_limits` (adds `rate_limits`, which is only used with `RATE_LIMIT_BACKEND=database`). Column-by-column details are in the [README](../README.md#database-schema). SQLite is used only by tests.

## Rules the database itself enforces

- Money is stored in integer columns, with checks that amounts are positive.
- Foreign keys use `RESTRICT` for anything financial, so a trip, member or expense that others refer to can't be deleted.
- One membership row per person and trip; unique emails; unique idempotency keys.
- Roles, statuses and split types are limited by check constraints.
- Expenses, trips and members are never deleted, only marked.

## Connections

A pool per process: `DB_POOL_SIZE` (5) plus `DB_MAX_OVERFLOW` (5), checked before use and replaced after 5 minutes. A request that can't connect or get a connection within 10 seconds gets 503. Use Neon's **pooler** address for the API and the **direct** address for migrations, backups and `REALTIME_DATABASE_URL`.

## Migrations

From `backend/`, with its virtual environment:

```bash
python -m app.scripts.inspect_db    # read-only: which database, which revision
python -m alembic history
python -m alembic upgrade head      # changes the database
```

Read the new files in `alembic/versions` and make a restore point first. (`upgrade --sql` doesn't work: 0008 reads existing rows.) Migrations so far only add things. Downgrades refuse to run if they would destroy data; in production restore instead ([deployment.md](deployment.md#rolling-back)).

To write one: change the model, `python -m alembic revision --autogenerate -m "…"`, read the result, and run the tests on **PostgreSQL**. Split anything that renames or removes into two releases: add and copy first, remove once no running version uses it.

## Testing on PostgreSQL

SQLite has no row locks, so it can't prove that concurrent changes are safe. [README, Testing](../README.md#testing) shows how to run the suite in a disposable schema.
