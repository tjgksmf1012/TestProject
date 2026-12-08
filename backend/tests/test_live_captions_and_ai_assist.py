"""실시간 자막·번역 WebSocket 및 실용 AI 어시스트 3종 통합 회귀 테스트."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from starlette.websockets import WebSocketDisconnect

from teamflow.auth import passwords
from teamflow.config import Settings, get_settings
from teamflow.db import models as m
from teamflow.db import session as db_session
from teamflow.db.vocab import MeetingEventType
from teamflow_ai.streaming_asr import TARGET_SAMPLE_RATE

from .conftest import login_as

NOW = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fake_ai(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEAMFLOW_AI_FAKE", "1")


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
        database_url="sqlite://",
        audio_storage_root=tmp_path / "audio",
        asr_backend="fake",
        llm_backend="fake",
        live_captions_enabled=True,
        live_translation_engine="fake",
    )
    try:
        with TestClient(app) as tc:
            yield tc
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def workspace(engine) -> dict[str, int]:
    with db_session.session_scope() as s:
        u1 = m.User(
            name="김민수",
            email="minsu-cap@example.com",
            password_hash=passwords.hash_password("pw12345678"),
        )
        u2 = m.User(
            name="이하늘",
            email="haneul-cap@example.com",
            password_hash=passwords.hash_password("pw12345678"),
        )
        outsider = m.User(
            name="외부인",
            email="outsider-cap@example.com",
            password_hash=passwords.hash_password("pw12345678"),
        )
        s.add_all([u1, u2, outsider])
        s.flush()

        proj = m.Project(title="TeamFlow Core")
        s.add(proj)
        s.flush()

        s.add_all(
            [
                m.Member(project_id=proj.id, user_id=u1.id, project_role="owner"),
                m.Member(project_id=proj.id, user_id=u2.id, project_role="member"),
            ]
        )

        mt = m.Meeting(
            project_id=proj.id,
            title="아키텍처 1차 회의",
            started_by=u1.id,
            status=m.MeetingStatus.CONFIRMED.value,
            next_agenda=["실시간 자막 지연시간 검증", "번역 용어집 정리"],
        )
        mt_live = m.Meeting(
            project_id=proj.id,
            title="실시간 진행 회의",
            started_by=u1.id,
            status=m.MeetingStatus.PENDING.value,
            capture_mode="multitrack",
        )
        s.add_all([mt, mt_live])
        s.flush()

        u_row1 = m.Utterance(
            meeting_id=mt.id,
            speaker_id=u1.id,
            start_ms=0,
            end_ms=4000,
            text="인증 방식은 보안과 확장성 때문에 JWT 대신 HTTPOnly 세션 쿠키로 결정했습니다.",
        )
        u_row2 = m.Utterance(
            meeting_id=mt.id,
            speaker_id=u2.id,
            start_ms=4200,
            end_ms=8000,
            text="실시간 자막은 로컬 RTX 4090에서 faster-whisper로 돌리기로 했습니다.",
        )
        s.add_all([u_row1, u_row2])
        s.flush()

        s.add(
            m.MeetingEvent(
                meeting_id=mt.id,
                event_type=str(MeetingEventType.UNANSWERED_QUESTION),
                severity="warn",
                start_ms=4200,
                end_ms=8000,
                evidence_utterance_ids=[u_row2.id],
                detail={"description": "번역 기본 언어 목록 최종 합의 필요"},
            )
        )
        s.add(
            m.Task(
                project_id=proj.id,
                title="로그인 API 리팩토링",
                status="in_progress",
                deadline=datetime.now(UTC) - timedelta(days=2),
            )
        )
        s.flush()
        return {
            "project_id": proj.id,
            "meeting_id": mt.id,
            "live_meeting_id": mt_live.id,
            "u1": u1.id,
            "u2": u2.id,
            "outsider": outsider.id,
            "utt1": u_row1.id,
        }


def _pcm_tone(seconds: float = 0.5) -> bytes:
    t = np.linspace(0.0, seconds, int(TARGET_SAMPLE_RATE * seconds), endpoint=False)
    return (0.3 * np.sin(2.0 * np.pi * 440.0 * t) * 32767.0).astype(np.int16).tobytes()


def _pcm_silence(seconds: float = 0.8) -> bytes:
    return np.zeros(int(TARGET_SAMPLE_RATE * seconds), dtype=np.int16).tobytes()


def test_live_captions_ws_rejects_unauth_and_outsider_and_fans_out_translations(
    client: TestClient, workspace: dict[str, int]
) -> None:
    mid_done = workspace["meeting_id"]
    mid = workspace["live_meeting_id"]

    # 1) 비로그인 차단
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(f"/api/meetings/{mid}/captions"),
    ):
        pass

    # 2) 외부인 차단
    login_as(client, workspace["outsider"])
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(f"/api/meetings/{mid}/captions"),
    ):
        pass

    # 3) 이미 확정된 회의(non-pending) 차단
    login_as(client, workspace["u1"])
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(f"/api/meetings/{mid_done}/captions"),
    ):
        pass

    # 4) 녹음 동의 미제출·명시 거부 차단 (QA-P0-01)
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(f"/api/meetings/{mid}/captions"),
    ):
        pass
    assert (
        client.post(
            f"/api/meetings/{mid}/consent",
            json={"consent_type": "recording", "consented": False},
        ).status_code
        == 200
    )
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(f"/api/meetings/{mid}/captions"),
    ):
        pass

    # 5) 전원 녹음 동의 후 접속 → 자막 partial/final + 구독된 번역 언어(en) 온디맨드 번역
    assert (
        client.post(
            f"/api/meetings/{mid}/consent",
            json={"consent_type": "recording", "consented": True},
        ).status_code
        == 200
    )
    login_as(client, workspace["u2"])
    assert (
        client.post(
            f"/api/meetings/{mid}/consent",
            json={"consent_type": "recording", "consented": True},
        ).status_code
        == 200
    )

    login_as(client, workspace["u1"])
    with client.websocket_connect(
        f"/api/meetings/{mid}/captions?source_lang=ko&target_lang=en"
    ) as ws:
        ack = ws.receive_json()
        assert ack["type"] == "caption.config.ack"
        assert ack["target_lang"] == "en"

        ws.send_bytes(_pcm_tone(0.5))
        ev1 = ws.receive_json()
        assert ev1["type"] == "caption.partial"
        assert ev1["speaker_name"] == "김민수"

        ws.send_bytes(_pcm_silence(0.8))
        ev2 = ws.receive_json()
        assert ev2["type"] == "caption.final"
        assert ev2["speaker_id"] == workspace["u1"]
        assert "en" in ev2["translations"]


def test_ai_assist_endpoints_auth_and_results(
    client: TestClient, workspace: dict[str, int]
) -> None:
    pid = workspace["project_id"]

    # 외부인 차단 (403)
    login_as(client, workspace["outsider"])
    assert client.get(f"/api/projects/{pid}/pre-meeting-brief").status_code == 403
    assert (
        client.post(f"/api/projects/{pid}/search/qa", json={"question": "인증 방식"}).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/projects/{pid}/chat-to-task/draft",
            json={"message_text": "로그인 API 리팩토링"},
        ).status_code
        == 403
    )

    # 구성원 정상 조회
    login_as(client, workspace["u1"])

    # 1. 크로스-미팅 근거 Q&A
    qa = client.post(
        f"/api/projects/{pid}/search/qa",
        json={"question": "인증 방식을 무엇으로 결정했나요?"},
    )
    assert qa.status_code == 200
    qa_body = qa.json()
    assert qa_body["grounded"] is True
    assert any(c["utterance_id"] == workspace["utt1"] for c in qa_body["citations"])

    # 2. 회의 전 30초 브리핑
    brief = client.get(f"/api/projects/{pid}/pre-meeting-brief")
    assert brief.status_code == 200
    b = brief.json()
    assert b["counts"]["overdue_tasks"] >= 1
    assert b["counts"]["unresolved_issues"] >= 1
    assert b["counts"]["next_agenda"] >= 1

    # 3. 채팅→업무 초안 + 기존 칸반 중복 경고
    draft = client.post(
        f"/api/projects/{pid}/chat-to-task/draft",
        json={"message_text": "@김민수 내일까지 로그인 API 리팩토링 부탁드려요"},
    )
    assert draft.status_code == 200
    d = draft.json()
    assert d["suggested_assignee_id"] == workspace["u1"]
    assert d["suggested_due_date"] is not None
    assert d["has_duplicate_warning"] is True


def test_live_captions_multiclient_fanout_and_consent_withdrawal_eviction(
    client: TestClient, workspace: dict[str, int]
) -> None:
    """QA-P0-02/03/04 회귀: 다자간 언어별 팬아웃 및 동의 철회 시 활성 자막 WS 즉시 퇴출."""
    from teamflow.api.main import app as tf_app

    mid = workspace["live_meeting_id"]

    # u1, u2 전원 녹음 동의
    for uid in (workspace["u1"], workspace["u2"]):
        login_as(client, uid)
        assert (
            client.post(
                f"/api/meetings/{mid}/consent",
                json={"consent_type": "recording", "consented": True},
            ).status_code
            == 200
        )

    # 별도 클라이언트로 u2 가 일본어(ja) 번역 구독으로 접속, u1 이 한국어 발화 송출
    with TestClient(tf_app) as c2:
        login_as(c2, workspace["u2"])
        login_as(client, workspace["u1"])
        with (
            client.websocket_connect(
                f"/api/meetings/{mid}/captions?source_lang=ko&target_lang=en"
            ) as ws1,
            c2.websocket_connect(
                f"/api/meetings/{mid}/captions?source_lang=ko&target_lang=ja"
            ) as ws2,
        ):
            assert ws1.receive_json()["type"] == "caption.config.ack"
            assert ws2.receive_json()["type"] == "caption.config.ack"

            ws1.send_bytes(_pcm_tone(0.5))
            p1 = ws1.receive_json()
            p2 = ws2.receive_json()
            assert p1["type"] == "caption.partial"
            assert p2["type"] == "caption.partial"
            assert p2["speaker_id"] == workspace["u1"]

            ws1.send_bytes(_pcm_silence(0.8))
            f1 = ws1.receive_json()
            f2 = ws2.receive_json()
            assert f1["type"] == "caption.final"
            assert "en" in f1["translations"]
            assert f2["type"] == "caption.final"
            assert "ja" in f2["translations"]

            # u2 가 녹음 동의를 철회하면 룸 전체 활성 자막 소켓이 즉시 퇴출되어야 한다
            revoke = c2.post(
                f"/api/meetings/{mid}/consent",
                json={"consent_type": "recording", "consented": False},
            )
            assert revoke.status_code == 200
            with pytest.raises(WebSocketDisconnect):
                ws1.receive_json()


def test_pre_meeting_brief_reads_real_meeting_event_content_key(
    client: TestClient, workspace: dict[str, int]
) -> None:
    """QA-P0-08 회귀: 실제 파이프라인이 기록하는 detail['content'] 와 next_agenda 를 반영."""
    pid = workspace["project_id"]
    mid = workspace["meeting_id"]
    with db_session.session_scope() as s:
        s.add(
            m.MeetingEvent(
                meeting_id=mid,
                event_type=str(MeetingEventType.UNANSWERED_QUESTION),
                severity="warn",
                start_ms=9000,
                end_ms=11000,
                evidence_utterance_ids=[workspace["utt1"]],
                detail={"content": "실제 파이프라인 미응답 질문 본문 확인"},
            )
        )

    login_as(client, workspace["u1"])
    res = client.get(f"/api/projects/{pid}/pre-meeting-brief")
    assert res.status_code == 200
    body = res.json()
    combined = " ".join(
        f"{b.get('label', '')} {b.get('detail', '')}" if isinstance(b, dict) else str(b)
        for b in body["bullets"]
    )
    assert "실제 파이프라인 미응답 질문 본문 확인" in combined
    assert body["counts"]["unresolved_issues"] >= 2
    assert body["counts"]["next_agenda"] >= 2


def test_meeting_semantic_inefficiencies_authz_and_contract(
    client: TestClient, workspace: dict[str, int]
) -> None:
    """FE-003 회귀: 시맨틱 회의 비효율 진단 엔드포인트의 권한 검증 및 응답 스키마."""
    mid = workspace["meeting_id"]

    # 비로그인 401
    assert client.get(f"/api/meetings/{mid}/inefficiencies/semantic").status_code == 401

    # 외부인 403
    login_as(client, workspace["outsider"])
    assert client.get(f"/api/meetings/{mid}/inefficiencies/semantic").status_code == 403

    # 구성원 200 + 계약 필드 검증
    login_as(client, workspace["u1"])
    res = client.get(f"/api/meetings/{mid}/inefficiencies/semantic")
    assert res.status_code == 200
    body = res.json()
    assert isinstance(body["signals"], list)
    assert body["signal_count"] == len(body["signals"])
    assert "engine" in body
