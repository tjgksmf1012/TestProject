"""회의 처리 파이프라인 오케스트레이션.

docs/03-시스템-아키텍처.md §3

    [회의 업로드/종료]
      ├─(CPU) 오디오 로드 · 트랙 정렬 · 주화자 판정 · 누출 제거
      ├─(GPU) ASR + 타임스탬프
      ├─(CPU) 발화 단위 결합
      ├─(GPU/CPU) LLM: 요약 · 결정 · 업무 후보
      └─→ [사람 확인 화면] → 승인된 것만 칸반에 등록

이 모듈은 **단계를 주입받는다.** 실제 모델 없이 오케스트레이션을 검증하기 위해서다.
진행률 보고, GPU 락 사용, 실패 격리, 멱등성은 GPU 없이도 테스트해야 하는 것들이다.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date

from teamflow.audio import multitrack as mt
from teamflow.db import vocab
from teamflow.jobs.gpu_lock import GpuBusy, GpuLease, GpuLeaseLost, LockBackend, gpu_lease
from teamflow.meeting.resolve import TeamMemberName
from teamflow.meeting.schema import format_transcript
from teamflow.meeting.validation import ValidationResult, validate_analysis
from teamflow.pipeline.steps import (
    AudioLoader,
    Diarizer,
    LoadedTrack,
    MeetingAnalyzer,
    NullProgress,
    ProgressReporter,
    TranscribedSegment,
    Transcriber,
)

logger = logging.getLogger(__name__)


class Stage:
    LOAD = "load"
    ALIGN = "align"
    TRANSCRIBE = "transcribe"
    ANALYZE = "analyze"
    VALIDATE = "validate"
    DONE = "done"
    FAILED = "failed"


# 각 단계의 **시작** 진행률. 상한이 아니다.
#
# 초기 구현은 상한으로 뒀다가 진행률이 80 → 15 → 47 로 역행했다.
# ASR 단계에 진입하면서 80을 보고한 뒤, 트랙별 세부 진행률이 15부터
# 다시 올라갔기 때문이다. 사용자 화면에서는 막대가 튀어 보인다.
#
# ASR이 압도적으로 오래 걸리므로 15~80 구간을 통째로 배정한다.
_STAGE_START = {
    Stage.LOAD: 0,
    Stage.ALIGN: 5,
    Stage.TRANSCRIBE: 15,
    Stage.ANALYZE: 80,
    Stage.VALIDATE: 95,
    Stage.DONE: 100,
}


@dataclass
class PipelineResult:
    meeting_id: int
    stage: str
    segments: list[TranscribedSegment] = field(default_factory=list)
    validation: ValidationResult | None = None
    track_stats: list[mt.TrackStats] = field(default_factory=list)
    alignment: list[mt.TrackOffset] = field(default_factory=list)
    # 로더가 준 순서 그대로의 track_id. `alignment` 와 `track_stats` 는
    # **번째**로 트랙을 가리키므로(TrackOffset.track_index), 이게 없으면
    # 결과를 DB 행에 되돌려 붙일 수 없다. 실제로 그래서 못 붙이고 있었다.
    track_ids: list[int] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.stage == Stage.DONE and self.error is None

    @property
    def speaker_certainty(self) -> float:
        """화자가 확정된 발화 비율. 신뢰도 계산의 입력이 된다."""
        if not self.segments:
            return 0.0
        # ⚠️ 무엇이 확정인가는 `db/vocab.CERTAIN` 이 정합니다. 예전에는 이
        #    튜플이 `scoring_service` 에도 똑같이 적혀 있었습니다 — 같은
        #    판단이 두 곳에 있으면 반드시 갈라집니다.
        certain = sum(1 for s in self.segments if s.speaker_source in vocab.CERTAIN)
        return certain / len(self.segments)


def process_meeting(
    meeting_id: int,
    *,
    loader: AudioLoader,
    transcriber: Transcriber,
    analyzer: MeetingAnalyzer,
    members: list[TeamMemberName],
    meeting_date: date,
    capture_mode: str = "multitrack",
    diarizer: Diarizer | None = None,
    lock_backend: LockBackend | None = None,
    progress: ProgressReporter | None = None,
    prior_decisions: list[str] | None = None,
    open_tasks: list[str] | None = None,
    existing_task_titles: list[str] | None = None,
    gpu_ttl: int = 1800,
) -> PipelineResult:
    """회의 하나를 끝까지 처리한다.

    - `capture_mode == "multitrack"` (온라인 통화·각자 기기): 참여자 트랙이 곧
      화자이므로 목소리 분석(화자 분리)을 하지 않고 `speaker_source="track"` 으로
      확정 기록한다.
    - `capture_mode == "single"` (오프라인 대면·기기 1대): 한 기기에 섞여 녹음된
      음성을 화자 분리로 `사람 1`, `사람 2`… 익명 라벨로 분류(`speaker_source="diarization"`)
      하여 정리한다. 개인 성문은 저장하지 않는다.

    GPU 단계는 배타 락 안에서 돈다. 락을 못 잡으면 `GpuBusy` 를 그대로 올려
    호출자(Celery 태스크)가 큐로 되돌리게 한다 — 워커 안에서 대기하면
    슬롯을 붙잡고 있게 되어 더 나쁘다.
    """
    reporter = progress or NullProgress()
    result = PipelineResult(meeting_id=meeting_id, stage=Stage.LOAD)

    def step(stage: str, detail: str = "") -> None:
        result.stage = stage
        reporter.report(meeting_id, stage, _STAGE_START.get(stage, 0), detail)

    try:
        # ── 1. 로드 (CPU) ──────────────────────────────────
        step(Stage.LOAD)
        tracks = loader.load(meeting_id)
        if not tracks:
            result.stage = Stage.FAILED
            result.error = "오디오 트랙이 없습니다"
            reporter.report(meeting_id, Stage.FAILED, 0, result.error)
            return result
        result.track_ids = [t.track_id for t in tracks]

        # ── 2 & 3. 정렬/화자 분리 · ASR ────────────────────
        raw_direct = (
            all(t.raw_audio_bytes is not None for t in tracks)
            and hasattr(transcriber, "transcribe_raw")
        )
        if capture_mode == "single":
            step(Stage.ALIGN, "오프라인 단일 녹음 화자 분리 준비")
            room_track = tracks[0]
            step(Stage.TRANSCRIBE)
            if raw_direct:
                result.segments = _transcribe_raw_single_track(
                    room_track, transcriber, reporter, meeting_id
                )
            elif lock_backend is not None:
                with gpu_lease(lock_backend, job_id=f"meeting:{meeting_id}", ttl=gpu_ttl) as lease:
                    result.segments = _transcribe_single_track(
                        room_track, transcriber, diarizer, reporter, meeting_id, lease=lease
                    )
                    if not lease.extend():
                        raise GpuLeaseLost(f"meeting:{meeting_id}")
            else:
                result.segments = _transcribe_single_track(
                    room_track, transcriber, diarizer, reporter, meeting_id
                )
        elif raw_direct:
            step(Stage.ALIGN, f"서버리스 원시 트랙 {len(tracks)}개")
            result.alignment = [
                mt.TrackOffset(
                    track_index=idx,
                    offset_sec=max(0.0, float(t.started_at_offset_sec)),
                    confidence=1.0,
                    method="server_timestamp",
                )
                for idx, t in enumerate(tracks)
            ]
            step(Stage.TRANSCRIBE)
            result.segments = _transcribe_raw_tracks(
                tracks, transcriber, reporter, meeting_id
            )
        else:
            step(Stage.ALIGN, f"트랙 {len(tracks)}개")
            aligned, analysis, offsets = _align_and_analyze(tracks)
            result.alignment = offsets
            result.track_stats = mt.track_stats(analysis, len(tracks))

            step(Stage.TRANSCRIBE)
            if lock_backend is not None:
                with gpu_lease(lock_backend, job_id=f"meeting:{meeting_id}", ttl=gpu_ttl) as lease:
                    result.segments = _transcribe_tracks(
                        tracks, aligned, analysis, transcriber, reporter, meeting_id, lease=lease
                    )
                    # ⚠️ 여기서 **한 번 더** 확인한다. 트랙 하나가 통째로 TTL 보다
                    # 길면 트랙 머리의 갱신도 늦으므로, ASR 이 끝난 시점에 리스가
                    # 아직 내 것인지 물어본다. 아니면 이 결과는 GPU 를 둘이 나눠
                    # 쓰며 만든 것이라 믿을 수 없다.
                    if not lease.extend():
                        raise GpuLeaseLost(f"meeting:{meeting_id}")
            else:
                result.segments = _transcribe_tracks(
                    tracks, aligned, analysis, transcriber, reporter, meeting_id
                )

        if not result.segments:
            result.stage = Stage.FAILED
            result.error = "인식된 발화가 없습니다"
            reporter.report(meeting_id, Stage.FAILED, 0, result.error)
            return result

        # ── 4. LLM 분석 ───────────────────────────────────
        step(Stage.ANALYZE, f"발화 {len(result.segments)}개")
        by_user = {m.user_id: m.name for m in members}
        utterances = [
            (index, _speaker_display(seg, by_user), seg.text)
            for index, seg in enumerate(result.segments, start=1)
        ]
        analysis_out = analyzer.analyze(
            utterances, prior_decisions=prior_decisions, open_tasks=open_tasks
        )

        # ── 5. 검증 (환각 방어) ────────────────────────────
        step(Stage.VALIDATE)
        result.validation = validate_analysis(
            analysis_out,
            known_utterance_ids=set(range(1, len(result.segments) + 1)),
            members=members,
            meeting_date=meeting_date,
            existing_task_titles=existing_task_titles,
            utterance_texts={i: segment.text for i, segment in enumerate(result.segments, start=1)},
        )
        if result.validation.rejection_rate > 0.5:
            logger.warning(
                "meeting=%s 폐기율이 높습니다 (%.0f%%). 모델·프롬프트 점검이 필요합니다.",
                meeting_id,
                result.validation.rejection_rate * 100,
            )

        step(Stage.DONE)
        return result

    except GpuBusy:
        # 큐로 되돌린다. 워커 안에서 대기하지 않는다.
        raise
    except Exception as exc:
        logger.exception("meeting=%s 처리 실패", meeting_id)
        result.stage = Stage.FAILED
        result.error = str(exc)
        # ⚠️ **예외 원문을 진행률에 싣지 않습니다** (결함 106). 이 값은
        # 화면으로 그대로 나갑니다 — 한글 화면에 `KeyError: 'samples'` 가
        # 뜨면 사람은 아무것도 못 얻습니다(결함 78·86 과 같은 부류).
        # 원문은 바로 위 `logger.exception` 이 스택까지 남깁니다.
        reporter.report(meeting_id, Stage.FAILED, 0)
        return result


def _align_and_analyze(
    tracks: list[LoadedTrack],
) -> tuple[list, mt.TrackAnalysis, list[mt.TrackOffset]]:
    sample_rate = tracks[0].sample_rate
    signals = [t.samples for t in tracks]

    offsets = mt.estimate_offsets(
        signals,
        sample_rate=sample_rate,
        server_offsets_sec=[t.started_at_offset_sec for t in tracks],
    )
    aligned = mt.apply_offsets(signals, offsets, sample_rate=sample_rate)
    analysis = mt.analyze_tracks(aligned, sample_rate=sample_rate)
    cleaned = mt.suppress_crosstalk(aligned, analysis, sample_rate=sample_rate)
    return cleaned, analysis, offsets


def _transcribe_tracks(
    tracks: list[LoadedTrack],
    cleaned: list,
    analysis: mt.TrackAnalysis,
    transcriber: Transcriber,
    reporter: ProgressReporter,
    meeting_id: int,
    *,
    lease: GpuLease | None = None,
) -> list[TranscribedSegment]:
    """트랙별로 ASR을 돌리고 시간순으로 합친다.

    누출을 제거한 신호를 넣기 때문에 같은 발언이 여러 트랙에서
    중복 인식되지 않는다.

    ## ⚠️ 리스는 여기서 갱신한다

    예전에는 `with` 블록 **끝**에서 `lease.extend()` 를 한 번 불렀습니다.
    그 다음 줄이 `release()` 라 아무 효과가 없었습니다 — 갱신하고 바로
    놓아 준 셈입니다.

    1시간 회의의 ASR 은 TTL(기본 30분)을 넘깁니다. 그러면 만료된 락을
    다른 워커가 잡고, 같은 GPU 에 모델이 둘 올라가 CUDA OOM 으로 **두 회의가
    같이 죽습니다.** 그런데 파이프라인은 예외 없이 `done` 을 돌려줍니다.

    `transcribe` 는 리스트를 돌려주는 한 번의 호출이라 그 안에는 끼어들
    지점이 없습니다. 그래서 **트랙 머리마다** 갱신합니다.
    """
    sample_rate = tracks[0].sample_rate
    segments: list[TranscribedSegment] = []

    overlap_spans = [
        (s.start_ms, s.end_ms) for s in analysis.segments if s.is_overlap
    ]

    for index, (track, signal) in enumerate(zip(tracks, cleaned, strict=True)):
        # 분기보다 먼저 둔다 — "매 바퀴 갱신" 이 조건 없는 규칙이어야
        # 나중에 분기가 하나 더 늘어도 갱신이 빠지지 않는다.
        # (건너뛰는 데는 시간이 안 걸리므로 순서 자체는 지금 무해하다.)
        if lease is not None and not lease.extend():
            raise GpuLeaseLost(f"meeting:{meeting_id}")

        # 이 트랙 주인이 실제로 말한 구간이 없으면 ASR을 돌리지 않는다.
        # 무음에 ASR을 돌리면 환청(hallucinated transcript)이 나온다.
        if analysis.speaking_ms(index) <= 0:
            continue

        base = _STAGE_START[Stage.TRANSCRIBE]
        span = _STAGE_START[Stage.ANALYZE] - base
        percent = base + int(span * index / max(1, len(tracks)))
        reporter.report(
            meeting_id, Stage.TRANSCRIBE, percent, f"트랙 {index + 1}/{len(tracks)}"
        )

        for start_ms, end_ms, text, confidence in transcriber.transcribe(
            signal, sample_rate
        ):
            if not text.strip():
                continue
            segments.append(
                TranscribedSegment(
                    user_id=track.user_id,
                    track_id=track.track_id,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    text=text.strip(),
                    confidence=confidence,
                    is_overlap=_overlaps(start_ms, end_ms, overlap_spans),
                    speaker_source="track",
                )
            )

    segments.sort(key=lambda s: (s.start_ms, s.user_id or 0))
    return segments


def _transcribe_single_track(
    track: LoadedTrack,
    transcriber: Transcriber,
    diarizer: Diarizer | None,
    reporter: ProgressReporter,
    meeting_id: int,
    *,
    lease: GpuLease | None = None,
) -> list[TranscribedSegment]:
    """오프라인 단일 기기 녹음(single)을 화자 분리 + ASR 로 처리한다.

    누가 누군지 성문으로 추측하지 않고, 목소리 구간만 묶어
    등장 순서대로 `사람 1`, `사람 2`, `사람 3`… 라벨을 붙인다.
    """
    if lease is not None and not lease.extend():
        raise GpuLeaseLost(f"meeting:{meeting_id}")

    reporter.report(
        meeting_id,
        Stage.TRANSCRIBE,
        _STAGE_START[Stage.TRANSCRIBE],
        "오프라인 화자 분류 중",
    )
    if diarizer is None:
        from teamflow.pipeline.diarize import AcousticTurnDiarizer

        diarizer = AcousticTurnDiarizer()

    try:
        diar_spans = diarizer.diarize(track.samples, track.sample_rate)
    except Exception:
        logger.warning("주 화자 분리기 실패 — 경량 음향 화자 분리기로 폴백합니다.", exc_info=True)
        from teamflow.pipeline.diarize import AcousticTurnDiarizer

        diar_spans = AcousticTurnDiarizer().diarize(track.samples, track.sample_rate)

    if lease is not None and not lease.extend():
        raise GpuLeaseLost(f"meeting:{meeting_id}")

    reporter.report(meeting_id, Stage.TRANSCRIBE, 45, "대화 내용 전사 중")
    raw_segments = transcriber.transcribe(track.samples, track.sample_rate)
    if not raw_segments:
        return []

    rank_by_speaker: dict[int, int] = {}
    segments: list[TranscribedSegment] = []

    for start_ms, end_ms, text, confidence in raw_segments:
        cleaned_text = text.strip()
        if not cleaned_text:
            continue
        speaker_idx = _pick_diarized_speaker(start_ms, end_ms, diar_spans)
        if speaker_idx not in rank_by_speaker:
            rank_by_speaker[speaker_idx] = len(rank_by_speaker) + 1
        label = f"사람 {rank_by_speaker[speaker_idx]}"
        segments.append(
            TranscribedSegment(
                user_id=None,
                track_id=track.track_id,
                start_ms=start_ms,
                end_ms=end_ms,
                text=cleaned_text,
                confidence=confidence,
                is_overlap=False,
                speaker_source="diarization",
                speaker_label=label,
            )
        )

    segments.sort(key=lambda s: (s.start_ms, s.end_ms))
    return segments


def _transcribe_raw_tracks(
    tracks: list[LoadedTrack],
    transcriber: Transcriber,
    reporter: ProgressReporter,
    meeting_id: int,
) -> list[TranscribedSegment]:
    """`ffmpeg` 이 없는 서버리스 환경에서 트랙별 원시 오디오(WebM/Opus 등)를 직접 전사한다."""
    segments: list[TranscribedSegment] = []
    transcribe_raw = transcriber.transcribe_raw  # type: ignore[attr-defined]
    total = max(1, len(tracks))
    for index, track in enumerate(tracks):
        if not track.usable or not track.raw_audio_bytes:
            continue
        pct = _STAGE_START[Stage.TRANSCRIBE] + int((index / total) * 65)
        reporter.report(meeting_id, Stage.TRANSCRIBE, pct, f"트랙 {index + 1}/{total}")
        offset_ms = max(0, round(track.started_at_offset_sec * 1000))
        raw_segments = transcribe_raw(
            track.raw_audio_bytes,
            mime_type=track.raw_audio_mime,
            raw_chunks=track.raw_audio_chunks,
            chunk_offsets_ms=track.raw_chunk_offsets_ms,
            duration_ms_hint=track.duration_ms or max(5_000, len(track.raw_audio_chunks) * 5_000),
        )
        for start_ms, end_ms, text, confidence in raw_segments:
            cleaned = text.strip()
            if not cleaned:
                continue
            segments.append(
                TranscribedSegment(
                    user_id=track.user_id,
                    track_id=track.track_id,
                    start_ms=offset_ms + start_ms,
                    end_ms=offset_ms + end_ms,
                    text=cleaned,
                    confidence=confidence,
                    is_overlap=False,
                    speaker_source="track",
                    speaker_label=None,
                )
            )
    segments.sort(key=lambda s: (s.start_ms, s.end_ms))
    return segments


def _transcribe_raw_single_track(
    track: LoadedTrack,
    transcriber: Transcriber,
    reporter: ProgressReporter,
    meeting_id: int,
) -> list[TranscribedSegment]:
    """`ffmpeg` 이 없는 서버리스 환경의 오프라인 단일 기기 녹음 전사."""
    if not track.usable or not track.raw_audio_bytes:
        return []
    reporter.report(meeting_id, Stage.TRANSCRIBE, 45, "대화 내용 전사 중")
    transcribe_raw = transcriber.transcribe_raw  # type: ignore[attr-defined]
    raw_segments = transcribe_raw(
        track.raw_audio_bytes,
        mime_type=track.raw_audio_mime,
        raw_chunks=track.raw_audio_chunks,
    )
    segments: list[TranscribedSegment] = []
    for start_ms, end_ms, text, confidence in raw_segments:
        cleaned = text.strip()
        if not cleaned:
            continue
        segments.append(
            TranscribedSegment(
                user_id=None,
                track_id=track.track_id,
                start_ms=start_ms,
                end_ms=end_ms,
                text=cleaned,
                confidence=confidence,
                is_overlap=False,
                speaker_source="diarization",
                speaker_label="사람 1",
            )
        )
    segments.sort(key=lambda s: (s.start_ms, s.end_ms))
    return segments


def _pick_diarized_speaker(
    start_ms: int, end_ms: int, diar_spans: list[tuple[int, int, int]]
) -> int:
    """전사 구간과 가장 많이 겹치는(또는 가장 가까운) 화자 분리 인덱스를 고른다."""
    if not diar_spans:
        return 0
    overlap_by_speaker: dict[int, int] = {}
    for d_start, d_end, spk in diar_spans:
        ov = min(end_ms, d_end) - max(start_ms, d_start)
        if ov > 0:
            overlap_by_speaker[spk] = overlap_by_speaker.get(spk, 0) + ov
    if overlap_by_speaker:
        return max(overlap_by_speaker.items(), key=lambda kv: kv[1])[0]

    mid = (start_ms + end_ms) // 2
    nearest = min(
        diar_spans,
        key=lambda sp: min(abs(mid - sp[0]), abs(mid - sp[1])),
    )
    return nearest[2]


def _speaker_display(seg: TranscribedSegment, by_user: dict[int, str]) -> str:
    if seg.user_id is not None:
        return by_user.get(seg.user_id, f"화자{seg.user_id}")
    if seg.speaker_label:
        return seg.speaker_label
    return "사람 1"


def _overlaps(start_ms: int, end_ms: int, spans: list[tuple[int, int]]) -> bool:
    return any(start_ms < span_end and end_ms > span_start for span_start, span_end in spans)


def transcript_text(segments: list[TranscribedSegment], members: list[TeamMemberName]) -> str:
    """LLM 입력용 전사 텍스트. 발화 ID가 앞에 붙는다."""
    by_user = {m.user_id: m.name for m in members}
    return format_transcript(
        [
            (index, _speaker_display(seg, by_user), seg.text)
            for index, seg in enumerate(segments, start=1)
        ]
    )
