"""심층 감사(Wave A)에서 수정한 백엔드 P0/P1 회귀 방지 테스트."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

from teamflow.audio.chunk_store import ChunkStore
from teamflow.auth import passwords
from teamflow.config import Settings, get_settings
from teamflow.db import models as m
from teamflow.db import session as db_session
from teamflow.db import vocab
from teamflow.jobs import retention
from teamflow.meeting.approval import ApprovalRequest, StoredCandidate, apply_batch
from teamflow.meeting.resolve import TeamMemberName, resolve_assignee, resolve_deadline
from teamflow.pipeline import runtime as pipeline_runtime
from teamflow.services import (
    auth_service,
    channel_service,
    meeting_contribution_service,
    message_service,
    notification_service,
    recording_service,
)
from teamflow.tasks import meeting_tasks


def login_as(client: TestClient, user_id: int) -> str:
    with db_session.session_scope() as session:
        token, _ = auth_service.issue_session(session, user_id=user_id)
    client.cookies.set(auth_service.COOKIE_NAME, token)
    return token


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
        chat_attachment_root=tmp_path / "chat_attachments",
        chat_attachment_retention_days=30,
    )
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def project_env(engine) -> dict:
    now = datetime(2026, 9, 1, 10, 0, tzinfo=UTC)
    with db_session.session_scope() as session:
        alice = m.User(name="김민수", email="alice@example.com")
        bob = m.User(name="이민수", email="bob@example.com")
        carol = m.User(name="박지원", email="carol@example.com")
        session.add_all([alice, bob, carol])
        session.flush()

        p1 = m.Project(title="프로젝트 A", invite_code="AAAA1111", started_at=now)
        p2 = m.Project(title="프로젝트 B", invite_code="BBBB2222", started_at=now)
        session.add_all([p1, p2])
        session.flush()

        session.add_all(
            [
                m.Member(project_id=p1.id, user_id=alice.id, project_role=vocab.ProjectRole.OWNER),
                m.Member(project_id=p1.id, user_id=bob.id, project_role=vocab.ProjectRole.MEMBER),
                m.Member(project_id=p1.id, user_id=carol.id, project_role=vocab.ProjectRole.MEMBER),
                m.Member(project_id=p2.id, user_id=alice.id, project_role=vocab.ProjectRole.OWNER),
            ]
        )
        session.flush()
        text_ch = channel_service.create_channel(
            session, p1.id, kind=vocab.ChannelKind.TEXT, name="일반", created_by=alice.id
        )
        voice_ch = channel_service.create_channel(
            session, p1.id, kind=vocab.ChannelKind.VOICE, name="주간회의실", created_by=alice.id
        )
        session.flush()
        return {
            "p1": p1.id,
            "p2": p2.id,
            "alice": alice.id,
            "bob": bob.id,
            "carol": carol.id,
            "text_ch": text_ch.id,
            "voice_ch": voice_ch.id,
        }


def test_scheduled_meeting_join_sets_started_at_and_sync_processing_works(
    client: TestClient,
    project_env: dict,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """달력 예약 회의(started_at=None)에 트랙이 합류하면 started_at 이 채워지고 처리된다."""
    login_as(client, project_env["alice"])
    when = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    sched = client.post(
        f"/api/projects/{project_env['p1']}/scheduled-meetings",
        json={"title": "예약 점검 회의", "at": when, "channel_id": project_env["voice_ch"]},
    )
    assert sched.status_code == 201, sched.text
    meeting_id = sched.json()["meeting_id"]

    for uid in (project_env["alice"], project_env["bob"], project_env["carol"]):
        with db_session.session_scope() as session:
            session.add(
                m.RecordingConsent(
                    meeting_id=meeting_id,
                    user_id=uid,
                    consent_type=vocab.ConsentType.RECORDING,
                    consented=True,
                )
            )

    with db_session.session_scope() as session:
        meeting = session.get(m.Meeting, meeting_id)
        assert meeting is not None and meeting.started_at is None
        track = recording_service.join_track(
            session,
            meeting_id=meeting_id,
            user_id=project_env["alice"],
            started_at=datetime.now(UTC),
        )
        assert track.id > 0
        session.refresh(meeting)
        assert meeting.started_at is not None

    # process_meeting_sync 가 started_at=None 이어도 안전하게 meeting_date 를 계산하는지 확인
    with db_session.session_scope() as session:
        mt = session.get(m.Meeting, meeting_id)
        assert mt is not None
        mt.started_at = None
        session.flush()

    class _EmptyLoader:
        def load(self, mid: int) -> list:
            return []

    monkeypatch.setattr(
        pipeline_runtime,
        "build_audio_loader",
        lambda _settings, _mode: _EmptyLoader(),
    )
    res = meeting_tasks.process_meeting_sync(meeting_id)
    assert res["meeting_id"] == meeting_id


def test_revoke_user_data_removes_untracked_chunk_directory(project_env: dict, tmp_path: Path):
    """완료 전(AudioAsset 미등록) 청크 폴더도 개인정보 삭제 요청 시 디스크에서 완전히 지운다."""
    audio_root = tmp_path / "audio"
    with db_session.session_scope() as session:
        meeting = m.Meeting(
            project_id=project_env["p1"],
            title="중단 회의",
            status=m.MeetingStatus.PENDING,
            started_at=datetime.now(UTC),
            started_by=project_env["alice"],
        )
        session.add(meeting)
        session.flush()
        track = m.MeetingTrack(
            meeting_id=meeting.id,
            user_id=project_env["alice"],
            status="recording",
            started_at=datetime.now(UTC),
        )
        session.add(track)
        session.flush()
        chunk_dir = audio_root / f"meetings/{meeting.id}/tracks/{track.id}"
        chunk_dir.mkdir(parents=True, exist_ok=True)
        chunk_file = chunk_dir / "chunk-000000.webm"
        chunk_file.write_bytes(b"RIFF1234567890")
        assert chunk_file.exists()

        report = retention.revoke_user_data(
            session,
            project_id=project_env["p1"],
            user_id=project_env["alice"],
            storage_root=audio_root,
        )
        assert track.id in report.deleted_untracked_tracks
        assert report.freed_bytes >= 14
        assert not chunk_dir.exists()


def test_apply_batch_deduplicates_candidate_id_and_ambiguous_name_returns_none():
    """동일 candidate_id 중복 제출 시 업무를 두 번 만들지 않고, 동명이인 부분일치는 모호 처리."""
    cand = StoredCandidate(
        id=10,
        meeting_id=1,
        title="API 테스트 작성",
        assignee_id=1,
        deadline=datetime(2099, 12, 1, tzinfo=UTC).date(),
        evidence_utterance_ids=(1,),
        confidence=0.9,
    )
    now = datetime(2026, 9, 1, 10, 0, tzinfo=UTC)
    today = now.date()
    outcome = apply_batch(
        {10: cand},
        [
            ApprovalRequest(candidate_id=10, approve=True, reviewer_id=1),
            ApprovalRequest(candidate_id=10, approve=True, reviewer_id=1),
        ],
        project_id=1,
        project_member_ids=frozenset({1}),
        now=now,
        today=today,
    )
    assert len(outcome.approved) == 1
    assert outcome.ok

    conflict = apply_batch(
        {10: cand},
        [
            ApprovalRequest(candidate_id=10, approve=True, reviewer_id=1),
            ApprovalRequest(candidate_id=10, approve=False, reviewer_id=1),
        ],
        project_id=1,
        project_member_ids=frozenset({1}),
        now=now,
        today=today,
    )
    assert len(conflict.approved) == 1
    assert 10 in conflict.failures

    members = [TeamMemberName(1, "김민수"), TeamMemberName(2, "이민수")]
    assert resolve_assignee("민수", members).user_id is None
    assert resolve_assignee("김민수", members).user_id == 1
    # 윤년 + 1년(평년 2월 29일) 및 과도한 상대 날짜 오버플로 방어
    assert resolve_deadline("2월 29일까지", datetime(2024, 12, 1, tzinfo=UTC).date()).value is None
    assert resolve_deadline("9999999일 뒤", datetime(2026, 9, 1, tzinfo=UTC).date()).value is None


def test_utterance_speaker_patch_syncs_contribution_events(client: TestClient, project_env: dict):
    """화자 수동 변경·해제 시 ContributionEventRow 도 함께 동기화된다."""
    login_as(client, project_env["alice"])
    with db_session.session_scope() as session:
        mt = m.Meeting(
            project_id=project_env["p1"],
            title="화자 수정 테스트",
            status=m.MeetingStatus.NEEDS_REVIEW,
            started_at=datetime.now(UTC),
            started_by=project_env["alice"],
        )
        session.add(mt)
        session.flush()
        utt = m.Utterance(
            meeting_id=mt.id,
            speaker_id=project_env["alice"],
            start_ms=0,
            end_ms=3000,
            text="금요일까지 API 문서를 작성하겠습니다",
            speaker_source="track",
            speaker_confidence=1.0,
            utterance_type=vocab.UtteranceType.COMMITMENT,
        )
        session.add(utt)
        session.flush()
        meeting_contribution_service.record_utterance_events(session, mt)
        meeting_id, utt_id = mt.id, utt.id

    res = client.patch(
        f"/api/meetings/{meeting_id}/utterances/{utt_id}",
        json={"speaker_id": project_env["bob"]},
    )
    assert res.status_code == 200
    with db_session.session_scope() as session:
        rows = session.scalars(
            select(m.ContributionEventRow).where(
                m.ContributionEventRow.source_kind == "utterance",
                m.ContributionEventRow.source_id == utt_id,
            )
        ).all()
        assert len(rows) == 1
        assert rows[0].user_id == project_env["bob"]

    clear = client.patch(
        f"/api/meetings/{meeting_id}/utterances/{utt_id}",
        json={"speaker_id": None},
    )
    assert clear.status_code == 200
    with db_session.session_scope() as session:
        rows = session.scalars(
            select(m.ContributionEventRow).where(
                m.ContributionEventRow.source_kind == "utterance",
                m.ContributionEventRow.source_id == utt_id,
            )
        ).all()
        assert rows == []


def test_chat_missing_message_returns_404_and_archived_channel_returns_400(
    client: TestClient, project_env: dict
):
    """존재하지 않는 메시지 수정/삭제/반응은 500 이 아니라 404, 보관 채널은 400."""
    login_as(client, project_env["alice"])
    assert client.patch("/api/messages/999999", json={"body": "수정"}).status_code == 404
    assert client.delete("/api/messages/999999").status_code == 404
    assert client.put("/api/messages/999999/reaction", json={"mark": "ok"}).status_code == 404

    sent = client.post(
        f"/api/channels/{project_env['text_ch']}/messages",
        json={"body": "보관 전 메시지"},
    )
    assert sent.status_code == 201
    msg_id = sent.json()["id"]

    with db_session.session_scope() as session:
        ch = session.get(m.Channel, project_env["text_ch"])
        assert ch is not None
        channel_service.archive_channel(session, ch)

    assert client.patch(f"/api/messages/{msg_id}", json={"body": "수정 시도"}).status_code == 400
    assert client.put(f"/api/messages/{msg_id}/reaction", json={"mark": "ok"}).status_code == 400


def test_task_deadline_before_start_and_dependency_cycle_rejected(
    client: TestClient, project_env: dict
):
    """마감일 단독 변경 시에도 start_date<=deadline 검증, blocked_by 순환 의존성 거부."""
    login_as(client, project_env["alice"])
    t1 = client.post(
        f"/api/projects/{project_env['p1']}/tasks",
        json={"title": "업무 A", "start_date": "2026-09-10", "deadline": "2026-09-20"},
    )
    assert t1.status_code == 201
    t1_id = t1.json()["id"]

    bad_due = client.patch(
        f"/api/projects/{project_env['p1']}/tasks/{t1_id}",
        json={"deadline": "2026-09-05"},
    )
    assert bad_due.status_code == 400

    t2 = client.post(
        f"/api/projects/{project_env['p1']}/tasks",
        json={"title": "업무 B", "blocked_by": [t1_id]},
    )
    assert t2.status_code == 201
    t2_id = t2.json()["id"]

    cycle = client.patch(
        f"/api/projects/{project_env['p1']}/tasks/{t1_id}",
        json={"blocked_by": [t2_id]},
    )
    assert cycle.status_code == 400


def test_track_audio_supports_http_range(client: TestClient, project_env: dict, tmp_path: Path):
    """REVIEW-004 오디오 재생은 HTTP Range 요청에 206 Partial Content 로 응답한다."""
    login_as(client, project_env["alice"])
    payload = b"OggS" + bytes(range(64))
    with db_session.session_scope() as session:
        mt = m.Meeting(
            project_id=project_env["p1"],
            title="재생 범위 테스트",
            status=m.MeetingStatus.NEEDS_REVIEW,
            started_at=datetime.now(UTC),
            started_by=project_env["alice"],
        )
        session.add(mt)
        session.flush()
        tr = m.MeetingTrack(
            meeting_id=mt.id,
            user_id=project_env["alice"],
            status="completed",
            started_at=datetime.now(UTC),
            ended_at=datetime.now(UTC),
        )
        session.add(tr)
        session.flush()
        ChunkStore(tmp_path / "audio").write(mt.id, tr.id, 0, payload)
        meeting_id, track_id = mt.id, tr.id

    res = client.get(
        f"/api/meetings/{meeting_id}/tracks/{track_id}/audio",
        headers={"Range": "bytes=0-15"},
    )
    assert res.status_code == 206
    assert res.content == payload[:16]
    assert res.headers["accept-ranges"] == "bytes"
    assert res.headers["content-range"] == f"bytes 0-15/{len(payload)}"


def test_mark_notifications_read_scoped_to_project(client: TestClient, project_env: dict):
    """프로젝트 A 에서 읽음 처리해도 프로젝트 B 알림은 건드리지 않는다."""
    login_as(client, project_env["alice"])
    with db_session.session_scope() as session:
        ch_b = channel_service.create_channel(
            session,
            project_env["p2"],
            kind=vocab.ChannelKind.TEXT,
            name="B일반",
            created_by=project_env["alice"],
        )
        msg_b = message_service.send_message(
            session, ch_b, author_id=project_env["alice"], body="테스트"
        )
        n_b = m.Notification(
            user_id=project_env["alice"],
            project_id=project_env["p2"],
            kind=vocab.NotificationKind.MENTION,
            message_id=msg_b.id,
        )
        session.add(n_b)
        session.flush()
        nb_id = n_b.id

    res = client.post(
        f"/api/projects/{project_env['p1']}/notifications/read",
        json={"notification_ids": [nb_id], "all_unread": False},
    )
    assert res.status_code == 200
    assert res.json()["marked"] == 0
    with db_session.session_scope() as session:
        unread = notification_service.unread_count(
            session, project_env["alice"], project_env["p2"], now=datetime.now(UTC)
        )
        assert unread == 1


def test_password_change_revokes_other_sessions_only(client: TestClient, project_env: dict):
    """비밀번호 변경 시 다른 기기 세션은 폐기되고 현재 세션은 유지된다."""
    with db_session.session_scope() as session:
        alice = session.get(m.User, project_env["alice"])
        assert alice is not None
        alice.password_hash = passwords.hash_password("oldpassword123")
        other_token, _ = auth_service.issue_session(session, user_id=alice.id)
        current_token, _ = auth_service.issue_session(session, user_id=alice.id)

    client.cookies.set(auth_service.COOKIE_NAME, current_token)
    res = client.patch(
        "/api/auth/me/profile",
        json={"current_password": "oldpassword123", "new_password": "newpassword456"},
    )
    assert res.status_code == 200, res.text

    with db_session.session_scope() as session:
        assert auth_service.resolve_session(session, current_token) is not None
        assert auth_service.resolve_session(session, other_token) is None
