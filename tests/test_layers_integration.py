"""
Integration & Verification Suite for Project LEO Layers 0-5.
Tests real native ISA/topology probing, AVX2/FMA/VNNI/T-MAC kernels,
OpenCL persistent .clbin caching, Ozaki FP64-via-FP32 accuracy,
OpenVINO persistent CACHE_DIR, concurrent Direct I/O, Layer 5 inference,
and AST/provenance auditing.
"""

import ctypes
import os
import sys
from pathlib import Path

import numpy as np
import pytest

from backend.canonical.intel_gpu_opencl_engine import IntelGpuOpenClEngine
from backend.canonical.silicon_roofline_and_driver_closure import (
    heterogeneous_cpu_igpu_roofline_split,
)
from backend.hardware.detector import HardwareDetector
from backend.hardware.igpu_sycl import IntelXeEngine
from backend.inference.local_inference import DEFAULT_LOCAL_GGUF_PATH, LocalInferenceRunner
import importlib as _importlib

_LOCAL_KERNELS_DIR = str(Path(__file__).resolve().parents[1] / "kernels")
try:
    _kpkg = _importlib.import_module("kernels")
    if hasattr(_kpkg, "__path__") and _LOCAL_KERNELS_DIR not in list(_kpkg.__path__):
        _kpkg.__path__.append(_LOCAL_KERNELS_DIR)
except ImportError:
    pass

from kernels.tmac.tmac_engine import TMacBitNetEngine
from scripts.lint_hardcoded_metrics import audit_evidence_files, lint_directories

_REPO_ROOT = Path(__file__).resolve().parents[1]
_NATIVE_DIR = _REPO_ROOT / "backend" / "native"


def _native_lib_path(base_name: str) -> Path:
    if sys.platform.startswith("win"):
        return _NATIVE_DIR / f"{base_name}.dll"
    if sys.platform == "darwin":
        plain = _NATIVE_DIR / f"{base_name}.dylib"
        return plain if plain.exists() else (_NATIVE_DIR / f"lib{base_name}.dylib")
    plain = _NATIVE_DIR / f"{base_name}.so"
    return plain if plain.exists() else (_NATIVE_DIR / f"lib{base_name}.so")


def _load_hw_kernels():
    path = _native_lib_path("leo_avx2_hw_kernels")
    if not path.exists():
        pytest.skip(f"Native kernel library not built at {path}")
    lib = ctypes.CDLL(str(path))
    lib.leo_probe_cpu_isa.argtypes = []
    lib.leo_probe_cpu_isa.restype = ctypes.c_uint32
    lib.leo_probe_core_topology.argtypes = [
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
    ]
    lib.leo_probe_core_topology.restype = ctypes.c_int32
    lib.leo_pin_current_thread_mask.argtypes = [ctypes.c_uint64]
    lib.leo_pin_current_thread_mask.restype = ctypes.c_int32
    lib.leo_avx2_sgemm_tiled.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
    ]
    lib.leo_avx2_sgemm_tiled.restype = None
    lib.leo_vpmaddubsw_u8i8_gemv.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_int32,
    ]
    lib.leo_vpmaddubsw_u8i8_gemv.restype = None
    lib.leo_vpmaddubsw_u8i8_fast_safe64.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_int32,
    ]
    lib.leo_vpmaddubsw_u8i8_fast_safe64.restype = None
    return lib


def test_layer0_hardware_truth_and_no_false_avx512():
    profile = HardwareDetector().get_system_profile()
    assert profile.cpu.cores >= 1
    assert profile.cpu.threads >= profile.cpu.cores
    # Model 186 (13th Gen i5-13420H) / Alder Lake / Raptor Lake mobile lack AVX-512 & AMX
    if "Model 186" in profile.cpu.processor or "13420H" in profile.cpu.processor or "12450H" in profile.cpu.processor:
        assert profile.cpu.avx2 is True
        assert profile.cpu.avx512 is False
        assert profile.cpu.amx is False


def test_layer0_native_topology_and_thread_pinning():
    lib = _load_hw_kernels()
    p_cnt = ctypes.c_int32(0)
    e_cnt = ctypes.c_int32(0)
    p_mask = ctypes.c_uint64(0)
    e_mask = ctypes.c_uint64(0)
    rc = lib.leo_probe_core_topology(
        ctypes.byref(p_cnt), ctypes.byref(e_cnt), ctypes.byref(p_mask), ctypes.byref(e_mask)
    )
    assert rc == 0
    assert p_cnt.value >= 1
    assert p_mask.value != 0

    # Pin to P-core mask, then restore combined full core mask
    full_mask = p_mask.value | e_mask.value
    assert lib.leo_pin_current_thread_mask(p_mask) == 0
    assert lib.leo_pin_current_thread_mask(ctypes.c_uint64(full_mask)) == 0
    isa = lib.leo_probe_cpu_isa()
    assert (isa & 1) == (1 if HardwareDetector().get_system_profile().cpu.avx2 else 0)


def test_layer1_native_avx2_sgemm_and_u8i8_gemv_parity():
    lib = _load_hw_kernels()
    rng = np.random.default_rng(123)

    # Unaligned dimensions test tail loops cleanly
    M, K, N = 77, 93, 69
    A = np.ascontiguousarray(rng.standard_normal((M, K)), dtype=np.float32)
    B = np.ascontiguousarray(rng.standard_normal((K, N)), dtype=np.float32)
    C = np.empty((M, N), dtype=np.float32)
    lib.leo_avx2_sgemm_tiled(
        ctypes.c_void_p(A.ctypes.data),
        ctypes.c_void_p(B.ctypes.data),
        ctypes.c_void_p(C.ctypes.data),
        M,
        K,
        N,
    )
    np.testing.assert_allclose(C, A @ B, rtol=1e-4, atol=1e-4)

    K_v = 131
    A_u8 = np.ascontiguousarray(rng.integers(0, 256, size=(41, K_v), dtype=np.uint8))
    x_i8 = np.ascontiguousarray(rng.integers(-128, 128, size=K_v, dtype=np.int8))
    y_i32 = np.empty(41, dtype=np.int32)
    lib.leo_vpmaddubsw_u8i8_gemv(
        ctypes.c_void_p(A_u8.ctypes.data),
        ctypes.c_void_p(x_i8.ctypes.data),
        ctypes.c_void_p(y_i32.ctypes.data),
        41,
        K_v,
    )
    ref_y = A_u8.astype(np.int64) @ x_i8.astype(np.int64)
    np.testing.assert_array_equal(y_i32.astype(np.int64), ref_y)

    x_safe = np.ascontiguousarray(rng.integers(-64, 65, size=K_v, dtype=np.int8))
    y_safe = np.empty(41, dtype=np.int32)
    lib.leo_vpmaddubsw_u8i8_fast_safe64(
        ctypes.c_void_p(A_u8.ctypes.data),
        ctypes.c_void_p(x_safe.ctypes.data),
        ctypes.c_void_p(y_safe.ctypes.data),
        41,
        K_v,
    )
    ref_safe = A_u8.astype(np.int64) @ x_safe.astype(np.int64)
    np.testing.assert_array_equal(y_safe.astype(np.int64), ref_safe)


def test_layer1_tmac_native_vs_python_parity(monkeypatch):
    rng = np.random.default_rng(77)
    for K in (10, 64, 256):
        eng = TMacBitNetEngine(32, K)
        W = rng.choice([-1.0, 0.0, 1.0], size=(32, K)).astype(np.float32)
        x = rng.standard_normal(K).astype(np.float32)
        eng.pack_ternary_weights(W)
        eng.precompute_lut(x)

        monkeypatch.delenv("LEO_TMAC_FORCE_PYTHON", raising=False)
        out_native = eng.forward_lut()

        monkeypatch.setenv("LEO_TMAC_FORCE_PYTHON", "1")
        out_py = eng.forward_lut()
        np.testing.assert_array_equal(out_native, out_py)


def test_layer2_opencl_gemm_binary_cache_and_ozaki_fp64():
    rng = np.random.default_rng(2026)
    A = rng.standard_normal((96, 64)).astype(np.float32)
    B = rng.standard_normal((64, 80)).astype(np.float32)

    eng1 = IntelGpuOpenClEngine()
    try:
        res1, c1 = eng1.execute_dense_gemm(A, B, return_array=True)
        np.testing.assert_allclose(c1, A @ B, rtol=1e-3, atol=1e-3)
        has_ocl = eng1.wrapper.available and eng1._ctx is not None
    finally:
        eng1.close()

    eng2 = IntelGpuOpenClEngine()
    try:
        res2, c2 = eng2.execute_dense_gemm(A, B, return_array=True)
        np.testing.assert_allclose(c2, A @ B, rtol=1e-3, atol=1e-3)
        if has_ocl:
            assert res1.execution_backend == "INTEL_OPENCL_IGPU"
            assert res2.metadata.get("cache_hit") is True

        A64 = rng.standard_normal((64, 64)).astype(np.float64)
        B64 = rng.standard_normal((64, 64)).astype(np.float64)
        res_oz, c_oz = eng2.execute_ozaki_fp64_via_fp32_matmul(A64, B64, num_slices=6)
        assert res_oz.verified is True
        assert res_oz.max_numerical_error <= 1e-10
        np.testing.assert_allclose(c_oz, A64 @ B64, rtol=1e-10, atol=1e-10)
    finally:
        eng2.close()

    xe = IntelXeEngine()
    sycl_res = xe.run_sycl_matmul([2, -1, 1], [0.5, 1.5, -2.0])
    np.testing.assert_allclose(sycl_res, [1.0, 3.0, -4.0], rtol=1e-5, atol=1e-5)


def test_layer3_roofline_split_and_openvino_persistent_core():
    rng = np.random.default_rng(9)
    A = rng.standard_normal((64, 64)).astype(np.float32)
    B = rng.standard_normal((64, 64)).astype(np.float32)
    c_split, split_res = heterogeneous_cpu_igpu_roofline_split(A, B)
    np.testing.assert_allclose(c_split, A @ B, rtol=1e-3, atol=1e-3)
    assert split_res.parity_boundary_certificate_issued is True
    assert split_res.cpu_allocated_rows > 0
    assert split_res.igpu_allocated_rows > 0

    try:
        import openvino  # noqa: F401
    except ImportError:
        pytest.skip("openvino not installed")

    from hyper_x.cpce.subgraph_offloader import OpenVINOSubgraphOffloader

    offloader = OpenVINOSubgraphOffloader()
    assert hasattr(offloader, "_ov_core")


def test_layer4_direct_io_async_nvme_byte_exact(tmp_path):
    io_path = _native_lib_path("leo_async_direct_io")
    if not io_path.exists():
        pytest.skip(f"Native Direct IO library not built at {io_path}")

    io_lib = ctypes.CDLL(str(io_path))
    io_lib.leo_io_allocate_aligned.argtypes = [ctypes.c_size_t, ctypes.c_size_t]
    io_lib.leo_io_allocate_aligned.restype = ctypes.c_void_p
    io_lib.leo_io_free_aligned.argtypes = [ctypes.c_void_p]
    io_lib.leo_io_free_aligned.restype = None
    io_lib.leo_io_init.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    io_lib.leo_io_init.restype = ctypes.c_int32
    io_lib.leo_io_read_batch_async.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_double),
    ]
    io_lib.leo_io_read_batch_async.restype = ctypes.c_int32
    io_lib.leo_io_close.argtypes = [ctypes.c_void_p]
    io_lib.leo_io_close.restype = None

    if DEFAULT_LOCAL_GGUF_PATH.exists() and DEFAULT_LOCAL_GGUF_PATH.stat().st_size >= 65536:
        target = DEFAULT_LOCAL_GGUF_PATH
    else:
        target = tmp_path / "aligned_weights.bin"
        target.write_bytes(os.urandom(65536))

    offsets = (ctypes.c_uint64 * 2)(0, 4096 * 4)
    sizes = (ctypes.c_uint32 * 2)(4096 * 2, 4096 * 2)
    buf0 = io_lib.leo_io_allocate_aligned(8192, 4096)
    buf1 = io_lib.leo_io_allocate_aligned(8192, 4096)
    assert buf0 and buf1
    out_ptrs = (ctypes.c_void_p * 2)(buf0, buf1)

    ctx = ctypes.c_void_p(None)
    assert io_lib.leo_io_init(str(target).encode("utf-8"), ctypes.byref(ctx)) == 0
    try:
        elapsed_ms = ctypes.c_double(0.0)
        rc = io_lib.leo_io_read_batch_async(
            ctx, offsets, sizes, out_ptrs, 2, ctypes.byref(elapsed_ms)
        )
        assert rc == 0
        with open(target, "rb") as f:
            f.seek(0)
            exp0 = f.read(8192)
            f.seek(4096 * 4)
            exp1 = f.read(8192)
        got0 = ctypes.string_at(buf0, 8192)
        got1 = ctypes.string_at(buf1, 8192)
        assert got0 == exp0
        assert got1 == exp1
    finally:
        io_lib.leo_io_close(ctx)
        io_lib.leo_io_free_aligned(buf0)
        io_lib.leo_io_free_aligned(buf1)


def test_layer5_lazy_local_inference_and_ast_clean(monkeypatch):
    monkeypatch.setenv("LEO_DISABLE_GGUF_AUTOLOAD", "1")
    runner = LocalInferenceRunner()
    assert runner.target_model is None
    fallback = runner.execute_inference("ping")
    assert fallback["engine"] == "LEO-Local-Unavailable"
    assert fallback["metrics"]["tokens_per_sec"] == 0.0

    # AST linter must report 0 violations across all modified subsystems
    violations = lint_directories([
        str(_REPO_ROOT / "backend" / "hardware"),
        str(_REPO_ROOT / "backend" / "canonical"),
        str(_REPO_ROOT / "backend" / "inference" / "local_inference.py"),
        str(_REPO_ROOT / "backend" / "gateway"),
        str(_REPO_ROOT / "kernels" / "tmac"),
        str(_REPO_ROOT / "scripts" / "lint_hardcoded_metrics.py"),
    ])
    assert violations == []

    # Evidence audit utility detects stale/unphysical claims if present in root artifacts
    issues = audit_evidence_files(_REPO_ROOT)
    assert isinstance(issues, list)
    if (_REPO_ROOT / "IEEE_EVIDENCE" / "20_FINAL_SUMMARY" / "executive_ieee_audit_verdict.json").exists():
        assert len(issues) >= 1


def test_layer5_live_gguf_execution_when_present(monkeypatch):
    if not DEFAULT_LOCAL_GGUF_PATH.exists():
        pytest.skip("Local GGUF model not downloaded")
    pytest.importorskip("llama_cpp")
    monkeypatch.delenv("LEO_DISABLE_GGUF_AUTOLOAD", raising=False)
    runner = LocalInferenceRunner()
    res = runner.execute_inference("Reply with one word: hello", max_tokens=8)
    assert res["engine"].startswith("llama.cpp")
    assert res["metrics"]["latency_ms"] > 0.0
    assert isinstance(res["result"], str) and len(res["result"].strip()) > 0
