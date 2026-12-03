"""설정.

시크릿은 전부 환경 변수로 받는다. 기본값을 두지 않는다 —
개발용 기본 시크릿은 그대로 배포되기 마련이다.

docs/03-시스템-아키텍처.md §6 시크릿 체크리스트
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def normalize_database_url(url: str) -> str:
    """클라우드 Postgres URL(`postgres://`, `postgresql://`)을 psycopg3 형식으로 정규화한다.

    Neon / Vercel Postgres 등은 `postgres://...` 또는 `postgresql://...` 형식을 발급한다.
    SQLAlchemy 2.x + psycopg3 조합은 `postgresql+psycopg://...` 스킴이 필요하다.
    SQLite 나 이미 드라이버가 지정된 URL 은 그대로 반환한다.
    """
    cleaned = url.strip()
    if cleaned.startswith("postgres://"):
        return "postgresql+psycopg://" + cleaned[len("postgres://") :]
    if cleaned.startswith("postgresql://"):
        return "postgresql+psycopg://" + cleaned[len("postgresql://") :]
    return cleaned


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    environment: str = "development"
    debug: bool = False

    # ── 이 팀이 사는 달력 ─────────────────────────────────
    #
    # ⚠️ **날짜 판정은 전부 이 시간대로 합니다** (결함 107).
    #
    # 마감 준수를 `completed_at.date()` 로 판정하고 있었습니다. 그건
    # **UTC 달력일**이라 한국(UTC+9)에서는 사람이 보는 날짜와 다릅니다.
    #
    #     완료 2026-09-04T16:00Z  = KST 09-05 01:00   마감 09-04
    #     칸반   (로컬 달력)  → 09-05 > 09-04  → **늦음**
    #     기여도 (UTC 달력)   → 09-04 <= 09-04 → **제때**
    #
    # 같은 업무를 두 화면이 다르게 말합니다. 화면(`kanban/board.ts`)은
    # 이미 로컬 달력으로 고쳐 놓고 그 이유를 주석에 길게 적어 뒀는데,
    # **서버만 안 고쳐져 있었습니다** — 두 벌이 있으면 한쪽만 고쳐집니다.
    #
    # 오차는 한쪽으로만 납니다: UTC 날짜는 KST 날짜보다 같거나 하루
    # 이르므로 **지연을 과소보고만 합니다.** 늦은 것이 제때로 보이지,
    # 그 반대는 없습니다. 기여도는 성적에 쓰일 수 있는 값입니다.
    #
    # Celery 도 같은 값을 씁니다(`tasks/__init__.py`) — 여기서 읽어 갑니다.
    project_timezone: str = "Asia/Seoul"

    # ── 인프라 ────────────────────────────────────────────
    database_url: str = "postgresql+psycopg://teamflow:teamflow@localhost:5432/teamflow"
    # Vercel 서버리스/Fluid Compute 또는 PgBouncer(Neon Pooled) 환경에서는
    # NullPool 을 사용해 인스턴스 간 커넥션 누수를 방지한다.
    db_use_null_pool: bool = False
    redis_url: str = "redis://localhost:6379/0"
    # 멀티 인스턴스(Vercel Fluid Compute / 다중 컨테이너) 실시간 채팅·통화 중계용.
    # 미활성화 시 기존 단일 프로세스 메모리 브로커로 동작한다.
    redis_pubsub_enabled: bool = False
    # Vercel Cron 유지보수 엔드포인트 인증 시크릿 (`/api/internal/cron/maintenance`).
    cron_secret: str | None = Field(default=None, repr=False)
    # Windows 로컬 실행은 별도 직렬 워커가 DB에 남은 큐를 처리합니다.
    local_processing: bool = False

    def resolved_database_url(self) -> str:
        return normalize_database_url(self.database_url)

    def uses_null_pool(self) -> bool:
        return self.db_use_null_pool or os.getenv("VERCEL") == "1"

    # ── 스토리지 백엔드 (로컬 디스크 | Vercel Blob Private) ─
    # storage_backend: local | vercel_blob
    storage_backend: str = "local"
    blob_read_write_token: str | None = Field(default=None, repr=False)
    blob_api_base_url: str = "https://blob.vercel-storage.com"

    # ── 오디오 저장 ───────────────────────────────────────
    # 개인정보보호법상 생체인식정보는 다른 개인정보와 분리 보관해야 한다.
    # DB와 다른 볼륨, 다른 암호화 키, 다른 접근 권한.
    # docs/07-법적-윤리-요구사항.md P4
    audio_storage_root: Path = Path("/var/teamflow/audio")

    # key_id는 식별자입니다. 실제 AES-GCM 키는 secret으로부터 파생합니다.
    # 두 값 모두 Settings를 통해 읽어 .env와 프로세스 환경의 동작을 맞춥니다.
    # 키 교체 시 기존 청크를 복호화할 수 있어야 하므로 자동 교체하지 않습니다.
    audio_encryption_key_id: str = "dev-only"
    audio_encryption_secret: str | None = Field(default=None, repr=False)

    # 보존기간. 만료 시 원본 오디오만 지우고 전사 텍스트는 남긴다.
    # docs/07 §2.4
    raw_audio_retention_days: int = 30
    segment_audio_retention_days: int = 30
    transcript_retention_days: int = 365

    # 채팅 첨부 파일 저장 루트 및 보존기간 (CHAT-006·007).
    # 미지정 시 audio_storage_root 형제 폴더(`chat_attachments`)를 사용해
    # 테스트·운영 환경이 자동으로 격리됩니다.
    chat_attachment_root: Path | None = None
    chat_attachment_retention_days: int = 90

    def resolved_chat_attachment_root(self) -> Path:
        if self.chat_attachment_root is not None:
            return self.chat_attachment_root
        return self.audio_storage_root.parent / "chat_attachments"

    # ── GitHub App ────────────────────────────────────────
    # OAuth App이 아니라 GitHub App을 쓴다. docs/03 §4.1
    github_app_id: str | None = None
    github_private_key: str | None = Field(default=None, repr=False)
    # 기존 키 파일을 직접 읽는 경로. 키 본문을 환경 파일에 복사할 필요가 없습니다.
    github_private_key_path: Path | None = None
    # 웹훅 서명 검증용. 없으면 누구나 가짜 이벤트를 주입할 수 있다.
    github_webhook_secret: str | None = Field(default=None, repr=False)

    # ── Google OAuth 2.0 ──────────────────────────────────
    google_client_id: str | None = None
    google_client_secret: str | None = Field(default=None, repr=False)
    google_redirect_uri: str | None = None

    # ── 이메일 발송 (SMTP, PROJECT-002) ──────────────────
    # 미설정 시 거짓 성공 대신 503 으로 정직하게 안내합니다.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = Field(default=None, repr=False)
    smtp_from: str | None = None
    smtp_use_tls: bool = True
    app_public_url: str = "http://127.0.0.1:8811"

    # ── AI ────────────────────────────────────────────────
    hf_token: str | None = Field(default=None, repr=False)  # pyannote community-1은 gated

    # llm_backend: vllm | llamacpp | transformers | openai | vercel_gateway | fake
    # RAM 32GB 환경에서는 llamacpp(CPU)가 1순위. docs/02 §5 전략 C
    # GPU 24GB(RTX 4090)에서는 transformers(인프로세스 GPU) 또는 vllm 지원
    # Vercel 클라우드 배포에서는 vercel_gateway 또는 openai(OpenAI 호환 API) 사용
    llm_backend: str = "llamacpp"
    llm_base_url: str = "http://localhost:8080/v1"
    llm_model: str = "local"
    llm_api_key: str | None = Field(default=None, repr=False)
    ai_gateway_api_key: str | None = Field(default=None, repr=False)
    llm_timeout_sec: float = 120.0

    def resolved_llm_api_key(self) -> str | None:
        return (self.llm_api_key or self.ai_gateway_api_key or "").strip() or None

    # asr_backend: qwen3 | openai_api | groq | fake
    #
    # "fake" 는 오디오를 보지 않고 대본을 돌려준다. GPU 도 모델도 없이
    # **업로드부터 칸반 등록까지 전 구간을 실제로 돌려 보기 위한 것**이다
    # (scripts/seed_demo.py). 시연·개발용이며 운영에서 쓰면 안 된다 —
    # `/health` 가 이 값을 그대로 노출하므로 켜져 있으면 바로 보인다.
    # "openai_api" | "groq" 는 OpenAI 호환 `/audio/transcriptions` 외부 API를 호출한다.
    asr_backend: str = "qwen3"
    asr_model: str = "Qwen/Qwen3-ASR-1.7B"
    asr_api_base_url: str = "https://api.openai.com/v1"
    asr_api_key: str | None = Field(default=None, repr=False)
    asr_api_timeout_sec: float = 120.0
    diarization_model: str = "pyannote/speaker-diarization-community-1"

    def resolved_asr_api_base_url(self) -> str:
        base = self.asr_api_base_url.strip().rstrip("/")
        if self.asr_backend == "groq" and base == "https://api.openai.com/v1":
            return "https://api.groq.com/openai/v1"
        return base

    # GPU 배타 락 TTL(초). 워커가 죽으면 이 시간 뒤 자동 해제된다. docs/03 §2.1
    gpu_lock_ttl: int = 1800

    # ── 기여도 ────────────────────────────────────────────
    scoring_algo_version: str = "scoring-v1"

    # ── WebRTC / 통화 ─────────────────────────────────────
    # 기본값은 구글 공개 STUN (docs/15 §3.2: 비용 0원).
    # 대칭 NAT 또는 폐쇄망 운영 시 TURN 서버(coturn/Metered/Cloudflare 등)를
    # JSON 문자열(`WEBRTC_ICE_SERVERS`) 또는 개별 환경변수(`TURN_URLS`,
    # `TURN_USERNAME`/`TURN_CREDENTIAL` 또는 `TURN_SHARED_SECRET`)로 설정할 수 있다.
    webrtc_ice_servers: str = '[{"urls": ["stun:stun.l.google.com:19302"]}]'
    turn_urls: str | None = None
    turn_username: str | None = None
    turn_credential: str | None = Field(default=None, repr=False)
    turn_shared_secret: str | None = Field(default=None, repr=False)
    turn_credential_ttl_sec: int = 3600

    def parse_ice_servers(
        self,
        *,
        user_id: int | None = None,
        now: float | None = None,
    ) -> list[dict[str, object]]:
        servers: list[dict[str, object]]
        try:
            parsed = json.loads(self.webrtc_ice_servers)
            if isinstance(parsed, list) and parsed:
                servers = [dict(item) for item in parsed if isinstance(item, dict)]
            else:
                servers = [{"urls": ["stun:stun.l.google.com:19302"]}]
        except Exception:
            servers = [{"urls": ["stun:stun.l.google.com:19302"]}]

        raw_turn = (self.turn_urls or "").strip()
        if raw_turn:
            urls = [part.strip() for part in raw_turn.split(",") if part.strip()]
            if urls:
                entry: dict[str, object] = {"urls": urls if len(urls) > 1 else urls[0]}
                shared_secret = (self.turn_shared_secret or "").strip()
                if shared_secret:
                    # coturn REST API / draft-uberti-behave-turn-rest 시간 제한 HMAC-SHA1 자격증명
                    ttl = max(60, int(self.turn_credential_ttl_sec))
                    expiry = int((time.time() if now is None else now) + ttl)
                    tag = str(user_id) if user_id is not None else "teamflow"
                    username = f"{expiry}:{tag}"
                    digest = hmac.new(
                        shared_secret.encode("utf-8"),
                        username.encode("utf-8"),
                        hashlib.sha1,
                    ).digest()
                    entry["username"] = username
                    entry["credential"] = base64.b64encode(digest).decode("ascii")
                elif self.turn_username and self.turn_credential:
                    entry["username"] = self.turn_username
                    entry["credential"] = self.turn_credential
                servers.append(entry)

        return servers

    # ── 로그 ──────────────────────────────────────────────
    # 이 프로젝트의 결함은 대부분 **조용히** 일어난다 — 트랙 하나가 버려지고,
    # 회의가 큐에서 멈추고, 후보가 승인되지 않는다. 예외가 안 나므로 로그가
    # 유일한 흔적인데, 그 로그가 기본 설정으로는 나가지 않았다.
    #
    # log_format: text | json  — 컨테이너 로그 수집기가 붙으면 json.
    log_level: str = "INFO"
    log_format: str = "text"

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    def require_webhook_secret(self) -> str:
        if not self.github_webhook_secret:
            raise RuntimeError(
                "GITHUB_WEBHOOK_SECRET 가 설정되지 않았습니다. "
                "서명 검증 없이는 웹훅을 받을 수 없습니다."
            )
        return self.github_webhook_secret


@lru_cache
def get_settings() -> Settings:
    return Settings()


TRUSTED_FIELDS = frozenset(
    {
        "environment",
        "debug",
        "storage_backend",
        "llm_backend",
        "asr_backend",
        "asr_model",
        "log_level",
        "log_format",
    }
)


def safe_dump(settings: Settings) -> dict[str, object]:
    """로그·헬스체크에 노출해도 되는 값만 추린다. 시크릿은 절대 넣지 않는다."""
    return {k: getattr(settings, k) for k in sorted(TRUSTED_FIELDS)}
