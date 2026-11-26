"""회의 핵심 구간 선별 (`AI-REVIEW-009`) 테스트."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from teamflow.config import Settings, get_settings
from teamflow.db import models as m
from teamflow.db import session as db_session
from teamflow.db.session import session_scope
from teamflow.meeting.highlights import (
    MAX_HIGHLIGHTS,
    CandidateBrief,
    DecisionBrief,
    UtteranceBrief,
    select_highlights,
)


@pytest.fixture
def engine():
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    m.Base.metadata.create_all(eng)
    db_session.configure(eng)
    yield eng
    m.Base.metadata.drop_all(eng)
    eng.dispose()


@pytest.fixture
def client(engine, tmp_path: Path) -> Iterator[TestClient]:
    from teamflow.api.main import app

    app.dependency_overrides[get_settings] = lambda: Settings(
        environment="test",
        github_webhook_secret="test-secret",
        database_url="sqlite://",
        audio_storage_root=tmp_path / "audio",
    )
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def team(engine) -> dict:
    now = datetime(2026, 9, 1, 10, 0, tzinfo=UTC)
    with session_scope() as session:
        user = m.User(name="김민수", email="minsu@example.com")
        session.add(user)
        session.flush()
        project = m.Project(title="TeamFlow", started_at=now)
        session.add(project)
        session.flush()
        session.add(m.Member(project_id=project.id, user_id=user.id, role_shares={}))
        meeting = m.Meeting(project_id=project.id, started_at=now, started_by=user.id)
        session.add(meeting)
        session.flush()
        return {"project_id": project.id, "meeting_id": meeting.id, "members": [user.id]}


def _login(client: TestClient, user_id: int) -> None:
    from teamflow.services import auth_service

    with session_scope() as session:
        token, _ = auth_service.issue_session(session, user_id=user_id)
    client.cookies.set(auth_service.COOKIE_NAME, token)


def test_select_highlights_picks_decisions_tasks_and_consensus_in_time_order():
    utterances = [
        UtteranceBrief(
            id=1, start_ms=10_000, end_ms=18_000,
            text="세션 쿠키로 가는 게 어때요?", label="proposal",
        ),
        UtteranceBrief(
            id=2, start_ms=20_000, end_ms=26_000,
            text="동의합니다. 보안상 쿠키가 낫습니다.", label="agreement",
        ),
        UtteranceBrief(
            id=3, start_ms=120_000, end_ms=135_000,
            text="로그인 API 구현을 맡겠습니다.", label="commitment",
        ),
        UtteranceBrief(
            id=4, start_ms=240_000, end_ms=250_000,
            text="그럼 세션 쿠키로 확정하죠.", label="decision",
        ),
    ]
    decisions = [DecisionBrief(id=10, content="세션 쿠키 방식 확정", evidence=[4])]
    candidates = [CandidateBrief(id=20, title="로그인 API 구현", evidence=[3])]

    items = select_highlights(utterances, decisions, candidates)
    assert [h.kind for h in items] == ["consensus", "task", "decision"]
    assert [h.start_ms for h in items] == [10_000, 120_000, 240_000]
    assert items[0].evidence == [1, 2]
    assert items[1].evidence == [3]
    assert items[2].evidence == [4]


def test_select_highlights_deduplicates_overlapping_evidence_and_caps_limit():
    utterances = [
        UtteranceBrief(
            id=i, start_ms=i * 10_000, end_ms=i * 10_000 + 5_000,
            text=f"발언 {i}", label="decision",
        )
        for i in range(1, 12)
    ]
    decisions = [
        DecisionBrief(id=i, content=f"결정 {i}", evidence=[i]) for i in range(1, 9)
    ]
    # 발화 1을 공유하는 후보는 결정과 중복되므로 빠진다.
    candidates = [CandidateBrief(id=99, title="중복 업무", evidence=[1])]

    items = select_highlights(utterances, decisions, candidates)
    assert len(items) == MAX_HIGHLIGHTS
    assert all(h.summary != "중복 업무" for h in items)
    assert [h.start_ms for h in items] == sorted(h.start_ms for h in items)


def test_select_highlights_drops_items_without_valid_evidence():
    utterances = [UtteranceBrief(id=1, start_ms=1_000, end_ms=2_000, text="안건", label="other")]
    items = select_highlights(
        utterances,
        decisions=[DecisionBrief(id=1, content="근거 없음", evidence=[999])],
        candidates=[CandidateBrief(id=1, title="빈 근거", evidence=[])],
    )
    assert items == []


def test_meeting_detail_api_exposes_highlights_without_speaker_names(
    client: TestClient, team: dict
):
    meeting_id = team["meeting_id"]
    project_id = team["project_id"]
    speaker_id = team["members"][0]

    with session_scope() as session:
        user = session.get(m.User, speaker_id)
        assert user is not None
        speaker_name = user.name
        u1 = m.Utterance(
            meeting_id=meeting_id,
            speaker_id=speaker_id,
            speaker_source="track",
            start_ms=15_000,
            end_ms=22_000,
            text="API 스펙을 문서로 고정할까요?",
            utterance_type="proposal",
        )
        u2 = m.Utterance(
            meeting_id=meeting_id,
            speaker_id=speaker_id,
            speaker_source="track",
            start_ms=25_000,
            end_ms=31_000,
            text="동의합니다. OpenAPI로 정리해 두죠.",
            utterance_type="agreement",
        )
        u3 = m.Utterance(
            meeting_id=meeting_id,
            speaker_id=speaker_id,
            speaker_source="track",
            start_ms=90_000,
            end_ms=98_000,
            text="OpenAPI 문서화를 확정하겠습니다.",
            utterance_type="decision",
        )
        session.add_all([u1, u2, u3])
        session.flush()
        session.add(
            m.Decision(
                project_id=project_id,
                meeting_id=meeting_id,
                content="OpenAPI 스펙 문서화 확정",
                evidence_utterance_ids=[u3.id],
                created_at=datetime.now(UTC),
            )
        )
        session.flush()

    _login(client, speaker_id)
    res = client.get(f"/api/meetings/{meeting_id}")
    assert res.status_code == 200, res.text
    body = res.json()
    assert len(body["highlights"]) == 2
    assert [h["kind"] for h in body["highlights"]] == ["consensus", "decision"]
    # 불변식: 핵심 구간 응답에는 화자 이름이나 화자 ID 키가 없어야 합니다.
    for hl in body["highlights"]:
        assert "speaker" not in hl
        assert "speaker_id" not in hl
        assert speaker_name not in hl["summary"]
