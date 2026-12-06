"""kernelsynth/codegen.py: Stage 3 C99 AVX2/FMA/OpenMP emitter + 120s timeout compiler."""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Dict, Optional

from kernelsynth.planner import ScheduleCandidate

REPO_ROOT = Path(__file__).resolve().parent.parent


class SynthesisCompileError(RuntimeError):
    """Raised when synthesized C99 kernel fails compilation."""


class SynthesisTimeoutError(TimeoutError):
    """Raised when C99 compiler exceeds timeout guard."""


class KernelCodegen:
    def emit_source(self, op_name: str, cand: ScheduleCandidate) -> str:
        sched = getattr(cand, "omp_schedule", "static")
        if sched not in ("static", "guided", "dynamic"):
            sched = "static"
        unroll = max(1, min(8, int(getattr(cand, "unroll", 2))))
        chains = max(1, min(4, int(getattr(cand, "accum_chains", 1))))
        tile_size = max(64, int(getattr(cand, "tile_size", 256)))
        prefetch = bool(getattr(cand, "prefetch", False))
        subgroup_pack = bool(getattr(cand, "subgroup_pack", False))
        gen = int(getattr(cand, "generation", 0))
        parent_id = getattr(cand, "parent_schedule_id", "root")
        omp_chunk = max(16, tile_size // 4) if sched == "dynamic" else ""
        sched_clause = f"{sched}, {omp_chunk}" if omp_chunk else sched

        omp_pragma = f"#pragma omp parallel for schedule({sched_clause})" if cand.use_openmp else ""
        omp_red_pragma = (
            f"#pragma omp parallel for reduction(+:sum_sq) schedule({sched_clause})"
            if cand.use_openmp else ""
        )
        omp_max_pragma = (
            f"#pragma omp parallel for reduction(max:max_abs) schedule({sched_clause})"
            if cand.use_openmp else ""
        )
        header_meta = (
            f"/* Synthesized by Project LEO KernelSynth v3 (evol gen={gen} parent={parent_id}) "
            f"| op={op_name} schedule={cand.schedule_id} unroll={unroll} tile={tile_size} "
            f"prefetch={int(prefetch)} omp={sched} chains={chains} sg_pack={int(subgroup_pack)} */"
        )

        if op_name == "fused_rmsnorm_quant_i8":
            vec_step = 8 * unroll
            pf_stmt_quant = (
                f"_mm_prefetch((const char*)(x + i + {vec_step + 64}), _MM_HINT_T0);\n"
                f"        _mm_prefetch((const char*)(weight + i + {vec_step + 64}), _MM_HINT_T0);"
                if prefetch else ""
            )
            vec_blocks = "\n".join(
                [
                    f"""        {{
            __m256 vx = _mm256_loadu_ps(x + i + {k * 8});
            __m256 vw = _mm256_loadu_ps(weight + i + {k * 8});
            __m256 vy = _mm256_mul_ps(_mm256_mul_ps(vx, vw), vcomb);
            vy = _mm256_max_ps(vmin, _mm256_min_ps(vmax, vy));
            __m256i vi = _mm256_cvtps_epi32(vy);
            int32_t tmp[8];
            _mm256_storeu_si256((__m256i*)tmp, vi);
            for (int t = 0; t < 8; ++t) out_q[i + {k * 8} + t] = (int8_t)tmp[t];
        }}"""
                    for k in range(unroll)
                ]
            )
            pf_stmt_red = (
                f"_mm_prefetch((const char*)(x + i + {unroll * 8 + 64}), _MM_HINT_T0);"
                if prefetch else ""
            )
            red_step = chains
            red_terms = "\n".join(
                [f"        double v{c} = (double)x[i + {c}]; local_s += v{c} * v{c};" for c in range(red_step)]
            )
            return f"""
{header_meta}
#include <math.h>
#include <stdint.h>
#include <immintrin.h>
#ifdef _WIN32
#define KS_API __declspec(dllexport)
#else
#define KS_API
#endif

KS_API float {op_name}(const float* x, const float* weight, int8_t* out_q, uint32_t N, float eps) {{
    double sum_sq = 0.0;
    uint32_t red_lim = (N / {red_step}U) * {red_step}U;
    {omp_red_pragma}
    for (int32_t i = 0; i < (int32_t)red_lim; i += {red_step}) {{
        {pf_stmt_red}
        double local_s = 0.0;
{red_terms}
        sum_sq += local_s;
    }}
    for (uint32_t i = red_lim; i < N; ++i) {{
        double v = (double)x[i];
        sum_sq += v * v;
    }}
    float inv_rms = 1.0f / sqrtf((float)(sum_sq / (double)N) + eps);
    float max_abs = 0.0f;
    {omp_max_pragma}
    for (int32_t i = 0; i < (int32_t)N; ++i) {{
        float y = x[i] * inv_rms * weight[i];
        float ay = y < 0.0f ? -y : y;
        if (ay > max_abs) max_abs = ay;
    }}
    float scale = (max_abs > 0.0f) ? (max_abs / 127.0f) : 1.0f;
    float inv_scale = (max_abs > 0.0f) ? (127.0f / max_abs) : 0.0f;
    float comb = inv_rms * inv_scale;
    const __m256 vcomb = _mm256_set1_ps(comb);
    const __m256 vmin = _mm256_set1_ps(-127.0f);
    const __m256 vmax = _mm256_set1_ps(127.0f);
    uint32_t vec_lim = (N / {vec_step}U) * {vec_step}U;
    {omp_pragma}
    for (int32_t i = 0; i < (int32_t)vec_lim; i += {vec_step}) {{
        {pf_stmt_quant}
{vec_blocks}
    }}
    for (uint32_t i = vec_lim; i < N; ++i) {{
        float v = x[i] * weight[i] * comb;
        if (v > 127.0f) v = 127.0f;
        if (v < -127.0f) v = -127.0f;
        int iv = (int)lrintf(v);
        out_q[i] = (int8_t)iv;
    }}
    return scale;
}}
"""
        if op_name == "fused_relu2_sparse_gate":
            vec_step = 8 * unroll
            pf_stmt = (
                f"_mm_prefetch((const char*)(gate + i + {vec_step + 64}), _MM_HINT_T0);\n"
                f"        _mm_prefetch((const char*)(up + i + {vec_step + 64}), _MM_HINT_T0);"
                if prefetch else ""
            )
            gate_blocks = "\n".join(
                [
                    f"""        {{
            __m256 g = _mm256_loadu_ps(gate + i + {k * 8});
            __m256 mask = _mm256_cmp_ps(g, zero, _CMP_GT_OQ);
            if (_mm256_testz_ps(mask, mask)) {{
                _mm256_storeu_ps(out + i + {k * 8}, zero);
            }} else {{
                __m256 u = _mm256_loadu_ps(up + i + {k * 8});
                __m256 r = _mm256_max_ps(g, zero);
                __m256 sq = _mm256_mul_ps(r, r);
                _mm256_storeu_ps(out + i + {k * 8}, _mm256_mul_ps(sq, u));
            }}
        }}"""
                    for k in range(unroll)
                ]
            )
            return f"""
{header_meta}
#include <stdint.h>
#include <immintrin.h>
#ifdef _WIN32
#define KS_API __declspec(dllexport)
#else
#define KS_API
#endif

KS_API void {op_name}(const float* gate, const float* up, float* out, uint32_t N) {{
    const __m256 zero = _mm256_setzero_ps();
    uint32_t vec_lim = (N / {vec_step}U) * {vec_step}U;
    {omp_pragma}
    for (int32_t i = 0; i < (int32_t)vec_lim; i += {vec_step}) {{
        {pf_stmt}
{gate_blocks}
    }}
    for (uint32_t i = vec_lim; i < N; ++i) {{
        float g = gate[i];
        out[i] = (g > 0.0f) ? ((g * g) * up[i]) : 0.0f;
    }}
}}
"""
        if op_name == "fused_q4_gemv":
            pf_stmt = (
                "_mm_prefetch((const char*)(gb + 64), _MM_HINT_T0);\n"
                "            _mm_prefetch((const char*)(xg + 128), _MM_HINT_T0);"
                if prefetch else ""
            )
            acc_decl = "\n".join([f"            float acc{c} = 0.0f;" for c in range(chains)])
            acc_sum = " + ".join([f"acc{c}" for c in range(chains)])
            inner_step = max(unroll, chains)
            unroll_lines = []
            for u in range(inner_step):
                c_idx = u % chains
                unroll_lines.append(
                    f"                {{ uint8_t b = gb[j + {u}U]; "
                    f"float w0 = (float)((int)(b & 0x0FU) - 8); "
                    f"float w1 = (float)((int)((b >> 4) & 0x0FU) - 8); "
                    f"acc{c_idx} += w0 * xg[2U * (j + {u}U)] + w1 * xg[2U * (j + {u}U) + 1U]; }}"
                )
            unroll_body = "\n".join(unroll_lines)
            return f"""
{header_meta}
#include <stdint.h>
#include <immintrin.h>
#ifdef _WIN32
#define KS_API __declspec(dllexport)
#else
#define KS_API
#endif

KS_API void {op_name}(
    const uint8_t* q4,
    const float*   scales,
    const float*   x,
    float*         out,
    uint32_t       M,
    uint32_t       K,
    uint32_t       group
) {{
    uint32_t num_groups = K / group;
    uint32_t half_group = group / 2U;
    uint32_t j_lim = (half_group / {inner_step}U) * {inner_step}U;
    {omp_pragma}
    for (int32_t m = 0; m < (int32_t)M; ++m) {{
        const uint8_t* w_bytes = q4 + ((size_t)m * (size_t)K) / 2U;
        const float* sc_row = scales + (size_t)m * (size_t)num_groups;
        float row_acc = 0.0f;
        for (uint32_t g = 0; g < num_groups; ++g) {{
            const uint8_t* gb = w_bytes + (size_t)g * (size_t)half_group;
            const float* xg = x + (size_t)g * (size_t)group;
            {pf_stmt}
{acc_decl}
            for (uint32_t j = 0; j < j_lim; j += {inner_step}U) {{
{unroll_body}
            }}
            for (uint32_t j = j_lim; j < half_group; ++j) {{
                uint8_t b = gb[j];
                float w0 = (float)((int)(b & 0x0FU) - 8);
                float w1 = (float)((int)((b >> 4) & 0x0FU) - 8);
                acc0 += w0 * xg[2U * j] + w1 * xg[2U * j + 1U];
            }}
            row_acc += ({acc_sum}) * sc_row[g];
        }}
        out[m] = row_acc;
    }}
}}
"""
        raise ValueError(f"Unknown KernelSynth op '{op_name}'")

    @staticmethod
    def compute_hash(source_code: str, arch_tag: str) -> str:
        return hashlib.sha256(f"{arch_tag}|{source_code}".encode("utf-8")).hexdigest()[:16]

    def compile_source(
        self,
        c_source: str,
        out_lib_path: Path,
        *,
        use_openmp: bool = True,
        timeout_sec: int = 120,
    ) -> Path:
        embedded_bin = REPO_ROOT / "backend" / "hardware" / ".compiler" / "w64devkit" / "bin"
        env = dict(os.environ)
        if embedded_bin.exists() and str(embedded_bin) not in env.get("PATH", ""):
            env["PATH"] = str(embedded_bin) + os.pathsep + env.get("PATH", "")

        out_lib_path.parent.mkdir(parents=True, exist_ok=True)
        src_path = out_lib_path.with_suffix(".c")
        src_path.write_text(c_source, encoding="utf-8")

        gcc_exe = shutil.which("gcc", path=env.get("PATH")) or shutil.which("clang", path=env.get("PATH"))
        if not gcc_exe:
            raise SynthesisCompileError("No C compiler (gcc/clang) found")

        cmd = [gcc_exe, "-O3", "-mavx2", "-mfma", "-ffp-contract=off", "-shared", "-fPIC"]
        if use_openmp:
            cmd.append("-fopenmp")
        cmd.extend([str(src_path), "-o", str(out_lib_path), "-lm"])

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout_sec)
        except subprocess.TimeoutExpired as exc:
            raise SynthesisTimeoutError(f"Compilation timed out after {timeout_sec}s") from exc

        if proc.returncode != 0 or not out_lib_path.exists():
            raise SynthesisCompileError(f"Compile failed ({proc.returncode}): {proc.stderr[:400]}")
        return out_lib_path
