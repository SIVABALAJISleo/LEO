"""
leo_native_core
===============
Single compiled AVX2/FMA3/F16C/POPCNT/(runtime AVX-VNNI) native engine with
NumPy ctypes bindings. Builds cleanly offline on Windows via Rust #![no_std] +
rust-lld (LLVM 23) or via C++20 g++/OpenMP when present.

Unifies:
  - Pillar 1: Tile-major 2-bit/1.58-bit ternary VPSHUFB LUT GEMV (GIL-free tile
              parallelism via ThreadPoolExecutor), lossless 1.60 bpw (I1) 1->16
              VecLUT, runtime AVX-VNNI INT8 GEMV, binary hypervector VSA (XOR bind,
              cyclic rotate, POPCNT Hamming, majority bundling, top-1 query), plus
              entropy / bilateral / MeZo / FWHT.
  - Pillar 4: Incremental Dirty-DAG O(Delta) propagation with FNV-1a versioning
              and symbolic early-exit gates + entropy-gated lossless residual delta
              packing.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import os
import platform
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

TILE_M = 512

ISA_SSE42 = 1 << 0
ISA_POPCNT = 1 << 1
ISA_AVX2 = 1 << 2
ISA_FMA3 = 1 << 3
ISA_F16C = 1 << 4
ISA_AVX_VNNI = 1 << 5
ISA_SHA_NI = 1 << 6
ISA_AES_NI = 1 << 7

DAG_OP_INPUT = 0
DAG_OP_SCALE_BIAS = 1
DAG_OP_ADD_REDUCE = 2
DAG_OP_AFFINE_BLEND = 3
DAG_OP_CLAMP_RELU = 4
DAG_OP_CONST_SHORT = 5

_LIB_DIR = Path(__file__).resolve().parent
_LIB_EXT = ".dll" if platform.system() == "Windows" else ".so"
_LIB_PATH = _LIB_DIR / f"leo_native_core{_LIB_EXT}"

_LIB: Optional[ctypes.CDLL] = None
_LOAD_ERROR: Optional[str] = None
_HAS_STATELESS_DAG = False
_HAS_TILE_RANGE = False


def _bind_prototypes(lib: ctypes.CDLL) -> None:
    global _HAS_STATELESS_DAG, _HAS_TILE_RANGE

    lib.leo_core_abi_version.argtypes = []
    lib.leo_core_abi_version.restype = ctypes.c_int32

    lib.leo_core_get_isa_flags.argtypes = []
    lib.leo_core_get_isa_flags.restype = ctypes.c_uint32

    lib.leo_core_get_cpu_brand.argtypes = [ctypes.c_char_p, ctypes.c_int32]
    lib.leo_core_get_cpu_brand.restype = ctypes.c_int32

    lib.leo_core_get_logical_threads.argtypes = []
    lib.leo_core_get_logical_threads.restype = ctypes.c_int32

    lib.leo_core_pack_ternary_tile_major.argtypes = [
        ctypes.POINTER(ctypes.c_int8),
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.c_int32,
        ctypes.c_int32,
    ]
    lib.leo_core_pack_ternary_tile_major.restype = ctypes.c_int32

    _HAS_TILE_RANGE = hasattr(lib, "leo_core_ternary_lut_gemv_i16_tiles")
    if _HAS_TILE_RANGE:
        lib.leo_core_ternary_lut_gemv_i16_tiles.argtypes = [
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.POINTER(ctypes.c_int16),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
        ]
        lib.leo_core_ternary_lut_gemv_i16_tiles.restype = ctypes.c_int32

    lib.leo_core_ternary_lut_gemv_i16.argtypes = [
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_int16),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
    ]
    lib.leo_core_ternary_lut_gemv_i16.restype = ctypes.c_int32

    lib.leo_core_ternary_lut_gemv_f32.argtypes = [
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_float,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
    ]
    lib.leo_core_ternary_lut_gemv_f32.restype = ctypes.c_int32

    lib.leo_core_tmac_gemv_2bit_f32.argtypes = [
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_int32,
        ctypes.c_int32,
    ]
    lib.leo_core_tmac_gemv_2bit_f32.restype = None

    lib.leo_core_pack_veclut_160bpw.argtypes = [
        ctypes.POINTER(ctypes.c_int8),
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.c_int32,
        ctypes.c_int32,
    ]
    lib.leo_core_pack_veclut_160bpw.restype = ctypes.c_int32

    lib.leo_core_veclut_build_lut16.argtypes = [
        ctypes.POINTER(ctypes.c_int16),
        ctypes.POINTER(ctypes.c_int16),
        ctypes.c_int32,
    ]
    lib.leo_core_veclut_build_lut16.restype = ctypes.c_int32

    lib.leo_core_veclut_1to16_gemm_i32.argtypes = [
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_int16),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int32,
        ctypes.c_int32,
    ]
    lib.leo_core_veclut_1to16_gemm_i32.restype = ctypes.c_int32

    lib.leo_core_int8_gemv.argtypes = [
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.POINTER(ctypes.c_int8),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
    ]
    lib.leo_core_int8_gemv.restype = ctypes.c_int32

    lib.leo_core_vsa_bind_xor.argtypes = [
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.c_int64,
    ]
    lib.leo_core_vsa_bind_xor.restype = None

    lib.leo_core_vsa_permute_rotl.argtypes = [
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.c_int64,
        ctypes.c_int64,
    ]
    lib.leo_core_vsa_permute_rotl.restype = None

    lib.leo_core_vsa_hamming.argtypes = [
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.c_int64,
    ]
    lib.leo_core_vsa_hamming.restype = ctypes.c_uint64

    lib.leo_core_vsa_bundle_majority.argtypes = [
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.c_int32,
        ctypes.c_int64,
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.c_uint64,
    ]
    lib.leo_core_vsa_bundle_majority.restype = ctypes.c_int32

    lib.leo_core_vsa_query_top1.argtypes = [
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.c_int32,
        ctypes.c_int64,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_uint64),
    ]
    lib.leo_core_vsa_query_top1.restype = ctypes.c_int32

    lib.leo_core_shannon_entropy_bytes.argtypes = [ctypes.POINTER(ctypes.c_uint8), ctypes.c_int64]
    lib.leo_core_shannon_entropy_bytes.restype = ctypes.c_float

    lib.leo_core_shannon_entropy_f32.argtypes = [ctypes.POINTER(ctypes.c_float), ctypes.c_int64]
    lib.leo_core_shannon_entropy_f32.restype = ctypes.c_float

    lib.leo_core_bilateral_3x3_f32.argtypes = [
        ctypes.POINTER(ctypes.c_float),
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_float,
    ]
    lib.leo_core_bilateral_3x3_f32.restype = None

    lib.leo_core_mezo_perturb_f32.argtypes = [
        ctypes.POINTER(ctypes.c_float),
        ctypes.c_int64,
        ctypes.c_uint64,
        ctypes.c_float,
    ]
    lib.leo_core_mezo_perturb_f32.restype = None

    lib.leo_core_fwht_f32.argtypes = [ctypes.POINTER(ctypes.c_float), ctypes.c_int64]
    lib.leo_core_fwht_f32.restype = ctypes.c_int32

    _HAS_STATELESS_DAG = hasattr(lib, "leo_dag_eval_dirty_step")
    if _HAS_STATELESS_DAG:
        lib.leo_dag_update_input_raw.argtypes = [
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
        ]
        lib.leo_dag_update_input_raw.restype = ctypes.c_int32

        lib.leo_dag_eval_dirty_step.argtypes = [
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
        ]
        lib.leo_dag_eval_dirty_step.restype = ctypes.c_int32

        lib.leo_dag_eval_full_step.argtypes = [
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
        ]
        lib.leo_dag_eval_full_step.restype = ctypes.c_int32
    else:
        lib.leo_dag_create.argtypes = [ctypes.c_int32, ctypes.c_int32]
        lib.leo_dag_create.restype = ctypes.c_void_p
        lib.leo_dag_destroy.argtypes = [ctypes.c_void_p]
        lib.leo_dag_destroy.restype = None
        lib.leo_dag_add_node.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int32,
            ctypes.c_float,
            ctypes.c_float,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int32,
        ]
        lib.leo_dag_add_node.restype = ctypes.c_int32
        lib.leo_dag_add_edge.argtypes = [ctypes.c_void_p, ctypes.c_int32, ctypes.c_int32]
        lib.leo_dag_add_edge.restype = ctypes.c_int32
        lib.leo_dag_finalize.argtypes = [ctypes.c_void_p]
        lib.leo_dag_finalize.restype = ctypes.c_int32
        lib.leo_dag_update_input.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int32,
        ]
        lib.leo_dag_update_input.restype = ctypes.c_int32
        lib.leo_dag_step_dirty.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
        ]
        lib.leo_dag_step_dirty.restype = ctypes.c_int32
        lib.leo_dag_step_full_baseline.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int32)]
        lib.leo_dag_step_full_baseline.restype = ctypes.c_int32
        lib.leo_dag_get_node_state.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int32,
        ]
        lib.leo_dag_get_node_state.restype = ctypes.c_int32
        lib.leo_dag_get_node_hash.argtypes = [ctypes.c_void_p, ctypes.c_int32]
        lib.leo_dag_get_node_hash.restype = ctypes.c_uint64

    lib.leo_core_delta_pack_i32.argtypes = [
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int32,
        ctypes.c_float,
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_float),
    ]
    lib.leo_core_delta_pack_i32.restype = ctypes.c_int32

    lib.leo_core_delta_unpack_i32.argtypes = [
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
    ]
    lib.leo_core_delta_unpack_i32.restype = ctypes.c_int32

    if hasattr(lib, "leo_core_lmul_f32x8_avx2"):
        lib.leo_core_lmul_f32x8_avx2.argtypes = [
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int32,
            ctypes.c_int32,
        ]
        lib.leo_core_lmul_f32x8_avx2.restype = ctypes.c_int32
        lib.leo_core_lmul_dot_f32.argtypes = [
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int32,
            ctypes.c_int32,
        ]
        lib.leo_core_lmul_dot_f32.restype = ctypes.c_float
        lib.leo_core_fma_dot_f32.argtypes = [
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int32,
        ]
        lib.leo_core_fma_dot_f32.restype = ctypes.c_float

    if hasattr(lib, "leo_core_kv_qjl_encode"):
        lib.leo_core_kv_qjl_encode.argtypes = [
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int32,
            ctypes.c_float,
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_int8),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_float),
        ]
        lib.leo_core_kv_qjl_encode.restype = ctypes.c_int32
        lib.leo_core_kv_qjl_dot.argtypes = [
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_int8),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.c_float,
            ctypes.c_float,
            ctypes.c_int32,
        ]
        lib.leo_core_kv_qjl_dot.restype = ctypes.c_float

    if hasattr(lib, "leo_core_suffix_draft"):
        lib.leo_core_suffix_draft.argtypes = [
            ctypes.POINTER(ctypes.c_int32),
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
        ]
        lib.leo_core_suffix_draft.restype = ctypes.c_int32
        lib.leo_core_suffix_update_ema.argtypes = [
            ctypes.c_float,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_float,
            ctypes.c_float,
            ctypes.POINTER(ctypes.c_int32),
        ]
        lib.leo_core_suffix_update_ema.restype = ctypes.c_float

    if hasattr(lib, "leo_core_engram_hash_ngram"):
        lib.leo_core_engram_hash_ngram.argtypes = [ctypes.POINTER(ctypes.c_int32), ctypes.c_int32]
        lib.leo_core_engram_hash_ngram.restype = ctypes.c_uint64
        lib.leo_core_engram_lookup.argtypes = [
            ctypes.c_uint64,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int32,
            ctypes.c_float,
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
        ]
        lib.leo_core_engram_lookup.restype = ctypes.c_int32

    if hasattr(lib, "leo_core_mpo_contract2_f32"):
        lib.leo_core_mpo_contract2_f32.argtypes = [
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
        ]
        lib.leo_core_mpo_contract2_f32.restype = ctypes.c_int32

    if hasattr(lib, "leo_core_kv_score_chunks_f32"):
        lib.leo_core_kv_score_chunks_f32.argtypes = [
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_float),
        ]
        lib.leo_core_kv_score_chunks_f32.restype = ctypes.c_int32

    if hasattr(lib, "leo_core_freivalds_verify_f32"):
        lib.leo_core_freivalds_verify_f32.argtypes = [
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_float,
            ctypes.c_uint64,
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
        ]
        lib.leo_core_freivalds_verify_f32.restype = ctypes.c_int32
        lib.leo_core_freivalds_verify_i32.argtypes = [
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.POINTER(ctypes.c_int32),
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_uint64,
            ctypes.POINTER(ctypes.c_int64),
            ctypes.POINTER(ctypes.c_int64),
        ]
        lib.leo_core_freivalds_verify_i32.restype = ctypes.c_int32


def load_library() -> Optional[ctypes.CDLL]:
    global _LIB, _LOAD_ERROR
    if _LIB is not None:
        return _LIB
    if not _LIB_PATH.exists():
        _LOAD_ERROR = f"Native library missing: {_LIB_PATH}"
        return None
    try:
        lib = ctypes.CDLL(str(_LIB_PATH))
        _bind_prototypes(lib)
        _LIB = lib
        _LOAD_ERROR = None
        return _LIB
    except Exception as exc:
        _LOAD_ERROR = str(exc)
        return None


def _require_lib() -> ctypes.CDLL:
    lib = load_library()
    if lib is None:
        raise RuntimeError(f"leo_native_core not loaded: {_LOAD_ERROR}. Run python -m leo_native_core.build.")
    return lib


def is_available() -> bool:
    return load_library() is not None


def get_load_error() -> Optional[str]:
    return _LOAD_ERROR


def cpu_info() -> Dict[str, Any]:
    lib = _require_lib()
    buf = ctypes.create_string_buffer(128)
    lib.leo_core_get_cpu_brand(buf, 128)
    flags = int(lib.leo_core_get_isa_flags())
    logical_os = os.cpu_count() or int(lib.leo_core_get_logical_threads())
    return {
        "abi_version": int(lib.leo_core_abi_version()),
        "cpu_brand": buf.value.decode("utf-8", errors="replace").strip(),
        "logical_threads": int(logical_os),
        "isa_flags_mask": flags,
        "sse42": bool(flags & ISA_SSE42),
        "popcnt": bool(flags & ISA_POPCNT),
        "avx2": bool(flags & ISA_AVX2),
        "fma3": bool(flags & ISA_FMA3),
        "f16c": bool(flags & ISA_F16C),
        "avx_vnni": bool(flags & ISA_AVX_VNNI),
        "sha_ni": bool(flags & ISA_SHA_NI),
        "aes_ni": bool(flags & ISA_AES_NI),
        "binary_path": str(_LIB_PATH),
    }


def alloc_aligned(shape: Tuple[int, ...], dtype=np.float32, alignment: int = 64) -> np.ndarray:
    """Allocates a cache-line / page-aligned zeroed NumPy array."""
    dt = np.dtype(dtype)
    nbytes = int(np.prod(shape)) * dt.itemsize
    raw = np.zeros(nbytes + alignment, dtype=np.uint8)
    addr = int(raw.ctypes.data)
    offset = (alignment - (addr % alignment)) % alignment
    return raw[offset : offset + nbytes].view(dtype=dt).reshape(shape)


# ── Pillar 1: Ternary LUT, 1.60 bpw VecLUT, INT8 VNNI, VSA ──────────────────

def pack_ternary_tile_major(w_row_major: np.ndarray) -> np.ndarray:
    lib = _require_lib()
    w = np.ascontiguousarray(w_row_major, dtype=np.int8)
    if w.ndim != 2:
        raise ValueError(f"Expected 2D weight matrix, got {w.shape}")
    M, K = w.shape
    if M % TILE_M != 0 or K % 4 != 0:
        raise ValueError(f"Shape {(M, K)} must satisfy M % {TILE_M} == 0 and K % 4 == 0")
    packed = alloc_aligned((M // TILE_M, K // 4, TILE_M), dtype=np.uint8, alignment=64)
    rc = lib.leo_core_pack_ternary_tile_major(
        w.ctypes.data_as(ctypes.POINTER(ctypes.c_int8)),
        packed.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        M,
        K,
    )
    if rc != 0:
        raise RuntimeError(f"leo_core_pack_ternary_tile_major failed: rc={rc}")
    return packed


def ternary_lut_gemv_i16(
    packed_w: np.ndarray,
    x_i16: np.ndarray,
    out: Optional[np.ndarray] = None,
    accumulate: bool = False,
    num_threads: int = 1,
) -> Tuple[np.ndarray, int, int]:
    lib = _require_lib()
    if packed_w.ndim != 3 or packed_w.shape[2] != TILE_M:
        raise ValueError(f"packed_w must be (M//{TILE_M}, K//4, {TILE_M}), got {packed_w.shape}")
    total_tiles = int(packed_w.shape[0])
    M = total_tiles * TILE_M
    K = int(packed_w.shape[1] * 4)
    pw = np.ascontiguousarray(packed_w, dtype=np.uint8)
    x = np.ascontiguousarray(x_i16, dtype=np.int16).reshape(-1)
    if x.size != K:
        raise ValueError(f"Expected x length {K}, got {x.size}")
    if out is None:
        out_arr = alloc_aligned((M,), dtype=np.int32, alignment=64)
    else:
        out_arr = np.ascontiguousarray(out, dtype=np.int32)
        if out_arr.shape != (M,):
            raise ValueError(f"out must have shape ({M},), got {out_arr.shape}")

    pw_ptr = pw.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8))
    x_ptr = x.ctypes.data_as(ctypes.POINTER(ctypes.c_int16))
    o_ptr = out_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_int32))
    acc_flag = 1 if accumulate else 0

    if _HAS_TILE_RANGE and num_threads > 1 and total_tiles >= 2:
        workers = min(int(num_threads), total_tiles)
        ranges = []
        base, rem = divmod(total_tiles, workers)
        cur = 0
        for w_i in range(workers):
            nxt = cur + base + (1 if w_i < rem else 0)
            ranges.append((cur, nxt))
            cur = nxt

        def _run_slice(ts: int, te: int) -> Tuple[int, int, int]:
            ag = ctypes.c_int32(0)
            sg = ctypes.c_int32(0)
            rc_s = lib.leo_core_ternary_lut_gemv_i16_tiles(
                pw_ptr, x_ptr, o_ptr, M, K, ts, te, acc_flag, ctypes.byref(ag), ctypes.byref(sg)
            )
            return int(rc_s), int(ag.value), int(sg.value)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(lambda r: _run_slice(r[0], r[1]), ranges))
        for rc_s, _, _ in results:
            if rc_s < 0:
                raise RuntimeError(f"leo_core_ternary_lut_gemv_i16_tiles failed: rc={rc_s}")
        return out_arr, results[0][1], results[0][2]

    active_g = ctypes.c_int32(0)
    skipped_g = ctypes.c_int32(0)
    rc = lib.leo_core_ternary_lut_gemv_i16(
        pw_ptr, x_ptr, o_ptr, M, K, acc_flag, ctypes.byref(active_g), ctypes.byref(skipped_g)
    )
    if rc < 0:
        raise RuntimeError(f"leo_core_ternary_lut_gemv_i16 failed: rc={rc}")
    return out_arr, int(active_g.value), int(skipped_g.value)


def ternary_lut_gemv_f32(
    packed_w: np.ndarray,
    row_scales: np.ndarray,
    x_f32: np.ndarray,
    act_threshold: float = 0.0,
) -> Tuple[np.ndarray, int, int]:
    lib = _require_lib()
    M = int(packed_w.shape[0] * TILE_M)
    K = int(packed_w.shape[1] * 4)
    pw = np.ascontiguousarray(packed_w, dtype=np.uint8)
    sc = np.ascontiguousarray(row_scales, dtype=np.float32).reshape(-1)
    x = np.ascontiguousarray(x_f32, dtype=np.float32).reshape(-1)
    out = alloc_aligned((M,), dtype=np.float32, alignment=64)
    active_g = ctypes.c_int32(0)
    skipped_g = ctypes.c_int32(0)
    rc = lib.leo_core_ternary_lut_gemv_f32(
        pw.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        sc.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        x.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        M,
        K,
        ctypes.c_float(act_threshold),
        ctypes.byref(active_g),
        ctypes.byref(skipped_g),
    )
    if rc < 0:
        raise RuntimeError(f"leo_core_ternary_lut_gemv_f32 failed: rc={rc}")
    return out, int(active_g.value), int(skipped_g.value)


def tmac_gemv_2bit_f32(
    packed_2bit: np.ndarray,
    row_scales: np.ndarray,
    x_f32: np.ndarray,
    M: int,
    K: int,
) -> np.ndarray:
    lib = _require_lib()
    pw = np.ascontiguousarray(packed_2bit, dtype=np.uint8)
    sc = np.ascontiguousarray(row_scales, dtype=np.float32).reshape(-1)
    x = np.ascontiguousarray(x_f32, dtype=np.float32).reshape(-1)
    out = alloc_aligned((M,), dtype=np.float32, alignment=64)
    lib.leo_core_tmac_gemv_2bit_f32(
        pw.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        sc.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        x.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        int(M),
        int(K),
    )
    return out


def pack_veclut_160bpw(w_row_major: np.ndarray) -> np.ndarray:
    lib = _require_lib()
    w = np.ascontiguousarray(w_row_major, dtype=np.int8)
    M, K = w.shape
    if K % 5 != 0:
        raise ValueError(f"K must be divisible by 5 for 1.60 bpw packing, got {K}")
    codes = alloc_aligned((M, K // 5), dtype=np.uint8, alignment=64)
    rc = lib.leo_core_pack_veclut_160bpw(
        w.ctypes.data_as(ctypes.POINTER(ctypes.c_int8)),
        codes.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        M,
        K,
    )
    if rc != 0:
        raise RuntimeError(f"leo_core_pack_veclut_160bpw failed: rc={rc}")
    return codes


def veclut_build_lut16(x_k16: np.ndarray) -> np.ndarray:
    lib = _require_lib()
    x = np.ascontiguousarray(x_k16, dtype=np.int16)
    if x.ndim != 2 or x.shape[1] != 16 or x.shape[0] % 5 != 0:
        raise ValueError(f"x_k16 must have shape (K, 16) with K % 5 == 0, got {x.shape}")
    lut = alloc_aligned((x.shape[0] // 5, 243, 16), dtype=np.int16, alignment=64)
    rc = lib.leo_core_veclut_build_lut16(
        x.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
        lut.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
        int(x.shape[0]),
    )
    if rc != 0:
        raise RuntimeError(f"leo_core_veclut_build_lut16 failed: rc={rc}")
    return lut


def veclut_1to16_gemm_i32(codes: np.ndarray, lut_tile: np.ndarray) -> np.ndarray:
    lib = _require_lib()
    c = np.ascontiguousarray(codes, dtype=np.uint8)
    l = np.ascontiguousarray(lut_tile, dtype=np.int16)
    M, n_groups = c.shape
    out = alloc_aligned((M, 16), dtype=np.int32, alignment=64)
    rc = lib.leo_core_veclut_1to16_gemm_i32(
        c.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        l.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
        M,
        n_groups,
    )
    if rc != 0:
        raise RuntimeError(f"leo_core_veclut_1to16_gemm_i32 failed: rc={rc}")
    return out


def int8_gemv(x_u8: np.ndarray, w_s8: np.ndarray) -> Tuple[np.ndarray, bool]:
    lib = _require_lib()
    x = np.ascontiguousarray(x_u8, dtype=np.uint8).reshape(-1)
    w = np.ascontiguousarray(w_s8, dtype=np.int8)
    M, K = w.shape
    if x.size != K:
        raise ValueError(f"Dimension mismatch: x={x.size}, w={w.shape}")
    out = alloc_aligned((M,), dtype=np.int32, alignment=64)
    used_vnni = ctypes.c_int32(0)
    rc = lib.leo_core_int8_gemv(
        x.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        w.ctypes.data_as(ctypes.POINTER(ctypes.c_int8)),
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
        M,
        K,
        ctypes.byref(used_vnni),
    )
    if rc != 0:
        raise RuntimeError(f"leo_core_int8_gemv failed: rc={rc}")
    return out, bool(used_vnni.value)


def vsa_bind_xor(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    lib = _require_lib()
    a_q = np.ascontiguousarray(a, dtype=np.uint64).reshape(-1)
    b_q = np.ascontiguousarray(b, dtype=np.uint64).reshape(-1)
    n = min(a_q.size, b_q.size)
    out = alloc_aligned((n,), dtype=np.uint64, alignment=64)
    lib.leo_core_vsa_bind_xor(
        a_q.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
        b_q.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
        n,
    )
    return out


def vsa_permute_rotl(v: np.ndarray, bit_shift: int) -> np.ndarray:
    lib = _require_lib()
    v_q = np.ascontiguousarray(v, dtype=np.uint64).reshape(-1)
    out = alloc_aligned((v_q.size,), dtype=np.uint64, alignment=64)
    lib.leo_core_vsa_permute_rotl(
        v_q.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
        v_q.size,
        int(bit_shift),
    )
    return out


def vsa_hamming(a: np.ndarray, b: np.ndarray) -> int:
    lib = _require_lib()
    a_q = np.ascontiguousarray(a, dtype=np.uint64).reshape(-1)
    b_q = np.ascontiguousarray(b, dtype=np.uint64).reshape(-1)
    n = min(a_q.size, b_q.size)
    return int(
        lib.leo_core_vsa_hamming(
            a_q.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
            b_q.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
            n,
        )
    )


def vsa_bundle_majority(vectors: np.ndarray, tie_seed: int = 2026) -> np.ndarray:
    lib = _require_lib()
    arr = np.ascontiguousarray(vectors, dtype=np.uint64)
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D hypervector matrix (n_vecs, n_qwords), got {arr.shape}")
    n_vecs, n_q = arr.shape
    out = alloc_aligned((n_q,), dtype=np.uint64, alignment=64)
    rc = lib.leo_core_vsa_bundle_majority(
        arr.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
        n_vecs,
        n_q,
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
        ctypes.c_uint64(tie_seed),
    )
    if rc != 0:
        raise RuntimeError(f"leo_core_vsa_bundle_majority failed: rc={rc}")
    return out


def vsa_query_top1(query: np.ndarray, bank: np.ndarray) -> Tuple[int, int]:
    lib = _require_lib()
    q = np.ascontiguousarray(query, dtype=np.uint64).reshape(-1)
    b = np.ascontiguousarray(bank, dtype=np.uint64)
    if b.ndim != 2 or b.shape[1] != q.size:
        raise ValueError(f"bank shape {b.shape} incompatible with query len {q.size}")
    best_idx = ctypes.c_int32(0)
    best_dist = ctypes.c_uint64(0)
    rc = lib.leo_core_vsa_query_top1(
        q.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
        b.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
        b.shape[0],
        q.size,
        ctypes.byref(best_idx),
        ctypes.byref(best_dist),
    )
    if rc < 0:
        raise RuntimeError(f"leo_core_vsa_query_top1 failed: rc={rc}")
    return int(best_idx.value), int(best_dist.value)


def shannon_entropy_bytes(data: bytes | np.ndarray) -> float:
    lib = _require_lib()
    if isinstance(data, np.ndarray):
        buf = np.ascontiguousarray(data).view(np.uint8)
    else:
        buf = np.frombuffer(data, dtype=np.uint8)
    return float(
        lib.leo_core_shannon_entropy_bytes(
            buf.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)), buf.size
        )
    )


def shannon_entropy_f32(data: np.ndarray) -> float:
    lib = _require_lib()
    arr = np.ascontiguousarray(data, dtype=np.float32).reshape(-1)
    return float(
        lib.leo_core_shannon_entropy_f32(
            arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)), arr.size
        )
    )


def bilateral_3x3_f32(img: np.ndarray, sigma_r_sq: float = 0.05) -> np.ndarray:
    lib = _require_lib()
    arr = np.ascontiguousarray(img, dtype=np.float32)
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D grayscale image, got {arr.shape}")
    h, w = arr.shape
    out = alloc_aligned((h, w), dtype=np.float32, alignment=64)
    inv_two_s2 = float(1.0 / max(2.0 * sigma_r_sq, 1e-12))
    lib.leo_core_bilateral_3x3_f32(
        arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        h,
        w,
        ctypes.c_float(inv_two_s2),
    )
    return out


def mezo_perturb_f32(weights: np.ndarray, seed: int, scale: float) -> None:
    lib = _require_lib()
    if not weights.flags["C_CONTIGUOUS"] or weights.dtype != np.float32:
        raise ValueError("weights must be C-contiguous float32")
    lib.leo_core_mezo_perturb_f32(
        weights.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        weights.size,
        ctypes.c_uint64(seed),
        ctypes.c_float(scale),
    )


def fwht_f32(data: np.ndarray) -> None:
    lib = _require_lib()
    if not data.flags["C_CONTIGUOUS"] or data.dtype != np.float32:
        raise ValueError("data must be C-contiguous float32")
    rc = lib.leo_core_fwht_f32(
        data.ctypes.data_as(ctypes.POINTER(ctypes.c_float)), data.size
    )
    if rc != 0:
        raise ValueError(f"FWHT length must be a power of 2, got {data.size}")


# ── Pillar 4: Incremental Dirty-DAG & Entropy-Gated Residual Delta Packer ──

class LeoDirtyDAG:
    """Native O(Delta) incremental Dirty-DAG backed by aligned flat arrays (zero hidden heap)."""

    def __init__(self, max_nodes: int, block_dim: int):
        self._lib = _require_lib()
        self.max_nodes = int(max_nodes)
        self.block_dim = int(block_dim)
        self._finalized = False
        self._stateless = _HAS_STATELESS_DAG

        if self._stateless:
            self._ops: List[int] = []
            self._pa: List[float] = []
            self._pb: List[float] = []
            self._init_vecs: List[Optional[np.ndarray]] = []
            self._parents: List[List[int]] = []
            self._children: List[List[int]] = []
            self._handle = None
        else:
            handle = self._lib.leo_dag_create(self.max_nodes, self.block_dim)
            if not handle:
                raise RuntimeError("leo_dag_create returned NULL")
            self._handle = handle

    def close(self) -> None:
        if not self._stateless and getattr(self, "_handle", None):
            self._lib.leo_dag_destroy(self._handle)
            self._handle = None

    def __del__(self) -> None:
        self.close()

    def add_node(
        self,
        op_kind: int,
        param_a: float = 1.0,
        param_b: float = 0.0,
        init_data: Optional[np.ndarray] = None,
    ) -> int:
        if self._stateless:
            if self._finalized or len(self._ops) >= self.max_nodes:
                raise RuntimeError("DAG finalized or at max_nodes")
            nid = len(self._ops)
            self._ops.append(int(op_kind))
            self._pa.append(float(param_a))
            self._pb.append(float(param_b))
            self._init_vecs.append(
                np.ascontiguousarray(init_data, dtype=np.float32).reshape(-1).copy()
                if init_data is not None
                else None
            )
            self._parents.append([])
            self._children.append([])
            return nid

        if init_data is not None:
            arr = np.ascontiguousarray(init_data, dtype=np.float32).reshape(-1)
            ptr = arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
            ln = arr.size
        else:
            ptr = ctypes.POINTER(ctypes.c_float)()
            ln = 0
        nid = int(
            self._lib.leo_dag_add_node(
                self._handle, int(op_kind), ctypes.c_float(param_a), ctypes.c_float(param_b), ptr, ln
            )
        )
        if nid < 0:
            raise RuntimeError(f"leo_dag_add_node failed: rc={nid}")
        return nid

    def add_edge(self, src_id: int, dst_id: int) -> None:
        if self._stateless:
            if self._finalized:
                raise RuntimeError("DAG already finalized")
            self._children[src_id].append(dst_id)
            self._parents[dst_id].append(src_id)
            return
        rc = self._lib.leo_dag_add_edge(self._handle, int(src_id), int(dst_id))
        if rc != 0:
            raise RuntimeError(f"leo_dag_add_edge({src_id}, {dst_id}) failed: rc={rc}")

    def finalize(self) -> None:
        if not self._stateless:
            rc = self._lib.leo_dag_finalize(self._handle)
            if rc != 0:
                raise RuntimeError(f"leo_dag_finalize failed (cycle?): rc={rc}")
            self._finalized = True
            return

        n = len(self._ops)
        indeg = [len(self._parents[i]) for i in range(n)]
        q = [i for i in range(n) if indeg[i] == 0]
        topo: List[int] = []
        head = 0
        while head < len(q):
            u = q[head]
            head += 1
            topo.append(u)
            for v in self._children[u]:
                indeg[v] -= 1
                if indeg[v] == 0:
                    q.append(v)
        if len(topo) != n:
            raise RuntimeError("Cycle detected in DirtyDAG")

        self._n = n
        self._op_arr = np.ascontiguousarray(self._ops, dtype=np.int32)
        self._pa_arr = np.ascontiguousarray(self._pa, dtype=np.float32)
        self._pb_arr = np.ascontiguousarray(self._pb, dtype=np.float32)
        self._state = alloc_aligned((n, self.block_dim), dtype=np.float32, alignment=64)
        self._content_hash = np.zeros((n,), dtype=np.uint64)
        self._last_eval_hash = np.zeros((n,), dtype=np.uint64)
        self._min_val = np.zeros((n,), dtype=np.float32)
        self._max_val = np.zeros((n,), dtype=np.float32)
        self._version = np.zeros((n,), dtype=np.uint64)
        self._dirty = np.ones((n,), dtype=np.uint8)
        self._heap = np.zeros((n,), dtype=np.int32)
        self._in_queue = np.zeros((n,), dtype=np.uint8)
        self._topo_order = np.ascontiguousarray(topo, dtype=np.int32)
        tpos = np.zeros((n,), dtype=np.int32)
        for idx, nid in enumerate(topo):
            tpos[nid] = idx
        self._topo_pos = tpos

        # CSR parent & child arrays
        poff = [0]
        pids: List[int] = []
        coff = [0]
        cids: List[int] = []
        for i in range(n):
            pids.extend(self._parents[i])
            poff.append(len(pids))
            cids.extend(self._children[i])
            coff.append(len(cids))
        self._parent_offsets = np.ascontiguousarray(poff, dtype=np.int32)
        self._parent_ids = np.ascontiguousarray(pids if pids else [0], dtype=np.int32)
        self._child_offsets = np.ascontiguousarray(coff, dtype=np.int32)
        self._child_ids = np.ascontiguousarray(cids if cids else [0], dtype=np.int32)

        for nid, vec in enumerate(self._init_vecs):
            if vec is not None:
                self._lib.leo_dag_update_input_raw(
                    nid,
                    self.block_dim,
                    vec.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                    self._state.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                    self._content_hash.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
                    self._min_val.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                    self._max_val.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                    self._version.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
                    self._dirty.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                    self._child_offsets.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                    self._child_ids.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                )
        self._finalized = True

    def update_input(self, node_id: int, data: np.ndarray) -> bool:
        arr = np.ascontiguousarray(data, dtype=np.float32).reshape(-1)
        if not self._stateless:
            rc = self._lib.leo_dag_update_input(
                self._handle, int(node_id), arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)), arr.size
            )
            if rc < 0:
                raise RuntimeError(f"leo_dag_update_input failed: rc={rc}")
            return rc == 1
        rc = self._lib.leo_dag_update_input_raw(
            int(node_id),
            self.block_dim,
            arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            self._state.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            self._content_hash.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
            self._min_val.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            self._max_val.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            self._version.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
            self._dirty.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
            self._child_offsets.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
            self._child_ids.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
        )
        if rc < 0:
            raise RuntimeError(f"leo_dag_update_input_raw failed: rc={rc}")
        return rc == 1

    def step_dirty(self) -> Dict[str, int]:
        ev = ctypes.c_int32(0)
        sk = ctypes.c_int32(0)
        sy = ctypes.c_int32(0)
        if not self._stateless:
            rc = self._lib.leo_dag_step_dirty(
                self._handle, ctypes.byref(ev), ctypes.byref(sk), ctypes.byref(sy)
            )
        else:
            rc = self._lib.leo_dag_eval_dirty_step(
                self._n,
                self.block_dim,
                self._op_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                self._pa_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self._pb_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self._state.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self._content_hash.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
                self._last_eval_hash.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
                self._min_val.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self._max_val.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self._version.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
                self._dirty.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                self._parent_offsets.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                self._parent_ids.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                self._child_offsets.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                self._child_ids.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                self._topo_pos.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                self._heap.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                self._in_queue.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                ctypes.byref(ev),
                ctypes.byref(sk),
                ctypes.byref(sy),
            )
        if rc != 0:
            raise RuntimeError(f"leo_dag step_dirty failed: rc={rc}")
        return {"evaluated": int(ev.value), "skipped": int(sk.value), "symbolic_exits": int(sy.value)}

    def step_full_baseline(self) -> int:
        ev = ctypes.c_int32(0)
        if not self._stateless:
            rc = self._lib.leo_dag_step_full_baseline(self._handle, ctypes.byref(ev))
        else:
            rc = self._lib.leo_dag_eval_full_step(
                self._n,
                self.block_dim,
                self._op_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                self._pa_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self._pb_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self._state.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self._content_hash.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
                self._last_eval_hash.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
                self._min_val.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self._max_val.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self._version.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
                self._dirty.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                self._parent_offsets.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                self._parent_ids.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                self._topo_order.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
                ctypes.byref(ev),
            )
        if rc != 0:
            raise RuntimeError(f"leo_dag step_full_baseline failed: rc={rc}")
        return int(ev.value)

    def get_state(self, node_id: int) -> np.ndarray:
        if self._stateless:
            return self._state[int(node_id)].copy()
        out = np.empty((self.block_dim,), dtype=np.float32)
        rc = self._lib.leo_dag_get_node_state(
            self._handle, int(node_id), out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)), self.block_dim
        )
        if rc != 0:
            raise RuntimeError(f"leo_dag_get_node_state failed: rc={rc}")
        return out

    def get_hash(self, node_id: int) -> int:
        if self._stateless:
            return int(self._content_hash[int(node_id)])
        return int(self._lib.leo_dag_get_node_hash(self._handle, int(node_id)))


def delta_pack_i32(
    curr: np.ndarray, pred: np.ndarray, entropy_threshold: float = 0.85
) -> Tuple[bytes, str, float]:
    lib = _require_lib()
    c = np.ascontiguousarray(curr, dtype=np.int32).reshape(-1)
    p = np.ascontiguousarray(pred, dtype=np.int32).reshape(-1)
    if c.size != p.size:
        raise ValueError(f"Shape mismatch: {c.size} vs {p.size}")
    cap = 16 + c.size * 4
    out = np.empty((cap,), dtype=np.uint8)
    out_bytes = ctypes.c_int32(0)
    out_mode = ctypes.c_int32(0)
    out_ent = ctypes.c_float(0.0)
    rc = lib.leo_core_delta_pack_i32(
        c.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
        p.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
        c.size,
        ctypes.c_float(entropy_threshold),
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        cap,
        ctypes.byref(out_bytes),
        ctypes.byref(out_mode),
        ctypes.byref(out_ent),
    )
    if rc != 0:
        raise RuntimeError(f"leo_core_delta_pack_i32 failed: rc={rc}")
    mode_name = "RLE_ZIGZAG_VARINT" if out_mode.value == 1 else "RAW_BYPASS"
    return out[: out_bytes.value].tobytes(), mode_name, float(out_ent.value)


def delta_unpack_i32(payload: bytes, pred: np.ndarray) -> np.ndarray:
    lib = _require_lib()
    p = np.ascontiguousarray(pred, dtype=np.int32).reshape(-1)
    buf = np.frombuffer(payload, dtype=np.uint8)
    out = np.empty((p.size,), dtype=np.int32)
    rc = lib.leo_core_delta_unpack_i32(
        buf.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        buf.size,
        p.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
        p.size,
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
    )
    if rc != 0:
        raise RuntimeError(f"leo_core_delta_unpack_i32 failed: rc={rc}")
    return out


# ── LEO-ZERO-MAC Stage 1–5 Native Bindings ──────────────────────────────────

def lmul_f32(x: np.ndarray, y: np.ndarray, l_offset_bits: int = 0x00080000) -> np.ndarray:
    lib = _require_lib()
    xc = np.ascontiguousarray(x, dtype=np.float32).reshape(-1)
    yc = np.ascontiguousarray(y, dtype=np.float32).reshape(-1)
    if xc.size != yc.size:
        raise ValueError(f"Shape mismatch: {xc.size} vs {yc.size}")
    out = alloc_aligned((xc.size,), dtype=np.float32, alignment=64)
    rc = lib.leo_core_lmul_f32x8_avx2(
        xc.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        yc.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        xc.size,
        int(l_offset_bits),
    )
    if rc != 0:
        raise RuntimeError(f"leo_core_lmul_f32x8_avx2 failed: rc={rc}")
    return out


def lmul_dot_f32(x: np.ndarray, y: np.ndarray, l_offset_bits: int = 0x00080000) -> float:
    lib = _require_lib()
    xc = np.ascontiguousarray(x, dtype=np.float32).reshape(-1)
    yc = np.ascontiguousarray(y, dtype=np.float32).reshape(-1)
    return float(
        lib.leo_core_lmul_dot_f32(
            xc.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            yc.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            min(xc.size, yc.size),
            int(l_offset_bits),
        )
    )


def fma_dot_f32(x: np.ndarray, y: np.ndarray) -> float:
    lib = _require_lib()
    xc = np.ascontiguousarray(x, dtype=np.float32).reshape(-1)
    yc = np.ascontiguousarray(y, dtype=np.float32).reshape(-1)
    return float(
        lib.leo_core_fma_dot_f32(
            xc.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            yc.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            min(xc.size, yc.size),
        )
    )


def kv_qjl_encode(
    x: np.ndarray, entropy_threshold: float = 0.99
) -> Dict[str, Any]:
    lib = _require_lib()
    xc = np.ascontiguousarray(x, dtype=np.float32).reshape(-1)
    dim = xc.size
    rot_ws = alloc_aligned((dim,), dtype=np.float32, alignment=64)
    q_i8 = alloc_aligned((dim,), dtype=np.int8, alignment=64)
    qjl = alloc_aligned((dim // 64,), dtype=np.uint64, alignment=64)
    scale = ctypes.c_float(0.0)
    res_norm = ctypes.c_float(0.0)
    mode = ctypes.c_int32(0)
    ent = ctypes.c_float(0.0)
    rc = lib.leo_core_kv_qjl_encode(
        xc.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        dim,
        ctypes.c_float(entropy_threshold),
        rot_ws.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        q_i8.ctypes.data_as(ctypes.POINTER(ctypes.c_int8)),
        qjl.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
        ctypes.byref(scale),
        ctypes.byref(res_norm),
        ctypes.byref(mode),
        ctypes.byref(ent),
    )
    if rc != 0:
        raise RuntimeError(f"leo_core_kv_qjl_encode failed: rc={rc}")
    return {
        "mode": "FWHT_POLAR_QJL" if mode.value == 1 else "ENTROPY_BYPASS_EXACT",
        "entropy": float(ent.value),
        "q_i8": q_i8,
        "qjl_signs": qjl,
        "scale": float(scale.value),
        "res_norm": float(res_norm.value),
    }


def kv_qjl_dot(q_rot: np.ndarray, encoded: Dict[str, Any]) -> float:
    lib = _require_lib()
    qr = np.ascontiguousarray(q_rot, dtype=np.float32).reshape(-1)
    return float(
        lib.leo_core_kv_qjl_dot(
            qr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            encoded["q_i8"].ctypes.data_as(ctypes.POINTER(ctypes.c_int8)),
            encoded["qjl_signs"].ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
            ctypes.c_float(encoded["scale"]),
            ctypes.c_float(encoded["res_norm"]),
            qr.size,
        )
    )


def suffix_draft(
    tokens: np.ndarray, max_ctx: int = 8, draft_k: int = 4
) -> Tuple[np.ndarray, int]:
    lib = _require_lib()
    tok = np.ascontiguousarray(tokens, dtype=np.int32).reshape(-1)
    drafts = np.zeros((draft_k,), dtype=np.int32)
    match_len = ctypes.c_int32(0)
    n_emit = int(
        lib.leo_core_suffix_draft(
            tok.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
            tok.size,
            int(max_ctx),
            int(draft_k),
            drafts.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
            ctypes.byref(match_len),
        )
    )
    return drafts[:n_emit].copy(), int(match_len.value)


def suffix_update_ema(
    prev_ema: float,
    accepted: int,
    proposed: int,
    decay: float = 0.8,
    min_alpha_breakeven: float = 0.55,
) -> Tuple[float, bool]:
    lib = _require_lib()
    enable = ctypes.c_int32(0)
    ema = float(
        lib.leo_core_suffix_update_ema(
            ctypes.c_float(prev_ema),
            int(accepted),
            int(proposed),
            ctypes.c_float(decay),
            ctypes.c_float(min_alpha_breakeven),
            ctypes.byref(enable),
        )
    )
    return ema, bool(enable.value)


def engram_hash_ngram(tokens: np.ndarray) -> int:
    lib = _require_lib()
    tok = np.ascontiguousarray(tokens, dtype=np.int32).reshape(-1)
    return int(lib.leo_core_engram_hash_ngram(tok.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)), tok.size))


def engram_lookup(
    key_hash: int,
    keys: np.ndarray,
    confs: np.ndarray,
    vals: np.ndarray,
    conf_threshold: float = 0.85,
) -> Tuple[bool, float, Optional[np.ndarray]]:
    lib = _require_lib()
    dim = int(vals.shape[1])
    out_val = np.zeros((dim,), dtype=np.float32)
    out_conf = ctypes.c_float(0.0)
    hit = int(
        lib.leo_core_engram_lookup(
            ctypes.c_uint64(key_hash),
            int(keys.size),
            keys.ctypes.data_as(ctypes.POINTER(ctypes.c_uint64)),
            confs.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            vals.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            dim,
            ctypes.c_float(conf_threshold),
            out_val.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            ctypes.byref(out_conf),
        )
    )
    return (hit == 1), float(out_conf.value), (out_val if hit == 1 else None)


def mpo_contract2_f32(
    c0: np.ndarray, c1: np.ndarray, x: np.ndarray
) -> np.ndarray:
    lib = _require_lib()
    c0c = np.ascontiguousarray(c0, dtype=np.float32)
    c1c = np.ascontiguousarray(c1, dtype=np.float32)
    xc = np.ascontiguousarray(x, dtype=np.float32)
    o0, i0, r_bond = c0c.shape
    r2, o1, i1 = c1c.shape
    if r2 != r_bond or xc.shape != (i0, i1):
        raise ValueError(f"MPO shape mismatch: c0={c0c.shape}, c1={c1c.shape}, x={xc.shape}")
    y = np.empty((o0, o1), dtype=np.float32)
    ws = np.empty((r_bond, o1, i0), dtype=np.float32)
    rc = lib.leo_core_mpo_contract2_f32(
        c0c.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        c1c.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        o0, i0, r_bond, o1, i1,
        xc.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        y.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        ws.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
    )
    if rc != 0:
        raise RuntimeError(f"leo_core_mpo_contract2_f32 failed: rc={rc}")
    return y


def kv_score_chunks_f32(query: np.ndarray, centroids: np.ndarray) -> np.ndarray:
    lib = _require_lib()
    q = np.ascontiguousarray(query, dtype=np.float32).reshape(-1)
    c = np.ascontiguousarray(centroids, dtype=np.float32)
    out = np.empty((c.shape[0],), dtype=np.float32)
    rc = lib.leo_core_kv_score_chunks_f32(
        q.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        c.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        c.shape[0],
        q.size,
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
    )
    if rc != 0:
        raise RuntimeError(f"leo_core_kv_score_chunks_f32 failed: rc={rc}")
    return out


def freivalds_verify_f32(
    A: np.ndarray,
    B: np.ndarray,
    C: np.ndarray,
    trials: int = 30,
    rel_tol: float = 1e-4,
    seed: Optional[int] = None,
) -> Tuple[bool, float]:
    import time as _time
    lib = _require_lib()
    ac = np.ascontiguousarray(A, dtype=np.float32)
    bc = np.ascontiguousarray(B, dtype=np.float32)
    cc = np.ascontiguousarray(C, dtype=np.float32)
    M, K = ac.shape
    _, N = bc.shape
    fresh_seed = int.from_bytes(os.urandom(8), "little") if seed is None else int(seed)
    fresh_seed ^= _time.perf_counter_ns()
    ws_r = np.empty((N,), dtype=np.float32)
    ws_br = np.empty((K,), dtype=np.float32)
    ws_abr = np.empty((M,), dtype=np.float32)
    ws_cr = np.empty((M,), dtype=np.float32)
    max_rel = ctypes.c_float(0.0)
    ok = int(
        lib.leo_core_freivalds_verify_f32(
            ac.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            bc.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            cc.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            M, K, N, int(trials), ctypes.c_float(rel_tol), ctypes.c_uint64(fresh_seed & 0xFFFFFFFFFFFFFFFF),
            ws_r.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            ws_br.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            ws_abr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            ws_cr.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
            ctypes.byref(max_rel),
        )
    )
    if ok < 0:
        raise RuntimeError(f"leo_core_freivalds_verify_f32 failed: rc={ok}")
    return (ok == 1), float(max_rel.value)


def freivalds_verify_i32(
    A: np.ndarray, B: np.ndarray, C: np.ndarray, trials: int = 30, seed: Optional[int] = None
) -> bool:
    import time as _time
    lib = _require_lib()
    ac = np.ascontiguousarray(A, dtype=np.int32)
    bc = np.ascontiguousarray(B, dtype=np.int32)
    cc = np.ascontiguousarray(C, dtype=np.int32)
    M, K = ac.shape
    _, N = bc.shape
    fresh_seed = int.from_bytes(os.urandom(8), "little") if seed is None else int(seed)
    fresh_seed ^= _time.perf_counter_ns()
    ws_r = np.empty((N,), dtype=np.int64)
    ws_br = np.empty((K,), dtype=np.int64)
    ok = int(
        lib.leo_core_freivalds_verify_i32(
            ac.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
            bc.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
            cc.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
            M, K, N, int(trials), ctypes.c_uint64(fresh_seed & 0xFFFFFFFFFFFFFFFF),
            ws_r.ctypes.data_as(ctypes.POINTER(ctypes.c_int64)),
            ws_br.ctypes.data_as(ctypes.POINTER(ctypes.c_int64)),
        )
    )
    if ok < 0:
        raise RuntimeError(f"leo_core_freivalds_verify_i32 failed: rc={ok}")
    return ok == 1
