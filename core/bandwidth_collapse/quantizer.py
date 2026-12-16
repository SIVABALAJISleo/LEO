"""
core/bandwidth_collapse/quantizer.py
====================================
Cache-line-aligned allocation, vectorized sub-byte quantization (Ternary 2-bit & INT4),
and zero-copy native AVX2 VPSHUFB LUT matrix-vector multiplication.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
from typing import Tuple
import numpy as np

from .native_bridge import get_bandwidth_native


def alloc_aligned_array(
    shape: Tuple[int, ...],
    dtype: np.dtype | type = np.float32,
    alignment: int = 64,
) -> np.ndarray:
    """
    Allocate a C-contiguous NumPy array guaranteed aligned to 64-byte cache lines
    (or 4096-byte OS page boundaries for iGPU shared-memory pinning).
    """
    dt = np.dtype(dtype)
    count = int(np.prod(shape))
    nbytes = max(alignment, count * dt.itemsize)
    raw = np.empty(nbytes + alignment, dtype=np.uint8)
    addr = int(raw.ctypes.data)
    offset = (alignment - (addr % alignment)) % alignment
    return raw[offset : offset + count * dt.itemsize].view(dt).reshape(shape)


def _pack_ternary_blocked_numpy(W_tern: np.ndarray) -> np.ndarray:
    M, K = W_tern.shape
    M_pad = (M + 31) & ~31
    K_pad = (K + 63) & ~63
    if M_pad != M or K_pad != K:
        Wp = np.zeros((M_pad, K_pad), dtype=np.int8)
        Wp[:M, :K] = W_tern
    else:
        Wp = W_tern
    # Encode {-1->2, 0->0, +1->1} matching lut_kernels.cpp
    code = np.where(Wp > 0, np.uint8(1), np.where(Wp < 0, np.uint8(2), np.uint8(0)))
    c4 = code.reshape(M_pad, K_pad // 4, 4)
    n0 = c4[:, :, 0] | (c4[:, :, 1] << 2)
    n1 = c4[:, :, 2] | (c4[:, :, 3] << 2)
    packed_rm = (n0 | (n1 << 4)).astype(np.uint8)  # [M_pad, K_pad//4]
    # Reshape into [M_pad//32, 32, K_pad//4] -> transpose to [M_pad//32, K_pad//4, 32]
    blocked = packed_rm.reshape(M_pad // 32, 32, K_pad // 4).transpose(0, 2, 1)
    out = alloc_aligned_array(blocked.shape, dtype=np.uint8, alignment=64)
    np.copyto(out, blocked)
    return out


def _pack_int4_blocked_numpy(W_q4: np.ndarray) -> np.ndarray:
    M, K = W_q4.shape
    M_pad = (M + 31) & ~31
    K_pad = (K + 15) & ~15
    if M_pad != M or K_pad != K:
        Wp = np.zeros((M_pad, K_pad), dtype=np.int8)
        Wp[:M, :K] = W_q4
    else:
        Wp = W_q4
    u = (np.clip(Wp, -8, 7).astype(np.int16) + 8).astype(np.uint8)
    u2 = u.reshape(M_pad, K_pad // 2, 2)
    packed_rm = (u2[:, :, 0] | (u2[:, :, 1] << 4)).astype(np.uint8)
    blocked = packed_rm.reshape(M_pad // 32, 32, K_pad // 2).transpose(0, 2, 1)
    out = alloc_aligned_array(blocked.shape, dtype=np.uint8, alignment=64)
    np.copyto(out, blocked)
    return out


@dataclass
class QuantizedTernaryMatrix:
    M: int
    K: int
    blocked_bytes: np.ndarray
    row_scales: np.ndarray
    original_nbytes: int

    @property
    def compressed_nbytes(self) -> int:
        return int(self.blocked_bytes.nbytes + self.row_scales.nbytes)

    def gemv(self, x: np.ndarray) -> np.ndarray:
        x_f32 = np.ascontiguousarray(x, dtype=np.float32).reshape(-1)
        if x_f32.size != self.K:
            raise ValueError(f"Expected vector length {self.K}, got {x_f32.size}")

        native = get_bandwidth_native()
        out = alloc_aligned_array((self.M,), dtype=np.float32, alignment=64)
        if native.available and native.lib is not None:
            native.lib.leo_bc_vpshufb_ternary_gemv(
                self.blocked_bytes.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                self.row_scales.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                x_f32.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self.M,
                self.K,
            )
            return out

        W_dense = self.dequantize()
        np.copyto(out, W_dense @ x_f32)
        return out

    def dequantize(self) -> np.ndarray:
        M_pad = (self.M + 31) & ~31
        K_pad = (self.K + 63) & ~63
        rm = self.blocked_bytes.reshape(M_pad // 32, K_pad // 4, 32).transpose(0, 2, 1).reshape(M_pad, K_pad // 4)
        dec = np.array([0, 1, -1, 0], dtype=np.float32)
        w = np.empty((M_pad, K_pad), dtype=np.float32)
        w[:, 0::4] = dec[rm & 0x03]
        w[:, 1::4] = dec[(rm >> 2) & 0x03]
        w[:, 2::4] = dec[(rm >> 4) & 0x03]
        w[:, 3::4] = dec[(rm >> 6) & 0x03]
        return (w[: self.M, : self.K] * self.row_scales[:, np.newaxis]).astype(np.float32)


@dataclass
class QuantizedInt4Matrix:
    M: int
    K: int
    blocked_bytes: np.ndarray
    row_scales: np.ndarray
    original_nbytes: int

    @property
    def compressed_nbytes(self) -> int:
        return int(self.blocked_bytes.nbytes + self.row_scales.nbytes)

    def gemv(self, x: np.ndarray) -> np.ndarray:
        x_f32 = np.ascontiguousarray(x, dtype=np.float32).reshape(-1)
        if x_f32.size != self.K:
            raise ValueError(f"Expected vector length {self.K}, got {x_f32.size}")

        native = get_bandwidth_native()
        out = alloc_aligned_array((self.M,), dtype=np.float32, alignment=64)
        if native.available and native.lib is not None:
            native.lib.leo_bc_vpshufb_int4_gemv(
                self.blocked_bytes.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                self.row_scales.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                x_f32.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                out.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                self.M,
                self.K,
            )
            return out

        W_dense = self.dequantize()
        np.copyto(out, W_dense @ x_f32)
        return out

    def dequantize(self) -> np.ndarray:
        M_pad = (self.M + 31) & ~31
        K_pad = (self.K + 15) & ~15
        rm = self.blocked_bytes.reshape(M_pad // 32, K_pad // 2, 32).transpose(0, 2, 1).reshape(M_pad, K_pad // 2)
        w = np.empty((M_pad, K_pad), dtype=np.float32)
        w[:, 0::2] = (rm & 0x0F).astype(np.float32) - 8.0
        w[:, 1::2] = ((rm >> 4) & 0x0F).astype(np.float32) - 8.0
        return (w[: self.M, : self.K] * self.row_scales[:, np.newaxis]).astype(np.float32)


class SubByteQuantizer:
    """Vectorized 64-byte cache-aligned sub-byte quantizer targeting native AVX2 VPSHUFB."""

    @staticmethod
    def quantize_ternary_tmac(W: np.ndarray) -> QuantizedTernaryMatrix:
        W_f32 = np.ascontiguousarray(W, dtype=np.float32)
        if W_f32.ndim != 2:
            raise ValueError(f"Expected 2D matrix, got {W_f32.shape}")
        M, K = W_f32.shape

        # Vectorized MMSE ternary threshold & row scale computation (zero Python row loops)
        thresholds = 0.5 * np.mean(np.abs(W_f32), axis=1, keepdims=True)
        T = np.where(np.abs(W_f32) < thresholds, np.int8(0), np.sign(W_f32).astype(np.int8))
        T_f32 = T.astype(np.float32)
        norms_sq = np.sum(T_f32 * T_f32, axis=1)
        dots = np.sum(W_f32 * T_f32, axis=1)
        row_scales = alloc_aligned_array((M,), dtype=np.float32, alignment=64)
        np.copyto(row_scales, np.where(norms_sq > 0.0, dots / np.maximum(norms_sq, 1.0), 1.0).astype(np.float32))

        native = get_bandwidth_native()
        M_pad = (M + 31) & ~31
        K_pad = (K + 63) & ~63
        if native.available and native.lib is not None:
            blocked = alloc_aligned_array(((M_pad // 32) * (K_pad // 4) * 32,), dtype=np.uint8, alignment=64)
            T_c = np.ascontiguousarray(T, dtype=np.int8)
            native.lib.leo_bc_pack_ternary_tmac_blocked(
                T_c.ctypes.data_as(ctypes.POINTER(ctypes.c_int8)),
                blocked.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                M,
                K,
            )
        else:
            blocked = _pack_ternary_blocked_numpy(T).reshape(-1)

        return QuantizedTernaryMatrix(
            M=M,
            K=K,
            blocked_bytes=blocked,
            row_scales=row_scales,
            original_nbytes=int(W_f32.nbytes),
        )

    @staticmethod
    def quantize_int4_tmac(W: np.ndarray) -> QuantizedInt4Matrix:
        W_f32 = np.ascontiguousarray(W, dtype=np.float32)
        if W_f32.ndim != 2:
            raise ValueError(f"Expected 2D matrix, got {W_f32.shape}")
        M, K = W_f32.shape

        max_abs = np.max(np.abs(W_f32), axis=1)
        scales = np.where(max_abs > 1e-8, max_abs / np.float32(7.0), np.float32(1.0)).astype(np.float32)
        row_scales = alloc_aligned_array((M,), dtype=np.float32, alignment=64)
        np.copyto(row_scales, scales)

        q4 = np.clip(np.round(W_f32 / scales[:, np.newaxis]), -8, 7).astype(np.int8)

        native = get_bandwidth_native()
        M_pad = (M + 31) & ~31
        K_pad = (K + 15) & ~15
        if native.available and native.lib is not None:
            blocked = alloc_aligned_array(((M_pad // 32) * (K_pad // 2) * 32,), dtype=np.uint8, alignment=64)
            q4_c = np.ascontiguousarray(q4, dtype=np.int8)
            native.lib.leo_bc_pack_int4_tmac_blocked(
                q4_c.ctypes.data_as(ctypes.POINTER(ctypes.c_int8)),
                blocked.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                M,
                K,
            )
        else:
            blocked = _pack_int4_blocked_numpy(q4).reshape(-1)

        return QuantizedInt4Matrix(
            M=M,
            K=K,
            blocked_bytes=blocked,
            row_scales=row_scales,
            original_nbytes=int(W_f32.nbytes),
        )
