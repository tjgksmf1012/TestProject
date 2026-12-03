"""DB 세션 팩토리."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from teamflow.config import get_settings

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        settings = get_settings()
        url = settings.resolved_database_url()
        kwargs: dict[str, object] = {
            "pool_pre_ping": True,  # 유휴 커넥션이 끊겨도 조용히 재연결
            "echo": settings.debug,
        }
        if not url.startswith("sqlite"):
            if settings.uses_null_pool():
                kwargs["poolclass"] = NullPool
            elif os.getenv("VERCEL") == "1":
                # Fluid Compute 웜 인스턴스에서 매 요청 TLS+SCRAM 재핸드셰이크를 피하면서
                # 인스턴스당 커넥션 상한을 작게 유지한다 (Neon PgBouncer 호환).
                kwargs["pool_size"] = 2
                kwargs["max_overflow"] = 3
                kwargs["pool_recycle"] = 120
                kwargs["pool_timeout"] = 10
        _engine = create_engine(url, **kwargs)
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
