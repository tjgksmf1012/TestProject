"""외부 OpenAI 호환 STT API 전사기 (Groq Whisper / OpenAI Audio Transcriptions).

GPU 나 `ffmpeg` 이 없는 서버리스(Vercel) 환경에서도 `numpy` + 표준 라이브러리 `wave`
만으로 PCM float32 오디오를 WAV 로 인코딩해 `/audio/transcriptions` 에 전송하고,
파이프라인 표준 튜플 `(start_ms, end_ms, text, confidence)` 목록으로 변환한다.
"""

from __future__ import annotations

import contextlib
import io
import logging
import math
import time
import wave

import httpx
import numpy as np

logger = logging.getLogger(__name__)

# Groq / OpenAI Whisper `/audio/transcriptions` 단일 요청 상한(25 MB) 안전 여백.
# 16kHz 16-bit mono WAV 기준 10분(600초) ≈ 19.2 MB.
MAX_WAV_CHUNK_SEC = 600
MAX_RAW_UPLOAD_BYTES = 20 * 1024 * 1024
SILENCE_RMS_THRESHOLD = 1e-4
_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_MAX_ATTEMPTS = 3


def pcm_float32_to_wav_bytes(samples: np.ndarray, sample_rate: int) -> bytes:
    """모노 float32(-1.0..1.0) 배열을 16-bit PCM WAV 바이트로 직렬화한다."""
    if sample_rate <= 0:
        raise ValueError(f"유효하지 않은 샘플레이트입니다: {sample_rate}")
    arr = np.asarray(samples, dtype=np.float32)
    if arr.ndim > 1:
        arr = arr.mean(axis=-1, dtype=np.float32)
    clipped = np.clip(arr, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype("<i2")

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(int(sample_rate))
        wav.writeframes(pcm16.tobytes())
    return buf.getvalue()


def _logprob_to_confidence(avg_logprob: object) -> float:
    if isinstance(avg_logprob, (int, float)) and math.isfinite(avg_logprob):
        prob = math.exp(float(avg_logprob))
        return round(max(0.1, min(0.99, prob)), 3)
    return 0.85


def _mime_to_filename(mime_type: str | None) -> tuple[str, str]:
    base = (mime_type or "audio/webm").split(";", 1)[0].strip().lower()
    mapping = {
        "audio/webm": ("track.webm", "audio/webm"),
        "video/webm": ("track.webm", "audio/webm"),
        "audio/ogg": ("track.ogg", "audio/ogg"),
        "audio/mp4": ("track.m4a", "audio/mp4"),
        "audio/mpeg": ("track.mp3", "audio/mpeg"),
        "audio/wav": ("track.wav", "audio/wav"),
        "audio/x-wav": ("track.wav", "audio/wav"),
    }
    return mapping.get(base, ("track.webm", "audio/webm"))


def _is_nearly_silent(samples: np.ndarray) -> bool:
    if samples.size == 0:
        return True
    rms = float(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))
    return not math.isfinite(rms) or rms < SILENCE_RMS_THRESHOLD


class OpenAICompatibleTranscriber:
    """OpenAI / Groq Whisper 호환 `/audio/transcriptions` 클라이언트."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = "whisper-large-v3-turbo",
        timeout: float = 120.0,
        transport: httpx.BaseTransport | None = None,
        retry_backoff_sec: float = 1.0,
    ) -> None:
        cleaned_key = api_key.strip()
        if not cleaned_key:
            raise ValueError(
                "외부 STT API(openai_api/groq) 를 사용하려면 ASR_API_KEY 환경변수가 필요합니다"
            )
        self.base_url = base_url.rstrip("/")
        self.api_key = cleaned_key
        self.model = model
        self.timeout = timeout
        self._transport = transport
        self._retry_backoff_sec = retry_backoff_sec

    def _post_transcription(
        self,
        *,
        filename: str,
        audio_bytes: bytes,
        content_type: str,
        language: str,
    ) -> dict[str, object]:
        last_exc: Exception | None = None
        for attempt in range(_MAX_ATTEMPTS):
            try:
                with httpx.Client(timeout=self.timeout, transport=self._transport) as client:
                    response = client.post(
                        f"{self.base_url}/audio/transcriptions",
                        headers={"Authorization": f"Bearer {self.api_key}"},
                        data={
                            "model": self.model,
                            "language": language,
                            "response_format": "verbose_json",
                            "timestamp_granularities[]": "segment",
                        },
                        files={"file": (filename, audio_bytes, content_type)},
                    )
                if response.status_code in _RETRYABLE_STATUS and attempt + 1 < _MAX_ATTEMPTS:
                    retry_after = (response.headers.get("retry-after") or "").strip()
                    delay = self._retry_backoff_sec * (2**attempt)
                    if retry_after:
                        with contextlib.suppress(ValueError):
                            delay = min(15.0, max(delay, float(retry_after)))
                    logger.warning(
                        "STT API 일시 오류(%s) — %.1f초 후 재시도 (%d/%d)",
                        response.status_code,
                        delay,
                        attempt + 1,
                        _MAX_ATTEMPTS,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                response.raise_for_status()
                data = response.json()
                return data if isinstance(data, dict) else {}
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt + 1 < _MAX_ATTEMPTS:
                    delay = self._retry_backoff_sec * (2**attempt)
                    logger.warning(
                        "STT API 네트워크 오류 — 재시도 (%d/%d): %s",
                        attempt + 1,
                        _MAX_ATTEMPTS,
                        exc,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("STT API 요청에 실패했습니다")

    @staticmethod
    def _parse_segments(
        payload: dict[str, object],
        *,
        offset_ms: int = 0,
        fallback_duration_ms: int = 1000,
    ) -> list[tuple[int, int, str, float]]:
        segments = payload.get("segments")
        results: list[tuple[int, int, str, float]] = []
        if isinstance(segments, list) and segments:
            for seg in segments:
                if not isinstance(seg, dict):
                    continue
                text = str(seg.get("text") or "").strip()
                if not text:
                    continue
                start_sec = float(seg.get("start") or 0.0)
                end_sec = float(seg.get("end") or start_sec)
                start_ms = offset_ms + max(0, round(start_sec * 1000))
                end_ms = max(start_ms + 100, offset_ms + round(end_sec * 1000))
                conf = _logprob_to_confidence(seg.get("avg_logprob"))
                results.append((start_ms, end_ms, text, conf))
            if results:
                return results

        full_text = str(payload.get("text") or "").strip()
        if not full_text:
            return []
        return [(offset_ms, offset_ms + max(100, fallback_duration_ms), full_text, 0.85)]

    def transcribe(
        self,
        samples: np.ndarray,
        sample_rate: int,
        *,
        language: str = "ko",
    ) -> list[tuple[int, int, str, float]]:
        arr = np.asarray(samples, dtype=np.float32)
        if arr.size == 0:
            return []
        if arr.ndim > 1:
            arr = arr.mean(axis=-1, dtype=np.float32)

        chunk_samples = max(sample_rate, int(MAX_WAV_CHUNK_SEC * sample_rate))
        all_results: list[tuple[int, int, str, float]] = []

        for start_idx in range(0, arr.shape[0], chunk_samples):
            part = arr[start_idx : start_idx + chunk_samples]
            if _is_nearly_silent(part):
                continue
            offset_ms = round((start_idx / sample_rate) * 1000)
            duration_ms = max(100, round((part.shape[0] / sample_rate) * 1000))
            wav_bytes = pcm_float32_to_wav_bytes(part, sample_rate)
            payload = self._post_transcription(
                filename="track.wav",
                audio_bytes=wav_bytes,
                content_type="audio/wav",
                language=language,
            )
            all_results.extend(
                self._parse_segments(
                    payload,
                    offset_ms=offset_ms,
                    fallback_duration_ms=duration_ms,
                )
            )
        return all_results

    def transcribe_raw(
        self,
        raw_bytes: bytes,
        *,
        mime_type: str | None = None,
        language: str = "ko",
        raw_chunks: tuple[bytes, ...] = (),
        chunk_offsets_ms: tuple[int, ...] = (),
        duration_ms_hint: int = 5_000,
    ) -> list[tuple[int, int, str, float]]:
        """`ffmpeg` 이 없는 서버리스 환경에서 브라우저 오디오(WebM/Opus 등)를 직접 전사한다."""
        if not raw_bytes:
            return []
        filename, content_type = _mime_to_filename(mime_type)

        if len(raw_bytes) <= MAX_RAW_UPLOAD_BYTES or len(raw_chunks) <= 1:
            bounded = (
                raw_bytes[:MAX_RAW_UPLOAD_BYTES]
                if len(raw_bytes) > MAX_RAW_UPLOAD_BYTES
                else raw_bytes
            )
            payload = self._post_transcription(
                filename=filename,
                audio_bytes=bounded,
                content_type=content_type,
                language=language,
            )
            return self._parse_segments(payload, offset_ms=0, fallback_duration_ms=duration_ms_hint)

        # 20 MB 초과 장시간 원시 녹음 분할:
        # WebM/Matroska 첫 청크에서 첫 Cluster(0x1F43B675) 이전의 순수 init 헤더만 추출해
        # 2번째 이후 배치 앞에 붙여 첫 5초 음성이 매 배치마다 중복 전사되는 것을 방지한다.
        first_chunk = raw_chunks[0]
        cluster_pos = first_chunk.find(b"\x1f\x43\xb6\x75")
        init_header = first_chunk[:cluster_pos] if cluster_pos > 0 else b""
        reused_full_first_chunk = not init_header
        prefix = init_header if init_header else first_chunk

        batches: list[tuple[int, int, bytes]] = []
        current = bytearray(first_chunk)
        batch_start_idx = 0
        batch_end_idx = 0
        for idx, chunk in enumerate(raw_chunks[1:], start=1):
            if len(current) + len(chunk) > MAX_RAW_UPLOAD_BYTES and len(current) > len(prefix):
                batches.append((batch_start_idx, batch_end_idx, bytes(current)))
                current = bytearray(prefix)
                batch_start_idx = idx
            current.extend(chunk)
            batch_end_idx = idx
        if len(current) > len(prefix) or not batches:
            batches.append((batch_start_idx, batch_end_idx, bytes(current)))

        inferred_per_chunk_ms = max(
            1_000,
            round(duration_ms_hint / max(1, len(raw_chunks)))
            if duration_ms_hint > 5_000
            else 5_000,
        )
        first_chunk_ms = (
            max(0, chunk_offsets_ms[1] - chunk_offsets_ms[0])
            if len(chunk_offsets_ms) >= 2
            else inferred_per_chunk_ms
        )
        all_results: list[tuple[int, int, str, float]] = []
        for batch_no, (start_idx, end_idx, batch_bytes) in enumerate(batches):
            if start_idx < len(chunk_offsets_ms):
                offset_ms = chunk_offsets_ms[start_idx]
            else:
                offset_ms = start_idx * inferred_per_chunk_ms
            batch_span_ms = max(
                inferred_per_chunk_ms,
                (end_idx - start_idx + 1) * inferred_per_chunk_ms,
            )
            payload = self._post_transcription(
                filename=filename,
                audio_bytes=batch_bytes,
                content_type=content_type,
                language=language,
            )
            parsed = self._parse_segments(
                payload,
                offset_ms=0,
                fallback_duration_ms=batch_span_ms,
            )
            for s_ms, e_ms, text, conf in parsed:
                # init 헤더를 분리하지 못해 첫 청크 전체를 재접합한 2번째 이후 배치에서는
                # 앞선 첫 청크 구간(first_chunk_ms)의 중복 발화를 제외한다.
                if batch_no > 0 and reused_full_first_chunk and e_ms <= first_chunk_ms:
                    continue
                shift = first_chunk_ms if (batch_no > 0 and reused_full_first_chunk) else 0
                adj_s = max(0, s_ms - shift)
                adj_e = max(adj_s + 1, e_ms - shift)
                # WebM Cluster 절대 타임스탬프가 이미 offset_ms 이상이면 이중 가산을 피한다.
                if batch_no > 0 and not reused_full_first_chunk and adj_s >= offset_ms - 1_000:
                    all_results.append((adj_s, adj_e, text, conf))
                else:
                    all_results.append((offset_ms + adj_s, offset_ms + adj_e, text, conf))
        return all_results
