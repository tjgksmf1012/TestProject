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
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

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
)
from teamflow_ai.translator import (
    SUPPORTED_LANGUAGES,
    compare_translation_engines,
    translate_text,
)

logger = logging.getLogger("teamflow_ai.hub")

MAX_UPLOAD_BYTES = 120 * 1024 * 1024  # 120 MB


async def _idle_eviction_loop() -> None:
    while True:
        await asyncio.sleep(60)
        try:
            evicted = registry.evict_expired()
            if evicted:
                logger.info("유휴 GPU 모델 자동 언로드: %s", evicted)
        except Exception:
            logger.exception("유휴 모델 회수 루프 오류")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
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


class UnloadIn(BaseModel):
    slot: str | None = None


class TranslateIn(BaseModel):
    text: str = Field(min_length=1, max_length=8000)
    source_lang: str = "ko"
    target_lang: str = "en"
    engine: str | None = None
    glossary: dict[str, str] | None = None


class TranslateCompareIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    source_lang: str = "ko"
    target_lang: str = "en"
    engines: list[str] = Field(default_factory=lambda: ["qwen", "nllb"])
    glossary: dict[str, str] | None = None


class UtteranceIn(BaseModel):
    id: int | None = None
    speaker: str = "화자 1"
    text: str = Field(min_length=1, max_length=4000)
    start_sec: float = 0.0
    end_sec: float = 0.0


class ClassifyIn(BaseModel):
    utterances: list[UtteranceIn] = Field(min_length=1, max_length=300)
    mode: str = "hybrid"


class InefficiencyIn(BaseModel):
    utterances: list[UtteranceIn] = Field(min_length=1, max_length=300)
    use_semantic: bool = True


class MeetingAnalyzeIn(BaseModel):
    utterances: list[UtteranceIn] = Field(min_length=1, max_length=300)
    mode: str = "hybrid"


class SemanticQaIn(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    corpus: list[dict[str, Any]] = Field(default_factory=list, max_length=1000)
    top_k: int = Field(default=5, ge=1, le=20)
    min_score: float = Field(default=0.25, ge=0.0, le=1.0)
    use_llm: bool = True


class PreMeetingBriefIn(BaseModel):
    project_name: str = Field(min_length=1, max_length=120)
    unresolved_issues: list[dict[str, Any]] = Field(default_factory=list)
    next_agenda: list[dict[str, Any]] = Field(default_factory=list)
    overdue_tasks: list[dict[str, Any]] = Field(default_factory=list)
    upcoming_tasks: list[dict[str, Any]] = Field(default_factory=list)
    use_llm: bool = False


class ChatToTaskDraftIn(BaseModel):
    message_text: str = Field(min_length=1, max_length=4000)
    existing_tasks: list[dict[str, Any]] = Field(default_factory=list)
    member_names: list[str] = Field(default_factory=list)


class EmbedIn(BaseModel):
    texts: list[str] = Field(min_length=1, max_length=256)


@app.get("/health")
def health() -> dict[str, Any]:
    snap = registry.status()
    return {
        "status": "ok",
        "service": "teamflow-ai-hub",
        "gpu": snap["gpu"],
        "loaded_count": len(snap["loaded_models"]),
    }


@app.get("/v1/gpu/status")
def gpu_status() -> dict[str, Any]:
    return {
        **registry.status(),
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
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "오디오 파일이 120MB 제한을 초과했습니다")
    if not data:
        raise HTTPException(400, "빈 오디오 파일입니다")
    lang_arg = None if not language or language == "auto" else language
    try:
        return await run_in_threadpool(
            transcribe_audio_file,
            data,
            filename=file.filename or "upload.wav",
            engine=engine,
            model_name=model_name,
            language=lang_arg,
            diarize=diarize,
            num_speakers=num_speakers,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/v1/translate")
async def api_translate(payload: TranslateIn) -> dict[str, Any]:
    res = await run_in_threadpool(
        translate_text,
        payload.text,
        source_lang=payload.source_lang,
        target_lang=payload.target_lang,
        engine=payload.engine,
        glossary=payload.glossary,
    )
    return res.to_dict()


@app.post("/v1/translate/compare")
async def api_translate_compare(payload: TranslateCompareIn) -> dict[str, Any]:
    items = await run_in_threadpool(
        compare_translation_engines,
        payload.text,
        source_lang=payload.source_lang,
        target_lang=payload.target_lang,
        engines=payload.engines,
        glossary=payload.glossary,
    )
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
        [u.model_dump() for u in payload.utterances],
        mode=payload.mode,
    )


@app.post("/v1/analyze/inefficiency")
async def api_inefficiency(payload: InefficiencyIn) -> dict[str, Any]:
    return await run_in_threadpool(
        analyze_inefficiencies,
        [u.model_dump() for u in payload.utterances],
        use_semantic=payload.use_semantic,
    )


@app.post("/v1/analyze/meeting")
async def api_analyze_meeting(payload: MeetingAnalyzeIn) -> dict[str, Any]:
    return await run_in_threadpool(
        analyze_meeting,
        [u.model_dump() for u in payload.utterances],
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
    """실시간 마이크 PCM16 스트림 → 자막 + 온디맨드 다국어 번역 WebSocket.

    프로토콜:
      - Client → Server (Text JSON):
        `{"type":"config","session_id":"u1","source_lang":"auto","target_langs":["en"],"asr_engine":"faster-whisper","asr_model":"large-v3-turbo","translation_engine":"qwen","glossary":{}}`
        `{"type":"flush"}`
      - Client → Server (Binary): 16kHz Mono PCM16 오디오 청크 (권장 250ms = 8,000 bytes)
      - Server → Client (Text JSON):
        `{"type":"caption.partial"|"caption.final","segment_id":...,"text":...,"language":...,"translations":{"en":"..."},"latency_ms":...}`
    """
    await websocket.accept()
    session = StreamingAsrSession(session_id="live")
    target_langs: list[str] = []
    translation_engine: str | None = None
    glossary: dict[str, str] | None = None

    async def _emit(ev_dict: dict[str, Any], is_final: bool) -> None:
        translations: dict[str, str] = {}
        translation_ms = 0
        if is_final and target_langs and ev_dict.get("text"):
            src = str(ev_dict.get("language") or "ko")
            for tgt in target_langs:
                if tgt and tgt != "none" and tgt != src:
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
                    await websocket.send_json(
                        {"type": "error", "detail": "JSON 형식이 올바르지 않습니다"}
                    )
                    continue
                msg_type = msg.get("type")
                if msg_type == "config":
                    session.session_id = str(msg.get("session_id") or session.session_id)[:64]
                    src_lang = msg.get("source_lang")
                    session.language = None if not src_lang or src_lang == "auto" else str(src_lang)
                    if msg.get("asr_engine"):
                        session.engine = str(msg["asr_engine"])
                    if msg.get("asr_model"):
                        session.model_name = str(msg["asr_model"])
                    raw_targets = msg.get("target_langs") or []
                    target_langs = [
                        str(t).strip().lower()
                        for t in raw_targets
                        if isinstance(t, str) and t.strip().lower() in SUPPORTED_LANGUAGES
                    ]
                    if msg.get("translation_engine"):
                        translation_engine = str(msg["translation_engine"])
                    if isinstance(msg.get("glossary"), dict):
                        glossary = {str(k): str(v) for k, v in msg["glossary"].items()}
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
                    final_ev = await run_in_threadpool(session.flush)
                    if final_ev is not None:
                        await _emit(final_ev.to_dict(), is_final=True)
            elif frame.get("bytes") is not None:
                pcm_bytes: bytes = frame["bytes"]
                events = await run_in_threadpool(session.push_pcm16, pcm_bytes)
                for ev in events:
                    await _emit(ev.to_dict(), is_final=(ev.status == "final"))
    except WebSocketDisconnect:
        pass
