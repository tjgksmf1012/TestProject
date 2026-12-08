"""DB 세션 팩토리."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from teamflow.config import get_settings

_engine_lock = threading.Lock()
_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def _enable_sqlite_pragmas(dbapi_conn, _connection_record) -> None:
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        # 파일 기반 SQLite 에서는 WAL + synchronous=NORMAL 로 동시 쓰기 락 경합을 대폭 완화한다.
        db_list = cursor.execute("PRAGMA database_list").fetchall()
        main_path = str(db_list[0][2]) if db_list and len(db_list[0]) >= 3 else ""
        if main_path and main_path != ":memory:":
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                settings = get_settings()
                url = settings.resolved_database_url()
                kwargs: dict[str, object] = {
                    "echo": settings.debug,
                    "pool_pre_ping": True,
                }
                if not url.startswith("sqlite"):
                    kwargs["connect_args"] = {
                        "connect_timeout": 10,
                    }
                engine = create_engine(url, **kwargs)
                if url.startswith("sqlite"):
                    event.listen(engine, "connect", _enable_sqlite_pragmas)
                _engine = engine
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(bind=get_engine(), expire_on_commit=False)
    return _session_factory


def configure(engine: Engine) -> None:
    """테스트에서 엔진을 갈아끼울 때 쓴다."""
    global _engine, _session_factory
    _engine = engine
    _session_factory = sessionmaker(bind=engine, expire_on_commit=False)


@contextmanager
def session_scope() -> Iterator[Session]:
    """트랜잭션 경계. 예외가 나면 롤백한다."""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Iterator[Session]:
    """FastAPI 의존성."""
    with session_scope() as session:
        yield session
