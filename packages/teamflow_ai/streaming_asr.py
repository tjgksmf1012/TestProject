"""실시간 스트리밍 자막(Zoom 스타일) + 오디오 파일 배치 전사/화자분리 엔진.

핵심 구조:
  - 실시간 자막: 브라우저 AudioWorklet 16kHz Mono PCM16 (250ms 청크)
    → 에너지 게이트 + Silero VAD (faster-whisper 내장 ONNX)
    → faster-whisper (`large-v3-turbo`, CTranslate2 FP16/CUDA) + LocalAgreement-2 안정화
    → partial (연회색 즉시 표시) / final (발화 종료 확정) 이벤트 방출
  - 파일 배치 전사: `faster-whisper` (`large-v3-turbo`) 또는 캐시된 `Qwen/Qwen3-ASR-1.7B`
    + 선택적 `pyannote/speaker-diarization-3.1` 화자 분리 정렬
  - 테스트/무GPU 모드 (`TEAMFLOW_AI_FAKE=1` 또는 `engine="fake"`): 결정적 즉시 응답
"""

from __future__ import annotations

import contextlib
import io
import logging
import os
import re
import tempfile
import time
import wave
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from teamflow_ai.model_registry import registry

logger = logging.getLogger(__name__)

TARGET_SAMPLE_RATE = 16_000
MIN_AUDIO_SAMPLE_RATE = 8_000
MAX_AUDIO_SAMPLE_RATE = 192_000
MAX_AUDIO_CHANNELS = 8
MAX_AUDIO_DURATION_SEC = 7_200  # 최대 2시간
MAX_AUDIO_SAMPLES = TARGET_SAMPLE_RATE * MAX_AUDIO_DURATION_SEC

DEFAULT_LIVE_ASR_MODEL = os.environ.get("LIVE_ASR_MODEL", "large-v3-turbo")

ALLOWED_ASR_ENGINES = frozenset({"faster-whisper", "qwen3", "fake"})
ALLOWED_WHISPER_MODELS = frozenset(
    {
        "tiny",
        "base",
        "small",
        "medium",
        "large-v2",
        "large-v3",
        "large-v3-turbo",
        "turbo",
        "distil-large-v3",
        DEFAULT_LIVE_ASR_MODEL,
    }
)

# Whisper 가 무음/잡음에서 자주 내뱉는 한국어·영어 대표 환각 문구(소문자 정규화)
_HALLUCINATION_EXACT = frozenset(
    {
        "시청해 주셔서 감사합니다",
        "시청해주셔서 감사합니다",
        "구독과 좋아요",
        "구독과 좋아요 부탁드립니다",
        "구독과 좋아요 눌러주세요",
        "감사합니다",
        "고맙습니다",
        "mbc 뉴스",
        "mbc 뉴스입니다",
        "kbs 뉴스",
        "kbs 뉴스입니다",
        "sbs 뉴스",
        "sbs 뉴스입니다",
        "이덕영입니다",
        "thank you",
        "thank you for watching",
        "thanks for watching",
        "please subscribe",
        "you",
        "...",
    }
)
_HALLUCINATION_PREFIXES = (
    "mbc 뉴스",
    "kbs 뉴스",
    "sbs 뉴스",
    "subtitle by",
    "subtitles by",
    "자막 제공",
    "자막 번역",
    "영상 제공",
)
_PUNCT_EDGE_RE = re.compile(r"^[\s.,!?~…·\-–—\"'()\[\]]+|[\s.,!?~…·\-–—\"'()\[\]]+$")


def validate_asr_engine(engine: str) -> str:
    cleaned = (engine or "faster-whisper").strip().lower()
    if cleaned not in ALLOWED_ASR_ENGINES:
        raise ValueError(f"지원하지 않는 음성인식 엔진입니다: {engine}")
    return cleaned


def validate_asr_model(model_name: str) -> str:
    cleaned = (model_name or DEFAULT_LIVE_ASR_MODEL).strip()
    if cleaned not in ALLOWED_WHISPER_MODELS:
        raise ValueError(f"허용되지 않은 음성인식 모델입니다: {model_name}")
    return cleaned


def _is_fake_mode(engine: str | None = None) -> bool:
    if engine == "fake":
        return True
    return os.environ.get("TEAMFLOW_AI_FAKE", "").strip().lower() in {"1", "true", "yes"}


def _clean_hallucination(text: str) -> str:
    cleaned = " ".join(text.strip().split())
    if not cleaned:
        return ""
    norm = _PUNCT_EDGE_RE.sub("", cleaned).lower()
    if not norm:
        return ""
    if norm in _HALLUCINATION_EXACT:
        return ""
    if any(norm.startswith(prefix) for prefix in _HALLUCINATION_PREFIXES):
        return ""
    return cleaned


def _lcp_prefix(prev_text: str, curr_text: str) -> str:
    """LocalAgreement-2 용 단어 단위 최장 공통 접두사(LCP)를 반환한다."""
    a = prev_text.split()
    b = curr_text.split()
    common: list[str] = []
    for wa, wb in zip(a, b, strict=False):
        if wa == wb:
            common.append(wa)
        else:
            break
    return " ".join(common)


def pcm16_bytes_to_float32(pcm_bytes: bytes) -> np.ndarray:
    """16kHz Mono signed int16 PCM 바이트를 [-1.0, 1.0] float32 배열로 변환한다."""
    if not pcm_bytes:
        return np.zeros(0, dtype=np.float32)
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable <= 0:
        return np.zeros(0, dtype=np.float32)
    samples = np.frombuffer(pcm_bytes[:usable], dtype=np.int16).astype(np.float32)
    return samples / 32768.0


def decode_audio_bytes(data: bytes, *, filename: str = "audio.wav") -> tuple[np.ndarray, int]:
    """임의 오디오 파일(.wav/.mp3/.m4a/.webm/.ogg)을 16kHz Mono float32 로 디코딩한다."""
    # 1) 표준 WAV 빠른 경로 (샘플레이트·채널·길이 사전 검증으로 OOM 방지)
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        try:
            with wave.open(io.BytesIO(data), "rb") as wf:
                sr = wf.getframerate()
                n_ch = wf.getnchannels()
                sw = wf.getsampwidth()
                n_frames = wf.getnframes()
                if not (MIN_AUDIO_SAMPLE_RATE <= sr <= MAX_AUDIO_SAMPLE_RATE):
                    raise ValueError(
                        f"지원하지 않는 WAV 샘플레이트입니다({sr}Hz, "
                        f"허용 {MIN_AUDIO_SAMPLE_RATE}~{MAX_AUDIO_SAMPLE_RATE}Hz)"
                    )
                if not (1 <= n_ch <= MAX_AUDIO_CHANNELS):
                    raise ValueError(f"지원하지 않는 WAV 채널 수입니다({n_ch})")
                if n_frames / sr > MAX_AUDIO_DURATION_SEC:
                    max_min = MAX_AUDIO_DURATION_SEC // 60
                    raise ValueError(f"오디오 길이가 최대 허용 시간({max_min}분)을 초과했습니다")
                raw = wf.readframes(n_frames)
                if sw == 2:
                    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                elif sw == 4:
                    arr = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
                else:
                    raise ValueError(f"unsupported sample width {sw}")
                if n_ch > 1:
                    usable = (len(arr) // n_ch) * n_ch
                    arr = arr[:usable].reshape(-1, n_ch).mean(axis=1)
                if sr != TARGET_SAMPLE_RATE and len(arr) > 0:
                    new_len = max(1, round(len(arr) * TARGET_SAMPLE_RATE / sr))
                    if new_len > MAX_AUDIO_SAMPLES:
                        raise ValueError("리샘플링 결과 길이가 허용 한도를 초과했습니다")
                    x_old = np.linspace(0.0, 1.0, len(arr), endpoint=False)
                    x_new = np.linspace(0.0, 1.0, new_len, endpoint=False)
                    arr = np.interp(x_new, x_old, arr).astype(np.float32)
                return arr.astype(np.float32), TARGET_SAMPLE_RATE
        except ValueError as exc:
            # 명백한 정책 위반(샘플레이트·길이 초과)은 PyAV 로 넘기지 않고 즉시 거절
            msg = str(exc)
            if "샘플레이트" in msg or "최대 허용" in msg or "채널 수" in msg or "리샘플링" in msg:
                raise
        except Exception:
            pass

    # 2) PyAV (faster-whisper 설치 시 기본 탑재, ffmpeg 바이너리 불필요!)
    try:
        import av

        with av.open(io.BytesIO(data)) as container:
            audio_streams = [s for s in container.streams if s.type == "audio"]
            if not audio_streams:
                raise ValueError("오디오 스트림이 없는 파일입니다")
            resampler = av.AudioResampler(format="flt", layout="mono", rate=TARGET_SAMPLE_RATE)
            chunks: list[np.ndarray] = []
            total_samples = 0
            for frame in container.decode(audio_streams[0]):
                for resampled in resampler.resample(frame):
                    part = resampled.to_ndarray().reshape(-1).astype(np.float32)
                    total_samples += part.size
                    if total_samples > MAX_AUDIO_SAMPLES:
                        max_min = MAX_AUDIO_DURATION_SEC // 60
                        raise ValueError(
                            f"오디오 길이가 최대 허용 시간({max_min}분)을 초과했습니다"
                        )
                    chunks.append(part)
            if not chunks:
                return np.zeros(0, dtype=np.float32), TARGET_SAMPLE_RATE
            return np.concatenate(chunks), TARGET_SAMPLE_RATE
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"오디오 디코딩 실패({filename}): {exc}") from exc


def _load_faster_whisper(model_name: str) -> Any:
    import torch
    from faster_whisper import WhisperModel

    use_cuda = torch.cuda.is_available()
    device = "cuda" if use_cuda else "cpu"
    compute_type = "float16" if use_cuda else "int8"
    return WhisperModel(model_name, device=device, compute_type=compute_type)


def _unload_faster_whisper(model: Any) -> None:
    inner = getattr(model, "model", None)
    if inner is not None and hasattr(inner, "unload_model"):
        with contextlib.suppress(Exception):
            inner.unload_model()


def _acquire_whisper_model(model_name: str = DEFAULT_LIVE_ASR_MODEL):
    validated = validate_asr_model(model_name)
    return registry.acquire(
        "streaming_asr",
        model_name=f"faster-whisper/{validated}",
        tier="realtime",
        estimated_vram_mb=2900 if "large" in validated else 1400,
        idle_ttl_sec=900.0,
        loader=lambda: _load_faster_whisper(validated),
        unloader=_unload_faster_whisper,
        exclusive=True,
    )


def _load_qwen3_asr(model_name: str = "Qwen/Qwen3-ASR-1.7B") -> Any:
    from teamflow.pipeline.asr import Qwen3Transcriber

    inst = Qwen3Transcriber(model_id=model_name)
    # 로딩 락 안에서 미리 가중치를 적재해 추론 중 지연 로드로 인한 레이스를 막는다.
    inst._ensure_loaded()
    return inst


def _unload_qwen3_asr(inst: Any) -> None:
    if hasattr(inst, "_model"):
        inst._model = None
    if hasattr(inst, "_processor"):
        inst._processor = None


def _acquire_qwen3_asr(model_name: str = "Qwen/Qwen3-ASR-1.7B"):
    return registry.acquire(
        "batch_asr_qwen3",
        model_name=model_name,
        tier="batch",
        estimated_vram_mb=4200,
        idle_ttl_sec=300.0,
        loader=lambda: _load_qwen3_asr(model_name),
        unloader=_unload_qwen3_asr,
        exclusive=True,
    )


def _unpack_qwen3_segment(seg: Any) -> tuple[float, float, str, float]:
    """Qwen3Transcriber 반환 항목(4-tuple/객체)을 (start_sec, end_sec, text, conf) 로 정규화."""
    if isinstance(seg, tuple) and len(seg) >= 4:
        start_ms, end_ms, raw_txt, conf = seg[0], seg[1], seg[2], seg[3]
        return (
            round(float(start_ms) / 1000.0, 2),
            round(float(end_ms) / 1000.0, 2),
            str(raw_txt or ""),
            round(float(conf), 3),
        )
    return (
        round(float(getattr(seg, "start_sec", 0.0)), 2),
        round(float(getattr(seg, "end_sec", 0.0)), 2),
        str(getattr(seg, "text", "") or ""),
        round(float(getattr(seg, "confidence", 0.9)), 3),
    )


@dataclass(slots=True)
class CaptionEvent:
    status: str  # "partial" | "final"
    segment_id: str
    text: str
    language: str
    start_ms: int
    end_ms: int
    latency_ms: int
    engine: str
    rms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StreamingAsrSession:
    """참여자 1명의 실시간 마이크 스트림 상태기 (LocalAgreement-2 + VAD 종단점 감지).

    브라우저가 250ms 마다 16kHz Mono PCM16 청크를 보내면:
      1. 홀수 바이트 프레임을 `_pcm_remainder` 로 이월해 샘플 위상 오류를 방지한다.
      2. 누적 샘플 수(`_total_samples`)로 밀리초 드리프트 없이 시각을 계산한다.
      3. 발화 도중 매 `decode_interval_ms`(기본 450ms)마다 LocalAgreement-2 LCP 로
         안정화된 `partial` 자막을 송출하고, 침묵/최대길이 도달 시 `final` 확정한다.
    """

    session_id: str
    language: str | None = None  # None = auto ("ko", "en", "ja", "zh" 등)
    model_name: str = DEFAULT_LIVE_ASR_MODEL
    engine: str = "faster-whisper"  # faster-whisper | qwen3 | fake
    rms_threshold: float = 0.008
    decode_interval_ms: int = 450
    silence_finalize_ms: int = 650
    max_utterance_ms: int = 12_000
    _buffer: list[np.ndarray] = field(default_factory=list)
    _buffer_samples: int = 0
    _pcm_remainder: bytes = b""
    _total_samples: int = 0
    _speech_detected: bool = False
    _silence_samples: int = 0
    _utterance_start_ms: int = 0
    _last_decode_elapsed_ms: int = 0
    _last_partial_text: str = ""
    _prev_hypothesis: str = ""
    _segment_seq: int = 0

    @property
    def _elapsed_ms(self) -> int:
        return round(self._total_samples * 1000 / TARGET_SAMPLE_RATE)

    def _current_segment_id(self) -> str:
        return f"{self.session_id}-{self._segment_seq}"

    def _transcribe_buffer(self, audio: np.ndarray) -> tuple[str, str, int, str]:
        t0 = time.perf_counter()
        if _is_fake_mode(self.engine):
            sec = len(audio) / TARGET_SAMPLE_RATE
            lang = self.language or "ko"
            sample_text = (
                f"실시간 마이크 음성 인식 테스트 ({sec:.1f}초)"
                if lang == "ko"
                else f"Live microphone caption test ({sec:.1f}s)"
            )
            return sample_text, lang, max(12, int((time.perf_counter() - t0) * 1000)), "fake"

        lang_arg = None if not self.language or self.language == "auto" else self.language

        if self.engine == "qwen3":
            with _acquire_qwen3_asr("Qwen/Qwen3-ASR-1.7B") as qwen:
                segs = qwen.transcribe(audio, TARGET_SAMPLE_RATE, language=lang_arg or "ko")
            parts = []
            for seg in segs:
                _, _, raw_txt, _ = _unpack_qwen3_segment(seg)
                cleaned_part = _clean_hallucination(raw_txt)
                if cleaned_part:
                    parts.append(cleaned_part)
            text = _clean_hallucination(" ".join(parts))
            ms = int((time.perf_counter() - t0) * 1000)
            return text, lang_arg or "ko", ms, "Qwen/Qwen3-ASR-1.7B"

        with _acquire_whisper_model(self.model_name) as model:
            segments, info = model.transcribe(
                audio,
                language=lang_arg,
                beam_size=1,
                best_of=1,
                temperature=0.0,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 300},
                condition_on_previous_text=False,
                without_timestamps=True,
            )
            kept: list[str] = []
            for seg in segments:
                if getattr(seg, "no_speech_prob", 0.0) > 0.75:
                    continue
                if getattr(seg, "compression_ratio", 0.0) > 2.4:
                    continue
                if seg.text and seg.text.strip():
                    kept.append(seg.text.strip())
        text = _clean_hallucination(" ".join(kept))
        detected_lang = getattr(info, "language", None) or lang_arg or "ko"
        ms = int((time.perf_counter() - t0) * 1000)
        return text, str(detected_lang), ms, f"faster-whisper/{self.model_name}"

    def push_pcm16(self, pcm_bytes: bytes) -> list[CaptionEvent]:
        """PCM16 오디오 프레임을 누적하고 필요 시 partial/final 자막 이벤트를 반환한다."""
        if not pcm_bytes:
            return []
        merged = self._pcm_remainder + pcm_bytes
        usable = len(merged) - (len(merged) % 2)
        self._pcm_remainder = merged[usable:]
        if usable <= 0:
            return []

        chunk = pcm16_bytes_to_float32(merged[:usable])
        if chunk.size == 0:
            return []

        prev_elapsed_ms = self._elapsed_ms
        self._total_samples += chunk.size
        elapsed_ms = self._elapsed_ms
        rms = float(np.sqrt(np.mean(chunk * chunk))) if chunk.size else 0.0
        is_voice = rms >= self.rms_threshold

        events: list[CaptionEvent] = []
        if is_voice:
            if not self._speech_detected:
                self._speech_detected = True
                self._utterance_start_ms = prev_elapsed_ms
                self._last_decode_elapsed_ms = self._utterance_start_ms
                self._last_partial_text = ""
                self._prev_hypothesis = ""
            self._silence_samples = 0
            self._buffer.append(chunk)
            self._buffer_samples += chunk.size
        elif self._speech_detected:
            self._silence_samples += chunk.size
            self._buffer.append(chunk)
            self._buffer_samples += chunk.size
        else:
            # 발화 시작 전 무음은 버린다 (메모리·환각 방지)
            return []

        buffered_ms = round(self._buffer_samples * 1000 / TARGET_SAMPLE_RATE)
        silence_ms = round(self._silence_samples * 1000 / TARGET_SAMPLE_RATE)

        # 1) 발화 종료 조건: 충분한 침묵 또는 최대 발화 길이 도달
        if silence_ms >= self.silence_finalize_ms or buffered_ms >= self.max_utterance_ms:
            final_ev = self.flush()
            if final_ev is not None:
                events.append(final_ev)
            return events

        # 2) 중간 부분 자막(partial) 송출 (LocalAgreement-2 안정화)
        if (
            buffered_ms >= 350
            and (elapsed_ms - self._last_decode_elapsed_ms) >= self.decode_interval_ms
        ):
            self._last_decode_elapsed_ms = elapsed_ms
            audio = np.concatenate(self._buffer)
            text, lang, latency_ms, used_engine = self._transcribe_buffer(audio)
            if text:
                if not self._prev_hypothesis:
                    display_text = text
                else:
                    agreed = _lcp_prefix(self._prev_hypothesis, text)
                    # 합의 접두사가 더 길거나 새 단어가 확장된 경우에만 갱신해 깜빡임 억제
                    display_text = (
                        text
                        if len(agreed) >= len(self._last_partial_text) // 2
                        else (agreed or text)
                    )
                self._prev_hypothesis = text
                if display_text and display_text != self._last_partial_text:
                    self._last_partial_text = display_text
                    events.append(
                        CaptionEvent(
                            status="partial",
                            segment_id=self._current_segment_id(),
                            text=display_text,
                            language=lang,
                            start_ms=self._utterance_start_ms,
                            end_ms=elapsed_ms,
                            latency_ms=latency_ms,
                            engine=used_engine,
                            rms=round(rms, 4),
                        )
                    )
        return events

    def flush(self) -> CaptionEvent | None:
        """남은 발화 버퍼를 최종 확정(final)하고 상태를 초기화한다."""
        if not self._buffer or self._buffer_samples < int(TARGET_SAMPLE_RATE * 0.25):
            self._reset_utterance()
            return None

        audio = np.concatenate(self._buffer)
        seg_id = self._current_segment_id()
        start_ms = self._utterance_start_ms
        end_ms = self._elapsed_ms
        text, lang, latency_ms, used_engine = self._transcribe_buffer(audio)
        self._reset_utterance()

        if not text:
            return None
        self._segment_seq += 1
        return CaptionEvent(
            status="final",
            segment_id=seg_id,
            text=text,
            language=lang,
            start_ms=start_ms,
            end_ms=end_ms,
            latency_ms=latency_ms,
            engine=used_engine,
        )

    def _reset_utterance(self) -> None:
        self._buffer.clear()
        self._buffer_samples = 0
        self._speech_detected = False
        self._silence_samples = 0
        self._last_partial_text = ""
        self._prev_hypothesis = ""


@dataclass(frozen=True, slots=True)
class FileTranscriptSegment:
    seq: int
    speaker: str
    start_sec: float
    end_sec: float
    text: str
    language: str
    confidence: float


def _run_pyannote_diarization(
    audio: np.ndarray, sample_rate: int, *, num_speakers: int | None = None
) -> list[tuple[float, float, str]]:
    """pyannote 3.1 로 `(start_sec, end_sec, speaker_label)` 구간 목록을 추출한다."""
    hf_token = (os.environ.get("HF_TOKEN") or "").strip() or None
    model_id = os.environ.get("DIARIZATION_MODEL", "pyannote/speaker-diarization-3.1")

    def _loader() -> Any:
        import torch
        from pyannote.audio import Pipeline

        pipe = Pipeline.from_pretrained(model_id, token=hf_token)
        if torch.cuda.is_available():
            pipe.to(torch.device("cuda"))
        return pipe

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wav_path = Path(tf.name)
    try:
        pcm = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm.tobytes())

        kwargs: dict[str, Any] = {}
        if num_speakers and num_speakers > 0:
            kwargs["num_speakers"] = num_speakers
        with registry.acquire(
            "diarization",
            model_name=model_id,
            tier="batch",
            estimated_vram_mb=1600,
            idle_ttl_sec=300.0,
            loader=_loader,
            exclusive=True,
        ) as pipeline:
            result = pipeline(str(wav_path), **kwargs)
        annotation = getattr(result, "speaker_diarization", result)
        turns: list[tuple[float, float, str]] = []
        speaker_map: dict[str, str] = {}
        for turn, _, raw_speaker in annotation.itertracks(yield_label=True):
            if raw_speaker not in speaker_map:
                speaker_map[raw_speaker] = f"화자 {len(speaker_map) + 1}"
            turns.append((float(turn.start), float(turn.end), speaker_map[raw_speaker]))
        return turns
    finally:
        wav_path.unlink(missing_ok=True)


def _assign_speaker(
    start: float, end: float, turns: list[tuple[float, float, str]]
) -> str:
    if not turns:
        return "화자 1"
    best_speaker = "화자 1"
    best_overlap = -1.0
    for t_start, t_end, spk in turns:
        overlap = max(0.0, min(end, t_end) - max(start, t_start))
        if overlap > best_overlap:
            best_overlap = overlap
            best_speaker = spk
    return best_speaker


def transcribe_audio_file(
    data: bytes,
    *,
    filename: str = "upload.wav",
    engine: str = "faster-whisper",  # faster-whisper | qwen3 | fake
    model_name: str = DEFAULT_LIVE_ASR_MODEL,
    language: str | None = None,
    diarize: bool = True,
    num_speakers: int | None = None,
) -> dict[str, Any]:
    """업로드된 오디오 파일을 전사하고 선택적으로 화자분리를 수행한다."""
    t0 = time.perf_counter()
    engine = validate_asr_engine(engine)
    if engine == "faster-whisper":
        model_name = validate_asr_model(model_name)

    if _is_fake_mode(engine):
        duration_sec = max(1.0, round(len(data) / 32_000, 2))
        lang = language or "ko"
        segs = [
            FileTranscriptSegment(
                seq=0,
                speaker="화자 1",
                start_sec=0.0,
                end_sec=round(duration_sec * 0.5, 2),
                text="이번 주 금요일까지 로그인 API 리팩토링을 마무리하기로 결정했습니다.",
                language=lang,
                confidence=0.95,
            ),
            FileTranscriptSegment(
                seq=1,
                speaker="화자 2",
                start_sec=round(duration_sec * 0.5, 2),
                end_sec=duration_sec,
                text="네, 제가 테스트 코드 작성과 배포 점검을 맡아서 진행하겠습니다.",
                language=lang,
                confidence=0.93,
            ),
        ]
        latency_ms = max(15, int((time.perf_counter() - t0) * 1000))
        return {
            "engine": "fake",
            "language": lang,
            "duration_sec": duration_sec,
            "latency_ms": latency_ms,
            "rtf": round((latency_ms / 1000.0) / duration_sec, 4),
            "diarization_used": diarize,
            "speakers": ["화자 1", "화자 2"] if diarize else ["화자 1"],
            "segments": [asdict(s) for s in segs],
        }

    audio, sr = decode_audio_bytes(data, filename=filename)
    duration_sec = round(len(audio) / sr, 2) if len(audio) else 0.0
    if duration_sec <= 0.05:
        return {
            "engine": engine,
            "language": language or "ko",
            "duration_sec": duration_sec,
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "rtf": 0.0,
            "diarization_used": False,
            "speakers": [],
            "segments": [],
        }

    raw_segments: list[tuple[float, float, str, float]] = []
    lang_arg = None if not language or language == "auto" else language
    detected_lang = lang_arg or "ko"
    used_engine = engine

    if engine == "qwen3":
        with _acquire_qwen3_asr("Qwen/Qwen3-ASR-1.7B") as qwen:
            qwen_segs = qwen.transcribe(audio, sr, language=lang_arg or "ko")
        for seg in qwen_segs:
            st, en, raw_txt, conf = _unpack_qwen3_segment(seg)
            txt = _clean_hallucination(raw_txt)
            if txt:
                raw_segments.append((st, en, txt, conf))
        used_engine = "Qwen/Qwen3-ASR-1.7B"
    else:
        with _acquire_whisper_model(model_name) as model:
            segments_iter, info = model.transcribe(
                audio,
                language=lang_arg,
                beam_size=5,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 400},
                condition_on_previous_text=False,
                hallucination_silence_threshold=1.5,
            )
            detected_lang = str(getattr(info, "language", None) or lang_arg or "ko")
            for seg in segments_iter:
                if getattr(seg, "no_speech_prob", 0.0) > 0.75:
                    continue
                if getattr(seg, "compression_ratio", 0.0) > 2.4:
                    continue
                txt = _clean_hallucination(seg.text)
                if not txt:
                    continue
                prob = float(np.exp(max(-5.0, min(0.0, getattr(seg, "avg_logprob", -0.2)))))
                raw_segments.append((round(seg.start, 2), round(seg.end, 2), txt, round(prob, 3)))
        used_engine = f"faster-whisper/{model_name}"

    turns: list[tuple[float, float, str]] = []
    diarization_used = False
    diarization_note: str | None = None
    if diarize and raw_segments:
        try:
            turns = _run_pyannote_diarization(audio, sr, num_speakers=num_speakers)
            diarization_used = bool(turns)
        except Exception as exc:
            logger.warning("pyannote 화자분리 건너뜀 (단일 화자로 폴백): %s", exc)
            diarization_note = f"화자분리 폴백: {exc}"

    out_segments: list[FileTranscriptSegment] = []
    speakers_seen: list[str] = []
    for idx, (st, en, txt, conf) in enumerate(raw_segments):
        spk = _assign_speaker(st, en, turns) if diarization_used else "화자 1"
        if spk not in speakers_seen:
            speakers_seen.append(spk)
        out_segments.append(
            FileTranscriptSegment(
                seq=idx,
                speaker=spk,
                start_sec=st,
                end_sec=en,
                text=txt,
                language=detected_lang,
                confidence=conf,
            )
        )

    latency_ms = int((time.perf_counter() - t0) * 1000)
    rtf = round((latency_ms / 1000.0) / max(0.1, duration_sec), 4)
    result: dict[str, Any] = {
        "engine": used_engine,
        "language": detected_lang,
        "duration_sec": duration_sec,
        "latency_ms": latency_ms,
        "rtf": rtf,
        "diarization_used": diarization_used,
        "speakers": speakers_seen,
        "segments": [asdict(s) for s in out_segments],
    }
    if diarization_note:
        result["diarization_note"] = diarization_note
    return result
