"""오프라인 단일 기기 녹음(`capture_mode='single'`) 익명 화자 분리(`사람 1`, `사람 2`…)
및 온라인 멀티트랙(`capture_mode='multitrack'`) 화자 분리 생략 검증.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from teamflow.config import Settings, get_settings
from teamflow.db import models as m
from teamflow.db import session as db_session
from teamflow.meeting.resolve import TeamMemberName
from teamflow.meeting.schema import MeetingAnalysis
from teamflow.pipeline.diarize import AcousticTurnDiarizer
from teamflow.pipeline.meeting_pipeline import Stage, process_meeting
from teamflow.pipeline.steps import LoadedTrack

from .conftest import login_as


@pytest.fixture
def engine(tmp_path: Path):
    eng = create_engine(f"sqlite:///{tmp_path / 'offline_diar.db'}")
    m.Base.metadata.create_all(eng)
    db_session.configure(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def client(engine, tmp_path: Path) -> Iterator[TestClient]:
    from teamflow.api.main import app

    app.dependency_overrides[get_settings] = lambda: Settings(
        environment="test",
        github_webhook_secret="test-secret",
        database_url="sqlite://",
        audio_storage_root=tmp_path / "audio",
    )
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


class _StubLoader:
    def __init__(self, tracks: list[LoadedTrack]) -> None:
        self._tracks = tracks

    def load(self, meeting_id: int) -> list[LoadedTrack]:
        return self._tracks


class _StubTranscriber:
    def __init__(self, lines: list[tuple[int, int, str, float]]) -> None:
        self._lines = lines

    def transcribe(self, samples: np.ndarray, sample_rate: int, *, language: str = "ko"):
        return list(self._lines)


class _StubDiarizer:
    def __init__(self, spans: list[tuple[int, int, int]]) -> None:
        self.called = 0
        self._spans = spans

    def diarize(self, samples: np.ndarray, sample_rate: int, *, num_speakers: int | None = None):
        self.called += 1
        return list(self._spans)


class _RecordingAnalyzer:
    def __init__(self) -> None:
        self.seen_utterances: list[tuple[int, str, str]] = []

    def analyze(self, utterances, *, prior_decisions=None, open_tasks=None):
        self.seen_utterances = list(utterances)
        return MeetingAnalysis(summary="요약", decisions=[], tasks=[])


def test_multitrack_never_runs_diarizer_and_attributes_by_track():
    sr = 16_000
    rng = np.random.default_rng(42)
    n = sr * 2
    x = rng.standard_normal(n)
    spec = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(n, 1 / sr)
    spec[(freqs < 300) | (freqs > 3400)] = 0
    band = np.fft.irfft(spec, n=n)
    t = np.arange(n) / sr
    sig = band * 0.5 * (1 + np.sin(2 * np.pi * 4.0 * t))
    wave_a = (sig / np.max(np.abs(sig)) * 0.5).astype(np.float32)
    wave_b = (rng.standard_normal(n) * 0.001).astype(np.float32)
    diarizer = _StubDiarizer([(0, 2000, 0)])
    analyzer = _RecordingAnalyzer()

    result = process_meeting(
        1,
        loader=_StubLoader(
            [
                LoadedTrack(track_id=10, user_id=7, samples=wave_a, sample_rate=sr),
                LoadedTrack(track_id=11, user_id=8, samples=wave_b, sample_rate=sr),
            ]
        ),
        transcriber=_StubTranscriber([(100, 1500, "API는 제가 맡겠습니다", 0.95)]),
        analyzer=analyzer,
        members=[
            TeamMemberName(user_id=7, name="김민수"),
            TeamMemberName(user_id=8, name="이하늘"),
        ],
        meeting_date=date(2026, 12, 1),
        capture_mode="multitrack",
        diarizer=diarizer,
    )

    assert result.stage == Stage.DONE, result.error
    assert diarizer.called == 0
    assert len(result.segments) == 1
    seg = result.segments[0]
    assert seg.user_id == 7
    assert seg.speaker_source == "track"
    assert seg.speaker_label is None
    assert analyzer.seen_utterances == [(1, "김민수", "API는 제가 맡겠습니다")]


def test_single_offline_mode_labels_anonymous_people_without_voiceprint():
    sr = 16_000
    wave = np.zeros(sr * 6, dtype=np.float32)
    diarizer = _StubDiarizer([(0, 2000, 5), (2100, 4000, 2), (4100, 5800, 5)])
    analyzer = _RecordingAnalyzer()

    result = process_meeting(
        2,
        loader=_StubLoader([LoadedTrack(track_id=20, user_id=1, samples=wave, sample_rate=sr)]),
        transcriber=_StubTranscriber(
            [
                (100, 1800, "오늘 오프라인 회의 시작합시다", 0.92),
                (2200, 3800, "저는 디자인 시안을 정리해 왔어요", 0.91),
                (4200, 5600, "좋습니다 그럼 일정부터 맞추죠", 0.93),
            ]
        ),
        analyzer=analyzer,
        members=[TeamMemberName(user_id=1, name="김민수")],
        meeting_date=date(2026, 12, 1),
        capture_mode="single",
        diarizer=diarizer,
    )

    assert result.stage == Stage.DONE, result.error
    assert diarizer.called == 1
    assert [(s.user_id, s.speaker_source, s.speaker_label) for s in result.segments] == [
        (None, "diarization", "사람 1"),
        (None, "diarization", "사람 2"),
        (None, "diarization", "사람 1"),
    ]
    assert analyzer.seen_utterances == [
        (1, "사람 1", "오늘 오프라인 회의 시작합시다"),
        (2, "사람 2", "저는 디자인 시안을 정리해 왔어요"),
        (3, "사람 1", "좋습니다 그럼 일정부터 맞추죠"),
    ]


def test_acoustic_turn_diarizer_separates_distinct_voices():
    sr = 16_000
    t1 = np.linspace(0, 1.0, sr, endpoint=False, dtype=np.float32)
    silence = np.zeros(int(sr * 0.7), dtype=np.float32)
    low_voice = (0.3 * np.sin(2 * np.pi * 160 * t1) + 0.15 * np.sin(2 * np.pi * 320 * t1)).astype(
        np.float32
    )
    high_voice = (
        0.3 * np.sin(2 * np.pi * 650 * t1) + 0.2 * np.sin(2 * np.pi * 1950 * t1)
    ).astype(np.float32)
    audio = np.concatenate([low_voice, silence, high_voice, silence, low_voice])

    spans = AcousticTurnDiarizer().diarize(audio, sr)
    assert len(spans) == 3
    assert spans[0][2] != spans[1][2]
    assert spans[0][2] == spans[2][2]


def test_patch_utterance_speaker_apply_to_label_batches_offline_speaker(
    client: TestClient, engine
):
    with db_session.session_scope() as db:
        u1 = m.User(email="a@example.com", name="김민수", password_hash="x")
        u2 = m.User(email="b@example.com", name="이하늘", password_hash="x")
        db.add_all([u1, u2])
        db.flush()
        proj = m.Project(title="오프라인 테스트")
        db.add(proj)
        db.flush()
        db.add_all(
            [
                m.Member(project_id=proj.id, user_id=u1.id),
                m.Member(project_id=proj.id, user_id=u2.id),
            ]
        )
        mtg = m.Meeting(
            project_id=proj.id,
            title="대면 회의",
            capture_mode="single",
            status="needs_review",
            started_by=u1.id,
        )
        db.add(mtg)
        db.flush()
        ut1 = m.Utterance(
            meeting_id=mtg.id,
            speaker_id=None,
            speaker_label="사람 1",
            start_ms=0,
            end_ms=2000,
            text="첫 발언입니다",
            speaker_source="diarization",
        )
        ut2 = m.Utterance(
            meeting_id=mtg.id,
            speaker_id=None,
            speaker_label="사람 2",
            start_ms=2500,
            end_ms=4000,
            text="둘째 발언입니다",
            speaker_source="diarization",
        )
        ut3 = m.Utterance(
            meeting_id=mtg.id,
            speaker_id=None,
            speaker_label="사람 1",
            start_ms=4500,
            end_ms=6000,
            text="다시 사람 1입니다",
            speaker_source="diarization",
        )
        db.add_all([ut1, ut2, ut3])
        db.flush()
        mid, u1_id, u2_id, ut1_id = mtg.id, u1.id, u2.id, ut1.id

    login_as(client, u1_id)

    tl = client.get(f"/api/meetings/{mid}/timeline").json()
    assert [(u["speaker_name"], u["speaker_label"]) for u in tl["utterances"]] == [
        ("사람 1", "사람 1"),
        ("사람 2", "사람 2"),
        ("사람 1", "사람 1"),
    ]

    res = client.patch(
        f"/api/meetings/{mid}/utterances/{ut1_id}",
        json={"speaker_id": u2_id, "apply_to_label": True},
    )
    assert res.status_code == 200
    assert res.json()["speaker_name"] == "이하늘"

    tl_after = client.get(f"/api/meetings/{mid}/timeline").json()
    assert [
        (u["speaker_id"], u["speaker_name"], u["speaker_source"]) for u in tl_after["utterances"]
    ] == [
        (u2_id, "이하늘", "manual"),
        (None, "사람 2", "diarization"),
        (u2_id, "이하늘", "manual"),
    ]
