"""로컬 NVIDIA GPU / RTX 4090 실시간 텔레메트리.

`pynvml`(nvidia-ml-py) → `torch.cuda` → CPU 폴백 순서로 안전하게 조회하므로
GPU 가 없는 CI 러너에서도 절대 예외를 내지 않는다.
"""

from __future__ import annotations

import platform
from dataclasses import asdict, dataclass
from typing import Any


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


def read_gpu_snapshot() -> GpuSnapshot:
    """현재 GPU 메모리·온도·사용률 스냅샷을 반환한다."""
    cuda_ver: str | None = None
    try:
        import torch

        if torch.cuda.is_available():
            cuda_ver = getattr(torch.version, "cuda", None)
    except Exception:
        cuda_ver = None

    # 1순위: NVML (드라이버 레벨 실사용량·온도·사용률까지 정확)
    try:
        import pynvml

        pynvml.nvmlInit()
        try:
            handle = pynvml.nvmlDeviceGetHandleByIndex(0)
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
        finally:
            pynvml.nvmlShutdown()
    except Exception:
        pass

    # 2순위: torch.cuda
    try:
        import torch

        if torch.cuda.is_available():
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
