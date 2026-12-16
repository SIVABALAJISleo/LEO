"""
runtime/heterogeneous_scheduler/__init__.py
===========================================
Pillar 3b: Hybrid P-Core / E-Core Affinity Topology, Zero-Copy OpenCL
48-EU iGPU Buffer Pool, Thermal-Aware Pacer, and Adaptive Heterogeneous Scheduler.
"""

from .topology import (
    HybridTopology,
    HybridTopologyManager,
)
from .igpu_opencl_pool import (
    OpenClExecutionMetrics,
    ZeroCopyOpenCLPool,
)
from .thermal_pacer import (
    PacingAdjustment,
    ThermalAwarePacer,
    ThermalSample,
)
from .scheduler import (
    HeterogeneousDispatchReport,
    HeterogeneousScheduler,
)

__all__ = [
    "HeterogeneousDispatchReport",
    "HeterogeneousScheduler",
    "HybridTopology",
    "HybridTopologyManager",
    "OpenClExecutionMetrics",
    "PacingAdjustment",
    "ThermalAwarePacer",
    "ThermalSample",
    "ZeroCopyOpenCLPool",
]
