"""로컬 NVIDIA GPU / RTX 4090 실시간 텔레메트리.

`pynvml`(nvidia-ml-py) → `torch.cuda` → CPU 폴백 순서로 안전하게 조회하므로
GPU 가 없는 CI 러너에서도 절대 예외를 내지 않는다.
"""

from __future__ import annotations

import atexit
import os
import platform
import sys
import threading
from dataclasses import asdict, dataclass
from typing import Any

_NVML_LOCK = threading.Lock()
_NVML_INITIALIZED = False
_NVML_AVAILABLE: bool | None = None


def _shutdown_nvml() -> None:
    global _NVML_INITIALIZED
    with _NVML_LOCK:
        if not _NVML_INITIALIZED:
            return
        try:
            import pynvml

            pynvml.nvmlShutdown()
        except Exception:
            pass
        finally:
            _NVML_INITIALIZED = False


def _ensure_nvml() -> Any | None:
    """NVML 을 프로세스 수명당 1회만 스레드 안전하게 초기화한다."""
    global _NVML_INITIALIZED, _NVML_AVAILABLE
    if _NVML_AVAILABLE is False:
        return None
    with _NVML_LOCK:
        if _NVML_AVAILABLE is False:
            return None
        try:
            import pynvml
        except Exception:
            _NVML_AVAILABLE = False
            return None
        if not _NVML_INITIALIZED:
            try:
                pynvml.nvmlInit()
                _NVML_INITIALIZED = True
                _NVML_AVAILABLE = True
                atexit.register(_shutdown_nvml)
            except Exception:
                _NVML_AVAILABLE = False
                return None
        return pynvml


def _resolve_nvml_device_index() -> int:
    raw = (os.environ.get("CUDA_VISIBLE_DEVICES") or "").strip()
    if raw:
        first = raw.split(",")[0].strip()
        if first.isdigit():
            return int(first)
    return 0


@dataclass(frozen=True, slots=True)
class GpuSnapshot:
    available: bool
    device_name: str
    cuda_version: str | None
    vram_total_mb: int
    vram_used_mb: int
    vram_free_mb: int
    utilization_pct: int | None
    temperature_c: int | None
    driver_version: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _loaded_torch_cuda_version() -> str | None:
    """이미 임포트된 torch 에서만 CUDA 버전을 읽어 불필요한 대용량 DLL 로드를 피한다."""
    torch_mod = sys.modules.get("torch")
    if torch_mod is None:
        return None
    try:
        if torch_mod.cuda.is_available():
            return getattr(torch_mod.version, "cuda", None)
    except Exception:
        return None
    return None


def read_gpu_snapshot() -> GpuSnapshot:
    """현재 GPU 메모리·온도·사용률 스냅샷을 반환한다."""
    cuda_ver = _loaded_torch_cuda_version()

    # 1순위: NVML (1회 초기화 후 스레드 안전하게 조회 — torch 냉기동 없이 <1ms)
    pynvml = _ensure_nvml()
    if pynvml is not None:
        try:
            with _NVML_LOCK:
                idx = _resolve_nvml_device_index()
                handle = pynvml.nvmlDeviceGetHandleByIndex(idx)
                raw_name = pynvml.nvmlDeviceGetName(handle)
                name = (
                    raw_name.decode("utf-8", errors="replace")
                    if isinstance(raw_name, bytes)
                    else str(raw_name)
                )
                mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
                util = pynvml.nvmlDeviceGetUtilizationRates(handle)
                temp = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
                raw_driver = pynvml.nvmlSystemGetDriverVersion()
                driver = (
                    raw_driver.decode("utf-8", errors="replace")
                    if isinstance(raw_driver, bytes)
                    else str(raw_driver)
                )
                if cuda_ver is None:
                    try:
                        raw_cuda = int(pynvml.nvmlSystemGetCudaDriverVersion_v2())
                        if raw_cuda > 0:
                            cuda_ver = f"{raw_cuda // 1000}.{(raw_cuda % 1000) // 10}"
                    except Exception:
                        pass
            return GpuSnapshot(
                available=True,
                device_name=name,
                cuda_version=cuda_ver,
                vram_total_mb=int(mem.total // (1024 * 1024)),
                vram_used_mb=int(mem.used // (1024 * 1024)),
                vram_free_mb=int(mem.free // (1024 * 1024)),
                utilization_pct=int(util.gpu),
                temperature_c=int(temp),
                driver_version=driver,
            )
        except Exception:
            pass

    # 2순위: torch.cuda (fake 모드에서는 불필요한 torch DLL 임포트를 피한다)
    fake_mode = (os.environ.get("TEAMFLOW_AI_FAKE") or "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if not fake_mode or "torch" in sys.modules:
        try:
            import torch

            if torch.cuda.is_available():
                if cuda_ver is None:
                    cuda_ver = getattr(torch.version, "cuda", None)
                free_b, total_b = torch.cuda.mem_get_info(0)
                used_b = max(0, total_b - free_b)
                return GpuSnapshot(
                    available=True,
                    device_name=torch.cuda.get_device_name(0),
                    cuda_version=cuda_ver,
                    vram_total_mb=int(total_b // (1024 * 1024)),
                    vram_used_mb=int(used_b // (1024 * 1024)),
                    vram_free_mb=int(free_b // (1024 * 1024)),
                    utilization_pct=None,
                    temperature_c=None,
                    driver_version=None,
                )
        except Exception:
            pass

    return GpuSnapshot(
        available=False,
        device_name=f"CPU ({platform.processor() or platform.machine()})",
        cuda_version=None,
        vram_total_mb=0,
        vram_used_mb=0,
        vram_free_mb=0,
        utilization_pct=None,
        temperature_c=None,
        driver_version=None,
    )
