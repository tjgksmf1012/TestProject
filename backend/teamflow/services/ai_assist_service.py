"""실사용 TeamFlow 용 실용 AI 어시스트 서비스 (불변식 100% 준수).

제공 기능:
  1. 크로스-미팅 시맨틱 검색 & 근거 Q&A (`ask_project_meetings`)
  2. 회의 전 30초 브리핑 (`get_pre_meeting_brief`)
  3. 채팅→업무 초안 자동 채우기 & 기존 칸반 중복 경고 (`draft_chat_to_task`)
  4. 회의 시맨틱 비효율 진단 (`analyze_meeting_inefficiencies`)
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from teamflow import clock
from teamflow.config import get_settings
from teamflow.db import live
from teamflow.db import models as m
from teamflow.db.vocab import MeetingEventType, TaskStatus
from teamflow.meeting.resolve import TeamMemberName, resolve_assignee

_PACKAGES_DIR = str(Path(__file__).resolve().parents[3] / "packages")
if _PACKAGES_DIR not in sys.path:
    sys.path.insert(0, _PACKAGES_DIR)

from teamflow_ai.client import LocalAiHubClient  # noqa: E402

_PROCESSED_MEETING_STATUSES = (
    m.MeetingStatus.NEEDS_REVIEW.value,
    m.MeetingStatus.CONFIRMED.value,
)


def _hub_client() -> LocalAiHubClient:
    settings = get_settings()
    return LocalAiHubClient(
        base_url=settings.ai_hub_url,
        timeout=settings.ai_hub_timeout_sec,
    )


def _extract_event_text(ev: m.MeetingEvent) -> str:
    """MeetingEvent.detail 에서 실제 파이프라인이 저장한 텍스트 키를 추출한다."""
    detail = ev.detail if isinstance(ev.detail, dict) else {}
    for key in ("content", "superseded_content", "why", "description", "summary", "text"):
        val = detail.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def collect_project_corpus(
    session: Session, *, project_id: int, limit: int = 800
) -> list[dict[str, Any]]:
    """DB 세션을 짧게 열어 프로젝트 회의 발화 코퍼스만 스냅샷으로 수집한다."""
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
        .limit(limit)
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
    return corpus


def run_semantic_qa(
    *,
    question: str,
    corpus: list[dict[str, Any]],
    top_k: int = 5,
    use_llm: bool = True,
) -> dict[str, Any]:
    """DB 세션 없이 AI 허브에서 시맨틱 Q&A 를 실행한다(장기 DB 트랜잭션 점유 방지)."""
    return _hub_client().semantic_qa(
        question=question,
        corpus=corpus,
        top_k=top_k,
        min_score=None,
        use_llm=use_llm,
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
    corpus = collect_project_corpus(session, project_id=project_id)
    return run_semantic_qa(question=question, corpus=corpus, top_k=top_k, use_llm=use_llm)


def get_pre_meeting_brief(
    session: Session,
    *,
    project_id: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """최근 완료/검토 회의 미해결 쟁점·다음 안건 + 팀 달력(KST) 기준 기한 경과/임박 업무 요약."""
    ref = now or datetime.now(UTC)
    today_local = clock.local_date(ref)
    soon_date = today_local + timedelta(days=2)

    project = session.get(m.Project, project_id)
    project_name = project.title if project else f"프로젝트 #{project_id}"

    # 1) 완료/검토 상태의 최근 회의 5건만 대상 (예약 pending 회의가 limit 을 잠식하지 않도록)
    recent_meetings = session.scalars(
        select(m.Meeting)
        .where(
            m.Meeting.project_id == project_id,
            m.Meeting.status.in_(_PROCESSED_MEETING_STATUSES),
        )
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
            txt = _extract_event_text(ev)
            if txt:
                unresolved_issues.append({"meeting_id": ev.meeting_id, "text": txt})

    # 2) 미완료 업무 중 팀 로컬 날짜(KST) 기준 기한 경과 및 48시간 내 마감 예정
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

    overdue_tasks: list[dict[str, Any]] = []
    upcoming_tasks: list[dict[str, Any]] = []
    for t in open_tasks:
        dl = t.deadline
        if dl is None:
            continue
        dl_utc = clock.as_utc(dl)
        dl_local = clock.local_date(dl_utc)
        entry = {
            "id": t.id,
            "title": t.title,
            "status": t.status,
            "deadline": dl_utc.isoformat(),
        }
        if dl_local < today_local:
            overdue_tasks.append(entry)
        elif dl_local <= soon_date:
            upcoming_tasks.append(entry)

    return _hub_client().pre_meeting_brief(
        project_name=project_name,
        unresolved_issues=unresolved_issues,
        next_agenda=next_agenda,
        overdue_tasks=overdue_tasks,
        upcoming_tasks=upcoming_tasks,
        use_llm=False,
    )


def collect_chat_draft_context(
    session: Session, *, project_id: int
) -> tuple[list[dict[str, Any]], list[TeamMemberName]]:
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
        {"id": t.id, "title": t.title, "description": "", "status": t.status}
        for t in tasks
    ]

    member_rows = session.execute(
        select(m.User.id, m.User.name)
        .join(m.Member, m.Member.user_id == m.User.id)
        .where(m.Member.project_id == project_id)
    ).all()
    members = [TeamMemberName(user_id=int(uid), name=name) for uid, name in member_rows if name]
    return existing_tasks, members


def run_chat_to_task_draft(
    *,
    message_text: str,
    existing_tasks: list[dict[str, Any]],
    members: list[TeamMemberName],
) -> dict[str, Any]:
    member_names = [mb.name for mb in members]
    result = _hub_client().draft_task_from_chat(
        message_text,
        existing_tasks=existing_tasks,
        member_names=member_names,
    )
    # 팀 KST 오늘 날짜 기준 재파싱(허브 서버 호스트 타임존 편차 보정)
    from teamflow_ai.intelligence import parse_korean_due_date

    due_local = parse_korean_due_date(message_text, today=clock.today())
    if due_local is not None:
        result["suggested_due_date"] = due_local

    # 동명이인 모호함 방어 및 성/이름 퍼지 매칭은 공용 resolve_assignee 로 단일화
    hint = result.get("suggested_assignee_hint")
    match = resolve_assignee(hint if isinstance(hint, str) else None, members)
    result["suggested_assignee_id"] = match.user_id
    if match.matched_name:
        result["suggested_assignee_hint"] = match.matched_name
    return result


def draft_chat_to_task(
    session: Session,
    *,
    project_id: int,
    message_text: str,
) -> dict[str, Any]:
    """채팅 본문에서 업무 제목·기한·담당자 힌트를 추출하고 기존 칸반 업무와 중복 여부를 검사."""
    existing_tasks, members = collect_chat_draft_context(session, project_id=project_id)
    return run_chat_to_task_draft(
        message_text=message_text,
        existing_tasks=existing_tasks,
        members=members,
    )


def collect_meeting_utterances_for_ai(
    session: Session, *, meeting_id: int, limit: int = 300
) -> list[dict[str, Any]]:
    rows = session.execute(
        select(
            m.Utterance.id,
            m.Utterance.start_ms,
            m.Utterance.end_ms,
            m.Utterance.text,
            m.Utterance.speaker_label,
            m.User.name,
        )
        .outerjoin(m.User, m.User.id == m.Utterance.speaker_id)
        .where(m.Utterance.meeting_id == meeting_id)
        .order_by(m.Utterance.start_ms.asc(), m.Utterance.id.asc())
        .limit(limit)
    ).all()
    return [
        {
            "id": int(uid),
            "speaker": user_name or spk_label or "참여자",
            "text": (text or "").strip(),
            "start_sec": round((start_ms or 0) / 1000.0, 2),
            "end_sec": round((end_ms or 0) / 1000.0, 2),
        }
        for uid, start_ms, end_ms, text, spk_label, user_name in rows
        if (text or "").strip()
    ]


def run_meeting_semantic_inefficiencies(
    *, utterances: list[dict[str, Any]], use_semantic: bool = True
) -> dict[str, Any]:
    if not utterances:
        return {"engine": "empty", "latency_ms": 0, "signal_count": 0, "signals": []}
    return _hub_client().analyze_inefficiencies(utterances, use_semantic=use_semantic)
