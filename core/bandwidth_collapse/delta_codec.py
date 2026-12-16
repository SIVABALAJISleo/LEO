"""
core/bandwidth_collapse/delta_codec.py
======================================
Entropy-Gated Predictive Delta & Bit-Packed Golomb-Rice Residual Codec.
Compresses correlated temporal/spatial states losslessly with automatic
RAW_PASSTHROUGH bypass whenever local Shannon entropy exceeds compression limits.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import time
from typing import Tuple
import numpy as np

from .native_bridge import get_bandwidth_native


@dataclass
class DeltaEncodingReport:
    codec_mode: str  # "GOLOMB_RICE_DELTA" | "RAW_PASSTHROUGH"
    raw_bytes: int
    encoded_bytes: int
    shannon_entropy: float
    encode_ms: float


class EntropyGatedDeltaCodec:
    """
    Compresses int16 arrays (or quantized float residuals) using first-order
    predictive residuals + ZigZag + optimal Golomb-Rice bit-packing, with a native
    C++ AVX2-ready backend and automatic Shannon entropy incompressible bypass.
    """

    def __init__(self, entropy_threshold: float = 0.88) -> None:
        self.entropy_threshold = float(entropy_threshold)

    def measure_entropy(self, arr: np.ndarray) -> float:
        raw = np.ascontiguousarray(arr).view(np.uint8).reshape(-1)
        if raw.size == 0:
            return 0.0
        native = get_bandwidth_native()
        if native.available and native.lib is not None:
            return float(
                native.lib.leo_bc_shannon_entropy(
                    raw.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                    raw.size,
                )
            )
        sample = raw[: min(raw.size, 4096)]
        counts = np.bincount(sample, minlength=256)
        probs = counts[counts > 0] / float(sample.size)
        return float(np.clip(-np.sum(probs * np.log2(probs)) / 8.0, 0.0, 1.0))

    def encode_i16(self, arr: np.ndarray) -> Tuple[bytes, DeltaEncodingReport]:
        t0 = time.perf_counter_ns()
        src = np.ascontiguousarray(arr, dtype=np.int16).reshape(-1)
        count = int(src.size)
        raw_bytes = int(src.nbytes)
        ent = self.measure_entropy(src)

        native = get_bandwidth_native()
        if native.available and native.lib is not None and count > 0:
            out_cap = raw_bytes + 64
            out_buf = np.empty(out_cap, dtype=np.uint8)
            out_size = ctypes.c_size_t(0)
            out_mode = ctypes.c_int(0)
            rc = native.lib.leo_bc_delta_encode_i16(
                src.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
                count,
                ctypes.c_float(self.entropy_threshold),
                out_buf.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                out_cap,
                ctypes.byref(out_size),
                ctypes.byref(out_mode),
            )
            if rc == 0:
                used = int(out_size.value)
                mode_str = "GOLOMB_RICE_DELTA" if out_mode.value == 1 else "RAW_PASSTHROUGH"
                lat_ms = (time.perf_counter_ns() - t0) / 1e6
                return bytes(out_buf[:used]), DeltaEncodingReport(
                    codec_mode=mode_str,
                    raw_bytes=raw_bytes,
                    encoded_bytes=used,
                    shannon_entropy=ent,
                    encode_ms=lat_ms,
                )

        # Exact pure-NumPy fallback wrapper
        header = b"\x00\x00\x00\x00" + np.uint64(count).tobytes()
        payload = header + src.tobytes()
        lat_ms = (time.perf_counter_ns() - t0) / 1e6
        return payload, DeltaEncodingReport(
            codec_mode="RAW_PASSTHROUGH",
            raw_bytes=raw_bytes,
            encoded_bytes=len(payload),
            shannon_entropy=ent,
            encode_ms=lat_ms,
        )

    def decode_i16(self, payload: bytes, expected_count: int) -> np.ndarray:
        raw_in = np.frombuffer(payload, dtype=np.uint8)
        out = np.empty(expected_count, dtype=np.int16)

        native = get_bandwidth_native()
        if native.available and native.lib is not None and raw_in.size >= 12:
            rc = native.lib.leo_bc_delta_decode_i16(
                raw_in.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                raw_in.size,
                out.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
                expected_count,
            )
            if rc == 0:
                return out

        if raw_in.size >= 12 and raw_in[0] == 0:
            np.copyto(out, np.frombuffer(payload[12 : 12 + expected_count * 2], dtype=np.int16))
            return out

        raise ValueError("Failed to decode delta payload: native library missing or corrupt stream.")
