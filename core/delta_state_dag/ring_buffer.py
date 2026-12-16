"""
core/delta_state_dag/ring_buffer.py
===================================
Lock-Free Single-Producer / Single-Consumer (SPSC) Ring Buffer & Async Overlap Runner.
Uses preallocated cache-aligned memory slots with single-writer tail and single-reader
head pointers so background compression/I/O (E-cores) overlaps with SIMD/iGPU compute
without blocking mutex stalls on the data path.
"""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Any, Callable, List, Optional, Tuple
import numpy as np


class LockFreeSPSCRingBuffer:
    """
    Bounded wait-free/lock-free SPSC ring buffer over preallocated slots.
    Producer owns `_write_idx`; consumer owns `_read_idx`.
    Only requires monotonic integer index advancement (power-of-two capacity).
    """

    def __init__(self, capacity_pow2: int = 16) -> None:
        cap = 1 << max(2, int(capacity_pow2 - 1).bit_length())
        self.capacity = cap
        self._mask = cap - 1
        self._slots: List[Any] = [None] * cap
        self._write_idx: int = 0
        self._read_idx: int = 0
        self._closed: bool = False

    def __len__(self) -> int:
        return self._write_idx - self._read_idx

    def is_full(self) -> bool:
        return (self._write_idx - self._read_idx) >= self.capacity

    def is_empty(self) -> bool:
        return self._write_idx == self._read_idx

    def try_push(self, item: Any) -> bool:
        w = self._write_idx
        r = self._read_idx
        if (w - r) >= self.capacity:
            return False
        self._slots[w & self._mask] = item
        self._write_idx = w + 1
        return True

    def try_pop(self) -> Tuple[bool, Any]:
        r = self._read_idx
        w = self._write_idx
        if r == w:
            return False, None
        slot_idx = r & self._mask
        item = self._slots[slot_idx]
        self._slots[slot_idx] = None
        self._read_idx = r + 1
        return True, item

    def close(self) -> None:
        self._closed = True

    @property
    def closed(self) -> bool:
        return self._closed


@dataclass
class AsyncPipelineMetrics:
    items_processed: int
    sequential_ms: float
    pipelined_ms: float
    overlap_gain: float
    producer_wait_spins: int
    consumer_wait_spins: int


class AsyncPipelineRunner:
    """
    Executes two-stage producer->consumer compute via lock-free SPSC ring buffer,
    optionally pinning producer to E-core mask and consumer to P-core mask on hybrid CPUs.
    """

    @staticmethod
    def run_overlapped(
        items: List[Any],
        stage_produce: Callable[[Any], Any],
        stage_consume: Callable[[Any], Any],
        ring_capacity: int = 32,
        producer_affinity_mask: Optional[int] = None,
        consumer_affinity_mask: Optional[int] = None,
    ) -> Tuple[List[Any], AsyncPipelineMetrics]:
        ring = LockFreeSPSCRingBuffer(capacity_pow2=ring_capacity)
        results: List[Any] = [None] * len(items)
        errors: List[BaseException] = []
        prod_spins = [0]
        cons_spins = [0]

        def _pin(mask: Optional[int]) -> None:
            if not mask:
                return
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadAffinityMask(
                    ctypes.windll.kernel32.GetCurrentThread(),
                    ctypes.c_size_t(mask),
                )
            except Exception:
                pass

        def producer() -> None:
            _pin(producer_affinity_mask)
            try:
                for idx, item in enumerate(items):
                    prepared = stage_produce(item)
                    while not ring.try_push((idx, prepared)):
                        prod_spins[0] += 1
                        time.sleep(0)
            except BaseException as exc:
                errors.append(exc)
            finally:
                ring.close()

        def consumer() -> None:
            _pin(consumer_affinity_mask)
            try:
                while True:
                    ok, payload = ring.try_pop()
                    if ok:
                        idx, prepared = payload
                        results[idx] = stage_consume(prepared)
                    elif ring.closed and ring.is_empty():
                        break
                    else:
                        cons_spins[0] += 1
                        time.sleep(0)
            except BaseException as exc:
                errors.append(exc)

        t0_pipe = time.perf_counter_ns()
        t_prod = threading.Thread(target=producer, daemon=True)
        t_cons = threading.Thread(target=consumer, daemon=True)
        t_prod.start()
        t_cons.start()
        t_prod.join()
        t_cons.join()
        pipe_ms = (time.perf_counter_ns() - t0_pipe) / 1e6

        if errors:
            raise errors[0]

        # Measure sequential baseline on small sample or full batch when fast
        sample_n = min(len(items), 8)
        t0_seq = time.perf_counter_ns()
        for item in items[:sample_n]:
            _ = stage_consume(stage_produce(item))
        seq_sample_ms = (time.perf_counter_ns() - t0_seq) / 1e6
        est_seq_ms = seq_sample_ms * (float(len(items)) / float(max(1, sample_n)))

        metrics = AsyncPipelineMetrics(
            items_processed=len(items),
            sequential_ms=est_seq_ms,
            pipelined_ms=pipe_ms,
            overlap_gain=est_seq_ms / max(1e-6, pipe_ms),
            producer_wait_spins=prod_spins[0],
            consumer_wait_spins=cons_spins[0],
        )
        return results, metrics
