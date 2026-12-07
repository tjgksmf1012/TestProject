"""독립형 AI Showcase DB 엔진 & TTL 임시 오디오 정리기."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from showcase.backend.models import ShowcaseBase, ShowcaseSession

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = REPO_ROOT / "data" / "showcase.db"
DEFAULT_UPLOAD_DIR = REPO_ROOT / "data" / "showcase_uploads"

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def _sqlite_pragmas(dbapi_conn, _conn_record) -> None:
    cur = dbapi_conn.cursor()
    try:
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
    finally:
        cur.close()


def get_db_url() -> str:
    custom = os.environ.get("SHOWCASE_DATABASE_URL", "").strip()
    if custom:
        return custom
    DEFAULT_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{DEFAULT_DB_PATH.as_posix()}"


def get_upload_dir() -> Path:
    custom = os.environ.get("SHOWCASE_UPLOAD_DIR", "").strip()
    path = Path(custom) if custom else DEFAULT_UPLOAD_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def configure_db(engine: Engine) -> None:
    global _engine, _session_factory
    _engine = engine
    ShowcaseBase.metadata.create_all(engine)
    _session_factory = sessionmaker(bind=engine, expire_on_commit=False)


def get_engine() -> Engine:
    global _engine, _session_factory
    if _engine is None:
        url = get_db_url()
        eng = create_engine(url, pool_pre_ping=True)
        if url.startswith("sqlite"):
            event.listen(eng, "connect", _sqlite_pragmas)
        ShowcaseBase.metadata.create_all(eng)
        _engine = eng
        _session_factory = sessionmaker(bind=eng, expire_on_commit=False)
    return _engine


@contextmanager
def session_scope() -> Iterator[Session]:
    get_engine()
    assert _session_factory is not None
    session = _session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def ensure_session(session: Session, session_id: str, label: str = "AI 체험 세션") -> str:
    sid = session_id.strip()[:64] or "default"
    row = session.get(ShowcaseSession, sid)
    if row is None:
        row = ShowcaseSession(
            id=sid,
            label=label,
            expires_at=datetime.now(UTC) + timedelta(days=7),
        )
        session.add(row)
        session.flush()
    return row.id


def purge_expired_uploads(*, max_age_hours: int = 24) -> int:
    """24시간 이상 지난 시연 업로드 임시 오디오를 자동 삭제한다."""
    upload_dir = get_upload_dir()
    cutoff = datetime.now(UTC).timestamp() - max_age_hours * 3600
    removed = 0
    for entry in upload_dir.glob("*"):
        if not entry.is_file():
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed
