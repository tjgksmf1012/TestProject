"""공유 로컬 GPU AI 코어 & 허브 서버 회귀 테스트 (무GPU CI 호환)."""

from __future__ import annotations

import io
import wave
from datetime import date

import numpy as np
import pytest
from fastapi.testclient import TestClient

from teamflow_ai.hub_server import app as hub_app
from teamflow_ai.intelligence import parse_korean_due_date
from teamflow_ai.streaming_asr import TARGET_SAMPLE_RATE


@pytest.fixture(autouse=True)
def _fake_ai_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEAMFLOW_AI_FAKE", "1")


def _make_sine_pcm16(seconds: float = 0.6, freq: float = 440.0) -> bytes:
    t = np.linspace(0.0, seconds, int(TARGET_SAMPLE_RATE * seconds), endpoint=False)
    sig = (0.3 * np.sin(2.0 * np.pi * freq * t) * 32767.0).astype(np.int16)
    return sig.tobytes()


def _make_silence_pcm16(seconds: float = 0.8) -> bytes:
    return np.zeros(int(TARGET_SAMPLE_RATE * seconds), dtype=np.int16).tobytes()


def _make_wav_bytes(seconds: float = 0.8) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(TARGET_SAMPLE_RATE)
        wf.writeframes(_make_sine_pcm16(seconds))
    return buf.getvalue()


def test_hub_health_and_gpu_status() -> None:
    client = TestClient(hub_app)
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    s = client.get("/v1/gpu/status")
    assert s.status_code == 200
    body = s.json()
    assert "gpu" in body
    assert "ko" in body["supported_languages"]
    assert "en" in body["supported_languages"]


def test_hub_stt_file_and_translation_with_glossary() -> None:
    client = TestClient(hub_app)
    wav = _make_wav_bytes(1.0)
    r = client.post(
        "/v1/stt/file",
        files={"file": ("sample.wav", wav, "audio/wav")},
        data={"engine": "fake", "language": "ko", "diarize": "true"},
    )
    assert r.status_code == 200
    body = r.json()
    assert len(body["segments"]) == 2
    assert body["diarization_used"] is True

    tr = client.post(
        "/v1/translate",
        json={
            "text": "칸반 보드 상태를 갱신합니다.",
            "source_lang": "ko",
            "target_lang": "en",
            "engine": "fake",
            "glossary": {"칸반": "Kanban"},
        },
    )
    assert tr.status_code == 200
    assert "Kanban" in tr.json()["translated_text"]

    cmp_res = client.post(
        "/v1/translate/compare",
        json={
            "text": "오늘 회의 요약입니다.",
            "source_lang": "ko",
            "target_lang": "en",
            "engines": ["fake", "qwen"],
        },
    )
    assert cmp_res.status_code == 200
    assert len(cmp_res.json()["results"]) == 2


def test_hub_live_caption_websocket_partial_and_final_with_translation() -> None:
    client = TestClient(hub_app)
    with client.websocket_connect("/v1/ws/live-caption") as ws:
        ws.send_json(
            {
                "type": "config",
                "session_id": "u1",
                "source_lang": "ko",
                "target_langs": ["en"],
                "asr_engine": "fake",
                "translation_engine": "fake",
            }
        )
        ack = ws.receive_json()
        assert ack["type"] == "config.ack"
        assert ack["target_langs"] == ["en"]

        # 발화 전송 → partial 수신
        ws.send_bytes(_make_sine_pcm16(0.5))
        ev1 = ws.receive_json()
        assert ev1["type"] == "caption.partial"
        assert ev1["text"]

        # 침묵 전송 → VAD 자동 확정(final) + 영어 번역 수신
        ws.send_bytes(_make_silence_pcm16(0.8))
        ev2 = ws.receive_json()
        assert ev2["type"] == "caption.final"
        assert "en" in ev2["translations"]
        assert ev2["translations"]["en"].startswith("[English]")


def test_hub_intelligence_modules_all_five() -> None:
    client = TestClient(hub_app)
    utterances = [
        {
            "id": 1,
            "speaker": "김민수",
            "text": "로그인 인증 방식은 JWT로 확정하기로 결정했습니다.",
            "start_sec": 0.0,
            "end_sec": 4.0,
        },
        {
            "id": 2,
            "speaker": "김민수",
            "text": "로그인 인증 방식은 JWT로 확정하기로 결정했습니다.",
            "start_sec": 4.2,
            "end_sec": 8.0,
        },
        {
            "id": 3,
            "speaker": "이하늘",
            "text": "이번 주 금요일까지 인증 API 테스트를 맡아서 구현하겠습니다.",
            "start_sec": 8.5,
            "end_sec": 13.0,
        },
        {
            "id": 4,
            "speaker": "박서연",
            "text": "혹시 배포 일정은 다음 회의에서 다시 논의할까요?",
            "start_sec": 13.5,
            "end_sec": 16.0,
        },
    ]

    # 1. 발화유형 13종 분류 (vocab.UtteranceType 단일 소문자 어휘)
    cls = client.post("/v1/analyze/utterances", json={"utterances": utterances, "mode": "fake"})
    assert cls.status_code == 200
    assert cls.json()["items"][0]["label"] == "decision"
    assert cls.json()["items"][2]["label"] == "commitment"

    # 2. 시맨틱 비효율 탐지 (반복 + 미응답 질문 탐지)
    ineff = client.post(
        "/v1/analyze/inefficiency", json={"utterances": utterances, "use_semantic": True}
    )
    assert ineff.status_code == 200
    kinds = {s["kind"] for s in ineff.json()["signals"]}
    assert "repetition" in kinds
    assert "unanswered_question" in kinds

    # 3. 회의 종합 분석 + 근거 ID 연결
    ana = client.post("/v1/analyze/meeting", json={"utterances": utterances, "mode": "fake"})
    assert ana.status_code == 200
    body = ana.json()
    assert body["decisions"]
    assert body["tasks"]
    assert body["tasks"][0]["evidence_ids"]

    # 4. 크로스-미팅 근거 Q&A (근거 있는 질문 vs 근거 없는 질문)
    qa_ok = client.post(
        "/v1/search/qa",
        json={
            "question": "로그인 인증 방식은 무엇으로 결정했나요?",
            "corpus": [
                {**u, "meeting_id": 10, "meeting_title": "스프린트 1차 회의"} for u in utterances
            ],
            "min_score": 0.15,
            "use_llm": False,
        },
    )
    assert qa_ok.status_code == 200
    assert qa_ok.json()["grounded"] is True
    assert qa_ok.json()["citations"][0]["utterance_id"] in {1, 2}

    qa_miss = client.post(
        "/v1/search/qa",
        json={
            "question": "우주선 발사 연료 비용은 얼마인가요?",
            "corpus": utterances,
            "min_score": 0.5,
            "use_llm": False,
        },
    )
    assert qa_miss.status_code == 200
    assert qa_miss.json()["grounded"] is False

    # 5. 회의 전 30초 브리핑 + 채팅→업무 초안 & 중복 힌트
    brief = client.post(
        "/v1/brief/pre-meeting",
        json={
            "project_name": "TeamFlow",
            "unresolved_issues": [{"meeting_id": 10, "text": "배포 일정 조율 필요"}],
            "next_agenda": [{"meeting_id": 10, "text": "실시간 자막 QA"}],
            "overdue_tasks": [{"id": 7, "title": "로그인 API 테스트"}],
        },
    )
    assert brief.status_code == 200
    assert len(brief.json()["bullets"]) == 3

    draft = client.post(
        "/v1/draft/chat-to-task",
        json={
            "message_text": "@김민수 내일까지 로그인 API 테스트 작성 부탁드려요",
            "existing_tasks": [
                {"id": 7, "title": "로그인 API 테스트 작성", "status": "todo"},
            ],
            "member_names": ["김민수", "이하늘"],
        },
    )
    assert draft.status_code == 200
    d = draft.json()
    assert d["suggested_assignee_hint"] == "김민수"
    assert d["suggested_due_date"] is not None
    assert d["has_duplicate_warning"] is True
    assert d["similar_existing_tasks"][0]["task_id"] == 7


def test_parse_korean_due_date() -> None:
    ref = date(2026, 12, 7)  # Monday
    assert parse_korean_due_date("오늘까지 끝내기", today=ref) == "2026-12-07"
    assert parse_korean_due_date("내일까지 제출", today=ref) == "2026-12-08"
    assert parse_korean_due_date("이번 주 금요일까지 완료", today=ref) == "2026-12-11"
    assert parse_korean_due_date("다음 주 수요일까지", today=ref) == "2026-12-16"
    assert parse_korean_due_date("12월 20일까지", today=ref) == "2026-12-20"
