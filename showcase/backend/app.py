"""TeamFlow AI Showcase Studio 백엔드 서버 (`127.0.0.1:8820`).

실사용 TeamFlow(:8811)와 DB·세션·오디오가 100% 물리 분리되며,
추론은 공유 RTX 4090 GPU 허브(`127.0.0.1:8830`, 또는 테스트/가짜 폴백)를 통해
TeamFlow 의 실제 AI 엔진을 그대로 체험·측정할 수 있게 한다.

실행:
    PYTHONPATH=.;packages;backend .venv/Scripts/python.exe -m uvicorn
        showcase.backend.app:app --host 127.0.0.1 --port 8820
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import io
import json
import logging
import math
import os
import re
import secrets
import sys
import time
import wave
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode, urlparse
from uuid import uuid4

from fastapi import (
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from showcase.backend.db import (
    ensure_session,
    get_engine,
    get_upload_dir,
    purge_expired_uploads,
    session_scope,
)
from showcase.backend.meeting_synth import (
    SAMPLE_MEETING_SPECS,
    SAMPLE_META_BY_FILENAME,
    synthesize_meeting_wav,
)
from showcase.backend.models import (
    AiRun,
    AnalysisArtifact,
    BenchmarkMetric,
    TranscriptSegment,
    TranslationRecord,
)
from showcase.backend.presets import SHOWCASE_PRESETS

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _extra in (str(_REPO_ROOT / "packages"), str(_REPO_ROOT / "backend")):
    if _extra not in sys.path:
        sys.path.insert(0, _extra)

from teamflow_ai.client import AiHubError, LocalAiHubClient  # noqa: E402
from teamflow_ai.streaming_asr import (  # noqa: E402
    DEFAULT_LIVE_ASR_MODEL,
    TARGET_SAMPLE_RATE,
    StreamingAsrSession,
)
from teamflow_ai.telemetry import read_gpu_snapshot  # noqa: E402
from teamflow_ai.translator import SUPPORTED_LANGUAGES  # noqa: E402

logger = logging.getLogger("showcase.api")

MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MB
ALLOWED_AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".webm", ".ogg", ".flac"}
SAMPLES_DIR = Path(__file__).resolve().parent / "samples"
FRONTEND_DIST_DIR = Path(__file__).resolve().parents[1] / "frontend" / "dist"
SESSION_COOKIE_NAME = "showcase_session"
_FALLBACK_SESSION_SECRET = secrets.token_hex(32)


def _session_secret() -> bytes:
    env_secret = os.environ.get("SHOWCASE_SESSION_SECRET", "").strip()
    return (env_secret or _FALLBACK_SESSION_SECRET).encode("utf-8")


def _sign_session_id(sid: str) -> str:
    mac = hmac.new(_session_secret(), sid.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"{sid}.{mac}"


def _verify_session_cookie(raw: str | None) -> str | None:
    if not raw or "." not in raw:
        return None
    sid, sig = raw.rsplit(".", 1)
    if not sid or len(sid) > 64 or not all(c.isalnum() or c in "-_" for c in sid):
        return None
    expected = hmac.new(_session_secret(), sid.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, expected):
        return None
    return sid


def _is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    forwarded = request.headers.get("x-forwarded-proto", "")
    return forwarded.split(",")[0].strip().lower() == "https"


def _effective_request_hostname(request: Request) -> str:
    raw_host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or request.url.hostname
        or ""
    )
    first = raw_host.split(",")[0].strip().lower()
    if first.startswith("["):
        return first.split("]", 1)[0].lstrip("[")
    return first.split(":", 1)[0]


def _resolve_session_id(request: Request, response: Response) -> str:
    """서명된 HttpOnly 쿠키에서 세션 ID 를 검증·발급한다 (QA-P1-06)."""
    verified = _verify_session_cookie(request.cookies.get(SESSION_COOKIE_NAME))
    if verified is not None:
        return verified
    sid = uuid4().hex
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=_sign_session_id(sid),
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        path="/",
        max_age=7 * 24 * 3600,
    )
    return sid


def _is_origin_allowed(origin: str | None, host: str | None) -> bool:
    """교차 출처(CSRF / CSWSH) 요청을 차단하고 동일 출처·로컬호스트만 허용한다 (QA-P1-07)."""
    if not origin:
        return True
    parsed = urlparse(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    allowed_extra = {
        o.strip().rstrip("/")
        for o in os.environ.get("SHOWCASE_ALLOWED_ORIGINS", "").split(",")
        if o.strip()
    }
    if origin.rstrip("/") in allowed_extra:
        return True
    if host and parsed.netloc.lower() == host.lower():
        return True
    return parsed.hostname in {"127.0.0.1", "localhost", "::1"}


def _hub() -> LocalAiHubClient:
    return LocalAiHubClient(
        base_url=os.environ.get("AI_HUB_URL", "http://127.0.0.1:8830"),
        timeout=180.0,
    )


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _safe_md_json_block(data: Any) -> str:
    dumped = json.dumps(data, ensure_ascii=False, indent=2)
    # 4개 이상의 물결표 펜스 탈출 방지
    safe = dumped.replace("~~~~", "~~~ ~")
    return f"~~~~json\n{safe}\n~~~~"


def _ensure_fallback_sample_wav() -> Path:
    """신규 클론 등 샘플 WAV가 없을 때 합성 데모 WAV 를 로컬 임시 폴더에 생성한다."""
    sample_dir = get_upload_dir() / "_samples"
    sample_dir.mkdir(parents=True, exist_ok=True)
    target = sample_dir / "sample_demo_tone.wav"
    if not target.is_file():
        duration = 2.0
        n_samples = int(TARGET_SAMPLE_RATE * duration)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(TARGET_SAMPLE_RATE)
            frames = bytearray()
            for i in range(n_samples):
                t = i / TARGET_SAMPLE_RATE
                amp = 0.25 if 0.2 <= t <= 1.7 else 0.0
                val = int(amp * math.sin(2.0 * math.pi * 440.0 * t) * 32767.0)
                frames.extend(val.to_bytes(2, "little", signed=True))
            wf.writeframes(bytes(frames))
        target.write_bytes(buf.getvalue())
    return target


_SAMPLE_ORDER = {spec["filename"]: idx for idx, spec in enumerate(SAMPLE_MEETING_SPECS)}
_SYNTH_ID_RE = re.compile(r"^[0-9a-f]{16,64}$")


def _list_sample_audio_files() -> list[str]:
    files = sorted(p.name for p in SAMPLES_DIR.glob("*.wav")) if SAMPLES_DIR.is_dir() else []
    if files:
        files.sort(key=lambda name: (_SAMPLE_ORDER.get(name, 100), name))
        return files
    fallback = _ensure_fallback_sample_wav()
    return [fallback.name]


def _build_sample_audio_catalog(sample_files: list[str]) -> list[dict[str, Any]]:
    catalog: list[dict[str, Any]] = []
    for fname in sample_files:
        meta = SAMPLE_META_BY_FILENAME.get(fname)
        if meta is not None:
            lang = "en" if fname == "sample_en_global_2spk.wav" else "ko"
            catalog.append(
                {
                    **meta,
                    "language": lang,
                    "audio_url": f"/api/showcase/samples/{fname}",
                    "download_url": f"/api/showcase/samples/{fname}?download=1",
                }
            )
        else:
            catalog.append(
                {
                    "filename": fname,
                    "title": fname.removesuffix(".wav").replace("_", " "),
                    "description": "내장 회의 녹음 샘플 WAV 파일",
                    "speakers": 2,
                    "duration_hint": "샘플",
                    "language": "auto",
                    "audio_url": f"/api/showcase/samples/{fname}",
                    "download_url": f"/api/showcase/samples/{fname}?download=1",
                }
            )
    return catalog


def _resolve_synth_audio_path(sid: str, audio_id: str) -> Path | None:
    if not _SYNTH_ID_RE.fullmatch(audio_id):
        return None
    if not sid or len(sid) > 64 or not all(c.isalnum() or c in "-_" for c in sid):
        return None
    candidate = get_upload_dir() / f"synth_{sid}_{audio_id}.wav"
    return candidate if candidate.is_file() else None


def _resolve_sample_audio_path(filename: str) -> Path | None:
    safe_name = Path(filename).name
    if safe_name != filename or not safe_name.lower().endswith(".wav"):
        return None
    candidate = SAMPLES_DIR / safe_name
    if candidate.is_file():
        return candidate
    fallback_dir = get_upload_dir() / "_samples"
    fallback = fallback_dir / safe_name
    if fallback.is_file():
        return fallback
    if safe_name == "sample_demo_tone.wav":
        return _ensure_fallback_sample_wav()
    return None


async def _periodic_upload_purge() -> None:
    """매시간 만료된 임시 시연 오디오를 정리한다 (QA-P3-05)."""
    while True:
        await asyncio.sleep(3600)
        try:
            removed = await run_in_threadpool(purge_expired_uploads, max_age_hours=24)
            if removed:
                logger.info("주기적 만료 시연 임시 오디오 %d건 정리 완료", removed)
        except Exception as exc:
            logger.warning("주기적 임시 오디오 정리 실패: %s", exc)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    await run_in_threadpool(get_engine)
    removed = await run_in_threadpool(purge_expired_uploads, max_age_hours=24)
    if removed:
        logger.info("만료 시연 임시 오디오 %d건 정리 완료", removed)
    purge_task = asyncio.create_task(_periodic_upload_purge())
    try:
        yield
    finally:
        purge_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await purge_task


app = FastAPI(
    title="TeamFlow AI Showcase Studio",
    version="2.0.0",
    lifespan=_lifespan,
)
app.add_middleware(GZipMiddleware, minimum_size=500)


@app.middleware("http")
async def _security_and_origin_middleware(request: Request, call_next):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        host = request.headers.get("host")
        if not _is_origin_allowed(origin, host):
            return JSONResponse(
                status_code=403,
                content={"detail": "허용되지 않은 출처(Origin)의 요청입니다."},
            )
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    return resp


@app.exception_handler(AiHubError)
async def _handle_ai_hub_error(_request: Request, exc: AiHubError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


@app.exception_handler(Exception)
async def _handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Showcase 처리 중 예기치 못한 오류: %s", exc)
    return JSONResponse(
        status_code=500,
        content={"detail": "AI 처리 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."},
    )


def _format_srt_ts(sec: float) -> str:
    ms = max(0, round(sec * 1000))
    h = ms // 3_600_000
    m = (ms % 3_600_000) // 60_000
    s = (ms % 60_000) // 1000
    rem = ms % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{rem:03d}"


def _vram_used_mb() -> int:
    return read_gpu_snapshot().vram_used_mb


class _StrippedModel(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)


class UnloadIn(_StrippedModel):
    slot: str | None = None


class TranslateIn(_StrippedModel):
    session_id: str = "default"
    text: str = Field(min_length=1, max_length=8000)
    source_lang: str = "ko"
    target_lang: str = "en"
    engine: str | None = None
    glossary: dict[str, str] | None = None


class TranslateCompareIn(_StrippedModel):
    session_id: str = "default"
    text: str = Field(min_length=1, max_length=4000)
    source_lang: str = "ko"
    target_lang: str = "en"
    engines: list[str] = Field(default_factory=lambda: ["qwen", "nllb"])
    glossary: dict[str, str] | None = None


class UtteranceIn(_StrippedModel):
    id: int | None = None
    speaker: str = "발언자 1"
    text: str = Field(min_length=1, max_length=4000)
    start_sec: float = 0.0
    end_sec: float = 0.0


class MeetingAnalyzeIn(_StrippedModel):
    session_id: str = "default"
    utterances: list[UtteranceIn] = Field(min_length=1, max_length=300)
    mode: str = "hybrid"


class UtteranceTypeIn(_StrippedModel):
    session_id: str = "default"
    utterances: list[UtteranceIn] = Field(min_length=1, max_length=300)
    mode: str = "hybrid"


class InefficiencyIn(_StrippedModel):
    session_id: str = "default"
    utterances: list[UtteranceIn] = Field(min_length=1, max_length=300)
    use_semantic: bool = True


class SemanticQaIn(_StrippedModel):
    session_id: str = "default"
    question: str = Field(min_length=1, max_length=1000)
    corpus: list[dict[str, Any]] = Field(default_factory=list, max_length=500)
    top_k: int = Field(default=5, ge=1, le=10)
    use_llm: bool = True


class PreMeetingBriefIn(_StrippedModel):
    session_id: str = "default"
    project_name: str = Field(min_length=1, max_length=120)
    unresolved_issues: list[dict[str, Any]] = Field(default_factory=list)
    next_agenda: list[dict[str, Any]] = Field(default_factory=list)
    overdue_tasks: list[dict[str, Any]] = Field(default_factory=list)
    upcoming_tasks: list[dict[str, Any]] = Field(default_factory=list)
    use_llm: bool = False


class ChatToTaskDraftIn(_StrippedModel):
    session_id: str = "default"
    message_text: str = Field(min_length=1, max_length=4000)
    existing_tasks: list[dict[str, Any]] = Field(default_factory=list)
    member_names: list[str] = Field(default_factory=list)


class SynthMeetingIn(_StrippedModel):
    utterances: list[UtteranceIn] = Field(min_length=1, max_length=16)
    filename_hint: str = Field(default="teamflow_custom_meeting.wav", max_length=80)


_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0%" stop-color="#4F46E5"/><stop offset="100%" stop-color="#06B6D4"/>'
    "</linearGradient></defs>"
    '<rect width="64" height="64" rx="16" fill="url(#g)"/>'
    '<path d="M18 22h28v6H35v18h-6V28H18z" fill="#fff"/>'
    "</svg>"
)


def _clip_preview(text: str, limit: int) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


@app.get("/favicon.ico", include_in_schema=False)
async def showcase_favicon() -> Response:
    """초기 진입 시 /favicon.ico 404 콘솔 오류 방지 (D-05)."""
    return Response(
        content=_FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/health")
@app.get("/api/showcase/health")
async def showcase_health() -> dict[str, Any]:
    status = await run_in_threadpool(_hub().gpu_status)
    return {
        "status": "ok",
        "service": "teamflow-ai-showcase",
        "gpu": status.get("gpu"),
        "hub_status": status.get("hub_status", "connected"),
    }


@app.get("/api/showcase/config")
async def showcase_config(request: Request, response: Response) -> dict[str, Any]:
    """무인 전시 키오스크 동작 설정(유휴 리셋 시간, 기본 전시 모드, 언로드 허용 여부)."""
    _resolve_session_id(request, response)
    kiosk_raw = os.environ.get("SHOWCASE_KIOSK_DEFAULT", "1").strip().lower()
    unload_raw = os.environ.get("SHOWCASE_ALLOW_GPU_UNLOAD", "1").strip().lower()
    try:
        idle_timeout = max(0, int(os.environ.get("SHOWCASE_IDLE_TIMEOUT_SEC", "105")))
    except ValueError:
        idle_timeout = 105
    try:
        idle_countdown = max(5, int(os.environ.get("SHOWCASE_IDLE_COUNTDOWN_SEC", "15")))
    except ValueError:
        idle_countdown = 15
    # P2-06: 로컬 접속(127.0.0.1/localhost) 시 로컬 본체 앱(:8811) 우선, 외부 접속 시 퍼블릭 URL
    configured_public = os.environ.get("TEAMFLOW_PUBLIC_URL", "").strip()
    is_local_host = _effective_request_hostname(request) in {"127.0.0.1", "localhost", "::1"}
    if configured_public:
        teamflow_app_url = configured_public
    elif is_local_host:
        teamflow_app_url = "http://127.0.0.1:8811/app/"
    else:
        teamflow_app_url = "https://teamflow-ai.stream/app/"
    return {
        "kiosk_default": kiosk_raw not in {"0", "false", "no"},
        "idle_timeout_sec": idle_timeout,
        "idle_countdown_sec": idle_countdown,
        "allow_gpu_unload": unload_raw not in {"0", "false", "no"},
        "teamflow_app_url": teamflow_app_url,
    }


@app.post("/api/showcase/session/reset")
async def showcase_session_reset(request: Request, response: Response) -> dict[str, Any]:
    """다음 무인 전시 관람객을 위해 새 서명 세션 쿠키를 발급해 이전 이력을 격리한다."""
    sid = uuid4().hex
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=_sign_session_id(sid),
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        path="/",
        max_age=7 * 24 * 3600,
    )
    return {"ok": True, "session_reset": True}


@app.get("/api/showcase/gpu/status")
async def showcase_gpu_status() -> dict[str, Any]:
    return await run_in_threadpool(_hub().gpu_status)


@app.post("/api/showcase/gpu/unload")
async def showcase_gpu_unload(
    request: Request,
    payload: UnloadIn | None = None,
) -> dict[str, Any]:
    allow = os.environ.get("SHOWCASE_ALLOW_GPU_UNLOAD", "1").strip().lower()
    if allow in {"0", "false", "no"}:
        raise HTTPException(403, "이 환경에서는 GPU 모델 언로드가 비활성화되어 있습니다.")
    admin_token = os.environ.get("SHOWCASE_ADMIN_TOKEN", "").strip()
    if admin_token:
        provided = (request.headers.get("x-showcase-token") or "").strip()
        if not hmac.compare_digest(provided, admin_token):
            raise HTTPException(403, "유효한 관리자 토큰이 필요합니다.")
    slot = payload.slot if payload is not None else None
    return await run_in_threadpool(_hub().gpu_unload, slot)


@app.get("/api/showcase/presets")
async def showcase_presets(request: Request, response: Response) -> dict[str, Any]:
    _resolve_session_id(request, response)
    sample_audio_files = await run_in_threadpool(_list_sample_audio_files)
    return {
        "presets": SHOWCASE_PRESETS,
        "sample_audio_files": sample_audio_files,
        "sample_audio_catalog": _build_sample_audio_catalog(sample_audio_files),
        "supported_languages": SUPPORTED_LANGUAGES,
        "default_live_asr_model": DEFAULT_LIVE_ASR_MODEL,
    }


@app.get("/api/showcase/samples/{filename}")
async def showcase_sample_audio(
    filename: str,
    download: bool = Query(default=False),
) -> FileResponse:
    """샘플 오디오 WAV 스트리밍/다운로드 엔드포인트 (SCFE-006)."""
    target = await run_in_threadpool(_resolve_sample_audio_path, filename)
    if target is None or not target.is_file():
        raise HTTPException(404, f"샘플 오디오를 찾을 수 없습니다: {filename}")
    return FileResponse(
        target,
        media_type="audio/wav",
        filename=target.name,
        content_disposition_type="attachment" if download else "inline",
    )


@app.post("/api/showcase/tts/meeting")
async def showcase_synth_meeting_audio(
    payload: SynthMeetingIn, request: Request, response: Response
) -> dict[str, Any]:
    """임의 회의 대본을 다중 화자 16kHz PCM WAV 파일로 오프라인 합성한다."""
    sid = _resolve_session_id(request, response)
    try:
        wav_bytes, duration_sec, speaker_count = await run_in_threadpool(
            synthesize_meeting_wav,
            [u.model_dump() for u in payload.utterances],
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc

    audio_id = uuid4().hex
    target = get_upload_dir() / f"synth_{sid}_{audio_id}.wav"
    await run_in_threadpool(target.write_bytes, wav_bytes)
    safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(payload.filename_hint).stem).strip("_")
    safe_dl_name = f"{safe_stem or 'teamflow_custom_meeting'}.wav"
    return {
        "audio_id": audio_id,
        "filename": safe_dl_name,
        "duration_sec": duration_sec,
        "speaker_count": speaker_count,
        "size_bytes": len(wav_bytes),
        "audio_url": f"/api/showcase/tts/audio/{audio_id}",
        "download_url": f"/api/showcase/tts/audio/{audio_id}?download=1",
    }


@app.get("/api/showcase/tts/audio/{audio_id}")
async def showcase_get_synth_audio(
    audio_id: str,
    request: Request,
    response: Response,
    download: bool = Query(default=False),
) -> FileResponse:
    """현재 세션에서 합성한 임의 회의 녹음 WAV 를 스트리밍·다운로드한다 (세션 격리)."""
    sid = _resolve_session_id(request, response)
    target = await run_in_threadpool(_resolve_synth_audio_path, sid, audio_id)
    if target is None:
        raise HTTPException(404, "합성된 회의 녹음 파일을 찾을 수 없습니다.")
    return FileResponse(
        target,
        media_type="audio/wav",
        filename=f"teamflow_meeting_{audio_id[:8]}.wav",
        content_disposition_type="attachment" if download else "inline",
    )


def _save_stt_run(
    *,
    session_id: str,
    preset_audio: str | None,
    filename: str,
    language: str,
    diarize: bool,
    num_speakers: int | None,
    saved_path: str | None,
    engine: str,
    result: dict[str, Any],
) -> str:
    run_id = uuid4().hex
    with session_scope() as s:
        sid = ensure_session(s, session_id)
        run = AiRun(
            id=run_id,
            session_id=sid,
            preset_id=preset_audio,
            module_type="stt_file",
            status="done",
            model_name=str(result.get("engine") or engine),
            params_json={
                "filename": filename,
                "language": language,
                "diarize": diarize,
                "num_speakers": num_speakers,
            },
            input_audio_path=saved_path,
            audio_duration_sec=float(result.get("duration_sec") or 0.0),
            latency_ms=int(result.get("latency_ms") or 0),
            rtf=float(result.get("rtf") or 0.0),
            completed_at=datetime.now(UTC),
        )
        s.add(run)
        s.flush()
        for seg in result.get("segments", []):
            s.add(
                TranscriptSegment(
                    run_id=run_id,
                    seq_index=int(seg.get("seq", 0)),
                    speaker_label=str(seg.get("speaker", "발언자 1")),
                    start_sec=float(seg.get("start_sec", 0.0)),
                    end_sec=float(seg.get("end_sec", 0.0)),
                    source_lang=str(seg.get("language", "ko")),
                    text=str(seg.get("text", "")),
                    confidence=float(seg.get("confidence", 0.0)),
                )
            )
        s.add(
            BenchmarkMetric(
                run_id=run_id,
                stage="stt_file",
                model_name=str(result.get("engine") or engine),
                latency_ms=int(result.get("latency_ms") or 0),
                vram_peak_mb=_vram_used_mb(),
            )
        )
    return run_id


@app.post("/api/showcase/stt/file")
async def showcase_stt_file(
    request: Request,
    response: Response,
    file: Annotated[UploadFile | None, File()] = None,
    preset_audio: Annotated[str | None, Form()] = None,
    synth_audio_id: Annotated[str | None, Form()] = None,
    engine: Annotated[str, Form()] = "faster-whisper",
    model_name: Annotated[str, Form()] = DEFAULT_LIVE_ASR_MODEL,
    language: Annotated[str, Form()] = "auto",
    diarize: Annotated[bool, Form()] = True,
    num_speakers: Annotated[int | None, Form()] = None,
) -> dict[str, Any]:
    """AI-01: 오디오 파일(또는 내장 샘플·임의 합성 WAV) 전사 + 화자분리 실행 및 결과 DB 저장."""
    sid = _resolve_session_id(request, response)
    filename = "sample.wav"
    data: bytes = b""
    upload_target: Path | None = None

    if file is not None:
        raw_name = Path(file.filename or "upload.wav").name
        ext = Path(raw_name).suffix.lower()
        if ext not in ALLOWED_AUDIO_EXTS:
            raise HTTPException(
                400,
                "지원하지 않는 오디오 형식입니다 (WAV, MP3, M4A, WebM, OGG, FLAC만 허용).",
            )
        filename = raw_name
        data = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "오디오 파일 크기가 100MB 상한을 초과했습니다.")
        if not data:
            raise HTTPException(400, "빈 오디오 파일입니다.")
        # QA-P1-10: 사용자 파일명은 디스크 경로에 보간하지 않고 UUID + 화이트리스트 확장자만 사용
        upload_target = get_upload_dir() / f"{uuid4().hex}{ext}"
        await run_in_threadpool(upload_target.write_bytes, data)
    elif synth_audio_id:
        target = await run_in_threadpool(_resolve_synth_audio_path, sid, synth_audio_id)
        if target is None:
            raise HTTPException(404, "합성된 회의 녹음 파일을 찾을 수 없습니다.")
        filename = f"custom_meeting_{synth_audio_id[:8]}.wav"
        data = await run_in_threadpool(target.read_bytes)
    elif preset_audio:
        target = await run_in_threadpool(_resolve_sample_audio_path, preset_audio)
        if target is None or not target.is_file():
            raise HTTPException(404, f"샘플 오디오를 찾을 수 없습니다: {preset_audio}")
        filename = target.name
        data = await run_in_threadpool(target.read_bytes)
    else:
        raise HTTPException(400, "오디오 파일 또는 샘플 오디오를 선택해 주세요.")

    lang_arg = None if not language or language == "auto" else language
    try:
        result = await run_in_threadpool(
            _hub().transcribe_file,
            data,
            filename=filename,
            engine=engine,
            model_name=model_name,
            language=lang_arg,
            diarize=diarize,
            num_speakers=num_speakers,
        )
    except ValueError as exc:
        if upload_target is not None:
            upload_target.unlink(missing_ok=True)
        raise HTTPException(400, str(exc)) from exc
    except Exception:
        if upload_target is not None:
            upload_target.unlink(missing_ok=True)
        raise

    run_id = await run_in_threadpool(
        _save_stt_run,
        session_id=sid,
        preset_audio=preset_audio,
        filename=filename,
        language=language,
        diarize=diarize,
        num_speakers=num_speakers,
        saved_path=str(upload_target) if upload_target is not None else None,
        engine=engine,
        result=result,
    )
    return {"run_id": run_id, "filename": filename, **result}


def _save_translate_run(
    *,
    session_id: str,
    source_lang: str,
    target_lang: str,
    text: str,
    res: dict[str, Any],
) -> str:
    run_id = uuid4().hex
    with session_scope() as s:
        sid = ensure_session(s, session_id)
        s.add(
            AiRun(
                id=run_id,
                session_id=sid,
                module_type="translate",
                status="done",
                model_name=str(res.get("effective_engine") or ""),
                params_json={
                    "source_lang": source_lang,
                    "target_lang": target_lang,
                    "preview": f"{source_lang}→{target_lang} · {_clip_preview(text, 36)}",
                    "cached": bool(res.get("cached")),
                },
                latency_ms=int(res.get("latency_ms") or 0),
                completed_at=datetime.now(UTC),
            )
        )
        s.flush()
        s.add(
            TranslationRecord(
                run_id=run_id,
                engine=str(res.get("effective_engine") or ""),
                source_lang=source_lang,
                target_lang=target_lang,
                source_text=text,
                translated_text=str(res.get("translated_text") or ""),
                latency_ms=int(res.get("latency_ms") or 0),
            )
        )
        s.add(
            BenchmarkMetric(
                run_id=run_id,
                stage="translate",
                model_name=str(res.get("effective_engine") or ""),
                latency_ms=int(res.get("latency_ms") or 0),
                vram_peak_mb=_vram_used_mb(),
            )
        )
    return run_id


@app.post("/api/showcase/translate")
async def showcase_translate(
    payload: TranslateIn, request: Request, response: Response
) -> dict[str, Any]:
    """AI-03: 실시간·단문 AI 번역 + 용어집 적용."""
    sid = _resolve_session_id(request, response)
    res = await run_in_threadpool(
        _hub().translate,
        payload.text,
        source_lang=payload.source_lang,
        target_lang=payload.target_lang,
        engine=payload.engine,
        glossary=payload.glossary,
    )
    run_id = await run_in_threadpool(
        _save_translate_run,
        session_id=sid,
        source_lang=payload.source_lang,
        target_lang=payload.target_lang,
        text=payload.text,
        res=res,
    )
    return {"run_id": run_id, **res}


def _save_translate_compare_run(
    *,
    session_id: str,
    source_lang: str,
    target_lang: str,
    text: str,
    res: dict[str, Any],
) -> str:
    results = res.get("results") or []
    total_ms = sum(int(item.get("latency_ms") or 0) for item in results)
    engines_label = " vs ".join(str(item.get("effective_engine") or "") for item in results)[:120]
    run_id = uuid4().hex
    with session_scope() as s:
        sid = ensure_session(s, session_id)
        s.add(
            AiRun(
                id=run_id,
                session_id=sid,
                module_type="translate_compare",
                status="done",
                model_name=engines_label or "compare",
                params_json={
                    "source_lang": source_lang,
                    "target_lang": target_lang,
                    "preview": f"{source_lang}→{target_lang} 비교 · {_clip_preview(text, 32)}",
                    "cached": bool(results) and all(bool(it.get("cached")) for it in results),
                },
                latency_ms=total_ms,
                completed_at=datetime.now(UTC),
            )
        )
        s.flush()
        for item in results:
            s.add(
                TranslationRecord(
                    run_id=run_id,
                    engine=str(item.get("effective_engine") or item.get("requested_engine") or ""),
                    source_lang=source_lang,
                    target_lang=target_lang,
                    source_text=text,
                    translated_text=str(item.get("translated_text") or ""),
                    latency_ms=int(item.get("latency_ms") or 0),
                )
            )
        s.add(
            BenchmarkMetric(
                run_id=run_id,
                stage="translate_compare",
                model_name=engines_label or "compare",
                latency_ms=total_ms,
                vram_peak_mb=_vram_used_mb(),
            )
        )
    return run_id


@app.post("/api/showcase/translate/compare")
async def showcase_translate_compare(
    payload: TranslateCompareIn, request: Request, response: Response
) -> dict[str, Any]:
    """AI-03: 복수 번역 엔진 지연시간·품질 나란히 비교."""
    sid = _resolve_session_id(request, response)
    res = await run_in_threadpool(
        _hub().translate_compare,
        payload.text,
        source_lang=payload.source_lang,
        target_lang=payload.target_lang,
        engines=payload.engines,
        glossary=payload.glossary,
    )
    run_id = await run_in_threadpool(
        _save_translate_compare_run,
        session_id=sid,
        source_lang=payload.source_lang,
        target_lang=payload.target_lang,
        text=payload.text,
        res=res,
    )
    return {"run_id": run_id, **res}


@app.post("/api/showcase/analyze/meeting")
async def showcase_analyze_meeting(
    payload: MeetingAnalyzeIn, request: Request, response: Response
) -> dict[str, Any]:
    """AI-04: 회의 종합 분석 (요약·결정·업무 후보·미해결·하이라이트)."""
    sid = _resolve_session_id(request, response)
    res = await run_in_threadpool(
        _hub().analyze_meeting,
        [u.model_dump() for u in payload.utterances],
        mode=payload.mode,
    )
    first_text = _clip_preview(payload.utterances[0].text, 40) if payload.utterances else ""
    run_id = await run_in_threadpool(
        _save_analysis_run,
        session_id=sid,
        module_type="meeting_analysis",
        model_name=str(res.get("engine") or ""),
        latency_ms=int(res.get("latency_ms") or 0),
        result=res,
        preview=f"{len(payload.utterances)}개 발언 · {first_text}",
    )
    return {"run_id": run_id, **res}


@app.post("/api/showcase/analyze/utterance-types")
async def showcase_utterance_types(
    payload: UtteranceTypeIn, request: Request, response: Response
) -> dict[str, Any]:
    """AI-05: 한국어 13종 발화유형 분류기."""
    sid = _resolve_session_id(request, response)
    res = await run_in_threadpool(
        _hub().classify_utterances,
        [u.model_dump() for u in payload.utterances],
        mode=payload.mode,
    )
    first_text = _clip_preview(payload.utterances[0].text, 36) if payload.utterances else ""
    run_id = await run_in_threadpool(
        _save_analysis_run,
        session_id=sid,
        module_type="utterance_types",
        model_name=str(res.get("engine") or ""),
        latency_ms=int(res.get("latency_ms") or 0),
        result=res,
        preview=f"{len(payload.utterances)}개 발언 · {first_text}",
    )
    return {"run_id": run_id, **res}


@app.post("/api/showcase/analyze/inefficiency")
async def showcase_inefficiency(
    payload: InefficiencyIn, request: Request, response: Response
) -> dict[str, Any]:
    """AI-06: 회의 비효율 5대 시그널 탐지 (규칙 vs bge-m3 시맨틱 비교)."""
    sid = _resolve_session_id(request, response)
    res = await run_in_threadpool(
        _hub().analyze_inefficiencies,
        [u.model_dump() for u in payload.utterances],
        use_semantic=payload.use_semantic,
    )
    run_id = await run_in_threadpool(
        _save_analysis_run,
        session_id=sid,
        module_type="inefficiency",
        model_name=str(res.get("engine") or ""),
        latency_ms=int(res.get("latency_ms") or 0),
        result=res,
        preview=f"{len(payload.utterances)}개 발언 · 관찰 {int(res.get('signal_count') or 0)}건",
    )
    return {"run_id": run_id, **res}


@app.post("/api/showcase/search/ask")
async def showcase_semantic_qa(
    payload: SemanticQaIn, request: Request, response: Response
) -> dict[str, Any]:
    """AI-07: 크로스-미팅 시맨틱 검색 & 근거 강제 Q&A."""
    sid = _resolve_session_id(request, response)
    res = await run_in_threadpool(
        _hub().semantic_qa,
        payload.question,
        payload.corpus,
        top_k=payload.top_k,
        min_score=None,
        use_llm=payload.use_llm,
    )
    emb_eng = str(res.get("embedding_engine") or "")
    llm_eng = str(res.get("llm_engine") or "")
    combined_model = (
        f"{emb_eng} + {llm_eng}"
        if llm_eng and llm_eng not in {"none", "extractive"}
        else emb_eng
    )
    run_id = await run_in_threadpool(
        _save_analysis_run,
        session_id=sid,
        module_type="semantic_qa",
        model_name=combined_model,
        latency_ms=int(res.get("latency_ms") or 0),
        result=res,
        preview=_clip_preview(payload.question, 52),
    )
    return {"run_id": run_id, **res}


@app.post("/api/showcase/brief/pre-meeting")
async def showcase_pre_meeting_brief(
    payload: PreMeetingBriefIn, request: Request, response: Response
) -> dict[str, Any]:
    """AI-08: 회의 전 30초 브리핑."""
    sid = _resolve_session_id(request, response)
    res = await run_in_threadpool(
        _hub().pre_meeting_brief,
        project_name=payload.project_name,
        unresolved_issues=payload.unresolved_issues,
        next_agenda=payload.next_agenda,
        overdue_tasks=payload.overdue_tasks,
        upcoming_tasks=payload.upcoming_tasks,
        use_llm=payload.use_llm,
    )
    run_id = await run_in_threadpool(
        _save_analysis_run,
        session_id=sid,
        module_type="pre_meeting_brief",
        model_name=str(res.get("engine") or "rule-synthesis"),
        latency_ms=int(res.get("latency_ms") or 0),
        result=res,
        preview=f"{payload.project_name} · {len(res.get('bullets') or [])}개 항목",
    )
    return {"run_id": run_id, **res}


@app.post("/api/showcase/draft/chat-to-task")
async def showcase_chat_to_task(
    payload: ChatToTaskDraftIn, request: Request, response: Response
) -> dict[str, Any]:
    """AI-08: 채팅→업무 초안 자동 채우기 + 시맨틱 중복 경고."""
    sid = _resolve_session_id(request, response)
    res = await run_in_threadpool(
        _hub().draft_task_from_chat,
        payload.message_text,
        existing_tasks=payload.existing_tasks,
        member_names=payload.member_names,
    )
    run_id = await run_in_threadpool(
        _save_analysis_run,
        session_id=sid,
        module_type="chat_to_task",
        model_name=str(res.get("embedding_engine") or "bge-m3"),
        latency_ms=int(res.get("latency_ms") or 0),
        result=res,
        preview=_clip_preview(payload.message_text, 52),
    )
    return {"run_id": run_id, **res}


def _list_runs_for_session(sid: str, limit: int) -> list[dict[str, Any]]:
    with session_scope() as s:
        stmt = (
            select(AiRun)
            .where(AiRun.session_id == sid)
            .order_by(AiRun.created_at.desc())
            .limit(limit)
        )
        rows = s.scalars(stmt).all()
        out: list[dict[str, Any]] = []
        for r in rows:
            params = r.params_json if isinstance(r.params_json, dict) else {}
            preview = str(params.get("preview") or params.get("filename") or "").strip()
            out.append(
                {
                    "id": r.id,
                    "session_id": r.session_id,
                    "module_type": r.module_type,
                    "status": r.status,
                    "model_name": r.model_name,
                    "preview": preview or None,
                    "audio_duration_sec": r.audio_duration_sec,
                    "latency_ms": r.latency_ms,
                    "rtf": r.rtf,
                    "cached": bool(params.get("cached", False)),
                    "created_at": _iso_utc(r.created_at),
                }
            )
        return out


@app.get("/api/showcase/runs")
async def showcase_list_runs(
    request: Request,
    response: Response,
    limit: int = Query(default=25, ge=1, le=100),
) -> dict[str, Any]:
    """현재 세션의 최근 AI 실행 이력 및 벤치마크 지연시간 조회 (QA-P1-06)."""
    sid = _resolve_session_id(request, response)
    runs = await run_in_threadpool(_list_runs_for_session, sid, limit)
    return {"runs": runs}


def _load_run_bundle(run_id: str, sid: str) -> dict[str, Any] | None:
    with session_scope() as s:
        run = s.get(AiRun, run_id)
        if run is None or run.session_id != sid:
            return None
        segs = s.scalars(
            select(TranscriptSegment)
            .where(TranscriptSegment.run_id == run_id)
            .order_by(TranscriptSegment.seq_index.asc())
        ).all()
        translations = s.scalars(
            select(TranslationRecord).where(TranslationRecord.run_id == run_id)
        ).all()
        artifacts = s.scalars(
            select(AnalysisArtifact).where(AnalysisArtifact.run_id == run_id)
        ).all()
        return {
            "run": {
                "id": run.id,
                "module_type": run.module_type,
                "model_name": run.model_name,
                "latency_ms": run.latency_ms,
                "rtf": run.rtf,
                "created_at": _iso_utc(run.created_at),
            },
            "segments": [
                {
                    "seq": seg.seq_index,
                    "speaker": seg.speaker_label,
                    "start_sec": seg.start_sec,
                    "end_sec": seg.end_sec,
                    "text": seg.text,
                    "confidence": seg.confidence,
                }
                for seg in segs
            ],
            "translations": [
                {
                    "engine": tr.engine,
                    "source_lang": tr.source_lang,
                    "target_lang": tr.target_lang,
                    "source_text": tr.source_text,
                    "translated_text": tr.translated_text,
                    "latency_ms": tr.latency_ms,
                }
                for tr in translations
            ],
            "artifacts": [
                {"type": art.artifact_type, "result": art.result_json} for art in artifacts
            ],
        }


@app.get("/api/showcase/runs/{run_id}")
async def showcase_get_run(
    run_id: str, request: Request, response: Response
) -> dict[str, Any]:
    """현재 세션의 단일 실행 상세 조회 (히스토리 드로어/모달용)."""
    sid = _resolve_session_id(request, response)
    bundle = await run_in_threadpool(_load_run_bundle, run_id, sid)
    if bundle is None:
        raise HTTPException(404, "실행 기록을 찾을 수 없습니다.")
    return bundle


@app.get("/api/showcase/runs/{run_id}/export")
async def showcase_export_run(
    run_id: str,
    request: Request,
    response: Response,
    fmt: str = Query(default="json", pattern="^(srt|md|json)$"),
):
    """저장된 AI 실행 결과를 SRT / Markdown / JSON 으로 내보낸다."""
    sid = _resolve_session_id(request, response)
    bundle = await run_in_threadpool(_load_run_bundle, run_id, sid)
    if bundle is None:
        raise HTTPException(404, "실행 기록을 찾을 수 없습니다.")

    run = bundle["run"]
    segs = bundle["segments"]
    translations = bundle["translations"]
    artifacts = bundle["artifacts"]

    if fmt == "srt":
        if not segs:
            raise HTTPException(
                400, "이 실행 기록에는 SRT로 내보낼 음성 자막 구간이 없습니다."
            )
        blocks = [
            f"{idx + 1}\n{_format_srt_ts(seg['start_sec'])} --> "
            f"{_format_srt_ts(max(seg['start_sec'] + 0.5, seg['end_sec']))}\n"
            f"[{seg['speaker']}] {seg['text']}"
            for idx, seg in enumerate(segs)
        ]
        return PlainTextResponse(
            "\n\n".join(blocks),
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{run_id}.srt"'},
        )
    if fmt == "md":
        lines = [
            f"# TeamFlow AI Showcase 결과 ({run['module_type']})",
            f"- 모델: `{run['model_name']}` · 지연: `{run['latency_ms']}ms`",
            "",
        ]
        if segs:
            lines.append("## 전사 내용")
            for seg in segs:
                lines.append(
                    f"- **[{seg['start_sec']:.1f}s] {seg['speaker']}**: {seg['text']}"
                )
        if translations:
            lines.append("\n## 번역 결과")
            for tr in translations:
                lines.append(
                    f"- **[{tr['engine']}] ({tr['source_lang']} → {tr['target_lang']}, "
                    f"{tr['latency_ms']}ms)**"
                )
                lines.append(f"  - 원문: {tr['source_text']}")
                lines.append(f"  - 번역: {tr['translated_text']}")
        for art in artifacts:
            lines.append(f"\n## 분석 결과 ({art['type']})")
            lines.append(_safe_md_json_block(art["result"]))
        return PlainTextResponse(
            "\n".join(lines),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{run_id}.md"'},
        )
    return JSONResponse(
        content={
            "run": run,
            "segments": segs,
            "translations": translations,
            "artifacts": [a["result"] for a in artifacts],
        },
        headers={"Content-Disposition": f'attachment; filename="{run_id}.json"'},
    )


def _save_live_caption_run(
    *,
    session_id: str,
    model_name: str,
    final_segments: list[dict[str, Any]],
) -> str | None:
    if not final_segments:
        return None
    avg_ms = round(
        sum(int(s.get("latency_ms") or 0) for s in final_segments) / len(final_segments)
    )
    run_id = uuid4().hex
    with session_scope() as s:
        sid = ensure_session(s, session_id)
        s.add(
            AiRun(
                id=run_id,
                session_id=sid,
                module_type="live_caption",
                status="done",
                model_name=model_name,
                latency_ms=avg_ms,
                completed_at=datetime.now(UTC),
            )
        )
        s.flush()
        for idx, seg in enumerate(final_segments):
            s.add(
                TranscriptSegment(
                    run_id=run_id,
                    seq_index=idx,
                    speaker_label="마이크",
                    start_sec=float(seg.get("start_sec", idx * 2.0)),
                    end_sec=float(seg.get("end_sec", idx * 2.0 + 1.8)),
                    source_lang=str(seg.get("language", "ko")),
                    text=str(seg.get("text", "")),
                    confidence=float(seg.get("confidence", 0.9)),
                )
            )
        s.add(
            BenchmarkMetric(
                run_id=run_id,
                stage="live_caption",
                model_name=model_name,
                latency_ms=avg_ms,
                vram_peak_mb=_vram_used_mb(),
            )
        )
    return run_id


@app.websocket("/api/showcase/ws/live-caption")
async def showcase_ws_live_caption(websocket: WebSocket) -> None:
    """AI-02: 독립 AI Showcase 실시간 마이크 자막 + 즉시 번역 WebSocket.

    실제 GPU 운영 모드에서는 공유 AI 허브(`:8830/v1/ws/live-caption`)로 프록시해
    Showcase 프로세스(:8820)가 GPU 모델을 중복 적재하지 않도록 보장한다 (CAP-007).
    """
    if not _is_origin_allowed(
        websocket.headers.get("origin"), websocket.headers.get("host")
    ):
        await websocket.close(code=1008, reason="허용되지 않은 Origin")
        return

    sid = _verify_session_cookie(websocket.cookies.get(SESSION_COOKIE_NAME)) or uuid4().hex
    await websocket.accept()

    hub = _hub()
    final_segments: list[dict[str, Any]] = []
    active_engine = websocket.query_params.get("asr_engine") or "faster-whisper"
    started_mono = time.monotonic()

    # 1) 공유 AI 허브(:8830) WebSocket 프록시 (실모델 단일 GPU 소유권 보장)
    if not hub.prefer_inprocess:
        try:
            import websockets

            qs = urlencode(
                {
                    "source_lang": websocket.query_params.get("source_lang", "auto"),
                    "target_lang": websocket.query_params.get("target_lang", "none"),
                    "asr_engine": active_engine,
                    "translation_engine": websocket.query_params.get(
                        "translation_engine", ""
                    ),
                }
            )
            hub_ws_url = f"{hub.ws_url('/v1/ws/live-caption')}?{qs}"
            extra_headers = hub.ws_headers() or None
            async with websockets.connect(
                hub_ws_url,
                additional_headers=extra_headers,
                open_timeout=5.0,
                max_size=2 * 1024 * 1024,
            ) as upstream:

                async def _client_to_hub() -> None:
                    nonlocal active_engine
                    while True:
                        frame = await websocket.receive()
                        if frame.get("type") == "websocket.disconnect":
                            break
                        if frame.get("bytes") is not None:
                            await upstream.send(frame["bytes"])
                        elif frame.get("text") is not None:
                            try:
                                parsed = json.loads(frame["text"])
                                if isinstance(parsed, dict) and parsed.get("asr_engine"):
                                    active_engine = str(parsed["asr_engine"])
                            except json.JSONDecodeError:
                                pass
                            await upstream.send(frame["text"])

                async def _hub_to_client() -> None:
                    async for raw in upstream:
                        if isinstance(raw, bytes):
                            await websocket.send_bytes(raw)
                        else:
                            try:
                                parsed = json.loads(raw)
                                if (
                                    isinstance(parsed, dict)
                                    and parsed.get("type") == "caption.final"
                                    and str(parsed.get("text") or "").strip()
                                ):
                                    elapsed = round(time.monotonic() - started_mono, 2)
                                    final_segments.append(
                                        {
                                            "text": str(parsed.get("text")),
                                            "language": str(parsed.get("language") or "ko"),
                                            "latency_ms": int(parsed.get("latency_ms") or 0),
                                            "start_sec": max(0.0, elapsed - 2.0),
                                            "end_sec": elapsed,
                                        }
                                    )
                            except json.JSONDecodeError:
                                pass
                            await websocket.send_text(raw)

                tasks = [
                    asyncio.create_task(_client_to_hub()),
                    asyncio.create_task(_hub_to_client()),
                ]
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for p in pending:
                    p.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await p
                for d in done:
                    with contextlib.suppress(WebSocketDisconnect, Exception):
                        d.result()
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.warning("Showcase 실시간 자막 허브 프록시 오류: %s", exc)
            with contextlib.suppress(Exception):
                await websocket.send_json(
                    {
                        "type": "caption.error",
                        "message": (
                            "AI 허브(:8830) 실시간 자막 연결에 실패했습니다. "
                            "잠시 후 다시 시도해 주세요."
                        ),
                    }
                )
        finally:
            if final_segments:
                with contextlib.suppress(Exception):
                    await run_in_threadpool(
                        _save_live_caption_run,
                        session_id=sid,
                        model_name=active_engine,
                        final_segments=final_segments,
                    )
        return

    # 2) 테스트/가짜 모드(`TEAMFLOW_AI_FAKE=1` / pytest) 인프로세스 폴백
    session = StreamingAsrSession(session_id=f"sc-{uuid4().hex[:8]}")
    target_lang = websocket.query_params.get("target_lang", "none")
    translation_engine: str | None = websocket.query_params.get("translation_engine") or None
    src_param = websocket.query_params.get("source_lang", "auto")
    session.language = None if src_param == "auto" else src_param
    if websocket.query_params.get("asr_engine"):
        session.engine = str(websocket.query_params["asr_engine"])

    await websocket.send_json(
        {
            "type": "caption.config.ack",
            "source_lang": session.language or "auto",
            "target_lang": target_lang,
            "asr_engine": session.engine,
            "asr_model": session.model_name,
        }
    )

    async def _send_event(ev_dict: dict[str, Any], is_final: bool) -> None:
        translations: dict[str, str] = {}
        translation_ms = 0
        src = str(ev_dict.get("language") or "ko")
        text = str(ev_dict.get("text") or "").strip()
        if is_final and text:
            elapsed = round(time.monotonic() - started_mono, 2)
            final_segments.append(
                {
                    "text": text,
                    "language": src,
                    "latency_ms": int(ev_dict.get("latency_ms") or 0),
                    "start_sec": max(0.0, elapsed - 1.5),
                    "end_sec": elapsed,
                }
            )
            if target_lang and target_lang != "none" and target_lang != src:
                tr = await run_in_threadpool(
                    hub.translate,
                    text,
                    source_lang=src,
                    target_lang=target_lang,
                    engine=translation_engine,
                )
                translations[target_lang] = str(tr.get("translated_text") or "")
                translation_ms = int(tr.get("latency_ms") or 0)
        await websocket.send_json(
            {
                "type": "caption.final" if is_final else "caption.partial",
                **ev_dict,
                "translations": translations,
                "translation_latency_ms": translation_ms,
            }
        )

    try:
        while True:
            frame = await websocket.receive()
            if frame.get("type") == "websocket.disconnect":
                break
            if frame.get("text") is not None:
                try:
                    msg = json.loads(frame["text"])
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "caption.config":
                    if "source_lang" in msg:
                        s_lang = str(msg["source_lang"] or "auto")
                        session.language = None if s_lang == "auto" else s_lang
                    if "target_lang" in msg:
                        target_lang = str(msg["target_lang"] or "none")
                    if msg.get("asr_engine"):
                        session.engine = str(msg["asr_engine"])
                    if msg.get("asr_model"):
                        session.model_name = str(msg["asr_model"])
                    if "translation_engine" in msg:
                        translation_engine = msg["translation_engine"] or None
                    await websocket.send_json(
                        {
                            "type": "caption.config.ack",
                            "source_lang": session.language or "auto",
                            "target_lang": target_lang,
                            "asr_engine": session.engine,
                            "asr_model": session.model_name,
                        }
                    )
                elif msg.get("type") == "caption.flush":
                    ev = await run_in_threadpool(session.flush)
                    if ev is not None:
                        await _send_event(ev.to_dict(), is_final=True)
            elif frame.get("bytes") is not None:
                pcm_bytes: bytes = frame["bytes"]
                events = await run_in_threadpool(session.push_pcm16, pcm_bytes)
                for ev in events:
                    await _send_event(ev.to_dict(), is_final=(ev.status == "final"))
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.warning("Showcase 실시간 자막 오류: %s", exc)
        with contextlib.suppress(Exception):
            await websocket.send_json(
                {
                    "type": "caption.error",
                    "message": "실시간 자막 처리 중 오류가 발생했습니다.",
                }
            )
    finally:
        if final_segments:
            with contextlib.suppress(Exception):
                await run_in_threadpool(
                    _save_live_caption_run,
                    session_id=sid,
                    model_name=session.engine,
                    final_segments=final_segments,
                )


def _save_analysis_run(
    *,
    session_id: str,
    module_type: str,
    model_name: str,
    latency_ms: int,
    result: dict[str, Any],
    preview: str | None = None,
) -> str:
    run_id = uuid4().hex
    with session_scope() as s:
        sid = ensure_session(s, session_id)
        s.add(
            AiRun(
                id=run_id,
                session_id=sid,
                module_type=module_type,
                status="done",
                model_name=model_name,
                params_json={"preview": _clip_preview(preview, 80)} if preview else None,
                latency_ms=latency_ms,
                completed_at=datetime.now(UTC),
            )
        )
        s.flush()
        s.add(
            AnalysisArtifact(
                run_id=run_id,
                artifact_type=module_type,
                result_json=result,
            )
        )
        s.add(
            BenchmarkMetric(
                run_id=run_id,
                stage=module_type,
                model_name=model_name,
                latency_ms=latency_ms,
                vram_peak_mb=_vram_used_mb(),
            )
        )
    return run_id


# 프런트엔드 빌드 산출물(showcase/frontend/dist) 마운트
if FRONTEND_DIST_DIR.is_dir():

    @app.get("/", include_in_schema=False)
    async def _showcase_index() -> FileResponse:
        return FileResponse(FRONTEND_DIST_DIR / "index.html")

    app.mount("/", StaticFiles(directory=FRONTEND_DIST_DIR, html=True), name="showcase_spa")
