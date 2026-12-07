"""TeamFlow AI Showcase Studio 백엔드 서버 (`127.0.0.1:8820`).

실사용 TeamFlow(:8811)와 DB·세션·오디오가 100% 물리 분리되며,
추론은 공유 RTX 4090 GPU 허브(`127.0.0.1:8830`, 또는 인프로세스 폴백)를 통해
TeamFlow 의 실제 AI 엔진을 그대로 체험·측정할 수 있게 한다.

실행:
    PYTHONPATH=.;packages;backend .venv/Scripts/python.exe -m uvicorn
        showcase.backend.app:app --host 127.0.0.1 --port 8820
"""

from __future__ import annotations

import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

from fastapi import (
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select

from showcase.backend.db import (
    ensure_session,
    get_engine,
    get_upload_dir,
    purge_expired_uploads,
    session_scope,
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

from teamflow_ai.client import LocalAiHubClient  # noqa: E402
from teamflow_ai.streaming_asr import DEFAULT_LIVE_ASR_MODEL, StreamingAsrSession  # noqa: E402
from teamflow_ai.telemetry import read_gpu_snapshot  # noqa: E402
from teamflow_ai.translator import SUPPORTED_LANGUAGES  # noqa: E402

logger = logging.getLogger("showcase.api")

MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MB
SAMPLES_DIR = Path(__file__).resolve().parent / "samples"
FRONTEND_DIST_DIR = Path(__file__).resolve().parents[1] / "frontend" / "dist"


def _hub() -> LocalAiHubClient:
    return LocalAiHubClient(
        base_url=os.environ.get("AI_HUB_URL", "http://127.0.0.1:8830"),
        timeout=180.0,
    )


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    get_engine()
    removed = purge_expired_uploads(max_age_hours=24)
    if removed:
        logger.info("만료 시연 임시 오디오 %d건 정리 완료", removed)
    yield


app = FastAPI(
    title="TeamFlow AI Showcase Studio",
    version="2.0.0",
    lifespan=_lifespan,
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


class UnloadIn(BaseModel):
    slot: str | None = None


class TranslateIn(BaseModel):
    session_id: str = "default"
    text: str = Field(min_length=1, max_length=8000)
    source_lang: str = "ko"
    target_lang: str = "en"
    engine: str | None = None
    glossary: dict[str, str] | None = None


class TranslateCompareIn(BaseModel):
    session_id: str = "default"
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


class MeetingAnalyzeIn(BaseModel):
    session_id: str = "default"
    utterances: list[UtteranceIn] = Field(min_length=1, max_length=300)
    mode: str = "hybrid"


class UtteranceTypeIn(BaseModel):
    session_id: str = "default"
    utterances: list[UtteranceIn] = Field(min_length=1, max_length=300)
    mode: str = "hybrid"


class InefficiencyIn(BaseModel):
    session_id: str = "default"
    utterances: list[UtteranceIn] = Field(min_length=1, max_length=300)
    use_semantic: bool = True


class SemanticQaIn(BaseModel):
    session_id: str = "default"
    question: str = Field(min_length=1, max_length=1000)
    corpus: list[dict[str, Any]] = Field(default_factory=list, max_length=500)
    top_k: int = Field(default=5, ge=1, le=10)
    use_llm: bool = True


class PreMeetingBriefIn(BaseModel):
    session_id: str = "default"
    project_name: str = Field(min_length=1, max_length=120)
    unresolved_issues: list[dict[str, Any]] = Field(default_factory=list)
    next_agenda: list[dict[str, Any]] = Field(default_factory=list)
    overdue_tasks: list[dict[str, Any]] = Field(default_factory=list)
    upcoming_tasks: list[dict[str, Any]] = Field(default_factory=list)
    use_llm: bool = False


class ChatToTaskDraftIn(BaseModel):
    session_id: str = "default"
    message_text: str = Field(min_length=1, max_length=4000)
    existing_tasks: list[dict[str, Any]] = Field(default_factory=list)
    member_names: list[str] = Field(default_factory=list)


@app.get("/api/showcase/health")
def showcase_health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "teamflow-ai-showcase",
        "gpu": _hub().gpu_status().get("gpu"),
    }


@app.get("/api/showcase/gpu/status")
def showcase_gpu_status() -> dict[str, Any]:
    return _hub().gpu_status()


@app.post("/api/showcase/gpu/unload")
def showcase_gpu_unload(payload: UnloadIn) -> dict[str, Any]:
    return _hub().gpu_unload(payload.slot)


@app.get("/api/showcase/presets")
def showcase_presets() -> dict[str, Any]:
    sample_audio_files = (
        sorted(p.name for p in SAMPLES_DIR.glob("*.wav"))
        if SAMPLES_DIR.is_dir()
        else []
    )
    return {
        "presets": SHOWCASE_PRESETS,
        "sample_audio_files": sample_audio_files,
        "supported_languages": SUPPORTED_LANGUAGES,
        "default_live_asr_model": DEFAULT_LIVE_ASR_MODEL,
    }


@app.post("/api/showcase/stt/file")
async def showcase_stt_file(
    file: Annotated[UploadFile | None, File()] = None,
    preset_audio: Annotated[str | None, Form()] = None,
    session_id: Annotated[str, Form()] = "default",
    engine: Annotated[str, Form()] = "faster-whisper",
    model_name: Annotated[str, Form()] = DEFAULT_LIVE_ASR_MODEL,
    language: Annotated[str, Form()] = "auto",
    diarize: Annotated[bool, Form()] = True,
    num_speakers: Annotated[int | None, Form()] = None,
) -> dict[str, Any]:
    """AI-01: 오디오 파일(또는 내장 샘플) 전사 + 화자분리 실행 및 결과 DB 저장."""
    filename = "sample.wav"
    data: bytes = b""
    saved_path: str | None = None

    if file is not None:
        filename = Path(file.filename or "upload.wav").name
        data = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "오디오 파일 크기가 100MB 상한을 초과했습니다")
        if not data:
            raise HTTPException(400, "빈 오디오 파일입니다")
        upload_target = get_upload_dir() / f"{uuid4().hex}_{filename}"
        upload_target.write_bytes(data)
        saved_path = str(upload_target)
    elif preset_audio:
        safe_name = Path(preset_audio).name
        target = SAMPLES_DIR / safe_name
        if not target.is_file():
            raise HTTPException(404, f"샘플 오디오를 찾을 수 없습니다: {safe_name}")
        filename = safe_name
        data = target.read_bytes()
    else:
        raise HTTPException(400, "오디오 파일 또는 샘플 오디오를 선택해 주세요")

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
        raise HTTPException(400, str(exc)) from exc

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
                    speaker_label=str(seg.get("speaker", "화자 1")),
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

    return {"run_id": run_id, "filename": filename, **result}


@app.post("/api/showcase/translate")
async def showcase_translate(payload: TranslateIn) -> dict[str, Any]:
    """AI-03: 실시간·단문 AI 번역 + 용어집 적용."""
    res = await run_in_threadpool(
        _hub().translate,
        payload.text,
        source_lang=payload.source_lang,
        target_lang=payload.target_lang,
        engine=payload.engine,
        glossary=payload.glossary,
    )
    run_id = uuid4().hex
    with session_scope() as s:
        sid = ensure_session(s, payload.session_id)
        s.add(
            AiRun(
                id=run_id,
                session_id=sid,
                module_type="translate",
                status="done",
                model_name=str(res.get("effective_engine") or ""),
                params_json={
                    "source_lang": payload.source_lang,
                    "target_lang": payload.target_lang,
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
                source_lang=payload.source_lang,
                target_lang=payload.target_lang,
                source_text=payload.text,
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
    return {"run_id": run_id, **res}


@app.post("/api/showcase/translate/compare")
async def showcase_translate_compare(payload: TranslateCompareIn) -> dict[str, Any]:
    """AI-03: 복수 번역 엔진 지연시간·품질 나란히 비교."""
    res = await run_in_threadpool(
        _hub().translate_compare,
        payload.text,
        source_lang=payload.source_lang,
        target_lang=payload.target_lang,
        engines=payload.engines,
        glossary=payload.glossary,
    )
    return res


@app.post("/api/showcase/analyze/meeting")
async def showcase_analyze_meeting(payload: MeetingAnalyzeIn) -> dict[str, Any]:
    """AI-04: 회의 종합 분석 (요약·결정·업무 후보·미해결·하이라이트)."""
    res = await run_in_threadpool(
        _hub().analyze_meeting,
        [u.model_dump() for u in payload.utterances],
        mode=payload.mode,
    )
    run_id = _save_analysis_run(
        session_id=payload.session_id,
        module_type="meeting_analysis",
        model_name=str(res.get("engine") or ""),
        latency_ms=int(res.get("latency_ms") or 0),
        result=res,
    )
    return {"run_id": run_id, **res}


@app.post("/api/showcase/analyze/utterance-types")
async def showcase_utterance_types(payload: UtteranceTypeIn) -> dict[str, Any]:
    """AI-05: 한국어 13종 발화유형 분류기."""
    res = await run_in_threadpool(
        _hub().classify_utterances,
        [u.model_dump() for u in payload.utterances],
        mode=payload.mode,
    )
    run_id = _save_analysis_run(
        session_id=payload.session_id,
        module_type="utterance_types",
        model_name=str(res.get("engine") or ""),
        latency_ms=int(res.get("latency_ms") or 0),
        result=res,
    )
    return {"run_id": run_id, **res}


@app.post("/api/showcase/analyze/inefficiency")
async def showcase_inefficiency(payload: InefficiencyIn) -> dict[str, Any]:
    """AI-06: 회의 비효율 5대 시그널 탐지 (규칙 vs bge-m3 시맨틱 비교)."""
    res = await run_in_threadpool(
        _hub().analyze_inefficiencies,
        [u.model_dump() for u in payload.utterances],
        use_semantic=payload.use_semantic,
    )
    run_id = _save_analysis_run(
        session_id=payload.session_id,
        module_type="inefficiency",
        model_name=str(res.get("engine") or ""),
        latency_ms=int(res.get("latency_ms") or 0),
        result=res,
    )
    return {"run_id": run_id, **res}


@app.post("/api/showcase/search/ask")
async def showcase_semantic_qa(payload: SemanticQaIn) -> dict[str, Any]:
    """AI-07: 크로스-미팅 시맨틱 검색 & 근거 강제 Q&A."""
    res = await run_in_threadpool(
        _hub().semantic_qa,
        payload.question,
        payload.corpus,
        top_k=payload.top_k,
        min_score=0.2,
        use_llm=payload.use_llm,
    )
    run_id = _save_analysis_run(
        session_id=payload.session_id,
        module_type="semantic_qa",
        model_name=str(res.get("embedding_engine") or ""),
        latency_ms=int(res.get("latency_ms") or 0),
        result=res,
    )
    return {"run_id": run_id, **res}


@app.post("/api/showcase/brief/pre-meeting")
async def showcase_pre_meeting_brief(payload: PreMeetingBriefIn) -> dict[str, Any]:
    """AI-08: 회의 전 30초 브리핑."""
    res = await run_in_threadpool(
        _hub().pre_meeting_brief,
        project_name=payload.project_name,
        unresolved_issues=payload.unresolved_issues,
        next_agenda=payload.next_agenda,
        overdue_tasks=payload.overdue_tasks,
        upcoming_tasks=payload.upcoming_tasks,
        use_llm=payload.use_llm,
    )
    return res


@app.post("/api/showcase/draft/chat-to-task")
async def showcase_chat_to_task(payload: ChatToTaskDraftIn) -> dict[str, Any]:
    """AI-08: 채팅→업무 초안 자동 채우기 + 시맨틱 중복 경고."""
    res = await run_in_threadpool(
        _hub().draft_task_from_chat,
        payload.message_text,
        existing_tasks=payload.existing_tasks,
        member_names=payload.member_names,
    )
    return res


@app.get("/api/showcase/runs")
def showcase_list_runs(
    session_id: str | None = None,
    limit: int = Query(default=25, ge=1, le=100),
) -> dict[str, Any]:
    """최근 AI 실행 이력 및 벤치마크 지연시간 조회."""
    with session_scope() as s:
        stmt = select(AiRun).order_by(AiRun.created_at.desc()).limit(limit)
        if session_id:
            stmt = stmt.where(AiRun.session_id == session_id)
        rows = s.scalars(stmt).all()
        return {
            "runs": [
                {
                    "id": r.id,
                    "session_id": r.session_id,
                    "module_type": r.module_type,
                    "status": r.status,
                    "model_name": r.model_name,
                    "audio_duration_sec": r.audio_duration_sec,
                    "latency_ms": r.latency_ms,
                    "rtf": r.rtf,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in rows
            ]
        }


@app.get("/api/showcase/runs/{run_id}/export")
def showcase_export_run(
    run_id: str,
    fmt: str = Query(default="json", pattern="^(srt|md|json)$"),
):
    """저장된 AI 실행 결과를 SRT / Markdown / JSON 으로 내보낸다."""
    with session_scope() as s:
        run = s.get(AiRun, run_id)
        if run is None:
            raise HTTPException(404, "실행 기록을 찾을 수 없습니다")
        segs = s.scalars(
            select(TranscriptSegment)
            .where(TranscriptSegment.run_id == run_id)
            .order_by(TranscriptSegment.seq_index.asc())
        ).all()
        artifacts = s.scalars(
            select(AnalysisArtifact).where(AnalysisArtifact.run_id == run_id)
        ).all()

        if fmt == "srt":
            blocks = [
                f"{idx + 1}\n{_format_srt_ts(seg.start_sec)} --> "
                f"{_format_srt_ts(max(seg.start_sec + 0.5, seg.end_sec))}\n"
                f"[{seg.speaker_label}] {seg.text}"
                for idx, seg in enumerate(segs)
            ]
            return PlainTextResponse(
                "\n\n".join(blocks),
                media_type="text/plain; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{run_id}.srt"'},
            )
        if fmt == "md":
            lines = [
                f"# TeamFlow AI Showcase 결과 ({run.module_type})",
                f"- 모델: `{run.model_name}` · 지연: `{run.latency_ms}ms`",
                "",
            ]
            if segs:
                lines.append("## 전사 내용")
                for seg in segs:
                    lines.append(
                        f"- **[{seg.start_sec:.1f}s] {seg.speaker_label}**: {seg.text}"
                    )
            for art in artifacts:
                lines.append(f"\n## 분석 결과 ({art.artifact_type})")
                lines.append("```json")
                lines.append(json.dumps(art.result_json, ensure_ascii=False, indent=2))
                lines.append("```")
            return PlainTextResponse(
                "\n".join(lines),
                media_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{run_id}.md"'},
            )
        return {
            "run": {
                "id": run.id,
                "module_type": run.module_type,
                "model_name": run.model_name,
                "latency_ms": run.latency_ms,
                "rtf": run.rtf,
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
            "artifacts": [art.result_json for art in artifacts],
        }


@app.websocket("/api/showcase/ws/live-caption")
async def showcase_ws_live_caption(websocket: WebSocket) -> None:
    """AI-02: 독립 AI Showcase 실시간 마이크 자막 + 즉시 번역 WebSocket."""
    await websocket.accept()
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
        if is_final and text and target_lang and target_lang != "none" and target_lang != src:
            tr = await run_in_threadpool(
                _hub().translate,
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


def _save_analysis_run(
    *,
    session_id: str,
    module_type: str,
    model_name: str,
    latency_ms: int,
    result: dict[str, Any],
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
