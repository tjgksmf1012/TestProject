"""FastAPI 애플리케이션.

docs/03-시스템-아키텍처.md §1 — Spring Boot 없이 FastAPI 단일 백엔드.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import os
import re
import threading
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, unquote, urlparse
from uuid import uuid4

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, PlainSerializer, field_validator
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Session

from teamflow import calendar_ics
from teamflow.audio.chunk_store import ChunkStore
from teamflow.auth import passwords
from teamflow.call import rooms as call_rooms
from teamflow.call import signaling as call_signaling_module
from teamflow.chat import attachments as chat_attachments
from teamflow.chat import hub as chat_hub
from teamflow.clock import as_utc, local_date
from teamflow.config import Settings, get_settings, safe_dump
from teamflow.db import live, vocab
from teamflow.db import models as m
from teamflow.db import session as db_session
from teamflow.db.session import get_db
from teamflow.github import backfill as gh_backfill
from teamflow.github import connection as gh_connection
from teamflow.github import linking as gh_linking
from teamflow.github import webhook as gh
from teamflow.github.client import credentials_present
from teamflow.jobs import retention
from teamflow.logging_config import configure_logging
from teamflow.mail import smtp as mail_smtp
from teamflow.meeting import highlights as meeting_highlights
from teamflow.meeting import speaking
from teamflow.meeting.approval import ApprovalRequest
from teamflow.projects import invites, permissions
from teamflow.services import (
    activity_service,
    approval_service,
    auth_service,
    calendar_service,
    channel_service,
    github_connection_service,
    github_feed_service,
    inefficiency_service,
    meeting_contribution_service,
    message_service,
    notification_service,
    progress_service,
    recording_service,
    report_service,
    risk_service,
    search_service,
    task_link_service,
    task_service,
    trend_service,
)
from teamflow.tasks import dispatch
from teamflow.users import presence

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    """서버가 실제로 뜰 때 로깅을 설정한다.

    import 시점이 아니라 여기서 하는 이유: 이 모듈을 import 하는 것만으로
    프로세스 전체의 로깅을 갈아엎으면, 이 앱을 라이브러리처럼 가져다 쓰는
    쪽(테스트·스크립트)의 로깅까지 우리 마음대로 바꾸게 된다.

    uvicorn 은 자기 로깅 설정을 **먼저** 적용하고 그 다음에 lifespan 을
    돌린다. 그래서 여기서 덮어써야 우리 형식이 남는다.
    """
    configure_logging()
    settings = get_settings()
    logger.info(
        "TeamFlow API 시작 — env=%s asr=%s llm=%s",
        settings.environment,
        settings.asr_backend,
        settings.llm_backend,
    )
    # ⚠️ 화면이 없으면 **여기서** 말한다.
    #
    # `_mount_frontend` 는 import 시점에 돌고, 로깅은 방금 위에서야
    # 설정된다. 그래서 거기서 찍은 안내는 `logging.lastResort`(WARNING)
    # 에 걸려 사라졌다 — 즉 컨테이너에서 모든 화면이 404 인데 그 사실을
    # 알리는 유일한 로그가 버려지고 있었다.
    if FRONTEND_DIR is None:
        logger.warning(
            "정적 파일 디렉터리가 없어 화면을 서빙하지 않습니다: %s — "
            "이 서버로 열면 모든 화면이 404 입니다",
            FRONTEND_EXPECTED_AT,
        )
    pubsub_bus = None
    if settings.redis_pubsub_enabled:
        from teamflow.storage.pubsub import RedisPubSubBus

        pubsub_bus = RedisPubSubBus(settings.redis_url)
        try:
            await chat_hub.hub.attach_bus(pubsub_bus)
            await call_rooms.rooms.attach_bus(pubsub_bus)
            logger.info("멀티 인스턴스 Redis Pub/Sub 중계를 활성화했습니다")
        except Exception as exc:
            logger.warning("Redis Pub/Sub 연결 실패 — 단일 프로세스 모드로 계속합니다: %s", exc)
            await chat_hub.hub.detach_bus()
            await call_rooms.rooms.detach_bus()
            await pubsub_bus.close()
            pubsub_bus = None
    try:
        yield
    finally:
        if pubsub_bus is not None:
            await chat_hub.hub.detach_bus()
            await call_rooms.rooms.detach_bus()
            await pubsub_bus.close()


_INITIAL_PROD = get_settings().is_production
app = FastAPI(
    title="TeamFlow AI",
    description="회의에서 나온 결정을 실제 업무와 코드 활동까지 연결한다",
    version="0.1.0",
    lifespan=lifespan,
    docs_url=None if _INITIAL_PROD else "/docs",
    redoc_url=None if _INITIAL_PROD else "/redoc",
    openapi_url=None if _INITIAL_PROD else "/openapi.json",
)


# ══════════════════════════════════════════════════════════════
# 압축 — 화면이 뜨기까지 사람이 흰 화면을 보는 시간
# ══════════════════════════════════════════════════════════════
#
# 이 서버는 화면도 같이 내줍니다(같은 오리진). 그런데 SPA 번들을 **압축
# 없이** 보내고 있었습니다:
#
#     GET /app/assets/index-*.js  →  content-length: 526215   (압축 없음)
#     같은 파일을 gzip 하면            161KB
#
# 재 봤습니다 — 400kbps 회선에서 캐시를 비우고 처음 열면 **6초가 넘게 흰
# 화면**이었습니다. 졸업작품 시연은 터널이나 학교 와이파이로 열립니다.
#
# ⚠️ `compresslevel` 은 9 가 아니라 6 입니다. 정적 파일은 **요청마다 다시
#    압축**되므로(앞에 프록시가 없습니다) 9 는 매 요청 CPU 를 태우는데,
#    줄어드는 양은 6 과 몇 % 차이입니다. nginx 기본값도 이 근처입니다.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)


def _as_utc(value: datetime) -> str:
    """응답에 나가는 시각은 **언제나 UTC 임을 글자로 말합니다** (결함 246).

    ## 왜 필요한가

    저장은 UTC 입니다(`datetime.now(UTC)`). 그런데 **SQLite 는 시간대를
    돌려주지 않습니다** — `DateTime(timezone=True)` 라고 적어도 naive 로
    돌아옵니다. 그대로 내보내면 이런 글자가 나갑니다:

        "started_at": "2026-09-08T10:00:00"      ← 표시 없음
        "computed_at": "2026-08-21T00:10:07Z"    ← 표시 있음

    한 API 안에 규약이 둘입니다. 그리고 **표시 없는 쪽을 브라우저는 자기
    시간대로 읽습니다**(JS 사양) — 서울 사람과 뉴욕 사람이 같은 회의를
    다른 순간으로 봅니다. 자정 근처면 **날짜까지** 갈라집니다.

    ⚠️ 지어내지 않습니다. 시간대가 붙어 있으면 그대로 두고, **없을 때만**
    "이건 UTC 다" 를 붙입니다 — 저장이 UTC 라는 것은 이 저장소의 규약이고
    `datetime.now(UTC)` 가 그 증거입니다.
    """
    at = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return at.astimezone(UTC).isoformat().replace("+00:00", "Z")


#: 응답에 나가는 시각. `datetime` 대신 이걸 씁니다.
UtcDatetime = Annotated[
    datetime, PlainSerializer(_as_utc, return_type=str, when_used="json")
]


class _NoCompressionForAudio:
    """⚠️ **소리는 압축하지 않습니다.**

    webm 은 이미 압축된 형식이라 gzip 이 줄이는 양이 0에 가깝습니다. 그런데
    회의 한 시간짜리 트랙은 수십 MB 이고, 그걸 매 재생마다 다시 압축하면
    **재생이 끊깁니다** — 아무것도 얻지 못하면서.

    끄는 방법으로 응답에 `Content-Encoding: identity` 를 적는 길도 있지만,
    그 값은 규격이 쓰지 말라고 한 값입니다(RFC 9110 §8.4.1). 대신 **요청이
    gzip 을 받겠다고 말하지 않게** 합니다 — 그러면 `GZipMiddleware` 가
    스스로 지나갑니다.

    ⚠️ 이 미들웨어는 `GZipMiddleware` **바깥**에 있어야 합니다. Starlette 은
    나중에 더한 것이 바깥이므로 **아래에 더합니다.** 순서가 뒤집히면 이미
    압축을 결정한 뒤라 아무 일도 안 일어납니다.
    """

    #: 소리를 흘리는 자리 및 이미 압축된 정적 자산(Brotli woff2·이미지 등).
    AUDIO = re.compile(r"^/api/meetings/\d+/tracks/\d+/audio")
    PRECOMPRESSED = re.compile(r"\.(?:woff2|png|jpe?g|webp|gif|ico)$", re.IGNORECASE)

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if path and (self.AUDIO.match(path) or self.PRECOMPRESSED.search(path)):
            scope = dict(scope)
            scope["headers"] = [
                (k, v) for (k, v) in scope["headers"] if k.lower() != b"accept-encoding"
            ]
        await self.app(scope, receive, send)


app.add_middleware(_NoCompressionForAudio)


@app.exception_handler(OverflowError)
@app.exception_handler(DataError)
async def _handle_db_data_overflow(_request: Request, _exc: Exception) -> JSONResponse:
    """2^63 이상 정수 ID 나 잘못된 DB 데이터 형식이 500 으로 새는 것을 차단한다 (BE-LOGIC-03)."""
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={"detail": "요청 값이 올바른 범위를 벗어났습니다"},
    )

# ══════════════════════════════════════════════════════════════
# 전역 HTTP 보안 헤더 미들웨어
# ══════════════════════════════════════════════════════════════
#
# SPA(`/app/`)가 동일 오리진 iframe(`/call.html?embedded=1`, `/index.html?embedded=1`)을
# 임베드하고 WebRTC·MediaDevices·Blob·Google OAuth 를 사용하는 구조를 유지하면서
# 클릭재킹·MIME 스니핑·인라인 스크립트 XSS·권한 오남용을 차단한다.
_DEFAULT_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "frame-src 'self'; "
    "frame-ancestors 'self'; "
    "worker-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)
_PERMISSIONS_POLICY = "camera=(self), microphone=(self), display-capture=(self), geolocation=()"


class _SecurityHeadersMiddleware:
    """모든 HTTP 응답에 기본 보안 헤더를 보강한다 (이미 더 엄격한 헤더가 있으면 유지)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        req_headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        forwarded_proto = req_headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        is_https = (
            scope.get("scheme") == "https"
            or forwarded_proto == "https"
            or get_settings().is_production
        )

        async def _send_with_security_headers(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {k.lower() for k, _ in headers}
                defaults: list[tuple[bytes, bytes]] = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"SAMEORIGIN"),
                    (b"referrer-policy", b"strict-origin-when-cross-origin"),
                    (b"permissions-policy", _PERMISSIONS_POLICY.encode("ascii")),
                    (b"content-security-policy", _DEFAULT_CSP.encode("ascii")),
                ]
                if is_https:
                    defaults.append(
                        (b"strict-transport-security", b"max-age=63072000; includeSubDomains")
                    )
                for key, value in defaults:
                    if key not in present:
                        headers.append((key, value))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send_with_security_headers)


app.add_middleware(_SecurityHeadersMiddleware)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _sanitize_log_text(raw: str, *, allow_newlines: bool = False) -> str:
    cleaned = _ANSI_ESCAPE_RE.sub("", raw)
    if allow_newlines:
        cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", cleaned)
    return _CONTROL_CHAR_RE.sub(" ", cleaned)


def _client_ip(request: Request) -> str:
    """Cloudflare 신뢰 프록시 환경에서만 프록시 IP 헤더를 신뢰한다 (BE-SEC-02)."""
    if os.environ.get("TRUST_CF_PROXY") == "1":
        raw = (request.headers.get("cf-connecting-ip") or "").split(",")[0].strip()
        if raw:
            return raw
    return request.client.host if request.client else "unknown"


def _valid_ip_or_none(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        return str(ipaddress.ip_address(raw.strip()))
    except ValueError:
        return None


async def _read_bounded_body(
    request: Request,
    max_bytes: int,
    *,
    too_large_detail: str,
    status_code: int = status.HTTP_413_CONTENT_TOO_LARGE,
) -> bytes:
    """상한을 초과하는 요청 본문을 메모리에 쌓기 전에 즉시 차단한다."""
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > max_bytes:
        raise HTTPException(status_code, too_large_detail)
    chunks: list[bytes] = []
    total = 0
    async for part in request.stream():
        total += len(part)
        if total > max_bytes:
            raise HTTPException(status_code, too_large_detail)
        chunks.append(part)
    return b"".join(chunks)


def _verify_ws_origin(websocket: WebSocket, settings: Settings) -> bool:
    """Cross-Site WebSocket Hijacking(CSWSH) 방어용 Origin(scheme+host) 검증."""
    origin = websocket.headers.get("origin")
    if not origin:
        # 브라우저는 RFC 6455 에 따라 항상 Origin 을 보낸다. 비브라우저/테스트 호환 유지.
        return True
    parsed = urlparse(origin.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    if settings.is_production and parsed.scheme != "https":
        return False
    allowed_hosts: set[str] = set()
    req_host = (websocket.headers.get("host") or websocket.url.netloc or "").strip().lower()
    if req_host:
        allowed_hosts.add(req_host)
    pub = urlparse(settings.app_public_url)
    pub_host = pub.netloc.strip().lower()
    if pub_host and not (
        settings.is_production and pub_host.startswith(("127.0.0.1", "localhost"))
    ):
        allowed_hosts.add(pub_host)
    return parsed.netloc.lower() in allowed_hosts


_RATE_LIMIT_LOCK = threading.Lock()
_ACTION_RATE_WINDOWS: dict[str, list[float]] = {}
_REDIS_RATE_LUA = (
    "local c = redis.call('INCR', KEYS[1]) "
    "if c == 1 or redis.call('TTL', KEYS[1]) == -1 then "
    "  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1])) "
    "end "
    "return c"
)


def _enforce_rate_limit(
    *,
    bucket: str,
    key: str,
    limit: int,
    window_sec: float,
    settings: Settings,
    detail: str,
) -> None:
    """Redis(원자적 Lua 분산) 우선, 미연결 시 스레드 안전 인메모리 슬라이딩 윈도우 레이트 리밋."""
    if settings.environment == "test" and key in ("testclient", "unknown"):
        return
    redis_key = f"rate:{bucket}:{key}"
    try:
        redis = progress_service.progress_client(settings.redis_url)
        if redis is not None:
            if hasattr(redis, "eval"):
                count = int(redis.eval(_REDIS_RATE_LUA, 1, redis_key, int(window_sec)))
            else:
                count = int(redis.incr(redis_key))
                if count == 1:
                    redis.expire(redis_key, int(window_sec))
            if count > limit:
                raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail)
            return
    except HTTPException:
        raise
    except Exception:
        progress_service.mark_redis_failed(settings.redis_url)

    now_mono = time.monotonic()
    mem_key = f"{bucket}:{key}"
    with _RATE_LIMIT_LOCK:
        if len(_ACTION_RATE_WINDOWS) > 4000:
            expired = [
                k
                for k, ts in _ACTION_RATE_WINDOWS.items()
                if not ts or (now_mono - ts[-1] >= window_sec)
            ]
            for k in expired:
                _ACTION_RATE_WINDOWS.pop(k, None)
        recent = [t for t in _ACTION_RATE_WINDOWS.get(mem_key, []) if now_mono - t < window_sec]
        if len(recent) >= limit:
            _ACTION_RATE_WINDOWS[mem_key] = recent
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail)
        recent.append(now_mono)
        _ACTION_RATE_WINDOWS[mem_key] = recent

DbSession = Annotated[Session, Depends(get_db)]
AppSettings = Annotated[Settings, Depends(get_settings)]


# ══════════════════════════════════════════════════════════════
# 헬스체크
# ══════════════════════════════════════════════════════════════


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    """브라우저 기본 /favicon.ico 요청 시 404 콘솔 오류 방지."""
    icon_svg = FRONTEND_EXPECTED_AT / "icon.svg"
    if icon_svg.is_file():
        return Response(
            content=icon_svg.read_bytes(),
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    return Response(status_code=204)


@app.get("/health")
def health(session: DbSession, settings: AppSettings) -> dict[str, Any]:
    # safe_dump 를 쓴다 — 시크릿이 헬스체크로 새는 사고가 흔하다.
    # DB 연결 가능 여부도 가볍게(SELECT 1) 점검해 손상/잠금 시 조기 탐지한다 (QA-P2-12).
    from sqlalchemy import text as sql_text

    try:
        session.execute(sql_text("SELECT 1"))
    except Exception as exc:
        logger.error("헬스체크 DB 프로브 실패: %s", exc)
        raise HTTPException(status_code=503, detail="데이터베이스에 연결할 수 없습니다") from exc
    return {"status": "ok", "db": "ok", **safe_dump(settings)}


# ══════════════════════════════════════════════════════════════
# 브라우저에서 난 일 — 서버 로그가 볼 수 없는 절반
# ══════════════════════════════════════════════════════════════
#
# `uvicorn.access` 는 요청만 남긴다. 화면이 렌더 중에 터지면 **요청은
# 200 이고 로그는 조용하다.** 베타 체험에서 실제로 확인했다 — 화면 하나를
# 터뜨렸더니 사람은 영문 스택을 봤고 서버 로그에는 한 줄도 안 남았다.
#
# ⚠️ **인증을 걸지 않는다.** 로그인 화면에서 터진 것이 가장 알고 싶은
#    것인데, 인증을 걸면 그건 영영 안 들어온다.
#
# ⚠️ 그래서 **양을 막는다.** 인증이 없는 자리는 로그를 채우는 자리가 될 수
#    있다. 렌더 루프 하나면 초당 수백 번이 들어온다. 길이는 스키마가,
#    빈도는 아래 토큰 통이 막는다. 넘치면 조용히 204 를 준다 — 429 를
#    주면 화면이 그걸 또 오류로 보고하려 든다.


class ClientErrorIn(BaseModel):
    """화면이 보내는 것. **사람이 친 글자는 없다** (docs/07 P4).

    상한은 `frontend/src/lib/diag/report.ts` 의 `MAX_*` 와 같아야 한다 —
    다르면 화면은 보냈다고 믿는데 서버가 422 로 버린다.
    """

    kind: str = Field(max_length=40)
    message: str = Field(max_length=500)
    stack: str | None = Field(default=None, max_length=4000)
    #: `?…`·`#…` 를 뗀 경로만. 떼는 것은 화면이 한다.
    route: str = Field(max_length=200)


#: 분당 몇 줄까지 받아 줄 것인가. 사람 한 명이 화면을 열다 터지는 것은
#: 분당 한둘이다. 60 은 "고장 난 화면 하나가 계속 터지는 것" 까지는
#: 남기고, 그 이상은 같은 줄의 반복이라 버려도 잃는 것이 없다.
_CLIENT_ERROR_PER_MINUTE = 60
_client_error_lock = threading.Lock()
_client_error_window: deque[float] = deque()


def _validate_non_blank_text(v: str, *, field_label: str = "입력값") -> str:
    if "\x00" in v:
        raise ValueError(f"{field_label}에 제어 문자(NUL)를 포함할 수 없습니다")
    cleaned = v.strip()
    if not cleaned:
        raise ValueError(f"{field_label}은 공백만으로 채울 수 없습니다")
    return cleaned


@app.post("/api/client-errors", status_code=status.HTTP_204_NO_CONTENT)
def report_client_error(payload: ClientErrorIn) -> Response:
    now = time.monotonic()
    cutoff = now - 60.0
    allow_log = False
    with _client_error_lock:
        while _client_error_window and _client_error_window[0] < cutoff:
            _client_error_window.popleft()
        if len(_client_error_window) < _CLIENT_ERROR_PER_MINUTE:
            _client_error_window.append(now)
            allow_log = True
    if allow_log:
        # ⚠️ WARNING 이다. INFO 면 요청 로그에 묻히고, ERROR 면 서버가
        #    고장 난 것처럼 보인다 — 고장 난 것은 화면이다.
        # CWE-117 로그 인젝션 방어: 단일행 필드의 CR/LF/제어문자 및 ANSI 이스케이프 제거.
        safe_kind = _sanitize_log_text(payload.kind)
        safe_route = _sanitize_log_text(payload.route)
        safe_message = _sanitize_log_text(payload.message)
        safe_stack = (
            _sanitize_log_text(payload.stack, allow_newlines=True)
            if payload.stack
            else ""
        )
        logger.warning(
            "client %s at %s: %s%s",
            safe_kind,
            safe_route,
            safe_message,
            f"\n{safe_stack}" if safe_stack else "",
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ══════════════════════════════════════════════════════════════
# 시각 동기화
# ══════════════════════════════════════════════════════════════
#
# 멀티트랙 녹음은 팀원 각자의 폰이 개별 트랙을 만든다. 기기 시계가 서로
# 다르면 트랙 정렬이 GCC-PHAT 탐색창(±500ms) 밖으로 나가 정렬 자체가 실패한다.
#
# NTP 와 같은 방식으로 왕복을 재려면 서버가 **받은 시각과 보낸 시각**을
# 둘 다 알려줘야 한다. 그래야 클라이언트가 서버 처리 시간을 왕복에서 빼고
# 순수 네트워크 지연만 남길 수 있다.
#   → frontend/src/lib/recording/clock.ts


class ServerTime(BaseModel):
    """epoch 밀리초. 클라이언트는 이 둘로 오차 상한을 계산한다."""

    t1: int = Field(description="서버가 요청을 받은 시각")
    t2: int = Field(description="서버가 응답을 보낸 시각")


@app.get("/api/time", response_model=ServerTime)
def server_time(response: Response) -> ServerTime:
    t1 = time.time_ns() // 1_000_000
    # 여기서 아무것도 하지 않는 게 중요하다. DB 를 건드리거나 로그를 쓰면
    # 그 시간이 t2-t1 로 잡히고, 지연이 큰 표본으로 보여 버려진다.
    t2 = time.time_ns() // 1_000_000
    # 캐시되면 동기화가 통째로 무의미해진다. 프록시가 끼어도 막는다.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return ServerTime(t1=t1, t2=t2)


# ══════════════════════════════════════════════════════════════
# 인증
# ══════════════════════════════════════════════════════════════
#
# 이 구간이 생기기 전까지 서버는 **요청 본문에 적힌 `user_id` 를 그대로
# 믿었습니다.** 누구나 남의 번호를 적어 동의를 제출하고, 남의 트랙에
# 오디오를 올리고, 남의 이름으로 업무를 승인할 수 있었습니다. 기여도를
# 산정하는 시스템에서 그건 기능 하나가 빠진 게 아니라 **산출물 전체가
# 근거를 잃는** 문제입니다.
#
# 범위는 최소입니다 — 이메일·비밀번호 로그인과 세션 쿠키까지. 비밀번호
# 재설정·이메일 인증·OAuth·권한 등급은 넣지 않았습니다.


class SignupIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(max_length=1024)


class LoginIn(BaseModel):
    email: str = Field(max_length=255)
    password: str = Field(max_length=1024)


class MeOut(BaseModel):
    user_id: int
    name: str
    email: str
    #: 자기소개 (`USER-004`). 없으면 None — 화면이 "아직 안 적음" 으로 그립니다.
    bio: str | None = None
    #: 프로필 이미지 (`USER-004`) — `data:image/png;base64,…` 그대로.
    #: 파일이 아니라 이 응답에 실려 나갑니다 — 내려받기 문이 따로 없습니다.
    avatar: str | None = None


def _me_out(user: m.User) -> MeOut:
    """`MeOut` 을 만드는 자리는 여기 하나입니다.

    가입·로그인·조회 세 곳이 손으로 따로 만들면 칸을 더할 때마다
    한 곳이 빠집니다 — 두 벌이 있으면 한쪽만 고쳐지는 그 모양입니다.
    """
    return MeOut(
        user_id=user.id, name=user.name, email=user.email, bio=user.bio, avatar=user.avatar
    )


def should_mark_cookie_secure(
    *, is_production: bool, scheme: str, forwarded_proto: str | None
) -> bool:
    """세션 쿠키에 `Secure` 를 붙일 것인가.

    ⚠️ 예전에는 `settings.is_production` 하나만 봤습니다. 그런데 **그
    "운영" 을 만드는 방법이 저장소에 없었습니다** — `.env.example` 은
    `ENVIRONMENT=development` 로 고정이고 docker-compose 도 덮어쓰지
    않습니다. 즉 이 코드가 실제로 뜨는 모든 경우에 `Secure` 가 빠졌고,
    14일짜리 세션 토큰이 평문으로 나갈 수 있었습니다. `httponly` 로 XSS
    를 막아 둔 바로 그 토큰인데 전송 구간만 벗겨져 있었습니다.

    설정값 하나에 안전이 걸려 있고 그 값을 켜는 경로가 없으면, 그건
    안전장치가 아니라 장식입니다. 그래서 **실제 연결을 봅니다.**

    이 프로젝트의 배포는 Cloudflare Tunnel 이라 앱이 보는 스킴은 http
    입니다. 터널이 붙여 주는 `X-Forwarded-Proto` 가 진짜 스킴입니다.
    그 헤더를 믿어도 되는 이유: 공격자가 헤더를 넣어도 결과는 쿠키가
    **더** 엄격해지는 것뿐입니다(브라우저가 http 로는 안 보냄). 반대로
    느슨해지게 만들 수는 없습니다 — 진짜 HTTPS 면 프록시가 이 헤더를
    자기 값으로 덮어씁니다.

    localhost 개발에서는 붙이지 않습니다. 붙이면 http 라 브라우저가
    쿠키를 아예 저장하지 않아 로그인이 안 됩니다.
    """
    if is_production:
        return True
    if scheme == "https":
        return True
    if forwarded_proto:
        # `X-Forwarded-Proto: https, http` 처럼 여러 개가 올 수 있다.
        # 클라이언트에 가장 가까운 것이 맨 앞이다.
        return forwarded_proto.split(",")[0].strip().lower() == "https"
    return False


def _set_session_cookie(
    response: Response, token: str, settings: Settings, request: Request | None = None
) -> None:
    response.set_cookie(
        auth_service.COOKIE_NAME,
        token,
        max_age=auth_service.SESSION_DAYS * 24 * 3600,
        # httponly: 스크립트가 토큰을 읽지 못하게 합니다. 이 앱은 회의
        # 발화에서 뽑은 LLM 출력을 화면에 그리므로, XSS 가 하나라도 남아
        # 있으면 토큰이 곧바로 새어 나갑니다.
        httponly=True,
        # samesite=lax: 다른 사이트에서 온 POST 에는 쿠키가 실리지 않습니다.
        # 이 앱은 API 와 화면이 같은 오리진이라 이것으로 CSRF 가 막힙니다.
        samesite="lax",
        secure=should_mark_cookie_secure(
            is_production=settings.is_production,
            scheme=request.url.scheme if request else "http",
            forwarded_proto=(
                request.headers.get("x-forwarded-proto") if request else None
            ),
        ),
        path="/",
    )


@app.post("/api/auth/signup", response_model=MeOut, status_code=status.HTTP_201_CREATED)
def signup(
    payload: SignupIn,
    request: Request,
    response: Response,
    session: DbSession,
    settings: AppSettings,
) -> MeOut:
    """가입하고 곧바로 로그인 상태가 됩니다."""
    _enforce_rate_limit(
        bucket="signup",
        key=_client_ip(request),
        limit=15,
        window_sec=60.0,
        settings=settings,
        detail="가입 시도가 너무 많습니다 — 잠시 뒤 다시 시도해 주세요",
    )
    try:
        user = auth_service.register(
            session, name=payload.name, email=payload.email, password=payload.password
        )
    except auth_service.EmailTaken as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except passwords.WeakPassword as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    # 기존 브라우저에 다른 세션 쿠키가 있었다면 즉시 폐기한다.
    prior_cookie = request.cookies.get(auth_service.COOKIE_NAME)
    if prior_cookie:
        auth_service.revoke(session, prior_cookie)
    token, _ = auth_service.issue_session(
        session, user_id=user.id, user_agent=request.headers.get("user-agent")
    )
    _set_session_cookie(response, token, settings, request)
    return _me_out(user)


_LOGIN_WINDOW_SEC = 60.0
_LOGIN_MAX_IP_ATTEMPTS = 30
_LOGIN_MAX_EMAIL_ATTEMPTS = 10
_LOGIN_IP_FAILURES: dict[str, list[float]] = {}
_LOGIN_EMAIL_FAILURES: dict[str, list[float]] = {}


def _prune_expired_failures(store: dict[str, list[float]], now_mono: float) -> None:
    expired = [
        k for k, ts in store.items() if not ts or (now_mono - ts[-1] >= _LOGIN_WINDOW_SEC)
    ]
    for k in expired:
        store.pop(k, None)


def _check_login_rate_limit(client_host: str, email: str, settings: AppSettings) -> None:
    pair_key = f"{client_host}:{email}"
    # 1. Redis 분산 검사 (타인 이메일 잠금 DoS 방지를 위해 IP+이메일 복합 키 사용)
    try:
        redis = progress_service.progress_client(settings.redis_url)
        if redis is not None:
            ip_count = int(redis.get(f"rate:login:ip:{client_host}") or 0)
            email_count = int(redis.get(f"rate:login:pair:{pair_key}") or 0)
            if ip_count >= _LOGIN_MAX_IP_ATTEMPTS or email_count >= _LOGIN_MAX_EMAIL_ATTEMPTS:
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "로그인 시도가 너무 많습니다 — 잠시 뒤 다시 시도해 주세요",
                )
            return
    except HTTPException:
        raise
    except Exception:
        progress_service.mark_redis_failed(settings.redis_url)

    # 2. Redis 부재 시 스레드 안전 슬라이딩 윈도우 인메모리 폴백
    now_mono = time.monotonic()
    with _RATE_LIMIT_LOCK:
        if len(_LOGIN_IP_FAILURES) > 2000:
            _prune_expired_failures(_LOGIN_IP_FAILURES, now_mono)
        if len(_LOGIN_EMAIL_FAILURES) > 2000:
            _prune_expired_failures(_LOGIN_EMAIL_FAILURES, now_mono)

        ip_recent = [
            t for t in _LOGIN_IP_FAILURES.get(client_host, []) if now_mono - t < _LOGIN_WINDOW_SEC
        ]
        email_recent = [
            t for t in _LOGIN_EMAIL_FAILURES.get(pair_key, []) if now_mono - t < _LOGIN_WINDOW_SEC
        ]
        if (
            len(ip_recent) >= _LOGIN_MAX_IP_ATTEMPTS
            or len(email_recent) >= _LOGIN_MAX_EMAIL_ATTEMPTS
        ):
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "로그인 시도가 너무 많습니다 — 잠시 뒤 다시 시도해 주세요",
            )


def _record_login_failure(client_host: str, email: str, settings: AppSettings) -> None:
    pair_key = f"{client_host}:{email}"
    try:
        redis = progress_service.progress_client(settings.redis_url)
        if redis is not None:
            ip_key = f"rate:login:ip:{client_host}"
            email_key = f"rate:login:pair:{pair_key}"
            if hasattr(redis, "eval"):
                redis.eval(_REDIS_RATE_LUA, 1, ip_key, int(_LOGIN_WINDOW_SEC))
                redis.eval(_REDIS_RATE_LUA, 1, email_key, int(_LOGIN_WINDOW_SEC))
            else:
                if int(redis.incr(ip_key)) == 1:
                    redis.expire(ip_key, int(_LOGIN_WINDOW_SEC))
                if int(redis.incr(email_key)) == 1:
                    redis.expire(email_key, int(_LOGIN_WINDOW_SEC))
    except Exception:
        progress_service.mark_redis_failed(settings.redis_url)

    now_mono = time.monotonic()
    with _RATE_LIMIT_LOCK:
        ip_list = [
            t for t in _LOGIN_IP_FAILURES.get(client_host, []) if now_mono - t < _LOGIN_WINDOW_SEC
        ]
        ip_list.append(now_mono)
        _LOGIN_IP_FAILURES[client_host] = ip_list

        email_list = [
            t for t in _LOGIN_EMAIL_FAILURES.get(pair_key, []) if now_mono - t < _LOGIN_WINDOW_SEC
        ]
        email_list.append(now_mono)
        _LOGIN_EMAIL_FAILURES[pair_key] = email_list


def _clear_login_failure(email: str, settings: AppSettings, client_host: str = "") -> None:
    pair_key = f"{client_host}:{email}" if client_host else email
    try:
        redis = progress_service.progress_client(settings.redis_url)
        if redis is not None:
            redis.delete(f"rate:login:pair:{pair_key}")
            redis.delete(f"rate:login:email:{email}")
    except Exception:
        progress_service.mark_redis_failed(settings.redis_url)
    with _RATE_LIMIT_LOCK:
        _LOGIN_EMAIL_FAILURES.pop(pair_key, None)
        _LOGIN_EMAIL_FAILURES.pop(email, None)


@app.post("/api/auth/login", response_model=MeOut)
def login(
    payload: LoginIn,
    request: Request,
    response: Response,
    session: DbSession,
    settings: AppSettings,
) -> MeOut:
    client_host = _client_ip(request)
    normalized_email = payload.email.strip().lower()
    _check_login_rate_limit(client_host, normalized_email, settings)

    try:
        user = auth_service.authenticate(
            session, email=payload.email, password=payload.password
        )
    except auth_service.AuthError as exc:
        _record_login_failure(client_host, normalized_email, settings)
        # 이메일이 없는 것과 비밀번호가 틀린 것을 **같은 문구**로 답합니다.
        # 구분해 주면 누가 가입돼 있는지 알아낼 수 있습니다.
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc

    _clear_login_failure(normalized_email, settings, client_host=client_host)
    prior_cookie = request.cookies.get(auth_service.COOKIE_NAME)
    if prior_cookie:
        auth_service.revoke(session, prior_cookie)
    token, _ = auth_service.issue_session(
        session, user_id=user.id, user_agent=request.headers.get("user-agent")
    )
    _set_session_cookie(response, token, settings, request)
    return _me_out(user)


@app.post("/api/auth/logout")
def logout(
    request: Request,
    response: Response,
    session: DbSession,
    settings: AppSettings,
    background_tasks: BackgroundTasks,
) -> dict[str, str]:
    """세션을 **서버에서** 끊고 해당 사용자의 활성 실시간 소켓도 즉시 정리합니다."""
    from teamflow.call.captions import caption_rooms

    cookie_token = request.cookies.get(auth_service.COOKIE_NAME)
    logged_out_user = auth_service.resolve_session(session, cookie_token)
    auth_service.revoke(session, cookie_token)
    if logged_out_user is not None:
        background_tasks.add_task(
            chat_hub.hub.evict_user, None, logged_out_user.id, reason="로그아웃되었습니다"
        )
        background_tasks.add_task(
            call_rooms.rooms.evict_user, None, logged_out_user.id, reason="로그아웃되었습니다"
        )
        background_tasks.add_task(
            caption_rooms.evict_user, None, logged_out_user.id, reason="로그아웃되었습니다"
        )
    response.delete_cookie(
        auth_service.COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=should_mark_cookie_secure(
            is_production=settings.is_production,
            scheme=request.url.scheme,
            forwarded_proto=request.headers.get("x-forwarded-proto"),
        ),
    )
    return {"status": "logged_out"}

# Retired prototype endpoints remain explicit failures for older clients.
# A displayed code is not email verification; an email string is not OAuth proof.
@app.post("/api/auth/email-code/send", include_in_schema=False)
def send_email_code() -> None:
    raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                        "이메일 인증 발송은 아직 지원하지 않습니다")


@app.post("/api/auth/email-code/verify", include_in_schema=False)
def verify_email_code() -> None:
    raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                        "이메일 인증은 아직 지원하지 않습니다")


@app.post("/api/auth/oauth", include_in_schema=False)
def direct_oauth_login() -> None:
    raise HTTPException(status.HTTP_410_GONE,
                        "로그인 화면에서 공식 Google 로그인을 이용해 주세요")


@app.get("/api/auth/providers")
def auth_providers(settings: AppSettings) -> dict[str, bool]:
    """로그인 화면에서 표시할 수 있는 외부 OAuth 공급자 사용 가능 여부."""
    return {"google": bool(settings.google_client_id and settings.google_client_secret)}


def _google_redirect_uri(request: Request, settings: Settings) -> str:
    """Vercel/Cloudflare HTTPS 프록시 뒤에서도 정확한 https 콜백 URI 를 산출한다."""
    if settings.google_redirect_uri:
        return settings.google_redirect_uri
    uri = str(request.url_for("google_oauth_callback"))
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if forwarded_proto == "https" and uri.startswith("http://"):
        uri = "https://" + uri[len("http://") :]
    return uri


@app.get("/api/auth/google/login")
def google_oauth_login(request: Request, settings: AppSettings) -> Response:
    """검증할 state를 브라우저에 남기고 공식 인증 페이지로 이동합니다."""
    import secrets
    import urllib.parse

    from fastapi.responses import RedirectResponse

    if not settings.google_client_id or not settings.google_client_secret:
        return RedirectResponse("/app/login?oauth_error=no_credentials", status_code=303)
    state = secrets.token_urlsafe(32)
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": _google_redirect_uri(request, settings),
        "response_type": "code",
        "scope": "openid email profile",
        "prompt": "select_account",
        "state": state,
    }
    response = RedirectResponse(
        "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params),
        status_code=303,
    )
    response.set_cookie(
        "tf_oauth_state",
        state,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=should_mark_cookie_secure(
            is_production=settings.is_production,
            scheme=request.url.scheme,
            forwarded_proto=request.headers.get("x-forwarded-proto"),
        ),
        path="/api/auth/google",
    )
    return response


@app.get("/api/auth/google/callback")
def google_oauth_callback(
    request: Request, session: DbSession, settings: AppSettings,
    code: str | None = None, state: str | None = None, error: str | None = None,
) -> Response:
    """인증을 시작한 브라우저와 검증된 Google 신원만으로 로그인합니다."""
    import json
    import secrets
    import urllib.parse
    import urllib.request

    from fastapi.responses import RedirectResponse

    def failed(reason: str) -> Response:
        response = RedirectResponse("/app/login?oauth_error=" + reason, status_code=303)
        response.delete_cookie(
            "tf_oauth_state",
            path="/api/auth/google",
            httponly=True,
            samesite="lax",
            secure=should_mark_cookie_secure(
                is_production=settings.is_production,
                scheme=request.url.scheme,
                forwarded_proto=request.headers.get("x-forwarded-proto"),
            ),
        )
        return response

    expected = request.cookies.get("tf_oauth_state")
    if not state or not expected or not secrets.compare_digest(state, expected):
        return failed("invalid_state")
    if error or not code:
        return failed("cancelled")
    if not settings.google_client_id or not settings.google_client_secret:
        return failed("no_credentials")
    redirect_uri = _google_redirect_uri(request, settings)
    try:
        token_req = urllib.request.Request(
            "https://oauth2.googleapis.com/token",
            data=urllib.parse.urlencode({
                "code": code, "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "redirect_uri": redirect_uri, "grant_type": "authorization_code",
            }).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(token_req, timeout=10) as response:
            access_token = json.loads(response.read()).get("access_token")
        if not access_token:
            return failed("no_access_token")
        user_req = urllib.request.Request(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        with urllib.request.urlopen(user_req, timeout=10) as response:
            info = json.loads(response.read())
    except Exception:
        logger.warning("Google 인증 응답을 받지 못했습니다")
        return failed("provider_unavailable")
    email = auth_service.normalize_email(str(info.get("email") or ""))
    if info.get("email_verified") is not True or not info.get("sub") or "@" not in email:
        return failed("unverified_email")
    user = session.scalar(select(m.User).where(m.User.email == email))
    if user is None:
        # OAuth 전용 계정에는 공통/고정 비밀번호를 만들지 않습니다.
        user = m.User(name=(str(info.get("name") or email.split("@")[0]).strip()[:80]
                            or "Google 사용자"), email=email, password_hash=None)
        session.add(user)
        session.flush()
    elif user.password_hash is not None:
        # 사전 계정 탈취(Pre-Account Takeover) 방어:
        # 이메일 미인증 비밀번호 가입으로 선점된 계정에 실제 이메일 소유자가 Google OAuth 로
        # 로그인하면, 선점된 비밀번호와 기존 세션을 모두 폐기해 공격자의 재진입을 차단한다.
        user.password_hash = None
        auth_service.revoke_all_for_user(session, user.id)
        session.flush()
    prior_cookie = request.cookies.get(auth_service.COOKIE_NAME)
    if prior_cookie:
        auth_service.revoke(session, prior_cookie)
    token, _ = auth_service.issue_session(
        session, user_id=user.id, user_agent=request.headers.get("user-agent")
    )
    response = RedirectResponse("/app/", status_code=303)
    response.delete_cookie("tf_oauth_state", path="/api/auth/google")
    _set_session_cookie(response, token, settings, request)
    return response


def optional_user(request: Request, session: DbSession) -> m.User | None:
    return auth_service.resolve_session(
        session, request.cookies.get(auth_service.COOKIE_NAME)
    )


def require_user(request: Request, session: DbSession) -> m.User:
    user = optional_user(request, session)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "로그인이 필요합니다")
    return user


CurrentUser = Annotated[m.User, Depends(require_user)]


@app.get("/api/auth/me", response_model=MeOut)
def read_me(user: CurrentUser) -> MeOut:
    """화면이 "나는 누구인가" 를 서버에 묻는 자리.

    이게 없던 동안 화면은 주소창의 `?me=1` 을 읽었습니다. 즉 **자기가
    누구인지 스스로 선언**했고, 서버는 그걸 그대로 믿었습니다.
    """
    return _me_out(user)


class ProfileIn(BaseModel):
    """프로필 이미지·자기소개·이름·비밀번호 (`USER-004`).

    `GithubLoginIn` 과 같은 규칙 — `None` 은 "안 건드림", `""` 는
    "지움" 입니다. 지울 방법이 없으면 잘못 올린 사진이 영영 남습니다.
    """

    bio: str | None = None
    avatar: str | None = None
    name: str | None = None
    current_password: str | None = None
    new_password: str | None = None

    model_config = {"extra": "forbid"}


@app.patch("/api/auth/me/profile", response_model=MeOut)
def set_my_profile(
    payload: ProfileIn,
    request: Request,
    session: DbSession,
    user: CurrentUser,
    settings: AppSettings,
    background_tasks: BackgroundTasks,
) -> MeOut:
    """내 프로필 이미지·자기소개·이름·비밀번호를 적는다 (`USER-004`).

    ## ⚠️ 파일 업로드 통로가 아닙니다

    이미지는 화면이 캔버스로 96×96 PNG 로 **다시 그린 것**을
    `data:image/png;base64,…` 글자로 받습니다. 재부호화에서 원본의
    EXIF(찍은 위치·기기)가 떨어져 나갑니다 — 사진 원본을 그대로 받으면
    그 사람의 집 좌표를 저장하게 될 수 있습니다. 서버는 그 재부호화를
    믿지 않고 `users/profile.py` 가 전부 다시 봅니다 — PNG 인가(시그니처) ·
    치수·크기 상한 아래인가. 나갈 때는 이미 인증이 걸린 JSON 응답에
    실려 나가므로 안 잠긴 내려받기 문이 생기지 않습니다.

    ## 경로가 `/me` 인 이유

    역할·GitHub 아이디와 같습니다 — 남의 id 를 넣을 자리 자체를 안
    만듭니다. 남의 소개글을 바꾸는 문은 처음부터 없습니다.

    감사 로그는 안 남깁니다 — 역할·GitHub 아이디는 **점수를 바꾸기
    때문에** 남기는 것이고, 소개글과 사진은 점수에 닿지 않습니다.
    """
    from teamflow.users.profile import clean_avatar, clean_bio

    try:
        if payload.name is not None:
            cleaned_name = payload.name.strip()
            if not (1 <= len(cleaned_name) <= 80):
                raise ValueError("이름은 1~80자로 적어 주세요")
            user.name = cleaned_name
        if payload.new_password is not None:
            _enforce_rate_limit(
                bucket="profile_pw",
                key=f"{user.id}:{_client_ip(request)}",
                limit=10,
                window_sec=60.0,
                settings=settings,
                detail="비밀번호 변경 시도가 너무 많습니다 — 잠시 뒤 다시 시도해 주세요",
            )
            if not passwords.verify_password(payload.current_password or "", user.password_hash):
                raise ValueError("지금 비밀번호가 올바르지 않습니다")
            user.password_hash = passwords.hash_password(payload.new_password)
            # 비밀번호 변경 시 다른 기기의 기존 세션과 활성 WebSocket 연결을 모두 폐기한다.
            auth_service.revoke_all_for_user(
                session,
                user.id,
                except_token=request.cookies.get(auth_service.COOKIE_NAME),
            )
            from teamflow.call.captions import caption_rooms

            background_tasks.add_task(
                chat_hub.hub.evict_user, None, user.id, reason="비밀번호가 변경되었습니다"
            )
            background_tasks.add_task(
                call_rooms.rooms.evict_user, None, user.id, reason="비밀번호가 변경되었습니다"
            )
            background_tasks.add_task(
                caption_rooms.evict_user, None, user.id, reason="비밀번호가 변경되었습니다"
            )
        if payload.bio is not None:
            user.bio = clean_bio(payload.bio)
        if payload.avatar is not None:
            user.avatar = clean_avatar(payload.avatar)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    session.flush()
    return _me_out(user)


def _require_project_member(session: Session, project_id: int, user: m.User) -> m.Member:
    """이 프로젝트 사람인가. **그 사람의 구성원 행을 돌려줍니다.**

    회의 내용·기여도는 팀 내부 자료입니다. 로그인만 확인하고 통과시키면,
    가입만 하면 남의 팀 회의록을 읽을 수 있습니다.

    ⚠️ 예전에는 `None` 을 돌려줬습니다. 권한을 물으려면 부르는 쪽이
    `members` 를 **한 번 더** 읽어야 했고, 그렇게 두면 조회 조건이 두
    벌이 됩니다. 여기서 찾은 행을 그대로 넘깁니다.
    """
    member = session.scalars(
        select(m.Member).where(
            m.Member.project_id == project_id, m.Member.user_id == user.id
        )
    ).first()
    if member is None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "이 프로젝트의 구성원이 아닙니다"
        )
    return member


def _require_can(
    session: Session, project_id: int, user: m.User, action: permissions.Action
) -> m.Member:
    """구성원인가 + **그 행동을 해도 되는가** (`PROJECT-004`).

    ⚠️ 판단은 `projects/permissions.py` 의 표 하나에만 있습니다. 여기서
    등급을 직접 비교하지 마십시오 — 권한이 두 벌이 되면 한쪽에서만
    막히고, **막히지 않는 쪽이 곧 구멍**입니다.
    """
    member = _require_project_member(session, project_id, user)
    if not permissions.can(member.project_role, action):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "이 작업을 할 권한이 없습니다",
        )
    return member


def _load_meeting_for(session: Session, meeting_id: int, user: m.User) -> m.Meeting:
    meeting = _load_meeting(session, meeting_id)
    _require_project_member(session, meeting.project_id, user)
    return meeting


# ══════════════════════════════════════════════════════════════
# 회의 업무 후보 검토
# ══════════════════════════════════════════════════════════════


class CandidateOut(BaseModel):
    id: int
    title: str
    # 회의에서 실제로 불린 이름. assignee_id 가 None 일 때 사람이
    # 누구를 골라야 할지 아는 유일한 단서다.
    assignee_hint: str | None = None
    assignee_id: int | None
    deadline: date | None
    confidence: float
    evidence_utterance_ids: list[int]
    review_status: str
    # 확신도를 깎은 이유. 숫자만으로는 무엇을 확인해야 할지 알 수 없다.
    warnings: list[str] = []

    # ⚠️ 여기 `is_complete` 프로퍼티가 있었습니다 (결함 116). Pydantic 은
    # 프로퍼티를 **직렬화하지 않으므로** 화면은 그 값을 받은 적이 없고,
    # 서버 안에서도 부르는 곳이 0곳이었습니다. "담당자·마감일이 다 찼는가"
    # 를 실제로 판정하는 것은 화면의 `approvalBlockers` 입니다 — 그쪽은
    # 사람이 고른 값(`draft`)까지 보므로 여기서는 애초에 같은 답을 낼 수
    # 없습니다. 셋째 사본을 두면 언젠가 서로 다른 답을 냅니다.


class ReviewItem(BaseModel):
    candidate_id: int
    approve: bool
    title_override: str | None = None
    assignee_override: int | None = None
    deadline_override: date | None = None
    note: str | None = None


class ReviewPayload(BaseModel):
    # `reviewer_id` 는 없습니다. 승인은 **이 시스템에서 사람이 개입하는
    # 유일한 지점**이고, 승인된 업무는 칸반에 올라 기여도에 들어갑니다.
    # 검토자를 요청 본문으로 받으면 남의 이름으로 승인 기록이 남습니다.
    items: list[ReviewItem] = Field(min_length=1)


class ReviewResult(BaseModel):
    approved_task_ids: list[int]
    approved_count: int
    failures: dict[int, list[str]]


class CandidateCreateIn(BaseModel):
    """전사 발화에서 사람이 직접 업무 후보로 등록할 때 쓴다."""

    title: str = Field(min_length=1, max_length=300)
    source_utterance_id: int
    assignee_id: int | None = None
    deadline: date | None = None

    model_config = {"extra": "forbid"}


def _load_meeting(session: Session, meeting_id: int) -> m.Meeting:
    meeting = session.get(m.Meeting, meeting_id)
    if meeting is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "회의를 찾을 수 없습니다")
    return meeting


# ══════════════════════════════════════════════════════════════
# 녹음 트랙 수집
# ══════════════════════════════════════════════════════════════
#
# frontend/src/lib/recording/ 의 서버 쪽 짝이다.
#   ① POST   …/tracks              트랙 참가 (멱등)
#   ② PUT    …/tracks/{tid}/chunks/{seq}   청크 (멱등)
#   ③ GET    …/tracks/{tid}/chunks         재개용 seq 목록
#   ④ POST   …/tracks/{tid}/complete       종료 요약


def _chunk_store(settings: Settings) -> ChunkStore:
    return ChunkStore(root=settings.audio_storage_root)


class TrackJoin(BaseModel):
    # `user_id` 는 없습니다. **트랙 = 사람**이 이 시스템의 화자 라벨 근거라,
    # 남의 번호로 트랙을 만들 수 있으면 기여도가 통째로 조작 가능해집니다.
    started_at: UtcDatetime
    device_label: str | None = Field(default=None, max_length=100)
    sample_rate: int | None = Field(default=None, gt=0)


def _enqueue_after_commit(
    session: Session,
    meeting_id: int,
    background_tasks: BackgroundTasks | None = None,
) -> None:
    """커밋이 끝나고 DB 커넥션이 풀에 반환된 **뒤에** 큐에 넣는다.

    `background_tasks` 가 전달되면 여기서 명시적으로 `session.commit()` 하여
    변경사항을 확정·커넥션 풀에 반환한 뒤, 응답 송출 직후 백그라운드 태스크로
    실행한다. 이를 통해 `VERCEL=1` 인라인 처리 시 외부 DB 커넥션을 점유한 채
    내부 세션을 여는 풀 자가 교착(`BE-CLD-01`)과 HTTP 응답 수 분 블로킹을 차단한다.
    """
    if background_tasks is not None:
        session.commit()
        background_tasks.add_task(dispatch.enqueue_meeting_processing, meeting_id)
        return

    @event.listens_for(session, "after_commit", once=True)
    def _fire(_session: Session) -> None:  # pragma: no cover - 커밋 시점에 실행된다
        dispatch.enqueue_meeting_processing(meeting_id)


def _enqueue_github_after_commit(session: Session, event_id: int) -> None:
    """커밋이 끝난 **뒤에** GitHub 수집을 큐에 넣는다.

    `_enqueue_after_commit` 과 같은 이유입니다 — 커밋은 엔드포인트 본문이
    아니라 의존성 teardown 에서 일어나므로, 본문에서 큐에 넣으면 항상
    커밋보다 먼저입니다. 워커가 그 사이에 도착하면 `GithubEvent` 행을
    찾지 못하고 `not_found` 로 끝납니다 — 예외도 로그도 없이 그 PR 의
    기여가 사라집니다.
    """

    @event.listens_for(session, "after_commit", once=True)
    def _fire(_session: Session) -> None:  # pragma: no cover - 커밋 시점에 실행된다
        dispatch.enqueue_github_ingest(event_id)


# ══════════════════════════════════════════════════════════════
# 프로젝트·회의 생성
# ══════════════════════════════════════════════════════════════
#
# 이게 없어서 지금까지 DB 를 손으로 건드리지 않으면 회의를 만들 수 없었다.
#
# ⚠️ 인증이 아직 없다. `owner_id`·`user_id` 를 요청 본문으로 받는다는 뜻이고,
# 이건 **누구나 남을 사칭할 수 있다**는 뜻이다. 시연 단계라 이렇게 두지만
# 배포 전에 반드시 세션에서 꺼내야 한다. 여기 적어 두는 이유는, 이런 것이
# 조용히 남아 있는 게 이 저장소에서 반복해서 나온 결함이기 때문이다.


class ProjectIn(BaseModel):
    """만드는 사람 자신 외에는 아무도 넣을 수 없습니다.

    ⚠️ 예전에는 `member_ids: list[int]` 를 받아 **그대로 믿었습니다.** 그건
    두 가지를 동시에 열어 놓은 것이었습니다.

      · **남을 내 팀에 강제로 넣을 수 있었습니다.** 이 시스템에서 `Member`
        행은 곧 권한입니다 — 모든 조회가 `_require_project_member` 를
        지나고, 동의 분모(`consent_status.total`)와 기여도 산정 대상이
        전부 그 표에서 나옵니다. 넣는 데 본인 동의가 필요 없다면 그
        위에 세운 접근 통제 전체가 신청제입니다. 실제로 가입만 한
        외부인이 남을 넣어 프로젝트를 만들고, 회의를 열고,
        `GET /api/meetings/{id}/members` 로 **가입자 실명**을 받아 갈 수
        있었습니다.
      · **가입자 명단을 뽑을 수 있었습니다.** 없는 id 만 골라
        `없는 사용자입니다: [4, 5, …]` 로 돌려줬으므로, 목록에서 빠진
        것이 곧 "존재하는 사용자" 였습니다. 로그인 화면이 일부러 감춘
        것을 여기서 열어 주는 셈이었습니다.

    팀원은 초대 코드로 **스스로** 들어옵니다 (`projects/invites.py`).
    """

    title: str = Field(min_length=1, max_length=200)
    github_repo: str | None = None

    @field_validator("title")
    @classmethod
    def _clean_project_title(cls, v: str) -> str:
        return _validate_non_blank_text(v, field_label="프로젝트 이름")


class ProjectOut(BaseModel):
    project_id: int
    title: str
    member_ids: list[int]
    #: 팀원에게 알려 줄 코드. 화면은 `ABCD-EFGH` 로 끊어 보여줍니다.
    invite_code: str


class ProjectSummary(BaseModel):
    project_id: int
    title: str
    member_count: int
    meeting_count: int
    #: 아직 사람이 검토하지 않은 회의 수. 0 이 아니면 할 일이 있다.
    needs_review: int


@app.get("/api/projects", response_model=list[ProjectSummary])
def list_my_projects(session: DbSession, user: CurrentUser) -> list[ProjectSummary]:
    """내가 속한 프로젝트.

    ⭐ **이게 없어서 로그인해도 갈 곳이 없었습니다.**

    `POST /api/projects` 는 있었는데 목록이 없었습니다. 그래서 화면을 열려면
    `?project=1&meeting=1` 을 주소에 직접 적어야 했고, 그 숫자를 알 방법은
    `seed_demo.py` 의 출력뿐이었습니다. 만들 수는 있는데 다시 찾을 수 없는
    상태였습니다 — 이 저장소에서 반복된 "만들어 놓고 잇지 않은" 것의
    화면 쪽 형태입니다.

    남의 프로젝트는 나오지 않습니다. 목록 자체가 권한 경계입니다.
    """
    project_ids = list(
        session.scalars(select(m.Member.project_id).where(m.Member.user_id == user.id)).all()
    )
    if not project_ids:
        return []

    projects = session.scalars(
        select(m.Project).where(m.Project.id.in_(project_ids)).order_by(m.Project.id)
    ).all()

    # 한 번에 세어 둡니다. 프로젝트마다 쿼리를 돌면 N+1 입니다.
    member_counts = dict(
        session.execute(
            select(m.Member.project_id, func.count())
            .where(m.Member.project_id.in_(project_ids))
            .group_by(m.Member.project_id)
        ).all()
    )
    meeting_rows = session.execute(
        select(m.Meeting.project_id, m.Meeting.status, m.Meeting.id).where(
            m.Meeting.project_id.in_(project_ids)
        )
    ).all()

    # ⛔ **「검토할 회의」는 상태가 아니라 남은 후보로 셉니다** (결함 252).
    #
    #    상태만 세면 후보를 사람이 **전부 검토한** 회의(서버가 `confirmed`
    #    를 못 넣은 경우 · 회의에서 업무가 안 나온 경우)도 들어갑니다.
    #    홈 머리말이 「검토할 회의 2」인데 바로 아래 덩어리는 「검토 필요
    #    1」이라 두 숫자가 한 화면에서 어긋났습니다.
    meeting_ids = [meeting_id for _, _, meeting_id in meeting_rows]
    with_pending = {
        meeting_id
        for (meeting_id,) in session.execute(
            select(m.MeetingTaskCandidate.meeting_id)
            .where(
                m.MeetingTaskCandidate.meeting_id.in_(meeting_ids),
                m.MeetingTaskCandidate.review_status == "pending",
            )
            .distinct()
        ).all()
    }

    totals: dict[int, int] = {}
    reviews: dict[int, int] = {}
    for project_id, meeting_status, meeting_id in meeting_rows:
        totals[project_id] = totals.get(project_id, 0) + 1
        if meeting_status == "needs_review" and meeting_id in with_pending:
            reviews[project_id] = reviews.get(project_id, 0) + 1

    return [
        ProjectSummary(
            project_id=project.id,
            title=project.title,
            member_count=member_counts.get(project.id, 0),
            meeting_count=totals.get(project.id, 0),
            needs_review=reviews.get(project.id, 0),
        )
        for project in projects
    ]


def _fresh_invite_code(session: Session, attempts: int = 8) -> str:
    """아직 안 쓰인 코드를 만든다.

    유니크 제약이 최종 방어선이지만, 충돌하면 **요청 전체가 IntegrityError**
    로 실패합니다. 30^8 에서 충돌은 사실상 안 나지만, 안 나는 것과 안 나게
    만든 것은 다릅니다.
    """
    for _ in range(attempts):
        code = invites.generate_code()
        exists = session.scalar(
            select(m.Project.id).where(m.Project.invite_code == code)
        )
        if not exists:
            return code
    raise HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE, "초대 코드를 만들지 못했습니다"
    )


@app.post("/api/projects", response_model=ProjectOut, status_code=status.HTTP_201_CREATED)
def create_project(payload: ProjectIn, session: DbSession, user: CurrentUser) -> ProjectOut:
    project = m.Project(
        title=payload.title,
        started_at=datetime.now(UTC),
        # PATCH 와 **같은 문**을 지난다 (`_checked_repo` 주석 참고).
        github_repo=_checked_repo(session, payload.github_repo),
        invite_code=_fresh_invite_code(session),
    )
    session.add(project)
    session.flush()

    # 만든 사람만 구성원입니다. 나머지는 초대 코드로 스스로 들어옵니다.
    #
    # 만든 사람을 빠뜨리면 자기가 만든 프로젝트를 자기가 못 봅니다 —
    # 모든 조회가 구성원 확인을 지나기 때문입니다.
    #
    # ⚠️ **소유자로 넣습니다.** 기본값(`member`)으로 두면 만든 사람이
    #    자기 프로젝트 설정을 못 고치고, 소유자가 0명이라 아무도 못
    #    고치는 프로젝트가 됩니다.
    session.add(
        m.Member(
            project_id=project.id,
            user_id=user.id,
            role_shares={"developer": 1.0},
            project_role=str(vocab.ProjectRole.OWNER),
        )
    )
    session.flush()
    channel_service.create_channel(
        session, project.id, kind="text", name="일반", created_by=user.id
    )

    return ProjectOut(
        project_id=project.id,
        title=project.title,
        member_ids=[user.id],
        invite_code=project.invite_code or "",
    )


class ProjectDetail(BaseModel):
    project_id: int
    title: str
    github_repo: str | None
    github_connected: bool
    #: 화면에 보여줄 형태(`ABCD-EFGH`). 코드가 없으면 빈 문자열.
    invite_code: str
    member_count: int
    started_at: date | None = None
    deadline: date | None = None
    status: str = str(vocab.ProjectStatus.ACTIVE)


@app.get("/api/projects/{project_id}", response_model=ProjectDetail)
def get_project(project_id: int, session: DbSession, user: CurrentUser) -> ProjectDetail:
    """프로젝트 설정 화면이 읽는 것. **초대 코드는 구성원에게만.**"""
    project = session.get(m.Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)

    count = session.scalar(
        select(func.count()).select_from(m.Member).where(m.Member.project_id == project_id)
    )
    return ProjectDetail(
        project_id=project.id,
        title=project.title,
        github_repo=project.github_repo,
        # ⚠️ "연결됨" 은 **서명된 배달이 실제로 도착했다** 는 뜻입니다.
        #
        # 예전에는 설치 id 가 있으면 참이었는데, 그 id 는 화면에서 아무
        # 숫자나 보내면 채워졌습니다. 즉 아무것도 확인하지 않고 "연결됨" 을
        # 보여 주고 있었습니다. 설치 id 자체는 여전히 내보내지 않습니다.
        github_connected=project.github_verified_at is not None,
        invite_code=invites.format_code(project.invite_code or ""),
        member_count=int(count or 0),
        started_at=local_date(project.started_at) if project.started_at else None,
        deadline=project.deadline.date() if project.deadline else None,
        status=str(project.status or vocab.ProjectStatus.ACTIVE),
    )


class ProjectPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    #: `owner/repo`. 빈 문자열이면 연결을 끊습니다.
    github_repo: str | None = Field(default=None, max_length=255)
    started_at: date | None = None
    deadline: date | None = None
    status: str | None = None

    # ⚠️ `github_installation_id` 는 **일부러 없습니다.**
    #
    # 예전에는 여기 있었고, 화면에서 아무 숫자나 보내면 그대로 저장됐습니다.
    # 워커는 그 값으로 `build_client()` 를 불러 **그 설치의 액세스 토큰을
    # 발급**합니다. 즉 이 팀과 아무 상관 없는 설치의 권한으로 GitHub API 를
    # 부르게 만들 수 있었습니다.
    #
    # 지금은 서명이 검증된 웹훅 본문의 `installation.id` 로만 채웁니다
    # (`services/github_connection_service.record_delivery`). 요청 본문의
    # id 를 FK 나 권한에 그대로 쓰던 결함(`member_ids`)과 같은 부류입니다.
    model_config = {"extra": "forbid"}


_REPO_PATTERN = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def _checked_repo(session: Session, repo: str | None, *, exclude: int | None = None) -> str | None:
    """저장소 값을 받아들이기 전에 거치는 **한 개의** 문.

    ⚠️ 이 검사 둘이 PATCH 에만 있었습니다. 만들기(`POST /api/projects`)는
    같은 값을 그냥 저장했고, 화면이 마침 만들 때 저장소를 안 보내서 아무도
    몰랐습니다 — **API 는 화면보다 오래 삽니다.**

    그래서 두 경로가 같은 함수를 지나게 했습니다. 한쪽에만 검사를 더하면
    다음 사람이 또 한쪽을 빠뜨립니다.
    """
    if repo is None:
        return None
    repo = repo.strip()
    if not repo:
        return ""

    # 웹훅은 `repository.full_name` 으로 프로젝트를 찾습니다. 주소 전체를
    # 넣으면 **영원히 못 찾습니다** — 오류도 안 나고 기여도만 비어 있습니다.
    if not _REPO_PATTERN.match(repo) or any(part in (".", "..") for part in repo.split("/")):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "저장소는 전체 주소가 아니라 'owner/repo' 형식으로 입력해 주세요",
        )

    # ⚠️ 대조는 **대소문자를 무시하고** 합니다. `team/x` 와 `team/X` 를
    # 다른 저장소로 보면, 웹훅이 왔을 때 어느 프로젝트에 붙을지 정해지지
    # 않습니다. DB 의 유니크 제약이 최종 방어이고 이건 사람에게 이유를
    # 말해 주기 위한 검사입니다.
    query = select(m.Project.id).where(
        m.Project.github_repo_key == gh_connection.repo_key(repo)
    )
    if exclude is not None:
        query = query.where(m.Project.id != exclude)
    if session.scalar(query):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "다른 프로젝트가 이미 이 저장소를 쓰고 있습니다"
        )
    return repo


@app.patch("/api/projects/{project_id}", response_model=ProjectDetail)
def patch_project(
    project_id: int, payload: ProjectPatch, session: DbSession, user: CurrentUser
) -> ProjectDetail:
    """제목과 GitHub 연결.

    ⚠️ 저장소 형식을 검사합니다. 웹훅은 `repository.full_name` 으로 프로젝트를
    찾으므로, 여기에 `https://github.com/team/repo` 같은 걸 넣으면 **웹훅이
    영원히 이 프로젝트를 못 찾습니다** — 오류도 안 나고 기여도만 비어 있습니다.
    """
    project = session.get(m.Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    # ⚠️ 예전에는 **구성원이면 누구나** 이름과 저장소를 바꿀 수 있었습니다.
    _require_can(session, project_id, user, permissions.Action.EDIT_PROJECT)

    if payload.title is not None:
        project.title = payload.title

    if payload.github_repo is not None:
        repo = _checked_repo(session, payload.github_repo, exclude=project_id) or ""

        # 저장소를 바꾸면 확인도 없던 일이 됩니다. 앞 저장소에서 배달이 왔다는
        # 사실이 **새 저장소가 연결됐다는 근거가 되지는 않습니다.**
        if not gh_connection.same_repo(project.github_repo, repo):
            project.github_verified_at = None
            project.github_installation_id = None
            project.github_backfilled_at = None
            project.github_backfilled_to = None

        project.github_repo = repo or None
        project.github_connected_at = datetime.now(UTC) if repo else None

    if "started_at" in payload.model_fields_set:
        project.started_at = (
            datetime.combine(payload.started_at, datetime.min.time(), tzinfo=UTC)
            if payload.started_at
            else None
        )
    if "deadline" in payload.model_fields_set:
        project.deadline = (
            datetime.combine(payload.deadline, datetime.min.time(), tzinfo=UTC)
            if payload.deadline
            else None
        )
    if (
        project.started_at is not None
        and project.deadline is not None
        and local_date(project.started_at) > project.deadline.date()
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "마감일은 시작일 이후여야 합니다"
        )

    if "status" in payload.model_fields_set and payload.status is not None:
        valid_statuses = {str(s) for s in vocab.PROJECT_STATUSES}
        if payload.status not in valid_statuses:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"유효하지 않은 프로젝트 상태: {payload.status}. 허용: {sorted(valid_statuses)}",
            )
        old_status = project.status
        project.status = payload.status
        if payload.status == str(vocab.ProjectStatus.FINISHED) and old_status != str(
            vocab.ProjectStatus.FINISHED
        ):
            retention.revoke_project_voiceprints(session, project_id)

    session.flush()
    return get_project(project_id, session, user)


class JoinIn(BaseModel):
    #: `ABCD-EFGH` 도 `abcdefgh` 도 받습니다.
    invite_code: str = Field(min_length=1, max_length=32)


class JoinOut(BaseModel):
    project_id: int
    title: str
    already_member: bool


@app.post("/api/projects/join", response_model=JoinOut)
def join_project(
    payload: JoinIn,
    request: Request,
    session: DbSession,
    user: CurrentUser,
    settings: AppSettings,
) -> JoinOut:
    """초대 코드로 팀에 들어간다.

    형식이 틀린 코드와 없는 코드를 **다르게** 답합니다. 사람이 고쳐야 할
    것이 다르기 때문입니다 — 앞은 오타이고 뒤는 상대에게 다시 물어야
    합니다. 둘 다 "코드가 없습니다" 로 답하면 사람은 상대를 의심합니다.
    """
    _enforce_rate_limit(
        bucket="join_project",
        key=f"{user.id}:{_client_ip(request)}",
        limit=20,
        window_sec=60.0,
        settings=settings,
        detail="초대 코드 시도가 너무 많습니다 — 잠시 뒤 다시 시도해 주세요",
    )
    code = invites.normalize_code(payload.invite_code)
    if not invites.looks_like_code(code):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "코드 형식이 올바르지 않습니다 — 8자이고 0·O·1·I·L은 쓰지 않습니다",
        )

    project = session.scalars(
        select(m.Project).where(m.Project.invite_code == code)
    ).first()
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "그런 초대 코드가 없습니다")

    existing = session.scalars(
        select(m.Member).where(
            m.Member.project_id == project.id, m.Member.user_id == user.id
        )
    ).first()
    if existing is not None:
        # 두 번 눌러도 오류가 아닙니다. 이미 팀원인 게 원하던 결과입니다.
        return JoinOut(project_id=project.id, title=project.title, already_member=True)

    session.add(
        m.Member(
            project_id=project.id, user_id=user.id, role_shares={"developer": 1.0}
        )
    )
    session.flush()
    return JoinOut(project_id=project.id, title=project.title, already_member=False)


@app.post("/api/projects/{project_id}/invite/rotate", response_model=ProjectDetail)
def rotate_invite_code(
    project_id: int, session: DbSession, user: CurrentUser
) -> ProjectDetail:
    """코드를 새로 만든다. 옛 코드는 그 즉시 통하지 않습니다.

    코드는 카톡·메신저로 돌아다니므로 **새어 나갑니다.** 회수할 방법이
    없으면 한 번 새면 그 프로젝트는 영영 열려 있습니다.
    """
    project = session.get(m.Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    # ⚠️ 코드를 새로 뽑으면 **옛 코드로 들어오려던 사람이 전부 막힙니다.**
    #    구성원이면 누구나 할 수 있게 두면 한 사람이 팀 합류를 끊을 수 있습니다.
    _require_can(session, project_id, user, permissions.Action.ROTATE_INVITE)

    project.invite_code = _fresh_invite_code(session)
    session.flush()
    return get_project(project_id, session, user)


class EmailInviteIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class EmailInviteOut(BaseModel):
    sent: bool
    message: str


@app.post("/api/projects/{project_id}/invite/email", response_model=EmailInviteOut)
def send_email_invite(
    project_id: int,
    payload: EmailInviteIn,
    session: DbSession,
    user: CurrentUser,
    settings: AppSettings,
) -> EmailInviteOut:
    """PROJECT-002 — 이메일로 프로젝트 초대 코드를 보낸다.

    ⚠️ 사용자 열거 방지: 수신 이메일의 가입·합류 여부를 조회하거나
    응답 문구를 달리하지 않습니다.
    ⚠️ SMTP 미설정 시 거짓 성공 대신 503 으로 정직하게 알립니다.
    """
    project = session.get(m.Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_can(session, project_id, user, permissions.Action.SEND_INVITE_EMAIL)
    _enforce_rate_limit(
        bucket="invite_email",
        key=f"{project_id}:{user.id}",
        limit=10,
        window_sec=60.0,
        settings=settings,
        detail="이메일 초대 발송 요청이 너무 많습니다 — 잠시 뒤 다시 시도해 주세요",
    )

    try:
        recipient = mail_smtp.validate_email(payload.email)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    if not project.invite_code:
        project.invite_code = _fresh_invite_code(session)
        session.flush()

    formatted_code = invites.format_code(project.invite_code)
    join_url = settings.app_public_url.rstrip("/") + "/app"

    try:
        mail_smtp.send_invite_email(
            settings,
            to_email=recipient,
            project_title=project.title,
            inviter_name=user.name,
            invite_code=formatted_code,
            join_url=join_url,
        )
    except mail_smtp.MailNotConfiguredError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except mail_smtp.MailError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc

    session.add(
        m.AuditLog(
            project_id=project.id,
            actor_id=user.id,
            action="member_invited",
            target=f"projects/{project.id}",
            before=None,
            after={"recipient": mail_smtp.mask_email(recipient)},
            at=datetime.now(UTC),
        )
    )
    session.flush()
    return EmailInviteOut(
        sent=True,
        message="초대 메일을 보냈습니다. 가입 여부와 관계없이 안내가 전달됩니다.",
    )


class GithubHealthOut(BaseModel):
    """GitHub 연결 진단. docs/15 §4.2 의 1번.

    "틀리면 오류 없이 기여도만 빕니다" 를 없애기 위한 화면입니다. 그래서
    상태만이 아니라 **왜 그렇게 봤는지(detail)** 와 **지금 할 일(next_step)**
    을 같이 내보냅니다. 상태만 보여 주면 사람은 못 고칩니다.
    """

    code: str
    headline: str
    detail: str
    severity: str
    next_step: str | None
    warnings: list[str]

    repo: str | None
    #: 서명된 배달이 처음 도착한 시각. None 이면 **아직 확인되지 않았습니다.**
    verified_at: UtcDatetime | None
    delivery_count: int
    last_delivery_at: UtcDatetime | None

    #: "이 수치는 언제부터의 활동인가" 한 줄. 범위를 안 밝힌 숫자는
    #: **전부를 센 것처럼** 읽힙니다.
    coverage: str
    backfilled_at: UtcDatetime | None
    backfilled_to: UtcDatetime | None

    #: 지난 활동 가져오기가 **지금 실제로** 될 것인가 (결함 380).
    #:
    #: ⚠️ 화면이 이걸 스스로 판단하면 안 됩니다 — 서버 설정과 App 설치
    #: 여부는 화면이 알 수 없고, 모른 채로 그리면 「누르면 채웁니다」라고
    #: 약속해 놓고 409 를 받습니다.
    can_backfill: bool
    #: 못 한다면 무엇이 막고 있는가. 할 수 있으면 None.
    backfill_blocked: str | None


@app.get("/api/projects/{project_id}/github", response_model=GithubHealthOut)
def github_health(
    project_id: int, session: DbSession, user: CurrentUser, settings: AppSettings
) -> GithubHealthOut:
    """이 프로젝트의 GitHub 연결이 실제로 살아 있는가.

    구성원만 볼 수 있습니다. 안 붙은 배달(오타 후보)이 여기 섞여 나가므로,
    아무나 부를 수 있으면 **App 이 설치된 저장소를 캐내는 도구**가 됩니다.
    무엇을 보여 주고 무엇을 감추는지는 `github/connection.looks_like_typo_of`
    에 적어 두었습니다.
    """
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)

    facts = github_connection_service.collect_facts(
        session,
        project_id,
        app_credentials_present=credentials_present(settings),
        webhook_secret_present=bool(getattr(settings, "github_webhook_secret", None)),
    )
    state = gh_connection.diagnose(facts)

    return GithubHealthOut(
        code=state.code,
        headline=state.headline,
        detail=state.detail,
        severity=state.severity,
        next_step=state.next_step,
        warnings=state.warnings,
        repo=facts.repo,
        verified_at=facts.verified_at,
        delivery_count=facts.delivery_count,
        last_delivery_at=facts.last_delivery_at,
        coverage=gh_connection.describe_coverage(facts),
        backfilled_at=facts.backfilled_at,
        backfilled_to=facts.backfilled_to,
        # ⚠️ **화면이 「누르면 채웁니다」라고 약속하고 있었습니다** (결함 380).
        # 백필이 될지 안 될지는 서버만 아는데(설정·설치 여부) 안 보내고
        # 있었고, 화면은 배달 수만 보고 단추를 그렸습니다.
        can_backfill=gh_connection.can_backfill(facts),
        backfill_blocked=gh_connection.backfill_blocked_because(
            repo=facts.repo,
            app_credentials_present=facts.app_credentials_present,
            installation_present=facts.installation_present,
        ),
    )


class GithubFeedItemOut(BaseModel):
    """GitHub 사건 한 줄.

    ⚠️ **`payload` 의 칸이 하나도 없습니다.** 저장된 웹훅 본문에는 저장소
    설정과 사람 이메일까지 들어 있습니다 — 여기 나열된 것 밖의 칸을
    더하려면 그 칸이 어디서 오는지부터 확인하십시오.

    ⚠️ **github.com 링크가 없습니다.** 실제 GitHub 에 붙여 본 적이 없어
    주소가 추측입니다 — 검색 결과와 같은 결정입니다(`docs/20`).
    """

    id: int
    kind: str
    label: str
    who: str
    repo: str
    ref: str | None
    occurred_at: str


class GithubKindCountOut(BaseModel):
    """종류별 건수 한 줄. ⚠️ **사람 이름이 없습니다** — 사람별 집계는
    기여도 화면이 근거와 함께 담당하고, 여기 또 만들면 순위표가 됩니다."""

    kind: str
    label: str
    count: int


class GithubFeedOut(BaseModel):
    items: list[GithubFeedItemOut]
    #: ⚠️ 어휘 선언 순. 건수 순이 아닙니다 — 건수 순 목록이 곧 순위표입니다.
    counts: list[GithubKindCountOut]


@app.get("/api/projects/{project_id}/github/feed", response_model=GithubFeedOut)
def github_feed(project_id: int, session: DbSession, user: CurrentUser) -> GithubFeedOut:
    """GITHUB-003~005 조회 + 008 프로젝트 단위 집계.

    구성원만 봅니다 — 팀의 저장소 활동이 그대로 나가는 자리입니다.
    """
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)

    return GithubFeedOut(
        items=[
            GithubFeedItemOut(
                id=item.id,
                kind=item.kind,
                label=item.label,
                who=item.who,
                repo=item.repo,
                ref=item.ref,
                occurred_at=item.occurred_at,
            )
            for item in github_feed_service.recent(session, project_id)
        ],
        counts=[
            GithubKindCountOut(kind=c.kind, label=c.label, count=c.count)
            for c in github_feed_service.counts(session, project_id)
        ],
    )


class BackfillIn(BaseModel):
    """가져올 상한. 안 주면 기본값(200)."""

    limit: int | None = Field(default=None, ge=1, le=gh_backfill.MAX_LIMIT)


@app.post(
    "/api/projects/{project_id}/github/backfill",
    status_code=status.HTTP_202_ACCEPTED,
)
def start_github_backfill(
    project_id: int,
    body: BackfillIn,
    session: DbSession,
    user: CurrentUser,
    settings: AppSettings,
) -> dict:
    """연결 **전**의 병합 PR 을 가져온다.

    ⚠️ 구성원만입니다. 아무나 부를 수 있으면 남의 저장소를 향해 GitHub
    API 를 대신 두들기게 만들 수 있고, 그건 그 팀의 rate limit 을 태웁니다.

    202 를 돌려주고 워커가 합니다. PR 하나에 API 를 네 번 부르므로 200건
    이면 800 요청이고, HTTP 요청 하나가 그걸 기다릴 수는 없습니다.
    """
    project = session.get(m.Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_can(session, project_id, user, permissions.Action.EDIT_PROJECT)

    # 자격 증명이 없으면 워커가 아무것도 못 합니다. 202 로 받아 두고
    # 조용히 아무 일도 안 일어나면, 사람은 화면만 보고 기다립니다.
    #
    # ⚠️ **판단은 한 벌입니다** (결함 380). 예전에는 이 조건이 여기에만
    # 있어서, 화면은 「누르면 채웁니다」라고 약속하고 단추까지 그렸는데
    # 서버는 409 를 줬습니다. 같은 함수를 진단 갈래도 부릅니다.
    blocked = gh_connection.backfill_blocked_because(
        repo=project.github_repo,
        app_credentials_present=credentials_present(settings),
        installation_present=bool(project.github_installation_id),
    )
    if blocked is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, blocked)

    limit = gh_backfill.clamp_limit(body.limit)
    # 이 요청은 이미 저장된 프로젝트를 읽기만 합니다. 새 이벤트를 만드는
    # 웹훅과 달리 커밋을 기다릴 필요가 없으며, 큐 접수를 확인한 뒤 응답합니다.
    try:
        task_id = dispatch.enqueue_github_backfill(project_id, limit)
    except OSError:
        logger.exception("GitHub 백필 큐 저장 실패 — project_id=%s", project_id)
        task_id = None
    if task_id is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "가져오기 작업을 등록하지 못했습니다. "
            "잠시 뒤 다시 시도하거나 관리자에게 문의해 주세요.",
        )
    return {"status": "queued", "project_id": project_id, "limit": limit}


# ══════════════════════════════════════════════════════════════
# 통화 시그널링 (docs/15 §3)
# ══════════════════════════════════════════════════════════════
#
# 목소리는 여기를 지나가지 않습니다. SDP·ICE 만 오가고, 그 다음부터
# 사람들끼리 직접 연결합니다. 막는 규칙은 `call/signaling.py` 에 있고
# 36개 테스트가 붙습니다.
#
# ⚠️ **이 환경에서 실제 통화를 해 볼 수 없습니다** — 네트워크가 없습니다.
# 여기서 확인되는 것은 주선 규칙까지이고, 목소리가 실제로 오가는지는
# `docs/09` 실험 6 에서 확인합니다.


@app.websocket("/api/meetings/{meeting_id}/call")
async def call_signaling(websocket: WebSocket, meeting_id: int) -> None:
    """통화 주선 통로.

    ⚠️ **인증과 구성원 확인을 `accept()` 앞에서** 합니다. 받아 놓고
    나중에 끊으면 그 사이에 명단이 이미 샙니다 — 이 소켓이 붙자마자
    받는 첫 메시지가 "지금 누가 회의에 있는가" 입니다.
    """
    if not _verify_ws_origin(websocket, get_settings()):
        await websocket.close(code=1008, reason="허용되지 않은 Origin 입니다")
        return

    cookie_token = websocket.cookies.get(auth_service.COOKIE_NAME)

    def _auth_ws() -> tuple[int, str, int] | str:
        with db_session.session_scope() as session:
            user = auth_service.resolve_session(session, cookie_token)
            if user is None:
                return "로그인이 필요합니다"
            meeting = session.get(m.Meeting, meeting_id)
            if meeting is None:
                return "회의를 찾을 수 없습니다"
            member = session.scalar(
                select(m.Member.id).where(
                    m.Member.project_id == meeting.project_id,
                    m.Member.user_id == user.id,
                )
            )
            if member is None:
                return "이 프로젝트의 구성원이 아닙니다"
            return (user.id, user.name, meeting.project_id)

    auth_result = await run_in_threadpool(_auth_ws)
    if isinstance(auth_result, str):
        await websocket.close(code=1008, reason=auth_result)
        return
    user_id, user_name, ws_project_id = auth_result

    # 헤드폰은 **자기 신고**입니다(docs/15 §2.3). 브라우저가 확인할 방법이
    # 없어서 막지는 못하고, 대신 방에 있는 전원이 지금 보게 합니다.
    headphones = websocket.query_params.get("headphones") != "no"

    await websocket.accept()
    peer = call_signaling_module.Peer(
        user_id=user_id,
        name=user_name,
        connection_id=uuid4().hex,
        joined_at=datetime.now(UTC),
        headphones=headphones,
    )

    async def send(body: dict[str, Any]) -> None:
        await websocket.send_json(body)

    async def close_ws(code: int, reason: str) -> None:
        await websocket.close(code=code, reason=reason)

    joined = False
    try:
        decision = await call_rooms.rooms.try_join(
            peer, meeting_id, send, project_id=ws_project_id, close=close_ws
        )
        if not decision.allowed:
            await websocket.send_json(
                {"kind": "rejected", "code": decision.code, "reason": decision.reason}
            )
            await websocket.close(code=1008, reason=decision.reason or decision.code)
            return
        joined = True

        await call_rooms.rooms.announce(meeting_id)
        while True:
            frame = await websocket.receive()
            if frame.get("type") == "websocket.disconnect":
                break
            raw_text = frame.get("text")
            if raw_text is None:
                await websocket.send_json(
                    {
                        "kind": "refused",
                        "code": "bad_frame",
                        "reason": "텍스트 JSON 신호만 보낼 수 있습니다",
                    }
                )
                continue
            if len(raw_text) > 32_768:
                await websocket.send_json(
                    {
                        "kind": "refused",
                        "code": "payload_too_large",
                        "reason": "신호 크기가 상한(32KB)을 넘습니다",
                    }
                )
                continue
            try:
                message = json.loads(raw_text)
            except (json.JSONDecodeError, ValueError):
                await websocket.send_json(
                    {
                        "kind": "refused",
                        "code": "bad_json",
                        "reason": "JSON 형식이 올바르지 않습니다",
                    }
                )
                continue
            if not isinstance(message, dict):
                continue
            current = call_rooms.rooms.state(meeting_id).by_connection(
                peer.connection_id
            )
            if current is None:
                # 다른 연결에 밀려났습니다(같은 사람이 새로고침). 조용히 끝냅니다.
                break
            outcome = await call_rooms.rooms.relay(meeting_id, current, message)
            if not outcome.allowed:
                # ⚠️ 조용히 버리면 화면은 상대가 안 받은 줄 모르고 기다립니다.
                await websocket.send_json(
                    {"kind": "refused", "code": outcome.code, "reason": outcome.reason}
                )
    except WebSocketDisconnect:
        pass
    finally:
        if joined:
            await call_rooms.rooms.part(meeting_id, peer.connection_id)
            await call_rooms.rooms.announce(meeting_id)


@app.websocket("/api/meetings/{meeting_id}/captions")
async def meeting_live_captions(websocket: WebSocket, meeting_id: int) -> None:
    """실시간 자막 · 실시간 번역 WebSocket (Zoom 스타일, 메모리 휘발성 스트림).

    - CSWSH Origin 검증, 세션 쿠키·구성원 확인, **녹음 동의(본인+회의) 및 진행 중 회의 상태**를
      `accept()` 앞에서 엄격히 검증한다 (docs/07 L1·P1).
    - 운영 환경에서는 공유 GPU AI 허브(:8830)로 스트리밍 ASR 을 위임해 VRAM 중복 적재를 막는다.
    """
    from teamflow.call.captions import CaptionParticipant, caption_rooms

    settings = get_settings()
    if not _verify_ws_origin(websocket, settings):
        await websocket.close(code=1008, reason="허용되지 않은 Origin 입니다")
        return
    if not settings.live_captions_enabled:
        await websocket.close(code=1008, reason="실시간 자막 기능이 비활성화되어 있습니다")
        return

    cookie_token = websocket.cookies.get(auth_service.COOKIE_NAME)

    def _auth_ws() -> tuple[int, str, int] | str:
        with db_session.session_scope() as session:
            user = auth_service.resolve_session(session, cookie_token)
            if user is None:
                return "로그인이 필요합니다"
            meeting = session.get(m.Meeting, meeting_id)
            if meeting is None:
                return "회의를 찾을 수 없습니다"
            member = session.scalar(
                select(m.Member.id).where(
                    m.Member.project_id == meeting.project_id,
                    m.Member.user_id == user.id,
                )
            )
            if member is None:
                return "이 프로젝트의 구성원이 아닙니다"
            if recording_service.is_recording_frozen(meeting.status):
                return "이미 종료되거나 처리 중인 회의에서는 실시간 자막을 켤 수 없습니다"
            try:
                recording_service.require_own_consent(session, meeting_id, user.id)
                if meeting.capture_mode != "single":
                    recording_service.require_consent(session, meeting_id)
                else:
                    single_status = recording_service.consent_status(session, meeting_id)
                    if single_status.refused > 0:
                        return single_status.describe()
            except recording_service.ConsentError as exc:
                return str(exc)
            return (user.id, user.name, meeting.project_id)

    auth_result = await run_in_threadpool(_auth_ws)
    if isinstance(auth_result, str):
        await websocket.close(code=1008, reason=auth_result)
        return
    user_id, user_name, project_id = auth_result

    await websocket.accept()
    participant = CaptionParticipant(
        connection_id=uuid4().hex,
        meeting_id=meeting_id,
        project_id=project_id,
        user_id=user_id,
        user_name=user_name,
        websocket=websocket,
        source_lang=websocket.query_params.get("source_lang", "auto"),
        target_lang=websocket.query_params.get("target_lang", "none"),
    )
    allow_engine_override = settings.environment == "test"

    async def _on_caption_event(ev_dict: dict[str, Any], is_final: bool) -> None:
        await caption_rooms.broadcast_caption(
            meeting_id=meeting_id,
            speaker_id=user_id,
            speaker_name=user_name,
            event=ev_dict,
            is_final=is_final,
            ai_hub_url=settings.ai_hub_url,
            translation_engine=settings.live_translation_engine,
        )

    rate_window_start = time.monotonic()
    rate_bytes = 0

    try:
        await caption_rooms.join(participant)
        await participant.open_backend(
            ai_hub_url=settings.ai_hub_url,
            on_hub_event=_on_caption_event,
        )
        ack = await caption_rooms.update_config(
            meeting_id,
            participant.connection_id,
            source_lang=participant.source_lang,
            target_lang=participant.target_lang,
            allow_engine_override=allow_engine_override,
        )
        await websocket.send_json(ack)

        while True:
            frame = await websocket.receive()
            if frame.get("type") == "websocket.disconnect":
                break
            if frame.get("text") is not None:
                raw_text = frame["text"]
                if len(raw_text) > 16_384:
                    continue
                try:
                    msg = json.loads(raw_text)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(msg, dict):
                    continue
                kind = msg.get("type")
                if kind == "caption.config":
                    updated = await caption_rooms.update_config(
                        meeting_id,
                        participant.connection_id,
                        source_lang=msg.get("source_lang"),
                        target_lang=msg.get("target_lang"),
                        asr_engine=msg.get("asr_engine") if allow_engine_override else None,
                        allow_engine_override=allow_engine_override,
                    )
                    await websocket.send_json(updated)
                elif kind == "caption.flush":
                    await participant.flush(on_local_event=_on_caption_event)
            elif frame.get("bytes") is not None:
                pcm_bytes: bytes = frame["bytes"]
                if len(pcm_bytes) > 65_536:
                    await websocket.send_json(
                        {
                            "type": "caption.error",
                            "detail": "오디오 프레임이 64KB 상한을 초과했습니다",
                        }
                    )
                    continue
                now_mono = time.monotonic()
                if now_mono - rate_window_start >= 1.0:
                    rate_window_start = now_mono
                    rate_bytes = 0
                rate_bytes += len(pcm_bytes)
                if rate_bytes > 128_000:
                    continue
                await participant.push_pcm16(pcm_bytes, on_local_event=_on_caption_event)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.warning("실시간 자막 소켓 오류(meeting=%s, user=%s): %s", meeting_id, user_id, exc)
        with contextlib.suppress(Exception):
            await websocket.send_json(
                {
                    "type": "caption.error",
                    "detail": "실시간 자막 처리 중 오류가 발생했습니다",
                }
            )
    finally:
        await caption_rooms.leave(meeting_id, participant.connection_id)


@app.get("/api/meetings/{meeting_id}/call/ice-servers")
def get_call_ice_servers(
    meeting_id: int,
    session: DbSession,
    user: CurrentUser,
) -> dict[str, Any]:
    """통화 ICE 서버(STUN/TURN) 목록 반환.

    로그인과 해당 프로젝트 구성원 권한이 필요합니다.
    """
    _load_meeting_for(session, meeting_id, user)
    return {"ice_servers": get_settings().parse_ice_servers(user_id=user.id)}


class MeetingIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    # `started_by` 는 없습니다. 녹음을 시작한 사람은 **세션에서** 나옵니다 —
    # 통신비밀보호법상 녹음 개시자는 회의 당사자여야 하는데(L1), 그걸
    # 요청 본문으로 받으면 아무나 남의 이름으로 회의를 열 수 있습니다.
    #: multitrack 만 받는다. 단일 마이크(모드 B)는 화자 분리 구현이 없어
    #: 만들어 두면 처리 단계에서 빈 결과가 나온다 — 만들 수 없게 막는다.
    capture_mode: str = "multitrack"
    #: 이 회의가 열린 음성 채널 (선택, CHANNEL-002).
    channel_id: int | None = None

    @field_validator("title")
    @classmethod
    def _clean_meeting_title(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_non_blank_text(v, field_label="회의 제목")


class MeetingOut(BaseModel):
    meeting_id: int
    project_id: int
    status: str
    consent_url: str


@app.post(
    "/api/projects/{project_id}/meetings",
    response_model=MeetingOut,
    status_code=status.HTTP_201_CREATED,
)
def create_meeting(
    project_id: int, payload: MeetingIn, session: DbSession, user: CurrentUser
) -> MeetingOut:
    """회의를 연다. 아직 녹음은 시작되지 않는다 — 동의가 먼저다."""
    project = session.get(m.Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")

    if payload.capture_mode not in ("multitrack", "single"):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "녹음 방식은 'multitrack'(온라인 통화·각자 기기) 또는 "
            "'single'(오프라인 대면·기기 1대)만 지원합니다.",
        )

    # 통신비밀보호법 L1 — 녹음을 시작하는 사람은 회의 당사자여야 한다.
    _require_project_member(session, project_id, user)

    if payload.channel_id is not None:
        channel = session.get(m.Channel, payload.channel_id)
        if (
            channel is None
            or channel.project_id != project_id
            or channel.archived_at is not None
            or channel.kind != vocab.ChannelKind.VOICE
        ):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "유효한 음성 채널을 찾을 수 없습니다"
            )

    meeting = m.Meeting(
        project_id=project_id,
        title=payload.title,
        channel_id=payload.channel_id,
        started_at=datetime.now(UTC),
        started_by=user.id,
        capture_mode=payload.capture_mode,
    )
    session.add(meeting)
    session.flush()

    return MeetingOut(
        meeting_id=meeting.id,
        project_id=project_id,
        status=meeting.status,
        consent_url=f"/api/meetings/{meeting.id}/consent",
    )


# ══════════════════════════════════════════════════════════════
# 동의 — 법적 방어선
# ══════════════════════════════════════════════════════════════


class ConsentIn(BaseModel):
    # `user_id` 는 없습니다. **동의는 본인만 할 수 있습니다** — 남의 번호를
    # 적어 동의를 대신 제출할 수 있으면 이 게이트는 법적 방어선이 아닙니다.
    #: recording | raw_audio_retention | voiceprint_storage
    consent_type: str = "recording"
    consented: bool


class ConsentOut(BaseModel):
    meeting_id: int
    roster: list[dict[str, Any]]
    all_confirmed: bool
    message: str
    capture_mode: str = "multitrack"


@app.post("/api/meetings/{meeting_id}/consent", response_model=ConsentOut)
def submit_consent(
    meeting_id: int,
    payload: ConsentIn,
    request: Request,
    session: DbSession,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
) -> ConsentOut:
    """동의를 제출하거나 철회한다.

    **철회는 소급하지 않는다.** `consented=false` 는 이후 청크와 실시간 자막을 즉시 막고,
    이미 받은 오디오는 보존기간까지 남는다. 삭제는 별도 절차다 (docs/07 P6).
    """
    meeting = _load_meeting_for(session, meeting_id, user)
    try:
        recording_service.submit_consent(
            session,
            meeting_id=meeting_id,
            user_id=user.id,
            consent_type=payload.consent_type,
            consented=payload.consented,
            ip_address=_valid_ip_or_none(_client_ip(request)),
        )
    except recording_service.ConsentError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    # 녹음 동의를 거부·철회한 즉시 활성 실시간 자막 스트림을 차단한다 (docs/07 L1·P1).
    if not payload.consented and payload.consent_type == recording_service.RECORDING_CONSENT:
        from teamflow.call.captions import caption_rooms

        background_tasks.add_task(
            caption_rooms.evict_meeting,
            meeting_id,
            reason="참여자가 녹음 동의를 철회하여 실시간 자막이 중단되었습니다",
        )

    # ⛔ **말은 회의 국면을 보고 짓는다** (결함 251). 여기서 조건문을
    #    쓰면 「녹음이 끝난 회의에 녹음을 시작하라」가 다시 나옵니다.
    status_ = recording_service.consent_status(session, meeting_id)
    return ConsentOut(
        meeting_id=meeting_id,
        roster=recording_service.consent_roster(session, meeting_id),
        all_confirmed=status_.all_confirmed,
        message=recording_service.describe_consent(status_, meeting.status),
        capture_mode=meeting.capture_mode,
    )


@app.get("/api/meetings/{meeting_id}/consent", response_model=ConsentOut)
def read_consent(meeting_id: int, session: DbSession, user: CurrentUser) -> ConsentOut:
    """동의 현황. **아직 응답하지 않은 사람도 보인다.**

    동의 행이 있는 사람만 보여주면 기다려야 할 대상이 화면에서 사라진다.
    """
    meeting = _load_meeting_for(session, meeting_id, user)
    status_ = recording_service.consent_status(session, meeting_id)
    return ConsentOut(
        meeting_id=meeting_id,
        roster=recording_service.consent_roster(session, meeting_id),
        all_confirmed=status_.all_confirmed,
        message=recording_service.describe_consent(status_, meeting.status),
        capture_mode=meeting.capture_mode,
    )


class TrackOut(BaseModel):
    track_id: int
    meeting_id: int
    user_id: int
    status: str
    # 재개용. 새로 만든 트랙이면 빈 목록이다.
    stored_seqs: list[int]


@app.post(
    "/api/meetings/{meeting_id}/tracks",
    response_model=TrackOut,
    status_code=status.HTTP_201_CREATED,
)
def join_track(
    meeting_id: int,
    payload: TrackJoin,
    session: DbSession,
    settings: AppSettings,
    user: CurrentUser,
) -> TrackOut:
    """회의에 트랙으로 참가한다. 새로고침해도 같은 트랙으로 이어붙는다."""
    _load_meeting_for(session, meeting_id, user)
    try:
        track = recording_service.join_track(
            session,
            meeting_id=meeting_id,
            user_id=user.id,
            started_at=payload.started_at,
            device_label=payload.device_label,
            sample_rate=payload.sample_rate,
        )
    except recording_service.ConsentError as exc:
        # 403 이다. 인증 문제가 아니라 "동의가 없어서 안 된다"는 뜻이다.
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except recording_service.TrackError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc

    return TrackOut(
        track_id=track.id,
        meeting_id=meeting_id,
        user_id=track.user_id,
        status=track.status,
        stored_seqs=recording_service.stored_seqs(
            _chunk_store(settings), meeting_id=meeting_id, track_id=track.id
        ),
    )


@app.post("/api/meetings/{meeting_id}/instant-join")
def instant_join_meeting(
    meeting_id: int, session: DbSession, user: CurrentUser,
) -> dict[str, Any]:
    """기존 클라이언트용 입장. 동의는 본인이 별도 제출한 기록만 사용합니다."""
    _load_meeting_for(session, meeting_id, user)
    try:
        track = recording_service.join_track(
            session, meeting_id=meeting_id, user_id=user.id,
            started_at=datetime.now(UTC), device_label="WebRTC Stage Input", sample_rate=48000,
        )
    except recording_service.ConsentError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except recording_service.TrackError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return {"meeting_id": meeting_id, "track_id": track.id,
            "all_confirmed": recording_service.consent_status(session, meeting_id).all_confirmed,
            "status": track.status}


def _own_track(session: Session, meeting_id: int, track_id: int, user: m.User) -> m.MeetingTrack:
    """이 트랙이 **내 트랙인가**.

    트랙 = 사람이 이 시스템의 화자 라벨 근거입니다. 남의 트랙에 오디오를
    올릴 수 있으면 "이 목소리는 이 사람" 이라는 전제가 무너지고, 그 위에
    쌓인 발언량·기여도가 전부 근거를 잃습니다.

    404 를 쓰는 이유: "그 트랙은 남의 것" 이라고 알려 주면 트랙 id 를
    훑어 누가 참가했는지 알아낼 수 있습니다. 없는 것과 남의 것을 구분해
    답하지 않습니다.
    """
    track = session.get(m.MeetingTrack, track_id)
    if track is None or track.meeting_id != meeting_id or track.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "트랙을 찾을 수 없습니다")
    return track


class ChunkAck(BaseModel):
    seq: int
    bytes: int


@app.put(
    "/api/meetings/{meeting_id}/tracks/{track_id}/chunks/{seq}",
    response_model=ChunkAck,
)
async def put_chunk(
    meeting_id: int,
    track_id: int,
    seq: int,
    request: Request,
    session: DbSession,
    settings: AppSettings,
    user: CurrentUser,
    x_client_at_ms: Annotated[int | None, Header()] = None,
) -> ChunkAck:
    """청크 하나를 받는다.

    PUT 이라 같은 seq 를 다시 받으면 덮어쓴다 — 업로드 큐가 재시도하기 때문이다.
    `X-Client-At-Ms` 는 클라이언트가 **동기화된 서버 시각**으로 찍은 도착
    시각이다. 이게 없으면 공백을 절대 시각으로 복원할 수 없다 (docs/04 §2.6).
    """
    if seq < 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "seq 는 0 이상이어야 합니다")
    if x_client_at_ms is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "X-Client-At-Ms 헤더가 필요합니다 (동기화된 청크 도착 시각)",
        )

    from teamflow.audio.chunk_store import MAX_CHUNK_BYTES

    data = await _read_bounded_body(
        request,
        MAX_CHUNK_BYTES,
        too_large_detail=f"청크가 너무 큽니다 (최대 {MAX_CHUNK_BYTES // (1024 * 1024)}MB)",
        status_code=status.HTTP_400_BAD_REQUEST,
    )

    # ⛔ **여기부터는 이벤트 루프에서 돌리면 안 됩니다** (결함 279).
    #
    #    이 함수는 `async def` 인데(본문을 `await` 로 읽어야 해서) 그 아래는
    #    전부 **막는 일**입니다 — DB 읽기·쓰기와 파일 쓰기. 그대로 두면
    #    청크 하나를 처리하는 동안 서버 전체가 멈춥니다.
    #
    #    재현했습니다. 순차로 여섯 번은 **한 번에 10ms** 인데, 열둘을
    #    **동시에** 올리면 둘만 200 이고 나머지 열은 20초 안에 응답이
    #    아예 안 왔습니다. 같은 조건에서 읽기 열둘은 0.05초에 다 끝납니다 —
    #    막히는 것은 이 자리뿐입니다.
    #
    #    사람 둘이 같이 녹음하는 것이 이 제품의 기본 상황입니다. 청크가
    #    못 올라가면 그 구간의 소리는 영영 못 잽니다.
    def _store() -> m.TrackChunk:
        _load_meeting_for(session, meeting_id, user)
        _own_track(session, meeting_id, track_id, user)
        return recording_service.store_chunk(
            session,
            _chunk_store(settings),
            meeting_id=meeting_id,
            track_id=track_id,
            seq=seq,
            client_at_ms=x_client_at_ms,
            data=data,
        )

    try:
        chunk = await run_in_threadpool(_store)
    except recording_service.ConsentError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except recording_service.TrackError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    return ChunkAck(seq=chunk.seq, bytes=chunk.bytes)


class StoredChunks(BaseModel):
    track_id: int
    seqs: list[int]
    total_bytes: int


@app.get(
    "/api/meetings/{meeting_id}/tracks/{track_id}/chunks",
    response_model=StoredChunks,
)
def list_chunks(
    meeting_id: int,
    track_id: int,
    session: DbSession,
    settings: AppSettings,
    user: CurrentUser,
) -> StoredChunks:
    """재연결 후 "어디까지 올렸나"를 묻는 엔드포인트.

    이게 없으면 클라이언트가 매번 처음부터 다시 올려 영영 못 따라잡는다
    (`UploadQueue.resumeWith`).
    """
    _load_meeting_for(session, meeting_id, user)
    _own_track(session, meeting_id, track_id, user)
    store = _chunk_store(settings)
    return StoredChunks(
        track_id=track_id,
        seqs=store.stored_seqs(meeting_id, track_id),
        total_bytes=store.total_bytes(meeting_id, track_id),
    )


class TrackComplete(BaseModel):
    #: 소리가 시작된 시각 (결함 230). 옛 클라이언트는 안 보낸다.
    started_at: UtcDatetime | None = None
    ended_at: UtcDatetime
    coverage: float = Field(ge=0, le=1)
    total_gap_ms: int = Field(ge=0)
    longest_gap_ms: int = Field(default=0, ge=0)
    gaps: list[dict[str, Any]] = Field(default_factory=list)
    capture_confidence: float = Field(default=1.0, ge=0, le=1)
    capture_warnings: list[dict[str, Any]] = Field(default_factory=list)
    stop_reason: str | None = None
    # 서버가 배치를 다시 계산할 때 필요하다 (MediaRecorder.start(timeslice))
    timeslice_ms: int = Field(default=5_000, gt=0)


class TrackCompleteOut(BaseModel):
    track_id: int
    status: str
    coverage: float
    usable: bool
    message: str
    #: 전원이 끝나 회의 처리가 큐에 들어갔는가
    meeting_queued: bool = False
    #: 아직 녹음 중인 사람이 있으면 그 안내
    meeting_status: str = ""


@app.post(
    "/api/meetings/{meeting_id}/tracks/{track_id}/complete",
    response_model=TrackCompleteOut,
)
def complete_track(
    meeting_id: int,
    track_id: int,
    payload: TrackComplete,
    session: DbSession,
    settings: AppSettings,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
) -> TrackCompleteOut:
    """녹음 종료. 클라이언트가 계산한 품질 정보를 받아 저장한다.

    보고된 커버리지를 그대로 믿지 않는다 — 서버가 실제로 받은 청크 수와
    대조해서 더 나쁜 쪽을 쓴다.
    """
    _load_meeting_for(session, meeting_id, user)
    _own_track(session, meeting_id, track_id, user)
    try:
        track = recording_service.complete_track(
            session,
            _chunk_store(settings),
            meeting_id=meeting_id,
            track_id=track_id,
            summary=recording_service.TrackSummary(
                started_at=payload.started_at,
                ended_at=payload.ended_at,
                coverage=payload.coverage,
                total_gap_ms=payload.total_gap_ms,
                longest_gap_ms=payload.longest_gap_ms,
                gaps=payload.gaps,
                capture_confidence=payload.capture_confidence,
                capture_warnings=payload.capture_warnings,
                stop_reason=payload.stop_reason,
                timeslice_ms=payload.timeslice_ms,
            ),
        )
    except recording_service.TrackError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    # 전원이 끝났으면 여기서 처리를 시작한다.
    # 이 연결이 없으면 녹음은 저장만 되고 아무 일도 일어나지 않는다.
    finalize = recording_service.try_finalize_meeting(session, meeting_id)
    if finalize.should_enqueue:
        _enqueue_after_commit(session, meeting_id, background_tasks)

    usable = track.status == "completed"
    coverage = float(track.coverage or 0.0)
    return TrackCompleteOut(
        meeting_queued=finalize.should_enqueue,
        meeting_status=finalize.reason,
        track_id=track.id,
        status=track.status,
        coverage=coverage,
        usable=usable,
        message=(
            "녹음이 정상 저장됐습니다"
            if usable
            else f"커버리지 {coverage:.0%} — 이 트랙으로는 발화량을 판단할 수 없습니다. "
            "회의록에서 이 팀원의 발언은 확인이 필요합니다"
        ),
    )


# ══════════════════════════════════════════════════════════════
# 개인 삭제 요청 (docs/07 P6)
# ══════════════════════════════════════════════════════════════


class RevokeOut(BaseModel):
    #: 지운 원본 오디오 자산 수
    deleted_assets: int
    #: 폐기한 성문 수
    revoked_voiceprints: int
    #: 확보한 디스크 (바이트)
    freed_bytes: int
    #: 지우지 못한 것. 비어 있지 않으면 **다시 요청해야 한다.**
    failed: dict[int, str]
    #: 남은 것과 그 이유. 사람이 "다 지워졌다" 고 오해하면 안 된다.
    kept: list[str]
    message: str


@app.post("/api/projects/{project_id}/me/data", response_model=RevokeOut)
def revoke_my_data(
    project_id: int, session: DbSession, settings: AppSettings, user: CurrentUser
) -> RevokeOut:
    """내 녹음 원본과 성문을 지운다 (docs/07 P6 — 개인 삭제 요청).

    ## 왜 이 엔드포인트가 필요했는가

    ⚠️ `revoke_user_data` 는 구현돼 있고 테스트도 있는데 **부르는 곳이
    한 곳도 없었습니다.** 즉 개인정보보호법상 삭제 요청권을 실행할 방법이
    시스템에 없었습니다 — 요청이 들어오면 사람이 DB 를 직접 손봐야 했습니다.

    ## 본인만

    남이 대신 요청할 수 없습니다. 이건 동의와 같은 성격입니다 —
    `ConsentIn` 에서 `user_id` 를 뺀 것과 같은 이유입니다. 남의 자료를
    지울 수 있으면 **기여도 근거를 남이 없앨 수 있습니다.**

    관리자 대행 경로도 두지 않습니다. 이 시스템에 관리자 등급이 없고,
    있는 척하면 그게 곧 우회로입니다.

    ## 무엇이 남는가

    전사 텍스트는 **남깁니다.** 그건 다른 참석자의 회의록이기도 합니다 —
    한 사람의 요청으로 팀 전체의 회의 기록이 사라지면 안 됩니다.
    발화에서 화자 연결만 끊는 것은 별도 정책이고, 지금은 하지 않습니다.

    ## 지워진 뒤 기여도는 — **「폰이 죽었다」와 구분해서 말합니다**

    원본이 지워지면 그 사람의 회의 기여는 **측정 불가**가 됩니다
    (`docs/05` §5 — 측정 불가는 0점이 아니다). 삭제는 법적 권리라 막을 수
    없고, 대신 **감사 로그에 남습니다** (`user_data_revoked`).

    ⚠️ **이 독스트링은 한동안 「화면이 그 둘을 구분하지 못한다 — 아직 안
    했습니다」라고 적혀 있었습니다.** 실제로 눌러 보니 이미 구분하고
    있었습니다 — 낡은 주석이 「안 고쳐진 구멍」을 있다고 말하고 있었던
    것입니다 (docs/24 회차 기록).

    측정 불가에는 **왜인지가 실려 나갑니다** (`measurement_gaps`) —

        reason:  "본인 요청으로 녹음 원본을 삭제했습니다 (개인정보 삭제 요청).
                  발언량을 측정할 수 없어 회의 기여도를 계산에서 제외했습니다"
        detail:  {"deleted_reason": "user_request", "tracks_deleted": 1}

    그래서 화면 둘 다 「녹음이 끊긴 트랙이 있습니다」와 **다른 문장**을
    보여 줍니다 (레거시는 카드에, SPA 는 `?` 팝오버에).
    """
    _require_project_member(session, project_id, user)

    report = retention.revoke_user_data(
        session,
        user_id=user.id,
        project_id=project_id,
        storage_root=settings.audio_storage_root,
    )

    kept = [
        "전사 텍스트 — 다른 참석자의 회의록이기도 하므로 남깁니다",
        "칸반 업무와 기여 기록 — 음성이 아니라 작업 기록입니다",
    ]

    deleted_audio_count = len(report.deleted_assets) + len(
        report.deleted_untracked_tracks
    )
    if report.failed:
        message = (
            f"일부를 지우지 못했습니다 ({len(report.failed)}건). "
            "다시 요청해 주세요 — 남아 있는 것은 그대로입니다."
        )
    elif not deleted_audio_count and not report.revoked_voiceprints:
        # ⭐ "0건 삭제" 를 성공으로만 답하면 사람은 지워진 줄 압니다.
        message = "지울 녹음이 없습니다. 이 프로젝트에 남아 있던 음성 자료가 없습니다."
    else:
        message = (
            f"녹음 원본 {deleted_audio_count}건과 "
            f"성문 {len(report.revoked_voiceprints)}건을 지웠습니다."
        )

    logger.info(
        "개인 삭제 요청 user=%s project=%s — 오디오 %d건, 성문 %d건, 실패 %d건",
        user.id,
        project_id,
        deleted_audio_count,
        len(report.revoked_voiceprints),
        len(report.failed),
    )

    return RevokeOut(
        deleted_assets=deleted_audio_count,
        revoked_voiceprints=len(report.revoked_voiceprints),
        freed_bytes=report.freed_bytes,
        failed=report.failed,
        kept=kept,
        message=message,
    )


class FinishMeetingOut(BaseModel):
    meeting_queued: bool
    aborted_track_ids: list[int]
    message: str


@app.post("/api/meetings/{meeting_id}/finish", response_model=FinishMeetingOut)
def finish_meeting(
    meeting_id: int,
    session: DbSession,
    settings: AppSettings,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
) -> FinishMeetingOut:
    """회의를 강제로 종료한다.

    브라우저를 그냥 닫은 사람이 있으면 그 트랙은 영원히 `recording` 으로 남고,
    회의는 **영영 처리되지 않는다.** 사람이 그 상태를 풀 수 있어야 한다.

    강제 종료한 트랙은 `aborted` 로 남는다 — `completed` 로 두면 커버리지를
    계산한 적이 없는데 정상 종료로 보이고, 그 사람의 발언량을 측정한 것처럼
    취급된다 (docs/05 §4.1.1).
    """
    meeting = _load_meeting_for(session, meeting_id, user)
    aborted = recording_service.force_finish_tracks(
        session,
        meeting_id,
        ended_at=datetime.now(UTC),
        # 쓸 수 없는 녹음이어도 파일은 디스크에 있다. 보존 대상으로
        # 등록해야 삭제 잡이 닿는다.
        store=_chunk_store(settings),
    )
    if aborted:
        session.add(
            m.AuditLog(
                project_id=meeting.project_id,
                actor_id=user.id,
                action="meeting_force_finished",
                target=f"meetings/{meeting_id}",
                before={"aborted_track_ids": aborted},
                after={"status": "aborted"},
                at=datetime.now(UTC),
            )
        )
    # force=True — 참가하지 않은 사람을 더 기다리지 않는다. 그게 이 엔드포인트의 존재 이유다.
    finalize = recording_service.try_finalize_meeting(session, meeting_id, force=True)
    if finalize.should_enqueue:
        _enqueue_after_commit(session, meeting_id, background_tasks)
    from teamflow.call.captions import caption_rooms

    background_tasks.add_task(
        caption_rooms.evict_meeting, meeting_id, reason="회의가 종료되어 실시간 자막이 닫혔습니다"
    )
    background_tasks.add_task(
        call_rooms.rooms.evict_meeting, meeting_id, reason="회의가 종료되었습니다"
    )

    return FinishMeetingOut(
        meeting_queued=finalize.should_enqueue,
        aborted_track_ids=aborted,
        message=(
            f"{len(aborted)}개 트랙을 강제 종료했습니다. {finalize.reason}"
            if aborted
            else finalize.reason
        ),
    )


@app.get("/api/meetings/{meeting_id}/tracks")
def list_tracks(
    meeting_id: int, session: DbSession, user: CurrentUser
) -> dict[str, Any]:
    """트랙별 상태. 승인 화면이 "이 트랙은 못 씁니다"를 띄우는 근거."""
    meeting = _load_meeting_for(session, meeting_id, user)
    consent = recording_service.consent_status(session, meeting_id)
    tracks = recording_service.track_health(session, meeting_id)
    # ⛔ JSON 직렬화 전 naive UTC datetime 에 반드시 Z 를 붙여
    # 9시간(540분) 오차를 막습니다 (결함 246).
    for track in tracks:
        for key in ("started_at", "ended_at"):
            val = track.get(key)
            if isinstance(val, datetime):
                track[key] = _as_utc(val)
    return {
        "meeting_id": meeting_id,
        "recording_frozen": recording_service.is_recording_frozen(meeting.status),
        "consent": {
            "total": consent.total,
            "granted": consent.granted,
            "refused": consent.refused,
            "all_confirmed": consent.all_confirmed,
        },
        "tracks": tracks,
    }


class MeetingSummary(BaseModel):
    meeting_id: int
    title: str | None
    status: str
    #: **아직 안 연 회의는 비어 있습니다** (결함 287).
    #:
    #: ⚠️ 예전에는 `UtcDatetime` 이라 비어 있을 수 없었습니다. 그런데
    #: 달력에서 「회의 일정 잡기」로 잡은 회의는 `started_at` 이 없습니다 —
    #: 일정을 하나 잡는 순간 이 목록 전체가 **500** 이 됐고, 회의 다섯이
    #: 있는 팀의 홈이 「회의를 열면 여기에 나옵니다」로 바뀌었습니다.
    #:
    #: 시작하지 않은 회의에 시각을 지어 넣지 않습니다. 이 제품의 불변식
    #: (**측정 불가 ≠ 0점**)이 시각에도 그대로 걸립니다.
    started_at: UtcDatetime | None
    #: 잡아 둔 시각. 이미 연 회의는 비어 있습니다.
    scheduled_at: UtcDatetime | None
    #: 이 회의에서 사람이 아직 결정하지 않은 업무 후보 수
    pending_candidates: int
    #: 이 회의에서 **기록된 발화 수**.
    #:
    #: ⚠️ 이 칸이 없어서 홈은 「후보 0건」의 두 가지 이유를 못 갈랐습니다
    #: (결함 368). 사람들이 이야기했는데 업무가 안 나온 것과, **소리가
    #: 하나도 안 잡힌 것**은 다음에 할 일이 정반대입니다 — 앞은 그냥
    #: 넘어가면 되고 뒤는 트랙을 확인해야 합니다.
    #:
    #: 같은 제품이 검토 화면에서는 이미 그 말을 합니다(「처리는 끝났는데
    #: 기록된 발화가 없습니다」). 홈만 그 값을 못 받고 있었습니다.
    #:
    #: ⚠️ 개수를 그대로 보냅니다. 「기록이 있는가」라는 **판단**은 화면이
    #: 아니라 `@lib` 이 합니다 — 0 은 못 잰 것이 아니라 **잰 0** 입니다.
    utterance_count: int = 0
    #: 트랙 커버리지의 평균. **못 잰 것은 `None`** 이고 0.0 이 아니다.
    #:
    #: ⚠️ 이 구분이 이 제품의 불변식이다 (docs/05 · "측정 불가 ≠ 0점").
    #: 0.0 으로 채우면 화면은 "녹음이 하나도 안 됐다" 를 그리는데, 실제로는
    #: **아직 회의가 안 끝나서 잰 적이 없는** 것이다.
    #:
    #: ⚠️ 이 칸이 생기기 전, 홈은 회의 줄마다
    #: `GET /api/meetings/{id}/tracks` 를 따로 불렀다. 회의 다섯짜리
    #: 시연 데이터로 홈 한 번에 요청 7건이었고(재서 확인), 회의 서른인
    #: 팀이면 33건이다. 브라우저는 호스트당 여섯 개씩만 동시에 연다.
    coverage: float | None = None
    #: 지금 **녹음 화면에 들어와 있는 사람 수** (트랙이 `recording` 인 것).
    #:
    #: ⚠️ 이 칸이 없어서 홈은 「아직 아무도 안 들어왔다」와 「지금 녹음
    #: 중이다」를 못 갈랐습니다 — 셋이 동의하고 한 사람이 녹음 화면에서
    #: 조각을 올리고 있는데도 홈은 「동의를 받고 녹음을 시작합니다」였고,
    #: 같은 순간 로비는 세 사람이 전부 「동의함」이라고 적고 있었습니다
    #: (결함 444). 브라우저로 나란히 놓고 쟀습니다(결함 290).
    #:
    #: ⚠️ **「참가했다」이지 「소리가 오고 있다」가 아닙니다.** `recording`
    #: 은 `join_track` 에서 붙으므로 조각이 0개여도 이 값에 들어갑니다 —
    #: 결함 404 가 통화 화면에서 정확히 그것을 「녹음 중입니다」로 읽어
    #: 로비와 어긋났습니다. 그래서 홈의 문장도 **들어와 있다**까지만
    #: 말하고, 소리가 오는지는 로비(`verdictOf`)가 말합니다.
    #:
    #: ⚠️ 개수를 그대로 보냅니다 — 판단은 `@lib` 이 합니다.
    recording_tracks: int = 0


@app.get("/api/projects/{project_id}/meetings", response_model=list[MeetingSummary])
def list_project_meetings(
    project_id: int, session: DbSession, user: CurrentUser
) -> list[MeetingSummary]:
    """이 프로젝트의 회의. **최근 것부터.**

    오래된 것부터 두면 회의가 쌓일수록 지금 볼 것이 아래로 밀립니다.
    """
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)

    # ⚠️ 안 연 회의는 `started_at` 이 없습니다 (결함 287). 그것만으로
    #    줄을 세우면 예정 회의가 NULL 자리에 몰려 시간 감각이 깨집니다 —
    #    **그 회의가 언제인가**는 「연 시각 아니면 잡아 둔 시각」입니다.
    when = func.coalesce(m.Meeting.started_at, m.Meeting.scheduled_at)
    meetings = session.scalars(
        select(m.Meeting)
        .where(m.Meeting.project_id == project_id)
        .order_by(when.desc(), m.Meeting.id.desc())
    ).all()
    if not meetings:
        return []

    meeting_ids = [x.id for x in meetings]
    pending = dict(
        session.execute(
            select(m.MeetingTaskCandidate.meeting_id, func.count())
            .where(
                m.MeetingTaskCandidate.meeting_id.in_(meeting_ids),
                m.MeetingTaskCandidate.review_status == "pending",
            )
            .group_by(m.MeetingTaskCandidate.meeting_id)
        ).all()
    )
    # ⚠️ `coverage IS NULL` 인 트랙은 **빼고** 평균 낸다. 넣으면 아직
    #    안 끝난 트랙 하나가 회의 전체의 커버리지를 끌어내리고, 화면은
    #    "녹음이 반만 됐다" 를 그린다 — 잰 적이 없는데.
    #    한 개도 없으면 행이 안 나오고, 그래서 `None` 이다 (0.0 이 아니라).
    # ⚠️ 회의마다 따로 세지 않습니다 — 회의 서른이면 요청이 서른 번
    #    도는 것이 아니라 여기서 한 번에 묶어 셉니다(`coverage` 와 같은 방식).
    utterances = dict(
        session.execute(
            select(m.Utterance.meeting_id, func.count())
            .where(m.Utterance.meeting_id.in_(meeting_ids))
            .group_by(m.Utterance.meeting_id)
        ).all()
    )
    # ⚠️ 이것도 한 번에 묶어 셉니다(`coverage`·`utterance_count` 와 같은 방식).
    recording = dict(
        session.execute(
            select(m.MeetingTrack.meeting_id, func.count())
            .where(
                m.MeetingTrack.meeting_id.in_(meeting_ids),
                m.MeetingTrack.status == "recording",
            )
            .group_by(m.MeetingTrack.meeting_id)
        ).all()
    )
    coverage = dict(
        session.execute(
            select(m.MeetingTrack.meeting_id, func.avg(m.MeetingTrack.coverage))
            .where(
                m.MeetingTrack.meeting_id.in_(meeting_ids),
                m.MeetingTrack.coverage.is_not(None),
            )
            .group_by(m.MeetingTrack.meeting_id)
        ).all()
    )

    return [
        MeetingSummary(
            meeting_id=meeting.id,
            title=meeting.title,
            status=meeting.status,
            started_at=meeting.started_at,
            scheduled_at=meeting.scheduled_at,
            pending_candidates=pending.get(meeting.id, 0),
            utterance_count=utterances.get(meeting.id, 0),
            coverage=(
                float(coverage[meeting.id]) if coverage.get(meeting.id) is not None else None
            ),
            recording_tracks=recording.get(meeting.id, 0),
        )
        for meeting in meetings
    ]


class UnresolvedIssueOut(BaseModel):
    """회의에서 답이 안 난 것 하나.

    근거 발화를 같이 싣습니다 — 근거 없이 &#34;이게 미해결입니다&#34; 라고만
    하면 사람은 확인할 방법이 없고, 이 저장소는 그런 값을 화면에
    올리지 않기로 했습니다.
    """

    content: str
    #: 언제 나온 얘기인가. 근거가 없으면 둘 다 0 — 시각을 지어내지 않는다.
    start_ms: int
    end_ms: int
    evidence_utterance_ids: list[int]


class MeetingFindingOut(BaseModel):
    """비효율 구간 하나 (정의서 §12 · `REVIEW-003` AI 분석 마커).

    ⚠️ **등급이 없습니다.** `severity` 는 전부 `info` 라 안 싣습니다 —
    실으면 화면이 그걸로 빨강/노랑을 칠하게 되고, 규칙 기반 추정이
    **팀에 대한 판정**으로 읽힙니다.

    ⚠️ **사람이 안 실립니다.** 이건 회의에 대한 관찰이지 사람에 대한
    것이 아닙니다. 화자를 실으면 화면이 "누가 회의를 늘어지게 했는가" 를
    만들 수 있습니다.
    """

    kind: str
    start_ms: int
    end_ms: int
    evidence_utterance_ids: list[int]
    #: 왜 걸렸는가. 겹친 낱말·떨어진 시간 같은 것입니다.
    #: ⚠️ 근거가 없으면 반박할 수 없고, 반박할 수 없는 지적은 잔소리입니다.
    detail: dict


class MeetingHighlightOut(BaseModel):
    """회의 핵심 구간 하나 (정의서 §12 `AI-REVIEW-009`).

    판정이 아니라 선별입니다. 화자 이름·점수 없이 시간 순으로 내려보냅니다.
    """

    kind: str
    label: str
    summary: str
    start_ms: int
    end_ms: int
    evidence_utterance_ids: list[int]


class MeetingDetail(BaseModel):
    id: int
    project_id: int
    title: str | None
    status: str
    #: 아직 안 연 회의는 비어 있습니다 (결함 287) — `MeetingSummary` 참조.
    #: 예정 회의의 로비를 열면 여기서 **500** 이 났습니다.
    started_at: UtcDatetime | None
    #: 잡아 둔 시각. 이미 연 회의는 비어 있습니다.
    scheduled_at: UtcDatetime | None
    capture_mode: str
    # 처리가 끝나기 전에는 None. 실패한 회의도 None 이다 —
    # 빈 문자열로 내려보내면 화면이 "요약이 없는 회의" 로 그린다.
    summary: str | None
    # 다음 회의에서 다룰 안건 (결함 110).
    #
    # ⚠️ 여기 없던 동안 이 값은 **DB 까지만 갔습니다.** LLM 이 만들고
    # `validation` 이 근거까지 확인한 산출물인데, 내보내는 코드가 저장소
    # 어디에도 없어서 **읽는 사람이 0명**이었습니다. 회의록의 절반이
    # 조용히 사라지고 있었고 오류는 안 났습니다.
    next_agenda: list[str] = []
    # 회의에서 답이 안 난 것 (결함 111). `meeting_events` 의
    # `unanswered_question` 행입니다 — 그 표도 **쓰기만 하고 읽는 곳이
    # 0곳**이었습니다.
    unresolved_issues: list[UnresolvedIssueOut] = []
    # 비효율 구간 (§12). ⚠️ 미해결 사안과 **따로** 싣습니다 — 저쪽은 LLM 이
    # 만든 회의록의 일부이고 이쪽은 규칙 기반 관찰이라, 섞으면 어느 쪽이
    # 어디서 왔는지 알 수 없게 됩니다.
    findings: list[MeetingFindingOut] = []
    # 회의 핵심 구간 (§12 `AI-REVIEW-009`). 결정·업무 도출·제안 후 합의를
    # 시간 순으로 선별합니다.
    highlights: list[MeetingHighlightOut] = []


@app.get("/api/meetings/{meeting_id}", response_model=MeetingDetail)
def get_meeting(meeting_id: int, session: DbSession, user: CurrentUser) -> MeetingDetail:
    """회의 하나. 승인 화면이 회의 요약을 보여주려면 이게 필요하다.

    요약은 이 시스템이 회의에서 만들어 내는 대표 산출물인데, 이 엔드포인트가
    생기기 전까지는 **DB 에 저장조차 되지 않았다.** 파이프라인이 만들어
    Celery 페이로드에 실어 보낸 뒤 저장 태스크가 읽지 않고 버렸다.
    """
    meeting = _load_meeting_for(session, meeting_id, user)

    # ⚠️ **회의록은 요약 하나가 아닙니다** (결함 110·111). 다음 안건과
    # 미해결 사안도 LLM 이 만들고 검증까지 통과한 산출물인데, 여기서
    # 안 실으면 DB 에만 남고 아무도 못 봅니다 — 위 docstring 이 말하는
    # 그 일이 **같은 회의의 다른 칸에서 그대로 반복되고 있었습니다.**
    issues = session.scalars(
        select(m.MeetingEvent)
        .where(
            m.MeetingEvent.meeting_id == meeting.id,
            m.MeetingEvent.event_type == "unanswered_question",
        )
        .order_by(m.MeetingEvent.start_ms, m.MeetingEvent.id)
    ).all()

    # ⚠️ 어휘에서 끌어옵니다. 손으로 적어 두면 탐지기를 하나 더 붙였을 때
    #    **화면만 조용히 낡습니다** — 오류가 안 나서 안 보이는 부류입니다.
    findings = session.scalars(
        select(m.MeetingEvent)
        .where(
            m.MeetingEvent.meeting_id == meeting.id,
            m.MeetingEvent.event_type.in_(inefficiency_service.DETECTED),
        )
        .order_by(m.MeetingEvent.start_ms, m.MeetingEvent.id)
    ).all()

    utterance_rows = session.scalars(
        select(m.Utterance)
        .where(m.Utterance.meeting_id == meeting.id)
        .order_by(m.Utterance.start_ms, m.Utterance.id)
    ).all()
    decision_rows = session.scalars(
        select(m.Decision)
        .where(m.Decision.meeting_id == meeting.id)
        .order_by(m.Decision.id)
    ).all()
    candidate_rows = session.scalars(
        select(m.MeetingTaskCandidate)
        .where(m.MeetingTaskCandidate.meeting_id == meeting.id)
        .order_by(m.MeetingTaskCandidate.id)
    ).all()
    selected_highlights = meeting_highlights.select_highlights(
        [
            meeting_highlights.UtteranceBrief(
                id=u.id,
                start_ms=u.start_ms,
                end_ms=u.end_ms,
                text=u.text,
                label=u.utterance_type,
            )
            for u in utterance_rows
        ],
        [
            meeting_highlights.DecisionBrief(
                id=d.id,
                content=d.content,
                evidence=list(d.evidence_utterance_ids or []),
            )
            for d in decision_rows
        ],
        [
            meeting_highlights.CandidateBrief(
                id=c.id,
                title=c.title,
                evidence=list(c.evidence_utterance_ids or []),
            )
            for c in candidate_rows
        ],
    )

    return MeetingDetail(
        id=meeting.id,
        project_id=meeting.project_id,
        title=meeting.title,
        status=meeting.status,
        started_at=meeting.started_at,
        scheduled_at=meeting.scheduled_at,
        capture_mode=meeting.capture_mode,
        summary=meeting.summary,
        next_agenda=list(meeting.next_agenda or []),
        unresolved_issues=[
            UnresolvedIssueOut(
                content=str(row.detail.get("content", "")),
                start_ms=row.start_ms,
                end_ms=row.end_ms,
                evidence_utterance_ids=list(row.evidence_utterance_ids or []),
            )
            for row in issues
        ],
        findings=[
            MeetingFindingOut(
                kind=row.event_type,
                start_ms=row.start_ms,
                end_ms=row.end_ms,
                evidence_utterance_ids=list(row.evidence_utterance_ids or []),
                detail=dict(row.detail or {}),
            )
            for row in findings
        ],
        highlights=[
            MeetingHighlightOut(
                kind=h.kind,
                label=h.label,
                summary=h.summary,
                start_ms=h.start_ms,
                end_ms=h.end_ms,
                evidence_utterance_ids=list(h.evidence),
            )
            for h in selected_highlights
        ],
    )


class MeetingProgressOut(BaseModel):
    """회의 처리가 어디까지 갔는가.

    ⚠️ `stage` 가 `None` 이면 **모르는 것**입니다. 0% 가 아닙니다 —
    아직 못 받았을 수도, 이미 끝났을 수도, 이 배포에 Redis 가 없을
    수도 있습니다. 화면이 그 셋을 "멈춰 있다" 로 읽으면 안 됩니다.
    """

    stage: str | None = None
    percent: int | None = None
    detail: str = ""
    #: 화면에 그대로 쓸 한 줄. 서버와 화면이 **같은 문장**을 씁니다.
    message: str
    #: 지금 다시 처리할 수 있는가 (결함 114).
    #
    # ⚠️ **판단을 서버가 합니다.** 화면이 상태를 보고 스스로 정하면
    # "언제 다시 처리할 수 있는가" 규칙이 두 곳에 생기고 한쪽만
    # 고쳐집니다 — `progress` 문구를 서버가 만드는 것과 같은 이유입니다.
    can_reprocess: bool = False


class ReprocessOut(BaseModel):
    meeting_id: int
    status: str
    #: 화면에 그대로 쓸 한 줄.
    message: str


@app.delete("/api/meetings/{meeting_id}", status_code=status.HTTP_204_NO_CONTENT)
def discard_empty_meeting(
    meeting_id: int,
    session: DbSession,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
) -> Response:
    """**아무것도 안 담긴** 회의를 무른다 (결함 320).

    ## 왜 이 문이 생겼나

    「회의 열기」는 누른 만큼 회의를 만듭니다. 세 번 누르니 회의가 5→8개가
    됐고, **무르는 길이 아예 없었습니다** — 서버에도(405) 화면에도(단추
    0개). 잘못 연 회의가 홈·회의 목록·왼쪽 레일에 영영 남았습니다.
    결함 298 이 일정에서 잡은 것과 같은 모양입니다.

    ## ⛔ 무엇을 지우는 게 **아닌지**가 더 중요합니다

    이 문은 **녹음이 하나도 없는 회의**만 지웁니다. 트랙이 하나라도 있으면
    409 로 거절합니다 — 소리는 다시 못 만들고, 그 소리가 발화·후보·업무·
    기여도로 이어져 있습니다. 「녹음한 것을 지우기」는 **다른 문**이고
    (`POST /api/projects/{id}/me/data`), 그건 개인정보 파기 절차입니다.

    ⚠️ 그래서 판정은 상태 하나가 아니라 **트랙 수**입니다. 상태만 보면
    `pending` 인데 이미 트랙이 붙은 회의(녹음 중 참가)가 새어 나갑니다.
    """
    meeting = _load_meeting(session, meeting_id)
    _require_can(session, meeting.project_id, user, permissions.Action.DELETE_MEETING)

    tracks = session.scalars(
        select(m.MeetingTrack).where(m.MeetingTrack.meeting_id == meeting_id)
    ).all()
    if tracks:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"녹음이 {len(tracks)}건 담긴 회의는 무를 수 없습니다 — "
            "소리는 다시 만들 수 없습니다. 내 녹음을 지우려면 설정의 "
            "「내 녹음과 성문 지우기」를 쓰세요.",
        )
    if meeting.status not in ("pending", "recording"):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"이미 처리에 들어간 회의는 무를 수 없습니다 (지금 {meeting.status})",
        )

    # ⚠️ **지운 것도 기록에 남깁니다.** 회의가 목록에서 사라지면 「내가
    #    본 그 회의가 어디 갔지」가 남습니다 — 활동 기록이 그 답입니다.
    session.add(
        m.AuditLog(
            project_id=meeting.project_id,
            actor_id=user.id,
            action="meeting_discarded",
            # ⚠️ 이 저장소의 회의 target 은 `meetings/{id}` 입니다 — 처음에
            #    `meeting:{id}` 라고 적었고 `KNOWN_TARGET_KINDS` 짝 가드가
            #    잡았습니다(결함 297 이 둔 그 가드입니다).
            target=f"meetings/{meeting.id}",
            before={"title": meeting.title, "status": meeting.status},
            after=None,
            at=datetime.now(UTC),
        )
    )
    # ⛔ **딸린 것을 같이 치웁니다** (결함 430).
    #
    #    `meetings.id` 는 `AUTOINCREMENT` 없는 SQLite ROWID 라 **맨 위 행을
    #    지우면 다음 회의가 그 번호를 받습니다.** 「잘못 연 회의를 무르고
    #    새로 연다」는 두 번 클릭이라 흔합니다.
    #
    #    치우지 않으면 지워진 회의를 가리키던 행이 **다음 회의의 것**이
    #    됩니다. 재현했습니다 — 무른 회의의 30분 전 알림이 살아남아
    #
    #        곧 회의가 시작됩니다 — L2 한명 미참가        ← 예정된 적 없는 회의
    #
    #    라고 적고, 눌러 가면 **엉뚱한 회의의 로비**가 조용히 열렸습니다.
    #
    # ⚠️ 트랙이 0건인 것은 위에서 이미 막았으므로 여기 남는 것은
    #    **소리와 무관한 딸림**뿐입니다 — 동의·알림·회의록. 소리에서
    #    나오는 것(발화·후보·결정)은 트랙 없이는 생길 수 없습니다.
    for dependent in (m.RecordingConsent, m.Notification, m.Report):
        session.execute(delete(dependent).where(dependent.meeting_id == meeting.id))

    session.delete(meeting)
    session.commit()
    from teamflow.call.captions import caption_rooms

    background_tasks.add_task(
        caption_rooms.evict_meeting, meeting_id, reason="회의가 삭제되었습니다"
    )
    background_tasks.add_task(
        call_rooms.rooms.evict_meeting, meeting_id, reason="회의가 삭제되었습니다"
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _is_stale_processing_meeting(session: Session, meeting: m.Meeting) -> bool:
    if meeting.status != m.MeetingStatus.PROCESSING.value:
        return False
    latest_track_end = session.scalar(
        select(func.max(m.MeetingTrack.ended_at)).where(
            m.MeetingTrack.meeting_id == meeting.id
        )
    )
    ref_time = (
        meeting.processing_started_at
        or latest_track_end
        or meeting.started_at
        or meeting.created_at
    )
    return ref_time is not None and (datetime.now(UTC) - as_utc(ref_time)) >= timedelta(minutes=10)


@app.post("/api/meetings/{meeting_id}/reprocess", response_model=ReprocessOut)
def reprocess_meeting(
    meeting_id: int,
    request: Request,
    session: DbSession,
    user: CurrentUser,
    settings: AppSettings,
    background_tasks: BackgroundTasks,
) -> ReprocessOut:
    """실패한 회의를 **다시 처리한다** (결함 114).

    ⭐ `failed` 는 **막다른 길이었습니다.** 회의 상태를 쓰는 곳은 다섯인데
    (`queued`·`processing`·`failed`·`needs_review`·`confirmed`) **아무도
    `pending` 으로 되돌리지 않았고**, `try_finalize_meeting` 은
    `status != "pending"` 이면 큐에 넣지 않습니다.

    그런데 화면은 이렇게 말하고 있었습니다.

        처리에 실패했습니다 — 트랙이 온전한지 확인하세요   (actionable: true)

    사람이 가서 확인하고 **트랙이 멀쩡해도 할 수 있는 일이 없었습니다.**
    결함 112 와 같은 모양입니다 — 할 일을 알려 주고 그 일을 할 자리를
    안 주는 것.

    실패는 일시적인 이유로도 납니다(GPU 를 못 잡음·조각 하나가 깨짐·
    워커가 죽음). 그때마다 **그 회의의 기여가 전원에게 영영 빕니다.**

    ## 다시 도는 것이 안전한 이유

    `persist_results_task` 는 재처리 경로를 이미 갖고 있습니다 — 앞판의
    발화·후보·결정·회의 이벤트를 지우고, 발화를 지우기 **전에** 그
    발화에서 나온 기여 이벤트를 먼저 잊습니다. 안 그러면 다시 돌 때마다
    점수가 누적됩니다.

    ⚠️ **사람이 이미 판단한 회의는 거절합니다.** 태스크도 같은 이유로
    `already_reviewed` 를 돌려주지만, 그건 큐에 들어간 **뒤**라 화면에는
    &#34;다시 처리를 시작했습니다&#34; 로 보이고 아무 일도 안 일어납니다.
    여기서 미리 막고 이유를 말합니다.
    """
    _enforce_rate_limit(
        bucket="meeting_reprocess",
        key=f"{user.id}:{_client_ip(request)}",
        limit=10,
        window_sec=60.0,
        settings=settings,
        detail="회의 재처리 요청이 너무 많습니다 — 잠시 뒤 다시 시도해 주세요",
    )
    meeting = _load_meeting_for(session, meeting_id, user)

    stale_processing = _is_stale_processing_meeting(session, meeting)

    if meeting.status not in ("failed", "queued") and not stale_processing:
        # ⚠️ 문구에 `meeting.status` 를 넣지 않습니다. 그건 내부 enum 이고,
        # 그대로 띄우면 결함 78·86 이 반복됩니다. 한국어 어휘표는 화면이
        # 들고 있으므로(`lib/home/next.ts`), 서버는 **조건**만 말합니다.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "처리에 실패했거나 대기 중인 회의만 다시 처리할 수 있습니다",
        )

    reviewed = session.scalar(
        select(func.count())
        .select_from(m.MeetingTaskCandidate)
        .where(
            m.MeetingTaskCandidate.meeting_id == meeting_id,
            m.MeetingTaskCandidate.review_status != "pending",
        )
    )
    if reviewed:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"이미 검토한 업무 후보가 {reviewed}건 있습니다. "
            "다시 처리하면 그 근거가 끊어지므로, 먼저 검토를 되돌려야 합니다",
        )

    before = meeting.status
    meeting.status = "queued"
    session.add(
        m.AuditLog(
            project_id=meeting.project_id,
            actor_id=user.id,
            action="meeting_reprocess_requested",
            target=f"meetings/{meeting_id}",
            before={"status": before},
            after={"status": "queued"},
            at=datetime.now(UTC),
        )
    )
    _enqueue_after_commit(session, meeting_id, background_tasks)

    return ReprocessOut(
        meeting_id=meeting_id,
        status="queued",
        message="다시 처리를 시작했습니다. 잠시 뒤 이 화면을 새로고침하세요.",
    )


@app.get("/api/meetings/{meeting_id}/progress", response_model=MeetingProgressOut)
def get_meeting_progress(
    meeting_id: int, session: DbSession, user: CurrentUser
) -> MeetingProgressOut:
    """처리가 어디까지 갔는지 (감사 #8)."""
    meeting = _load_meeting_for(session, meeting_id, user)
    progress = None
    # 완료·실패·대기 전 상태는 Redis 진행률 조회를 생략해 RTT/타임아웃을 제거한다.
    if meeting.status in ("queued", "processing"):
        client = progress_service.progress_client(get_settings().redis_url)
        progress = progress_service.read_progress(client, meeting_id)
    can_reprocess = (
        meeting.status in ("failed", "queued")
        or _is_stale_processing_meeting(session, meeting)
    )
    return MeetingProgressOut(
        stage=progress.stage if progress else None,
        percent=progress.percent if progress else None,
        detail=progress.detail if progress else "",
        message=progress_service.describe(progress, meeting_status=meeting.status),
        can_reprocess=can_reprocess,
    )


# ══════════════════════════════════════════════════════════════
# 회의 업무 후보 검토 (이어서)
# ══════════════════════════════════════════════════════════════


class MemberOut(BaseModel):
    user_id: int
    name: str
    role_shares: dict[str, float]
    # 이 사람의 GitHub 아이디 (결함 112). 안 이었으면 None —
    # 화면이 "아직 연결 안 됨" 으로 그립니다.
    github_login: str | None = None
    #: 프로젝트 안에서의 권한 (`PROJECT-004`).
    #:
    #: ⚠️ `role_shares` 와 **다른 것**입니다. 그건 기여도 가중치입니다.
    project_role: str = str(vocab.DEFAULT_PROJECT_ROLE)
    #: 지금 붙어 있는가 (`USER-005`). **읽을 때 계산합니다.**
    #:
    #: ⚠️ 과거를 안 보냅니다 — `마지막 접속 3일 전` 은 상태가 아니라
    #: 근태 기록입니다.
    presence: str = str(vocab.PresenceStatus.OFFLINE)
    #: 자기소개 (`USER-004`). 적을 수 있는데 아무도 못 보면 그건
    #: "할 일을 알려 주고 자리를 안 줌" 입니다 — 팀원 목록이 그 자리입니다.
    bio: str | None = None
    #: 프로필 이미지 (`USER-004`) — 데이터 URI 그대로. 팀원은 몇 명이라
    #: 목록에 실어도 몇십 KB 입니다.
    avatar: str | None = None


def _presence_of(session: Session, user_ids: list[int]) -> dict[int, str]:
    """지금 붙어 있는가 (`USER-005`).

    ⚠️ **아무것도 저장하지 않습니다.** 세션의 마지막 요청 시각과 열려
    있는 회의 트랙을 읽어 그때그때 계산합니다. 상태를 행으로 쌓으면 그
    표는 곧 출퇴근부가 되고, 이 제품은 기여를 "무엇을 했는가" 로 재기로
    했습니다 — 옆에 "언제 앉아 있었는가" 가 쌓이면 사람은 둘을 같이
    봅니다.
    """
    if not user_ids:
        return {}

    now = datetime.now(UTC)
    # 사람마다 **제일 최근** 세션. 여러 기기로 들어와 있을 수 있습니다.
    seen: dict[int, datetime] = {}
    for uid, at in session.execute(
        select(m.UserSession.user_id, m.UserSession.last_seen_at).where(
            m.UserSession.user_id.in_(user_ids),
            m.UserSession.revoked_at.is_(None),
            m.UserSession.last_seen_at.is_not(None),
        )
    ).all():
        when = as_utc(at)
        if when is not None and (uid not in seen or when > seen[uid]):
            seen[uid] = when

    # ⚠️ 끝나지 않은 트랙 = 지금 녹음 중. 회의 화면은 요청을 자주 안
    #    보내서, 시간만 보면 회의하는 사람이 자리 비움으로 뜹니다.
    meeting = set(
        session.scalars(
            select(m.MeetingTrack.user_id).where(
                m.MeetingTrack.user_id.in_(user_ids),
                m.MeetingTrack.ended_at.is_(None),
            )
        )
    )

    return {
        uid: str(
            presence.status_of(
                last_seen=seen.get(uid), in_meeting=uid in meeting, now=now
            )
        )
        for uid in user_ids
    }


def _display_name(session: Session, user_id: int) -> str:
    """이름을 부른다. 못 찾으면 **번호로 부르지 않고** 그렇게 말한다.

    ⚠️ 화면이 `사용자 #3` 을 띄우면 사람은 그게 누구인지 모릅니다. 기여도는
    사람 이름 옆에 붙는 값이라 더욱 그렇습니다 (결함 222).
    """
    name = session.scalar(select(m.User.name).where(m.User.id == user_id))
    return name or "이름을 알 수 없는 사람"


def _project_members(session: Session, project_id: int) -> list[MemberOut]:
    rows = session.execute(
        select(m.Member, m.User)
        .join(m.User, m.User.id == m.Member.user_id)
        .where(m.Member.project_id == project_id)
        .order_by(m.Member.id)
    ).all()
    here = _presence_of(session, [member.user_id for member, _ in rows])
    return [
        MemberOut(
            user_id=member.user_id,
            name=user.name,
            role_shares={k: float(v) for k, v in (member.role_shares or {}).items()},
            github_login=member.github_login,
            project_role=member.project_role,
            presence=here.get(member.user_id, str(vocab.PresenceStatus.OFFLINE)),
            bio=user.bio,
            avatar=user.avatar,
        )
        for member, user in rows
    ]


@app.get("/api/projects/{project_id}/members", response_model=list[MemberOut])
def list_project_members(
    project_id: int, session: DbSession, user: CurrentUser
) -> list[MemberOut]:
    """이 프로젝트의 팀원.

    ⭐ **이름은 프로젝트 속성이지 회의 속성이 아닙니다.**

    처음에는 명단 API 가 회의 단위뿐이었습니다(승인 화면이 담당자를 고르려고
    만든 것). 그래서 칸반·기여도 화면을 `?project=N` 만으로 열면 명단을 받을
    길이 없어 **모든 이름이 `사용자 #3` 으로** 떴습니다.

    기여도 화면에서는 특히 나쁩니다 — 사람별 기여를 보여주는 화면인데 이름이
    없고, 이름 순 정렬이 `사용자 #N` 문자열 순으로 바뀝니다.
    """
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)
    return _project_members(session, project_id)


class RolePatch(BaseModel):
    project_role: str


def _member_roles(session: Session, project_id: int) -> list[str]:
    """지금 구성원 전부의 등급. `last_owner_problem` 에 넘길 재료입니다."""
    return list(
        session.scalars(
            select(m.Member.project_role).where(m.Member.project_id == project_id)
        )
    )


def _load_member(session: Session, project_id: int, user_id: int) -> m.Member:
    member = session.scalars(
        select(m.Member).where(
            m.Member.project_id == project_id, m.Member.user_id == user_id
        )
    ).first()
    if member is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "그런 팀원이 없습니다")
    return member


@app.patch(
    "/api/projects/{project_id}/members/{user_id}/role", response_model=MemberOut
)
def change_member_role(
    project_id: int,
    user_id: int,
    payload: RolePatch,
    session: DbSession,
    user: CurrentUser,
) -> MemberOut:
    """남의 권한을 바꾼다 (`PROJECT-003`·`PROJECT-004`).

    ⚠️ **자기 등급을 스스로 올릴 수 없습니다.** 막지 않으면 팀원이
    관리자가 되는 데 아무 절차가 없고, 권한 3단계가 장식이 됩니다.

    ⚠️ **같은 등급끼리도 못 바꿉니다.** 관리자 둘이 서로를 강등할 수
    있으면 먼저 누른 쪽이 이기는 경주가 됩니다.
    """
    actor = _require_can(session, project_id, user, permissions.Action.CHANGE_ROLE)

    try:
        wanted = vocab.ProjectRole(payload.project_role)
    except ValueError:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "그런 권한이 없습니다"
        ) from None

    target = _load_member(session, project_id, user_id)

    if target.user_id == actor.user_id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "자기 권한은 스스로 바꿀 수 없습니다"
        )
    if not permissions.outranks(actor.project_role, target.project_role):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "나보다 높거나 같은 사람은 바꿀 수 없습니다"
        )
    # ⚠️ **올려 주는 것도 자기 위로는 못 합니다.** 안 막으면 관리자가
    #    팀원을 소유자로 만들어 놓고 그 사람을 통해 자기를 올릴 수 있습니다.
    #    단, 소유자는 다른 팀원을 공동 소유자로 올려 소유권을 넘길 수 있습니다.
    actor_role = vocab.ProjectRole(actor.project_role)
    if not (
        actor_role == vocab.ProjectRole.OWNER and wanted == vocab.ProjectRole.OWNER
    ) and permissions.ROLE_RANK[wanted] >= permissions.ROLE_RANK[actor_role]:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "자기보다 높거나 같은 권한은 줄 수 없습니다"
        )

    problem = permissions.last_owner_problem(
        _member_roles(session, project_id), leaving=target.project_role
    )
    if problem is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, problem)

    prev_role = target.project_role
    target.project_role = str(wanted)
    session.add(
        m.AuditLog(
            project_id=project_id,
            actor_id=actor.user_id,
            action="member_role_changed",
            target=f"members/{target.user_id}",
            before={"project_role": prev_role},
            after={"project_role": str(wanted)},
            at=datetime.now(UTC),
        )
    )
    session.flush()
    return next(
        row
        for row in _project_members(session, project_id)
        if row.user_id == user_id
    )


def _remember_departure(
    session: Session, project_id: int, member: m.Member, *, actor_id: int
) -> None:
    """나간 사람이 **어떤 역할이었는지**를 적어 둡니다 (결함 327·328).

    ## 왜 적어야 하는가 — 안 적으면 점수가 움직입니다

    `load_profiles` 는 `members` 행에서만 역할 비중을 읽습니다. 행이 사라지면
    그 사람의 겸직(개발 60% · 디자인 40%)이 **기본 개발자 프로파일로 조용히
    떨어지고**, 같은 순간에 다시 계산해도 몫이 달라집니다. 재 봤습니다 —
    가중치 `task 0.5882 / code 0.4118` → `0.4615 / 0.5385`, 몫
    `24.85% → 24.68%`, 그리고 그만큼을 **남은 두 사람이 나눠 가졌습니다.**

    바로 이 함수를 부르는 자리의 주석이 막겠다고 적은 그 일입니다 —
    「나갔다고 해서 그 사람이 한 일이 없던 일이 되면, **남은 팀의 기여도
    비율이 조용히 부풀고** 회의록에 구멍이 납니다」.

    ## 왜 감사 기록인가

    `audit_logs` 는 이 저장소가 「사라진 것의 이름」을 이미 기억하는 자리
    입니다(결함 320 의 무른 회의). 그리고 내보내기는 **되돌릴 수 없는
    행동**인데 여태 한 줄도 안 남았습니다 — `member_removed` 는 모델
    주석의 어휘에 있으면서 **쓰는 곳이 0곳**이었습니다(실패 ①).

    ⛔ 지어내지 않습니다. `before` 에는 그 순간 행에 **실제로 있던 값**만
    적습니다.
    """
    user = session.get(m.User, member.user_id)
    session.add(
        m.AuditLog(
            project_id=project_id,
            actor_id=actor_id,
            action="member_removed",
            target=f"members/{member.user_id}",
            before={
                "name": user.name if user is not None else None,
                "project_role": member.project_role,
                "role_shares": dict(member.role_shares or {}),
                "github_login": member.github_login,
            },
            after=None,
            at=datetime.now(UTC),
        )
    )


@app.delete(
    "/api/projects/{project_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def remove_member(
    project_id: int,
    user_id: int,
    session: DbSession,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
) -> Response:
    """팀원을 내보낸다 (`PROJECT-003`)."""
    actor = _require_can(session, project_id, user, permissions.Action.REMOVE_MEMBER)
    target = _load_member(session, project_id, user_id)

    if target.user_id == actor.user_id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "프로젝트에서 나가려면 '프로젝트 나가기' 기능을 이용해 주세요",
        )
    if not permissions.outranks(actor.project_role, target.project_role):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "나보다 높거나 같은 사람은 내보낼 수 없습니다"
        )

    _remember_departure(session, project_id, target, actor_id=actor.user_id)
    session.delete(target)
    # 추방된 멤버가 기존 초대 코드로 즉시 재가입하지 못하도록 초대 코드를 자동 회전한다 (BE-SEC-03).
    project = session.get(m.Project, project_id)
    if project is not None:
        project.invite_code = _fresh_invite_code(session)
    session.flush()
    from teamflow.call.captions import caption_rooms

    background_tasks.add_task(
        chat_hub.hub.evict_user, project_id, user_id, reason="프로젝트에서 제외되었습니다"
    )
    background_tasks.add_task(
        call_rooms.rooms.evict_user, project_id, user_id, reason="프로젝트에서 제외되었습니다"
    )
    background_tasks.add_task(
        caption_rooms.evict_user, project_id, user_id, reason="프로젝트에서 제외되었습니다"
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.post(
    "/api/projects/{project_id}/members/me/leave",
    status_code=status.HTTP_204_NO_CONTENT,
)
def leave_project(
    project_id: int,
    session: DbSession,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
) -> Response:
    """스스로 나간다 (`PROJECT-006`)."""
    member = _require_project_member(session, project_id, user)

    # 동시 소유자 탈퇴 레이스 방지 (PostgreSQL 에서는 행 잠금 적용)
    locked_roles = list(
        session.scalars(
            select(m.Member.project_role)
            .where(m.Member.project_id == project_id)
            .order_by(m.Member.id)
            .with_for_update()
        ).all()
    )
    problem = permissions.last_owner_problem(
        locked_roles, leaving=member.project_role
    )
    if problem is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, problem)

    _remember_departure(session, project_id, member, actor_id=member.user_id)
    session.delete(member)
    session.flush()
    from teamflow.call.captions import caption_rooms

    background_tasks.add_task(
        chat_hub.hub.evict_user, project_id, user.id, reason="프로젝트에서 나갔습니다"
    )
    background_tasks.add_task(
        call_rooms.rooms.evict_user, project_id, user.id, reason="프로젝트에서 나갔습니다"
    )
    background_tasks.add_task(
        caption_rooms.evict_user, project_id, user.id, reason="프로젝트에서 나갔습니다"
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class ProgressOut(BaseModel):
    total: int
    finished: int
    #: 끝나지 않았는데 마감이 지난 것.
    overdue: int
    #: 0.0~1.0. ⚠️ 업무가 없으면 **`null`** 입니다 — 0.0 이 아닙니다.
    #: 0을 보내면 화면이 "시작도 안 했다" 로 그리고, 그건 이 저장소가
    #: 제일 하면 안 된다고 정한 것입니다 (측정 불가 ≠ 0점).
    ratio: float | None


class LoadOut(BaseModel):
    """사람별 **미완료** 업무 수.

    ⚠️ **기여도가 아닙니다.** 업무를 많이 맡은 것이 기여가 많은 것이
    아니고, 적게 맡은 것이 게으른 것도 아닙니다. 순서는 **이름 순**이고
    서버가 그렇게 내보냅니다 — 화면이 다시 정렬하면 그게 순위표입니다.
    """

    #: 담당자 없는 업무는 `null` 로 맨 뒤에 옵니다.
    user_id: int | None
    name: str
    open_tasks: int


class RiskSignalOut(BaseModel):
    """위험 신호 하나 (제안서 §4.5).

    ⚠️ **등급이 없습니다.** 규칙으로 센 값에 빨강·노랑을 붙이면 그건
    팀에 대한 판정이 됩니다 — `meeting_events` 와 같은 규칙입니다.

    ⚠️ **문장이 없습니다.** 숫자만 나가고 말은 화면이 만듭니다
    (`lib/analytics/view.ts`). 서버가 문장을 만들면 같은 판단이 두 벌이
    되고, 한글 문구 하나를 고치려고 서버를 배포해야 합니다.
    """

    kind: str
    detail: dict
    #: 눌러서 볼 업무들. ⚠️ 활동 감소만 비어 있습니다 — 그건 **없는 것**에
    #: 대한 신호라 가리킬 업무가 없습니다.
    task_ids: list[int]


class MeetingKindTrendOut(BaseModel):
    """비효율 구간 한 종류의 방향 (`REVIEW-006`).

    ⚠️ **회의별 값이 없습니다.** 앞쪽 절반·최근 절반의 회의당 평균, 그
    둘뿐입니다 — 회의별로 내보내면 화면이 그것으로 **회의 순위표**를
    만들 수 있고, "3주차 회의가 문제였다" 는 그 회의를 연 사람에 대한
    판정으로 읽힙니다. `meeting/trends.py` 머리말 참고.

    ⚠️ **문장이 없습니다** — 위험 신호와 같은 규칙. 말은 화면이 만듭니다.
    """

    kind: str
    early_avg: float
    late_avg: float
    #: 'falling' | 'rising' | 'flat'
    direction: str


class MeetingTrendsOut(BaseModel):
    """팀 단위 회의 추세. 못 재면 **못 잰다고** 말할 재료를 준다."""

    measurable: bool
    #: 분석된 회의 수 (`needs_review`·`confirmed` — 파이프라인이 돈 것만.
    #: 나머지를 넣으면 못 잰 회의가 "구간 0건" 으로 세어집니다)
    meetings_counted: int
    #: 이만큼은 쌓여야 방향을 말한다
    needed: int
    kinds: list[MeetingKindTrendOut]


class ProjectAnalyticsOut(BaseModel):
    progress: ProgressOut
    load: list[LoadOut]
    signals: list[RiskSignalOut]
    #: 회의 개선 추세 (`REVIEW-006`) — 팀 단위 관찰, 판정 없음.
    meeting_trends: MeetingTrendsOut


@app.get(
    "/api/projects/{project_id}/analytics", response_model=ProjectAnalyticsOut
)
def read_project_analytics(
    project_id: int, session: DbSession, user: CurrentUser
) -> ProjectAnalyticsOut:
    """프로젝트가 지금 어떤 상태인가 (정의서 §18 · 제안서 §4.5).

    > **제출 직전이 아니라 진행 중에 문제를 발견한다.**

    ## ⚠️ 표를 안 만듭니다

    위험 신호를 행으로 쌓지 않습니다. 쌓으면 업무를 끝냈는데 "완료율이
    낮습니다" 가 남고, 담당자를 바꿨는데 "한 사람에게 몰려 있습니다" 가
    남습니다. **읽을 때마다 셉니다.**

    ## ⚠️ 재배정을 제안하지 않습니다

    제안서 §4.5 의 다섯째가 "근거 기반 재배정 및 일정 조정 제안" 인데
    **안 만들었습니다.** "김민수의 업무를 이지연에게 넘기세요" 는 사람에
    대한 판정이고, 그중에서도 제일 무거운 것입니다 — 누가 못 하고 있다는
    말이 되니까요. 사실만 내고 어떻게 할지는 팀이 정합니다
    (`AGENTS.md` 불변식 4).
    """
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)
    return ProjectAnalyticsOut(
        **risk_service.read(session, project_id),
        meeting_trends=MeetingTrendsOut(**trend_service.read(session, project_id)),
    )


class RoleIn(BaseModel):
    """역할 비중. `{"developer": 0.7, "planner": 0.3}` 처럼 겸직도 된다."""

    role_shares: dict[str, float]

    model_config = {"extra": "forbid"}


class GithubLoginIn(BaseModel):
    """내 GitHub 아이디 (결함 112).

    빈 문자열은 **연결 해제**입니다 — 잘못 적었을 때 지울 방법이 있어야
    합니다. 그래서 `None`(안 건드림)과 `""`(지움)을 구분합니다.
    """

    github_login: str | None = None

    model_config = {"extra": "forbid"}


@app.patch("/api/projects/{project_id}/members/me", response_model=MemberOut)
def set_my_role(
    project_id: int, payload: RoleIn, session: DbSession, user: CurrentUser
) -> MemberOut:
    """**내** 역할을 정한다.

    ## 왜 필요한가

    가입도 초대도 `role_shares={"developer": 1.0}` 을 하드코딩하고 있었고,
    이걸 바꾸는 API 도 화면도 없었습니다. 그래서 `PLANNER`·`DESIGNER`
    프로파일과 `blended_profile` 은 **실사용 경로로 도달 불가**였고,
    기획자·디자이너 팀원의 기여도가 **개발자 가중치로** 계산됐습니다.

    기획자 프로파일은 코드 0% · 문서 30% 인데 개발자로 계산하면 코드 35% ·
    문서 5% 입니다. 문서만 쓴 사람이 이유 없이 낮게 나옵니다 — 그리고
    **오류는 어디에도 안 납니다.**

    ## ⚠️ 본인만 바꿉니다

    역할은 가중치를 바꾸고, 가중치는 점수를 바꿉니다. 남이 내 역할을
    바꿀 수 있으면 그건 **남의 점수를 바꾸는 일**입니다. 업무를 옮기는
    것(누구나 가능)과 다릅니다 — 업무는 사실의 기록이고 역할은 판단의
    전제입니다.

    그래서 경로가 `/members/me` 입니다. 남의 id 를 넣을 자리 자체가
    없습니다 — 요청 본문의 id 를 믿던 결함(`member_ids`)과 같은 부류를
    설계로 막습니다.

    바꾼 사실은 감사 로그에 남습니다. 역할을 유리한 쪽으로 옮겨 두는
    것도 조작이고, 그건 사람이 볼 수 있어야 합니다.
    """
    from teamflow.contribution.profiles import clean_role_shares

    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)

    try:
        cleaned = clean_role_shares(payload.role_shares)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    member = session.scalars(
        select(m.Member).where(
            m.Member.project_id == project_id, m.Member.user_id == user.id
        )
    ).one()
    before = dict(member.role_shares or {})
    member.role_shares = cleaned

    if before != cleaned:
        session.add(
            m.AuditLog(
                project_id=project_id,
                actor_id=user.id,
                action="weights_changed",
                target=f"members/{user.id}",
                before={"role_shares": before},
                after={"role_shares": cleaned},
                at=datetime.now(UTC),
            )
        )
    session.flush()

    presence_map = _presence_of(session, [user.id])
    return MemberOut(
        user_id=user.id,
        name=user.name,
        role_shares={k: float(v) for k, v in cleaned.items()},
        github_login=member.github_login,
        project_role=member.project_role,
        presence=presence_map.get(user.id, "offline"),
        bio=user.bio,
        avatar=user.avatar,
    )


@app.patch("/api/projects/{project_id}/members/me/github", response_model=MemberOut)
def set_my_github_login(
    project_id: int, payload: GithubLoginIn, session: DbSession, user: CurrentUser
) -> MemberOut:
    """내 GitHub 아이디를 이 프로젝트의 나에게 잇는다 (결함 112).

    ⭐ **이 칸에 값을 넣는 코드가 저장소에 0곳이었습니다.** 읽는 곳은
    넷인데(이벤트 배분·백필·업무↔PR·연결 진단) 쓰는 곳은 시드와
    테스트뿐이었습니다. 실제로 배포하면 이 칸은 영원히 NULL 이고,
    그러면 **아무의 PR 도 주인을 못 찾습니다** — 오류 없이 기여도만
    빕니다. 연결 진단은 이미 "GitHub 계정을 연결하지 않은 팀원이
    있습니다" 라고 경고하고 있었는데, **연결할 자리가 없었습니다.**

    ## 남의 아이디를 못 쓰게 한다

    ⚠️ 이건 예의 문제가 아니라 **점수 문제**입니다. 남의 로그인을 적으면
    그 사람의 PR·리뷰가 통째로 내 기여로 들어옵니다. 그래서 한 프로젝트
    안에서 같은 아이디를 둘이 쓸 수 없습니다 — **대소문자를 무시하고**
    비교합니다(`MinSu` 와 `minsu` 는 GitHub 에서 같은 사람입니다).

    ⚠️ 이 검사가 **소유 증명은 아닙니다.** 아무도 안 쓴 아이디라면 남의
    것이라도 적을 수 있습니다. 진짜 증명은 GitHub OAuth 가 필요한데
    이 환경에는 네트워크가 없습니다 — `docs/17` §C 에 적어 뒀습니다.
    대신 **바꿀 때마다 감사 로그에 남깁니다.** 기여도 분쟁에서 필요한
    것은 지금 값이 아니라 누가 언제 그렇게 적었는가입니다.

    경로가 `/members/me/...` 인 것은 역할 저장과 같은 이유입니다 —
    **남의 id 를 넣을 자리 자체를 안 만듭니다.**
    """
    from teamflow.github.identity import clean_github_login, same_login

    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)

    try:
        cleaned = clean_github_login(payload.github_login)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    members = session.scalars(
        select(m.Member).where(m.Member.project_id == project_id)
    ).all()
    mine = next(row for row in members if row.user_id == user.id)

    if cleaned is not None:
        taken = any(
            row.user_id != user.id and same_login(row.github_login, cleaned)
            for row in members
        )
        if taken:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                # ⚠️ 조사를 붙이지 않는 문장으로 씁니다. 아이디는 영문·숫자로
                # 끝나 받침이 갈리는데, 서버에는 조사 계산기가 없습니다 —
                # 만들면 화면과 **두 벌**이 됩니다. `josa.ts` 가 스스로
                # 권하는 대로 문장을 바꾸는 쪽을 택했습니다.
                f"'{cleaned}' — 이 프로젝트의 다른 팀원이 이미 쓰고 있는 아이디입니다",
            )

    before = mine.github_login
    mine.github_login = cleaned

    if before != cleaned:
        # ⭐ **누가 어떤 GitHub 계정을 자기 것이라고 했는가**를 남긴다.
        # 이 한 줄이 바뀌면 그 사람의 기여도가 통째로 바뀝니다.
        session.add(
            m.AuditLog(
                project_id=project_id,
                actor_id=user.id,
                action="github_login_changed",
                target=f"members/{user.id}",
                before={"github_login": before},
                after={"github_login": cleaned},
                at=datetime.now(UTC),
            )
        )
        if cleaned:
            # 소급 적용: 기존에 저장된 GitHub 이벤트 중 작성자 아이디가 일치하지만
            # actor_user_id 가 비어 있던 이벤트를 찾아 연결한다.
            unlinked = session.scalars(
                select(m.GithubEvent).where(
                    m.GithubEvent.project_id == project_id,
                    m.GithubEvent.actor_user_id.is_(None),
                )
            ).all()
            for evt in unlinked:
                if evt.actor_login and evt.actor_login.lower() == cleaned.lower():
                    evt.actor_user_id = user.id
                    if evt.event_type == str(vocab.GithubEventKind.PR_MERGED):
                        _enqueue_github_after_commit(session, evt.id)
    session.flush()

    presence_map = _presence_of(session, [user.id])
    return MemberOut(
        user_id=user.id,
        name=user.name,
        role_shares={k: float(v) for k, v in (mine.role_shares or {}).items()},
        github_login=mine.github_login,
        project_role=mine.project_role,
        presence=presence_map.get(user.id, "offline"),
        bio=user.bio,
        avatar=user.avatar,
    )


@app.get("/api/projects/{project_id}/me/voiceprint")
def get_my_voiceprint(project_id: int, session: DbSession, user: CurrentUser) -> dict[str, Any]:
    """과거 저장 상태. 멀티트랙에서는 성문으로 본인을 판정하지 않습니다."""
    _require_project_member(session, project_id, user)
    vp = session.scalar(
        select(m.Voiceprint).where(
            m.Voiceprint.project_id == project_id,
            m.Voiceprint.user_id == user.id,
        )
    )
    return {
        "enrolled": vp is not None and vp.revoked_at is None and bool(vp.embedding),
        "has_stored_data": vp is not None and bool(vp.embedding),
        "supported": False,
        "dimension": len(vp.embedding) if vp and vp.revoked_at is None else 0,
        "message": ("회의 발언자는 각자의 녹음 트랙으로 구분합니다. "
                    "성문 자동 매칭은 아직 지원하지 않습니다."),
    }


@app.post("/api/projects/{project_id}/me/voiceprint", include_in_schema=False)
def enroll_my_voiceprint(project_id: int, session: DbSession, user: CurrentUser) -> None:
    """FFT 값을 화자 임베딩으로 저장하던 시제품 경로는 받지 않습니다."""
    _require_project_member(session, project_id, user)
    raise HTTPException(
        status.HTTP_409_CONFLICT,
        "성문 자동 매칭은 아직 지원하지 않습니다. 각자의 녹음 트랙으로 참가해 주세요",
    )


@app.delete("/api/projects/{project_id}/me/voiceprint", status_code=204)
def delete_my_voiceprint(project_id: int, session: DbSession, user: CurrentUser) -> Response:
    """예전에 저장한 성문만 폐기합니다. 회의 오디오는 건드리지 않습니다."""
    _require_project_member(session, project_id, user)
    retention.revoke_project_voiceprints_for_user(
        session, user.id, project_id, now=datetime.now(UTC)
    )
    return Response(status_code=204)


@app.get("/api/meetings/{meeting_id}/members", response_model=list[MemberOut])
def list_meeting_members(
    meeting_id: int, session: DbSession, user: CurrentUser
) -> list[MemberOut]:
    """이 회의가 속한 프로젝트의 팀원.

    승인 화면이 담당자를 고르려면 명단이 필요하다. 명단 없이 담당자 id 를
    직접 입력하게 하면 오타 하나로 엉뚱한 사람에게 업무가 붙는다 —
    서버가 `unknown_assignee` 로 막긴 하지만, 애초에 고를 수 있게 하는 게 맞다.
    """
    meeting = _load_meeting_for(session, meeting_id, user)
    # 프로젝트 단위 조회에 위임합니다. 두 곳에 같은 쿼리를 두면 반드시
    # 갈라지고, 갈라지면 화면마다 다른 명단을 보게 됩니다.
    return _project_members(session, meeting.project_id)


class UtteranceOut(BaseModel):
    """근거 발화 한 줄 — **원문과 그 원문을 얼마나 믿을 수 있는가**."""

    id: int
    start_ms: int
    end_ms: int
    text: str
    speaker_id: int | None
    # 이름을 같이 보냅니다. id 만 주면 화면이 명단을 또 받아 와야 하고,
    # 그 명단이 낡으면 같은 발화에 다른 이름이 붙습니다.
    speaker_name: str | None
    # 오프라인 대면(single) 녹음에서 붙은 익명 화자 라벨 ("사람 1", "사람 2" …).
    speaker_label: str | None = None
    # ⚠️ **이 둘을 빼면 안 됩니다.** 화자가 어떻게 정해졌는지가
    # `track`(멀티트랙 확정)인지 `diarization`(미매핑)인지에 따라
    # "누가 말했다" 의 무게가 완전히 다릅니다. 원문만 보여 주고 출처를
    # 감추면, 추측한 화자를 사실처럼 읽게 됩니다.
    speaker_source: str
    speaker_confidence: float | None
    is_overlap: bool
    utterance_type: str | None


@app.get("/api/meetings/{meeting_id}/utterances", response_model=list[UtteranceOut])
def list_utterances(
    meeting_id: int,
    session: DbSession,
    user: CurrentUser,
    ids: str = "",
) -> list[UtteranceOut]:
    """근거 발화의 **원문**. 업무 후보의 `근거 #5` 를 눌렀을 때 펼칠 것.

    ## 왜 이 엔드포인트가 필요했나

    이 제품의 대표 주장은 "기여도 숫자에서 출발해 어느 회의 몇 번째
    발언까지 거슬러 올라갈 수 있다" 입니다. 그런데 발화 **번호**는
    후보에 실려 있었지만 그 번호로 **원문을 가져올 방법이 없었습니다** —
    화면은 `근거 #5` 라고 적어 놓고 눌러도 아무 데도 못 갔습니다.
    말은 하고 그 말을 지킬 자리를 안 준 것입니다.

    ## `ids` 로만 가져옵니다

    회의 전체 대본을 주지 않습니다. 40분 회의면 발화가 수백 개인데,
    지금 필요한 것은 **이 후보의 근거 두세 개**입니다. 전체를 주는 자리는
    `meeting_timeline`(`REVIEW-002`) **하나**입니다 — 예전에는 "전체 대본을
    보는 화면은 아직 없다" 가 이 제한의 전제였는데, 그 화면이 생기면서
    전제가 끝났고, 여기를 넓히는 대신 전체용 자리를 따로 뒀습니다.
    같은 물음에 답하는 문이 둘이 되면 권한·직렬화가 갈라집니다.

    ⚠️ **못 찾은 id 를 조용히 버립니다** — 대신 화면이 알 수 있게
    합니다. 셋을 물었는데 둘이 오면 하나는 이 회의에 없는 것이고,
    그건 후보가 남의 회의 발화를 가리키고 있다는 뜻이라 **숨기면 안 되는
    사실**입니다. 서버가 지어내서 채우지 않고, 화면이 세어서 말합니다.
    """
    _load_meeting_for(session, meeting_id, user)

    wanted: list[int] = []
    for raw in ids.split(","):
        raw = raw.strip()
        if not raw:
            continue
        try:
            wanted.append(int(raw))
        except ValueError:
            # 숫자가 아닌 것은 조용히 버리지 않고 막습니다. 오타 하나로
            # 엉뚱한 결과를 받아 들고 "근거가 없다" 고 읽으면 안 됩니다.
            raise HTTPException(
                status_code=400, detail="ids는 쉼표로 구분한 정수여야 합니다"
            ) from None
    if not wanted:
        return []
    # 상한. 근거는 보통 한둘이고, 목록이 길면 그건 대본 전체를 떠 가려는
    # 것입니다 — 전체는 `meeting_timeline` 이 답합니다.
    if len(wanted) > 50:
        raise HTTPException(status_code=400, detail="한 번에 50개까지만 가져올 수 있습니다")

    rows = (
        session.query(m.Utterance)
        .filter(m.Utterance.meeting_id == meeting_id, m.Utterance.id.in_(wanted))
        .order_by(m.Utterance.start_ms, m.Utterance.id)
        .all()
    )
    return _utterances_out(session, rows)


def _utterances_out(session: Session, rows: list[m.Utterance]) -> list[UtteranceOut]:
    """발화 직렬화 한 벌 — 근거 대화상자와 타임라인이 **같은 것**을 쓴다.

    갈라지면 같은 발화가 화면마다 다른 화자·다른 라벨로 보인다.
    """
    speaker_ids = {r.speaker_id for r in rows if r.speaker_id is not None}
    names: dict[int, str] = {}
    if speaker_ids:
        names = {
            u.id: u.name
            for u in session.query(m.User).filter(m.User.id.in_(speaker_ids)).all()
        }

    return [
        UtteranceOut(
            id=r.id,
            start_ms=r.start_ms,
            end_ms=r.end_ms,
            text=r.text,
            speaker_id=r.speaker_id,
            speaker_name=(
                names.get(r.speaker_id) if r.speaker_id is not None else r.speaker_label
            ),
            speaker_label=r.speaker_label,
            speaker_source=r.speaker_source,
            speaker_confidence=(
                float(r.speaker_confidence) if r.speaker_confidence is not None else None
            ),
            is_overlap=r.is_overlap,
            utterance_type=r.utterance_type,
        )
        for r in rows
    ]


class UtterancePatch(BaseModel):
    speaker_id: int | None = None
    # 오프라인 대면 녹음에서 같은 익명 화자("사람 1") 발화를 한 번에 지정할 때 True
    apply_to_label: bool = False
    model_config = {"extra": "forbid"}


@app.patch(
    "/api/meetings/{meeting_id}/utterances/{utterance_id}",
    response_model=UtteranceOut,
)
def patch_utterance_speaker(
    meeting_id: int,
    utterance_id: int,
    payload: UtterancePatch,
    session: DbSession,
    user: CurrentUser,
) -> UtteranceOut:
    """사람이 발화의 화자를 직접 지정한다 (docs/07 §2.3 ③).

    화자를 사람이 지정하면 `speaker_source='manual'` 로 남고,
    확정된 화자로 세어 기여도 신뢰도에 반영됩니다.
    오프라인 대면 회의에서 `apply_to_label=True` 로 넘기면 같은 익명 화자
    (`사람 1` 등)의 발화를 한 번에 해당 팀원으로 연결합니다.
    """
    meeting = _load_meeting_for(session, meeting_id, user)
    utterance = session.get(m.Utterance, utterance_id)
    if utterance is None or utterance.meeting_id != meeting_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "발화를 찾을 수 없습니다")

    if payload.speaker_id is not None:
        member = session.scalar(
            select(m.Member).where(
                m.Member.project_id == meeting.project_id,
                m.Member.user_id == payload.speaker_id,
            )
        )
        if member is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "해당 사용자는 프로젝트의 구성원이 아닙니다"
            )

    if payload.apply_to_label and utterance.speaker_label:
        targets = list(
            session.scalars(
                select(m.Utterance).where(
                    m.Utterance.meeting_id == meeting_id,
                    m.Utterance.speaker_label == utterance.speaker_label,
                )
            ).all()
        )
    else:
        targets = [utterance]

    # 멀티트랙(개별 기기)으로 화자가 이미 확정된 발화를 덮어쓰는 것은 기여도 수치를
    # 직접 변경할 수 있으므로 관리자 이상 권한만 허용한다.
    if any(t.speaker_source == "track" for t in targets):
        _require_can(session, meeting.project_id, user, permissions.Action.EDIT_PROJECT)

    before_map = [
        {"id": t.id, "speaker_id": t.speaker_id, "speaker_source": t.speaker_source}
        for t in targets
    ]
    if len(targets) > 1:
        target_ids = [t.id for t in targets]
        new_source = (
            "manual"
            if payload.speaker_id is not None
            else ("diarization" if utterance.speaker_label else "manual")
        )
        new_conf = 1.0 if payload.speaker_id is not None else None
        session.execute(
            update(m.Utterance)
            .where(m.Utterance.id.in_(target_ids))
            .values(
                speaker_id=payload.speaker_id,
                speaker_source=new_source,
                speaker_confidence=new_conf,
            )
        )
        for target in targets:
            target.speaker_id = payload.speaker_id
            target.speaker_source = new_source
            target.speaker_confidence = new_conf
    else:
        for target in targets:
            if payload.speaker_id is not None:
                target.speaker_id = payload.speaker_id
                target.speaker_source = "manual"
                target.speaker_confidence = 1.0
            else:
                target.speaker_id = None
                target.speaker_source = "diarization" if target.speaker_label else "manual"
                target.speaker_confidence = None

    session.add(
        m.AuditLog(
            project_id=meeting.project_id,
            actor_id=user.id,
            action="ai_output_corrected",
            target=f"meetings/{meeting_id}/utterances/{utterance_id}",
            before={"utterances": before_map},
            after={
                "speaker_id": payload.speaker_id,
                "apply_to_label": bool(payload.apply_to_label),
                "count": len(targets),
            },
            at=datetime.now(UTC),
        )
    )
    session.flush()
    meeting_contribution_service.sync_utterances_speaker_events(
        session, meeting, targets
    )
    return _utterances_out(session, [utterance])[0]


# ── 타임라인 (`REVIEW-002`) · 구간 재생 (`REVIEW-004`) ─────────


class TimelineAudioOut(BaseModel):
    """이 발화를 **들을** 자리. 못 들으면 필드 자체가 null 이다."""

    track_id: int
    #: 트랙 소리(청크를 이어 붙인 원본) 위의 위치.
    #: ⚠️ `start_ms` 와 다릅니다 — 이어 붙이면 공백이 사라져 뒤가
    #: 앞당겨집니다 (`audio/playback.py`).
    position_ms: int


class TimelineUtteranceOut(UtteranceOut):
    audio: TimelineAudioOut | None = None


class TimelineOut(BaseModel):
    utterances: list[TimelineUtteranceOut]
    #: 이 회의에 들을 수 있는 소리가 하나라도 있는가. 없으면 화면이
    #: **이유를 말해야** 한다 — 재생 버튼이 조용히 안 뜨는 것은
    #: "고장" 으로 읽힌다.
    has_audio: bool


@app.get("/api/meetings/{meeting_id}/timeline", response_model=TimelineOut)
def meeting_timeline(
    meeting_id: int,
    session: DbSession,
    settings: AppSettings,
    user: CurrentUser,
) -> TimelineOut:
    """회의 전체를 시간 순으로 (`REVIEW-002`) — 들을 자리까지 함께.

    ## `list_utterances` 와 왜 갈라져 있나

    저쪽은 「이 후보의 근거 두세 개」 를 답하고, 여기는 「회의가 처음부터
    끝까지 어떻게 흘렀나」 를 답합니다. 전체 대본은 이 자리 **하나**로만
    나갑니다 — 권한 문이 둘이 되면 한쪽만 잠기고, 안 잠긴 쪽이 구멍입니다.

    ## 발화마다 `audio` 가 붙는다 (`REVIEW-004`)

    들을 수 있는 발화에만. 못 듣는 이유 셋(트랙 미지정 · 소리 미보관 ·
    유실 구간)은 `recording_service.playback_map` 참고. 시연 데이터는
    트랙이 없어 전부 null 이고, 그때 `has_audio` 가 거짓이라 화면이
    이유를 말합니다.
    """
    _load_meeting_for(session, meeting_id, user)

    rows = (
        session.query(m.Utterance)
        .filter(m.Utterance.meeting_id == meeting_id)
        .order_by(m.Utterance.start_ms, m.Utterance.id)
        .all()
    )

    store = _chunk_store(settings)
    positions = recording_service.playback_map(session, store, meeting_id=meeting_id)

    return TimelineOut(
        utterances=[
            TimelineUtteranceOut(
                **base.model_dump(),
                audio=(
                    TimelineAudioOut(
                        track_id=positions[base.id].track_id,
                        position_ms=positions[base.id].position_ms,
                    )
                    if base.id in positions
                    else None
                ),
            )
            for base in _utterances_out(session, rows)
        ],
        has_audio=bool(
            recording_service.tracks_with_audio(session, store, meeting_id=meeting_id)
        ),
    )


@app.get("/api/meetings/{meeting_id}/tracks/{track_id}/audio")
def track_audio(
    meeting_id: int,
    track_id: int,
    request: Request,
    session: DbSession,
    settings: AppSettings,
    user: CurrentUser,
) -> Response:
    """트랙 소리 원본 — 청크를 seq 순서로 이어 붙인 webm (`REVIEW-004`).

    HTTP Range (`206 Partial Content`)를 지원해 발화 근거 시점으로 즉시 탐색할 수 있다.
    """
    _load_meeting_for(session, meeting_id, user)
    track = session.get(m.MeetingTrack, track_id)
    if track is None or track.meeting_id != meeting_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "트랙이 없습니다")

    store = _chunk_store(settings)
    seqs = store.stored_seqs(meeting_id, track_id)
    if not seqs:
        # 행이 있어도 파일이 없으면(업로드 전·보존기간 삭제) 들을 수 없다.
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "이 트랙은 소리가 보관돼 있지 않습니다"
        )

    # 청크별 평문 바이트 맵을 확보해 Range 탐색 시 앞 청크를 읽지 않고 건너뛴다.
    chunk_byte_map: dict[int, int] = dict(
        session.execute(
            select(m.TrackChunk.seq, m.TrackChunk.bytes).where(
                m.TrackChunk.track_id == track_id,
                m.TrackChunk.seq.in_(seqs),
            )
        ).all()
    )
    total = store.total_plaintext_bytes(meeting_id, track_id)
    can_jump = (
        bool(seqs)
        and all(chunk_byte_map.get(seq, 0) > 0 for seq in seqs)
        and sum(chunk_byte_map[seq] for seq in seqs) == total
    )
    range_header = request.headers.get("range")
    if range_header and total > 0:
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        if match:
            start_s, end_s = match.groups()
            if start_s == "" and end_s == "":
                return Response(
                    status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
                    headers={"Content-Range": f"bytes */{total}"},
                )
            if start_s == "" and end_s != "":
                suffix = int(end_s)
                if suffix == 0:
                    return Response(
                        status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
                        headers={"Content-Range": f"bytes */{total}"},
                    )
                start = max(0, total - suffix)
                end = total - 1
            else:
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else total - 1
            if start >= total or start > end:
                return Response(
                    status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
                    headers={"Content-Range": f"bytes */{total}"},
                )
            end = min(end, total - 1)
            length = end - start + 1

            def _iter_slice():
                offset = 0
                remaining = length
                if can_jump:
                    for seq in seqs:
                        c_len = chunk_byte_map[seq]
                        if offset + c_len <= start:
                            offset += c_len
                            continue
                        chunk = store.read(meeting_id, track_id, seq)
                        actual_len = len(chunk)
                        s_idx = max(0, start - offset)
                        take = min(actual_len - s_idx, remaining)
                        if take > 0:
                            yield chunk[s_idx : s_idx + take]
                            remaining -= take
                        offset += actual_len
                        if remaining <= 0:
                            break
                    return
                for chunk in recording_service.iter_track_audio(
                    store, meeting_id=meeting_id, track_id=track_id
                ):
                    c_len = len(chunk)
                    if offset + c_len <= start:
                        offset += c_len
                        continue
                    s_idx = max(0, start - offset)
                    take = min(c_len - s_idx, remaining)
                    if take > 0:
                        yield chunk[s_idx : s_idx + take]
                        remaining -= take
                    offset += c_len
                    if remaining <= 0:
                        break

            return StreamingResponse(
                _iter_slice(),
                status_code=status.HTTP_206_PARTIAL_CONTENT,
                media_type="audio/webm",
                headers={
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {start}-{end}/{total}",
                    "Content-Length": str(length),
                    "Cache-Control": "private, no-store",
                },
            )

    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store",
    }
    if total > 0:
        headers["Content-Length"] = str(total)
    return StreamingResponse(
        recording_service.iter_track_audio(
            store, meeting_id=meeting_id, track_id=track_id
        ),
        media_type="audio/webm",
        headers=headers,
    )


class UtteranceTypeCounts(BaseModel):
    """유형별 건수. **원문은 안 나갑니다.**"""

    labels: dict[str, int]
    #: 아직 분류하지 않은 발화 수. ⚠️ `labels["other"]` 와 **다릅니다** —
    #: 앞은 아직 안 잰 것이고 뒤는 재고 나서 모르는 것입니다.
    unclassified: int
    total: int


@app.get(
    "/api/meetings/{meeting_id}/utterance-types", response_model=UtteranceTypeCounts
)
def count_utterance_types(
    meeting_id: int, session: DbSession, user: CurrentUser
) -> UtteranceTypeCounts:
    """이 회의의 발언을 유형별로 센다 (요구사항 정의서 §10 · `REVIEW-005`).

    ## ⚠️ 사람별 건수를 주지 않습니다

    회의 단위 집계만 나갑니다. 사람별로 나가면 화면이 그것으로
    **"누가 제일 많이 제안했나" 표**를 만들 수 있고, 그건 이 저장소가
    금지한 리더보드입니다 (`AGENTS.md` 불변식 1). 서버가 안 주면 화면이
    못 만듭니다 — 화면 코드에는 자동 테스트가 없으므로 **막는 자리는
    여기**입니다.

    ## ⚠️ 대본을 대신하지 않습니다

    숫자만 나갑니다. 위 `list_utterances` 가 `ids` 로만 원문을 주는 것과
    같은 이유이고, 이 엔드포인트로 회의록을 재구성할 수 없습니다.
    """
    _load_meeting_for(session, meeting_id, user)
    counted = meeting_contribution_service.count_by_type(session, meeting_id)
    return UtteranceTypeCounts(**counted)


class ShareOut(BaseModel):
    user_id: int
    name: str
    speaking_ms: int
    #: ⚠️ 못 잰 회의는 `null` 입니다. **0.0 이 아닙니다.**
    ratio: float | None


class SpeakingOut(BaseModel):
    #: ⚠️ **이름 순**입니다. 몫 순으로 정렬하지 않습니다.
    shares: list[ShareOut]
    #: 비중을 말할 만한 회의인가. 거짓이면 화면은 값을 안 그립니다.
    measurable: bool
    #: 한쪽으로 쏠렸는가. ⚠️ **누가인지는 안 보냅니다.**
    skewed: bool



@app.get("/api/meetings/{meeting_id}/speaking", response_model=SpeakingOut)
def read_speaking_shares(
    meeting_id: int, session: DbSession, user: CurrentUser
) -> SpeakingOut:
    """누가 얼마나 말했는가 (정의서 §9 `AI-AUDIO-005` · §12 `AI-REVIEW-007`).

    ## ⚠️ 이 저장소에서 제일 위험한 값입니다

    정의서 `AI-AUDIO-005` 의 예시가 **내림차순 목록**(= 리더보드)인데,
    같은 문서의 `AI-REVIEW-007` 과 `NFR-005` 가 그걸 금지합니다. 요구는
    **값을 만들라**는 것이지 **줄을 세우라**는 것이 아닙니다 (`docs/20` §3).

    그래서 서버가 막습니다.

    * **이름 순으로 내려보냅니다.** 몫 순으로 주면 화면은 그게 뜻있는
      순서라고 믿고 그대로 그립니다
    * **쏠렸는지는 참/거짓 하나**입니다. 누가인지는 안 보냅니다 — 이름을
      실으면 화면이 그걸 적고, 그 순간 "이 회의를 독점한 사람" 표시가
      됩니다. 사실은 목록에 다 있으니 사람이 보고 판단하면 됩니다
    * **짧은 회의는 `measurable: false`** 입니다. 3분짜리에서 나온 70%
      를 보여 주면 사람은 그걸 경향으로 읽습니다

    ⚠️ **저장하지 않습니다.** 발화에서 읽을 때마다 셉니다 — 발화를
    지우면 비중도 같이 사라져야 합니다(동의 철회).

    ⚠️ 기여도에 안 들어갑니다. `docs/05` §5 가 "총 발언 시간 = 점수 아님
    (참고 표시만)" 으로 정해 뒀습니다.
    """
    meeting = _load_meeting_for(session, meeting_id, user)

    # ⚠️ **이름 순**으로 사람을 고정합니다. 여기서 순서가 정해지고,
    #    아래 `shares()` 는 이 순서를 그대로 지킵니다.
    active_members = list(
        session.execute(
            select(m.User.id, m.User.name)
            .join(m.Member, m.Member.user_id == m.User.id)
            .where(m.Member.project_id == meeting.project_id)
        ).all()
    )
    names = {int(uid): str(name) for uid, name in active_members}

    spans = [
        speaking.Span(user_id=uid, start_ms=start, end_ms=end)
        for uid, start, end in session.execute(
            select(m.Utterance.speaker_id, m.Utterance.start_ms, m.Utterance.end_ms)
            .where(
                m.Utterance.meeting_id == meeting_id,
                m.Utterance.speaker_id.is_not(None),
            )
        ).all()
        if uid is not None
    ]

    # 퇴장한 팀원의 발화도 비중 계산에서 누락하지 않고 이름 순으로 포함한다.
    extra_ids = {s.user_id for s in spans if s.user_id not in names}
    if extra_ids:
        for uid, name in session.execute(
            select(m.User.id, m.User.name).where(m.User.id.in_(extra_ids))
        ).all():
            names[int(uid)] = str(name)

    ordered_ids = [uid for uid, _ in sorted(names.items(), key=lambda row: row[1])]
    computed = speaking.shares(spans, ordered_ids)
    return SpeakingOut(
        shares=[
            ShareOut(
                user_id=s.user_id,
                name=names.get(s.user_id, f"사용자 #{s.user_id}"),
                speaking_ms=s.speaking_ms,
                ratio=s.ratio,
            )
            for s in computed
        ],
        measurable=speaking.measurable(computed),
        skewed=speaking.skewed(computed),
    )


def _candidate_out(r: m.MeetingTaskCandidate) -> CandidateOut:
    return CandidateOut(
        id=r.id,
        title=r.title,
        assignee_hint=r.assignee_hint,
        assignee_id=r.assignee_id,
        deadline=r.deadline.date() if isinstance(r.deadline, datetime) else r.deadline,
        confidence=float(r.confidence),
        evidence_utterance_ids=list(r.evidence_utterance_ids or []),
        review_status=r.review_status,
        warnings=list(r.warnings or []),
    )


@app.get("/api/meetings/{meeting_id}/candidates", response_model=list[CandidateOut])
def list_candidates(
    meeting_id: int, session: DbSession, user: CurrentUser
) -> list[CandidateOut]:
    """검토 대기 중인 업무 후보. 확신도가 낮은 것부터 나온다."""
    _load_meeting_for(session, meeting_id, user)
    rows = approval_service.pending_candidates(session, meeting_id)
    return [_candidate_out(r) for r in rows]


@app.post(
    "/api/meetings/{meeting_id}/candidates",
    response_model=CandidateOut,
    status_code=status.HTTP_201_CREATED,
)
def create_candidate(
    meeting_id: int, payload: CandidateCreateIn, session: DbSession, user: CurrentUser
) -> CandidateOut:
    """전사 발화를 근거로 대기 중인 업무 후보를 추가한다.

    **칸반 업무로 곧바로 만들지 않고** `pending` 후보로만 추가해, 반드시
    사람의 검토·승인 흐름(`candidates/review`)을 거치도록 한다.
    """
    meeting = _load_meeting_for(session, meeting_id, user)
    title = payload.title.strip()
    if not title:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "업무 제목을 입력하세요")

    utterance = session.get(m.Utterance, payload.source_utterance_id)
    if utterance is None or utterance.meeting_id != meeting_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "이 회의의 발화를 찾을 수 없습니다")

    assignee_hint: str | None = None
    if payload.assignee_id is not None:
        member = session.scalars(
            select(m.Member).where(
                m.Member.project_id == meeting.project_id,
                m.Member.user_id == payload.assignee_id,
            )
        ).first()
        if member is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "프로젝트 팀원만 담당자로 고를 수 있습니다"
            )
        assignee_user = session.get(m.User, payload.assignee_id)
        assignee_hint = assignee_user.name if assignee_user is not None else None

    deadline_dt = (
        datetime(payload.deadline.year, payload.deadline.month, payload.deadline.day, tzinfo=UTC)
        if payload.deadline is not None
        else None
    )

    row = m.MeetingTaskCandidate(
        meeting_id=meeting_id,
        title=title,
        assignee_hint=assignee_hint,
        assignee_id=payload.assignee_id,
        deadline=deadline_dt,
        confidence=1.0,
        evidence_utterance_ids=[utterance.id],
        warnings=[],
        review_status=approval_service.CandidateStatus.PENDING.value,
    )
    session.add(row)
    if meeting.status == m.MeetingStatus.CONFIRMED.value:
        meeting.status = m.MeetingStatus.NEEDS_REVIEW.value
    session.flush()
    return _candidate_out(row)


@app.post("/api/meetings/{meeting_id}/candidates/review", response_model=ReviewResult)
def review(
    meeting_id: int, payload: ReviewPayload, session: DbSession, user: CurrentUser
) -> ReviewResult:
    """후보 승인/거절.

    **승인된 것만 칸반에 등록된다.** AI가 만든 업무가 사람을 거치지 않고
    tasks 로 가는 경로는 존재하지 않는다.
    """
    meeting = _load_meeting_for(session, meeting_id, user)

    requests = [
        ApprovalRequest(
            candidate_id=item.candidate_id,
            reviewer_id=user.id,
            approve=item.approve,
            title_override=item.title_override,
            assignee_override=item.assignee_override,
            deadline_override=item.deadline_override,
            note=item.note,
        )
        for item in payload.items
    ]

    outcome = approval_service.review_candidates(
        session,
        project_id=meeting.project_id,
        meeting_id=meeting_id,
        requests=requests,
    )

    task_ids = session.scalars(
        live.live_task_ids().where(
            m.Task.origin_candidate_id.in_([t.origin_candidate_id for t in outcome.approved])
        )
    ).all() if outcome.approved else []

    return ReviewResult(
        approved_task_ids=list(task_ids),
        approved_count=len(outcome.approved),
        failures={cid: [e.value for e in errs] for cid, errs in outcome.failures.items()},
    )


# ══════════════════════════════════════════════════════════════
# GitHub 웹훅
# ══════════════════════════════════════════════════════════════


@app.post("/api/github/webhook", status_code=status.HTTP_202_ACCEPTED)
async def github_webhook(
    request: Request,
    session: DbSession,
    settings: AppSettings,
    x_github_event: Annotated[str | None, Header()] = None,
    x_github_delivery: Annotated[str | None, Header()] = None,
    x_hub_signature_256: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    """GitHub 웹훅 수신.

    서명 검증이 첫 번째 관문이다. 이게 없으면 누구나
    "내가 PR 50개를 병합했다"고 POST 할 수 있다.
    """
    body = await _read_bounded_body(
        request,
        5 * 1024 * 1024,
        too_large_detail="웹훅 본문이 너무 큽니다 (최대 5MB)",
    )

    try:
        gh.verify_signature(body, x_hub_signature_256, settings.require_webhook_secret())
    except gh.WebhookError as exc:
        # 401. 무엇이 틀렸는지 자세히 알려주지 않는다.
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "서명 검증 실패") from exc
    except RuntimeError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "웹훅이 설정되지 않았습니다"
        ) from exc

    if not x_github_event or not x_github_delivery:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "필수 헤더가 없습니다")

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "올바른 JSON 본문이 아닙니다") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "올바른 JSON 객체 본문이 아닙니다")

    def _process_webhook() -> dict[str, Any]:
        if x_github_event in {"installation", "installation_repositories"}:
            github_connection_service.record_installation(session, x_github_event, payload)
        delivered_repo = (payload.get("repository") or {}).get("full_name")
        project = None
        if delivered_repo:
            project = github_connection_service.record_delivery(
                session,
                repo=delivered_repo,
                installation_id=(payload.get("installation") or {}).get("id"),
            )

        normalized = gh.normalize(x_github_event, x_github_delivery, payload)
        if normalized is None:
            return {"status": "ignored", "event": x_github_event}

        if project is None:
            return {"status": "ignored", "reason": "unlinked_repo"}

        exists = session.scalar(
            select(m.GithubEvent.id).where(
                m.GithubEvent.repo == normalized.repo,
                m.GithubEvent.event_type == normalized.event_type,
                m.GithubEvent.delivery_id == normalized.delivery_id,
            )
        )
        if exists:
            return {"status": "duplicate", "event_id": exists}

        actor_user_id = session.scalar(
            select(m.Member.user_id).where(
                m.Member.project_id == project.id,
                func.lower(m.Member.github_login) == normalized.actor_login.lower(),
            )
        )

        row = m.GithubEvent(
            project_id=project.id,
            delivery_id=normalized.delivery_id,
            repo=normalized.repo,
            event_type=normalized.event_type,
            actor_login=normalized.actor_login,
            actor_user_id=actor_user_id,
            ref=normalized.ref,
            payload=normalized.payload,
            occurred_at=normalized.occurred_at,
        )
        session.add(row)
        session.flush()

        linked = task_link_service.link_pull_request(session, row)

        queued = False
        if normalized.event_type == str(vocab.GithubEventKind.PR_MERGED):
            _enqueue_github_after_commit(session, row.id)
            queued = True

        return {
            "status": "accepted",
            "event_id": row.id,
            "event_type": normalized.event_type,
            "linked_user": actor_user_id,
            "queued": queued,
            "linked_tasks": [ref.task_id for ref in linked],
        }

    return await run_in_threadpool(_process_webhook)


# ══════════════════════════════════════════════════════════════
# 칸반 업무
# ══════════════════════════════════════════════════════════════
#
# 승인하면 `tasks` 에 들어가는데 **그걸 읽는 엔드포인트가 없었습니다.**
# 그리고 업무를 완료해도 기여도에 아무 일도 일어나지 않았습니다 —
# 자세한 것은 `services/task_service.py` 의 모듈 주석에 있습니다.


class TaskOriginOut(BaseModel):
    """이 업무가 어느 회의에서 나왔는가. 손으로 만든 업무면 없다."""

    candidate_id: int
    meeting_id: int
    meeting_title: str | None
    evidence_utterance_ids: list[int]


class TaskGithubOut(BaseModel):
    """이 업무로 이어진 GitHub 활동.

    ⚠️ **근거(`why`)를 같이 싣습니다.** 연결만 보여주면 사람은 그걸 믿을지
    말지 정할 수 없고, 틀린 연결을 고칠 수도 없습니다. `#12` 로 추정한
    것과 `TASK-12` 가 적혀 있던 것은 신뢰도가 다릅니다.
    """

    event_id: int
    repo: str
    #: PR 번호. 본문에서 못 읽으면 None.
    number: int | None
    title: str | None
    actor_login: str
    merged_at: UtcDatetime
    #: 1.0 이면 확정, 그 아래는 추정.
    relevance: float
    confirmed: bool
    why: str


class TaskOut(BaseModel):
    id: int
    title: str
    #: 맡은 사람들. 비어 있으면 담당자가 없는 업무입니다 (`TASK-006`).
    #:
    #: ⚠️ **이름 순으로 나갑니다. 화면은 다시 정렬하지 않습니다.** 넣은
    #: 순서로 주면 화면이 맨 앞을 "주담당" 으로 그리게 되고, 그런 것은
    #: 없습니다.
    assignee_ids: list[int]
    status: str
    #: 무엇부터 볼 것인가. **작을수록 급합니다** (`vocab.TaskPriority`).
    priority: int
    start_date: date | None = None
    deadline: date | None
    completed_at: UtcDatetime | None
    origin: TaskOriginOut | None
    #: 선행 업무 ID 목록 (`ANALYTICS-005`).
    blocked_by: list[int] = Field(default_factory=list)
    #: 사람이 PR 에 적어야 하는 표식. 안 보여주면 아무도 안 적습니다.
    marker: str = ""
    github: list[TaskGithubOut] = Field(default_factory=list)


class TaskBoardOut(BaseModel):
    project_id: int
    statuses: list[str]
    tasks: list[TaskOut]
    #: 이 보드에 **담당자로 남아 있지만 지금은 팀원이 아닌** 사람들.
    #:
    #: ⛔ 이게 없어서 나간 사람이 맡았던 카드가 「**사용자 #3**」으로
    #:    떴습니다 (결함 308). 화면은 담당자 이름을 `/members` 로 찾는데
    #:    그 목록은 **지금 구성원**뿐이라 나간 사람이 없습니다.
    #:
    #: ⚠️ `/members` 에 나간 사람을 섞지 **않습니다.** 그 목록은 담당자를
    #:    고르는 자리에도 쓰여서, 섞으면 떠난 사람에게 새 일을 맡길 수
    #:    있게 됩니다. 이름을 부르는 것과 고르는 것은 다른 일입니다.
    former_assignees: list[dict[str, Any]] = Field(default_factory=list)


def _github_for_tasks(
    session: Session, task_ids: list[int]
) -> dict[int, list[TaskGithubOut]]:
    out: dict[int, list[TaskGithubOut]] = {}
    for task_id, pairs in task_link_service.links_for_tasks(session, task_ids).items():
        # `event` 로 이름 짓지 않습니다 — 이 모듈은 sqlalchemy 의 `event` 를
        # import 하고 있어서 조용히 가려집니다.
        for link, row in pairs:
            pull = (row.payload or {}).get("pull_request") or {}
            relevance = float(link.relevance)
            out.setdefault(task_id, []).append(
                TaskGithubOut(
                    event_id=row.id,
                    repo=row.repo,
                    number=pull.get("number"),
                    title=pull.get("title"),
                    actor_login=row.actor_login,
                    merged_at=row.occurred_at,
                    relevance=relevance,
                    confirmed=relevance >= gh_linking.CONFIRMED_THRESHOLD,
                    why=gh_linking.describe_source(link.link_source),
                )
            )
    return out


@app.get("/api/projects/{project_id}/tasks", response_model=TaskBoardOut)
def list_tasks(project_id: int, session: DbSession, user: CurrentUser) -> TaskBoardOut:
    """칸반 보드가 읽는 목록.

    **어느 회의에서 나왔는지와 어느 PR 로 끝났는지를 같이 싣습니다.** 그게
    없으면 이 화면은 그냥 할 일 목록이고, 이 프로젝트의 주장
    (회의 결정 → 칸반 업무 → GitHub 활동)을 화면에서 확인할 방법이 없습니다.
    """
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)

    rows = task_service.list_tasks(session, project_id)
    github = _github_for_tasks(session, [row["id"] for row in rows])

    # 담당자로 남아 있는데 지금 구성원이 아닌 사람의 **이름**을 같이 싣습니다
    # (결함 308). 안 실으면 화면이 그 자리에 「사용자 #3」을 적습니다.
    current = {
        uid
        for uid in session.scalars(
            select(m.Member.user_id).where(m.Member.project_id == project_id)
        ).all()
    }
    departed = sorted(
        {uid for row in rows for uid in (row.get("assignee_ids") or [])} - current
    )
    departed_names: dict[int, str] = {}
    if departed:
        departed_names = {
            int(uid): name
            for uid, name in session.execute(
                select(m.User.id, m.User.name).where(m.User.id.in_(departed))
            ).all()
            if name
        }

    return TaskBoardOut(
        project_id=project_id,
        statuses=list(task_service.STATUSES),
        tasks=[
            TaskOut(
                **row,
                marker=gh_linking.task_marker(row["id"]),
                github=github.get(row["id"], []),
            )
            for row in rows
        ],
        former_assignees=[
            {"user_id": uid, "name": departed_names.get(uid) or f"사용자 #{uid}"}
            for uid in departed
        ],
    )


class TaskCreateIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    status: str = Field(default="todo")
    priority: int = Field(default=int(vocab.TASK_PRIORITY_DEFAULT))
    start_date: date | None = None
    deadline: date | None = None
    assignee_ids: list[int] = Field(default_factory=list, max_length=50)
    blocked_by: list[int] = Field(default_factory=list, max_length=50)


@app.post(
    "/api/projects/{project_id}/tasks",
    response_model=TaskOut,
    status_code=status.HTTP_201_CREATED,
)
def create_task(
    project_id: int,
    payload: TaskCreateIn,
    session: DbSession,
    user: CurrentUser,
) -> TaskOut:
    """새 업무를 생성한다 (수동 생성)."""
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)

    try:
        task = task_service.create_task(
            session,
            project_id=project_id,
            actor_id=user.id,
            title=payload.title,
            status=payload.status,
            priority=payload.priority,
            start_date=payload.start_date,
            deadline=payload.deadline,
            assignee_ids=payload.assignee_ids,
            blocked_by=payload.blocked_by,
        )
    except task_service.TaskError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    if payload.assignee_ids:
        notification_service.record_assignment(
            session, task, list(dict.fromkeys(payload.assignee_ids)), actor_id=user.id
        )

    created = task_service.get_task_dict(session, project_id, task.id)
    if created is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "업무 생성 실패")
    return TaskOut(
        **created,
        marker=gh_linking.task_marker(task.id),
        github=[],
    )


class TaskPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    status: str | None = None
    start_date: date | None = None
    # `deadline` 은 None 이 두 뜻이라 따로 받는다 — 아래 엔드포인트 주석 참조.
    deadline: date | None = None
    #: `TASK-007`. 넷 중 하나(0 긴급 ~ 3 낮음). 지울 수 있는 값이 아니라
    #: `deadline` 같은 "있었는가" 구분이 필요 없습니다.
    priority: int | None = None
    blocked_by: list[int] | None = None
    reason: str | None = Field(default=None, max_length=300)


class TaskAssigneesIn(BaseModel):
    """담당자를 이 목록으로 바꾼다 (`TASK-006`).

    ⚠️ **더하기·빼기가 아니라 통째로 바꿉니다.** 더하기만 있으면 화면은
    "지금 목록" 과 "보낼 목록" 의 차이를 스스로 계산해야 하고, 그 계산이
    두 곳(더하기·빼기)으로 갈라집니다. 빈 목록은 "담당자 없음" 입니다.
    """

    user_ids: list[int] = Field(default_factory=list, max_length=50)


@app.delete(
    "/api/projects/{project_id}/tasks/{task_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_task(
    project_id: int, task_id: int, session: DbSession, user: CurrentUser
) -> Response:
    """업무를 지운다 (`TASK-003`).

    ⚠️ **팀원도 지울 수 있습니다.** 칸반은 매일 쓰는 화면이고, 잘못 만든
    카드 하나를 지우려고 관리자를 부르게 하면 사람들은 지우는 대신
    **완료로 옮겨 버립니다** — 그러면 진행률이 거짓이 되고 그 숫자가
    기여도와 보고서로 흘러갑니다.

    ⚠️ 행은 남습니다. 사유는 `task_service.delete_task` 에 있습니다.
    """
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_can(session, project_id, user, permissions.Action.DELETE_TASK)

    try:
        task_service.delete_task(
            session, project_id=project_id, task_id=task_id, actor_id=user.id
        )
    except task_service.TaskError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc

    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.patch("/api/projects/{project_id}/tasks/{task_id}", response_model=TaskOut)
def patch_task(
    project_id: int,
    task_id: int,
    payload: TaskPatch,
    session: DbSession,
    user: CurrentUser,
) -> TaskOut:
    """상태·마감일·우선순위 변경.

    `payload.model_fields_set` 으로 명시적 `null` 과 미전달을 구분해
    동기 핸들러에서 이벤트 루프를 막지 않고 처리한다.
    """
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)

    deadline_provided = "deadline" in payload.model_fields_set
    start_date_provided = "start_date" in payload.model_fields_set

    try:
        task = task_service.change_task(
            session,
            project_id=project_id,
            task_id=task_id,
            actor_id=user.id,
            title=payload.title,
            status=payload.status,
            start_date=payload.start_date,
            start_date_provided=start_date_provided,
            deadline=payload.deadline,
            deadline_provided=deadline_provided,
            priority=payload.priority,
            blocked_by=payload.blocked_by,
            reason=payload.reason,
        )
    except task_service.TaskError as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if "찾을 수 없습니다" in str(exc)
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(code, str(exc)) from exc

    updated = task_service.get_task_dict(session, project_id, task.id)
    if updated is None:  # pragma: no cover - 위 검사가 막고 있습니다
        raise HTTPException(status.HTTP_404_NOT_FOUND, "업무를 찾을 수 없습니다")
    return TaskOut(
        **updated,
        marker=gh_linking.task_marker(task.id),
        github=_github_for_tasks(session, [task.id]).get(task.id, []),
    )


@app.put(
    "/api/projects/{project_id}/tasks/{task_id}/assignees", response_model=TaskOut
)
def set_task_assignees(
    project_id: int,
    task_id: int,
    payload: TaskAssigneesIn,
    session: DbSession,
    user: CurrentUser,
) -> TaskOut:
    """담당자를 바꾼다 (`TASK-006` — 담당자는 하나 이상).

    ⚠️ **팀원 누구나 바꿉니다.** 관리자만 할 수 있게 하면 사람들은 담당자를
    안 바꾸고 그냥 남의 이름이 붙은 채로 일합니다 — 그러면 기여 이벤트가
    **일하지 않은 사람에게** 갑니다. 업무 삭제와 같은 판단입니다.

    ⚠️ 바꾼 사실은 감사 로그에 남습니다. 담당자는 기여 이벤트가 누구에게
    가는지를 정하므로, 조용히 바뀌면 안 됩니다.
    """
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)

    try:
        task, _now_ids, added = task_service.set_assignees(
            session,
            project_id=project_id,
            task_id=task_id,
            user_ids=payload.user_ids,
            actor_id=user.id,
        )
    except task_service.TaskError as exc:
        code = (
            status.HTTP_404_NOT_FOUND
            if "찾을 수 없습니다" in str(exc)
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(code, str(exc)) from exc

    # NOTIFICATION-002 — 새로 맡은 사람에게만.
    notification_service.record_assignment(session, task, added, actor_id=user.id)

    updated = task_service.get_task_dict(session, project_id, task.id)
    if updated is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "업무를 찾을 수 없습니다")
    return TaskOut(
        **updated,
        marker=gh_linking.task_marker(task.id),
        github=_github_for_tasks(session, [task.id]).get(task.id, []),
    )


# ══════════════════════════════════════════════════════════════
# 기여도
# ══════════════════════════════════════════════════════════════


class CategoryOut(BaseModel):
    category: str
    raw: float
    team_share: float
    weight: float
    event_count: int
    evidence_ids: list[int]


class MemberScoreOut(BaseModel):
    user_id: int
    role: str
    share: float
    range_low: float
    range_high: float
    confidence: float
    confidence_label: str
    confidence_reasons: list[str]
    categories: list[CategoryOut]
    integrity_flags: list[dict[str, Any]]
    # 측정하지 못한 영역. 0점과 다르다는 걸 화면이 반드시 구분해서 보여야 한다.
    measurement_gaps: list[dict[str, Any]] = Field(default_factory=list)


class ScoreOut(BaseModel):
    algo_version: str
    computed_at: UtcDatetime
    members: list[MemberScoreOut]
    skipped_categories: list[str]
    # ⚠️ 기여 기록은 있는데 **지금 구성원이 아닌** 사람들 (결함 222).
    #    계산에는 **그대로 들어갑니다** — 빼면 남은 사람들의 몫이 조용히
    #    부풀고, 그건 `remove_member` 가 기록을 남겨 두는 이유와 어긋납니다.
    #    여기 이름까지 실어 보내는 것은 화면이 그 줄을 「사용자 #3」 으로
    #    그리지 않게 하기 위해서입니다.
    former_members: list[dict[str, Any]] = Field(default_factory=list)
    # ⚠️ 순위는 의도적으로 제공하지 않는다. docs/07 E2
    notice: str = (
        "이 수치는 활동 기록에 기반한 참고값입니다. 최종 기여도는 팀이 합의하여 확정합니다."
    )


class FinalIn(BaseModel):
    """확정 한 건. `final_value` 를 안 보내면 시스템 값을 그대로 받아들인다."""

    user_id: int
    final_value: float | None = None
    reason: str | None = None

    model_config = {"extra": "forbid"}


class FinalsIn(BaseModel):
    finals: list[FinalIn]

    model_config = {"extra": "forbid"}


class FinalOut(BaseModel):
    user_id: int
    system_value: float
    final_value: float
    adjusted_by: int | None
    reason: str | None
    confirmed_at: UtcDatetime


class FinalsOut(BaseModel):
    run_id: int
    finals: list[FinalOut]
    notice: str = (
        "이 값은 사람이 확정한 것입니다. 시스템 값과 다르면 그 이유가 함께 남습니다."
    )


@app.get("/api/projects/{project_id}/contributions/final", response_model=FinalsOut)
def read_final_contributions(
    project_id: int, session: DbSession, user: CurrentUser
) -> FinalsOut:
    """확정된 기여도. 아직 확정 전이면 `run_id: 0` 에 빈 목록."""
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)

    rows = session.scalars(
        select(m.FinalContribution).where(m.FinalContribution.project_id == project_id)
    ).all()
    return FinalsOut(
        run_id=rows[0].run_id if rows else 0,
        finals=[
            FinalOut(
                user_id=r.user_id,
                system_value=float(r.system_value),
                final_value=float(r.final_value),
                adjusted_by=r.adjusted_by,
                reason=r.reason,
                confirmed_at=r.confirmed_at,
            )
            for r in sorted(rows, key=lambda r: r.user_id)
        ],
    )


@app.post(
    "/api/projects/{project_id}/contributions/final",
    response_model=FinalsOut,
    status_code=status.HTTP_201_CREATED,
)
def confirm_contributions(
    project_id: int, payload: FinalsIn, session: DbSession, user: CurrentUser
) -> FinalsOut:
    """**사람이** 기여도를 확정한다.

    `docs/05` §5 는 "최종 점수를 시스템이 확정" 을 ❌ 로 금지합니다. 그런데
    확정을 남길 자리가 API 에도 화면에도 없어서, 배포 상태에서 존재하는
    값은 시스템이 계산한 숫자뿐이었습니다 — 금지한 쪽으로 실제 동작한
    것입니다.

    ## 여기서 지키는 것

    · **시스템 값을 지우지 않습니다.** `system_value` 와 `final_value` 를
      나란히 남깁니다. 둘이 다르면 나중에 "왜 달랐나" 를 물을 수 있습니다
    · **누가 바꿨는지 남깁니다** (`adjusted_by`). 조정은 판단이고, 판단에는
      주체가 있어야 이의를 제기할 상대가 생깁니다
    · **바꿨으면 이유를 받습니다.** 시스템 값과 다른데 이유가 없으면
      거절합니다 — 근거 없는 조정은 근거 없는 점수와 같습니다
    · 확정 시점의 계산을 `score_runs`·`score_results` 로 **못 박습니다**.
      안 그러면 확정 뒤에 이벤트가 하나 더 들어오는 것만으로 확정값이
      가리키던 근거가 달라집니다

    ## ⚠️ 누가 확정할 수 있는가 — **관리자와 소유자** (결함 392)

    이 자리에는 오래도록 이렇게 적혀 있었습니다 —

    > 지금은 **구성원 누구나**입니다. 이 저장소에 팀장·교수 역할 개념이
    > 아직 없습니다. … **역할이 생기면 여기부터 좁혀야 합니다.**

    그 뒤에 역할이 생겼습니다(`ProjectRole` 셋 · `_ALLOWED` 일곱 갈래).
    **조건이 붙은 결정이었고 그 조건이 충족된 것**이라, 그 문장이 스스로
    시킨 대로 좁힙니다 — 뒤집는 것이 아니라 적어만 두고 간 숙제입니다.

    좁히기 전 상태는 재현했습니다: 평범한 팀원(이하늘)이 자기 몫을 90%,
    나머지 둘을 5%씩으로 확정했고 `201` 이 떨어졌으며 기록은
    「이하늘님이 확정했습니다」였습니다.

    쓰기 라우트 44개를 세어 보니 「팀원 누구나」이면서 **남의 숫자**를
    쓰는 것은 이것 하나입니다(나머지 셋은 경로가 `/me`). 그리고 이
    저장소는 **더 작은 일**을 이미 반대로 정해 뒀습니다 — `set_my_role`
    의 「남이 내 역할을 바꿀 수 있으면 그건 남의 점수를 바꾸는 일입니다」.

    ⚠️ **불변식 ④를 뒤집는 것이 아닙니다.** 「팀이 합의해 확정한다」는
    그대로이고, 정하는 것은 **합의를 기록으로 남기는 손**뿐입니다.
    """
    from teamflow.services import scoring_service

    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_can(session, project_id, user, permissions.Action.CONFIRM_CONTRIBUTIONS)

    result = scoring_service.compute(session, project_id)
    if not result.members:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "확정할 기여도가 없습니다. 활동 기록이 하나도 없습니다",
        )

    if not payload.finals:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "확정할 팀원 기여도가 비어 있습니다"
        )
    seen_uids: set[int] = set()
    dup_uids: list[int] = []
    for item in payload.finals:
        if item.user_id in seen_uids:
            dup_uids.append(item.user_id)
        seen_uids.add(item.user_id)
    if dup_uids:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"같은 팀원을 중복으로 확정할 수 없습니다: {sorted(set(dup_uids))}",
        )

    members = {
        uid
        for uid in session.scalars(
            select(m.Member.user_id).where(m.Member.project_id == project_id)
        ).all()
    }
    # 과거 활동이 남아 계산 결과에 포함된 퇴장 팀원(former_members)도 함께 확정할 수 있다.
    allowed_users = members | set(result.members.keys())
    unknown = sorted({f.user_id for f in payload.finals} - allowed_users)
    if unknown:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"이 프로젝트의 구성원이 아닙니다: {unknown}"
        )

    now = datetime.now(UTC)
    run = scoring_service.persist_run(session, project_id, result, now=now)

    # 확정은 **덮어쓴다**. 다시 확정하면 새 run 을 가리키게 된다 —
    # 이전 확정이 어떤 계산 위에서 이뤄졌는지는 감사 로그에 남는다.
    existing = {
        row.user_id: row
        for row in session.scalars(
            select(m.FinalContribution).where(
                m.FinalContribution.project_id == project_id
            )
        ).all()
    }

    for item in payload.finals:
        score = result.members.get(item.user_id)
        # 계산 결과에 없는 구성원 = 활동 기록이 0건. 시스템 값은 0 이지만
        # 그건 "안 했다" 가 아니라 "이 계산에 잡힌 게 없다" 다.
        system_value = round(score.share, 3) if score else 0.0

        # ⛔ **위 주석을 적어 놓고 0 을 그대로 확정하고 있었습니다** (결함 307).
        #
        #    갓 만든 프로젝트에서 [이 값으로 확정] 을 누르면 201 이 떨어지고
        #    `final_value = 0` 이 남았습니다. 그리고 최종 보고서가 이렇게
        #    나갔습니다 —
        #
        #        김민수  개발
        #          측정하지 못했습니다
        #          수집된 활동 데이터가 없습니다
        #          팀 확정 0%            ← 두 줄 아래
        #
        #    한 문서가 "못 쟀다" 와 "0% 로 확정" 을 같이 말합니다. 불변식
        #    ③(측정 불가 ≠ 0점)이 **팀 밖으로 나가는 문서**에서 깨진 것입니다.
        #
        #    ⚠️ 팀이 **직접 0 을 적는 것**은 막지 않습니다 — 그건 사람의
        #    판단이고 사유와 함께 남습니다(불변식 ④). 막는 것은 **시스템
        #    값을 그대로 받아들이는 것**입니다: 잰 것이 없으면 받아들일
        #    값 자체가 없습니다.
        #
        #    ⚠️ 판정은 화면의 `nothingMeasured` 와 같은 것을 봅니다 —
        #    범주가 하나도 없는가. 화면은 미리 말해 주기만 하고, 거절은
        #    여기서 합니다(멘션과 같은 갈래 — 서버가 정합니다).
        if item.final_value is None and (score is None or not score.categories):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "아직 잰 것이 없어 시스템 값이 없습니다 — 확정하려면 값을 "
                f"직접 적고 이유를 남기세요 (user_id={item.user_id})",
            )

        final_value = system_value if item.final_value is None else item.final_value

        # ⚠️ **-5% · 999% 가 아무 검사 없이 201 이었습니다** (결함 215).
        #    `-5 · -894 · 999` 로 넣으면 합이 정확히 100 이라 화면의 합계
        #    경고도 조용했고, 그 값이 확정 기록으로 남았습니다.
        #
        #    ⛔ 이것은 불변식 넷째("시스템은 판정하지 않습니다")의 예외가
        #    아닙니다. 팀이 시스템 값과 **다르게** 정하는 것은 얼마든지
        #    되고(그건 사유로 남깁니다), 여기서 막는 것은 다른 의견이
        #    아니라 **있을 수 없는 값**입니다 — 기여도는 전체에 대한 몫이라
        #    음수도 100 초과도 뜻이 없습니다.
        #
        #    ⚠️ 합계가 100 이 아닌 것은 막지 않습니다. 팀 일부만 확정하는
        #    경우가 있어 그건 화면이 경고만 하기로 정해져 있습니다.
        if not 0.0 <= final_value <= 100.0:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"기여도는 0~100 사이여야 합니다 (user_id={item.user_id}, "
                f"받은 값={final_value})",
            )

        unmeasured = score is None or not score.categories
        if (unmeasured or abs(final_value - system_value) > 1e-9) and not (
            item.reason or ""
        ).strip():
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "시스템 값과 다르게 확정하거나 미측정 팀원을 확정하려면 "
                f"이유가 필요합니다 (user_id={item.user_id})",
            )

        row = existing.get(item.user_id)
        before = (
            {"final_value": float(row.final_value), "run_id": row.run_id} if row else None
        )
        if row is None:
            row = m.FinalContribution(project_id=project_id, user_id=item.user_id)
            session.add(row)
        row.run_id = run.id
        row.system_value = system_value
        row.final_value = final_value
        row.adjusted_by = user.id
        row.reason = (item.reason or "").strip() or None
        row.confirmed_at = now

        session.add(
            m.AuditLog(
                project_id=project_id,
                actor_id=user.id,
                action="score_adjusted",
                target=f"final_contributions/{project_id}:{item.user_id}",
                before=before,
                after={
                    "run_id": run.id,
                    "system_value": system_value,
                    "final_value": final_value,
                    "reason": row.reason,
                },
                at=now,
            )
        )

    session.flush()
    return read_final_contributions(project_id, session, user)


@app.get("/api/projects/{project_id}/contributions", response_model=ScoreOut)
def contributions(
    project_id: int, session: DbSession, settings: AppSettings, user: CurrentUser
) -> ScoreOut:
    """기여도 조회.

    저장된 점수를 읽는 게 아니라 **이벤트 로그에서 매번 재계산한다.**
    그래야 가중치를 바꿔도 과거가 오염되지 않고, 모든 숫자에 근거가 붙는다.
    docs/05 §1
    """
    from teamflow.services import scoring_service

    # ⚠️ 없는 프로젝트를 200 으로 돌려주면 안 된다.
    #
    # 재계산 방식이라 없는 프로젝트도 "이벤트 0건 → 빈 결과" 로 멀쩡히
    # 계산된다. 화면은 그걸 **"기여도가 없는 프로젝트"** 로 그린다 —
    # 오타 하나로 팀 전체가 0점인 것처럼 보이고, 아무 오류도 나지 않는다.
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")

    # 기여도는 성적에 반영될 수 있는 값입니다. 남의 팀 점수를 볼 이유가 없습니다.
    _require_project_member(session, project_id, user)

    result = scoring_service.compute(session, project_id)
    return ScoreOut(
        algo_version=settings.scoring_algo_version,
        computed_at=datetime.now(UTC),
        members=[
            MemberScoreOut(
                user_id=ms.user_id,
                role=ms.role,
                share=round(ms.share, 2),
                range_low=round(ms.range_low, 2),
                range_high=round(ms.range_high, 2),
                confidence=round(ms.confidence.value, 3),
                confidence_label=ms.confidence.label,
                confidence_reasons=ms.confidence.reasons,
                categories=[
                    CategoryOut(
                        category=cs.category.value,
                        raw=round(cs.raw, 3),
                        team_share=round(cs.team_share, 4),
                        weight=round(cs.weight, 4),
                        event_count=cs.event_count,
                        evidence_ids=cs.evidence_ids,
                    )
                    for cs in ms.categories.values()
                ],
                integrity_flags=[
                    {"code": f.code, "message": f.message, "detail": f.detail}
                    for f in ms.integrity_flags
                ],
                measurement_gaps=[
                    {
                        "category": g.category.value,
                        "reason": g.reason,
                        "detail": g.detail,
                    }
                    for g in ms.measurement_gaps
                ],
            )
            for ms in result.members.values()
        ],
        skipped_categories=[c.value for c in result.skipped_categories],
        former_members=[
            {"user_id": uid, "name": _display_name(session, uid)}
            for uid in result.former_members
        ],
    )


# ══════════════════════════════════════════════════════════════
# 보고서 — 회의록 · 주간 · 최종
# ══════════════════════════════════════════════════════════════


class ReportOut(BaseModel):
    id: int
    report_type: str
    meeting_id: int | None
    period_start: UtcDatetime | None
    period_end: UtcDatetime | None
    generated_at: UtcDatetime
    #: 블록 목록. 구조는 `teamflow/reports/__init__.py` 머리말에 있습니다.
    content: dict[str, Any]


class ReportSummary(BaseModel):
    """목록용 — **내용은 안 실습니다.**

    보고서 하나가 꽤 큽니다. 목록에 전부 실으면 화면이 안 쓸 것을 다
    받습니다.
    """

    id: int
    report_type: str
    title: str
    meeting_id: int | None
    period_start: UtcDatetime | None
    period_end: UtcDatetime | None
    generated_at: UtcDatetime


class GenerateReportIn(BaseModel):
    """무엇을 만들 것인가.

    ⚠️ `report_type` 을 문자열로 받되 **어휘 밖이면 거절**합니다. 여기서
    느슨하게 받으면 CHECK 제약이 500 으로 튀어나옵니다 — 사용자에게는
    "서버가 고장 났다" 로 보이는데 실제로는 잘못된 요청입니다.

    ⚠️ **주간에 기간을 안 주면 「팀 달력의 이번 주」입니다** (결함 296).
    예전에는 400 으로 거절했고, 그 바람에 화면이 「지난 7일」을 만들어
    보내면서 **하루에 한 벌씩 주간 보고서가 쌓였습니다.** 기본값이 정해져
    있으면 `scope_key` 가 주 안에서 안 변하고, 다른 주를 덮을 일도
    없습니다 (`test_the_default_week_never_overwrites_another_week`).
    """

    report_type: str
    period_start: UtcDatetime | None = None
    period_end: UtcDatetime | None = None

    model_config = {"extra": "forbid"}


def _report_summary(row: m.Report) -> ReportSummary:
    return ReportSummary(
        id=row.id,
        report_type=row.report_type,
        title=str(row.content.get("title", "")),
        meeting_id=row.meeting_id,
        period_start=row.period_start,
        period_end=row.period_end,
        generated_at=row.generated_at,
    )


@app.get("/api/projects/{project_id}/reports", response_model=list[ReportSummary])
def list_reports(
    project_id: int, session: DbSession, user: CurrentUser
) -> list[ReportSummary]:
    """이 프로젝트의 보고서 목록. 새것부터."""
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)
    return [_report_summary(row) for row in report_service.list_reports(session, project_id)]


@app.get("/api/reports/{report_id}", response_model=ReportOut)
def get_report(report_id: int, session: DbSession, user: CurrentUser) -> ReportOut:
    report = session.get(m.Report, report_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "보고서를 찾을 수 없습니다")
    _require_project_member(session, report.project_id, user)
    return ReportOut(
        id=report.id,
        report_type=report.report_type,
        meeting_id=report.meeting_id,
        period_start=report.period_start,
        period_end=report.period_end,
        generated_at=report.generated_at,
        content=report.content,
    )


@app.post(
    "/api/projects/{project_id}/reports",
    response_model=ReportOut,
    status_code=status.HTTP_201_CREATED,
)
def generate_report(
    project_id: int, body: GenerateReportIn, session: DbSession, user: CurrentUser
) -> ReportOut:
    """주간·최종 보고서를 만든다.

    ⚠️ **다시 부르면 갈아끼웁니다.** 그래서 201 이지만 새 행이 안 생길 수
    있습니다 — 쌓이는 것보다 이쪽이 맞습니다. 최종 보고서가 여러 벌 있으면
    어느 것이 진짜인지 아무도 모릅니다.
    """
    if session.get(m.Project, project_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")
    _require_project_member(session, project_id, user)

    try:
        report_type = vocab.ReportType(body.report_type)
    except ValueError:
        allowed = ", ".join(vocab.report_values())
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"모르는 보고서 종류입니다: {body.report_type} (가능한 것: {allowed})",
        ) from None

    try:
        report = report_service.generate_period(
            session,
            project_id,
            report_type,
            period_start=body.period_start,
            period_end=body.period_end,
        )
    except (report_service.ReportError, ValueError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    session.commit()
    session.refresh(report)
    return ReportOut(
        id=report.id,
        report_type=report.report_type,
        meeting_id=report.meeting_id,
        period_start=report.period_start,
        period_end=report.period_end,
        generated_at=report.generated_at,
        content=report.content,
    )


@app.post(
    "/api/meetings/{meeting_id}/minutes",
    response_model=ReportOut,
    status_code=status.HTTP_201_CREATED,
)
def generate_minutes(
    meeting_id: int, session: DbSession, user: CurrentUser
) -> ReportOut:
    """회의록을 만든다. 회의에 매이므로 회의 쪽 주소입니다."""
    meeting = _load_meeting_for(session, meeting_id, user)
    try:
        report = report_service.generate_minutes(session, meeting.id)
    except report_service.ReportError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    session.commit()
    session.refresh(report)
    return ReportOut(
        id=report.id,
        report_type=report.report_type,
        meeting_id=report.meeting_id,
        period_start=report.period_start,
        period_end=report.period_end,
        generated_at=report.generated_at,
        content=report.content,
    )


# ══════════════════════════════════════════════════════════════
# 채널과 채팅 (요구사항 정의서 §6 · §7)
# ══════════════════════════════════════════════════════════════
#
# ⚠️ **글은 HTTP 로 쓰고, 소켓은 읽기 전용입니다.**
#
# 소켓으로 받은 것을 그대로 남에게 뿌리면 저장은 안 됐는데 화면에만 뜬
# 메시지가 생깁니다 — 새로고침하면 사라지고, 쓴 사람은 자기 말이 갔다고
# 믿습니다. 그래서 POST 가 저장하고, 저장된 뒤에 `chat_hub` 로 흘립니다.
#
# ⚠️ **기여도와 닿지 않습니다.** 정의서 §7 머리말이 채팅에 대한 AI 분석·
# 업무 자동 생성·프로젝트 분석을 금지합니다. 메시지가 기여로 세어지면
# 도배가 기여도를 올리는 방법이 됩니다 — `test_chat_is_not_measured.py`.


class ChannelIn(BaseModel):
    kind: str = Field(default="text")
    name: str = Field(min_length=1, max_length=100)


class ChannelPatch(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class ChannelOrderIn(BaseModel):
    #: ⚠️ **전체 순서**입니다. 한 칸씩 위/아래가 아닙니다 — 이유는
    #: `channel_service.reorder_channels` 머리말에.
    channel_ids: list[int]


class ChannelOut(BaseModel):
    id: int
    kind: str
    name: str
    position: int


class ReactionOut(BaseModel):
    mark: str
    #: 사람 말. ⚠️ 화면이 두 번째 표를 만들지 않게 서버가 같이 보냅니다.
    label: str
    count: int


class AttachmentOut(BaseModel):
    id: int
    kind: str
    filename: str
    mime_type: str
    size_bytes: int
    url: str


class MessageOut(BaseModel):
    id: int
    channel_id: int
    author_id: int
    author_name: str
    #: ⚠️ 지워진 메시지는 **본문이 비어 옵니다.** 자리는 남습니다(답글이
    #: 가리키는 곳이라서) — `deleted` 를 보고 화면이 "지워진 메시지" 라고 씁니다.
    body: str
    reply_to_id: int | None
    created_at: UtcDatetime
    edited_at: UtcDatetime | None
    deleted: bool
    mentions: list[str]
    reactions: list[ReactionOut]
    #: 내가 단 반응. 없으면 `null`. 이게 없으면 누른 사람이 뗄 길을 못 찾습니다.
    my_reaction: str | None
    attachments: list[AttachmentOut] = []


def _for_everyone(out: MessageOut) -> dict[str, Any]:
    """소켓으로 **뿌릴** 몸통. 보는 사람마다 다른 칸은 뺍니다 (결함 415).

    ⚠️ `MessageOut` 은 **부른 사람 기준**으로 만들어집니다 — `my_reaction`
    은 「내가 단 반응」입니다. 그대로 뿌리면 남의 화면에 **내가 누른 것이
    자기가 누른 것으로** 그려집니다. 실제로 그랬습니다: 글쓴이가 자기 글에
    반응을 달고 그 글을 고치면, 지켜보던 사람의 칩이
    `aria-pressed="true"` · 「내가 누름 — 다시 누르면 뗍니다」로 바뀌었습니다.

    ⚠️ 반응 갈래만 이 처리를 손으로 하고 있었고 **고치기·지우기는 안
    했습니다.** 그래서 네 자리가 전부 이 함수를 지나게 했습니다 — 다음에
    갈래가 하나 더 생겨도 손으로 다시 적을 일이 없습니다. 가드가 `publish(`
    를 세어 **전부 여기를 지나는지** 봅니다.
    """
    body = out.model_dump(mode="json")
    body["my_reaction"] = None
    return body


class MessageIn(BaseModel):
    body: str = Field(min_length=1, max_length=message_service.MAX_BODY)
    reply_to_id: int | None = None


class MessageEditIn(BaseModel):
    """고칠 때는 **본문만** 받습니다.

    ⚠️ 처음에는 `MessageIn` 을 그대로 썼습니다. 그러면 화면이
    `reply_to_id` 를 같이 보낼 수 있는데 `edit_message` 는 그 칸을 안
    읽습니다 — 200 을 돌려주면서 아무 일도 안 하는 칸입니다.
    무엇에 단 답글인지는 애초에 고칠 수 있는 것이 아닙니다.
    """

    body: str = Field(min_length=1, max_length=message_service.MAX_BODY)


class ReactionIn(BaseModel):
    #: `null` 이면 뗍니다.
    mark: str | None = None


def _channel_out(channel: m.Channel) -> ChannelOut:
    return ChannelOut(
        id=channel.id,
        kind=channel.kind,
        name=channel.name,
        position=channel.position,
    )


def _messages_out(
    session: Session, rows: list[m.Message], viewer_id: int
) -> list[MessageOut]:
    """행 → 화면이 읽을 것. **한 번에 모아 옵니다.**

    ⚠️ 메시지마다 작성자·반응·멘션을 따로 물으면 50건에 150번을 묻습니다.
    """
    ids = [row.id for row in rows]
    authors = {
        int(user_id): str(name)
        for user_id, name in session.execute(
            select(m.User.id, m.User.name).where(
                m.User.id.in_({row.author_id for row in rows} or {0})
            )
        ).all()
    }
    reactions = message_service.reactions_for(session, ids)
    mine = message_service.mine_for(session, ids, viewer_id)
    mentions = message_service.mentioned_names(session, ids)
    attachments = message_service.attachments_for(session, ids)

    return [
        MessageOut(
            id=row.id,
            channel_id=row.channel_id,
            author_id=row.author_id,
            author_name=authors.get(row.author_id, "알 수 없음"),
            # ⚠️ 지운 글의 본문은 **서버에서** 뺍니다. 화면에 보내 놓고
            #    화면이 가리게 하면, 개발자 도구를 열면 그대로 보입니다.
            body="" if row.deleted_at is not None else row.body,
            reply_to_id=row.reply_to_id,
            created_at=row.created_at,
            edited_at=row.edited_at,
            deleted=row.deleted_at is not None,
            mentions=mentions.get(row.id, []),
            reactions=[ReactionOut(**r) for r in reactions.get(row.id, [])],
            my_reaction=mine.get(row.id),
            attachments=[]
            if row.deleted_at is not None
            else [
                AttachmentOut(
                    id=att.id,
                    kind=att.kind,
                    filename=att.filename,
                    mime_type=att.mime_type,
                    size_bytes=att.size_bytes,
                    url=f"/api/attachments/{att.id}",
                )
                for att in attachments.get(row.id, [])
            ],
        )
        for row in rows
    ]


def _load_channel_for(session: Session, channel_id: int, user: m.User) -> m.Channel:
    """채널을 가져오고 **구성원인지 확인한다.**

    ⚠️ 없는 채널과 남의 채널에 **같은 404** 를 줍니다. 403 으로 나누면
    번호를 훑어 "저 팀에 이런 채널이 있다" 를 알아낼 수 있습니다.
    """
    channel = session.get(m.Channel, channel_id)
    if channel is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "채널을 찾을 수 없습니다")
    member = session.scalar(
        select(m.Member.id).where(
            m.Member.project_id == channel.project_id,
            m.Member.user_id == user.id,
        )
    )
    if member is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "채널을 찾을 수 없습니다")
    return channel


class ReactionChoice(BaseModel):
    mark: str
    label: str


@app.get("/api/chat/reactions", response_model=list[ReactionChoice])
def list_reaction_choices(user: CurrentUser) -> list[ReactionChoice]:
    """고를 수 있는 반응 전부 (CHAT-008).

    ⚠️ **화면이 이 표를 자기 안에 두면 안 됩니다.** 메시지에 딸려 오는
    `label` 은 **이미 달린** 반응에만 있어서, 아직 아무도 안 단 것은 화면이
    이름을 알 방법이 없습니다. 거기서 화면이 자기 표를 만들면 서버의
    `REACTION_LABEL` 과 두 벌이 되고, 반드시 한쪽만 고쳐집니다.

    ⚠️ 순서는 **어휘 순서**입니다. 개수 순으로 세우면 그 순간 순위표입니다.
    """
    return [
        ReactionChoice(mark=str(mark), label=vocab.REACTION_LABEL[mark])
        for mark in vocab.ReactionMark
    ]


class ChannelKindChoice(BaseModel):
    kind: str
    label: str
    #: 무엇이 달라지는지 한 줄. 이름만 다르면 사람은 아무거나 고릅니다.
    hint: str


@app.get("/api/chat/channel-kinds", response_model=list[ChannelKindChoice])
def list_channel_kind_choices(user: CurrentUser) -> list[ChannelKindChoice]:
    """만들 수 있는 채널 종류 전부 (CHANNEL-001·002).

    ⚠️ **화면이 이 표를 자기 안에 두면 안 됩니다** — `/api/chat/reactions`
    와 같은 이유입니다. 두 벌이 되면 반드시 한쪽만 고쳐집니다.

    ⚠️ 이 갈래가 없던 동안 **화면에는 종류를 고를 자리가 아예 없었고**
    `kind: 'text'` 가 박혀 있었습니다 (결함 360). 서버는 처음부터 둘 다
    받았고 화면은 둘 다 그렸는데, 만드는 자리만 하나였습니다.
    """
    return [
        ChannelKindChoice(
            kind=str(kind),
            label=vocab.CHANNEL_LABEL[kind],
            hint=vocab.CHANNEL_HINT[kind],
        )
        for kind in vocab.ChannelKind
    ]


@app.get("/api/projects/{project_id}/channels", response_model=list[ChannelOut])
def list_channels(
    project_id: int, session: DbSession, user: CurrentUser
) -> list[ChannelOut]:
    """CHANNEL-005 — 자리 순으로."""
    _require_project_member(session, project_id, user)
    return [_channel_out(c) for c in channel_service.list_channels(session, project_id)]


@app.post(
    "/api/projects/{project_id}/channels",
    response_model=ChannelOut,
    status_code=status.HTTP_201_CREATED,
)
def create_channel(
    project_id: int, payload: ChannelIn, session: DbSession, user: CurrentUser
) -> ChannelOut:
    """CHANNEL-001·002."""
    _require_project_member(session, project_id, user)
    try:
        kind = vocab.ChannelKind(payload.kind)
    except ValueError:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "채널 종류는 텍스트 아니면 음성입니다",
        ) from None
    try:
        channel = channel_service.create_channel(
            session, project_id, kind=kind, name=payload.name, created_by=user.id
        )
    except channel_service.ChannelError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    session.commit()
    return _channel_out(channel)


@app.patch("/api/channels/{channel_id}", response_model=ChannelOut)
def rename_channel(
    channel_id: int, payload: ChannelPatch, session: DbSession, user: CurrentUser
) -> ChannelOut:
    """CHANNEL-003."""
    channel = _load_channel_for(session, channel_id, user)
    try:
        channel_service.rename_channel(session, channel, payload.name)
    except channel_service.ChannelError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    session.commit()
    return _channel_out(channel)


@app.delete("/api/channels/{channel_id}", response_model=ChannelOut)
def archive_channel(
    channel_id: int,
    session: DbSession,
    user: CurrentUser,
    background_tasks: BackgroundTasks,
) -> ChannelOut:
    """CHANNEL-004 — **행을 지우지 않습니다.** 메시지가 딸려 있습니다."""
    channel = _load_channel_for(session, channel_id, user)
    _require_can(session, channel.project_id, user, permissions.Action.EDIT_PROJECT)
    channel_service.archive_channel(session, channel)
    session.commit()
    background_tasks.add_task(chat_hub.hub.evict_channel, channel_id)
    return _channel_out(channel)


@app.put("/api/projects/{project_id}/channels/order", response_model=list[ChannelOut])
def reorder_channels(
    project_id: int, payload: ChannelOrderIn, session: DbSession, user: CurrentUser
) -> list[ChannelOut]:
    """CHANNEL-005."""
    _require_project_member(session, project_id, user)
    try:
        ordered = channel_service.reorder_channels(
            session, project_id, payload.channel_ids
        )
    except channel_service.ChannelError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    session.commit()
    return [_channel_out(c) for c in ordered]


@app.get("/api/channels/{channel_id}/messages", response_model=list[MessageOut])
def list_messages(
    channel_id: int,
    session: DbSession,
    user: CurrentUser,
    before_id: int | None = None,
    limit: int = message_service.MAX_PAGE,
) -> list[MessageOut]:
    """CHAT-009 — 오래된 것 → 새것 순. `before_id` 로 거슬러 올라갑니다."""
    _load_channel_for(session, channel_id, user)
    rows = message_service.history(
        session, channel_id, before_id=before_id, limit=limit
    )
    return _messages_out(session, rows, user.id)


@app.post(
    "/api/channels/{channel_id}/messages",
    response_model=MessageOut,
    status_code=status.HTTP_201_CREATED,
)
async def send_message(
    channel_id: int, payload: MessageIn, session: DbSession, user: CurrentUser
) -> MessageOut:
    """CHAT-001·004·005 — 쓰고, **저장된 뒤에** 보고 있는 사람들에게 흘린다."""
    def _write() -> MessageOut:
        _load_channel_for(session, channel_id, user)
        try:
            channel = channel_service.load_for_message(session, channel_id)
            message = message_service.send_message(
                session,
                channel,
                author_id=user.id,
                body=payload.body,
                reply_to_id=payload.reply_to_id,
            )
        except (channel_service.ChannelError, message_service.MessageError) as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

        notification_service.record_mentions(
            session, message, project_id=channel.project_id, author_id=user.id
        )
        result = _messages_out(session, [message], user.id)[0]
        session.commit()
        return result

    out = await run_in_threadpool(_write)
    # ⚠️ 커밋 **뒤에** 흘립니다. 앞에서 흘리면 롤백된 메시지가 남의 화면에
    #    남고, 그 사람이 새로고침하기 전까지는 있는 말로 보입니다.
    await chat_hub.hub.publish(
        channel_id, {"kind": "message", "message": _for_everyone(out)}
    )
    return out


@app.post(
    "/api/channels/{channel_id}/attachments",
    response_model=MessageOut,
    status_code=status.HTTP_201_CREATED,
)
async def upload_attachment(
    channel_id: int,
    request: Request,
    session: DbSession,
    user: CurrentUser,
    settings: AppSettings,
    x_file_name: Annotated[str | None, Header(alias="X-File-Name")] = None,
    x_message_body: Annotated[str | None, Header(alias="X-Message-Body")] = None,
    x_reply_to_id: Annotated[int | None, Header(alias="X-Reply-To-Id")] = None,
) -> MessageOut:
    """CHAT-006·007 — 이미지·파일을 매직 바이트 검증 후 원자적으로 저장한다."""
    # 비멤버의 대용량 본문을 RAM 에 적재하기 전에 채널 권한과 레이트 리밋을 먼저 검증한다.
    await run_in_threadpool(_load_channel_for, session, channel_id, user)
    _enforce_rate_limit(
        bucket="chat_upload",
        key=f"{user.id}:{_client_ip(request)}",
        limit=30,
        window_sec=60.0,
        settings=settings,
        detail="파일 업로드가 너무 빠릅니다 — 잠시 뒤 다시 시도해 주세요",
    )
    raw_bytes = await _read_bounded_body(
        request,
        chat_attachments.MAX_FILE_BYTES,
        too_large_detail=(
            f"파일은 {chat_attachments.MAX_FILE_BYTES // (1024 * 1024)}MB까지 올릴 수 있습니다"
        ),
    )
    filename = unquote(x_file_name or "attachment")
    caption = unquote(x_message_body or "")

    def _write_attachment() -> MessageOut:
        store = chat_attachments.AttachmentStore(settings.resolved_chat_attachment_root())
        written_key: str | None = None
        try:
            channel = channel_service.load_for_message(session, channel_id)
            detected = chat_attachments.sniff_attachment(raw_bytes, filename)
            message, attachment = message_service.send_attachment_message(
                session,
                channel,
                author_id=user.id,
                detected=detected,
                raw_bytes=raw_bytes,
                store=store,
                retention_days=settings.chat_attachment_retention_days,
                body=caption,
                reply_to_id=x_reply_to_id,
            )
            written_key = attachment.storage_key
        except (
            channel_service.ChannelError,
            message_service.MessageError,
            chat_attachments.AttachmentError,
        ) as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

        try:
            notification_service.record_mentions(
                session, message, project_id=channel.project_id, author_id=user.id
            )
            result = _messages_out(session, [message], user.id)[0]
            session.commit()
            return result
        except Exception:
            session.rollback()
            if written_key:
                store.remove(written_key)
            raise

    out = await run_in_threadpool(_write_attachment)
    await chat_hub.hub.publish(
        channel_id, {"kind": "message", "message": _for_everyone(out)}
    )
    return out


@app.get("/api/attachments/{attachment_id}")
def download_attachment(
    attachment_id: int,
    session: DbSession,
    user: CurrentUser,
    settings: AppSettings,
) -> Response:
    """CHAT-006·007 — 프로젝트 구성원 인증을 거쳐 안전하게 내려보낸다."""
    att = session.get(m.ChatAttachment, attachment_id)
    if att is None or att.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "첨부 파일을 찾을 수 없습니다")
    member = session.scalar(
        select(m.Member.id).where(
            m.Member.project_id == att.project_id,
            m.Member.user_id == user.id,
        )
    )
    if member is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "첨부 파일을 찾을 수 없습니다")
    parent = session.get(m.Message, att.message_id)
    if parent is None or parent.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "첨부 파일을 찾을 수 없습니다")
    if as_utc(att.retention_until) <= datetime.now(UTC):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "보존기간이 지난 파일입니다")

    store = chat_attachments.AttachmentStore(settings.resolved_chat_attachment_root())
    try:
        data = store.read(att.storage_key)
    except (FileNotFoundError, chat_attachments.AttachmentError):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "첨부 파일을 찾을 수 없습니다") from None

    is_inline = att.mime_type in chat_attachments.INLINE_IMAGE_MIMES
    disposition = "inline" if is_inline else "attachment"
    att_csp = (
        "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"
        if is_inline
        else "default-src 'none'; sandbox"
    )
    encoded_name = quote(att.filename)
    return Response(
        content=data,
        media_type=att.mime_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": att_csp,
            "Cache-Control": "private, no-store",
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{encoded_name}",
        },
    )


@app.patch("/api/messages/{message_id}", response_model=MessageOut)
async def edit_message(
    message_id: int, payload: MessageEditIn, session: DbSession, user: CurrentUser
) -> MessageOut:
    """CHAT-002 — 쓴 사람만. `edited_at` 이 반드시 남습니다."""
    def _edit() -> tuple[int, MessageOut]:
        try:
            message = message_service.load_message(session, message_id)
        except message_service.MessageError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        channel = _load_channel_for(session, message.channel_id, user)
        if channel.archived_at is not None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "보관된 채널의 메시지는 고칠 수 없습니다"
            )
        before_mentions = set(
            session.scalars(
                select(m.MessageMention.user_id).where(
                    m.MessageMention.message_id == message.id
                )
            ).all()
        )
        try:
            message_service.edit_message(
                session, message, editor_id=user.id, body=payload.body
            )
        except message_service.MessageError as exc:
            code = (
                status.HTTP_403_FORBIDDEN
                if "자기가 쓴" in str(exc)
                else status.HTTP_400_BAD_REQUEST
            )
            raise HTTPException(code, str(exc)) from exc

        after_mentions = set(
            session.scalars(
                select(m.MessageMention.user_id).where(
                    m.MessageMention.message_id == message.id
                )
            ).all()
        )
        added_mentions = sorted(after_mentions - before_mentions)
        if added_mentions:
            notification_service.record_mentions(
                session,
                project_id=channel.project_id,
                message_id=message.id,
                mentioned_ids=added_mentions,
                author_id=user.id,
            )

        result = _messages_out(session, [message], user.id)[0]
        session.commit()
        return message.channel_id, result

    ch_id, out = await run_in_threadpool(_edit)
    await chat_hub.hub.publish(
        ch_id, {"kind": "edit", "message": _for_everyone(out)}
    )
    return out


@app.delete("/api/messages/{message_id}", response_model=MessageOut)
async def delete_message(
    message_id: int, session: DbSession, user: CurrentUser, settings: AppSettings
) -> MessageOut:
    """CHAT-003 — **행을 지우지 않습니다.** 답글이 가리킬 자리는 남습니다."""
    def _delete() -> tuple[int, MessageOut]:
        try:
            message = message_service.load_message(session, message_id)
        except message_service.MessageError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        channel = _load_channel_for(session, message.channel_id, user)
        if channel.archived_at is not None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "보관된 채널의 메시지는 지울 수 없습니다"
            )
        atts_to_remove = [
            (att.id, att.storage_key)
            for att in session.scalars(
                select(m.ChatAttachment).where(
                    m.ChatAttachment.message_id == message.id,
                    m.ChatAttachment.deleted_at.is_(None),
                )
            ).all()
        ]
        try:
            message_service.delete_message(session, message, actor_id=user.id)
        except message_service.MessageError as exc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc

        result = _messages_out(session, [message], user.id)[0]
        session.commit()
        if atts_to_remove:
            store = chat_attachments.AttachmentStore(settings.resolved_chat_attachment_root())
            removed_ids: list[int] = []
            for att_id, key in atts_to_remove:
                _removed, _freed, err = store.remove(key)
                if err is None:
                    removed_ids.append(att_id)
            if removed_ids:
                session.execute(
                    update(m.ChatAttachment)
                    .where(m.ChatAttachment.id.in_(removed_ids))
                    .values(blob_deleted_at=datetime.now(UTC))
                )
                session.commit()
        return message.channel_id, result

    ch_id, out = await run_in_threadpool(_delete)
    await chat_hub.hub.publish(
        ch_id, {"kind": "delete", "message": _for_everyone(out)}
    )
    return out


@app.put("/api/messages/{message_id}/reaction", response_model=MessageOut)
async def set_reaction(
    message_id: int, payload: ReactionIn, session: DbSession, user: CurrentUser
) -> MessageOut:
    """CHAT-008 — **한 사람당 하나.** `mark: null` 이면 뗍니다."""
    def _react() -> tuple[int, MessageOut]:
        try:
            message = message_service.load_message(session, message_id)
        except message_service.MessageError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
        channel = _load_channel_for(session, message.channel_id, user)
        if channel.archived_at is not None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "보관된 채널에서는 반응할 수 없습니다"
            )
        try:
            message_service.set_reaction(
                session, message, user_id=user.id, mark=payload.mark
            )
        except message_service.MessageError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

        result = _messages_out(session, [message], user.id)[0]
        session.commit()
        return message.channel_id, result

    ch_id, out = await run_in_threadpool(_react)
    # ⚠️ 남에게 보낼 때 `my_reaction` 은 **내 것**입니다 — `_for_everyone`
    #    이 뺍니다. 예전에는 이 갈래만 손으로 뺐고 고치기·지우기는 안
    #    뺐습니다(결함 415).
    await chat_hub.hub.publish(
        ch_id, {"kind": "reaction", "message": _for_everyone(out)}
    )
    return out


class MessageSearchOut(BaseModel):
    channel_id: int
    channel_name: str
    message: MessageOut


@app.get("/api/projects/{project_id}/messages/search")
def search_messages(
    project_id: int, q: str, session: DbSession, user: CurrentUser
) -> list[MessageSearchOut]:
    """CHAT-010 — 이 프로젝트 안에서만. 지워진 것은 안 나옵니다."""
    _require_project_member(session, project_id, user)
    rows = message_service.search(session, project_id, q)
    names = {
        c.id: c.name
        for c in channel_service.list_channels(session, project_id, include_archived=True)
    }
    return [
        MessageSearchOut(
            channel_id=row.channel_id,
            channel_name=names.get(row.channel_id, "지워진 채널"),
            message=out,
        )
        for row, out in zip(rows, _messages_out(session, rows, user.id), strict=True)
    ]


@app.get("/api/projects/{project_id}/mentions")
def my_mentions(project_id: int, session: DbSession, user: CurrentUser) -> dict[str, int]:
    """나를 부른 메시지 건수 (CHAT-005).

    ⚠️ 이름이 `mention_total` 입니다 — **안 읽은 것이 아니라 전부**입니다.
    읽음 표시는 표가 하나 더 필요하고 아직 없습니다. `unread` 라고 부르면
    화면이 "읽으면 준다" 고 믿고 안 줄어드는 배지를 그립니다.
    """
    _require_project_member(session, project_id, user)
    return {
        "mention_total": message_service.unread_mentions(session, user.id, project_id)
    }


@app.websocket("/api/channels/{channel_id}/stream")
async def channel_stream(websocket: WebSocket, channel_id: int) -> None:
    """새 메시지를 실시간으로 받는 통로 (CHAT-001).

    ⚠️ **인증과 구성원 확인을 `accept()` 앞에서** 합니다. 받아 놓고 나중에
    끊으면 그 사이에 남의 팀 대화가 이미 샙니다.

    ⚠️ **읽기 전용입니다.** 소켓으로 오는 것은 전부 버립니다 — 글을 여기로
    받으면 저장 안 된 메시지가 남의 화면에만 뜹니다.
    """
    if not _verify_ws_origin(websocket, get_settings()):
        await websocket.close(code=1008, reason="허용되지 않은 Origin 입니다")
        return

    cookie_token = websocket.cookies.get(auth_service.COOKIE_NAME)

    def _auth_channel_ws() -> tuple[int, int] | str:
        with db_session.session_scope() as session:
            user = auth_service.resolve_session(session, cookie_token)
            if user is None:
                return "로그인이 필요합니다"
            channel = session.get(m.Channel, channel_id)
            if channel is None or channel.archived_at is not None:
                return "채널을 찾을 수 없습니다"
            member = session.scalar(
                select(m.Member.id).where(
                    m.Member.project_id == channel.project_id,
                    m.Member.user_id == user.id,
                )
            )
            if member is None:
                return "채널을 찾을 수 없습니다"
            return (channel.project_id, user.id)

    auth_result = await run_in_threadpool(_auth_channel_ws)
    if isinstance(auth_result, str):
        await websocket.close(code=1008, reason=auth_result)
        return
    ws_project_id, ws_user_id = auth_result

    await websocket.accept()
    connection_id = uuid4().hex

    async def send(body: dict[str, Any]) -> None:
        await websocket.send_json(body)

    async def close_ws(code: int, reason: str) -> None:
        await websocket.close(code=code, reason=reason)

    await chat_hub.hub.join(
        channel_id,
        connection_id,
        send,
        project_id=ws_project_id,
        user_id=ws_user_id,
        close=close_ws,
    )
    try:
        while True:
            # ⚠️ 받은 것을 **쓰지 않습니다.** 소켓을 살려 두기 위해 읽을 뿐입니다.
            frame = await websocket.receive()
            if frame.get("type") == "websocket.disconnect":
                break
    except WebSocketDisconnect:
        pass
    finally:
        await chat_hub.hub.part(channel_id, connection_id)


# ══════════════════════════════════════════════════════════════
# 일정 (요구사항 정의서 §16)
# ══════════════════════════════════════════════════════════════
#
# ⚠️ **달력 표를 만들지 않았습니다.** 요구하는 다섯 중 넷은 이미 있는
# 행에서 나옵니다 — 베껴 담으면 업무 마감일을 고쳤을 때 달력만 옛 날짜를
# 말합니다. 자세한 것은 `services/calendar_service.py` 머리말에.


class CalendarItemOut(BaseModel):
    kind: str
    #: ⚠️ **자르지 않은 순간**입니다. 어느 날인지는 화면이 팀 달력으로
    #: 정합니다 — 여기서 또 자르면 시간대 계산이 두 벌이 됩니다.
    at: UtcDatetime
    title: str
    task_id: int | None
    meeting_id: int | None
    who: str | None
    done: bool
    channel_name: str | None = None


class ScheduleIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    at: UtcDatetime
    channel_id: int | None = None


class RescheduleIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    at: UtcDatetime | None = None


class ScheduledOut(BaseModel):
    meeting_id: int
    title: str | None
    scheduled_at: UtcDatetime | None
    started_at: UtcDatetime | None
    channel_id: int | None


def _scheduled_out(meeting: m.Meeting) -> ScheduledOut:
    return ScheduledOut(
        meeting_id=meeting.id,
        title=meeting.title,
        scheduled_at=meeting.scheduled_at,
        started_at=meeting.started_at,
        channel_id=meeting.channel_id,
    )


@app.get("/api/projects/{project_id}/calendar", response_model=list[CalendarItemOut])
def read_calendar(
    project_id: int,
    since: UtcDatetime,
    until: UtcDatetime,
    session: DbSession,
    user: CurrentUser,
) -> list[CalendarItemOut]:
    """CALENDAR-001·002·005 — 이 기간에 놓이는 것 전부.

    ⚠️ 범위를 **반드시 받습니다.** 전부 주면 3년치가 한 번에 오고 화면은
    그중 한 달만 씁니다.
    """
    _require_project_member(session, project_id, user)
    try:
        items = calendar_service.collect(session, project_id, since=since, until=until)
    except calendar_service.CalendarError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return [
        CalendarItemOut(
            kind=item.kind,
            at=item.at,
            title=item.title,
            task_id=item.task_id,
            meeting_id=item.meeting_id,
            who=item.who,
            done=item.done,
            channel_name=item.channel_name,
        )
        for item in items
    ]


@app.get("/api/projects/{project_id}/calendar.ics")
def export_calendar_ics(
    project_id: int,
    session: DbSession,
    user: CurrentUser,
    since: UtcDatetime | None = None,
    until: UtcDatetime | None = None,
) -> Response:
    """NFR-006 — 프로젝트 일정을 RFC 5545 `.ics` 로 내보낸다.

    구글·애플·아웃룩 캘린더에서 그대로 가져올 수 있으며,
    구성원 인증을 통과한 사용자에게만 내려보냅니다.
    """
    _require_project_member(session, project_id, user)
    project = session.get(m.Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "프로젝트를 찾을 수 없습니다")

    now = datetime.now(UTC)
    start = since if since is not None else now - timedelta(days=90)
    end = until if until is not None else now + timedelta(days=365)
    try:
        items = calendar_service.collect(session, project_id, since=start, until=end)
    except calendar_service.CalendarError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    body = calendar_ics.render_ics(
        project.title, items, now=now, project_id=project_id
    )
    return Response(
        content=body.encode("utf-8"),
        media_type="text/calendar; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="teamflow-project-{project_id}.ics"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post(
    "/api/projects/{project_id}/scheduled-meetings",
    response_model=ScheduledOut,
    status_code=status.HTTP_201_CREATED,
)
def schedule_meeting(
    project_id: int, payload: ScheduleIn, session: DbSession, user: CurrentUser
) -> ScheduledOut:
    """CALENDAR-003 — 일정을 잡는다. **아직 회의를 여는 것이 아닙니다.**"""
    _require_project_member(session, project_id, user)
    try:
        meeting = calendar_service.schedule_meeting(
            session,
            project_id,
            title=payload.title,
            at=payload.at,
            created_by=user.id,
            channel_id=payload.channel_id,
        )
    except calendar_service.CalendarError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    session.commit()
    return _scheduled_out(meeting)


@app.patch("/api/scheduled-meetings/{meeting_id}", response_model=ScheduledOut)
def reschedule_meeting(
    meeting_id: int, payload: RescheduleIn, session: DbSession, user: CurrentUser
) -> ScheduledOut:
    """CALENDAR-004."""
    meeting = _load_meeting_for(session, meeting_id, user)
    try:
        calendar_service.reschedule_meeting(
            session, meeting, at=payload.at, title=payload.title
        )
    except calendar_service.CalendarError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    session.commit()
    return _scheduled_out(meeting)


@app.delete("/api/scheduled-meetings/{meeting_id}", status_code=status.HTTP_204_NO_CONTENT)
def cancel_scheduled_meeting(
    meeting_id: int, session: DbSession, user: CurrentUser
) -> Response:
    """잡아 둔 일정을 무른다. **아직 안 연 회의만.**"""
    meeting = _load_meeting_for(session, meeting_id, user)
    try:
        calendar_service.cancel_meeting(session, meeting)
    except calendar_service.CalendarError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ══════════════════════════════════════════════════════════════
# 알림 (요구사항 정의서 §19)
# ══════════════════════════════════════════════════════════════
#
# ⚠️ **여섯 중 넷만 저장돼 있습니다.** 마감 임박·지연은 지금 상태에서
# 만들어 붙입니다 — 행으로 쌓으면 마감일을 미뤘을 때 "곧 마감" 이 남고,
# 끝냈을 때 "지연" 이 남습니다. 자세한 것은 `notification_service` 머리말에.


class NoticeOut(BaseModel):
    kind: str
    at: UtcDatetime
    #: ⚠️ 저장된 글자가 아니라 **지금 만든** 문장입니다. 업무 이름을 고치면
    #: 이 문장도 따라옵니다.
    text: str
    task_id: int | None
    meeting_id: int | None
    message_id: int | None
    #: 그 부름이 있던 채널. ⚠️ 이게 없으면 화면이 **어느 대화를 열지**
    #: 모릅니다 — 「디자인 채널에서 불렀습니다」를 눌렀는데 첫 채널이
    #: 열렸습니다(결함 417).
    channel_id: int | None
    #: 저장된 알림만 번호가 있습니다. 파생(마감)은 `null` —
    #: ⚠️ 읽었다고 마감이 사라지지 않습니다.
    notification_id: int | None
    read: bool


class ReadIn(BaseModel):
    #: 이 번호들만 읽습니다. ⚠️ **빈 목록은 아무것도 안 읽습니다** — 「전부」 가
    #: 아닙니다. 화면이 실수로 빈 배열을 보냈을 때 사람의 알림이 통째로
    #: 사라지면 안 되므로, 되돌릴 수 없는 쪽은 아래에서 **따로 말합니다.**
    #:
    #: ⚠️ 필수로 둡니다. 기본값을 주면 본문을 통째로 빠뜨린 요청이 422 대신
    #: 조용한 no-op 이 됩니다.
    notification_ids: list[int]
    #: 「다 읽음으로」 — 이 프로젝트의 **내** 안 읽은 알림 전부 (결함 432).
    #:
    #: ⚠️ 왜 번호로는 안 되는가: 화면 목록은 `MAX_ITEMS` 로 잘리는데 배지는
    #: DB 전수라, 목록의 번호만 모아 보내면 **잘린 뒤쪽이 영영 안 읽힙니다.**
    #: 61건이 21건에서 멈추고 버튼까지 잠겼습니다. 버튼이 「다」 라고 적혀
    #: 있으면 서버에도 「다」 라고 말할 자리가 있어야 합니다.
    all_unread: bool = False


@app.get("/api/projects/{project_id}/notifications", response_model=list[NoticeOut])
def read_notifications(
    project_id: int, session: DbSession, user: CurrentUser
) -> list[NoticeOut]:
    """NOTIFICATION-001~005 — 저장된 사건 + 지금 상태에서 나오는 마감."""
    _require_project_member(session, project_id, user)
    notices = notification_service.collect(
        session, user.id, project_id, now=datetime.now(UTC)
    )
    return [
        NoticeOut(
            kind=n.kind,
            at=n.at,
            text=n.text,
            task_id=n.task_id,
            meeting_id=n.meeting_id,
            message_id=n.message_id,
            channel_id=n.channel_id,
            notification_id=n.notification_id,
            read=n.read,
        )
        for n in notices
    ]


@app.get("/api/projects/{project_id}/notifications/unread")
def read_unread_count(
    project_id: int, session: DbSession, user: CurrentUser
) -> dict[str, int]:
    """배지에 쓸 수.

    ⚠️ **마감은 안 셉니다.** 읽어도 안 없어지므로 영영 안 줄어드는 숫자가
    되고, 그러면 사람은 배지를 아예 안 봅니다.
    """
    _require_project_member(session, project_id, user)
    return {
        "unread": notification_service.unread_count(
            session, user.id, project_id, now=datetime.now(UTC)
        )
    }


@app.post("/api/projects/{project_id}/notifications/read")
def mark_notifications_read(
    project_id: int, payload: ReadIn, session: DbSession, user: CurrentUser
) -> dict[str, int]:
    """읽음 표시. ⚠️ **남의 알림은 못 읽습니다** — 서비스가 한 번 더 거릅니다.

    갈래가 둘입니다. `all_unread` 면 이 프로젝트의 내 것 **전부**, 아니면
    준 **번호만**. 둘을 한 라우트에 두는 이유는 같은 판단(「무엇을 읽었다고
    할 것인가」)이 두 자리로 갈라지지 않게 하기 위해서입니다.
    """
    _require_project_member(session, project_id, user)
    if payload.all_unread:
        marked = notification_service.mark_all_read(session, user.id, project_id)
    else:
        marked = notification_service.mark_read(
            session, user.id, payload.notification_ids, project_id=project_id
        )
    session.commit()
    return {"marked": marked}


# ══════════════════════════════════════════════════════════════
# 활동 기록 (요구사항 정의서 §21 ACTIVITY-001)
# ══════════════════════════════════════════════════════════════
#
# ⚠️ **이 엔드포인트가 생기기 전까지 `audit_logs` 는 쓰기만 하고 읽는 곳이
# 0곳이었습니다.** 열한 곳에서 성실하게 쌓고 있었는데 볼 방법이 없었습니다 —
# 이 저장소가 대표 실패 ① 로 적어 둔 그것입니다.


class ActivityOut(BaseModel):
    id: int
    at: UtcDatetime
    action: str
    #: 사람 말. ⚠️ 서버가 줍니다 — 화면이 두 번째 표를 만들지 않습니다.
    label: str
    who: str | None
    #: 안 변하는 참조 (`task:4`). 화면에 **그대로 그리지 마십시오**.
    target: str
    #: 사람이 읽을 이름 (결함 293). 못 찾으면 `target` 그대로입니다 —
    #: 지운 업무를 「(없음)」 이라고 지어내지 않습니다.
    target_label: str
    #: 사람의 기여 숫자를 건드린 기록인가. 분쟁에서 제일 먼저 볼 것입니다.
    touches_contribution: bool


@app.get("/api/projects/{project_id}/activity", response_model=list[ActivityOut])
def read_activity(
    project_id: int,
    session: DbSession,
    user: CurrentUser,
    limit: int = 100,
    before_id: int | None = None,
) -> list[ActivityOut]:
    """ACTIVITY-001 — 이 프로젝트에서 일어난 일. 최근 것부터.

    ⚠️ **구성원만** 볼 수 있습니다. 감사 기록에는 누가 무엇을 고쳤는지가
    그대로 있어서, 남에게 보이면 팀 내부 사정이 통째로 새어 나갑니다.
    """
    _require_project_member(session, project_id, user)
    return [
        ActivityOut(
            id=entry.id,
            at=entry.at,
            action=entry.action,
            label=entry.label,
            who=entry.who,
            target=entry.target,
            target_label=entry.target_label,
            touches_contribution=entry.touches_contribution,
        )
        for entry in activity_service.recent(
            session, project_id, limit=limit, before_id=before_id
        )
    ]


# ══════════════════════════════════════════════════════════════
# 검색 (요구사항 정의서 §20)
# ══════════════════════════════════════════════════════════════
#
# ⚠️ **프로젝트 밖으로 새지 않습니다.** 검색은 회의 전사·팀 대화·기여
# 근거를 한 상자에서 꺼내는 문이라, 범위가 한 번 새면 남의 팀 회의록이
# 결과로 나옵니다. 종류마다 `project_id` 로 먼저 좁힙니다.
#
# ⚠️ 채팅 검색(SEARCH-001)은 이미 위에 있습니다 — 채널 권한을 같이 봐야
# 해서 자리가 다릅니다.


class HitOut(BaseModel):
    kind: str
    task_id: int | None
    meeting_id: int | None
    title: str
    #: ⚠️ **자르지 않은 대목**입니다. 어디를 잘라야 뜻이 사는지는 화면이
    #: 폭을 알아야 정합니다 — 여기서 자르면 그 판단이 두 벌이 됩니다.
    body: str
    at: UtcDatetime | None
    who: str | None
    status: str | None


def _hits_out(hits: list[search_service.Hit]) -> list[HitOut]:
    return [
        HitOut(
            kind=hit.kind,
            task_id=hit.task_id,
            meeting_id=hit.meeting_id,
            title=hit.title,
            body=hit.body,
            at=hit.at,
            who=hit.who,
            status=hit.status,
        )
        for hit in hits
    ]


@app.get("/api/projects/{project_id}/search", response_model=list[HitOut])
def search_everything(
    project_id: int,
    session: DbSession,
    user: CurrentUser,
    q: str = "",
    kind: str | None = None,
    assignee_id: int | None = None,
    # ⚠️ **매개변수 이름을 `status` 로 두면 안 됩니다.** 이 파일은
    #    `from fastapi import status` 를 쓰고 있어서, 그 이름을 가리는
    #    순간 함수 안의 `status.HTTP_400_BAD_REQUEST` 가
    #    `AttributeError: 'str' object has no attribute ...` 로 터집니다.
    #    **오류 경로에서만** 나므로 정상 요청으로는 영영 안 보입니다 —
    #    잘못된 상태를 넣어 본 테스트가 잡았습니다 (결함 135).
    task_status: str | None = Query(default=None, alias="status"),
    priority: int | None = None,
    since: UtcDatetime | None = None,
    until: UtcDatetime | None = None,
) -> list[HitOut]:
    """SEARCH-002~005 — 업무·회의·회의 내용·GitHub.

    `kind` 를 주면 그 종류만, 안 주면 전부 찾습니다.

    ⚠️ **구성원만** 찾을 수 있습니다. 회의 전사는 팀 내부 자료입니다.
    """
    _require_project_member(session, project_id, user)

    wants = {kind} if kind is not None else {"task", "meeting", "utterance", "github"}
    hits: list[search_service.Hit] = []
    try:
        if "task" in wants:
            hits += search_service.search_tasks(
                session,
                project_id,
                query=q,
                assignee_id=assignee_id,
                status=task_status,
                priority=priority,
            )
        if "meeting" in wants:
            hits += search_service.search_meetings(
                session, project_id, query=q, since=since, until=until
            )
        if "utterance" in wants:
            hits += search_service.search_utterances(session, project_id, q)
        if "github" in wants:
            hits += search_service.search_github(session, project_id, q)
    except search_service.SearchError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    return _hits_out(hits)


class SemanticQaRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    top_k: int = Field(default=5, ge=1, le=10)

    @field_validator("question")
    @classmethod
    def _clean_question(cls, v: str) -> str:
        return _validate_non_blank_text(v, field_label="질문")


class ChatTaskDraftRequest(BaseModel):
    message_text: str = Field(min_length=1, max_length=4000)

    @field_validator("message_text")
    @classmethod
    def _clean_message_text(cls, v: str) -> str:
        return _validate_non_blank_text(v, field_label="메시지")


@app.post("/api/projects/{project_id}/search/qa")
async def project_semantic_qa(
    project_id: int,
    payload: SemanticQaRequest,
    request: Request,
    user: CurrentUser,
    settings: AppSettings,
) -> dict[str, Any]:
    """크로스-미팅 시맨틱 검색 & 근거 Q&A (짧은 DB 읽기 후 세션 종료 → AI 허브 호출)."""
    from teamflow.services import ai_assist_service
    from teamflow_ai.client import AiHubError

    _enforce_rate_limit(
        bucket="ai_qa",
        key=f"{user.id}:{_client_ip(request)}",
        limit=20,
        window_sec=60.0,
        settings=settings,
        detail="AI 질문 요청이 너무 많습니다 — 잠시 뒤 다시 시도해 주세요",
    )

    def _load_corpus() -> list[dict[str, Any]]:
        with db_session.session_scope() as s:
            _require_project_member(s, project_id, user)
            return ai_assist_service.collect_project_corpus(s, project_id=project_id)

    corpus = await run_in_threadpool(_load_corpus)
    try:
        return await run_in_threadpool(
            ai_assist_service.run_semantic_qa,
            question=payload.question,
            corpus=corpus,
            top_k=payload.top_k,
        )
    except AiHubError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@app.get("/api/projects/{project_id}/pre-meeting-brief")
async def project_pre_meeting_brief(
    project_id: int,
    user: CurrentUser,
) -> dict[str, Any]:
    """회의 전 30초 브리핑: 이전 미해결 쟁점·예정 안건·기한 경과/임박 업무 요약."""
    from teamflow.services import ai_assist_service

    def _build() -> dict[str, Any]:
        with db_session.session_scope() as s:
            _require_project_member(s, project_id, user)
            return ai_assist_service.get_pre_meeting_brief(s, project_id=project_id)

    return await run_in_threadpool(_build)


@app.post("/api/projects/{project_id}/chat-to-task/draft")
async def project_chat_to_task_draft(
    project_id: int,
    payload: ChatTaskDraftRequest,
    request: Request,
    user: CurrentUser,
    settings: AppSettings,
) -> dict[str, Any]:
    """채팅→업무 초안 자동 채우기 및 기존 칸반 업무 시맨틱 중복 경고 (자동 확정 금지)."""
    from teamflow.services import ai_assist_service
    from teamflow_ai.client import AiHubError

    _enforce_rate_limit(
        bucket="ai_draft",
        key=f"{user.id}:{_client_ip(request)}",
        limit=30,
        window_sec=60.0,
        settings=settings,
        detail="업무 초안 생성 요청이 너무 많습니다 — 잠시 뒤 다시 시도해 주세요",
    )

    def _load_ctx():
        with db_session.session_scope() as s:
            _require_project_member(s, project_id, user)
            return ai_assist_service.collect_chat_draft_context(s, project_id=project_id)

    existing_tasks, members = await run_in_threadpool(_load_ctx)
    try:
        return await run_in_threadpool(
            ai_assist_service.run_chat_to_task_draft,
            message_text=payload.message_text,
            existing_tasks=existing_tasks,
            members=members,
        )
    except AiHubError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@app.get("/api/meetings/{meeting_id}/inefficiencies/semantic")
async def meeting_semantic_inefficiencies(
    meeting_id: int,
    request: Request,
    user: CurrentUser,
    settings: AppSettings,
) -> dict[str, Any]:
    """회의 발언의 bge-m3 시맨틱 비효율 관찰 신호(반복·주제 이탈·미응답 질문 등)."""
    from teamflow.services import ai_assist_service
    from teamflow_ai.client import AiHubError

    _enforce_rate_limit(
        bucket="ai_ineff",
        key=f"{user.id}:{_client_ip(request)}",
        limit=20,
        window_sec=60.0,
        settings=settings,
        detail="시맨틱 진단 요청이 너무 많습니다 — 잠시 뒤 다시 시도해 주세요",
    )

    def _load_utts() -> list[dict[str, Any]]:
        with db_session.session_scope() as s:
            _load_meeting_for(s, meeting_id, user)
            return ai_assist_service.collect_meeting_utterances_for_ai(s, meeting_id=meeting_id)

    utterances = await run_in_threadpool(_load_utts)
    try:
        return await run_in_threadpool(
            ai_assist_service.run_meeting_semantic_inefficiencies,
            utterances=utterances,
            use_semantic=True,
        )
    except AiHubError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


# ══════════════════════════════════════════════════════════════
# 정적 파일 — **반드시 맨 마지막이다**
# ══════════════════════════════════════════════════════════════
#
# `/` 마운트는 앞의 모든 경로를 삼키므로 API 라우트를 전부 정의한 뒤에 온다.
# 위에 새 엔드포인트를 추가하되 이 아래에는 넣지 말 것.
#
# 왜 필요한가 — `getUserMedia()` 는 보안 컨텍스트에서만 동작한다. 폰이
# 페이지와 API 를 **둘 다** HTTPS 로 잡아야 하는데, 화면을 별도 서버
# (`python3 -m http.server:3000`)에 두면 터널이 둘이 되고 CORS 설정이
# 필요하다. 한 오리진으로 합치면 터널 하나, CORS 0줄로 끝난다.
#
# 그래서 CORSMiddleware 를 넣지 않는다. 넣어야 한다면 그건 배치가
# 잘못됐다는 신호다.


_NO_STORE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "CDN-Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Expires": "0",
}


class _SpaStaticFiles(StaticFiles):
    """SPA 마운트 — 없는 경로는 index.html 로 돌린다.

    `/app/project/3/kanban` 같은 주소는 디스크에 파일이 없다. 라우팅은
    브라우저의 React Router 가 하므로, 404 대신 index.html 을 준다.
    (API 는 이 마운트 밖(`/api/...`)이라 여기 오지 않는다.)
    """

    async def get_response(self, path: str, scope):  # type: ignore[override]
        from starlette.exceptions import HTTPException as StarletteHTTPException

        is_asset = path.startswith(("assets/", "fonts/"))
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code == 404 and not is_asset:
                response = await super().get_response("index.html", scope)
            else:
                raise

        content_type = response.headers.get("content-type", "")
        if path in ("", "index.html") or content_type.startswith("text/html"):
            for k, v in _NO_STORE_HEADERS.items():
                response.headers[k] = v
        elif is_asset:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


class _WebStaticFiles(StaticFiles):
    """루트 정적 파일 마운트 — HTML·서비스워커·비해시 자산의 구버전 캐시를 막는다."""

    async def get_response(self, path: str, scope):  # type: ignore[override]
        response = await super().get_response(path, scope)
        lower = path.lower()
        content_type = response.headers.get("content-type", "")
        if (
            lower in ("", "index.html", "sw.js", "manifest.webmanifest")
            or lower.endswith((".html", ".js", ".css"))
            or content_type.startswith("text/html")
        ):
            for k, v in _NO_STORE_HEADERS.items():
                response.headers[k] = v
        return response


def _mount_frontend(application: FastAPI) -> Path | None:
    """화면을 붙인다 — `/app` 에 SPA(webapp/dist), `/` 에 frontend/public.

    없어도 API 는 정상 동작한다 — 백엔드만 띄우는 배포와 테스트가 있다.
    `/` 마운트가 앞의 모든 경로를 삼키므로 `/app` 을 먼저 붙여야 한다.
    """
    if SPA_EXPECTED_AT.is_dir():
        # ⛔ **`/app` 자체를 먼저 잡습니다** (결함 190).
        #
        # `mount("/app", …)` 이 잡는 것은 `^/app(/.*)$` 입니다 — 끝에 슬래시가
        # 없는 **정확히 `/app`** 은 안 걸리고, 바로 아래 `mount("/", …)` 이
        # 삼켜 `frontend/public/app` 을 찾다가 404 를 냅니다. 사람은 앱 대신
        # `{"detail":"Not Found"}` 라는 날 JSON 을 봅니다.
        #
        # 하필 그 주소가 **홈**입니다. React Router 의 `basename: "/app"` 은
        # 홈 경로(`/`)를 `/app`(슬래시 없이)으로 만들기 때문에, 로그인하면
        # 주소창이 `/app` 이 되고 거기서 **F5 를 누르면 앱이 죽었습니다.**
        # 프로젝트를 만든 직후에도 같은 자리로 갑니다(`navigate(0)` 가
        # 통째로 새로고침합니다) — 새 사용자가 제일 먼저 하는 일입니다.
        #
        # ⚠️ 307 로 `/app/` 에 보내지 않습니다. 그러면 주소가 React Router 가
        # 쓰는 것(`/app`)과 갈라져, 사람이 새로고침할 때마다 주소가 바뀝니다.
        # 같은 자리에서 **같은 index.html** 을 주고 라우팅은 브라우저가 합니다.
        @application.get("/", include_in_schema=False)
        async def _root_to_app() -> RedirectResponse:  # pragma: no cover - 정적 리다이렉트
            return RedirectResponse(url="/app/", status_code=307)

        @application.get("/app", include_in_schema=False)
        async def _spa_root() -> FileResponse:  # pragma: no cover - 정적 파일
            return FileResponse(SPA_EXPECTED_AT / "index.html", headers=_NO_STORE_HEADERS)

        application.mount(
            "/app", _SpaStaticFiles(directory=SPA_EXPECTED_AT, html=True), name="spa"
        )

    if not FRONTEND_EXPECTED_AT.is_dir():
        # 여기서 로그를 찍지 않는다 — 이 함수는 import 시점에 돌고
        # 로깅은 lifespan 에서 설정된다. 지금 찍으면 사라진다.
        return None

    application.mount(
        "/", _WebStaticFiles(directory=FRONTEND_EXPECTED_AT, html=True), name="web"
    )
    return FRONTEND_EXPECTED_AT


#: 화면이 있어야 할 자리. 없을 때 **어디를 봐야 하는지** 말해 주려고 둔다.
FRONTEND_EXPECTED_AT = Path(__file__).resolve().parents[3] / "frontend" / "public"

#: 리디자인 SPA (webapp) 의 빌드 산출물. `npm --prefix webapp run build` 가 만든다.
SPA_EXPECTED_AT = Path(__file__).resolve().parents[3] / "webapp" / "dist"

FRONTEND_DIR = _mount_frontend(app)
