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


def test_qwen3_4_tuple_unpack_and_transcribe_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """QA-P0-01 회귀: Qwen3Transcriber 4-tuple 반환 시 ValueError 없이 정상 전사된다."""
    from contextlib import contextmanager

    from teamflow_ai import streaming_asr

    monkeypatch.setenv("TEAMFLOW_AI_FAKE", "0")

    class _StubQwen3:
        def transcribe(self, audio, sr, language="ko"):
            return [
                (0, 1250, "첫 번째 발언입니다.", 0.94),
                (1300, 2600, "두 번째 발언입니다.", 0.91),
            ]

    @contextmanager
    def _fake_acquire(_model_name: str = "Qwen/Qwen3-ASR-1.7B"):
        yield _StubQwen3()

    monkeypatch.setattr(streaming_asr, "_acquire_qwen3_asr", _fake_acquire)

    res = streaming_asr.transcribe_audio_file(
        _make_wav_bytes(1.0),
        filename="qwen3_test.wav",
        engine="qwen3",
        language="ko",
        diarize=False,
    )
    assert res["engine"] == "Qwen/Qwen3-ASR-1.7B"
    assert len(res["segments"]) == 2
    assert res["segments"][0]["start_sec"] == 0.0
    assert res["segments"][0]["end_sec"] == 1.25
    assert res["segments"][0]["text"] == "첫 번째 발언입니다."
    assert res["segments"][1]["confidence"] == 0.91


def test_utterance_label_13_key_parity_with_backend_vocab() -> None:
    """QA-P1-02 회귀: backend vocab.UTTERANCE_LABEL 과 AI 패키지 13종 어휘 키가 완전히 일치한다."""
    import sys
    from pathlib import Path

    backend_dir = str(Path(__file__).resolve().parents[3] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)

    from teamflow.db.vocab import UTTERANCE_LABEL
    from teamflow_ai.intelligence import UTTERANCE_LABELS

    assert set(UTTERANCE_LABELS) == set(UTTERANCE_LABEL.keys())
    assert len(UTTERANCE_LABELS) == 13


def test_utterance_in_accepts_none_id_across_all_analysis_routes() -> None:
    """QA-P1-04 회귀: id=None 인 발화가 와도 422/500 없이 순번 ID 로 안전 정규화된다."""
    client = TestClient(hub_app)
    utts = [
        {"id": None, "speaker": "김민수", "text": "배포 일정을 금요일로 확정했습니다."},
        {"id": None, "speaker": "이하늘", "text": "금요일까지 제가 테스트 작성하겠습니다."},
    ]
    r1 = client.post("/v1/analyze/utterances", json={"utterances": utts, "mode": "fake"})
    assert r1.status_code == 200
    assert [it["id"] for it in r1.json()["items"]] == [1, 2]

    r2 = client.post("/v1/analyze/inefficiency", json={"utterances": utts, "use_semantic": False})
    assert r2.status_code == 200

    r3 = client.post("/v1/analyze/meeting", json={"utterances": utts, "mode": "fake"})
    assert r3.status_code == 200
    assert r3.json()["decisions"]


def test_semantic_qa_default_refusal_blocks_unrelated_question() -> None:
    """QA-P1-03 회귀: min_score 생략 시에도 무관한 질문에는 grounded=False 로 거부한다."""
    client = TestClient(hub_app)
    corpus = [
        {
            "id": 1,
            "meeting_id": 10,
            "meeting_title": "아키텍처 회의",
            "speaker": "김민수",
            "text": "데이터베이스는 SQLite WAL 모드로 운영하기로 결정했습니다.",
        }
    ]
    res = client.post(
        "/v1/search/qa",
        json={
            "question": "오늘 점심 짜장면과 짬뽕 중 무엇이 맛있나요?",
            "corpus": corpus,
            "use_llm": False,
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["grounded"] is False
    assert body["citations"] == []


@pytest.mark.anyio
async def test_hub_asgi_transport_http_contract() -> None:
    """QA-P2-17 회귀: 실제 httpx.ASGITransport 로 AI Hub HTTP 계약 전 엔드포인트를 검증한다."""
    import httpx

    transport = httpx.ASGITransport(app=hub_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://ai-hub.local") as ac:
        h = await ac.get("/health")
        assert h.status_code == 200
        assert h.json()["status"] == "ok"

        g = await ac.get("/v1/gpu/status")
        assert g.status_code == 200
        assert "gpu" in g.json()

        tr = await ac.post(
            "/v1/translate",
            json={
                "text": "테스트 번역",
                "source_lang": "ko",
                "target_lang": "en",
                "engine": "fake",
            },
        )
        assert tr.status_code == 200
        assert tr.json()["translated_text"]

        qa = await ac.post(
            "/v1/search/qa",
            json={
                "question": "인증 방식",
                "corpus": [
                    {"id": 1, "speaker": "김민수", "text": "인증 방식은 세션 쿠키입니다."}
                ],
                "min_score": 0.1,
                "use_llm": False,
            },
        )
        assert qa.status_code == 200
        assert qa.json()["grounded"] is True

        ineff = await ac.post(
            "/v1/analyze/inefficiency",
            json={
                "utterances": [
                    {
                        "id": 1,
                        "speaker": "김민수",
                        "text": "일정 확인했나요?",
                        "start_sec": 0.0,
                        "end_sec": 2.0,
                    },
                ],
                "use_semantic": False,
            },
        )
        assert ineff.status_code == 200
        assert "signals" in ineff.json()

        brief = await ac.post(
            "/v1/brief/pre-meeting",
            json={"project_name": "TeamFlow", "overdue_tasks": [{"id": 1, "title": "API"}]},
        )
        assert brief.status_code == 200
        assert brief.json()["bullets"]

        draft = await ac.post(
            "/v1/draft/chat-to-task",
            json={"message_text": "@김민수 내일까지 로그인 점검", "member_names": ["김민수"]},
        )
        assert draft.status_code == 200
        assert draft.json()["suggested_assignee_hint"] == "김민수"


def test_analyze_meeting_strips_literal_null_and_backfills_missed_commitment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """실사용 회귀: LLM 이 'null' 문자열을 뱉거나 마지막 담당 약속을 누락해도 안전 정규화·보완."""
    from teamflow_ai import intelligence

    monkeypatch.setenv("TEAMFLOW_AI_FAKE", "0")
    monkeypatch.setattr(
        intelligence,
        "_generate_qwen_json",
        lambda *_a, **_kw: {
            "summary": "요약",
            "decisions": ["쿠키 인증 확정"],
            "tasks": [
                {
                    "title": "로그인 API 리팩토링",
                    "assignee_hint": "null",
                    "due_date_hint": "null",
                    "evidence_ids": [2],
                }
            ],
            "unresolved_issues": [],
            "next_agenda": [],
        },
    )
    utts = [
        {"id": 1, "speaker": "김민수", "text": "인증은 쿠키로 결정했습니다."},
        {
            "id": 2,
            "speaker": "이하늘",
            "text": "제가 이번 주 금요일까지 로그인 API 리팩토링을 맡아서 구현하겠습니다.",
        },
        {
            "id": 3,
            "speaker": "박서연",
            "text": "제가 내일까지 실시간 자막 UI 시안을 작성해서 공유하겠습니다.",
        },
    ]
    res = intelligence.analyze_meeting(utts, mode="hybrid", today=date(2026, 12, 8))
    assert len(res["tasks"]) == 2
    t0, t1 = res["tasks"]
    assert t0["assignee_hint"] == "이하늘"
    assert t0["due_date_hint"] == "2026-12-11"
    assert t1["assignee_hint"] == "박서연"
    assert t1["due_date_hint"] == "2026-12-09"


def test_diarization_fallback_never_leaks_raw_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """실사용 회귀: pyannote 실패 시 로컬 경로·원문 예외가 diarization_note 에 노출되지 않는다."""
    from contextlib import contextmanager

    from teamflow_ai import streaming_asr

    monkeypatch.setenv("TEAMFLOW_AI_FAKE", "0")

    class _StubQwen3:
        def transcribe(self, audio, sr, language="ko"):
            return [(0, 1000, "테스트 발언", 0.92)]

    @contextmanager
    def _fake_qwen(_model_name: str = "Qwen/Qwen3-ASR-1.7B"):
        yield _StubQwen3()

    def _boom(*_a, **_kw):
        raise RuntimeError(r"Could not load libtorchcodec from C:\secret\path\ffmpeg.dll")

    monkeypatch.setattr(streaming_asr, "_acquire_qwen3_asr", _fake_qwen)
    monkeypatch.setattr(streaming_asr, "_run_pyannote_diarization", _boom)

    res = streaming_asr.transcribe_audio_file(
        _make_wav_bytes(1.0),
        filename="test.wav",
        engine="qwen3",
        language="ko",
        diarize=True,
    )
    note = res.get("diarization_note", "")
    assert note
    assert "libtorchcodec" not in note
    assert "C:\\" not in note


def test_hub_prewarm_status_and_exhibition_ttl_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """전시장 예열 상태 노출(/health, /v1/gpu/status) 및 전시 TTL 하한 보호 회귀."""
    from teamflow_ai.model_registry import ModelRegistry

    client = TestClient(hub_app)
    health = client.get("/health").json()
    assert "prewarm" in health
    assert {"state", "ready", "total", "error"}.issubset(health["prewarm"].keys())

    status = client.get("/v1/gpu/status").json()
    assert "prewarm" in status
    assert isinstance(status["prewarm"]["ready"], list)

    # 전시 TTL 하한(AI_HUB_EXHIBITION_TTL_SEC=3600) 적용 시 60초 설정 모델이 120초 경과해도 유지된다
    monkeypatch.setenv("AI_HUB_EXHIBITION_TTL_SEC", "3600")
    reg = ModelRegistry(vram_soft_limit_mb=20000)
    with reg.acquire(
        "exhibition_test",
        model_name="dummy",
        tier="semantic",
        estimated_vram_mb=100,
        idle_ttl_sec=60,
        loader=lambda: object(),
    ):
        pass
    # last_used_at 을 120초 전으로 되감아도 3600초 하한 때문에 유지돼야 함
    reg._slots["exhibition_test"].last_used_at -= 120.0
    assert reg.evict_expired() == []
    assert "exhibition_test" in reg._slots

    # 하한을 0으로 내리면 120초 > 60초 이므로 정상 회수된다
    monkeypatch.setenv("AI_HUB_EXHIBITION_TTL_SEC", "0")
    assert reg.evict_expired() == ["exhibition_test"]
    assert "exhibition_test" not in reg._slots

    # _run_exhibition_prewarm() 실제 함수 시그니처·상태 전이 회귀 검증
    from contextlib import contextmanager

    from teamflow_ai import hub_server, streaming_asr

    @contextmanager
    def _dummy_whisper(_model_name: str):
        yield object()

    monkeypatch.setattr(streaming_asr, "_acquire_whisper_model", _dummy_whisper)
    hub_server._run_exhibition_prewarm()
    snap = hub_server._snapshot_prewarm()
    assert snap["state"] == "ready"
    assert len(snap["ready"]) == 3
    assert snap["error"] is None


def test_exhibition_qa_guardrails_emoji_assignee_overlap_and_chatter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """10인 페르소나 QA 회귀(QA-04, QA-07, QA-13.5): 이모지 환각·유령 담당자·자기 겹침·잡담 필터."""
    from teamflow_ai import intelligence

    # 1) 이모지 폭탄 입력 시 LLM 호출 없이 input-guard 반환
    emoji_res = intelligence.analyze_meeting(
        [{"id": 1, "speaker": "참여자 1", "text": "🔥🚀😂🎉💯🤖🙌✨🍕🍜"}],
        mode="hybrid",
    )
    assert emoji_res["engine"] == "input-guard"
    assert emoji_res["tasks"] == []

    # 2) 유령 담당자("김동현") 차단 + 구어체 자원("수현: 올려둘게요") 화자 우선 보정
    monkeypatch.setenv("TEAMFLOW_AI_FAKE", "0")
    monkeypatch.setattr(
        intelligence,
        "_generate_qwen_json",
        lambda *_a, **_kw: {
            "summary": "발표 준비 회의",
            "decisions": [],
            "tasks": [
                {
                    "title": "웹사이트 점검",
                    "assignee_hint": "김동현",
                    "due_date_hint": None,
                    "evidence_ids": [1],
                },
                {
                    "title": "PPT 초안 작성",
                    "assignee_hint": "민재",
                    "due_date_hint": None,
                    "evidence_ids": [2],
                },
            ],
            "unresolved_issues": [],
            "next_agenda": [],
        },
    )
    utts = [
        {"id": 1, "speaker": "민재", "text": "이번 발표에서 체험 화면 먼저 보여주면 좋겠어요."},
        {"id": 2, "speaker": "수현", "text": "내일 밤 10시까지 PPT 초안 올려둘게요."},
    ]
    res = intelligence.analyze_meeting(utts, mode="hybrid", today=date(2026, 12, 8))
    assert res["tasks"][0]["assignee_hint"] is None  # '김동현' 환각 차단
    assert res["tasks"][1]["assignee_hint"] == "수현"  # 자원 화자 '수현' 우선
    assert res["tasks"][1]["due_date_hint"] == "2026-12-09"

    # 3) 동일 화자 연속 타임스탬프는 overlap_spike 로 오탐하지 않음
    same_spk = [
        {"id": 1, "speaker": "김민수", "start_sec": 0.0, "end_sec": 5.0, "text": "첫 발언"},
        {"id": 2, "speaker": "김민수", "start_sec": 4.2, "end_sec": 9.0, "text": "둘째 발언"},
        {"id": 3, "speaker": "김민수", "start_sec": 8.2, "end_sec": 12.0, "text": "셋째 발언"},
    ]
    ineff_same = intelligence.analyze_inefficiencies(same_spk, use_semantic=False)
    assert not any(s["kind"] == "overlap_spike" for s in ineff_same["signals"])

    diff_spk = [
        {"id": 1, "speaker": "김민수", "start_sec": 0.0, "end_sec": 5.0, "text": "첫 발언"},
        {"id": 2, "speaker": "이하늘", "start_sec": 4.2, "end_sec": 9.0, "text": "둘째 발언"},
        {"id": 3, "speaker": "김민수", "start_sec": 8.2, "end_sec": 12.0, "text": "셋째 발언"},
    ]
    ineff_diff = intelligence.analyze_inefficiencies(diff_spk, use_semantic=False)
    assert any(s["kind"] == "overlap_spike" for s in ineff_diff["signals"])

    # 4) 채팅→업무 비업무 일상 잡담("짜장면 시켜줘", "오늘 점심 뭐 드실래요?") 안내 및 마감일 미생성
    chatter = intelligence.draft_task_from_chat("짜장면 시켜줘", existing_tasks=[])
    assert chatter["is_likely_task"] is False
    assert chatter["non_task_note"]
    lunch_q = intelligence.draft_task_from_chat(
        "오늘 점심 뭐 드실래요?", existing_tasks=[], today=date(2026, 12, 8)
    )
    assert lunch_q["is_likely_task"] is False
    assert lunch_q["suggested_due_date"] is None
    assert lunch_q["non_task_note"]


def test_p1_english_dates_past_year_guard_speaker_attribution_and_clean_titles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2차 블라인드 QA 회귀(P1-02, P1-05): 영어 날짜·2023 과거 환각 차단·화자 오귀속·구어체 제거."""
    from teamflow_ai import intelligence

    ref = date(2026, 12, 8)  # 화요일
    assert (
        intelligence.parse_korean_due_date("finish slides by this Friday", today=ref)
        == "2026-12-11"
    )
    assert intelligence.parse_korean_due_date("share it tomorrow", today=ref) == "2026-12-09"
    assert intelligence.parse_korean_due_date("launch next Monday", today=ref) == "2026-12-14"

    # 구어체 서두·마감 부사구 제거 확인
    cleaned = intelligence._clean_task_title(
        "네. 동의합니다. 제가 이번 주 금요일까지 "
        "발표 자료와 홍보 포스터 초안을 맡아서 정리하겠습니다."
    )
    assert cleaned == "발표 자료와 홍보 포스터 초안"

    # 영어 약속 발화 분류가 'commitment' 로 잡히는지 확인
    cls = intelligence.classify_utterances(
        [
            {"speaker": "화자 1", "text": "Today we decided to launch next Monday."},
            {"speaker": "화자 2", "text": "Sounds great. I will finish the slides by this Friday."},
        ],
        mode="rules",
    )
    assert cls["items"][0]["label"] == "decision"
    assert cls["items"][1]["label"] == "commitment"

    # 과거 연도('2023-04-17') 환각 및 '화자 1' 발언의 '화자 2' 오귀속 차단
    monkeypatch.setenv("TEAMFLOW_AI_FAKE", "0")
    monkeypatch.setattr(
        intelligence,
        "_generate_qwen_json",
        lambda *_a, **_kw: {
            "summary": "요약",
            "decisions": ["발표 순서 확정"],
            "tasks": [
                {
                    "title": "부스 발표 준비",
                    "assignee_hint": "화자 2",
                    "due_date_hint": "2023-04-17",
                    "evidence_ids": [1],
                },
                {
                    "title": "네. 동의합니다. 제가 금요일까지 포스터 초안을 맡아서 정리하겠습니다.",
                    "assignee_hint": "화자 2",
                    "due_date_hint": "2023-04-17",
                    "evidence_ids": [2],
                },
            ],
            "unresolved_issues": [],
            "next_agenda": [],
        },
    )
    utts = [
        {"id": 1, "speaker": "화자 1", "text": "발표 순서는 시연 먼저 진행하기로 결정했습니다."},
        {
            "id": 2,
            "speaker": "화자 2",
            "text": "I will finish the user guide by this Friday.",
        },
    ]
    res = intelligence.analyze_meeting(utts, mode="hybrid", today=ref)
    assert res["tasks"][0]["assignee_hint"] is None  # 화자 1 발언에 화자 2 오귀속 차단
    assert res["tasks"][0]["due_date_hint"] is None  # 2023-04-17 과거 연도 환각 차단
    assert res["tasks"][1]["assignee_hint"] == "화자 2"
    assert res["tasks"][1]["due_date_hint"] == "2026-12-11"  # this Friday 기준일 계산
    assert not res["tasks"][1]["title"].startswith("네.")


def test_remote_qa_regressions_d01_d02_d03_d06(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """원격 QA 회귀(D-01~D-03, D-06): 자작 대본 추출·영문 요약·제목 정제·없음 필터."""
    from datetime import date

    from teamflow_ai import intelligence

    ref = date(2026, 12, 8)  # 화요일
    monkeypatch.setenv("TEAMFLOW_AI_FAKE", "0")

    # D-01 & D-06: LLM 이 tasks 를 비우고 '다음 안건 없음' 을 반환해도
    # '완료하겠습니다' / '끝내서 공유드릴게요' 2건이 누락 없이 추출되고 플레이스홀더는 제거된다
    monkeypatch.setattr(
        intelligence,
        "_generate_qwen_json",
        lambda *_a, **_kw: {
            "summary": "세미나 현장 준비 역할 분담 회의입니다.",
            "decisions": ["없음"],
            "tasks": [],
            "unresolved_issues": ["미해결 쟁점 없음"],
            "next_agenda": ["다음 안건 없음"],
        },
    )
    custom_utts = [
        {"id": 1, "speaker": "민지", "text": "이번 주 세미나 현장 준비 역할을 빠르게 나눠 봅시다."},
        {
            "id": 2,
            "speaker": "도현",
            "text": (
                "제가 이번 주 목요일 오후 3시까지 벡스코 시연용 노트북 세팅과 "
                "네트워크 점검을 완료하겠습니다."
            ),
        },
        {
            "id": 3,
            "speaker": "수진",
            "text": (
                "저는 내일 오전까지 세미나 안내 리플릿 인쇄 발주와 "
                "현장 배너 디자인 수정을 끝내서 공유드릴게요."
            ),
        },
    ]
    res = intelligence.analyze_meeting(custom_utts, mode="hybrid", today=ref)
    assert len(res["tasks"]) == 2
    assert res["tasks"][0]["assignee_hint"] == "도현"
    assert res["tasks"][0]["due_date_hint"] == "2026-12-10"
    assert "노트북 세팅" in res["tasks"][0]["title"]
    assert not res["tasks"][0]["title"].startswith("제가")
    assert res["tasks"][1]["assignee_hint"] == "수진"
    assert res["tasks"][1]["due_date_hint"] == "2026-12-09"
    assert "배너 디자인 수정" in res["tasks"][1]["title"]
    assert res["decisions"] == []
    assert res["unresolved_issues"] == []
    assert res["next_agenda"] == []

    # D-01 문자열 evidence_ids(["#2"]) 안전 파싱 검증
    assert intelligence._parse_evidence_ids(["#2", "3", 99, True], {1, 2, 3}) == [2, 3]

    # D-02: 영어 샘플 요일 오역('next Monday' -> '다음 주 목요일')·'보스 Booth 디모'·결정 누락 보정
    monkeypatch.setattr(
        intelligence,
        "_generate_qwen_json",
        lambda *_a, **_kw: {
            "summary": (
                "회의에서 다음 주 목요일에 실시간 자막과 번역 기능을 출시하기로 결정하고 "
                "보스 Booth 디모 체크리스트를 준비하기로 했다."
            ),
            "decisions": [],
            "tasks": [],
            "unresolved_issues": [],
            "next_agenda": [],
        },
    )
    en_utts = [
        {
            "id": 1,
            "speaker": "발언자 1",
            "text": (
                "Hello everyone. Today we decided to launch the live caption "
                "and translation feature next Monday."
            ),
        },
        {
            "id": 2,
            "speaker": "발언자 2",
            "text": "Sounds great. I will finish the English user guide by this Friday.",
        },
    ]
    res_en = intelligence.analyze_meeting(en_utts, mode="hybrid", today=ref)
    assert "다음 주 월요일" in res_en["summary"]
    assert "다음 주 목요일" not in res_en["summary"]
    assert "부스 데모" in res_en["summary"]
    assert "보스" not in res_en["summary"]
    assert len(res_en["decisions"]) == 1

    # D-03: 구어체·문장 중간 잘림 없는 완결 명사구 제목 정제
    t_sample3 = intelligence._clean_task_title(
        "그래서 안내 표지판 글자 크기도 키워야 하고 행사장 동선 표시와 "
        "스태프 교대 시간표도 오늘 회의에서 같이 정리해서 공유하겠습니다."
    )
    assert not t_sample3.endswith("같이")
    assert t_sample3.endswith("정리")
    t_sample2 = intelligence._clean_task_title(
        "그럼 저는 목요일 오후까지 발표 대본을 정리하고 참고 사례 이미지를 준비해서 공유하겠습니다."
    )
    assert t_sample2.endswith("준비")
    assert t_sample2 == "발표 대본 정리 및 참고 사례 이미지 준비"


def test_long_meeting_map_reduce_and_filler_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    """실전 40분+ 장시간 회의 Map-Reduce 청킹·300건 초과 허용·구어체 파편 필터를 검증한다."""
    from teamflow_ai import intelligence, streaming_asr

    monkeypatch.setenv("TEAMFLOW_AI_FAKE", "0")

    # 1) Whisper 추임새 반복 환청 축약
    assert streaming_asr._clean_hallucination("네, 네. 네, 네. 네, 네. 네, 네.") == "네, 네."

    # 2) 장시간 회의(>3400자)가 Map-Reduce 경로로 분할되고 중복 제거·파편 필터가 동작한다
    long_utts = [
        {
            "id": i + 1,
            "speaker": f"발언자 {(i % 3) + 1}",
            "text": (
                f"구간 {i + 1} 회의 내용입니다. 3주 일정으로 AI 영상 제작 프로젝트를 진행하며 "
                "노션 일정 관리와 깃허브 코드 공유 및 역할 분담을 구체적으로 조율하고 있습니다."
            ),
        }
        for i in range(60)
    ]
    calls: list[str] = []

    def _fake_qwen(sys_p: str, user_p: str, **_kw):
        calls.append(user_p)
        if user_p.startswith("[회의 구간 "):
            # 청크 첫 발화 ID 를 파싱해 유효 근거로 반환 + 의도적 파편('그 전까지') 섞기
            import re

            m_id = re.search(r"\[#(\d+)\]", user_p)
            first_id = int(m_id.group(1)) if m_id else 1
            return {
                "summary": f"구간 요약 ({first_id})",
                "decisions": ["노션으로 3주 일정을 관리하기로 결정"],
                "tasks": [
                    {
                        "title": "3주 개발 계획서 및 노션 일정표 공유",
                        "assignee_hint": "발언자 1",
                        "due_date_hint": None,
                        "evidence_ids": [first_id],
                    },
                    {
                        "title": "그 전까지",
                        "assignee_hint": "발언자 1",
                        "due_date_hint": None,
                        "evidence_ids": [first_id],
                    },
                ],
                "unresolved_issues": ["세부 API 스펙 미확정"],
                "next_agenda": ["다음 주 프로토타입 점검"],
            }
        # Reduce 단계
        return {
            "summary": (
                "3주 일정으로 AI 영상 제작 프로젝트 팀 구성과 노션·깃허브 협업 방식을 확정했습니다."
            ),
            "decisions": ["노션으로 3주 일정을 관리하기로 결정"],
            "unresolved_issues": ["세부 API 스펙 미확정"],
            "next_agenda": ["다음 주 프로토타입 점검"],
        }

    monkeypatch.setattr(intelligence, "_generate_qwen_json", _fake_qwen)
    res = intelligence.analyze_meeting(long_utts, mode="hybrid", today=date(2026, 12, 8))
    assert "(map-reduce)" in res["engine"]
    assert len(calls) >= 3  # Map 청크 >= 2 + Reduce 1회
    assert "3주 일정" in res["summary"]
    titles = [t["title"] for t in res["tasks"]]
    assert "그 전까지" not in titles
    assert titles == ["3주 개발 계획서 및 노션 일정표 공유"]  # 청크 간 중복 제거 확인

    # 3) Hub HTTP 계약: 300건 초과(420건)도 422 없이 수락된다
    client = TestClient(hub_app)
    many_utts = [
        {"id": i + 1, "speaker": "발언자 1", "text": f"테스트 발화 {i + 1}입니다."}
        for i in range(420)
    ]
    r_many = client.post("/v1/analyze/meeting", json={"utterances": many_utts, "mode": "fake"})
    assert r_many.status_code == 200


def test_inefficiency_filters_backchannel_and_rhetorical_questions() -> None:
    """추임새 반복('네, 네. 네, 네.')과 설명형 수사적 질문은 비효율 오탐에서 제외된다."""
    from teamflow_ai import intelligence

    utts = [
        {
            "id": 1,
            "speaker": "발언자 1",
            "text": (
                "3주 개발 계획서 먼저 한번 보길래요? "
                "일단은 12월 24일 전까지 마감하는 일정입니다."
            ),
            "start_sec": 0.0,
            "end_sec": 8.0,
        },
        {
            "id": 2,
            "speaker": "발언자 2",
            "text": "네, 네. 네, 네. 네, 네.",
            "start_sec": 9.0,
            "end_sec": 11.0,
        },
        {
            "id": 3,
            "speaker": "발언자 3",
            "text": "네, 네. 네, 네. 네, 네.",
            "start_sec": 12.0,
            "end_sec": 14.0,
        },
        {
            "id": 4,
            "speaker": "발언자 2",
            "text": "혹시 리허설 발표장 마이크 세팅은 몇 시부터 테스트할 수 있나요?",
            "start_sec": 15.0,
            "end_sec": 19.0,
        },
    ]
    res = intelligence.analyze_inefficiencies(utts, use_semantic=False)
    kinds = [s["kind"] for s in res["signals"]]
    # 추임새 반복은 repetition 으로 오탐되지 않아야 함
    assert "repetition" not in kinds
    # #1 설명형 수사적 질문은 제외되고, 끝부분 진짜 미응답 질문 #4 만 잡혀야 함
    unanswered_ids = [
        s["utterance_ids"][0] for s in res["signals"] if s["kind"] == "unanswered_question"
    ]
    assert unanswered_ids == [4]


def test_backend_ai_hub_analyzer_unpacks_pipeline_tuples(monkeypatch: pytest.MonkeyPatch) -> None:
    """meeting_tasks._build_steps(LLM_BACKEND=ai_hub) 가 3-튜플 발화를 정상 언패킹한다."""
    import sys
    from pathlib import Path

    backend_dir = str(Path(__file__).resolve().parents[3] / "backend")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)

    from teamflow.config import get_settings
    from teamflow.tasks import meeting_tasks
    from teamflow_ai.client import LocalAiHubClient

    monkeypatch.setenv("LLM_BACKEND", "ai_hub")
    monkeypatch.setenv("ASR_BACKEND", "fake")
    get_settings.cache_clear()

    captured: list[list[dict]] = []

    def _fake_analyze(self, utterances, *, mode="hybrid"):
        captured.append(utterances)
        return {
            "summary": "요약 완료",
            "decisions": ["FastAPI 채택"],
            "tasks": [
                {
                    "title": "API 구현",
                    "assignee_hint": "김민수",
                    "due_date_hint": "2026-12-12",
                    "evidence_ids": [1],
                }
            ],
            "unresolved_issues": [],
            "next_agenda": [],
        }

    monkeypatch.setattr(LocalAiHubClient, "analyze_meeting", _fake_analyze)
    try:
        _, _, analyzer = meeting_tasks._build_steps("multitrack")
        out = analyzer.analyze([(1, "김민수", "제가 API 구현을 금요일까지 맡겠습니다.")])
        assert captured and captured[0][0]["id"] == 1
        assert captured[0][0]["speaker"] == "김민수"
        assert "API 구현" in captured[0][0]["text"]
        assert out.summary == "요약 완료"
        assert len(out.tasks) == 1
        assert out.tasks[0].evidence_utterance_ids == [1]
        assert len(out.decisions) == 1
        assert out.decisions[0].evidence_utterance_ids == [1]
    finally:
        get_settings.cache_clear()


def test_schema_placeholder_cjk_and_host_checkin_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    """스키마 예시 복사('간결한 업무명')·중국어 한자('流程')·진행자 확인 멘트 오탐을 차단한다."""
    from teamflow_ai import intelligence

    monkeypatch.setenv("TEAMFLOW_AI_FAKE", "0")

    # 1) CJK 치환 및 잘린 끝문장 정리
    cleaned = intelligence._sanitize_llm_korean_text(
        "한글화 팀은 Kubernetes 1.38 문서 업데이트를 진행 중입니다. AI 활용 가이던스와 PR 검토流程",
        complete_sentence=True,
    )
    assert "流程" not in cleaned
    assert cleaned.endswith("중입니다.")

    # 2) 스키마 예시 문자열('간결한 업무명', '결정1') 차단
    assert not intelligence._is_valid_task_title("간결한 업무명")
    assert intelligence._as_str_list(["결정1", "핵심 결정", "실제 합의된 배포 일정"]) == [
        "실제 합의된 배포 일정"
    ]

    # 3) 진행자 확인 질문('궁금하신 사항 있으실까요?') 반복·미응답 오탐 제외
    utts = [
        {
            "id": 1,
            "speaker": "발언자 1",
            "text": "혹시 또 추가적으로 궁금하신 사항이 있으실까요?",
            "start_sec": 0.0,
            "end_sec": 3.0,
        },
        {
            "id": 2,
            "speaker": "발언자 1",
            "text": "또 궁금하신 사항 있으실까요?",
            "start_sec": 10.0,
            "end_sec": 12.0,
        },
        {
            "id": 3,
            "speaker": "발언자 2",
            "text": "혹시 배포 서버 포트는 몇 번을 쓰기로 했나요?",
            "start_sec": 20.0,
            "end_sec": 24.0,
        },
    ]
    res = intelligence.analyze_inefficiencies(utts, use_semantic=False)
    assert all(s["kind"] != "repetition" for s in res["signals"])
    unanswered_ids = [
        s["utterance_ids"][0] for s in res["signals"] if s["kind"] == "unanswered_question"
    ]
    assert unanswered_ids == [3]

    # 4) 공백 포함 팀원명('@발언자 1') 멘션 추출 시 제목에 숫자 잔여물('1 ')이 남지 않는다
    draft = intelligence.draft_task_from_chat(
        "@발언자 1 내일까지 3주 개발 계획서 공유 부탁드려요",
        member_names=["발언자 1", "발언자 7"],
        today=date(2026, 12, 8),
    )
    assert draft["suggested_assignee_hint"] == "발언자 1"
    assert draft["suggested_title"] == "3주 개발 계획서 공유"
    assert draft["suggested_due_date"] == "2026-12-09"
