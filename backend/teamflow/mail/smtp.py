"""SMTP 이메일 발송 (요구사항 정의서 §5 `PROJECT-002`).

## 설계 원칙

1. **설정되지 않았으면 거짓 성공을 돌려주지 않습니다.** `SMTP_HOST` 와
   `SMTP_FROM` 이 모두 있을 때만 발송하며, 없으면 `MailNotConfiguredError`
   를 던져 API 가 503 으로 정직하게 알립니다.
2. **헤더 주입(CRLF) 차단.** 수신자·제목에 개행 문자가 들어오면 거절합니다.
3. **사용자 열거(User Enumeration) 금지.** 호출 측은 수신 이메일이 이미
   가입된 계정인지 조회하거나 응답을 달리하지 않습니다.
"""

from __future__ import annotations

import re
import smtplib
import ssl
from email.message import EmailMessage

from teamflow.config import Settings

_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_CRLF_RE = re.compile(r"[\r\n]")
MAX_EMAIL_CHARS = 254


class MailError(RuntimeError):
    """이메일 발송 실패."""


class MailNotConfiguredError(MailError):
    """SMTP 설정이 비어 있어 발송할 수 없음."""


def is_smtp_configured(settings: Settings) -> bool:
    return bool((settings.smtp_host or "").strip() and (settings.smtp_from or "").strip())


def validate_email(raw: str) -> str:
    """이메일 주소 형식 및 CRLF 헤더 주입 검사."""
    if _CRLF_RE.search(raw or ""):
        raise ValueError("올바른 이메일 주소가 아닙니다")
    cleaned = (raw or "").strip()
    if not cleaned or len(cleaned) > MAX_EMAIL_CHARS or not _EMAIL_RE.match(cleaned):
        raise ValueError("올바른 이메일 주소를 입력해 주세요")
    return cleaned


def mask_email(email: str) -> str:
    """감사 로그용 마스킹 (`ab***@example.com`)."""
    local, _, domain = email.partition("@")
    prefix = local[:2] if len(local) >= 2 else local[:1]
    return f"{prefix}***@{domain}"


def send_email(
    settings: Settings,
    *,
    to_email: str,
    subject: str,
    body: str,
    timeout: float = 10.0,
) -> None:
    """SMTP 서버로 평문 메일을 전송한다."""
    if not is_smtp_configured(settings):
        raise MailNotConfiguredError(
            "이메일 발송 서버(SMTP)가 설정되지 않았습니다. "
            "위의 초대 코드를 복사해 직접 공유해 주세요."
        )
    recipient = validate_email(to_email)
    if _CRLF_RE.search(subject):
        raise ValueError("메일 제목에 줄바꿈을 넣을 수 없습니다")

    msg = EmailMessage()
    msg["From"] = (settings.smtp_from or "").strip()
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(body)

    host = (settings.smtp_host or "").strip()
    port = int(settings.smtp_port)
    user = (settings.smtp_user or "").strip()
    password = (settings.smtp_password or "").strip()

    tls_context = ssl.create_default_context()
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=timeout, context=tls_context) as server:
                if user and password:
                    server.login(user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as server:
                if settings.smtp_use_tls:
                    server.starttls(context=tls_context)
                if user and password:
                    server.login(user, password)
                server.send_message(msg)
    except (OSError, smtplib.SMTPException) as exc:
        raise MailError(
            "메일 서버(SMTP) 연결 또는 전송에 실패했습니다. 잠시 후 다시 시도해 주세요."
        ) from exc


def send_invite_email(
    settings: Settings,
    *,
    to_email: str,
    project_title: str,
    inviter_name: str,
    invite_code: str,
    join_url: str,
) -> None:
    """프로젝트 초대 안내 메일을 발송한다."""
    safe_title = _CRLF_RE.sub(" ", project_title).strip() or "TeamFlow 프로젝트"
    safe_inviter = _CRLF_RE.sub(" ", inviter_name).strip() or "팀원"
    subject = f"[TeamFlow AI] '{safe_title}' 프로젝트 초대"
    body = (
        f"{safe_inviter} 님이 TeamFlow AI의 '{safe_title}' 프로젝트에 초대했습니다.\n\n"
        f"- 초대 코드: {invite_code}\n"
        f"- 접속 주소: {join_url}\n\n"
        "로그인(또는 회원가입) 후 홈 화면의 '초대 코드로 참가'에 위 코드를 "
        "입력하면 팀에 합류할 수 있습니다.\n"
        "본인이 요청하지 않은 초대라면 이 메일을 무시해 주세요.\n"
    )
    send_email(settings, to_email=to_email, subject=subject, body=body)
