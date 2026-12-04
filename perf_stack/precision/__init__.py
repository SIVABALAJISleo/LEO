"""perf_stack/precision: Layer 5 Veltkamp-Ozaki FP64-via-FP32, OpenCL FP64-via-FP32, AVX2 VPMADDUBSW BF16, and auto-selector."""

from perf_stack.precision.matmul_engine import PrecisionResult, matmul, run_precision_suite

__all__ = ["PrecisionResult", "matmul", "run_precision_suite"]
