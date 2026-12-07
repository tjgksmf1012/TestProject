"""독립형 TeamFlow AI Showcase Studio 백엔드 통합 회귀 테스트."""

from __future__ import annotations

import io
import wave
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from showcase.backend.app import app as showcase_app
from showcase.backend.db import configure_db
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from teamflow_ai.streaming_asr import TARGET_SAMPLE_RATE


@pytest.fixture(autouse=True)
def _isolated_showcase(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TEAMFLOW_AI_FAKE", "1")
    monkeypatch.setenv("SHOWCASE_UPLOAD_DIR", str(tmp_path / "uploads"))
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    configure_db(eng)


def _wav_bytes(seconds: float = 0.8) -> bytes:
    t = np.linspace(0.0, seconds, int(TARGET_SAMPLE_RATE * seconds), endpoint=False)
    pcm = (0.3 * np.sin(2.0 * np.pi * 440.0 * t) * 32767.0).astype(np.int16).tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(TARGET_SAMPLE_RATE)
        wf.writeframes(pcm)
    return buf.getvalue()


def test_showcase_presets_health_and_gpu_status() -> None:
    client = TestClient(showcase_app)
    assert client.get("/api/showcase/health").status_code == 200
    gpu = client.get("/api/showcase/gpu/status")
    assert gpu.status_code == 200
    assert "gpu" in gpu.json()

    presets = client.get("/api/showcase/presets")
    assert presets.status_code == 200
    assert "sprint_meeting" in presets.json()["presets"]


def test_showcase_stt_file_export_and_runs_history() -> None:
    client = TestClient(showcase_app)
    r = client.post(
        "/api/showcase/stt/file",
        files={"file": ("meeting.wav", _wav_bytes(1.0), "audio/wav")},
        data={"engine": "fake", "language": "ko", "diarize": "true"},
    )
    assert r.status_code == 200
    body = r.json()
    run_id = body["run_id"]
    assert len(body["segments"]) == 2

    # SRT · Markdown · JSON 내보내기 검증
    srt = client.get(f"/api/showcase/runs/{run_id}/export?fmt=srt")
    assert srt.status_code == 200
    assert "00:00:00,000 -->" in srt.text

    md = client.get(f"/api/showcase/runs/{run_id}/export?fmt=md")
    assert md.status_code == 200
    assert "# TeamFlow AI Showcase 결과" in md.text

    runs = client.get("/api/showcase/runs")
    assert runs.status_code == 200
    assert any(item["id"] == run_id for item in runs.json()["runs"])


def test_showcase_live_caption_websocket() -> None:
    client = TestClient(showcase_app)
    t = np.linspace(0.0, 0.5, int(TARGET_SAMPLE_RATE * 0.5), endpoint=False)
    tone = (0.3 * np.sin(2.0 * np.pi * 440.0 * t) * 32767.0).astype(np.int16).tobytes()
    silence = np.zeros(int(TARGET_SAMPLE_RATE * 0.8), dtype=np.int16).tobytes()

    with client.websocket_connect(
        "/api/showcase/ws/live-caption?source_lang=ko&target_lang=en&asr_engine=fake&translation_engine=fake"
    ) as ws:
        ack = ws.receive_json()
        assert ack["type"] == "caption.config.ack"
        ws.send_bytes(tone)
        ev1 = ws.receive_json()
        assert ev1["type"] == "caption.partial"
        ws.send_bytes(silence)
        ev2 = ws.receive_json()
        assert ev2["type"] == "caption.final"
        assert "en" in ev2["translations"]


def test_showcase_all_analysis_labs() -> None:
    client = TestClient(showcase_app)
    presets = client.get("/api/showcase/presets").json()["presets"]
    sprint_utts = presets["sprint_meeting"]["utterances"]
    ineff_utts = presets["inefficient_meeting"]["utterances"]

    # AI-03 번역 & 비교
    tr = client.post(
        "/api/showcase/translate",
        json={
            "text": "팀플로우 자막 테스트",
            "source_lang": "ko",
            "target_lang": "en",
            "engine": "fake",
        },
    )
    assert tr.status_code == 200
    assert tr.json()["translated_text"]

    # AI-04 회의 종합 분석
    m_res = client.post(
        "/api/showcase/analyze/meeting", json={"utterances": sprint_utts, "mode": "fake"}
    )
    assert m_res.status_code == 200
    assert m_res.json()["decisions"]

    # AI-05 13종 발화유형 분류
    u_res = client.post(
        "/api/showcase/analyze/utterance-types", json={"utterances": sprint_utts, "mode": "fake"}
    )
    assert u_res.status_code == 200
    assert len(u_res.json()["items"]) == len(sprint_utts)

    # AI-06 비효율 탐지
    i_res = client.post(
        "/api/showcase/analyze/inefficiency",
        json={"utterances": ineff_utts, "use_semantic": True},
    )
    assert i_res.status_code == 200
    assert i_res.json()["signal_count"] >= 1

    # AI-07 근거 Q&A
    qa_res = client.post(
        "/api/showcase/search/ask",
        json={
            "question": "로컬 GPU RTX 4090을 쓰는 이유가 무엇인가요?",
            "corpus": presets["multi_meeting_corpus"]["corpus"],
            "use_llm": False,
        },
    )
    assert qa_res.status_code == 200
    assert qa_res.json()["grounded"] is True

    # AI-08 브리핑 & 채팅→업무 초안
    brief_in = presets["smart_assist_sample"]["brief_input"]
    b_res = client.post("/api/showcase/brief/pre-meeting", json=brief_in)
    assert b_res.status_code == 200
    assert len(b_res.json()["bullets"]) >= 2

    d_res = client.post(
        "/api/showcase/draft/chat-to-task",
        json={
            "message_text": presets["smart_assist_sample"]["chat_message"],
            "existing_tasks": presets["smart_assist_sample"]["existing_tasks"],
            "member_names": presets["smart_assist_sample"]["member_names"],
        },
    )
    assert d_res.status_code == 200
    assert d_res.json()["has_duplicate_warning"] is True
