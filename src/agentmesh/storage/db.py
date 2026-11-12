"""Database engine and session management.

The ticketing MCP server runs in a separate process from the API but writes the
same SQLite file, so WAL mode and a busy timeout are set on every connection.
Without them, concurrent writes from the two processes surface as
``database is locked``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from agentmesh.config import get_settings
from agentmesh.observability import get_logger
from agentmesh.storage.models import Base

log = get_logger(__name__)

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def _configure_sqlite(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, _record):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
        finally:
            cursor.close()


def build_engine(db_path: Path | None = None) -> Engine:
    settings = get_settings()
    settings.ensure_dirs()
    path = db_path or settings.app_db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite+pysqlite:///{path}",
        future=True,
        pool_pre_ping=True,
        # check_same_thread off: FastAPI runs sync sessions in a threadpool.
        connect_args={"check_same_thread": False, "timeout": 10},
    )
    _configure_sqlite(engine)
    return engine


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = build_engine()
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(bind=get_engine(), expire_on_commit=False, future=True)
    return _session_factory


def init_db() -> None:
    """Create tables if they are missing. Safe to call on every startup."""
    engine = get_engine()
    Base.metadata.create_all(engine)
    log.info("storage.ready", url=str(engine.url))


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional scope. Commits on success, rolls back on any exception."""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def reset_engine() -> None:
    """Drop cached engine and session factory. Used by tests between temp DBs."""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None
