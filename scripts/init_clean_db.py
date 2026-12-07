#!/usr/bin/env python3
"""실제 팀 운영을 위한 깨끗한 초기 데이터베이스 생성기.

가짜 시연 계정(minsu, haneul 등), 더미 회의, 더미 업무, 소유자 없는 고아 프로젝트를
일절 만들지 않고 Alembic 최신 스키마(`head`)만 깨끗하게 적용합니다.
첫 사용자는 웹에서 회원가입 후 '+ 새 프로젝트'로 소유자 권한 워크스페이스를 생성합니다.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# backend 패키지 경로 추가
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "backend"))

from alembic import command as alembic_command  # noqa: E402
from alembic.config import Config as AlembicConfig  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402

from teamflow.config import get_settings, normalize_database_url  # noqa: E402
from teamflow.db import models as m  # noqa: E402
from teamflow.db import session as db_session  # noqa: E402


def _upgrade_schema(url: str) -> None:
    cfg = AlembicConfig(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "backend" / "migrations"))
    cfg.attributes["database_url"] = url
    cfg.attributes["skip_logging_config"] = True
    alembic_command.upgrade(cfg, "head")


def init_clean_db(database_url: str | None = None, reset: bool = False) -> None:
    url = normalize_database_url(database_url or get_settings().database_url)
    _upgrade_schema(url)
    engine = create_engine(url)
    db_session.configure(engine)

    if reset:
        with db_session.session_scope() as session:
            print("[초기화] 기존 데이터 정리 중...")
            for table in reversed(m.Base.metadata.sorted_tables):
                session.execute(table.delete())
            session.flush()

    print("[초기화 완료] Alembic 최신 스키마가 적용된 깨끗한 데이터베이스가 준비되었습니다.")
    print(
        "[안내] 소유자 없는 고아 프로젝트는 생성하지 않습니다. "
        "웹에서 회원가입 후 '+ 새 프로젝트'로 워크스페이스를 만들어 주세요."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="실사용을 위한 깨끗한 초기 DB 생성")
    parser.add_argument("--database-url", help="설정 대신 이 URL을 쓴다")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="기존 DB 데이터를 완전히 비우고 깨끗하게 초기화한다",
    )
    args = parser.parse_args()
    init_clean_db(args.database_url, reset=args.reset)
