"""채팅 이미지·파일 업로드 (`CHAT-006·007`) 전체 보안·기능 테스트."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

from teamflow.chat.attachments import (
    MAX_IMAGE_BYTES,
    AttachmentError,
    AttachmentStore,
    sanitize_filename,
    sniff_attachment,
)
from teamflow.config import Settings, get_settings
from teamflow.db import models as m
from teamflow.db import session as db_session
from teamflow.jobs.retention import purge_expired_attachments
from teamflow.services import auth_service, channel_service

# 최소 유효 1x1 PNG 바이트
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)
TINY_PDF = b"%PDF-1.4\n1 0 obj <<>> endobj\n%%EOF\n"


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
def chat_room(engine) -> dict:
    now = datetime(2026, 9, 1, 10, 0, tzinfo=UTC)
    with db_session.session_scope() as session:
        alice = m.User(name="김민수", email="alice@example.com")
        bob = m.User(name="이하늘", email="bob@example.com")
        outsider = m.User(name="외부인", email="outsider@example.com")
        session.add_all([alice, bob, outsider])
        session.flush()

        project = m.Project(title="TeamFlow", started_at=now)
        session.add(project)
        session.flush()
        session.add(m.Member(project_id=project.id, user_id=alice.id, role_shares={}))
        session.add(m.Member(project_id=project.id, user_id=bob.id, role_shares={}))

        text_ch = channel_service.create_channel(
            session, project.id, kind="text", name="일반", created_by=alice.id
        )
        voice_ch = channel_service.create_channel(
            session, project.id, kind="voice", name="회의실", created_by=alice.id
        )
        return {
            "project_id": project.id,
            "channel_id": text_ch.id,
            "voice_channel_id": voice_ch.id,
            "alice": alice.id,
            "bob": bob.id,
            "outsider": outsider.id,
        }


def _login(client: TestClient, user_id: int) -> None:
    with db_session.session_scope() as session:
        token, _ = auth_service.issue_session(session, user_id=user_id)
    client.cookies.set(auth_service.COOKIE_NAME, token)


def test_sniff_rejects_svg_html_spoofed_png_and_oversized_images():
    with pytest.raises(AttachmentError):
        sniff_attachment(b"<svg xmlns='http://www.w3.org/2000/svg'><script/></svg>", "x.svg")
    with pytest.raises(AttachmentError):
        sniff_attachment(b"<html><script>alert(1)</script></html>", "note.txt")
    # 확장자만 .png 이고 내용은 실행 파일인 위장 파일 차단
    with pytest.raises(AttachmentError):
        sniff_attachment(b"MZ\x90\x00fake-exe", "photo.png")
    with pytest.raises(AttachmentError):
        sniff_attachment(TINY_PNG + b"\x00" * MAX_IMAGE_BYTES, "huge.png")

    assert sanitize_filename("../../etc/passwd") == "passwd"


def test_attachment_store_blocks_path_traversal(tmp_path: Path):
    store = AttachmentStore(tmp_path / "attachments")
    with pytest.raises(AttachmentError):
        store.read("../secret.txt")
    removed, _, err = store.remove("../../etc/passwd")
    assert removed is False and err is not None


def test_upload_and_authenticated_download_for_image_and_pdf(
    client: TestClient, chat_room: dict
):
    _login(client, chat_room["alice"])
    ch_id = chat_room["channel_id"]

    # 1) 이미지 업로드 (CHAT-006)
    res_img = client.post(
        f"/api/channels/{ch_id}/attachments",
        content=TINY_PNG,
        headers={
            "Content-Type": "application/octet-stream",
            "X-File-Name": quote("화면 캡처.png"),
            "X-Message-Body": quote("와이어프레임 확인해 주세요 @이하늘"),
        },
    )
    assert res_img.status_code == 201, res_img.text
    msg_img = res_img.json()
    assert msg_img["mentions"] == ["이하늘"]
    assert len(msg_img["attachments"]) == 1
    att_img = msg_img["attachments"][0]
    assert att_img["kind"] == "image"
    assert att_img["mime_type"] == "image/png"
    assert att_img["filename"] == "화면 캡처.png"

    # 2) 같은 팀원(bob)은 인증 다운로드 성공 + nosniff 헤더 확인
    _login(client, chat_room["bob"])
    dl_img = client.get(att_img["url"])
    assert dl_img.status_code == 200
    assert dl_img.content == TINY_PNG
    assert dl_img.headers["x-content-type-options"] == "nosniff"
    assert dl_img.headers["content-disposition"].startswith("inline")

    # 3) 외부인은 주소만 알아도 404 로 차단
    _login(client, chat_room["outsider"])
    assert client.get(att_img["url"]).status_code == 404

    # 4) 비로그인 요청은 401 차단
    client.cookies.clear()
    assert client.get(att_img["url"]).status_code == 401

    # 5) PDF 파일 업로드 (CHAT-007) → attachment 강제 다운로드
    _login(client, chat_room["alice"])
    res_pdf = client.post(
        f"/api/channels/{ch_id}/attachments",
        content=TINY_PDF,
        headers={
            "Content-Type": "application/octet-stream",
            "X-File-Name": quote("기획서.pdf"),
        },
    )
    assert res_pdf.status_code == 201, res_pdf.text
    att_pdf = res_pdf.json()["attachments"][0]
    assert att_pdf["kind"] == "file"
    assert att_pdf["mime_type"] == "application/pdf"
    dl_pdf = client.get(att_pdf["url"])
    assert dl_pdf.status_code == 200
    assert dl_pdf.content == TINY_PDF
    assert dl_pdf.headers["content-disposition"].startswith("attachment")

    # 6) 음성 채널 업로드 거부
    res_voice = client.post(
        f"/api/channels/{chat_room['voice_channel_id']}/attachments",
        content=TINY_PNG,
        headers={"X-File-Name": "a.png"},
    )
    assert res_voice.status_code == 400


def test_deleting_message_hides_and_removes_attachment_and_retention_purges_expired(
    client: TestClient, chat_room: dict, tmp_path: Path
):
    _login(client, chat_room["alice"])
    ch_id = chat_room["channel_id"]

    res1 = client.post(
        f"/api/channels/{ch_id}/attachments",
        content=TINY_PNG,
        headers={"X-File-Name": "delete-me.png"},
    )
    assert res1.status_code == 201
    msg_id = res1.json()["id"]
    att1_url = res1.json()["attachments"][0]["url"]

    # 메시지 삭제 시 첨부도 목록에서 숨겨지고 다운로드 404
    del_res = client.delete(f"/api/messages/{msg_id}")
    assert del_res.status_code == 200
    assert del_res.json()["attachments"] == []
    assert client.get(att1_url).status_code == 404

    # 보존기간 만료 첨부 파일 자동 파기
    res2 = client.post(
        f"/api/channels/{ch_id}/attachments",
        content=TINY_PDF,
        headers={"X-File-Name": "old.pdf"},
    )
    assert res2.status_code == 201
    att2_id = res2.json()["attachments"][0]["id"]
    att2_url = res2.json()["attachments"][0]["url"]

    future = datetime.now(UTC) + timedelta(days=31)
    with db_session.session_scope() as session:
        report = purge_expired_attachments(
            session,
            storage_root=tmp_path / "chat_attachments",
            now=future,
        )
        assert report.deleted_assets == [att2_id]
        att_row = session.get(m.ChatAttachment, att2_id)
        assert att_row is not None and att_row.deleted_at is not None
        audit = session.scalar(
            select(m.AuditLog).where(m.AuditLog.action == "attachment_deleted")
        )
        assert audit is not None

    assert client.get(att2_url).status_code == 404
