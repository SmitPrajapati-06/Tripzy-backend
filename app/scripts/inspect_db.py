"""Read-only pre-migration check: ``python -m app.scripts.inspect_db``.

Connects with DATABASE_URL, prints the server version, existing tables and the
current Alembic revision, and warns if tables that the Phase 1 migration would
create already exist (so nothing is migrated over unknown data). It never
writes to the database.
"""

import sys

from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url

from app.core.config import get_settings
from app.db.session import engine

PHASE1_TABLES = {"users", "refresh_tokens", "email_verification_tokens", "password_reset_tokens"}


def main() -> int:
    url = make_url(get_settings().database_url)
    print(f"Database: {url.render_as_string(hide_password=True)}")
    with engine.connect() as connection:
        if connection.dialect.name == "postgresql":
            print("Server:", connection.execute(text("SELECT version()")).scalar_one().split(",")[0])
        inspector = inspect(connection)
        tables = set(inspector.get_table_names())
        print(f"Existing tables ({len(tables)}): {', '.join(sorted(tables)) or '(none)'}")

        revision = None
        if "alembic_version" in tables:
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
        print(f"Alembic revision: {revision or '(not under Alembic control)'}")

    collisions = (PHASE1_TABLES & tables) if not revision else set()
    if collisions:
        print(
            "\nWARNING: these tables already exist but the database is not managed by Alembic:\n  "
            + ", ".join(sorted(collisions))
            + "\nDo NOT run 'alembic upgrade head' until you have reviewed them. The migration "
            "never drops tables, but it will fail on existing names."
        )
        return 1
    if revision:
        print("\nDatabase is under Alembic control. Run 'alembic upgrade head' to apply pending migrations.")
    else:
        print("\nNo conflicts found. 'alembic upgrade head' will create the Phase 1 tables.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
