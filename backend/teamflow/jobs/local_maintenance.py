"""Redis가 없는 로컬 실행에서도 동의와 보존기간 정책을 실행합니다."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

from sqlalchemy import select, text

from teamflow.config import get_settings
from teamflow.db import models as m
from teamflow.db import vocab
from teamflow.db.session import session_scope
from teamflow.jobs import retention
from teamflow.logging_config import configure_logging
from teamflow.services import notification_service

logger = logging.getLogger(__name__)


def run_once() -> dict[str, int]:
    """만료·종료된 대상만 처리하며 반복 실행해도 중복 효과가 없습니다.

    디스크 파일 삭제가 동반되는 단계와 일반 DB 정리/알림 단계를 트랜잭션으로 분리해
    후속 단계 실패 시 이미 삭제된 파일의 DB 메타데이터가 롤백되는 불일치를 막는다 (QA-P1-19).
    """
    settings = get_settings()
    now = datetime.now(UTC)
    # 1단계: 오디오·첨부 파기 (PostgreSQL 환경은 advisory lock 으로 단일 실행 보장)
    with session_scope() as session:
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            acquired = bool(
                session.scalar(text("SELECT pg_try_advisory_xact_lock(74192831)"))
            )
            if not acquired:
                logger.info("다른 인스턴스에서 유지보수 크론이 실행 중이라 건너뜁니다")
                return {
                    "skipped": 1,
                    "deleted": 0,
                    "deleted_attachments": 0,
                    "deleted_sessions": 0,
                    "failed": 0,
                    "revoked": 0,
                    "recovered_meetings": 0,
                    "notices": 0,
                }
        purged = retention.purge_expired_audio(
            session,
            storage_root=settings.audio_storage_root,
            now=now,
            raw_audio_retention_days=settings.raw_audio_retention_days,
        )
        purged_att = retention.purge_expired_attachments(
            session, storage_root=settings.resolved_chat_attachment_root(), now=now,
        )

    # 2단계: 성문 폐기 · 만료 세션 정리 · 고착 회의 복구 · 예정 회의 알림 (독립 트랜잭션)
    with session_scope() as session:
        revoked = retention.purge_revoked_voiceprints(session)
        for project_id in session.scalars(
            select(m.Project.id).where(m.Project.status == vocab.ProjectStatus.FINISHED)
        ).all():
            revoked += len(retention.revoke_project_voiceprints(
                session, project_id, now=now,
            ).revoked_voiceprints)
        deleted_sessions = retention.purge_expired_sessions(session, now=now)
        recovered = retention.recover_stale_processing_meetings(
            session, now=now, storage_root=settings.audio_storage_root,
        )
        notices = notification_service.announce_upcoming_meetings(session, now=now)
    result = {
        "deleted": len(purged.deleted_assets),
        "deleted_attachments": len(purged_att.deleted_assets),
        "deleted_sessions": deleted_sessions,
        "failed": len(purged.failed) + len(purged_att.failed),
        "revoked": revoked,
        "recovered_meetings": len(recovered),
        "notices": notices,
    }
    logger.info("로컬 보존기간 점검: %s", result)
    return result


def main() -> None:
    configure_logging()
    while True:
        try:
            run_once()
        except Exception:
            logger.exception("로컬 유지보수 실패 — 다음 회차에 다시 시도합니다")
        time.sleep(300)


if __name__ == "__main__":
    main()
