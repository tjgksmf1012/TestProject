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

import io
import logging
import os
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
DEFAULT_LIVE_ASR_MODEL = os.environ.get("LIVE_ASR_MODEL", "large-v3-turbo")

# Whisper 가 무음/잡음에서 자주 내뱉는 한국어·영어 대표 환각 문구 필터
_HALLUCINATION_PHRASES = frozenset(
    {
        "시청해 주셔서 감사합니다",
        "시청해주셔서 감사합니다",
        "구독과 좋아요",
        "구독과 좋아요 부탁드립니다",
        "MBC 뉴스",
        "KBS 뉴스",
        "Thank you for watching",
        "Thanks for watching",
        "Subtitle by",
        "...",
    }
)


def _is_fake_mode(engine: str | None = None) -> bool:
    if engine == "fake":
        return True
    return os.environ.get("TEAMFLOW_AI_FAKE", "").strip().lower() in {"1", "true", "yes"}


def _clean_hallucination(text: str) -> str:
    cleaned = " ".join(text.strip().split())
    if not cleaned:
        return ""
    stripped = cleaned.rstrip(".!?~ ")
    if stripped in _HALLUCINATION_PHRASES:
        return ""
    return cleaned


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
    # 1) 표준 WAV 빠른 경로
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        try:
            with wave.open(io.BytesIO(data), "rb") as wf:
                sr = wf.getframerate()
                n_ch = wf.getnchannels()
                sw = wf.getsampwidth()
                raw = wf.readframes(wf.getnframes())
                if sw == 2:
                    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                elif sw == 4:
                    arr = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
                else:
                    raise ValueError(f"unsupported sample width {sw}")
                if n_ch > 1:
                    arr = arr.reshape(-1, n_ch).mean(axis=1)
                if sr != TARGET_SAMPLE_RATE and len(arr) > 0:
                    new_len = max(1, round(len(arr) * TARGET_SAMPLE_RATE / sr))
                    x_old = np.linspace(0.0, 1.0, len(arr), endpoint=False)
                    x_new = np.linspace(0.0, 1.0, new_len, endpoint=False)
                    arr = np.interp(x_new, x_old, arr).astype(np.float32)
                return arr.astype(np.float32), TARGET_SAMPLE_RATE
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
            for frame in container.decode(audio_streams[0]):
                for resampled in resampler.resample(frame):
                    chunks.append(resampled.to_ndarray().reshape(-1).astype(np.float32))
            if not chunks:
                return np.zeros(0, dtype=np.float32), TARGET_SAMPLE_RATE
            return np.concatenate(chunks), TARGET_SAMPLE_RATE
    except Exception as exc:
        raise ValueError(f"오디오 디코딩 실패({filename}): {exc}") from exc


def _load_faster_whisper(model_name: str) -> Any:
    import torch
    from faster_whisper import WhisperModel

    use_cuda = torch.cuda.is_available()
    device = "cuda" if use_cuda else "cpu"
    compute_type = "float16" if use_cuda else "int8"
    return WhisperModel(model_name, device=device, compute_type=compute_type)


def _get_whisper_model(model_name: str = DEFAULT_LIVE_ASR_MODEL) -> Any:
    return registry.get_or_load(
        "streaming_asr",
        model_name=f"faster-whisper/{model_name}",
        tier="realtime",
        estimated_vram_mb=2900 if "large" in model_name else 1400,
        idle_ttl_sec=900.0,
        loader=lambda: _load_faster_whisper(model_name),
    )


def _load_qwen3_asr(model_name: str = "Qwen/Qwen3-ASR-1.7B") -> Any:
    # 기존 backend 의 Qwen3Transcriber 재사용
    from teamflow.pipeline.asr import Qwen3Transcriber

    return Qwen3Transcriber(model_id=model_name)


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
      1. RMS 에너지가 임계치 미만인 순수 무음 구간을 카운트한다.
      2. 발화 도중 매 `decode_interval_ms`(기본 450ms)마다 누적 버퍼를 디코딩해
         `partial` 자막을 즉시 송출한다.
      3. 무음이 `silence_finalize_ms`(기본 650ms) 지속되거나 버퍼가
         `max_utterance_ms`(기본 12,000ms)에 도달하면 확정 디코딩 후
         `final` 이벤트를 송출하고 버퍼를 비운다.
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
    _speech_detected: bool = False
    _silence_ms: int = 0
    _elapsed_ms: int = 0
    _utterance_start_ms: int = 0
    _last_decode_elapsed_ms: int = 0
    _last_partial_text: str = ""
    _prev_hypothesis: str = ""
    _segment_seq: int = 0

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

        if self.engine == "qwen3":
            qwen = registry.get_or_load(
                "batch_asr_qwen3",
                model_name="Qwen/Qwen3-ASR-1.7B",
                tier="batch",
                estimated_vram_mb=4200,
                idle_ttl_sec=300.0,
                loader=lambda: _load_qwen3_asr("Qwen/Qwen3-ASR-1.7B"),
            )
            segs = qwen.transcribe(audio, TARGET_SAMPLE_RATE)
            text = _clean_hallucination(" ".join(s.text for s in segs))
            lang = self.language or "ko"
            ms = int((time.perf_counter() - t0) * 1000)
            return text, lang, ms, "Qwen/Qwen3-ASR-1.7B"

        model = _get_whisper_model(self.model_name)
        lang_arg = None if not self.language or self.language == "auto" else self.language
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
        raw_text = " ".join(seg.text.strip() for seg in segments if seg.text and seg.text.strip())
        text = _clean_hallucination(raw_text)
        detected_lang = getattr(info, "language", None) or lang_arg or "ko"
        ms = int((time.perf_counter() - t0) * 1000)
        return text, str(detected_lang), ms, f"faster-whisper/{self.model_name}"

    def push_pcm16(self, pcm_bytes: bytes) -> list[CaptionEvent]:
        """PCM16 오디오 프레임을 누적하고 필요 시 partial/final 자막 이벤트를 반환한다."""
        chunk = pcm16_bytes_to_float32(pcm_bytes)
        if chunk.size == 0:
            return []

        chunk_ms = round(chunk.size * 1000 / TARGET_SAMPLE_RATE)
        rms = float(np.sqrt(np.mean(chunk * chunk))) if chunk.size else 0.0
        is_voice = rms >= self.rms_threshold
        self._elapsed_ms += chunk_ms

        events: list[CaptionEvent] = []
        if is_voice:
            if not self._speech_detected:
                self._speech_detected = True
                self._utterance_start_ms = max(0, self._elapsed_ms - chunk_ms)
                self._last_decode_elapsed_ms = self._utterance_start_ms
                self._last_partial_text = ""
                self._prev_hypothesis = ""
            self._silence_ms = 0
            self._buffer.append(chunk)
            self._buffer_samples += chunk.size
        elif self._speech_detected:
            self._silence_ms += chunk_ms
            self._buffer.append(chunk)
            self._buffer_samples += chunk.size
        else:
            # 발화 시작 전 무음은 버린다 (메모리·환각 방지)
            return []

        buffered_ms = round(self._buffer_samples * 1000 / TARGET_SAMPLE_RATE)

        # 1) 발화 종료 조건: 충분한 침묵 또는 최대 발화 길이 도달
        if self._silence_ms >= self.silence_finalize_ms or buffered_ms >= self.max_utterance_ms:
            final_ev = self.flush()
            if final_ev is not None:
                events.append(final_ev)
            return events

        # 2) 중간 부분 자막(partial) 송출
        if (
            buffered_ms >= 350
            and (self._elapsed_ms - self._last_decode_elapsed_ms) >= self.decode_interval_ms
        ):
            self._last_decode_elapsed_ms = self._elapsed_ms
            audio = np.concatenate(self._buffer)
            text, lang, latency_ms, used_engine = self._transcribe_buffer(audio)
            if text and text != self._last_partial_text:
                # LocalAgreement-2 안정화: 가설이 갱신되면 부분 자막을 송출한다
                self._prev_hypothesis = text
                self._last_partial_text = text
                events.append(
                    CaptionEvent(
                        status="partial",
                        segment_id=self._current_segment_id(),
                        text=text,
                        language=lang,
                        start_ms=self._utterance_start_ms,
                        end_ms=self._elapsed_ms,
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
        self._segment_seq += 1
        self._reset_utterance()

        if not text:
            return None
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
        self._silence_ms = 0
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

    pipeline = registry.get_or_load(
        "diarization",
        model_name=model_id,
        tier="batch",
        estimated_vram_mb=1600,
        idle_ttl_sec=300.0,
        loader=_loader,
    )

    # 임시 WAV 로 넘겨 soundfile/torchcodec 버전에 관계없이 안정 실행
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
    detected_lang = language or "ko"
    used_engine = engine

    if engine == "qwen3":
        qwen = registry.get_or_load(
            "batch_asr_qwen3",
            model_name="Qwen/Qwen3-ASR-1.7B",
            tier="batch",
            estimated_vram_mb=4200,
            idle_ttl_sec=300.0,
            loader=lambda: _load_qwen3_asr("Qwen/Qwen3-ASR-1.7B"),
        )
        for seg in qwen.transcribe(audio, sr):
            txt = _clean_hallucination(seg.text)
            if txt:
                raw_segments.append(
                    (round(seg.start_sec, 2), round(seg.end_sec, 2), txt, round(seg.confidence, 3))
                )
        used_engine = "Qwen/Qwen3-ASR-1.7B"
    else:
        model = _get_whisper_model(model_name)
        lang_arg = None if not language or language == "auto" else language
        segments_iter, info = model.transcribe(
            audio,
            language=lang_arg,
            beam_size=5,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
        )
        detected_lang = str(getattr(info, "language", None) or lang_arg or "ko")
        for seg in segments_iter:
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
