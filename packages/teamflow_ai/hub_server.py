"""공유 로컬 RTX 4090 GPU AI 추론 허브 (`127.0.0.1:8830`).

실사용 TeamFlow 백엔드(:8811)와 독립형 AI Showcase Studio(:8820)가
이 단일 허브를 통해 GPU 모델(실시간 자막·번역·임베딩·파일 전사/화자분리·LLM 분석)을
공유하므로 VRAM 중복 로드(OOM) 없이 100% 동일한 AI 엔진으로 동작한다.

실행:
    PYTHONPATH=packages;backend .venv/Scripts/python.exe -m uvicorn
        teamflow_ai.hub_server:app --host 127.0.0.1 --port 8830
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from fastapi import (
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from teamflow_ai.embeddings import EmbeddingEngine
from teamflow_ai.intelligence import (
    analyze_inefficiencies,
    analyze_meeting,
    answer_with_citations,
    build_pre_meeting_brief,
    classify_utterances,
    draft_task_from_chat,
)
from teamflow_ai.model_registry import registry
from teamflow_ai.streaming_asr import (
    DEFAULT_LIVE_ASR_MODEL,
    StreamingAsrSession,
    transcribe_audio_file,
    validate_asr_engine,
    validate_asr_model,
)
from teamflow_ai.translator import (
    ALLOWED_TRANSLATION_ENGINES,
    SUPPORTED_LANGUAGES,
    compare_translation_engines,
    translate_text,
)

logger = logging.getLogger("teamflow_ai.hub")

MAX_UPLOAD_BYTES = 120 * 1024 * 1024  # 120 MB
UPLOAD_CHUNK_BYTES = 1024 * 1024  # 1 MB 스트리밍 읽기
MAX_WS_BINARY_BYTES = 65_536  # 64 KB (16kHz PCM16 ~2초)
MAX_WS_TEXT_CHARS = 16_384
MAX_WS_BYTES_PER_SEC = 128_000  # 4x 실시간 상한
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _verify_hub_token(token_header: str | None) -> bool:
    expected = (os.environ.get("AI_HUB_TOKEN") or "").strip()
    if not expected:
        return True
    if not token_header:
        return False
    return secrets.compare_digest(token_header.strip(), expected)


def _is_allowed_ws_origin(websocket: WebSocket) -> bool:
    origin = (websocket.headers.get("origin") or "").strip()
    if not origin:
        # 서버→서버 내부 프록시 연결은 Origin 헤더가 없음
        return True
    try:
        parsed = urlparse(origin)
        return (
            parsed.scheme in {"http", "https"}
            and (parsed.hostname or "").lower() in _LOCAL_HOSTS
        )
    except Exception:
        return False


def _strip_non_blank(val: str) -> str:
    if "\x00" in val:
        raise ValueError("NUL 문자는 허용되지 않습니다")
    cleaned = val.strip()
    if not cleaned:
        raise ValueError("공백만 있는 입력은 허용되지 않습니다")
    return cleaned


_PREWARM_LOCK = threading.Lock()
_PREWARM_STATE: dict[str, Any] = {
    "state": "disabled",  # disabled | warming | ready | error
    "ready": [],
    "total": 3,
    "error": None,
}


def _snapshot_prewarm() -> dict[str, Any]:
    with _PREWARM_LOCK:
        return {
            "state": _PREWARM_STATE["state"],
            "ready": list(_PREWARM_STATE["ready"]),
            "total": int(_PREWARM_STATE["total"]),
            "error": _PREWARM_STATE["error"],
        }


def _run_exhibition_prewarm() -> None:
    """전시 모드(AI_HUB_PREWARM=1) 기동 시 핵심 3모델을 백그라운드 예열해 콜드 지연을 제거."""
    with _PREWARM_LOCK:
        _PREWARM_STATE.update({"state": "warming", "ready": [], "total": 3, "error": None})

    from teamflow_ai.streaming_asr import _acquire_whisper_model

    errors: list[str] = []

    # 1) 의미 임베딩 (bge-m3, ~1.2GB)
    try:
        eng = EmbeddingEngine()
        eng.embed(["전시 예열"])
        with _PREWARM_LOCK:
            _PREWARM_STATE["ready"].append("bge-m3")
    except Exception as exc:
        logger.warning("전시 예열(bge-m3) 실패: %s", exc)
        errors.append("bge-m3")

    # 2) 실시간/파일 음성인식 (faster-whisper large-v3-turbo, ~2.9GB)
    try:
        with _acquire_whisper_model(DEFAULT_LIVE_ASR_MODEL):
            pass
        with _PREWARM_LOCK:
            _PREWARM_STATE["ready"].append(f"faster-whisper/{DEFAULT_LIVE_ASR_MODEL}")
    except Exception as exc:
        logger.warning("전시 예열(faster-whisper) 실패: %s", exc)
        errors.append("faster-whisper")

    # 3) 한국어 회의 분석·번역 LLM (Qwen2.5-3B-Instruct, ~6.2GB)
    try:
        translate_text(
            "예열 테스트",
            source_lang="ko",
            target_lang="en",
            engine="qwen",
        )
        with _PREWARM_LOCK:
            _PREWARM_STATE["ready"].append("Qwen/Qwen2.5-3B-Instruct")
    except Exception as exc:
        logger.warning("전시 예열(Qwen2.5-3B) 실패: %s", exc)
        errors.append("qwen")

    with _PREWARM_LOCK:
        if errors:
            _PREWARM_STATE["state"] = "error"
            _PREWARM_STATE["error"] = "일부 모델 예열에 실패해 첫 실행 시 자동 로드됩니다."
        else:
            _PREWARM_STATE["state"] = "ready"
            _PREWARM_STATE["error"] = None
            logger.info("전시 모드 RTX 4090 핵심 3모델 예열 완료")


def _maybe_start_prewarm() -> None:
    flag = (os.environ.get("AI_HUB_PREWARM") or "").strip().lower()
    fake = (os.environ.get("TEAMFLOW_AI_FAKE") or "").strip().lower()
    if flag not in {"1", "true", "yes"} or fake in {"1", "true", "yes"}:
        return
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    if not (os.environ.get("AI_HUB_EXHIBITION_TTL_SEC") or "").strip():
        os.environ["AI_HUB_EXHIBITION_TTL_SEC"] = "43200"
    t = threading.Thread(target=_run_exhibition_prewarm, name="ai-hub-prewarm", daemon=True)
    t.start()


async def _idle_eviction_loop() -> None:
    while True:
        await asyncio.sleep(60)
        try:
            evicted = await run_in_threadpool(registry.evict_expired)
            if evicted:
                logger.info("유휴 GPU 모델 자동 언로드: %s", evicted)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("유휴 모델 회수 루프 오류")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _maybe_start_prewarm()
    task = asyncio.create_task(_idle_eviction_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(
    title="TeamFlow Local GPU AI Hub",
    version="2.0.0",
    lifespan=_lifespan,
)

app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)


@app.middleware("http")
async def _security_and_auth_middleware(request: Request, call_next):
    if request.url.path.startswith("/v1/") and not _verify_hub_token(
        request.headers.get("x-ai-hub-token")
    ):
        return JSONResponse(
            status_code=401,
            content={"detail": "AI 허브 인증 토큰(X-AI-Hub-Token)이 필요합니다"},
        )
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Cache-Control", "no-store")
    resp.headers.setdefault("Content-Security-Policy", "default-src 'none'")
    return resp


class UnloadIn(BaseModel):
    slot: str | None = Field(default=None, max_length=64)


class TranslateIn(BaseModel):
    text: str = Field(min_length=1, max_length=8000)
    source_lang: str = Field(default="ko", max_length=16)
    target_lang: str = Field(default="en", max_length=16)
    engine: str | None = Field(default=None, max_length=32)
    glossary: dict[str, str] | None = None

    @field_validator("text")
    @classmethod
    def _clean_text(cls, v: str) -> str:
        return _strip_non_blank(v)

    @field_validator("source_lang", "target_lang")
    @classmethod
    def _check_lang(cls, v: str) -> str:
        c = v.strip().lower()
        if c not in SUPPORTED_LANGUAGES:
            raise ValueError(f"지원하지 않는 언어 코드입니다: {v}")
        return c

    @field_validator("engine")
    @classmethod
    def _check_engine(cls, v: str | None) -> str | None:
        if v is None:
            return None
        c = v.strip().lower()
        if c not in ALLOWED_TRANSLATION_ENGINES:
            raise ValueError(f"지원하지 않는 번역 엔진입니다: {v}")
        return c


class TranslateCompareIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    source_lang: str = Field(default="ko", max_length=16)
    target_lang: str = Field(default="en", max_length=16)
    engines: list[str] = Field(default_factory=lambda: ["qwen", "nllb"], min_length=1, max_length=4)
    glossary: dict[str, str] | None = None

    @field_validator("text")
    @classmethod
    def _clean_text(cls, v: str) -> str:
        return _strip_non_blank(v)

    @field_validator("source_lang", "target_lang")
    @classmethod
    def _check_lang(cls, v: str) -> str:
        c = v.strip().lower()
        if c not in SUPPORTED_LANGUAGES:
            raise ValueError(f"지원하지 않는 언어 코드입니다: {v}")
        return c

    @field_validator("engines")
    @classmethod
    def _check_engines(cls, items: list[str]) -> list[str]:
        out: list[str] = []
        for eng in items:
            c = eng.strip().lower()
            if c not in ALLOWED_TRANSLATION_ENGINES:
                raise ValueError(f"지원하지 않는 번역 엔진입니다: {eng}")
            out.append(c)
        return out


class UtteranceIn(BaseModel):
    id: int | None = None
    speaker: str = Field(default="화자 1", max_length=80)
    text: str = Field(min_length=1, max_length=4000)
    start_sec: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    end_sec: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)

    @field_validator("text")
    @classmethod
    def _clean_text(cls, v: str) -> str:
        return _strip_non_blank(v)


class ClassifyIn(BaseModel):
    utterances: list[UtteranceIn] = Field(min_length=1, max_length=2000)
    mode: Literal["hybrid", "llm", "rules", "neural", "fake"] = "hybrid"


class InefficiencyIn(BaseModel):
    utterances: list[UtteranceIn] = Field(min_length=1, max_length=2000)
    use_semantic: bool = True


class MeetingAnalyzeIn(BaseModel):
    utterances: list[UtteranceIn] = Field(min_length=1, max_length=2000)
    mode: Literal["hybrid", "llm", "rules", "fake"] = "hybrid"


class SemanticQaIn(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    corpus: list[dict[str, Any]] = Field(default_factory=list, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=20)
    min_score: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    use_llm: bool = True

    @field_validator("question")
    @classmethod
    def _clean_q(cls, v: str) -> str:
        return _strip_non_blank(v)


class PreMeetingBriefIn(BaseModel):
    project_name: str = Field(min_length=1, max_length=120)
    unresolved_issues: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    next_agenda: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    overdue_tasks: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    upcoming_tasks: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    use_llm: bool = False

    @field_validator("project_name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        return _strip_non_blank(v)


class ChatToTaskDraftIn(BaseModel):
    message_text: str = Field(min_length=1, max_length=4000)
    existing_tasks: list[dict[str, Any]] = Field(default_factory=list, max_length=300)
    member_names: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("message_text")
    @classmethod
    def _clean_msg(cls, v: str) -> str:
        return _strip_non_blank(v)


class EmbedIn(BaseModel):
    texts: list[str] = Field(min_length=1, max_length=256)

    @field_validator("texts")
    @classmethod
    def _check_texts(cls, items: list[str]) -> list[str]:
        out: list[str] = []
        for t in items:
            if not isinstance(t, str) or len(t) > 8000:
                raise ValueError("각 문장은 8000자 이하여야 합니다")
            out.append(t)
        return out


@app.get("/health")
def health() -> dict[str, Any]:
    snap = registry.status()
    return {
        "status": "ok",
        "service": "teamflow-ai-hub",
        "gpu": snap["gpu"],
        "loaded_count": len(snap["loaded_models"]),
        "prewarm": _snapshot_prewarm(),
    }


@app.get("/v1/gpu/status")
def gpu_status() -> dict[str, Any]:
    return {
        **registry.status(),
        "prewarm": _snapshot_prewarm(),
        "supported_languages": SUPPORTED_LANGUAGES,
        "default_live_asr_model": DEFAULT_LIVE_ASR_MODEL,
    }


@app.post("/v1/gpu/unload")
def gpu_unload(payload: UnloadIn) -> dict[str, Any]:
    unloaded = registry.unload(payload.slot)
    return {"unloaded": unloaded, **registry.status()}


@app.post("/v1/stt/file")
async def stt_file(
    file: Annotated[UploadFile, File(...)],
    engine: Annotated[str, Form()] = "faster-whisper",
    model_name: Annotated[str, Form()] = DEFAULT_LIVE_ASR_MODEL,
    language: Annotated[str, Form()] = "auto",
    diarize: Annotated[bool, Form()] = True,
    num_speakers: Annotated[int | None, Form()] = None,
) -> dict[str, Any]:
    try:
        validated_engine = validate_asr_engine(engine)
        validated_model = (
            validate_asr_model(model_name) if validated_engine == "faster-whisper" else model_name
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if num_speakers is not None and not (1 <= num_speakers <= 20):
        raise HTTPException(422, "num_speakers 는 1~20 사이여야 합니다")

    buf = bytearray()
    while True:
        chunk = await file.read(UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "오디오 파일이 120MB 제한을 초과했습니다")
    if not buf:
        raise HTTPException(400, "빈 오디오 파일입니다")

    lang_arg = None if not language or language == "auto" else language.strip().lower()
    if lang_arg and lang_arg not in SUPPORTED_LANGUAGES:
        raise HTTPException(400, f"지원하지 않는 언어 코드입니다: {language}")
    try:
        return await run_in_threadpool(
            transcribe_audio_file,
            bytes(buf),
            filename=file.filename or "upload.wav",
            engine=validated_engine,
            model_name=validated_model,
            language=lang_arg,
            diarize=diarize,
            num_speakers=num_speakers,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/v1/translate")
async def api_translate(payload: TranslateIn) -> dict[str, Any]:
    try:
        res = await run_in_threadpool(
            translate_text,
            payload.text,
            source_lang=payload.source_lang,
            target_lang=payload.target_lang,
            engine=payload.engine,
            glossary=payload.glossary,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return res.to_dict()


@app.post("/v1/translate/compare")
async def api_translate_compare(payload: TranslateCompareIn) -> dict[str, Any]:
    try:
        items = await run_in_threadpool(
            compare_translation_engines,
            payload.text,
            source_lang=payload.source_lang,
            target_lang=payload.target_lang,
            engines=payload.engines,
            glossary=payload.glossary,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"results": items}


@app.post("/v1/embeddings")
async def api_embeddings(payload: EmbedIn) -> dict[str, Any]:
    eng = EmbeddingEngine()
    vecs = await run_in_threadpool(eng.embed, payload.texts)
    return {
        "engine": eng.effective_engine,
        "dimension": int(vecs.shape[1]) if vecs.ndim == 2 else 0,
        "vectors": vecs.tolist(),
    }


@app.post("/v1/analyze/utterances")
async def api_classify_utterances(payload: ClassifyIn) -> dict[str, Any]:
    return await run_in_threadpool(
        classify_utterances,
        [u.model_dump(exclude_none=True) for u in payload.utterances],
        mode=payload.mode,
    )


@app.post("/v1/analyze/inefficiency")
async def api_inefficiency(payload: InefficiencyIn) -> dict[str, Any]:
    return await run_in_threadpool(
        analyze_inefficiencies,
        [u.model_dump(exclude_none=True) for u in payload.utterances],
        use_semantic=payload.use_semantic,
    )


@app.post("/v1/analyze/meeting")
async def api_analyze_meeting(payload: MeetingAnalyzeIn) -> dict[str, Any]:
    return await run_in_threadpool(
        analyze_meeting,
        [u.model_dump(exclude_none=True) for u in payload.utterances],
        mode=payload.mode,
    )


@app.post("/v1/search/qa")
async def api_semantic_qa(payload: SemanticQaIn) -> dict[str, Any]:
    return await run_in_threadpool(
        answer_with_citations,
        payload.question,
        payload.corpus,
        top_k=payload.top_k,
        min_score=payload.min_score,
        use_llm=payload.use_llm,
    )


@app.post("/v1/brief/pre-meeting")
async def api_pre_meeting_brief(payload: PreMeetingBriefIn) -> dict[str, Any]:
    return await run_in_threadpool(
        build_pre_meeting_brief,
        project_name=payload.project_name,
        unresolved_issues=payload.unresolved_issues,
        next_agenda=payload.next_agenda,
        overdue_tasks=payload.overdue_tasks,
        upcoming_tasks=payload.upcoming_tasks,
        use_llm=payload.use_llm,
    )


@app.post("/v1/draft/chat-to-task")
async def api_chat_to_task(payload: ChatToTaskDraftIn) -> dict[str, Any]:
    return await run_in_threadpool(
        draft_task_from_chat,
        payload.message_text,
        existing_tasks=payload.existing_tasks,
        member_names=payload.member_names,
    )


@app.websocket("/v1/ws/live-caption")
async def ws_live_caption(websocket: WebSocket) -> None:
    """실시간 마이크 PCM16 스트림 → 자막 + 온디맨드 다국어 번역 WebSocket."""
    if not _is_allowed_ws_origin(websocket):
        await websocket.close(code=1008, reason="허용되지 않은 Origin 입니다")
        return
    if not _verify_hub_token(websocket.headers.get("x-ai-hub-token")):
        await websocket.close(code=1008, reason="AI 허브 인증 토큰이 필요합니다")
        return

    await websocket.accept()
    session = StreamingAsrSession(session_id="live")
    target_langs: list[str] = []
    translation_engine: str | None = None
    glossary: dict[str, str] | None = None
    rate_window_start = time.monotonic()
    rate_bytes = 0

    async def _emit(ev_dict: dict[str, Any], is_final: bool) -> None:
        translations: dict[str, str] = {}
        translation_ms = 0
        if is_final and target_langs and ev_dict.get("text"):
            src = str(ev_dict.get("language") or "ko")
            if src not in SUPPORTED_LANGUAGES:
                src = "ko"
            for tgt in target_langs:
                if tgt and tgt != "none" and tgt != src:
                    try:
                        tr = await run_in_threadpool(
                            translate_text,
                            ev_dict["text"],
                            source_lang=src,
                            target_lang=tgt,
                            engine=translation_engine,
                            glossary=glossary,
                        )
                        translations[tgt] = tr.translated_text
                        translation_ms += tr.latency_ms
                    except Exception as exc:
                        logger.warning("실시간 자막 번역 실패(%s->%s): %s", src, tgt, exc)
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
                raw_text = frame["text"]
                if len(raw_text) > MAX_WS_TEXT_CHARS:
                    await websocket.send_json(
                        {"type": "error", "detail": "제어 메시지가 너무 큽니다"}
                    )
                    continue
                try:
                    msg = json.loads(raw_text)
                except json.JSONDecodeError:
                    await websocket.send_json(
                        {"type": "error", "detail": "JSON 형식이 올바르지 않습니다"}
                    )
                    continue
                if not isinstance(msg, dict):
                    await websocket.send_json(
                        {"type": "error", "detail": "JSON 객체 형식이어야 합니다"}
                    )
                    continue
                msg_type = msg.get("type")
                if msg_type == "config":
                    session.session_id = str(msg.get("session_id") or session.session_id)[:64]
                    src_lang = msg.get("source_lang")
                    if not src_lang or str(src_lang).strip().lower() == "auto":
                        session.language = None
                    else:
                        cleaned_src = str(src_lang).strip().lower()
                        if cleaned_src in SUPPORTED_LANGUAGES:
                            session.language = cleaned_src
                    if msg.get("asr_engine"):
                        try:
                            session.engine = validate_asr_engine(str(msg["asr_engine"]))
                        except ValueError as exc:
                            await websocket.send_json({"type": "error", "detail": str(exc)})
                            continue
                    if msg.get("asr_model"):
                        try:
                            session.model_name = validate_asr_model(str(msg["asr_model"]))
                        except ValueError as exc:
                            await websocket.send_json({"type": "error", "detail": str(exc)})
                            continue
                    raw_targets = msg.get("target_langs") or []
                    if isinstance(raw_targets, list):
                        target_langs = [
                            str(t).strip().lower()
                            for t in raw_targets[:8]
                            if isinstance(t, str) and t.strip().lower() in SUPPORTED_LANGUAGES
                        ]
                    if msg.get("translation_engine"):
                        cand_tr = str(msg["translation_engine"]).strip().lower()
                        if cand_tr in ALLOWED_TRANSLATION_ENGINES:
                            translation_engine = cand_tr
                    if isinstance(msg.get("glossary"), dict):
                        glossary = {
                            str(k)[:80]: str(v)[:80]
                            for k, v in list(msg["glossary"].items())[:20]
                        }
                    await websocket.send_json(
                        {
                            "type": "config.ack",
                            "source_lang": session.language or "auto",
                            "target_langs": target_langs,
                            "asr_engine": session.engine,
                            "asr_model": session.model_name,
                        }
                    )
                elif msg_type == "flush":
                    try:
                        final_ev = await run_in_threadpool(session.flush)
                        if final_ev is not None:
                            await _emit(final_ev.to_dict(), is_final=True)
                    except Exception as exc:
                        logger.exception("실시간 자막 flush 오류")
                        await websocket.send_json(
                            {"type": "caption.error", "detail": f"자막 확정 중 오류: {exc}"}
                        )
            elif frame.get("bytes") is not None:
                pcm_bytes: bytes = frame["bytes"]
                if len(pcm_bytes) > MAX_WS_BINARY_BYTES:
                    await websocket.send_json(
                        {"type": "error", "detail": "오디오 프레임이 64KB 상한을 초과했습니다"}
                    )
                    continue
                now_mono = time.monotonic()
                if now_mono - rate_window_start >= 1.0:
                    rate_window_start = now_mono
                    rate_bytes = 0
                rate_bytes += len(pcm_bytes)
                if rate_bytes > MAX_WS_BYTES_PER_SEC:
                    continue
                try:
                    events = await run_in_threadpool(session.push_pcm16, pcm_bytes)
                    for ev in events:
                        await _emit(ev.to_dict(), is_final=(ev.status == "final"))
                except Exception as exc:
                    logger.exception("실시간 자막 전사 오류")
                    await websocket.send_json(
                        {"type": "caption.error", "detail": f"실시간 음성인식 오류: {exc}"}
                    )
    except WebSocketDisconnect:
        pass
