"""종합 QA(보안·인가·실시간·클라우드·데이터 무결성) 회귀 테스트 모음."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool
from starlette.websockets import WebSocketDisconnect

from teamflow.audio.chunk_store import ChunkStore
from teamflow.auth import passwords
from teamflow.call import rooms as call_rooms
from teamflow.config import Settings, get_settings
from teamflow.db import models as m
from teamflow.db import session as db_session
from teamflow.db import vocab
from teamflow.jobs import retention
from teamflow.mail.smtp import send_email
from teamflow.meeting.llm import OpenAICompatibleLLMClient
from teamflow.meeting.resolve import TeamMemberName
from teamflow.pipeline import runtime as pipeline_runtime
from teamflow.pipeline.meeting_pipeline import process_meeting
from teamflow.pipeline.stt_api import OpenAICompatibleTranscriber
from teamflow.services import auth_service
from teamflow.storage import blob as blob_mod

from .conftest import login_as

NOW = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)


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
        cron_secret="cron-secret-1234",
        database_url="sqlite://",
        audio_storage_root=tmp_path / "audio",
        audio_encryption_secret="qa-test-encryption-secret",
    )
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def qa_workspace(engine) -> dict:
    """owner(민수) · member(하늘) · departed(철수) · meeting · channel 씨앗."""
    with db_session.session_scope() as s:
        owner = m.User(
            name="김민수",
            email="owner@example.com",
            password_hash=passwords.hash_password("password-1234"),
        )
        member = m.User(
            name="이하늘",
            email="member@example.com",
            password_hash=passwords.hash_password("password-1234"),
        )
        departed = m.User(name="박철수", email="left@example.com")
        s.add_all([owner, member, departed])
        s.flush()

        project = m.Project(
            title="QA 프로젝트",
            status=vocab.ProjectStatus.ACTIVE,
            invite_code="QA12-3456",
            created_at=NOW,
        )
        s.add(project)
        s.flush()

        s.add_all(
            [
                m.Member(
                    project_id=project.id,
                    user_id=owner.id,
                    project_role=vocab.ProjectRole.OWNER,
                    role_shares={"developer": 1.0},
                ),
                m.Member(
                    project_id=project.id,
                    user_id=member.id,
                    project_role=vocab.ProjectRole.MEMBER,
                    role_shares={"developer": 1.0},
                ),
            ]
        )
        # departed 는 나간 팀원(Member 행 없음, 완료 업무 이력만 보유)
        departed_task = m.Task(
            project_id=project.id,
            title="나간 팀원 과거 업무",
            status=vocab.TaskStatus.DONE,
            completed_at=NOW - timedelta(days=2),
            created_at=NOW - timedelta(days=3),
        )
        s.add(departed_task)
        s.flush()
        s.add(m.TaskAssignee(task_id=departed_task.id, user_id=departed.id))

        channel = m.Channel(
            project_id=project.id,
            name="일반",
            kind=vocab.ChannelKind.TEXT,
            position=0,
            created_by=owner.id,
            created_at=NOW,
        )
        meeting = m.Meeting(
            project_id=project.id,
            title="주간 회의",
            status=m.MeetingStatus.PENDING.value,
            capture_mode="multitrack",
            started_by=owner.id,
            created_at=NOW,
        )
        s.add_all([channel, meeting])
        s.flush()
        return {
            "owner_id": owner.id,
            "member_id": member.id,
            "departed_id": departed.id,
            "project_id": project.id,
            "channel_id": channel.id,
            "meeting_id": meeting.id,
        }


# ══════════════════════════════════════════════════════════════
# 1. 전역 HTTP 보안 헤더 & 첨부 CSP
# ══════════════════════════════════════════════════════════════


def test_global_security_headers_and_hsts(client: TestClient):
    res = client.get("/health", headers={"X-Forwarded-Proto": "https"})
    assert res.status_code == 200
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["x-frame-options"] == "SAMEORIGIN"
    assert res.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "microphone=(self)" in res.headers["permissions-policy"]
    assert "frame-ancestors 'self'" in res.headers["content-security-policy"]
    assert "script-src 'self'" in res.headers["content-security-policy"]
    assert "max-age=" in res.headers["strict-transport-security"]


def test_attachment_download_sets_strict_csp(client: TestClient, qa_workspace):
    login_as(client, qa_workspace["owner_id"])
    pdf = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
    up = client.post(
        f"/api/channels/{qa_workspace['channel_id']}/attachments",
        content=pdf,
        headers={
            "Content-Type": "application/pdf",
            "X-File-Name": "report.pdf",
        },
    )
    assert up.status_code == 201
    att_url = up.json()["attachments"][0]["url"]
    dl = client.get(att_url)
    assert dl.status_code == 200
    assert dl.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'none'" in dl.headers["content-security-policy"]
    assert "sandbox" in dl.headers["content-security-policy"]


# ══════════════════════════════════════════════════════════════
# 2. CSWSH Origin 검증 (통화 WS + 채팅 WS)
# ══════════════════════════════════════════════════════════════


def test_ws_rejects_cross_origin_cswsh(client: TestClient, qa_workspace):
    call_rooms.rooms._states.clear()
    call_rooms.rooms._senders.clear()
    login_as(client, qa_workspace["owner_id"])

    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(
            f"/api/meetings/{qa_workspace['meeting_id']}/call",
            headers={"Origin": "https://evil.example"},
        ) as ws,
    ):
        ws.receive_json()

    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(
            f"/api/channels/{qa_workspace['channel_id']}/stream",
            headers={"Origin": "https://evil.example"},
        ) as ws,
    ):
        ws.receive_json()


# ══════════════════════════════════════════════════════════════
# 3. 인가·무결성·윤리 경계 (화자 변조, 추방 멤버 청크, single 거부, 채널 아카이브)
# ══════════════════════════════════════════════════════════════


def test_multitrack_utterance_reassignment_requires_admin_and_audits(
    client: TestClient, qa_workspace
):
    with db_session.session_scope() as s:
        utt = m.Utterance(
            meeting_id=qa_workspace["meeting_id"],
            speaker_id=qa_workspace["owner_id"],
            speaker_source=vocab.SpeakerSource.TRACK,
            start_ms=0,
            end_ms=2000,
            text="제가 API 문서를 작성하겠습니다",
        )
        s.add(utt)
        s.flush()
        utt_id = utt.id

    # 일반 member 는 track 확정 발화를 다른 사람으로 바꿀 수 없다.
    login_as(client, qa_workspace["member_id"])
    denied = client.patch(
        f"/api/meetings/{qa_workspace['meeting_id']}/utterances/{utt_id}",
        json={"speaker_id": qa_workspace["member_id"]},
    )
    assert denied.status_code == 403

    # owner 는 정정할 수 있으며 감사 로그가 남는다.
    login_as(client, qa_workspace["owner_id"])
    ok = client.patch(
        f"/api/meetings/{qa_workspace['meeting_id']}/utterances/{utt_id}",
        json={"speaker_id": qa_workspace["member_id"]},
    )
    assert ok.status_code == 200
    with db_session.session_scope() as s:
        logs = s.scalars(
            select(m.AuditLog).where(
                m.AuditLog.project_id == qa_workspace["project_id"],
                m.AuditLog.action == "ai_output_corrected",
            )
        ).all()
        assert len(logs) == 1


def test_kicked_ex_member_cannot_upload_chunks(client: TestClient, qa_workspace):
    mid = qa_workspace["meeting_id"]
    # 전원 동의 후 member 가 트랙 참가
    login_as(client, qa_workspace["owner_id"])
    assert client.post(
        f"/api/meetings/{mid}/consent",
        json={"consent_type": "recording", "consented": True},
    ).status_code == 200
    login_as(client, qa_workspace["member_id"])
    assert client.post(
        f"/api/meetings/{mid}/consent",
        json={"consent_type": "recording", "consented": True},
    ).status_code == 200
    joined = client.post(
        f"/api/meetings/{mid}/tracks",
        json={"started_at": NOW.isoformat(), "device_label": "phone"},
    )
    assert joined.status_code == 201
    track_id = joined.json()["track_id"]

    # owner 가 member 를 프로젝트에서 내보낸다.
    login_as(client, qa_workspace["owner_id"])
    kick = client.delete(
        f"/api/projects/{qa_workspace['project_id']}/members/{qa_workspace['member_id']}"
    )
    assert kick.status_code == 204

    # 추방된 전 멤버는 기존 track_id 로도 청크를 올릴 수 없다.
    login_as(client, qa_workspace["member_id"])
    put = client.put(
        f"/api/meetings/{mid}/tracks/{track_id}/chunks/0",
        content=b"\x1a\x45\xdf\xa3" + b"\x00" * 64,
        headers={"X-Client-At-Ms": "1000"},
    )
    assert put.status_code == 403


def test_single_mode_blocks_recording_when_any_member_refuses(
    client: TestClient, qa_workspace
):
    login_as(client, qa_workspace["owner_id"])
    created = client.post(
        f"/api/projects/{qa_workspace['project_id']}/meetings",
        json={"title": "오프라인 대면", "capture_mode": "single"},
    )
    assert created.status_code == 201
    mid = created.json()["meeting_id"]

    # capture_mode 가 consent 응답에 포함된다.
    consent_info = client.get(f"/api/meetings/{mid}/consent")
    assert consent_info.status_code == 200
    assert consent_info.json()["capture_mode"] == "single"

    # 진행자 동의
    assert client.post(
        f"/api/meetings/{mid}/consent",
        json={"consent_type": "recording", "consented": True},
    ).status_code == 200

    # 다른 팀원이 명시적으로 거부하면 단일 기기 녹음도 막힌다.
    login_as(client, qa_workspace["member_id"])
    assert client.post(
        f"/api/meetings/{mid}/consent",
        json={"consent_type": "recording", "consented": False},
    ).status_code == 200

    login_as(client, qa_workspace["owner_id"])
    blocked = client.post(
        f"/api/meetings/{mid}/tracks",
        json={"started_at": NOW.isoformat(), "device_label": "laptop"},
    )
    assert blocked.status_code == 403


def test_archive_channel_requires_admin_or_owner(client: TestClient, qa_workspace):
    login_as(client, qa_workspace["member_id"])
    denied = client.delete(f"/api/channels/{qa_workspace['channel_id']}")
    assert denied.status_code == 403

    login_as(client, qa_workspace["owner_id"])
    ok = client.delete(f"/api/channels/{qa_workspace['channel_id']}")
    assert ok.status_code == 200


# ══════════════════════════════════════════════════════════════
# 4. 암호화 오디오 스트리밍 Range/Content-Length · 500 회귀 수정 · 불변식
# ══════════════════════════════════════════════════════════════


def test_encrypted_track_audio_returns_exact_plaintext_length_and_range(
    client: TestClient, qa_workspace
):
    mid = qa_workspace["meeting_id"]
    login_as(client, qa_workspace["owner_id"])
    client.post(
        f"/api/meetings/{mid}/consent",
        json={"consent_type": "recording", "consented": True},
    )
    login_as(client, qa_workspace["member_id"])
    client.post(
        f"/api/meetings/{mid}/consent",
        json={"consent_type": "recording", "consented": True},
    )
    login_as(client, qa_workspace["owner_id"])
    track_id = client.post(
        f"/api/meetings/{mid}/tracks",
        json={"started_at": NOW.isoformat(), "device_label": "web"},
    ).json()["track_id"]

    payload = b"0123456789ABCDEF"
    put = client.put(
        f"/api/meetings/{mid}/tracks/{track_id}/chunks/0",
        content=payload,
        headers={"X-Client-At-Ms": "1000"},
    )
    assert put.status_code == 200

    full = client.get(f"/api/meetings/{mid}/tracks/{track_id}/audio")
    assert full.status_code == 200
    assert full.content == payload
    assert int(full.headers["content-length"]) == len(payload)

    part = client.get(
        f"/api/meetings/{mid}/tracks/{track_id}/audio",
        headers={"Range": "bytes=4-9"},
    )
    assert part.status_code == 206
    assert part.content == payload[4:10]
    assert part.headers["content-range"] == f"bytes 4-9/{len(payload)}"


def test_edit_message_adding_mention_succeeds_and_notifies(
    client: TestClient, qa_workspace
):
    login_as(client, qa_workspace["owner_id"])
    sent = client.post(
        f"/api/channels/{qa_workspace['channel_id']}/messages",
        json={"body": "초기 메시지입니다"},
    )
    assert sent.status_code == 201
    msg_id = sent.json()["id"]

    edited = client.patch(
        f"/api/messages/{msg_id}",
        json={"body": "@이하늘 확인 부탁드립니다"},
    )
    assert edited.status_code == 200
    assert "이하늘" in edited.json()["mentions"]

    with db_session.session_scope() as s:
        notifs = s.scalars(
            select(m.Notification).where(
                m.Notification.user_id == qa_workspace["member_id"],
                m.Notification.message_id == msg_id,
            )
        ).all()
        assert len(notifs) == 1


def test_final_report_succeeds_with_departed_member(client: TestClient, qa_workspace):
    login_as(client, qa_workspace["owner_id"])
    res = client.post(
        f"/api/projects/{qa_workspace['project_id']}/reports",
        json={"report_type": "final"},
    )
    assert res.status_code == 201
    assert res.json()["report_type"] == "final"


def test_create_task_deduplicates_assignee_notifications(client: TestClient, qa_workspace):
    login_as(client, qa_workspace["owner_id"])
    res = client.post(
        f"/api/projects/{qa_workspace['project_id']}/tasks",
        json={
            "title": "중복 알림 회귀 확인",
            "assignee_ids": [qa_workspace["member_id"], qa_workspace["member_id"]],
        },
    )
    assert res.status_code == 201
    task_id = res.json()["id"]
    with db_session.session_scope() as s:
        notifs = s.scalars(
            select(m.Notification).where(
                m.Notification.user_id == qa_workspace["member_id"],
                m.Notification.task_id == task_id,
            )
        ).all()
        assert len(notifs) == 1


def test_unmeasured_member_zero_final_contribution_requires_reason(
    client: TestClient, qa_workspace
):
    # owner 에만 완료 업무 1건이 있고, member 는 측정 기록이 없다(측정 불가).
    with db_session.session_scope() as s:
        task = m.Task(
            project_id=qa_workspace["project_id"],
            title="초기 구현",
            status=vocab.TaskStatus.DONE,
            completed_at=NOW,
            created_at=NOW,
        )
        s.add(task)
        s.flush()
        s.add(m.TaskAssignee(task_id=task.id, user_id=qa_workspace["owner_id"]))

    login_as(client, qa_workspace["owner_id"])
    bad = client.post(
        f"/api/projects/{qa_workspace['project_id']}/contributions/final",
        json={
            "finals": [
                {"user_id": qa_workspace["owner_id"], "final_value": 100.0, "reason": "합의 조정"},
                {"user_id": qa_workspace["member_id"], "final_value": 0.0, "reason": None},
            ]
        },
    )
    assert bad.status_code == 400
    assert f"user_id={qa_workspace['member_id']}" in bad.json()["detail"]
    assert "이유" in bad.json()["detail"]


# ══════════════════════════════════════════════════════════════
# 5. Cron · Stale Processing 복구 · Blob 첨부 파기 · 로그 인젝션 · OAuth 방어
# ══════════════════════════════════════════════════════════════


def test_cron_get_rejects_migrate_flag_with_405(client: TestClient):
    res = client.get(
        "/api/internal/cron/maintenance?migrate=true",
        headers={"Authorization": "Bearer cron-secret-1234"},
    )
    assert res.status_code == 405


def test_stale_processing_meeting_recovered_and_reprocessable(
    client: TestClient, qa_workspace
):
    mid = qa_workspace["meeting_id"]
    with db_session.session_scope() as s:
        meeting = s.get(m.Meeting, mid)
        assert meeting is not None
        meeting.status = m.MeetingStatus.PROCESSING.value
        meeting.started_at = NOW - timedelta(minutes=30)

    # 1) retention 잡이 stale PROCESSING 회의를 FAILED 로 복구한다.
    with db_session.session_scope() as s:
        recovered = retention.recover_stale_processing_meetings(s, now=NOW)
        assert recovered == [mid]
    with db_session.session_scope() as s:
        assert s.get(m.Meeting, mid).status == m.MeetingStatus.FAILED.value

    # 2) 다시 stale PROCESSING 으로 둔 상태에서 API /reprocess 도 허용한다.
    with db_session.session_scope() as s:
        meeting = s.get(m.Meeting, mid)
        meeting.status = m.MeetingStatus.PROCESSING.value
        meeting.started_at = datetime.now(UTC) - timedelta(minutes=20)

    login_as(client, qa_workspace["owner_id"])
    reproc = client.post(f"/api/meetings/{mid}/reprocess")
    assert reproc.status_code == 200


def test_purge_expired_attachments_uses_attachment_store(engine, tmp_path: Path):
    with db_session.session_scope() as s:
        u = m.User(name="테스터", email="att@example.com")
        p = m.Project(title="P", status=vocab.ProjectStatus.ACTIVE, invite_code="ATT1-2345")
        s.add_all([u, p])
        s.flush()
        ch = m.Channel(project_id=p.id, name="일반", kind=vocab.ChannelKind.TEXT, created_by=u.id)
        s.add(ch)
        s.flush()
        msg = m.Message(channel_id=ch.id, author_id=u.id, body="파일")
        s.add(msg)
        s.flush()
        old_at = NOW - timedelta(days=200)
        att = m.ChatAttachment(
            project_id=p.id,
            channel_id=ch.id,
            message_id=msg.id,
            uploader_id=u.id,
            kind="file",
            filename="old.pdf",
            mime_type="application/pdf",
            size_bytes=12,
            sha256="a" * 64,
            storage_key="p1/c1/old.pdf",
            retention_until=NOW - timedelta(days=1),
            created_at=old_at,
        )
        s.add(att)

    removed_keys: list[str] = []

    def _fake_remove(key: str) -> tuple[bool, int, str | None]:
        removed_keys.append(key)
        return True, 12, None

    with (
        patch("teamflow.chat.attachments.AttachmentStore.remove", side_effect=_fake_remove),
        db_session.session_scope() as s,
    ):
        rep = retention.purge_expired_attachments(s, storage_root=tmp_path, now=NOW)
    assert len(rep.deleted_assets) == 1
    assert removed_keys == ["p1/c1/old.pdf"]


def test_client_errors_strips_log_injection_newlines(client: TestClient, caplog):
    with caplog.at_level(logging.WARNING, logger="teamflow.client_errors"):
        res = client.post(
            "/api/client-errors",
            json={
                "kind": "error",
                "route": "/app/\r\nFAKE LOG LINE",
                "message": "boom\nINJECTED\tERROR",
            },
        )
    assert res.status_code == 204
    assert caplog.records
    logged = caplog.records[-1].getMessage()
    assert "\n" not in logged
    assert "\r" not in logged


def test_google_oauth_pre_account_takeover_clears_password_and_revokes_sessions(
    client: TestClient, qa_workspace
):
    import json

    # 기존 이메일·비밀번호 계정에 미리 로그인 세션을 만들어 둔다.
    with db_session.session_scope() as s:
        old_token, _ = auth_service.issue_session(s, user_id=qa_workspace["owner_id"])

    client.app.dependency_overrides[get_settings] = lambda: Settings(
        environment="test",
        database_url="sqlite://",
        google_client_id="gid",
        google_client_secret="gsec",
    )
    state = "oauth-state-fixed-token"
    client.cookies.set("tf_oauth_state", state)

    class _FakeResp:
        def __init__(self, data: dict) -> None:
            self._raw = json.dumps(data).encode()

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    responses = [
        _FakeResp({"access_token": "tok"}),
        _FakeResp(
            {
                "sub": "google-sub-123",
                "email": "owner@example.com",
                "email_verified": True,
                "name": "김민수",
            }
        ),
    ]

    with patch("urllib.request.urlopen", side_effect=responses):
        resp = client.get(
            f"/api/auth/google/callback?code=abc&state={state}",
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/app/"
    with db_session.session_scope() as s:
        user = s.get(m.User, qa_workspace["owner_id"])
        assert user is not None
        assert user.password_hash is None
        assert auth_service.resolve_session(s, old_token) is None


# ══════════════════════════════════════════════════════════════
# 6. 서버리스(무-ffmpeg) Direct STT · STT/LLM/Blob 재시도 · SMTP TLS
# ══════════════════════════════════════════════════════════════


def test_raw_audio_direct_stt_runs_without_ffmpeg(engine, tmp_path: Path):
    from datetime import date

    from teamflow.meeting.schema import MeetingAnalysis

    store = ChunkStore(tmp_path / "audio")
    with db_session.session_scope() as s:
        u = m.User(name="김민수", email="rawstt@example.com")
        p = m.Project(title="STT", status=vocab.ProjectStatus.ACTIVE, invite_code="RAW1-2345")
        s.add_all([u, p])
        s.flush()
        s.add(
            m.Member(
                project_id=p.id,
                user_id=u.id,
                project_role=vocab.ProjectRole.OWNER,
                role_shares={"developer": 1.0},
            )
        )
        meeting = m.Meeting(
            project_id=p.id,
            title="서버리스 회의",
            status=m.MeetingStatus.QUEUED.value,
            capture_mode="multitrack",
            started_by=u.id,
            created_at=NOW,
        )
        s.add(meeting)
        s.flush()
        track = m.MeetingTrack(
            meeting_id=meeting.id,
            user_id=u.id,
            status="completed",
            started_at=NOW,
            ended_at=NOW + timedelta(seconds=10),
        )
        s.add(track)
        s.flush()
        base_ms = int(NOW.timestamp() * 1000)
        s.add_all(
            [
                m.TrackChunk(
                    track_id=track.id,
                    seq=0,
                    client_at_ms=base_ms + 5000,
                    bytes=132,
                    received_at=NOW + timedelta(seconds=5),
                ),
                m.TrackChunk(
                    track_id=track.id,
                    seq=1,
                    client_at_ms=base_ms + 10000,
                    bytes=132,
                    received_at=NOW + timedelta(seconds=10),
                ),
            ]
        )
        store.write(meeting.id, track.id, 0, b"\x1a\x45\xdf\xa3" + b"\x01" * 128)
        store.write(meeting.id, track.id, 1, b"\x02" * 132)
        mid = meeting.id

    s_cfg = Settings(
        environment="test",
        database_url="sqlite://",
        audio_storage_root=tmp_path / "audio",
        asr_backend="groq",
        asr_api_key="test-key",
    )
    with patch("shutil.which", return_value=None):
        loader = pipeline_runtime.build_audio_loader(s_cfg, "multitrack")
        assert isinstance(loader, pipeline_runtime.RawChunkAudioLoader)

    loaded = loader.load(mid)
    assert len(loaded) == 1
    assert loaded[0].raw_audio_bytes is not None

    fake_stt = MagicMock(spec=OpenAICompatibleTranscriber)
    fake_stt.transcribe_raw.return_value = [
        (0, 2500, "내일까지 백엔드 배포하겠습니다", 0.92)
    ]

    class _StubAnalyzer:
        def analyze(self, *_args, **_kwargs) -> MeetingAnalysis:
            return MeetingAnalysis(summary="요약", decisions=[], tasks=[])

    result = process_meeting(
        mid,
        loader=loader,
        transcriber=fake_stt,
        analyzer=_StubAnalyzer(),
        members=[TeamMemberName(user_id=1, name="김민수")],
        meeting_date=date(2026, 12, 7),
        capture_mode="multitrack",
    )
    assert len(result.segments) == 1
    assert result.segments[0].text == "내일까지 백엔드 배포하겠습니다"
    fake_stt.transcribe_raw.assert_called_once()


def test_stt_skips_near_silence_and_retries_429():
    stt = OpenAICompatibleTranscriber(
        base_url="https://api.groq.com/openai/v1",
        api_key="test-key",
        model="whisper-large-v3-turbo",
    )
    # 1) 무음 PCM 은 API 호출 없이 빈 결과 반환
    silent_pcm = np.zeros(1600, dtype=np.float32)
    with patch("httpx.Client.post") as mock_post:
        assert stt.transcribe(silent_pcm, 16000) == []
        mock_post.assert_not_called()

    # 2) 유음 PCM + 첫 요청 429 → 재시도 성공
    loud_pcm = np.full(1600, 0.25, dtype=np.float32)
    resp_429 = MagicMock(status_code=429, headers={"Retry-After": "0"})
    resp_ok = MagicMock(status_code=200)
    resp_ok.json.return_value = {
        "segments": [{"start": 0.0, "end": 1.0, "text": "안녕하세요", "avg_logprob": -0.2}]
    }
    with (
        patch("httpx.Client.post", side_effect=[resp_429, resp_ok]) as mock_post,
        patch("time.sleep"),
    ):
        segs = stt.transcribe(loud_pcm, 16000)
    assert len(segs) == 1
    assert segs[0][2] == "안녕하세요"
    assert mock_post.call_count == 2


def test_llm_client_retries_429_and_recovers_malformed_json():
    client = OpenAICompatibleLLMClient(
        base_url="https://api.groq.com/openai/v1",
        api_key="k",
        model="llama-3.3-70b-versatile",
    )
    r429 = MagicMock(status_code=429, headers={"Retry-After": "0"})
    r_ok = MagicMock(status_code=200)
    r_ok.json.return_value = {
        "choices": [
            {
                "message": {
                    "content": '설명 텍스트 {"summary": "요약 완료", "tasks": []} 끝'
                }
            }
        ]
    }
    with (
        patch("httpx.Client.post", side_effect=[r429, r_ok]),
        patch("time.sleep"),
    ):
        out = client.analyze_meeting("회의 전사")
    assert out.summary == "요약 완료"

    # 완전 빈 응답도 예외 대신 안전한 빈 MeetingAnalysis 로 폴백한다.
    r_empty = MagicMock(status_code=200)
    r_empty.json.return_value = {"choices": [{"message": {"content": None}}]}
    with patch("httpx.Client.post", return_value=r_empty):
        fallback = client.analyze_meeting("회의 전사")
        assert fallback.tasks == []


def test_blob_delete_batches_100_and_retries_503():
    store = blob_mod.VercelBlobStorage(token="vercel_blob_rw_store123_secret")
    urls = [f"https://store123.public.blob.vercel-storage.com/f{i}" for i in range(150)]
    r503 = MagicMock(status_code=503, headers={})
    r200 = MagicMock(status_code=200, headers={})
    with (
        patch("httpx.Client.request", side_effect=[r503, r200, r200]) as mock_req,
        patch("time.sleep"),
    ):
        store.delete_urls(urls)
    # 150개 → 100개(재시도 1회 포함 2번) + 50개(1번) = 총 3회 호출
    assert mock_req.call_count == 3


def test_smtp_uses_verified_ssl_context():
    settings = Settings(
        environment="test",
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_user="u",
        smtp_password="p",
        smtp_from="noreply@example.com",
        smtp_use_tls=True,
    )
    fake_smtp = MagicMock()
    fake_smtp.__enter__.return_value = fake_smtp
    with patch("smtplib.SMTP", return_value=fake_smtp):
        send_email(settings, to_email="to@example.com", subject="제목", body="본문")
    _, kwargs = fake_smtp.starttls.call_args
    assert isinstance(kwargs.get("context"), ssl.SSLContext)


def test_pubsub_reconnects_after_stream_error():
    from teamflow.storage.pubsub import RedisPubSubBus

    ps = RedisPubSubBus("redis://localhost:6379")
    called = 0

    def fake_from_url(*_args, **_kwargs):
        nonlocal called
        called += 1
        if called == 1:
            raise ConnectionError("transient redis drop")
        ps._closed = True
        raise asyncio.CancelledError

    async def _run():
        with (
            patch("redis.asyncio.from_url", side_effect=fake_from_url),
            patch("asyncio.sleep", return_value=None),
            contextlib.suppress(asyncio.CancelledError),
        ):
            await ps._listen_loop()

    asyncio.run(_run())
    assert called == 2


def test_stt_api_transport_error_retries():
    stt = OpenAICompatibleTranscriber(
        base_url="https://api.groq.com/openai/v1",
        api_key="test-key",
        model="whisper-large-v3-turbo",
    )
    ok = MagicMock(status_code=200)
    ok.json.return_value = {"text": "복구됨"}
    with (
        patch(
            "httpx.Client.post",
            side_effect=[httpx.ConnectTimeout("timeout"), ok],
        ),
        patch("time.sleep"),
    ):
        segs = stt.transcribe_raw(b"\x1a\x45\xdf\xa3" + b"\x02" * 64)
    assert len(segs) == 1
    assert segs[0][2] == "복구됨"


def test_vercel_json_does_not_override_attachment_csp():
    import json
    import re

    from teamflow.api.main import _DEFAULT_CSP, _PERMISSIONS_POLICY

    repo_root = Path(__file__).resolve().parents[2]
    config = json.loads((repo_root / "vercel.json").read_text(encoding="utf-8"))

    csp_rules = [
        (rule["source"], h["value"])
        for rule in config.get("headers", [])
        for h in rule.get("headers", [])
        if h.get("key", "").lower() == "content-security-policy"
    ]
    assert csp_rules, "vercel.json 에 Content-Security-Policy 규칙이 있어야 합니다"
    for source, value in csp_rules:
        pattern = re.compile(f"^{source}$")
        assert pattern.match("/app/")
        assert pattern.match("/call.html")
        assert pattern.match("/health")
        assert not pattern.match("/api/attachments/123"), (
            "vercel.json 기본 CSP 가 /api/attachments/* 의 sandbox CSP 를 덮어쓰면 안 됩니다"
        )
        assert value == _DEFAULT_CSP

    perm_values = [
        h["value"]
        for rule in config.get("headers", [])
        for h in rule.get("headers", [])
        if h.get("key", "").lower() == "permissions-policy"
    ]
    assert perm_values == [_PERMISSIONS_POLICY]


# ══════════════════════════════════════════════════════════════
# 7. 마스터 QA Phase 1A 회귀 테스트 (BE-LOGIC / BE-SEC / BE-CLD)
# ══════════════════════════════════════════════════════════════


def test_overflow_id_and_non_dict_webhook_return_400(client: TestClient, qa_workspace):
    login_as(client, qa_workspace["owner_id"])
    # BE-LOGIC-03: 64-bit 초과 정수 ID 는 500 대신 400
    huge = 2**63 + 10
    res = client.get(f"/api/projects/{huge}/tasks")
    assert res.status_code in (400, 404, 422)
    assert res.status_code != 500

    # BE-SEC-05: 비-객체(JSON list) 웹훅 페이로드는 500 대신 400
    import hashlib
    import hmac

    client.app.dependency_overrides[get_settings] = lambda: Settings(
        environment="test",
        database_url="sqlite://",
        github_webhook_secret="whsec-test",
    )
    raw = b"[1, 2, 3]"
    sig = "sha256=" + hmac.new(b"whsec-test", raw, hashlib.sha256).hexdigest()
    wh = client.post(
        "/api/github/webhook",
        content=raw,
        headers={
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": "deliv-non-dict-1",
            "X-Hub-Signature-256": sig,
            "Content-Type": "application/json",
        },
    )
    assert wh.status_code == 400


def test_complete_track_inverted_timestamps_returns_400(client: TestClient, qa_workspace):
    # BE-LOGIC-02: ended_at < started_at 시 500 ValueError 대신 400
    mid = qa_workspace["meeting_id"]
    for uid in (qa_workspace["owner_id"], qa_workspace["member_id"]):
        login_as(client, uid)
        consent = client.post(
            f"/api/meetings/{mid}/consent",
            json={"consent_type": "recording", "consented": True},
        )
        assert consent.status_code in (200, 201)
    login_as(client, qa_workspace["owner_id"])
    tr = client.post(
        f"/api/meetings/{mid}/tracks",
        json={"started_at": "2026-12-07T10:10:00Z"},
    )
    assert tr.status_code in (200, 201)
    tid = tr.json()["track_id"]
    done = client.post(
        f"/api/meetings/{mid}/tracks/{tid}/complete",
        json={
            "started_at": "2026-12-07T10:10:00Z",
            "ended_at": "2026-12-07T10:05:00Z",
            "coverage": 1.0,
            "total_gap_ms": 0,
        },
    )
    assert done.status_code == 400


def test_approval_cas_blocks_duplicate_task_creation(engine, qa_workspace):
    from datetime import date

    from sqlalchemy import select

    from teamflow.meeting.approval import ApprovalRequest
    from teamflow.services import approval_service

    # BE-LOGIC-01: 동일 후보를 두 번 승인 시도해도 태스크는 1건만 생성된다
    pid = qa_workspace["project_id"]
    mid = qa_workspace["meeting_id"]
    uid = qa_workspace["owner_id"]
    with db_session.session_scope() as s:
        utt = m.Utterance(
            meeting_id=mid,
            speaker_id=uid,
            speaker_source="track",
            start_ms=0,
            end_ms=2000,
            text="내일까지 API 배포하겠습니다",
        )
        s.add(utt)
        s.flush()
        cand = m.MeetingTaskCandidate(
            meeting_id=mid,
            title="CAS 중복 방지 업무",
            assignee_id=uid,
            deadline=datetime(2026, 12, 20, tzinfo=UTC),
            confidence=0.9,
            evidence_utterance_ids=[utt.id],
            review_status="pending",
        )
        s.add(cand)
        s.flush()
        cid = cand.id

    req = ApprovalRequest(candidate_id=cid, reviewer_id=uid, approve=True)
    with db_session.session_scope() as s:
        first = approval_service.review_candidates(
            s,
            project_id=pid,
            meeting_id=mid,
            requests=[req],
            today=date(2026, 12, 7),
        )
        assert len(first.approved) == 1
        assert first.failures == {}

    with db_session.session_scope() as s:
        second = approval_service.review_candidates(
            s,
            project_id=pid,
            meeting_id=mid,
            requests=[req],
            today=date(2026, 12, 7),
        )
        assert len(second.approved) == 0
        created = s.scalars(
            select(m.Task).where(m.Task.origin_candidate_id == cid)
        ).all()
        assert len(created) == 1


def test_scoring_unmeasured_zero_raw_and_fair_gap_scaling():
    from teamflow.contribution.confidence import CoverageStats
    from teamflow.contribution.events import Category, ContributionEvent, EventType, SourceKind
    from teamflow.contribution.profiles import DEFAULT_PROFILES, Role
    from teamflow.contribution.scoring import MeasurementGap, score_team

    prof = DEFAULT_PROFILES[Role.DEVELOPER]
    cov = CoverageStats(meetings_total=1, meetings_recorded=1, tracks_total=2, tracks_usable=2)

    # BE-LOGIC-08: 모든 활성 카테고리가 측정 불가 + raw 0 → categories={} (measured=False)
    ev1 = ContributionEvent(
        user_id=1,
        event_type=EventType.UTT_PROPOSAL,
        occurred_at=NOW,
        source_kind=SourceKind.UTTERANCE,
        source_id=1,
        magnitude=1.0,
        metadata={"word_count": 40},
    )
    res = score_team(
        events_by_user={1: [ev1], 2: []},
        profiles={1: prof, 2: prof},
        coverage=cov,
        unmeasurable={2: [MeasurementGap(category=Category.MEETING, reason="녹음 누락")]},
    )
    assert res.members[2].categories == {}

    # BE-LOGIC-09: 부분 측정 누락(3번만 회의 누락)이어도 동일 기여자(1·2) share 는 공정 유지
    ev_m1 = ContributionEvent(
        user_id=1,
        event_type=EventType.UTT_PROPOSAL,
        occurred_at=NOW,
        source_kind=SourceKind.UTTERANCE,
        source_id=10,
        magnitude=1.0,
    )
    ev_m2 = ContributionEvent(
        user_id=2,
        event_type=EventType.UTT_PROPOSAL,
        occurred_at=NOW,
        source_kind=SourceKind.UTTERANCE,
        source_id=11,
        magnitude=1.0,
    )
    ev_t1 = ContributionEvent(
        user_id=1,
        event_type=EventType.TASK_COMPLETED,
        occurred_at=NOW,
        source_kind=SourceKind.TASK,
        source_id=12,
        magnitude=1.0,
    )
    ev_t2 = ContributionEvent(
        user_id=2,
        event_type=EventType.TASK_COMPLETED,
        occurred_at=NOW,
        source_kind=SourceKind.TASK,
        source_id=13,
        magnitude=1.0,
    )
    ev_t3 = ContributionEvent(
        user_id=3,
        event_type=EventType.TASK_COMPLETED,
        occurred_at=NOW,
        source_kind=SourceKind.TASK,
        source_id=14,
        magnitude=1.0,
    )
    res2 = score_team(
        events_by_user={1: [ev_m1, ev_t1], 2: [ev_m2, ev_t2], 3: [ev_t3]},
        profiles={1: prof, 2: prof, 3: prof},
        coverage=cov,
        unmeasurable={3: [MeasurementGap(category=Category.MEETING, reason="트랙 유실")]},
    )
    assert abs(res2.members[1].share - res2.members[2].share) < 1e-6
    assert abs(res2.members[1].share - res2.members[3].share) < 1e-6


def test_github_typo_blocks_cross_tenant_repo_and_clock_resolve_fixes():
    from datetime import date, timezone

    from teamflow import clock
    from teamflow.github.connection import looks_like_typo_of
    from teamflow.meeting.resolve import resolve_deadline

    # BE-SEC-04: 무관한 타 조직의 동일 리포지토리 이름은 오타 후보로 노출 금지
    assert not looks_like_typo_of("attacker/secret-capstone", "victim-org/secret-capstone")
    assert looks_like_typo_of("tjgksmf/testproject", "tjgksmf1012/testproject")

    # BE-LOGIC-04: DecisionStatus Enum 존재 확인
    assert vocab.DecisionStatus.ACTIVE.value == "active"
    assert vocab.DecisionStatus.SUPERSEDED.value == "superseded"

    # BE-LOGIC-17: +09:00 aware 시각을 UTC 로 변환해야 함 (tzinfo 단순 제거 금지)
    kst = timezone(timedelta(hours=9))
    dt_kst = datetime(2026, 12, 7, 19, 0, tzinfo=kst)
    dt_utc = clock.as_utc(dt_kst)
    assert dt_utc.hour == 10
    assert dt_utc.tzinfo == UTC

    # BE-LOGIC-16: '일정 미정' 에 포함된 '일' 글자를 일요일로 오인하지 않음
    assert resolve_deadline("일정 미정", date(2026, 12, 7)).value is None
    assert resolve_deadline("일요일까지", date(2026, 12, 7)).value == date(2026, 12, 13)


def test_long_password_rejected_before_db_and_report_after_activity_drift(
    client: TestClient, qa_workspace
):
    # BE-SEC-01: 1024B 초과 비밀번호는 즉시 거부 (422)
    resp = client.post(
        "/api/auth/login",
        json={"email": "owner@example.com", "password": "a" * 1025},
    )
    assert resp.status_code == 422

    # BE-LOGIC-07: 확정 당시 구간 안 참고값은 이후 구간이 이동해도 최종 보고서 201 성공
    login_as(client, qa_workspace["owner_id"])
    pid = qa_workspace["project_id"]
    c1 = client.get(f"/api/projects/{pid}/contributions")
    assert c1.status_code == 200
    body = c1.json()
    entries = []
    for m_item in body["members"]:
        mid_val = (
            round((m_item["range_low"] + m_item["range_high"]) / 2, 1)
            if m_item.get("measured")
            else 0.0
        )
        entries.append({"user_id": m_item["user_id"], "final_value": mid_val, "reason": ""})
    # 팀원 합이 100이 되도록 조정 (전원 미측정이면 건너뜀)
    if body["members"] and any(m_item.get("measured") for m_item in body["members"]):
        total = sum(e["final_value"] for e in entries)
        if total > 0:
            entries[0]["final_value"] = round(entries[0]["final_value"] + (100.0 - total), 1)
            fin = client.post(f"/api/projects/{pid}/contributions/final", json={"entries": entries})
            assert fin.status_code in (200, 201)
            rep = client.post(f"/api/projects/{pid}/reports/final")
            assert rep.status_code == 201


# ══════════════════════════════════════════════════════════════
# 7. QA Phase 2 회귀 검증 — 캘린더/ICS·오디오 Range·soft-delete·INET·Cron 실패
# ══════════════════════════════════════════════════════════════


def test_phase2_calendar_no_ghost_planned_and_stable_ics_uid(
    client: TestClient, qa_workspace
):
    from teamflow.calendar_ics import render_ics
    from teamflow.services.calendar_service import CalendarItem

    pid = qa_workspace["project_id"]
    uid = qa_workspace["owner_id"]
    with db_session.session_scope() as s:
        mt = m.Meeting(
            project_id=pid,
            title="예정 후 시작 회의",
            status=m.MeetingStatus.NEEDS_REVIEW.value,
            scheduled_at=NOW + timedelta(days=1),
            started_at=NOW,
            started_by=uid,
            created_at=NOW,
        )
        s.add(mt)
        s.flush()
        mt_id = mt.id

    login_as(client, uid)
    cal = client.get(
        f"/api/projects/{pid}/calendar",
        params={
            "since": (NOW - timedelta(days=1)).isoformat(),
            "until": (NOW + timedelta(days=3)).isoformat(),
        },
    )
    assert cal.status_code == 200
    items = [it for it in cal.json() if it.get("meeting_id") == mt_id]
    kinds = {it["kind"] for it in items}
    assert "meeting_held" in kinds
    assert "meeting_planned" not in kinds

    # ICS UID 는 일정 변경 시에도 동일하며 C0 제어 문자는 제거된다.
    e1 = CalendarItem(
        kind="meeting_planned",
        at=NOW,
        title="주간\x00회의\x07정기",
        meeting_id=99,
        who="담당\x0b테스트",
    )
    e2 = CalendarItem(
        kind="meeting_planned",
        at=NOW + timedelta(days=1),
        title="주간회의정기",
        meeting_id=99,
        who="담당테스트",
    )
    ics1 = render_ics("테스트", [e1], now=NOW, project_id=1)
    ics2 = render_ics("테스트", [e2], now=NOW, project_id=1)
    assert "UID:teamflow-p1-meeting_planned-99@teamflow.local" in ics1
    assert "UID:teamflow-p1-meeting_planned-99@teamflow.local" in ics2
    assert "\x00" not in ics1 and "\x07" not in ics1 and "\x0b" not in ics1


def test_phase2_track_audio_invalid_range_and_blank_consent_ip_and_cron_500(
    client: TestClient, qa_workspace, tmp_path: Path
):
    from teamflow.services import recording_service

    mid = qa_workspace["meeting_id"]
    uid = qa_workspace["owner_id"]
    pid = qa_workspace["project_id"]

    # BE-CLD-04: 빈 문자열 ip_address 는 None 으로 정규화되어 저장된다.
    with db_session.session_scope() as s:
        rec = recording_service.submit_consent(
            s,
            meeting_id=mid,
            user_id=uid,
            consent_type=recording_service.RECORDING_CONSENT,
            consented=True,
            ip_address="   ",
        )
        assert rec.ip_address is None

    # BE-LOGIC-10: soft-deleted 업무는 kept_promises 집계에서 제외된다.
    with db_session.session_scope() as s:
        t = m.Task(
            project_id=pid,
            title="삭제된 완료 업무",
            status=vocab.TaskStatus.DONE,
            deadline=NOW,
            completed_at=NOW,
            deleted_at=NOW,
            created_at=NOW,
        )
        s.add(t)
        s.flush()
        s.add(m.TaskAssignee(task_id=t.id, user_id=uid))
        from teamflow.services.scoring_service import kept_promises

        assert kept_promises(s, pid) == set()

    # BE-LOGIC-22: 잘못된 Range 헤더(bytes=-, bytes=-0) 는 416 반환
    store = ChunkStore(tmp_path / "audio")
    with db_session.session_scope() as s:
        track = m.MeetingTrack(
            meeting_id=mid,
            user_id=uid,
            status="completed",
            started_at=NOW,
            ended_at=NOW + timedelta(seconds=5),
        )
        s.add(track)
        s.flush()
        track_id = track.id
        store.write(mid, track_id, 0, b"1234567890")
        s.add(
            m.TrackChunk(
                track_id=track_id,
                seq=0,
                client_at_ms=int(NOW.timestamp() * 1000),
                bytes=10,
                received_at=NOW,
            )
        )

    login_as(client, uid)
    for bad_range in ("bytes=-", "bytes=-0"):
        r = client.get(
            f"/api/meetings/{mid}/tracks/{track_id}/audio",
            headers={"Range": bad_range},
        )
        assert r.status_code == 416

    # Cron maintenance 실패 시 HTTP 500 반환
    with patch(
        "teamflow.jobs.local_maintenance.run_once",
        return_value={"failed": 1, "errors": ["boom"]},
    ):
        cron_res = client.post(
            "/api/internal/cron/maintenance",
            headers={"Authorization": "Bearer cron-secret-1234"},
        )
        assert cron_res.status_code == 500
        assert cron_res.json()["ok"] is False
