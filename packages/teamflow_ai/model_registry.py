"""단일 RTX 4090 GPU 메모리 조정기 (ModelRegistry).

실시간 자막(faster-whisper)·번역(TranslateGemma/NLLB/Qwen)·임베딩(bge-m3)·
배치 전사(Qwen3-ASR-1.7B)·화자분리(pyannote)·LLM(Qwen2.5)을
슬롯별로 지연 로드하고, 유휴 TTL 초과 또는 명시적 언로드 요청 시
안전하게 VRAM 을 회수한다.
"""

from __future__ import annotations

import gc
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from teamflow_ai.telemetry import read_gpu_snapshot

logger = logging.getLogger(__name__)


@dataclass
class LoadedSlot:
    key: str
    model_name: str
    tier: str  # "realtime" | "semantic" | "batch"
    instance: Any
    loaded_at: float
    last_used_at: float
    estimated_vram_mb: int
    idle_ttl_sec: float


def release_cuda_memory() -> None:
    """Python GC 및 PyTorch CUDA 캐시를 회수한다."""
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
            torch.cuda.ipc_collect()
    except Exception:
        pass


class ModelRegistry:
    """스레드 안전한 GPU 모델 레지스트리 & LRU/TTL 메모리 관리자."""

    def __init__(self, *, vram_soft_limit_mb: int = 21_500) -> None:
        self._lock = threading.RLock()
        self._slots: dict[str, LoadedSlot] = {}
        self._vram_soft_limit_mb = vram_soft_limit_mb

    def get_or_load(
        self,
        key: str,
        *,
        model_name: str,
        tier: str,
        estimated_vram_mb: int,
        idle_ttl_sec: float,
        loader: Callable[[], Any],
    ) -> Any:
        """슬롯에 이미 로드된 모델을 반환하거나, 필요 시 여유 VRAM 확보 후 로드한다."""
        with self._lock:
            existing = self._slots.get(key)
            if existing is not None and existing.model_name == model_name:
                existing.last_used_at = time.time()
                return existing.instance

            # 같은 슬롯에 다른 모델이 올라와 있으면 먼저 교체 해제
            if existing is not None:
                self._unload_locked(key)

            # 유휴 만료 슬롯부터 선제 회수
            self.evict_expired()

            # 예산 초과 위험 시 batch → semantic 순으로 오래된 슬롯 회수
            self._ensure_headroom_locked(needed_mb=estimated_vram_mb, protect_key=key)

            logger.info(
                "AI 모델 로드 시작: slot=%s model=%s tier=%s (~%d MB)",
                key,
                model_name,
                tier,
                estimated_vram_mb,
            )
            t0 = time.perf_counter()
            instance = loader()
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            now = time.time()
            self._slots[key] = LoadedSlot(
                key=key,
                model_name=model_name,
                tier=tier,
                instance=instance,
                loaded_at=now,
                last_used_at=now,
                estimated_vram_mb=estimated_vram_mb,
                idle_ttl_sec=idle_ttl_sec,
            )
            logger.info("AI 모델 로드 완료: slot=%s model=%s (%dms)", key, model_name, elapsed_ms)
            return instance

    def _ensure_headroom_locked(self, *, needed_mb: int, protect_key: str) -> None:
        estimated_used = sum(s.estimated_vram_mb for s in self._slots.values())
        if estimated_used + needed_mb <= self._vram_soft_limit_mb:
            return
        # 배치 모델부터 가장 오래 안 쓴 순서로 내린다 (실시간 자막 모델 보호)
        tier_priority = {"batch": 0, "semantic": 1, "realtime": 2}
        victims = sorted(
            (s for s in self._slots.values() if s.key != protect_key),
            key=lambda s: (tier_priority.get(s.tier, 1), s.last_used_at),
        )
        for slot in victims:
            if estimated_used + needed_mb <= self._vram_soft_limit_mb:
                break
            logger.info(
                "VRAM 확보를 위해 유휴 모델 언로드: slot=%s model=%s",
                slot.key,
                slot.model_name,
            )
            estimated_used -= slot.estimated_vram_mb
            self._unload_locked(slot.key)

    def _unload_locked(self, key: str) -> bool:
        slot = self._slots.pop(key, None)
        if slot is None:
            return False
        del slot
        release_cuda_memory()
        return True

    def unload(self, key: str | None = None) -> list[str]:
        """특정 슬롯 또는 전체 슬롯을 VRAM 에서 즉시 해제한다."""
        with self._lock:
            if key is not None:
                return [key] if self._unload_locked(key) else []
            keys = list(self._slots.keys())
            self._slots.clear()
            if keys:
                release_cuda_memory()
            return keys

    def evict_expired(self) -> list[str]:
        """유휴 TTL 을 초과한 모델을 자동 언로드한다."""
        now = time.time()
        evicted: list[str] = []
        with self._lock:
            for key, slot in list(self._slots.items()):
                if slot.idle_ttl_sec > 0 and (now - slot.last_used_at) >= slot.idle_ttl_sec:
                    self._unload_locked(key)
                    evicted.append(key)
        return evicted

    def status(self) -> dict[str, Any]:
        """GPU 하드웨어 상태 + 현재 적재된 모델 슬롯 요약."""
        gpu = read_gpu_snapshot()
        now = time.time()
        with self._lock:
            loaded = [
                {
                    "slot": s.key,
                    "model_name": s.model_name,
                    "tier": s.tier,
                    "estimated_vram_mb": s.estimated_vram_mb,
                    "idle_sec": round(max(0.0, now - s.last_used_at), 1),
                    "idle_ttl_sec": s.idle_ttl_sec,
                }
                for s in sorted(self._slots.values(), key=lambda x: x.key)
            ]
        return {
            "gpu": gpu.to_dict(),
            "vram_soft_limit_mb": self._vram_soft_limit_mb,
            "loaded_models": loaded,
        }


#: 프로세스 공유 싱글턴 레지스트리
registry = ModelRegistry()
