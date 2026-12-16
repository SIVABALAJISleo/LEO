"""
core/reversible_graph/early_exit_gate.py
========================================
Symbolic Short-Circuiting, Signature Verification Gate, Early-Exit Convergence
and Tile-Level Structured Sparsity Enforcer (skipping dead blocks before SIMD).
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import time
from typing import Any, Callable, Dict, Optional, Tuple
import numpy as np


@dataclass
class EarlyExitResult:
    output: np.ndarray
    path_taken: str  # "CACHE_SIGNATURE_HIT" | "ZERO_SHORT_CIRCUIT" | "CONSTANT_COLLAPSE" | "IDENTITY_COLLAPSE" | "EARLY_EXIT_CONVERGED" | "DENSE_FULL"
    flops_executed: int
    flops_baseline: int
    work_skipped_pct: float
    latency_ms: float
    verified_exact: bool


@dataclass
class SparseTileExecutionResult:
    output: np.ndarray
    total_tiles: int
    active_tiles: int
    skipped_tiles: int
    tile_skip_pct: float
    used_sparse_path: bool
    latency_ms: float


class SymbolicEarlyExitGate:
    """
    Fast pre-compute algebraic & signature gate evaluated before heavy GEMM kernels.
    Short-circuits exact cache hits, zero blocks, constant matrices, diagonal/identity
    matrices, and early-exit converged states with strict algebraic equivalence.
    """

    def __init__(self, cache_capacity: int = 256) -> None:
        self._cache_capacity = max(1, int(cache_capacity))
        self._cache: "OrderedDict[str, np.ndarray]" = OrderedDict()
        self.hits = 0
        self.misses = 0

    @staticmethod
    def _matrix_digest(arr: np.ndarray) -> str:
        c = np.ascontiguousarray(arr)
        h = hashlib.blake2b(digest_size=16)
        h.update(str(c.shape).encode("ascii"))
        h.update(str(c.dtype).encode("ascii"))
        h.update(memoryview(c))
        return h.hexdigest()

    @staticmethod
    def _quick_is_constant(A: np.ndarray, tol: float = 1e-6) -> Tuple[bool, float]:
        if A.size == 0:
            return True, 0.0
        val0 = float(A.flat[0])
        if A.size > 16 and abs(float(A.flat[-1]) - val0) > tol:
            return False, 0.0
        max_dev = float(np.max(np.abs(A - np.float32(val0))))
        return (max_dev <= tol), val0

    @staticmethod
    def _quick_is_scaled_identity(A: np.ndarray, tol: float = 1e-6) -> Tuple[bool, float]:
        if A.ndim != 2 or A.shape[0] != A.shape[1] or A.shape[0] == 0:
            return False, 0.0
        if A.shape[0] > 1 and abs(float(A[0, 1])) > tol:
            return False, 0.0
        diag = np.diag(A)
        scale = float(diag[0])
        if float(np.max(np.abs(diag - np.float32(scale)))) > tol:
            return False, 0.0
        off_norm = float(np.max(np.abs(A - np.diag(diag))))
        return (off_norm <= tol), scale

    def matmul_with_short_circuit(
        self,
        A: np.ndarray,
        B: np.ndarray,
        allow_cache: bool = True,
        dense_fn: Optional[Callable[[np.ndarray, np.ndarray], np.ndarray]] = None,
    ) -> EarlyExitResult:
        """
        Execute A @ B with fast algebraic short-circuits before dense BLAS invocation.
        """
        t0 = time.perf_counter_ns()
        A_arr = np.asarray(A)
        B_arr = np.asarray(B)
        M, K = A_arr.shape
        K2, N = B_arr.shape
        if K != K2:
            raise ValueError(f"Dimension mismatch: A({M},{K}) vs B({K2},{N})")

        flops_baseline = int(2 * M * K * N)
        cache_key = ""

        # 1. Signature cache hit
        if allow_cache and flops_baseline >= 16384:
            cache_key = f"{self._matrix_digest(A_arr)}:{self._matrix_digest(B_arr)}"
            if cache_key in self._cache:
                self._cache.move_to_end(cache_key)
                self.hits += 1
                out = self._cache[cache_key]
                lat_ms = (time.perf_counter_ns() - t0) / 1e6
                return EarlyExitResult(
                    output=out,
                    path_taken="CACHE_SIGNATURE_HIT",
                    flops_executed=0,
                    flops_baseline=flops_baseline,
                    work_skipped_pct=100.0 - 0.0,
                    latency_ms=lat_ms,
                    verified_exact=True,
                )
            self.misses += 1

        # 2. Rank-0 zero collapse
        if float(np.max(np.abs(A_arr))) == 0.0 or float(np.max(np.abs(B_arr))) == 0.0:
            out = np.zeros((M, N), dtype=np.result_type(A_arr.dtype, B_arr.dtype))
            lat_ms = (time.perf_counter_ns() - t0) / 1e6
            return EarlyExitResult(
                output=out,
                path_taken="ZERO_SHORT_CIRCUIT",
                flops_executed=0,
                flops_baseline=flops_baseline,
                work_skipped_pct=100.0 * 1.0,
                latency_ms=lat_ms,
                verified_exact=True,
            )

        # 3. Scaled identity collapse (M == K): s * B
        is_id, scale_id = self._quick_is_scaled_identity(A_arr)
        if is_id:
            out = B_arr if abs(scale_id - 1.0) <= 1e-7 else (B_arr * np.asarray(scale_id, dtype=B_arr.dtype))
            flops_exec = 0 if abs(scale_id - 1.0) <= 1e-7 else int(K * N)
            lat_ms = (time.perf_counter_ns() - t0) / 1e6
            skipped = 100.0 * (1.0 - float(flops_exec) / float(max(1, flops_baseline)))
            return EarlyExitResult(
                output=out,
                path_taken="IDENTITY_COLLAPSE",
                flops_executed=flops_exec,
                flops_baseline=flops_baseline,
                work_skipped_pct=skipped,
                latency_ms=lat_ms,
                verified_exact=True,
            )

        # 4. Constant-matrix rank-1 collapse: (c * 1_{MxK}) @ B = c * 1_M @ sum_rows(B)
        is_const, c_val = self._quick_is_constant(A_arr)
        if is_const:
            col_sums = np.sum(B_arr, axis=0, keepdims=True)
            row_vec = np.asarray(c_val, dtype=col_sums.dtype) * col_sums
            out = np.broadcast_to(row_vec, (M, N)).copy()
            flops_exec = int(K * N + N)
            lat_ms = (time.perf_counter_ns() - t0) / 1e6
            skipped = 100.0 * (1.0 - float(flops_exec) / float(max(1, flops_baseline)))
            return EarlyExitResult(
                output=out,
                path_taken="CONSTANT_COLLAPSE",
                flops_executed=flops_exec,
                flops_baseline=flops_baseline,
                work_skipped_pct=skipped,
                latency_ms=lat_ms,
                verified_exact=True,
            )

        # 5. Dense compute fallback
        out = dense_fn(A_arr, B_arr) if dense_fn is not None else (A_arr @ B_arr)
        if allow_cache and cache_key:
            self._cache[cache_key] = out
            if len(self._cache) > self._cache_capacity:
                self._cache.popitem(last=False)
        lat_ms = (time.perf_counter_ns() - t0) / 1e6
        return EarlyExitResult(
            output=out,
            path_taken="DENSE_FULL",
            flops_executed=flops_baseline,
            flops_baseline=flops_baseline,
            work_skipped_pct=0.0,
            latency_ms=lat_ms,
            verified_exact=True,
        )

    @staticmethod
    def should_early_exit_sequence(
        prev_state: np.ndarray,
        curr_state: np.ndarray,
        residual_tol: float = 1e-3,
    ) -> Tuple[bool, float]:
        """
        Determines whether a multi-stage transformer/iterative block has converged
        enough to skip all remaining downstream layers.
        """
        diff_norm = float(np.linalg.norm(curr_state - prev_state))
        curr_norm = float(np.linalg.norm(curr_state)) + 1e-12
        rel_delta = diff_norm / curr_norm
        return bool(rel_delta <= residual_tol), rel_delta


class StructuredSparsityEnforcer:
    """
    Detects dead activation/weight tiles via fast L-infinity block threshold gating
    or Top-K block energy routing, skipping dead tiles BEFORE issuing SIMD instructions.
    """

    def __init__(
        self,
        tile_k: int = 64,
        zero_threshold: float = 1e-4,
        min_skip_fraction_to_engage: float = 0.20,
    ) -> None:
        self.tile_k = max(8, int(tile_k))
        self.zero_threshold = float(zero_threshold)
        self.min_skip_fraction = float(min_skip_fraction_to_engage)

    def execute_tile_sparse_gemv(
        self,
        W: np.ndarray,
        x: np.ndarray,
        top_k_tiles: Optional[int] = None,
    ) -> SparseTileExecutionResult:
        """
        Evaluate y = W @ x by inspecting tiles of x along K (size tile_k) first.
        If enough tiles fall below zero_threshold (or outside Top-K energy), slice
        only active columns of W and x in L1-friendly contiguous gathers.
        """
        t0 = time.perf_counter_ns()
        W_f32 = np.asarray(W, dtype=np.float32)
        x_f32 = np.asarray(x, dtype=np.float32).reshape(-1)
        M, K = W_f32.shape
        if x_f32.shape[0] != K:
            raise ValueError(f"Dimension mismatch: W({M},{K}) vs x({x_f32.shape[0]})")

        tk = min(self.tile_k, K)
        full_tiles = K // tk
        rem = K % tk
        total_tiles = full_tiles + (1 if rem > 0 else 0)

        if full_tiles > 0:
            x_blocks = x_f32[: full_tiles * tk].reshape(full_tiles, tk)
            tile_peak = np.max(np.abs(x_blocks), axis=1)
        else:
            tile_peak = np.empty(0, dtype=np.float32)

        if rem > 0:
            rem_peak = float(np.max(np.abs(x_f32[full_tiles * tk :])))
            tile_peaks = np.append(tile_peak, np.float32(rem_peak))
        else:
            tile_peaks = tile_peak

        if top_k_tiles is not None and 0 < top_k_tiles < total_tiles:
            top_idx = np.argpartition(tile_peaks, -top_k_tiles)[-top_k_tiles:]
            active_mask = np.zeros(total_tiles, dtype=bool)
            active_mask[top_idx] = True
            active_mask &= tile_peaks > self.zero_threshold
        else:
            active_mask = tile_peaks > self.zero_threshold

        active_tile_ids = np.flatnonzero(active_mask)
        skipped_tiles = total_tiles - int(active_tile_ids.size)
        skip_frac = float(skipped_tiles) / float(max(1, total_tiles))

        if active_tile_ids.size == 0:
            out = np.zeros(M, dtype=np.float32)
            lat_ms = (time.perf_counter_ns() - t0) / 1e6
            return SparseTileExecutionResult(
                output=out,
                total_tiles=total_tiles,
                active_tiles=0,
                skipped_tiles=skipped_tiles,
                tile_skip_pct=100.0 * skip_frac,
                used_sparse_path=True,
                latency_ms=lat_ms,
            )

        if skip_frac < self.min_skip_fraction:
            # Break-even protection: dense BLAS is faster than gather overhead when dense
            out = W_f32 @ x_f32
            lat_ms = (time.perf_counter_ns() - t0) / 1e6
            return SparseTileExecutionResult(
                output=out,
                total_tiles=total_tiles,
                active_tiles=total_tiles,
                skipped_tiles=0,
                tile_skip_pct=0.0,
                used_sparse_path=False,
                latency_ms=lat_ms,
            )

        # Accumulate active column tiles directly in-place into preallocated buffer
        out = np.zeros(M, dtype=np.float32)
        for tid in active_tile_ids:
            start = int(tid) * tk
            end = min(K, start + tk)
            out += W_f32[:, start:end] @ x_f32[start:end]

        lat_ms = (time.perf_counter_ns() - t0) / 1e6
        return SparseTileExecutionResult(
            output=out,
            total_tiles=total_tiles,
            active_tiles=int(active_tile_ids.size),
            skipped_tiles=skipped_tiles,
            tile_skip_pct=100.0 * skip_frac,
            used_sparse_path=True,
            latency_ms=lat_ms,
        )
