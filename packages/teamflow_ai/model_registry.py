"""단일 RTX 4090 GPU 메모리 조정기 (ModelRegistry).

실시간 자막(faster-whisper)·번역(TranslateGemma/NLLB/Qwen)·임베딩(bge-m3)·
배치 전사(Qwen3-ASR-1.7B)·화자분리(pyannote)·LLM(Qwen2.5)을
슬롯별로 지연 로드하고, 유휴 TTL 초과 또는 명시적 언로드 요청 시
추론 중인 슬롯을 보호하면서 안전하게 VRAM 을 회수한다.
"""

from __future__ import annotations

import gc
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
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
    unloader: Callable[[Any], None] | None = None
    in_use: int = 0
    infer_lock: threading.RLock = field(default_factory=threading.RLock)


def _detach_instance_memory(instance: Any) -> None:
    """PyTorch / Accelerate / CTranslate2 모델 참조를 끊어 VRAM 반환을 보장한다."""
    if instance is None:
        return
    # tuple/list (예: (tokenizer, model)) 재귀 처리
    if isinstance(instance, (tuple, list)):
        for item in instance:
            _detach_instance_memory(item)
        return

    # faster-whisper WhisperModel -> 내부 ctranslate2.models.Whisper.unload_model()
    ct2_inner = getattr(instance, "model", None)
    if ct2_inner is not None and hasattr(ct2_inner, "unload_model"):
        with suppress(Exception):
            ct2_inner.unload_model()

    # Qwen3Transcriber 같은 래퍼 객체의 내부 참조 해제
    for attr in ("_model", "_processor", "model"):
        inner = getattr(instance, attr, None)
        if inner is not None and inner is not instance and attr != "model":
            _detach_instance_memory(inner)
            with suppress(Exception):
                setattr(instance, attr, None)

    # HuggingFace accelerate hook 순환 참조 제거 후 CPU 이동/파라미터 해제
    with suppress(Exception):
        from accelerate.hooks import remove_hook_from_module

        if hasattr(instance, "_hf_hook") or hasattr(instance, "hf_device_map"):
            remove_hook_from_module(instance, recurse=True)

    with suppress(Exception):
        import torch

        if isinstance(instance, torch.nn.Module):
            try:
                instance.to("meta")
            except Exception:
                with suppress(Exception):
                    instance.cpu()


def release_cuda_memory() -> None:
    """Python GC 및 PyTorch CUDA 캐시를 동기화 후 완전히 회수한다."""
    gc.collect()
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.synchronize()
            torch.cuda.empty_cache()
            torch.cuda.ipc_collect()
    except Exception:
        pass


class ModelRegistry:
    """스레드 안전한 GPU 모델 레지스트리 & LRU/TTL 메모리 관리자.

    - 메타데이터 락(`_lock`)은 짧게만 점유하고, 무거운 모델 로딩(`loader()`)은
      슬롯별 로딩 락(`_slot_load_locks`)으로 분리해 `/health`·`/v1/gpu/status`가
      콜드 로딩 중에도 절대 블로킹되지 않는다.
    - `acquire()` 컨텍스트 매니저로 `in_use` 참조 카운트와 슬롯별 추론 락을
      유지해 추론 도중 강제 축출·멀티스레드 데이터 레이스를 차단한다.
    """

    def __init__(
        self,
        *,
        vram_soft_limit_mb: int = 21_500,
        min_free_headroom_mb: int = 1024,
    ) -> None:
        self._lock = threading.RLock()
        self._slot_load_locks: dict[str, threading.Lock] = {}
        self._slots: dict[str, LoadedSlot] = {}
        self._vram_soft_limit_mb = vram_soft_limit_mb
        self._min_free_headroom_mb = min_free_headroom_mb

    def _get_load_lock(self, key: str) -> threading.Lock:
        with self._lock:
            lock = self._slot_load_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._slot_load_locks[key] = lock
            return lock

    def _load_slot(
        self,
        key: str,
        *,
        model_name: str,
        tier: str,
        estimated_vram_mb: int,
        idle_ttl_sec: float,
        loader: Callable[[], Any],
        unloader: Callable[[Any], None] | None = None,
    ) -> LoadedSlot:
        # 1) 빠른 경로: 이미 같은 모델이 올라와 있으면 메타데이터 락만 짧게 사용
        with self._lock:
            existing = self._slots.get(key)
            if existing is not None and existing.model_name == model_name:
                existing.last_used_at = time.time()
                return existing

        # 2) 느린 경로: 슬롯별 로딩 락을 잡고 전역 메타데이터 락 바깥에서 모델 로드
        load_lock = self._get_load_lock(key)
        with load_lock:
            with self._lock:
                existing = self._slots.get(key)
                if existing is not None and existing.model_name == model_name:
                    existing.last_used_at = time.time()
                    return existing

            # 기존 다른 모델이 같은 슬롯에 있으면 해제 (추론 중이면 잠깐 대기 불가 시 교체)
            to_dispose: list[LoadedSlot] = []
            gpu = read_gpu_snapshot()
            with self._lock:
                old = self._slots.get(key)
                if old is not None and old.in_use == 0:
                    self._slots.pop(key, None)
                    to_dispose.append(old)
                to_dispose.extend(self._pop_expired_locked())
                to_dispose.extend(
                    self._pop_headroom_victims_locked(
                        needed_mb=estimated_vram_mb,
                        protect_key=key,
                        gpu_free_mb=gpu.vram_free_mb if gpu.available else None,
                    )
                )
            if to_dispose:
                self._dispose_slots(to_dispose)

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
            slot = LoadedSlot(
                key=key,
                model_name=model_name,
                tier=tier,
                instance=instance,
                loaded_at=now,
                last_used_at=now,
                estimated_vram_mb=estimated_vram_mb,
                idle_ttl_sec=idle_ttl_sec,
                unloader=unloader,
            )
            replaced: LoadedSlot | None = None
            with self._lock:
                replaced = self._slots.get(key)
                self._slots[key] = slot
            if replaced is not None and replaced.in_use == 0:
                self._dispose_slots([replaced])
            logger.info("AI 모델 로드 완료: slot=%s model=%s (%dms)", key, model_name, elapsed_ms)
            return slot

    def get_or_load(
        self,
        key: str,
        *,
        model_name: str,
        tier: str,
        estimated_vram_mb: int,
        idle_ttl_sec: float,
        loader: Callable[[], Any],
        unloader: Callable[[Any], None] | None = None,
    ) -> Any:
        """슬롯에 이미 로드된 모델을 반환하거나, 필요 시 여유 VRAM 확보 후 로드한다."""
        return self._load_slot(
            key,
            model_name=model_name,
            tier=tier,
            estimated_vram_mb=estimated_vram_mb,
            idle_ttl_sec=idle_ttl_sec,
            loader=loader,
            unloader=unloader,
        ).instance

    @contextmanager
    def acquire(
        self,
        key: str,
        *,
        model_name: str,
        tier: str,
        estimated_vram_mb: int,
        idle_ttl_sec: float,
        loader: Callable[[], Any],
        unloader: Callable[[Any], None] | None = None,
        exclusive: bool = True,
    ) -> Iterator[Any]:
        """모델을 안전하게 대여한다(추론 중 축출 방지 + 선택적 슬롯 배타 추론 락)."""
        slot = self._load_slot(
            key,
            model_name=model_name,
            tier=tier,
            estimated_vram_mb=estimated_vram_mb,
            idle_ttl_sec=idle_ttl_sec,
            loader=loader,
            unloader=unloader,
        )
        with self._lock:
            slot.in_use += 1
            slot.last_used_at = time.time()
        try:
            if exclusive:
                with slot.infer_lock:
                    yield slot.instance
            else:
                yield slot.instance
        finally:
            with self._lock:
                slot.in_use = max(0, slot.in_use - 1)
                slot.last_used_at = time.time()

    def _pop_headroom_victims_locked(
        self,
        *,
        needed_mb: int,
        protect_key: str,
        gpu_free_mb: int | None = None,
    ) -> list[LoadedSlot]:
        estimated_used = sum(s.estimated_vram_mb for s in self._slots.values())
        over_soft = (estimated_used + needed_mb) > self._vram_soft_limit_mb
        short_real_vram = (
            gpu_free_mb is not None
            and gpu_free_mb > 0
            and gpu_free_mb < (needed_mb + self._min_free_headroom_mb)
        )
        if not over_soft and not short_real_vram:
            return []

        tier_priority = {"batch": 0, "semantic": 1, "realtime": 2}
        victims = sorted(
            (s for s in self._slots.values() if s.key != protect_key and s.in_use == 0),
            key=lambda s: (tier_priority.get(s.tier, 1), s.last_used_at),
        )
        reclaimed: list[LoadedSlot] = []
        est_free = (
            gpu_free_mb
            if gpu_free_mb is not None
            else self._vram_soft_limit_mb - estimated_used
        )
        for slot in victims:
            soft_ok = (estimated_used + needed_mb) <= self._vram_soft_limit_mb
            real_ok = gpu_free_mb is None or est_free >= (needed_mb + self._min_free_headroom_mb)
            if soft_ok and real_ok:
                break
            logger.info(
                "VRAM 확보를 위해 유휴 모델 언로드: slot=%s model=%s",
                slot.key,
                slot.model_name,
            )
            popped = self._slots.pop(slot.key, None)
            if popped is not None:
                estimated_used -= popped.estimated_vram_mb
                est_free += popped.estimated_vram_mb
                reclaimed.append(popped)
        return reclaimed

    def _pop_expired_locked(self) -> list[LoadedSlot]:
        now = time.time()
        ttl_floor = 0.0
        raw_floor = (os.environ.get("AI_HUB_EXHIBITION_TTL_SEC") or "").strip()
        if raw_floor:
            try:
                ttl_floor = max(0.0, float(raw_floor))
            except ValueError:
                ttl_floor = 0.0
        expired: list[LoadedSlot] = []
        for key, slot in list(self._slots.items()):
            effective_ttl = max(slot.idle_ttl_sec, ttl_floor) if slot.idle_ttl_sec > 0 else 0.0
            if (
                slot.in_use == 0
                and effective_ttl > 0
                and (now - slot.last_used_at) >= effective_ttl
            ):
                popped = self._slots.pop(key, None)
                if popped is not None:
                    expired.append(popped)
        return expired

    def _dispose_slots(self, slots: list[LoadedSlot]) -> None:
        if not slots:
            return
        for slot in slots:
            try:
                if slot.unloader is not None:
                    slot.unloader(slot.instance)
                _detach_instance_memory(slot.instance)
            except Exception as exc:
                logger.debug("슬롯(%s) 정리 중 경고: %s", slot.key, exc)
            slot.instance = None
        slots.clear()
        release_cuda_memory()

    def unload(self, key: str | None = None) -> list[str]:
        """특정 슬롯 또는 전체 유휴 슬롯을 VRAM 에서 즉시 해제한다."""
        to_dispose: list[LoadedSlot] = []
        unloaded_keys: list[str] = []
        with self._lock:
            if key is not None:
                slot = self._slots.get(key)
                if slot is not None and slot.in_use == 0:
                    self._slots.pop(key, None)
                    to_dispose.append(slot)
                    unloaded_keys.append(key)
            else:
                for k, slot in list(self._slots.items()):
                    if slot.in_use == 0:
                        self._slots.pop(k, None)
                        to_dispose.append(slot)
                        unloaded_keys.append(k)
        if to_dispose:
            self._dispose_slots(to_dispose)
        return unloaded_keys

    def evict_expired(self) -> list[str]:
        """유휴 TTL 을 초과한 모델을 자동 언로드한다."""
        with self._lock:
            expired = self._pop_expired_locked()
            keys = [s.key for s in expired]
        if expired:
            self._dispose_slots(expired)
        return keys

    def status(self) -> dict[str, Any]:
        """GPU 하드웨어 상태 + 현재 적재된 모델 슬롯 요약(콜드 로딩 중에도 논블로킹)."""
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
                    "in_use": s.in_use,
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
