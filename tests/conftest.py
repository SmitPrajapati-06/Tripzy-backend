"""Test configuration.

Tests never touch real application data. By default they use an isolated
in-memory SQLite database that is rebuilt for every test.

To run against PostgreSQL, set TEST_DATABASE_URL and either
* point it at a dedicated database whose name contains "test", or
* set TEST_DATABASE_SCHEMA (must start with "tripzy_test_"): every table is
  created inside that throwaway schema, which is dropped at the end of the
  run. The ``public`` schema and its data are never touched. Use a *direct*
  (non-pooled) Neon endpoint for this, because the search_path is set per
  connection.
"""

import os

_test_db = os.environ.get("TEST_DATABASE_URL", "sqlite+pysqlite:///:memory:")
_test_schema = os.environ.get("TEST_DATABASE_SCHEMA")
if _test_schema and not (_test_schema.startswith("tripzy_test_") and _test_schema.replace("_", "").isalnum()):
    raise RuntimeError("TEST_DATABASE_SCHEMA must start with 'tripzy_test_' and be alphanumeric/underscores")
_db_name = _test_db.rsplit("/", 1)[-1].split("?")[0].lower()
if not _test_db.startswith("sqlite") and not _test_schema and "test" not in _db_name:
    raise RuntimeError("TEST_DATABASE_URL must point to a database whose name contains 'test' (or set TEST_DATABASE_SCHEMA)")

# Must be set before the application is imported.
os.environ.update(
    {
        "ENVIRONMENT": "test",
        "DATABASE_URL": _test_db,
        "JWT_SECRET_KEY": "test-secret-key-that-is-long-enough-1234567890",
        "MAIL_BACKEND": "memory",
        "FRONTEND_URL": "http://localhost:5173",
        "CORS_ORIGINS": "http://localhost:5173",
        "RATE_LIMIT_ENABLED": "true",
    }
)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.rate_limit import reset_rate_limits  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.services.email_service import memory_outbox  # noqa: E402
from tests.helpers import login, register_and_verify  # noqa: E402

if _test_schema:
    from sqlalchemy import event, text  # noqa: E402

    with engine.begin() as _conn:
        _conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{_test_schema}"'))

    @event.listens_for(engine, "connect")
    def _use_test_schema(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute(f'SET search_path TO "{_test_schema}"')
        cursor.close()
        dbapi_connection.commit()

    engine.dispose()  # make sure every pooled connection gets the search_path


@pytest.fixture(scope="session", autouse=True)
def _drop_test_schema():
    yield
    if _test_schema:
        engine.dispose()
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{_test_schema}" CASCADE'))

@pytest.fixture(autouse=True)
def _fresh_state():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    reset_rate_limits()
    memory_outbox.clear()
    yield
    Base.metadata.drop_all(engine)


@pytest.fixture
def client() -> TestClient:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def logged_in(client: TestClient) -> dict:
    """A verified, signed-in user. Returns the login response body."""
    register_and_verify(client)
    response = login(client)
    assert response.status_code == 200, response.text
    return response.json()
