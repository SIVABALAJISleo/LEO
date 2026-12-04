"""
bench
=====
Layers 0-1 measurement harness, empirical STREAM/compute roofline model,
TaskMetrics schema, dashboard generator, and master all-layers runner.
"""

from bench.harness import BenchmarkHarness, HarnessStats
from bench.metrics import TaskMetrics, generate_dashboard_md, load_registry, save_registry
from bench.roofline import RooflineProfile, measure_roofline

__all__ = [
    "BenchmarkHarness",
    "HarnessStats",
    "TaskMetrics",
    "generate_dashboard_md",
    "load_registry",
    "save_registry",
    "RooflineProfile",
    "measure_roofline",
]
