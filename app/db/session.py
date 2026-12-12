from collections.abc import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings


def build_engine(database_url: str, echo: bool = False, *, pool_size: int = 5, max_overflow: int = 5) -> Engine:
    if database_url.startswith("sqlite"):
        # SQLite is only used by the automated test suite.
        kwargs: dict = {"connect_args": {"check_same_thread": False}}
        if ":memory:" in database_url:
            kwargs["poolclass"] = StaticPool
        engine = create_engine(database_url, echo=echo, **kwargs)

        @event.listens_for(engine, "connect")
        def _enable_sqlite_fks(dbapi_connection, _record):  # pragma: no cover - trivial
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        return engine

    # Fail fast instead of hanging a request when the database can't be reached.
    connect_args: dict = {"connect_timeout": 10}
    if "-pooler." in database_url:
        # Neon's transaction-mode pooler may run each transaction on another server
        # connection, where a prepared statement from an earlier one doesn't exist.
        connect_args["prepare_threshold"] = None
    # Neon closes idle connections; pre-ping and recycle keep the pool healthy.
    return create_engine(
        database_url,
        echo=echo,
        pool_pre_ping=True,
        pool_recycle=300,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=10,
        connect_args=connect_args,
    )


_settings = get_settings()
engine = build_engine(
    _settings.database_url,
    _settings.database_echo,
    pool_size=_settings.db_pool_size,
    max_overflow=_settings.db_max_overflow,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
