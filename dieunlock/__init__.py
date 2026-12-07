"""LEO-DieUnlock: On-Die Hardware Accelerator Fabric (AVX-VNNI, iGPU DP4A, SHA-NI)."""

from .dieunlock_engine import run_dieunlock_suite

__all__ = ["run_dieunlock_suite"]
