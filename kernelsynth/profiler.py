"""kernelsynth/profiler.py: Stage 1 hardware ISA, cache, and OpenCL EU profiler."""

from __future__ import annotations

import os
import platform
from dataclasses import asdict, dataclass
from typing import Any, Dict, Optional

import psutil


@dataclass(frozen=True)
class HardwareTargetProfile:
    arch_tag: str
    os_name: str
    cpu_brand: str
    physical_cores: int
    logical_threads: int
    avx2: bool
    fma: bool
    f16c: bool
    openmp: bool
    opencl_gpu_name: Optional[str]
    opencl_eus: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def profile_target() -> HardwareTargetProfile:
    cpu_brand = platform.processor() or platform.machine()
    avx2, fma, f16c = False, False, False
    try:
        from backend.hardware.detector import HardwareDetector

        p = HardwareDetector().get_system_profile()
        cpu_brand = p.cpu.processor or cpu_brand
        avx2 = bool(p.cpu.avx2)
        fma = bool(p.cpu.fma)
        f16c = bool(p.cpu.f16c)
    except Exception:
        if platform.machine().lower() in ("amd64", "x86_64"):
            avx2 = fma = f16c = True

    ocl_name = None
    ocl_eus = 0
    try:
        import pyopencl as cl  # type: ignore

        for plat in cl.get_platforms():
            devs = plat.get_devices(device_type=cl.device_type.GPU)
            if devs:
                ocl_name = devs[0].name.strip()
                ocl_eus = int(devs[0].max_compute_units)
                break
    except Exception:
        pass

    arch_bits = "avx2_fma" if (avx2 and fma) else platform.machine().lower()
    arch_tag = f"{platform.system().lower()}_{arch_bits}"
    return HardwareTargetProfile(
        arch_tag=arch_tag,
        os_name=platform.system(),
        cpu_brand=cpu_brand,
        physical_cores=int(psutil.cpu_count(logical=False) or os.cpu_count() or 1),
        logical_threads=int(psutil.cpu_count(logical=True) or os.cpu_count() or 1),
        avx2=avx2,
        fma=fma,
        f16c=f16c,
        openmp=True,
        opencl_gpu_name=ocl_name,
        opencl_eus=ocl_eus,
    )
