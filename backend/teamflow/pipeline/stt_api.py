"""외부 OpenAI 호환 STT API 전사기 (Groq Whisper / OpenAI Audio Transcriptions).

GPU 나 `ffmpeg` 이 없는 서버리스(Vercel) 환경에서도 `numpy` + 표준 라이브러리 `wave`
만으로 PCM float32 오디오를 WAV 로 인코딩해 `/audio/transcriptions` 에 전송하고,
파이프라인 표준 튜플 `(start_ms, end_ms, text, confidence)` 목록으로 변환한다.
"""

from __future__ import annotations

import io
import math
import wave

import httpx
import numpy as np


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

        wav_bytes = pcm_float32_to_wav_bytes(arr, sample_rate)
        duration_ms = max(100, round((arr.shape[0] / sample_rate) * 1000))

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
                files={"file": ("track.wav", wav_bytes, "audio/wav")},
            )
        response.raise_for_status()
        payload = response.json()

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
                start_ms = max(0, round(start_sec * 1000))
                end_ms = max(start_ms + 100, round(end_sec * 1000))
                conf = _logprob_to_confidence(seg.get("avg_logprob"))
                results.append((start_ms, end_ms, text, conf))
            if results:
                return results

        full_text = str(payload.get("text") or "").strip()
        if not full_text:
            return []
        return [(0, duration_ms, full_text, 0.85)]
