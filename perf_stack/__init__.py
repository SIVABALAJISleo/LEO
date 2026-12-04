"""
perf_stack
==========
Project LEO Future Software & Performance Stack runtime modules (Layers 2, 3, 5, 6)
plus shared configuration loader and numeric correctness verification gate.
"""

from perf_stack.config import PerfConfig, get_config, load_config
from perf_stack.numerics import NumericsError, NumericsReport, verify_numerics

__all__ = [
    "PerfConfig",
    "load_config",
    "get_config",
    "NumericsError",
    "NumericsReport",
    "verify_numerics",
]
