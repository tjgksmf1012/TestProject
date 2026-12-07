"""실사용 TeamFlow 용 실용 AI 어시스트 서비스 (불변식 100% 준수).

제공 기능:
  1. 크로스-미팅 시맨틱 검색 & 근거 Q&A (`ask_project_meetings`)
  2. 회의 전 30초 브리핑 (`get_pre_meeting_brief`)
  3. 채팅→업무 초안 자동 채우기 & 기존 칸반 중복 경고 (`draft_chat_to_task`)
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from teamflow.config import get_settings
from teamflow.db import live
from teamflow.db import models as m
from teamflow.db.vocab import MeetingEventType, TaskStatus

_PACKAGES_DIR = str(Path(__file__).resolve().parents[3] / "packages")
if _PACKAGES_DIR not in sys.path:
    sys.path.insert(0, _PACKAGES_DIR)

from teamflow_ai.client import LocalAiHubClient  # noqa: E402


def _hub_client() -> LocalAiHubClient:
    settings = get_settings()
    return LocalAiHubClient(
        base_url=settings.ai_hub_url,
        timeout=settings.ai_hub_timeout_sec,
    )


def ask_project_meetings(
    session: Session,
    *,
    project_id: int,
    question: str,
    top_k: int = 5,
    use_llm: bool = True,
) -> dict[str, Any]:
    """프로젝트 내 모든 회의 발화에서 시맨틱 근거를 찾아 Q&A 결과를 반환한다."""
    rows = session.execute(
        select(
            m.Utterance.id,
            m.Utterance.meeting_id,
            m.Utterance.start_ms,
            m.Utterance.text,
            m.Utterance.speaker_label,
            m.Meeting.title,
            m.User.name,
        )
        .join(m.Meeting, m.Meeting.id == m.Utterance.meeting_id)
        .outerjoin(m.User, m.User.id == m.Utterance.speaker_id)
        .where(m.Meeting.project_id == project_id)
        .order_by(m.Utterance.id.desc())
        .limit(800)
    ).all()

    corpus: list[dict[str, Any]] = []
    for uid, mid, start_ms, text, spk_label, m_title, user_name in rows:
        cleaned = (text or "").strip()
        if not cleaned:
            continue
        corpus.append(
            {
                "utterance_id": int(uid),
                "meeting_id": int(mid),
                "meeting_title": m_title or f"회의 #{mid}",
                "speaker": user_name or spk_label or "참여자",
                "start_sec": round((start_ms or 0) / 1000.0, 1),
                "text": cleaned,
            }
        )

    return _hub_client().semantic_qa(
        question=question,
        corpus=corpus,
        top_k=top_k,
        min_score=0.2,
        use_llm=use_llm,
    )


def get_pre_meeting_brief(
    session: Session,
    *,
    project_id: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """최근 회의 미해결 쟁점·다음 안건 + 기한 경과/임박 칸반 업무를 30초 브리핑으로 요약."""
    ref = now or datetime.now(UTC)
    project = session.get(m.Project, project_id)
    project_name = project.title if project else f"프로젝트 #{project_id}"

    # 1) 최근 회의 5건의 다음 안건 및 미해결 쟁점 이벤트
    recent_meetings = session.scalars(
        select(m.Meeting)
        .where(m.Meeting.project_id == project_id)
        .order_by(m.Meeting.created_at.desc(), m.Meeting.id.desc())
        .limit(5)
    ).all()
    meeting_ids = [mt.id for mt in recent_meetings]

    next_agenda: list[dict[str, Any]] = []
    for mt in recent_meetings:
        for item in mt.next_agenda or []:
            txt = str(item).strip()
            if txt:
                next_agenda.append({"meeting_id": mt.id, "text": txt})

    unresolved_issues: list[dict[str, Any]] = []
    if meeting_ids:
        open_event_types = (
            str(MeetingEventType.UNANSWERED_QUESTION),
            str(MeetingEventType.DECISION_CONFLICT),
            str(MeetingEventType.INCOMPLETE_TASK),
        )
        events = session.scalars(
            select(m.MeetingEvent)
            .where(
                m.MeetingEvent.meeting_id.in_(meeting_ids),
                m.MeetingEvent.event_type.in_(open_event_types),
            )
            .order_by(m.MeetingEvent.id.desc())
            .limit(10)
        ).all()
        for ev in events:
            detail = ev.detail if isinstance(ev.detail, dict) else {}
            raw_txt = detail.get("description") or detail.get("summary") or detail.get("text") or ""
            txt = str(raw_txt).strip()
            if txt:
                unresolved_issues.append({"meeting_id": ev.meeting_id, "text": txt})

    # 2) 미완료 업무 중 기한 경과 및 48시간 내 마감 예정
    open_tasks = session.scalars(
        live.live_tasks()
        .where(
            m.Task.project_id == project_id,
            m.Task.status != str(TaskStatus.DONE),
            m.Task.deadline.is_not(None),
        )
        .order_by(m.Task.deadline.asc())
        .limit(50)
    ).all()

    soon_cutoff = ref + timedelta(hours=48)
    overdue_tasks: list[dict[str, Any]] = []
    upcoming_tasks: list[dict[str, Any]] = []
    for t in open_tasks:
        dl = t.deadline
        if dl is None:
            continue
        if dl.tzinfo is None:
            dl = dl.replace(tzinfo=UTC)
        entry = {
            "id": t.id,
            "title": t.title,
            "status": t.status,
            "deadline": dl.isoformat(),
        }
        if dl < ref:
            overdue_tasks.append(entry)
        elif dl <= soon_cutoff:
            upcoming_tasks.append(entry)

    return _hub_client().pre_meeting_brief(
        project_name=project_name,
        unresolved_issues=unresolved_issues,
        next_agenda=next_agenda,
        overdue_tasks=overdue_tasks,
        upcoming_tasks=upcoming_tasks,
        use_llm=False,
    )


def draft_chat_to_task(
    session: Session,
    *,
    project_id: int,
    message_text: str,
) -> dict[str, Any]:
    """채팅 본문에서 업무 제목·기한·담당자 힌트를 추출하고 기존 칸반 업무와 중복 여부를 검사."""
    tasks = session.scalars(
        live.live_tasks()
        .where(
            m.Task.project_id == project_id,
            m.Task.status != str(TaskStatus.DONE),
        )
        .order_by(m.Task.id.desc())
        .limit(120)
    ).all()
    existing_tasks = [
        {
            "id": t.id,
            "title": t.title,
            "description": "",
            "status": t.status,
        }
        for t in tasks
    ]

    member_rows = session.execute(
        select(m.User.id, m.User.name)
        .join(m.Member, m.Member.user_id == m.User.id)
        .where(m.Member.project_id == project_id)
    ).all()
    member_names = [name for _, name in member_rows if name]
    name_to_id = {name: int(uid) for uid, name in member_rows if name}

    result = _hub_client().draft_task_from_chat(
        message_text,
        existing_tasks=existing_tasks,
        member_names=member_names,
    )
    hint = result.get("suggested_assignee_hint")
    result["suggested_assignee_id"] = name_to_id.get(hint) if isinstance(hint, str) else None
    return result
