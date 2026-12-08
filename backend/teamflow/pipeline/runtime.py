"""실행 환경에 맞는 파이프라인 단계 구현을 고른다.

Qwen3-ASR·Transformers LLM·FFmpeg 구현과 시연용 fake 구현을 설정으로
구분합니다. 실환경 검증 범위는 docs/27에 기록합니다.
"""

from __future__ import annotations

import logging
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np
from sqlalchemy import select

from teamflow.audio import assembly, decode
from teamflow.audio.chunk_store import ChunkStore
from teamflow.config import Settings
from teamflow.db import models as m
from teamflow.db.session import session_scope
from teamflow.pipeline.steps import LoadedTrack
from teamflow.services import recording_service

logger = logging.getLogger(__name__)

TARGET_SAMPLE_RATE = 16_000


@dataclass
class FileSystemAudioLoader:
    """로컬 파일시스템에서 트랙을 읽는다.

    제안서 9장은 MinIO를 썼으나 2026-04 아카이브되어 파일시스템을 쓴다
    (docs/11 §2). 오디오는 별도 볼륨·별도 암호화 키로 분리 보관한다 (docs/07 P4).
    """

    storage_root: Path

    def load(self, meeting_id: int) -> list[LoadedTrack]:
        with session_scope() as session:
            rows = session.execute(
                select(m.MeetingTrack, m.AudioAsset)
                .join(m.AudioAsset, m.AudioAsset.track_id == m.MeetingTrack.id)
                .where(
                    m.MeetingTrack.meeting_id == meeting_id,
                    m.AudioAsset.kind == "raw",
                    m.AudioAsset.deleted_at.is_(None),
                )
                .order_by(m.MeetingTrack.id)
            ).all()

            if not rows:
                return []

            earliest = min(track.started_at for track, _ in rows)
            loaded: list[LoadedTrack] = []
            for track, asset in rows:
                path = self._safe_path(asset.storage_key)
                if path is None or not path.exists():
                    logger.warning("트랙 %s 파일 없음: %s", track.id, asset.storage_key)
                    continue
                samples, sample_rate = read_wav(path)
                loaded.append(
                    LoadedTrack(
                        track_id=track.id,
                        user_id=track.user_id,
                        samples=samples,
                        sample_rate=sample_rate,
                        started_at_offset_sec=(track.started_at - earliest).total_seconds(),
                    )
                )
            return loaded

    def _safe_path(self, storage_key: str) -> Path | None:
        """저장 루트 밖의 경로는 거부한다.

        `storage_key` 는 DB에서 오므로 `../` 가 들어올 수 있다.
        읽기라도 경로 탈출은 임의 파일 노출이다.
        """
        try:
            target = (self.storage_root / storage_key).resolve()
        except OSError:
            return None
        if not target.is_relative_to(self.storage_root.resolve()):
            logger.error("저장 루트 밖의 경로 거부: %s", storage_key)
            return None
        return target


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    """WAV를 float32 모노로 읽는다.

    표준 라이브러리만 쓴다. opus/webm 은 ffmpeg 로 wav 변환 후 넣는다 —
    브라우저 MediaRecorder 는 보통 webm/opus 를 낸다.
    """
    with wave.open(str(path), "rb") as wav:
        n_channels = wav.getnchannels()
        sample_width = wav.getsampwidth()
        sample_rate = wav.getframerate()
        frames = wav.readframes(wav.getnframes())

    dtype = {1: np.int8, 2: np.int16, 4: np.int32}.get(sample_width)
    if dtype is None:
        raise ValueError(f"지원하지 않는 샘플 폭: {sample_width}")

    data = np.frombuffer(frames, dtype=dtype).astype(np.float32)
    data /= float(np.iinfo(dtype).max)

    if n_channels > 1:
        data = data.reshape(-1, n_channels).mean(axis=1)

    return data.astype(np.float32), sample_rate


class ChunkDecoder(Protocol):
    """청크 바이트 → PCM.

    실제 구현은 FFmpeg 호출이다 (webm/opus, mp4/aac → 16kHz 모노 float32).
    실제 구현은 audio/decode.py의 FfmpegChunkDecoder입니다.
    """

    def decode(self, data: bytes, *, target_sample_rate: int) -> np.ndarray: ...


@dataclass
class ChunkAudioLoader:
    """업로드된 청크에서 트랙을 복원한다. **멀티트랙(모드 A)의 기본 경로다.**

    `FileSystemAudioLoader` 와의 차이가 중요하다.

        [FileSystemAudioLoader]  트랙당 WAV 하나. 정렬은 track.started_at 차이로.
                                 → 폰이 중간에 멈췄으면 그 사실을 알 수 없다.

        [ChunkAudioLoader]       청크를 절대 시각에 배치하고 공백은 무음으로.
                                 → 모든 트랙이 같은 시간축. 길이도 같다.
                                 → GCC-PHAT 미세 정렬이 비로소 의미를 가진다.

    커버리지가 낮은 트랙도 **버리지 않고 usable=False 로 실어 보낸다.**
    빼버리면 그 사람이 목록에서 사라져 결국 "말을 안 한 사람"이 된다.
    0과 "측정 불가"는 다르고, 그 구분을 여기서 잃으면 복구할 수 없다.
    """

    store: ChunkStore
    decoder: ChunkDecoder
    timeslice_ms: int = 5_000
    sample_rate: int = TARGET_SAMPLE_RATE
    min_usable_coverage: float = recording_service.MIN_USABLE_COVERAGE

    def load(self, meeting_id: int) -> list[LoadedTrack]:
        with session_scope() as session:
            tracks = session.scalars(
                select(m.MeetingTrack)
                .where(m.MeetingTrack.meeting_id == meeting_id)
                .order_by(m.MeetingTrack.id)
            ).all()
            tracks = [t for t in tracks if t.ended_at is not None]
            if not tracks:
                return []

            earliest = min(t.started_at for t in tracks)
            loaded: list[LoadedTrack] = []
            for track in tracks:
                plan = recording_service.build_plan(session, track, timeslice_ms=self.timeslice_ms)
                decoded = self._decode_chunks(meeting_id, track.id, plan)
                samples = assembly.render(plan, decoded, sample_rate=self.sample_rate)
                decoded_ms = (
                    sum(
                        min(
                            len(decoded.get(p.seq, [])),
                            round(p.duration_ms * self.sample_rate / 1000),
                        )
                        for p in plan.placements
                    )
                    * 1000
                    / self.sample_rate
                )
                coverage = (
                    min(plan.coverage, decoded_ms / plan.duration_ms) if plan.duration_ms else 0
                )
                if coverage < self.min_usable_coverage:
                    track.status = "unusable"
                if decoded_ms + 100 < sum(p.duration_ms for p in plan.placements):
                    warning = {
                        "setting": "decode",
                        "severity": "warning",
                        "message": ("녹음 일부를 해석하지 못했습니다. "
                                    "원본과 전사 내용을 확인해 주세요"),
                    }
                    warnings = list(track.capture_warnings or [])
                    if warning not in warnings:
                        warnings.append(warning)
                    track.capture_warnings = warnings
                loaded.append(
                    LoadedTrack(
                        track_id=track.id,
                        user_id=track.user_id,
                        samples=samples,
                        sample_rate=self.sample_rate,
                        started_at_offset_sec=(track.started_at - earliest).total_seconds(),
                        coverage=coverage,
                        usable=coverage >= self.min_usable_coverage,
                    )
                )
            return loaded

    def _decode_chunks(
        self, meeting_id: int, track_id: int, plan: assembly.TrackPlan
    ) -> dict[int, np.ndarray]:
        decoded: dict[int, np.ndarray] = {}
        if isinstance(self.decoder, decode.FfmpegChunkDecoder):
            chunks = []
            for placement in plan.placements:
                try:
                    chunks.append((placement, self.store.read(meeting_id, track_id, placement.seq)))
                except (OSError, ValueError):
                    logger.warning(
                        "청크를 읽지 못했습니다 track=%s seq=%s", track_id, placement.seq
                    )
            return self.decoder.decode_chunks(chunks, target_sample_rate=self.sample_rate)
        for placement in plan.placements:
            try:
                raw = self.store.read(meeting_id, track_id, placement.seq)
                decoded[placement.seq] = self.decoder.decode(
                    raw, target_sample_rate=self.sample_rate
                )
            except (OSError, ValueError) as exc:
                # 청크 하나가 깨져도 나머지는 살린다. 그 자리는 무음이 되고,
                # 어디가 비었는지는 plan.gaps 가 아니라 여기 로그로 남는다.
                logger.warning("청크 디코딩 실패 track=%s seq=%s: %s", track_id, placement.seq, exc)
        return decoded


def build_loader(settings: Settings) -> FileSystemAudioLoader:
    return FileSystemAudioLoader(storage_root=settings.audio_storage_root)


def build_chunk_loader(settings: Settings) -> ChunkAudioLoader:
    """멀티트랙(모드 A) 기본 경로.

    ⚠️ ffmpeg 이 PATH 에 없으면 여기서 `DecoderUnavailable` 이 난다. 첫 청크에서
    터지는 것보다 시작할 때 알려주는 게 낫다 — 회의 하나를 다 처리하고 나서
    "디코딩 실패" 를 보는 것만큼 나쁜 게 없다.

    `DecodeError` 와 구분하는 게 중요하다. 그건 "이 청크의 바이트가 나쁘다"
    라서 로더가 잡아 무음으로 메우지만, 이건 설정 문제라 잡으면 안 된다 —
    잡으면 **모든 청크가 조용히 무음이 되고** 회의 전체가 "아무도 말하지
    않았다" 로 처리된다.
    `python3 scripts/check_env.py` 가 존재 여부를 확인해 준다.
    """
    return ChunkAudioLoader(
        store=ChunkStore(root=settings.audio_storage_root),
        decoder=decode.build_decoder(),
    )


class FallbackAudioLoader(FileSystemAudioLoader):
    """오프라인 단일 기기 녹음용 로더 (`FileSystemAudioLoader` 호환).

    브라우저 실시간 녹음으로 올라온 청크(`ChunkAudioLoader`)를 먼저 읽고,
    청크가 없으면 배치/테스트용 단일 WAV(`FileSystemAudioLoader`)로 폴백한다.
    """

    def __init__(self, primary: ChunkAudioLoader | None, storage_root: Path) -> None:
        super().__init__(storage_root=storage_root)
        self.primary = primary

    def load(self, meeting_id: int) -> list[LoadedTrack]:
        if self.primary is not None:
            tracks = self.primary.load(meeting_id)
            if tracks:
                return tracks
        return super().load(meeting_id)


@dataclass
class RawChunkAudioLoader:
    """`ffmpeg` 없이 원시 인코딩 청크를 그대로 읽는 로더.

    로컬 디코딩 대신 `ChunkStore` 에서 청크 바이트를 순서대로 읽어
    `LoadedTrack.raw_audio_bytes` 로 싣는다. 커버리지 판정과 미측정 표시 규칙은
    `ChunkAudioLoader` 와 동일하게 유지한다.
    """

    store: ChunkStore
    timeslice_ms: int = 5_000
    sample_rate: int = TARGET_SAMPLE_RATE
    min_usable_coverage: float = recording_service.MIN_USABLE_COVERAGE

    def load(self, meeting_id: int) -> list[LoadedTrack]:
        with session_scope() as session:
            tracks = session.scalars(
                select(m.MeetingTrack)
                .where(m.MeetingTrack.meeting_id == meeting_id)
                .order_by(m.MeetingTrack.id)
            ).all()
            tracks = [t for t in tracks if t.ended_at is not None]
            if not tracks:
                return []

            earliest = min(t.started_at for t in tracks)
            from concurrent.futures import ThreadPoolExecutor

            loaded: list[LoadedTrack] = []
            for track in tracks:
                plan = recording_service.build_plan(session, track, timeslice_ms=self.timeslice_ms)
                placements = list(plan.placements)

                def _read_one(
                    p_seq: int,
                    _mid: int = meeting_id,
                    _tid: int = track.id,
                ) -> bytes | None:
                    try:
                        data = self.store.read(_mid, _tid, p_seq)
                        return data if data else None
                    except (OSError, ValueError):
                        logger.warning(
                            "원시 청크를 읽지 못했습니다 track=%s seq=%s",
                            _tid,
                            p_seq,
                        )
                        return None

                if len(placements) > 2:
                    with ThreadPoolExecutor(max_workers=min(8, len(placements))) as pool:
                        read_results = list(pool.map(_read_one, [p.seq for p in placements]))
                else:
                    read_results = [_read_one(p.seq) for p in placements]

                raw_parts: list[bytes] = []
                chunk_offsets_ms: list[int] = []
                read_duration_ms = 0
                for placement, chunk_bytes in zip(placements, read_results, strict=True):
                    if chunk_bytes:
                        raw_parts.append(chunk_bytes)
                        chunk_offsets_ms.append(int(placement.start_ms))
                        read_duration_ms += int(placement.duration_ms)

                if not raw_parts:
                    coverage = 0.0
                elif plan.duration_ms > 0:
                    actual_ratio = min(1.0, read_duration_ms / plan.duration_ms)
                    coverage = min(plan.coverage, actual_ratio)
                else:
                    coverage = plan.coverage

                if coverage < self.min_usable_coverage:
                    track.status = "unusable"
                # 빈 무음 대신 길이를 보존한 0 배열을 넣어 파이프라인 메타데이터를 유지한다.
                placeholder_len = max(
                    1, round((max(100, plan.duration_ms) / 1000.0) * self.sample_rate)
                )
                raw_joined = b"".join(raw_parts)
                if raw_joined.startswith(b"OggS"):
                    sniffed_mime = "audio/ogg"
                elif raw_joined.startswith(b"RIFF"):
                    sniffed_mime = "audio/wav"
                elif len(raw_joined) >= 8 and raw_joined[4:8] == b"ftyp":
                    sniffed_mime = "audio/mp4"
                else:
                    sniffed_mime = "audio/webm"
                loaded.append(
                    LoadedTrack(
                        track_id=track.id,
                        user_id=track.user_id,
                        samples=np.zeros(min(placeholder_len, self.sample_rate), dtype=np.float32),
                        sample_rate=self.sample_rate,
                        started_at_offset_sec=(track.started_at - earliest).total_seconds(),
                        coverage=coverage,
                        usable=coverage >= self.min_usable_coverage and bool(raw_parts),
                        raw_audio_bytes=raw_joined,
                        raw_audio_mime=sniffed_mime,
                        raw_audio_chunks=tuple(raw_parts),
                        raw_chunk_offsets_ms=tuple(chunk_offsets_ms),
                        duration_ms=int(plan.duration_ms),
                    )
                )
            return loaded


def build_audio_loader(settings: Settings, capture_mode: str):
    """회의의 녹음 방식에 맞는 로더를 고른다.

    이 분기가 없으면 **모드 A(멀티트랙) 경로가 영영 실행되지 않는다.**
    청크 업로드·재조립을 다 만들어 놓고도 잡은 항상 WAV 로더를 쓰는
    상태였다 (실제로 그랬다).

        multitrack → ChunkAudioLoader  청크를 절대 시각에 배치, 공백은 무음
                     (단, `asr_backend` 가 `groq`/`openai_api` 이고 `ffmpeg` 이 없으면
                      `RawChunkAudioLoader` 로 WebM/Opus 청크를 외부 STT API 로 직접 전달)
        single     → FallbackAudioLoader (브라우저 청크 우선, WAV 폴백)

    Raises:
        DecoderUnavailable: 로컬 디코딩이 필요한 멀티트랙인데 ffmpeg 이 없으면.
    """
    cloud_direct_stt = settings.asr_backend in ("groq", "openai_api")
    if capture_mode == "multitrack":
        try:
            return build_chunk_loader(settings)
        except decode.DecoderUnavailable:
            if cloud_direct_stt:
                logger.info(
                    "ffmpeg 미설치 서버리스 환경 — 원시 청크를 %s STT API 로 직접 전송합니다",
                    settings.asr_backend,
                )
                return RawChunkAudioLoader(store=ChunkStore(root=settings.audio_storage_root))
            raise
    try:
        chunk_loader: ChunkAudioLoader | RawChunkAudioLoader | None = build_chunk_loader(settings)
    except decode.DecoderUnavailable:
        if cloud_direct_stt:
            logger.info(
                "ffmpeg 미설치 서버리스 환경(single) — 원시 청크를 %s STT API 로 직접 전송합니다",
                settings.asr_backend,
            )
            chunk_loader = RawChunkAudioLoader(store=ChunkStore(root=settings.audio_storage_root))
        else:
            chunk_loader = None
    return FallbackAudioLoader(primary=chunk_loader, storage_root=settings.audio_storage_root)


#: 가짜 ASR 이 돌려주는 대본. 회의 하나 분량.
#:
#: 실제 회의에서 나올 법한 문장으로 골랐다 — 담당자 지목("민수가"), 마감
#: 표현("금요일까지"), 그리고 근거로 쓸 만한 결정 문장. 이걸 바꾸면
#: 시연에서 뽑히는 업무 후보가 바뀐다.
FAKE_SCRIPT: tuple[tuple[int, int, str, float], ...] = (
    (1_000, 8_000, "로그인 API는 민수가 금요일까지 만들기로 하죠", 0.95),
    (9_000, 15_000, "네 저는 회원가입 화면을 맡을게요", 0.93),
    (16_000, 23_000, "인증 방식은 JWT로 가는 게 좋겠습니다", 0.94),
    (24_000, 31_000, "그럼 저는 DB 스키마를 다음 주 화요일까지 정리하겠습니다", 0.91),
    (32_000, 38_000, "배포는 아직 정하지 말고 다음 회의에서 다시 얘기해요", 0.89),
)


@dataclass
class ScriptedTranscriber:
    """오디오를 보지 않고 대본을 돌려주는 가짜 ASR.

    ⚠️ **시연·개발 전용이다.** 운영에서 켜면 회의 내용과 무관한 회의록이
    나온다. `/health` 가 `asr_backend` 를 노출하므로 켜져 있으면 바로 보인다.

    이게 있어야 GPU 없이 **업로드부터 칸반 등록까지** 실제로 돌려볼 수 있다.
    지금까지는 pytest 안에서만 전 구간이 돌았고, 사람이 눈으로 확인할
    방법이 없었다 (scripts/seed_demo.py 참조).

    트랙마다 대본을 나눠 준다 — 트랙 하나가 대본 전체를 말한 것으로
    나오면 화자별 회의록이라는 게 보이지 않는다.
    """

    script: tuple[tuple[int, int, str, float], ...] = FAKE_SCRIPT
    single_mode: bool = False
    _calls: int = 0

    def transcribe(
        self, samples: np.ndarray, sample_rate: int, *, language: str = "ko"
    ) -> list[tuple[int, int, str, float]]:
        if self.single_mode:
            return list(self.script)
        index = self._calls
        self._calls += 1
        # 트랙 index 가 대본에서 맡는 줄들 — 라운드로빈으로 돌려 준다.
        return [line for i, line in enumerate(self.script) if i % 3 == index % 3]


class AiHubTranscriber:
    """공유 RTX 4090 AI 허브(:8830 /v1/stt/file)로 오디오 트랙을 위임 전사한다."""

    def __init__(
        self,
        *,
        base_url: str,
        timeout: float = 300.0,
        model_name: str = "large-v3-turbo",
    ) -> None:
        self.base_url = base_url
        self.timeout = timeout
        self.model_name = model_name

    def transcribe(
        self, samples: np.ndarray, sample_rate: int, *, language: str = "ko"
    ) -> list[tuple[int, int, str, float]]:
        import io
        import sys
        import wave
        from pathlib import Path

        if samples is None or samples.size == 0:
            return []
        pcm = np.clip(samples.astype(np.float32) * 32767.0, -32768, 32767).astype(np.int16)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(int(sample_rate))
            wf.writeframes(pcm.tobytes())

        packages_dir = str(Path(__file__).resolve().parents[3] / "packages")
        if packages_dir not in sys.path:
            sys.path.insert(0, packages_dir)
        from teamflow_ai.client import LocalAiHubClient

        engine = "qwen3" if "qwen" in self.model_name.lower() else "faster-whisper"
        client = LocalAiHubClient(base_url=self.base_url, timeout=self.timeout)
        res = client.transcribe_file(
            buf.getvalue(),
            filename="track.wav",
            engine=engine,
            model_name="large-v3-turbo" if engine == "qwen3" else self.model_name,
            language=language,
            diarize=False,
        )
        out: list[tuple[int, int, str, float]] = []
        for seg in res.get("segments") or []:
            st_ms = round(float(seg.get("start_sec", 0.0)) * 1000)
            en_ms = round(float(seg.get("end_sec", 0.0)) * 1000)
            txt = str(seg.get("text") or "").strip()
            conf = float(seg.get("confidence", 0.9))
            if txt:
                out.append((st_ms, max(st_ms, en_ms), txt, conf))
        return out


def build_transcriber(settings: Settings, *, capture_mode: str = "multitrack"):
    """ASR 구현을 고른다.

    확정된 1순위: `Qwen/Qwen3-ASR-1.7B` (Apache 2.0, 타임스탬프 내장,
    Transformers v5.13+ 네이티브, 공식 vLLM 툴킷).
    """
    if settings.asr_backend == "fake":
        logger.warning(
            "가짜 ASR 로 회의를 처리합니다 — 오디오를 읽지 않고 대본을 씁니다. "
            "시연·개발 전용입니다 (asr_backend=fake)."
        )
        return ScriptedTranscriber(single_mode=(capture_mode == "single"))

    if settings.asr_backend in ("openai_api", "groq"):
        from teamflow.pipeline.stt_api import OpenAICompatibleTranscriber

        return OpenAICompatibleTranscriber(
            base_url=settings.resolved_asr_api_base_url(),
            api_key=settings.asr_api_key or "",
            model=settings.asr_model,
            timeout=settings.asr_api_timeout_sec,
        )

    if settings.asr_backend == "ai_hub":
        return AiHubTranscriber(
            base_url=settings.ai_hub_url,
            timeout=max(float(settings.ai_hub_timeout_sec), 300.0),
            model_name=settings.asr_model,
        )

    if settings.asr_backend in ("qwen3", "real"):
        try:
            from teamflow.pipeline.asr import Qwen3Transcriber

            return Qwen3Transcriber(model_id=settings.asr_model)
        except (ImportError, ModuleNotFoundError) as exc:
            raise NotImplementedError(
                f"ASR 구현이 아직 없습니다 (설정: {settings.asr_model}).\n"
                "1. python3 scripts/check_env.py 로 GPU 환경 확인\n"
                '2. pip install -e ".[ai]"\n'
                "3. backend/teamflow/pipeline/runtime.py 의 build_transcriber 구현\n"
                "4. docs/09 실험 1(한국어 ASR 비교)로 모델 확정\n"
                "\n"
                "GPU 없이 전 구간을 돌려 보려면 ASR_BACKEND=fake 로 두세요."
            ) from exc

    raise NotImplementedError(
        f"ASR 구현이 아직 없습니다 (설정: {settings.asr_model}).\n"
        "1. python3 scripts/check_env.py 로 GPU 환경 확인\n"
        '2. pip install -e ".[ai]"\n'
        "3. backend/teamflow/pipeline/runtime.py 의 build_transcriber 구현\n"
        "4. docs/09 실험 1(한국어 ASR 비교)로 모델 확정\n"
        "\n"
        "GPU 없이 전 구간을 돌려 보려면 ASR_BACKEND=fake 로 두세요."
    )


def build_diarizer(settings: Settings):
    """화자 분리 구현을 고른다. 오프라인 대면(single) 단일 기기 녹음에서만 쓴다.

    온라인 멀티트랙(multitrack)이면 참여자 트랙이 곧 화자라 목소리를 분석할
    필요가 전혀 없다. 오프라인 단일 기기 녹음에서도 개인 성문은 저장하지 않고
    `사람 1`·`사람 2`… 익명 라벨만 붙인다.
    """
    from teamflow.pipeline.diarize import (
        AcousticTurnDiarizer,
        PyannoteDiarizer,
        ScriptedDiarizer,
    )

    if settings.asr_backend == "fake":
        return ScriptedDiarizer()

    if settings.hf_token:
        try:
            import pyannote.audio  # noqa: F401

            return PyannoteDiarizer(
                model_id=settings.diarization_model,
                token=settings.hf_token,
            )
        except (ImportError, ModuleNotFoundError):
            logger.info(
                "pyannote.audio 미설치 — 경량 음향 화자 분리기(AcousticTurnDiarizer)로 폴백합니다."
            )
    else:
        logger.info(
            "HF_TOKEN 미설정 — 경량 음향 화자 분리기(AcousticTurnDiarizer)로 "
            "오프라인 화자를 분류합니다."
        )

    return AcousticTurnDiarizer()
