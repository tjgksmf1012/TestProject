"""pyannote.audio 기반 실기기 화자 분리(Diarization) 구현체.

docs/04-회의-처리-파이프라인.md §2, docs/09-리스크와-검증-실험.md 실험 2.

`Diarizer` Protocol 구현체:
- 모델: `pyannote/speaker-diarization-3.1` (또는 `pyannote/speaker-diarization-community-1`)
- 16kHz 모노 float32 numpy 오디오 입력
- 반환값: (start_ms, end_ms, speaker_index) 목록 (시간순 정렬)
- GPU(CUDA) 가속 지원, 미지원 시 CPU 폴백
- Gated model: Hugging Face Access Token (`HF_TOKEN`) 필수
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class PyannoteDiarizer:
    """pyannote.audio 기반 실기기 화자 분리기.

    메모리와 GPU 리소스 절약을 위해 첫 호출(`diarize`) 전까지는
    파이프라인을 메모리에 올리지 않고 지연 적재(lazy loading)합니다.
    """

    model_id: str = "pyannote/speaker-diarization-3.1"
    token: str | None = None
    device: str | None = None
    _pipeline: Any = field(default=None, repr=False, init=False)

    def _ensure_loaded(self) -> None:
        """pyannote 파이프라인 모델을 메모리에 적재합니다."""
        if self._pipeline is not None:
            return

        os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"

        try:
            import torch
            from pyannote.audio import Pipeline
        except ImportError as exc:
            raise ImportError(
                "pyannote.audio 패키지가 설치되지 않았습니다.\n"
                ".venv\\Scripts\\python.exe -m pip install pyannote.audio\n"
            ) from exc

        auth_token = self.token or os.environ.get("HF_TOKEN")
        if not auth_token:
            try:
                from teamflow.config import get_settings

                auth_token = get_settings().hf_token
            except Exception:
                pass
        if not auth_token:
            raise ValueError(
                f"pyannote 모델({self.model_id})을 로드하려면 "
                "Hugging Face 토큰(HF_TOKEN)이 필요합니다.\n"
                "1. https://huggingface.co/pyannote/speaker-diarization-3.1 및\n"
                "   https://huggingface.co/pyannote/segmentation-3.0 "
                "에서 라이선스 동의(Accept conditions)\n"
                "2. https://huggingface.co/settings/tokens 에서 Read 권한 토큰 발급\n"
                "3. .env 파일에 HF_TOKEN=hf_xxxx 설정\n"
            )

        if self.device is None:
            self.device = "cuda" if torch.cuda.is_available() else "cpu"

        logger.info(
            "pyannote 화자 분리 모델 로드 시작: model=%s, device=%s",
            self.model_id,
            self.device,
        )

        try:
            pipeline = Pipeline.from_pretrained(self.model_id, token=auth_token)
        except TypeError:
            # 구버전 pyannote.audio 호환
            pipeline = Pipeline.from_pretrained(self.model_id, use_auth_token=auth_token)

        if pipeline is None:
            raise RuntimeError(
                f"pyannote 파이프라인 로드 실패: {self.model_id}. "
                "토큰 권한 또는 모델 라이선스 동의 여부를 확인하세요."
            )

        pipeline.to(torch.device(self.device))
        self._pipeline = pipeline
        logger.info("pyannote 화자 분리 모델 로드 완료")

    def diarize(
        self, samples: np.ndarray, sample_rate: int, *, num_speakers: int | None = None
    ) -> list[tuple[int, int, int]]:
        """오디오 샘플을 분석하여 (start_ms, end_ms, speaker_index) 목록을 반환합니다."""
        if samples is None or samples.size == 0:
            return []

        self._ensure_loaded()

        import torch

        # 모노 1채널 텐서로 변환: (1, time)
        if samples.ndim > 1:
            samples = samples.mean(axis=1)

        waveform = torch.from_numpy(samples.astype(np.float32)).unsqueeze(0)
        audio_input = {"waveform": waveform, "sample_rate": sample_rate}

        kwargs = {}
        if num_speakers is not None and num_speakers > 0:
            kwargs["num_speakers"] = num_speakers

        diarization_result = self._pipeline(audio_input, **kwargs)

        # pyannote 4.x(DiarizeOutput) 및 3.x(Annotation) 호환 처리
        annotation = getattr(diarization_result, "speaker_diarization", diarization_result)

        # pyannote Annotation 객체에서 세그먼트와 화자 라벨 추출
        speaker_label_to_index: dict[str, int] = {}
        segments: list[tuple[int, int, int]] = []

        # itertracks(yield_label=True) yields (segment, track_id, label)
        for turn, _, speaker_label in annotation.itertracks(yield_label=True):
            if speaker_label not in speaker_label_to_index:
                speaker_label_to_index[speaker_label] = len(speaker_label_to_index)
            speaker_idx = speaker_label_to_index[speaker_label]

            start_ms = max(0, int(turn.start * 1000))
            end_ms = max(start_ms, int(turn.end * 1000))
            if end_ms > start_ms:
                segments.append((start_ms, end_ms, speaker_idx))

        # 시작 시각 기준 정렬
        segments.sort(key=lambda s: (s[0], s[1]))
        return segments


@dataclass
class AcousticTurnDiarizer:
    """외부 모델·토큰 없이 동작하는 경량 음향 기반 화자 분리기 (오프라인 대면 회의 폴백).

    개인 성문을 영구 저장하지 않으며, 해당 회의 오디오 안에서만 에너지 기반
    발화 구간(VAD)을 자른 뒤 구간별 로그 스펙트럼·중심 주파수·영교차율 특징을
    코사인 유사도로 묶어 익명 화자 번호(0, 1, 2, …)를 부여합니다.
    """

    frame_ms: int = 25
    hop_ms: int = 10
    min_turn_ms: int = 350
    max_gap_ms: int = 450
    similarity_threshold: float = 0.86
    max_speakers: int = 6

    def diarize(
        self, samples: np.ndarray, sample_rate: int, *, num_speakers: int | None = None
    ) -> list[tuple[int, int, int]]:
        if samples is None or samples.size == 0 or sample_rate <= 0:
            return []

        mono = samples.mean(axis=1) if samples.ndim > 1 else samples
        mono = mono.astype(np.float32, copy=False)
        hop = max(1, int(sample_rate * self.hop_ms / 1000))
        frame = max(hop, int(sample_rate * self.frame_ms / 1000))
        if mono.size < frame:
            duration_ms = max(1, int(mono.size * 1000 / sample_rate))
            return [(0, duration_ms, 0)]

        # 1. 프레임별 RMS 에너지로 발화 구간(VAD) 검출
        n_frames = 1 + (mono.size - frame) // hop
        rms = np.empty(n_frames, dtype=np.float32)
        for i in range(n_frames):
            seg = mono[i * hop : i * hop + frame]
            rms[i] = float(np.sqrt(np.mean(seg * seg) + 1e-12))

        peak = float(np.percentile(rms, 95))
        if peak < 1e-4:
            duration_ms = max(1, int(mono.size * 1000 / sample_rate))
            return [(0, duration_ms, 0)]

        threshold = max(peak * 0.14, 1e-4)
        active = rms >= threshold

        turns: list[tuple[int, int]] = []
        in_turn = False
        start_f = 0
        for i, flag in enumerate(active):
            if flag and not in_turn:
                in_turn = True
                start_f = i
            elif not flag and in_turn:
                in_turn = False
                s_ms = int(start_f * self.hop_ms)
                e_ms = int(i * self.hop_ms + self.frame_ms)
                if turns and s_ms - turns[-1][1] <= self.max_gap_ms:
                    turns[-1] = (turns[-1][0], e_ms)
                else:
                    turns.append((s_ms, e_ms))
        if in_turn:
            s_ms = int(start_f * self.hop_ms)
            e_ms = int(mono.size * 1000 / sample_rate)
            if turns and s_ms - turns[-1][1] <= self.max_gap_ms:
                turns[-1] = (turns[-1][0], e_ms)
            else:
                turns.append((s_ms, e_ms))

        turns = [(s, e) for s, e in turns if e - s >= self.min_turn_ms]
        if not turns:
            duration_ms = max(1, int(mono.size * 1000 / sample_rate))
            return [(0, duration_ms, 0)]

        # 2. 구간별 음향 특징 추출 (대역 에너지 분포 + 스펙트럼 중심 + 영교차율)
        cap = (
            max(1, min(num_speakers, self.max_speakers))
            if num_speakers is not None and num_speakers > 0
            else self.max_speakers
        )
        centroids: list[np.ndarray] = []
        counts: list[int] = []
        results: list[tuple[int, int, int]] = []

        for s_ms, e_ms in turns:
            s_idx = max(0, int(s_ms * sample_rate / 1000))
            e_idx = min(mono.size, int(e_ms * sample_rate / 1000))
            feat = self._extract_feature(mono[s_idx:e_idx], sample_rate)
            if not centroids:
                centroids.append(feat)
                counts.append(1)
                results.append((s_ms, e_ms, 0))
                continue

            sims = [float(np.dot(feat, c)) for c in centroids]
            best_idx = int(np.argmax(sims))
            if sims[best_idx] >= self.similarity_threshold or len(centroids) >= cap:
                # 이동 평균으로 클러스터 대표 벡터 갱신
                n = counts[best_idx]
                updated = (centroids[best_idx] * n + feat) / (n + 1)
                norm = float(np.linalg.norm(updated))
                centroids[best_idx] = updated / norm if norm > 1e-8 else updated
                counts[best_idx] = n + 1
                results.append((s_ms, e_ms, best_idx))
            else:
                new_idx = len(centroids)
                centroids.append(feat)
                counts.append(1)
                results.append((s_ms, e_ms, new_idx))

        return results

    @staticmethod
    def _extract_feature(chunk: np.ndarray, sample_rate: int) -> np.ndarray:
        if chunk.size < 64:
            vec = np.ones(14, dtype=np.float32)
            return vec / float(np.linalg.norm(vec))

        window = np.hanning(min(chunk.size, 4096)).astype(np.float32)
        seg = chunk[: window.size] * window
        spec = np.abs(np.fft.rfft(seg)) + 1e-7
        freqs = np.fft.rfftfreq(seg.size, d=1.0 / sample_rate)

        # 음성 핵심 대역(80Hz ~ 4800Hz)을 12개 로그 간격 밴드로 집계
        edges = np.geomspace(80.0, min(4800.0, sample_rate / 2.0 - 1.0), 13)
        bands = np.empty(12, dtype=np.float32)
        for i in range(12):
            mask = (freqs >= edges[i]) & (freqs < edges[i + 1])
            bands[i] = float(np.log1p(np.mean(spec[mask]))) if np.any(mask) else 0.0

        # 스펙트럼 중심 주파수 & 영교차율 (성별/음색 변화 민감)
        centroid = float(np.sum(freqs * spec) / np.sum(spec)) / 4000.0
        zcr = float(np.mean(np.abs(np.diff(np.signbit(chunk).astype(np.float32))))) * 4.0
        vec = np.concatenate([bands, np.array([centroid, zcr], dtype=np.float32)])
        norm = float(np.linalg.norm(vec))
        return vec / norm if norm > 1e-8 else vec


@dataclass
class ScriptedDiarizer:
    """`ASR_BACKEND=fake` 시연·개발용 화자 분리기.

    가짜 대본(`FAKE_SCRIPT`) 구간에 순차 익명 화자(0, 1, 2)를 매겨
    오프라인 대면 회의의 `사람 1`·`사람 2`·`사람 3` 분류 흐름을 검증한다.
    """

    def diarize(
        self, samples: np.ndarray, sample_rate: int, *, num_speakers: int | None = None
    ) -> list[tuple[int, int, int]]:
        from teamflow.pipeline.runtime import FAKE_SCRIPT

        speakers = max(2, min(num_speakers or 3, 3))
        return [
            (start_ms, end_ms, i % speakers)
            for i, (start_ms, end_ms, _text, _conf) in enumerate(FAKE_SCRIPT)
        ]
