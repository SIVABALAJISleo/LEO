"""
kernelsynth/verifier.py
=======================
Stage 4: Numerics verification, median timing vs strong NumPy/native baseline,
>=1.10x gate, persistent caching, and guaranteed safe fallback on compile error,
timeout, or insufficient speedup.
"""

from __future__ import annotations

import ctypes
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import numpy as np

from bench.harness import BenchmarkHarness
from kernelsynth.cache import KernelCache
from kernelsynth.codegen import KernelCodegen, SynthesisCompileError, SynthesisTimeoutError
from kernelsynth.planner import SchedulePlanner
from kernelsynth.profiler import profile_target
from perf_stack.config import get_config
from perf_stack.numerics import NumericsError, verify_numerics


@dataclass
class SynthesisResult:
    op_name: str
    winner_schedule: str
    cache_hit: bool
    used_fallback: bool
    fallback_reason: str
    baseline_ms: float
    synthesized_ms: float
    speedup: float
    max_abs_err: float
    rel_l2_err: float
    source_path: Optional[str]
    binary_path: Optional[str]
    generations_run: int = 1
    p95_ms: float = 0.0
    lineage: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class KernelSynthEngine:
    def __init__(self, cache_root: Optional[Path] = None, min_speedup: float = 1.10, timeout_sec: int = 120):
        cfg = get_config().layers.get("layer4_kernelsynth", {})
        self.profile = profile_target()
        self.planner = SchedulePlanner()
        self.codegen = KernelCodegen()
        self.cache = KernelCache(cache_root=cache_root)
        self.min_speedup = float(cfg.get("min_speedup", min_speedup))
        self.timeout_sec = int(timeout_sec)
        self.max_candidates = int(cfg.get("max_candidates_per_op", 4))
        self.generations = max(1, int(cfg.get("generations", 3)))
        self.use_cache = bool(cfg.get("use_cache", True))

    def _bench_fn(self, fn: Callable[[], Any], warmup: int = 3, iters: int = 11) -> tuple[Any, float]:
        out = None
        for _ in range(warmup):
            out = fn()
        times = []
        for _ in range(iters):
            t0 = time.perf_counter_ns()
            out = fn()
            times.append((time.perf_counter_ns() - t0) / 1e6)
        return out, float(np.median(times))

    def _bench_fn_stats(self, fn: Callable[[], Any], warmup: int = 3, iters: int = 11) -> tuple[Any, float, float]:
        harness = BenchmarkHarness(warmup_iters=warmup, measure_iters=iters, thermal_soak_ms=0)
        out, stats = harness.measure("kernelsynth_candidate", fn, iters=iters)
        return out, float(stats.median_ms), float(stats.p95_ms)

    def synthesize_and_benchmark(
        self,
        op_name: str,
        *,
        force_bad_source: Optional[str] = None,
        timeout_override: Optional[int] = None,
    ) -> SynthesisResult:
        rng = np.random.default_rng(4242)
        t_out = self.timeout_sec if timeout_override is None else int(timeout_override)

        # Prepare operator-specific strong NumPy baseline & inputs
        if op_name == "fused_rmsnorm_quant_i8":
            N = 262144
            x = np.ascontiguousarray(rng.standard_normal(N), dtype=np.float32)
            w = np.ascontiguousarray(rng.uniform(0.5, 1.5, size=N), dtype=np.float32)
            eps = 1e-5

            def ref_fn():
                rms = np.sqrt(np.mean(x * x) + eps)
                y = (x / rms) * w
                s = float(np.max(np.abs(y))) / 127.0
                return np.clip(np.rint(y / s), -127, 127).astype(np.int8)

        elif op_name == "fused_relu2_sparse_gate":
            N = 524288
            # 85% negative / inhibited gate neurons matching transformer MLP sparsity
            gate = np.ascontiguousarray(rng.uniform(-1.5, 0.2, size=N), dtype=np.float32)
            up = np.ascontiguousarray(rng.standard_normal(N), dtype=np.float32)

            def ref_fn():
                r = np.maximum(0.0, gate)
                return (r * r) * up

        elif op_name == "fused_q4_gemv":
            M, K, group = 1024, 1024, 64
            q4 = rng.integers(0, 256, size=(M, K // 2), dtype=np.uint8)
            scales = np.ascontiguousarray(rng.uniform(0.01, 0.05, size=(M, K // group)), dtype=np.float32)
            x = np.ascontiguousarray(rng.standard_normal(K), dtype=np.float32)

            def ref_fn():
                lo = (q4 & 0x0F).astype(np.int32) - 8
                hi = ((q4 >> 4) & 0x0F).astype(np.int32) - 8
                w_dec = np.empty((M, K), dtype=np.float32)
                w_dec[:, 0::2] = lo.astype(np.float32)
                w_dec[:, 1::2] = hi.astype(np.float32)
                w_dec = (w_dec.reshape(M, K // group, group) * scales[:, :, None]).reshape(M, K)
                return w_dec @ x

        else:
            raise ValueError(f"Unsupported KernelSynth op: {op_name}")

        ref_out, base_ms = self._bench_fn(ref_fn)

        def _exec_lib(lib_path: Path):
            lib = ctypes.CDLL(str(lib_path))
            if op_name == "fused_rmsnorm_quant_i8":
                fn = getattr(lib, op_name)
                fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_float]
                fn.restype = ctypes.c_float
                out_q = np.empty_like(ref_out)
                _, med_ms, p95_ms = self._bench_fn_stats(
                    lambda: fn(x.ctypes.data, w.ctypes.data, out_q.ctypes.data, N, eps)
                )
                rep = verify_numerics(out_q, ref_out, name=op_name, atol=1.0, rtol=0.05)
                return med_ms, p95_ms, rep
            if op_name == "fused_relu2_sparse_gate":
                fn = getattr(lib, op_name)
                fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
                fn.restype = None
                out_f = np.empty_like(ref_out)
                _, med_ms, p95_ms = self._bench_fn_stats(
                    lambda: fn(gate.ctypes.data, up.ctypes.data, out_f.ctypes.data, N)
                )
                rep = verify_numerics(out_f, ref_out, name=op_name, rtol=1e-5, atol=1e-5, rel_l2_tol=1e-5)
                return med_ms, p95_ms, rep
            fn = getattr(lib, op_name)
            fn.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
            ]
            fn.restype = None
            out_g = np.empty_like(ref_out)
            _, med_ms, p95_ms = self._bench_fn_stats(
                lambda: fn(q4.ctypes.data, scales.ctypes.data, x.ctypes.data, out_g.ctypes.data, M, K, group)
            )
            rep = verify_numerics(out_g, ref_out, name=op_name, rtol=1e-4, atol=1e-3, rel_l2_tol=1e-5)
            return med_ms, p95_ms, rep

        # Forced failure / timeout safety test path
        if force_bad_source is not None or t_out == 0:
            try:
                with tempfile.TemporaryDirectory() as td:
                    src_try = force_bad_source if force_bad_source is not None else "int main_bad( {"
                    self.codegen.compile_source(src_try, Path(td) / f"{op_name}{self.cache.lib_ext}", timeout_sec=max(0, t_out))
            except (SynthesisCompileError, SynthesisTimeoutError) as exc:
                return SynthesisResult(
                    op_name=op_name,
                    winner_schedule="safe_python_baseline_fallback",
                    cache_hit=False,
                    used_fallback=True,
                    fallback_reason=str(exc),
                    baseline_ms=round(base_ms, 4),
                    synthesized_ms=round(base_ms, 4),
                    speedup=1.0,
                    max_abs_err=0.0,
                    rel_l2_err=0.0,
                    source_path=None,
                    binary_path=None,
                )

        evol_cache_key = self.codegen.compute_hash(
            f"evol_v3|gens={self.generations}|op={op_name}|maxc={self.max_candidates}",
            self.profile.arch_tag,
        )
        if self.use_cache:
            cached = self.cache.lookup(self.profile.arch_tag, evol_cache_key)
            if cached is not None and cached.get("evolutionary_lineage"):
                try:
                    med_ms, p95_ms, rep = _exec_lib(Path(cached["binary_path"]))
                    sp = base_ms / max(med_ms, 1e-6)
                    if sp >= self.min_speedup:
                        return SynthesisResult(
                            op_name=op_name,
                            winner_schedule=cached["schedule_id"],
                            cache_hit=True,
                            used_fallback=False,
                            fallback_reason="",
                            baseline_ms=round(base_ms, 4),
                            synthesized_ms=round(med_ms, 4),
                            speedup=round(sp, 3),
                            max_abs_err=rep.max_abs_err,
                            rel_l2_err=rep.rel_l2_err,
                            source_path=cached.get("review_source_path") or cached.get("source_path"),
                            binary_path=cached.get("binary_path"),
                            generations_run=int(cached.get("generations", self.generations)),
                            p95_ms=round(p95_ms, 4),
                            lineage=list(cached.get("evolutionary_lineage", [])),
                        )
                except Exception:
                    pass

        # Multi-generation AlphaEvolve / OpenEvolve evolutionary synthesis loop
        work_dir = self.cache.entry_dir(self.profile.arch_tag, "_work")
        population = self.planner.generate_candidates(op_name, self.profile, max_candidates=self.max_candidates)
        best: Optional[Dict[str, Any]] = None
        lineage: List[Dict[str, Any]] = []
        evaluated_sigs = set()

        for gen in range(self.generations):
            gen_valid: List[Dict[str, Any]] = []
            for cand in population:
                sig = (cand.unroll, getattr(cand, "tile_size", 256), cand.use_openmp, cand.prefetch, cand.omp_schedule, cand.accum_chains)
                if sig in evaluated_sigs:
                    continue
                evaluated_sigs.add(sig)
                src = self.codegen.emit_source(op_name, cand)
                op_hash = self.codegen.compute_hash(src, self.profile.arch_tag)
                tmp_lib = work_dir / f"{op_name}_{op_hash}_{cand.schedule_id}{self.cache.lib_ext}"
                try:
                    if not tmp_lib.exists():
                        self.codegen.compile_source(src, tmp_lib, use_openmp=cand.use_openmp, timeout_sec=t_out)
                    med_ms, p95_ms, rep = _exec_lib(tmp_lib)
                    sp = base_ms / max(med_ms, 1e-6)
                    score_ms = 0.7 * med_ms + 0.3 * p95_ms
                    accepted = sp >= self.min_speedup
                    lineage.append(
                        {
                            "generation": gen,
                            "schedule_id": cand.schedule_id,
                            "parent_schedule_id": cand.parent_schedule_id,
                            "unroll": cand.unroll,
                            "tile_size": getattr(cand, "tile_size", 256),
                            "prefetch": cand.prefetch,
                            "omp_schedule": cand.omp_schedule,
                            "accum_chains": cand.accum_chains,
                            "med_ms": round(med_ms, 4),
                            "p95_ms": round(p95_ms, 4),
                            "score_ms": round(score_ms, 4),
                            "speedup": round(sp, 3),
                            "accepted": accepted,
                        }
                    )
                    if accepted:
                        entry = {
                            "cand": cand,
                            "src": src,
                            "hash": op_hash,
                            "tmp_lib": tmp_lib,
                            "med_ms": med_ms,
                            "p95_ms": p95_ms,
                            "score_ms": score_ms,
                            "sp": sp,
                            "rep": rep,
                            "speedup": sp,
                        }
                        gen_valid.append(entry)
                        if best is None or entry["score_ms"] < best["score_ms"]:
                            best = entry
                except (SynthesisCompileError, SynthesisTimeoutError, NumericsError) as exc:
                    lineage.append(
                        {
                            "generation": gen,
                            "schedule_id": cand.schedule_id,
                            "parent_schedule_id": cand.parent_schedule_id,
                            "accepted": False,
                            "error": str(exc)[:120],
                        }
                    )
                    continue

            if gen + 1 < self.generations:
                pool = sorted(gen_valid, key=lambda e: e["score_ms"])
                survivors = [e["cand"] for e in pool[:2]]
                if not survivors and best is not None:
                    survivors = [best["cand"]]
                population = self.planner.mutate_and_crossover(
                    op_name,
                    survivors,
                    self.profile,
                    gen=gen + 1,
                    max_candidates=self.max_candidates,
                )
                if not population:
                    break

        if best is None:
            return SynthesisResult(
                op_name=op_name,
                winner_schedule="safe_python_baseline_fallback",
                cache_hit=False,
                used_fallback=True,
                fallback_reason=f"No candidate cleared {self.min_speedup:.2f}x gate + verify_numerics()",
                baseline_ms=round(base_ms, 4),
                synthesized_ms=round(base_ms, 4),
                speedup=1.0,
                max_abs_err=0.0,
                rel_l2_err=0.0,
                source_path=None,
                binary_path=None,
                generations_run=self.generations,
                p95_ms=round(base_ms, 4),
                lineage=lineage,
            )

        stored = self.cache.store(
            arch_tag=self.profile.arch_tag,
            op_name=op_name,
            op_hash=evol_cache_key,
            schedule_id=best["cand"].schedule_id,
            c_source=best["src"],
            built_lib_path=best["tmp_lib"],
            speedup=best["sp"],
            generations=self.generations,
            p95_ms=best["p95_ms"],
            tile_size=getattr(best["cand"], "tile_size", 256),
            lineage=lineage,
        )
        return SynthesisResult(
            op_name=op_name,
            winner_schedule=best["cand"].schedule_id,
            cache_hit=False,
            used_fallback=False,
            fallback_reason="",
            baseline_ms=round(base_ms, 4),
            synthesized_ms=round(best["med_ms"], 4),
            speedup=round(best["sp"], 3),
            max_abs_err=best["rep"].max_abs_err,
            rel_l2_err=best["rep"].rel_l2_err,
            source_path=stored["review_source_path"],
            binary_path=stored["binary_path"],
            generations_run=self.generations,
            p95_ms=round(best["p95_ms"], 4),
            lineage=lineage,
        )
