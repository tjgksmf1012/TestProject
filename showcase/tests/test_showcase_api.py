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


def test_showcase_session_cookie_idor_isolation() -> None:
    """QA-P1-06 회귀: 다른 브라우저 세션은 타인의 실행 이력 조회·상세·내보내기가 차단된다."""
    c_a = TestClient(showcase_app)
    c_b = TestClient(showcase_app)

    # 세션 A 가 STT 실행 생성
    r = c_a.post(
        "/api/showcase/stt/file",
        files={"file": ("a.wav", _wav_bytes(0.8), "audio/wav")},
        data={"engine": "fake", "language": "ko", "diarize": "false"},
    )
    assert r.status_code == 200
    run_id = r.json()["run_id"]
    assert "showcase_session" in c_a.cookies

    # 세션 A 는 본인 실행을 목록·상세·내보내기에서 모두 볼 수 있다
    assert any(it["id"] == run_id for it in c_a.get("/api/showcase/runs").json()["runs"])
    assert c_a.get(f"/api/showcase/runs/{run_id}").status_code == 200
    assert c_a.get(f"/api/showcase/runs/{run_id}/export?fmt=json").status_code == 200

    # 세션 B 는 타 세션의 실행이 목록에 보이지 않고, 상세·내보내기 모두 404 차단된다
    assert not any(it["id"] == run_id for it in c_b.get("/api/showcase/runs").json()["runs"])
    assert c_b.get(f"/api/showcase/runs/{run_id}").status_code == 404
    assert c_b.get(f"/api/showcase/runs/{run_id}/export?fmt=json").status_code == 404


def test_showcase_translate_export_includes_translations_and_blocks_srt() -> None:
    """QA-P2-02/03 회귀: 번역 실행 내보내기에 TranslationRecord 가 포함되고 비-STT SRT 는 400."""
    client = TestClient(showcase_app)
    tr = client.post(
        "/api/showcase/translate",
        json={
            "text": "팀플로우 번역 내보내기 검증 문장",
            "source_lang": "ko",
            "target_lang": "en",
            "engine": "fake",
        },
    )
    assert tr.status_code == 200
    run_id = tr.json()["run_id"]

    # JSON 내보내기 + attachment 헤더 + translations 포함
    js = client.get(f"/api/showcase/runs/{run_id}/export?fmt=json")
    assert js.status_code == 200
    assert "attachment" in js.headers.get("content-disposition", "")
    jbody = js.json()
    assert len(jbody["translations"]) == 1
    assert jbody["translations"][0]["source_text"] == "팀플로우 번역 내보내기 검증 문장"

    # Markdown 내보내기에도 번역 원문·결과 포함
    md = client.get(f"/api/showcase/runs/{run_id}/export?fmt=md")
    assert md.status_code == 200
    assert "팀플로우 번역 내보내기 검증 문장" in md.text
    assert "## 번역 결과" in md.text

    # 비-STT 실행에 fmt=srt 요청 시 HTTP 400
    srt = client.get(f"/api/showcase/runs/{run_id}/export?fmt=srt")
    assert srt.status_code == 400

    # translate/compare 도 AiRun 에 저장되고 내보내기 가능
    cmp_r = client.post(
        "/api/showcase/translate/compare",
        json={
            "text": "비교 번역 테스트",
            "source_lang": "ko",
            "target_lang": "en",
            "engines": ["fake"],
        },
    )
    assert cmp_r.status_code == 200
    assert cmp_r.json()["run_id"]
    cmp_detail = client.get(f"/api/showcase/runs/{cmp_r.json()['run_id']}")
    assert cmp_detail.status_code == 200
    assert len(cmp_detail.json()["translations"]) == 1


def test_showcase_safe_uuid_upload_filename_health_alias_and_samples(tmp_path: Path) -> None:
    """QA-P1-10 & SCFE-006 회귀: 업로드 경로 순회/원본 파일명 차단, /health 및 샘플 오디오 제공."""
    client = TestClient(showcase_app)
    assert client.get("/health").status_code == 200

    # 악성 경로 순회 + 한글 파일명 업로드
    r = client.post(
        "/api/showcase/stt/file",
        files={"file": ("../../악성_한글_경로.wav", _wav_bytes(0.8), "audio/wav")},
        data={"engine": "fake", "language": "ko", "diarize": "false"},
    )
    assert r.status_code == 200
    upload_dir = tmp_path / "uploads"
    saved_names = [p.name for p in upload_dir.glob("*") if p.is_file()]
    assert len(saved_names) == 1
    assert "악성" not in saved_names[0]
    assert ".." not in saved_names[0]

    # 프리셋 샘플 오디오 다운로드 제공 (fresh clone 합성 폴백 포함)
    presets_payload = client.get("/api/showcase/presets").json()
    sample_files = presets_payload["sample_audio_files"]
    assert sample_files
    fname = sample_files[0]
    s_res = client.get(f"/api/showcase/samples/{fname}")
    assert s_res.status_code == 200
    assert s_res.content[:4] == b"RIFF"


def test_showcase_csrf_origin_block_and_gpu_unload_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """QA-P1-07 & QA-P2-01 회귀: 타 오리진 POST 403 차단 및 GPU 언로드 비활성화 가드."""
    client = TestClient(showcase_app)

    # 교차 출처 CSRF 차단
    evil = client.post(
        "/api/showcase/translate",
        headers={"Origin": "https://evil.example.com"},
        json={"text": "차단돼야 함", "source_lang": "ko", "target_lang": "en", "engine": "fake"},
    )
    assert evil.status_code == 403

    # SHOWCASE_ALLOW_GPU_UNLOAD=0 일 때 언로드 차단
    monkeypatch.setenv("SHOWCASE_ALLOW_GPU_UNLOAD", "0")
    un = client.post("/api/showcase/gpu/unload")
    assert un.status_code == 403


def test_showcase_config_and_exhibition_session_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """무인 전시 키오스크 설정 API 및 다음 관람객 세션 쿠키 초기화 격리 회귀."""
    client = TestClient(showcase_app)

    cfg = client.get("/api/showcase/config")
    assert cfg.status_code == 200
    body = cfg.json()
    assert body["kiosk_default"] is True
    assert body["idle_timeout_sec"] == 105
    assert body["idle_countdown_sec"] == 15
    assert body["allow_gpu_unload"] is True

    # P2-06: 로컬 접속 시 로컬 본체 앱 URL 반환, 외부 도메인 접속 시 퍼블릭 URL 반환
    cfg_local = TestClient(showcase_app, base_url="http://127.0.0.1:8820").get(
        "/api/showcase/config"
    ).json()
    assert cfg_local["teamflow_app_url"] == "http://127.0.0.1:8811/app/"
    cfg_pub_res = TestClient(showcase_app, base_url="http://127.0.0.1:8820").get(
        "/api/showcase/config",
        headers={
            "Host": "demo.teamflow-ai.stream",
            "X-Forwarded-Proto": "https",
        },
    )
    assert cfg_pub_res.json()["teamflow_app_url"] == "https://teamflow-ai.stream/app/"
    assert "Secure" in cfg_pub_res.headers.get("set-cookie", "")

    monkeypatch.setenv("SHOWCASE_KIOSK_DEFAULT", "0")
    monkeypatch.setenv("SHOWCASE_IDLE_TIMEOUT_SEC", "45")
    monkeypatch.setenv("SHOWCASE_ALLOW_GPU_UNLOAD", "0")
    cfg2 = client.get("/api/showcase/config").json()
    assert cfg2["kiosk_default"] is False
    assert cfg2["idle_timeout_sec"] == 45
    assert cfg2["allow_gpu_unload"] is False

    # 첫 관람객의 실행 기록은 session/reset 후 다음 관람객에게 숨겨진다
    tr = client.post(
        "/api/showcase/translate",
        json={
            "text": "전시 세션 격리 테스트",
            "source_lang": "ko",
            "target_lang": "en",
            "engine": "fake",
        },
    )
    assert tr.status_code == 200
    assert len(client.get("/api/showcase/runs").json()["runs"]) == 1

    old_cookie = client.cookies.get("showcase_session")
    reset = client.post("/api/showcase/session/reset")
    assert reset.status_code == 200
    assert reset.json() == {"ok": True, "session_reset": True}
    new_cookie = client.cookies.get("showcase_session")
    assert new_cookie and new_cookie != old_cookie
    assert client.get("/api/showcase/runs").json()["runs"] == []


def test_exhibition_everyday_presets_and_run_previews() -> None:
    """QA-03 & QA-13.3 회귀: 일상 전시 프리셋 4종 노출 및 실행 기록 preview/결합 모델명 저장."""
    client = TestClient(showcase_app)
    presets = client.get("/api/showcase/presets").json()["presets"]
    for key in (
        "exhibition_meeting",
        "exhibition_inefficient",
        "exhibition_qa_corpus",
        "exhibition_assist",
    ):
        assert key in presets

    # 전시용 비효율 회의 프리셋에서 실제 2인 겹침·반복·편중·미응답 질문이 모두 탐지됨
    ineff = client.post(
        "/api/showcase/analyze/inefficiency",
        json={"utterances": presets["exhibition_inefficient"]["utterances"], "use_semantic": True},
    )
    assert ineff.status_code == 200
    kinds = {s["kind"] for s in ineff.json()["signals"]}
    assert {"repetition", "overlap_spike", "monologue", "unanswered_question"}.issubset(kinds)

    # Q&A 실행 후 runs 목록에 preview 질문 텍스트가 포함된다
    qa = client.post(
        "/api/showcase/search/ask",
        json={
            "question": "기여도 화면에 순위표를 안 넣는 원칙은 무엇인가요?",
            "corpus": presets["exhibition_qa_corpus"]["corpus"],
            "use_llm": False,
        },
    )
    assert qa.status_code == 200
    runs = client.get("/api/showcase/runs").json()["runs"]
    assert runs[0]["preview"] and "순위표" in runs[0]["preview"]


def test_showcase_sample_catalog_and_custom_meeting_tts_isolation() -> None:
    """샘플 카탈로그·WAV 다운로드 및 임의 회의 녹음(WAV) 합성 + 세션 IDOR 격리 회귀."""
    c_a = TestClient(showcase_app)
    c_b = TestClient(showcase_app)

    presets = c_a.get("/api/showcase/presets").json()
    catalog = presets["sample_audio_catalog"]
    assert len(catalog) >= 1
    first = catalog[0]
    assert first["title"] and first["audio_url"] and first["download_url"]

    dl = c_a.get(first["download_url"])
    assert dl.status_code == 200
    assert dl.content[:4] == b"RIFF"
    assert "attachment" in dl.headers.get("content-disposition", "")

    # 임의 3인 회의 대본 → WAV 합성
    synth_r = c_a.post(
        "/api/showcase/tts/meeting",
        json={
            "utterances": [
                {"speaker": "김민수", "text": "발표 자료는 금요일까지 확정하기로 결정했습니다."},
                {"speaker": "이하늘", "text": "제가 수요일까지 포스터 시안을 정리하겠습니다."},
                {"speaker": "박서연", "text": "그럼 저는 리허설 일정을 잡겠습니다."},
            ],
            "filename_hint": "univ_demo.wav",
        },
    )
    assert synth_r.status_code == 200
    sbody = synth_r.json()
    audio_id = sbody["audio_id"]
    assert sbody["speaker_count"] == 3
    assert sbody["duration_sec"] > 0
    assert sbody["filename"] == "univ_demo.wav"

    # 세션 A 는 스트리밍·다운로드·STT 파이프라인 연동 모두 성공
    wav_get = c_a.get(sbody["audio_url"])
    assert wav_get.status_code == 200
    assert wav_get.content[:4] == b"RIFF"
    wav_dl = c_a.get(sbody["download_url"])
    assert wav_dl.status_code == 200
    assert "attachment" in wav_dl.headers.get("content-disposition", "")

    stt_r = c_a.post(
        "/api/showcase/stt/file",
        data={"synth_audio_id": audio_id, "engine": "fake", "language": "ko", "diarize": "true"},
    )
    assert stt_r.status_code == 200
    assert len(stt_r.json()["segments"]) >= 1

    # 세션 B 는 타 세션의 합성 WAV 다운로드·STT 접근 모두 404 차단 (IDOR 격리)
    assert c_b.get(sbody["audio_url"]).status_code == 404
    assert (
        c_b.post(
            "/api/showcase/stt/file",
            data={"synth_audio_id": audio_id, "engine": "fake", "language": "ko"},
        ).status_code
        == 404
    )
    # 경로 순회 시도도 404 차단
    assert (
        c_a.post(
            "/api/showcase/stt/file",
            data={"synth_audio_id": "../../etc/passwd", "engine": "fake"},
        ).status_code
        == 404
    )


def test_favicon_and_synth_emoji_guard_and_preview_ellipsis() -> None:
    """원격 QA 회귀(D-05, D-07, D-09, D-10): favicon 200 · 이모지 전용 400 차단 · 말줄임표."""
    from showcase.backend.app import app

    client = TestClient(app)

    # D-05: 초기 진입 /favicon.ico 404 콘솔 오류 방지
    fav = client.get("/favicon.ico")
    assert fav.status_code == 200
    assert "svg" in fav.headers.get("content-type", "")

    # D-09: 이모지·기호·자음만 입력 시 TTS 전 400 으로 즉시 차단
    bad_synth = client.post(
        "/api/showcase/tts/meeting",
        json={"utterances": [{"speaker": "참여자 1", "text": "🔥🚀ㅋㅋ!!!"}]},
    )
    assert bad_synth.status_code == 400
    assert "이모지" in bad_synth.json()["detail"]

    # D-07: 긴 입력 preview 절단 시 말줄임표('…') 부여
    long_text = (
        "이번 전시회 부스 발표 순서는 체험 시연을 먼저 보여주고 "
        "마지막에 질의응답을 받기로 결정했습니다 매우 긴 문장입니다."
    )
    r = client.post(
        "/api/showcase/analyze/utterance-types",
        json={"utterances": [{"id": 1, "speaker": "발언자 1", "text": long_text}], "mode": "rules"},
    )
    assert r.status_code == 200
    runs = client.get("/api/showcase/runs").json()["runs"]
    assert any((run.get("preview") or "").endswith("…") for run in runs)
