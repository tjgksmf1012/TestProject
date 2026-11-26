"""이메일 초대 및 SMTP 발송 (`PROJECT-002`) 테스트."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

from teamflow.config import Settings, get_settings
from teamflow.db import models as m
from teamflow.db import session as db_session
from teamflow.db.vocab import ProjectRole
from teamflow.mail import smtp as mail_smtp
from teamflow.projects import invites
from teamflow.services import auth_service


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


def _make_client(tmp_path: Path, **overrides) -> Iterator[TestClient]:
    from teamflow.api.main import app

    cfg = Settings(
        environment="test",
        github_webhook_secret="test-secret",
        database_url="sqlite://",
        audio_storage_root=tmp_path / "audio",
        **overrides,
    )
    app.dependency_overrides[get_settings] = lambda: cfg
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def team(engine) -> dict:
    now = datetime(2026, 9, 1, 10, 0, tzinfo=UTC)
    with db_session.session_scope() as session:
        owner = m.User(name="김민수", email="owner@example.com")
        member = m.User(name="이하늘", email="member@example.com")
        outsider = m.User(name="박지원", email="existing@example.com")
        session.add_all([owner, member, outsider])
        session.flush()

        project = m.Project(
            title="TeamFlow 캡스톤",
            started_at=now,
            invite_code=invites.generate_code(),
        )
        session.add(project)
        session.flush()
        session.add(
            m.Member(
                project_id=project.id,
                user_id=owner.id,
                project_role=str(ProjectRole.OWNER),
                role_shares={},
            )
        )
        session.add(
            m.Member(
                project_id=project.id,
                user_id=member.id,
                project_role=str(ProjectRole.MEMBER),
                role_shares={},
            )
        )
        return {
            "project_id": project.id,
            "invite_code": invites.format_code(project.invite_code or ""),
            "owner": owner.id,
            "member": member.id,
            "outsider": outsider.id,
        }


def _login(client: TestClient, user_id: int) -> None:
    with db_session.session_scope() as session:
        token, _ = auth_service.issue_session(session, user_id=user_id)
    client.cookies.set(auth_service.COOKIE_NAME, token)


def test_email_validation_rejects_crlf_injection():
    assert mail_smtp.validate_email("user@example.com") == "user@example.com"
    with pytest.raises(ValueError):
        mail_smtp.validate_email("victim@example.com\r\nBcc: attacker@example.com")
    with pytest.raises(ValueError):
        mail_smtp.validate_email("not-an-email")


def test_email_invite_returns_503_when_smtp_not_configured(
    engine, team: dict, tmp_path: Path
):
    for client in _make_client(tmp_path):
        _login(client, team["owner"])
        res = client.post(
            f"/api/projects/{team['project_id']}/invite/email",
            json={"email": "new@example.com"},
        )
        assert res.status_code == 503
        assert "SMTP" in res.json()["detail"]


def test_email_invite_sends_without_user_enumeration_and_enforces_admin_role(
    engine, team: dict, tmp_path: Path
):
    smtp_mock = MagicMock()
    smtp_ctx = MagicMock()
    smtp_ctx.__enter__.return_value = smtp_mock

    with patch("smtplib.SMTP", return_value=smtp_ctx):
        for client in _make_client(
            tmp_path,
            smtp_host="smtp.example.com",
            smtp_port=587,
            smtp_from="noreply@teamflow.local",
            smtp_use_tls=True,
            app_public_url="https://teamflow-ai.stream",
        ):
            # 일반 팀원은 발송 불가 (403)
            _login(client, team["member"])
            denied = client.post(
                f"/api/projects/{team['project_id']}/invite/email",
                json={"email": "someone@example.com"},
            )
            assert denied.status_code == 403

            # 소유자는 발송 가능 — 기존 가입자·기존 팀원·미가입자 응답이 완전히 동일해야 함
            _login(client, team["owner"])
            responses = []
            for target_email in (
                "existing@example.com",
                "member@example.com",
                "never-registered@example.com",
            ):
                res = client.post(
                    f"/api/projects/{team['project_id']}/invite/email",
                    json={"email": target_email},
                )
                assert res.status_code == 200, res.text
                responses.append(res.json())

            assert responses[0] == responses[1] == responses[2]
            assert responses[0]["sent"] is True
            assert smtp_mock.send_message.call_count == 3

            # 전송된 메일 본문에 초대 코드와 프로젝트 이름이 포함됨
            sent_msg = smtp_mock.send_message.call_args_list[0].args[0]
            assert team["invite_code"] in sent_msg.get_content()
            assert "TeamFlow 캡스톤" in sent_msg["Subject"]
            assert "https://teamflow-ai.stream/app" in sent_msg.get_content()

            # 감사 로그에는 마스킹된 주소만 기록됨
            with db_session.session_scope() as session:
                logs = session.scalars(
                    select(m.AuditLog).where(m.AuditLog.action == "member_invited")
                ).all()
                assert len(logs) == 3
                assert "***@" in logs[0].after["recipient"]
