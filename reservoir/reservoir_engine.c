/*
 * reservoir/reservoir_engine.c
 *
 * Pillar G: Unified Two-Pathway Reservoir Native Engine
 * Target Hardware: x86-64 AVX2 + FMA + F16C + OpenMP (Intel Core i5-12450H/13420H)
 * Strictly NO AVX-512 instructions (Alder/Raptor Lake client fused off AVX-512).
 *
 * Exports:
 *   1. leo_reservoir_abi_info()              -> ISA feature bitmask
 *   2. leo_reservoir_query_hybrid_masks(...) -> Windows P-core vs E-core bitmasks
 *   3. leo_reservoir_pin_thread(mask)        -> Pin calling thread to P-core or E-core mask
 *   4. leo_reservoir_delta_membrane_step(..) -> AVX2 VPSHUFB sparse delta + persistent membrane
 *   5. leo_reservoir_precision_norms_and_prune(..) -> AVX2+FMA norms & two-term CS/Holder gate
 *   6. leo_reservoir_bus_bandwidth_probe(..) -> Live AVX2 streaming bandwidth probe (L3 vs DDR)
 */

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#define RES_API __declspec(dllexport)
#else
#include <unistd.h>
#define RES_API
#endif

#include <immintrin.h>
#include <math.h>
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>

#define RES_TILE_M 512

typedef struct {
    int32_t group_idx;
    uint8_t lo_active;
    uint8_t hi_active;
    int8_t  lut_lo[16];
    int8_t  lut_hi[16];
} ResActiveChunk;

RES_API int leo_reservoir_abi_info(void) {
    int flags = 0;
#ifdef __AVX2__
    flags |= 1;
#endif
#ifdef __FMA__
    flags |= 2;
#endif
#ifdef __F16C__
    flags |= 4;
#endif
#ifdef _OPENMP
    flags |= 8;
#endif
    return flags;
}

RES_API int leo_reservoir_query_hybrid_masks(
    uint64_t *p_mask,
    uint64_t *e_mask,
    int32_t  *p_threads,
    int32_t  *e_threads
) {
    if (!p_mask || !e_mask || !p_threads || !e_threads) {
        return -1;
    }
#ifdef _WIN32
    DWORD len = 0;
    GetLogicalProcessorInformationEx(RelationProcessorCore, NULL, &len);
    if (len == 0) {
        return -2;
    }
    uint8_t *buf = (uint8_t *)malloc((size_t)len);
    if (!buf) {
        return -3;
    }
    if (!GetLogicalProcessorInformationEx(
            RelationProcessorCore,
            (PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX)buf,
            &len)) {
        free(buf);
        return -4;
    }

    uint8_t max_eff = 0;
    DWORD off = 0;
    while (off < len) {
        PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX info =
            (PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX)(buf + off);
        if (info->Relationship == RelationProcessorCore) {
            const uint8_t *raw = (const uint8_t *)&info->Processor;
            uint8_t eff_class = raw[1];
            if (eff_class > max_eff) {
                max_eff = eff_class;
            }
        }
        off += info->Size;
    }

    uint64_t pm = 0ULL;
    uint64_t em = 0ULL;
    int32_t pc = 0;
    int32_t ec = 0;
    off = 0;
    while (off < len) {
        PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX info =
            (PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX)(buf + off);
        if (info->Relationship == RelationProcessorCore && info->Processor.GroupCount > 0) {
            uint64_t mask = (uint64_t)info->Processor.GroupMask[0].Mask;
            int pop = __builtin_popcountll(mask);
            const uint8_t *raw = (const uint8_t *)&info->Processor;
            uint8_t eff_class = raw[1];
            if (max_eff > 0) {
                if (eff_class == max_eff) {
                    pm |= mask;
                    pc += pop;
                } else {
                    em |= mask;
                    ec += pop;
                }
            } else {
                if (pop > 1) {
                    pm |= mask;
                    pc += pop;
                } else {
                    em |= mask;
                    ec += pop;
                }
            }
        }
        off += info->Size;
    }
    free(buf);
    if (pm == 0ULL && em != 0ULL) {
        pm = em;
        pc = ec;
    }
    if (em == 0ULL) {
        em = pm;
    }
    *p_mask = pm;
    *e_mask = em;
    *p_threads = pc;
    *e_threads = ec;
    return 0;
#else
    long ncpu = sysconf(_SC_NPROCESSORS_ONLN);
    int32_t n = (ncpu > 0) ? (int32_t)ncpu : 1;
    uint64_t all_m = (n >= 64) ? ~0ULL : ((1ULL << n) - 1ULL);
    int32_t half = (n > 2) ? (n / 2) : n;
    uint64_t pm = (half >= 64) ? ~0ULL : ((1ULL << half) - 1ULL);
    uint64_t em = (all_m ^ pm) ? (all_m ^ pm) : pm;
    *p_mask = pm;
    *e_mask = em;
    *p_threads = half;
    *e_threads = (n > half) ? (n - half) : 0;
    return 0;
#endif
}

RES_API int leo_reservoir_pin_thread(uint64_t core_mask) {
    if (core_mask == 0ULL) {
        return -1;
    }
#ifdef _WIN32
    DWORD_PTR prev = SetThreadAffinityMask(GetCurrentThread(), (DWORD_PTR)core_mask);
    return (prev != 0) ? 0 : -2;
#else
    return 0;
#endif
}

static inline int16_t res_take_safe_63(int32_t *rem) {
    int32_t v = *rem;
    int16_t c;
    if (v > 63) {
        c = 63;
    } else if (v < -63) {
        c = -63;
    } else {
        c = (int16_t)v;
    }
    *rem = v - (int32_t)c;
    return c;
}

static inline void res_fill_pair_lut(int16_t a0, int16_t a1, int8_t lut[16]) {
    memset(lut, 0, 16);
    int idx = 0;
    for (int t1 = -1; t1 <= 1; ++t1) {
        for (int t0 = -1; t0 <= 1; ++t0) {
            lut[idx++] = (int8_t)(t0 * a0 + t1 * a1);
        }
    }
}

static inline void res_flush_acc16_avx2(int16_t *acc16, int32_t *out_tile) {
    const __m256i zero = _mm256_setzero_si256();
    for (int tm = 0; tm < RES_TILE_M; tm += 16) {
        __m256i a = _mm256_loadu_si256((const __m256i *)(acc16 + tm));
        __m256i o0 = _mm256_loadu_si256((const __m256i *)(out_tile + tm));
        __m256i o1 = _mm256_loadu_si256((const __m256i *)(out_tile + tm + 8));
        o0 = _mm256_add_epi32(o0, _mm256_cvtepi16_epi32(_mm256_castsi256_si128(a)));
        o1 = _mm256_add_epi32(o1, _mm256_cvtepi16_epi32(_mm256_extracti128_si256(a, 1)));
        _mm256_storeu_si256((__m256i *)(out_tile + tm), o0);
        _mm256_storeu_si256((__m256i *)(out_tile + tm + 8), o1);
        _mm256_storeu_si256((__m256i *)(acc16 + tm), zero);
    }
}

static void res_emit_group_chunks(
    int32_t g,
    const int16_t *x_curr,
    int16_t *x_reservoir,
    ResActiveChunk **chunks_ptr,
    int *n_chunks,
    int *cap,
    int32_t *active_groups,
    int32_t *delta_nnz
) {
    int32_t base = 4 * g;
    int32_t r0 = (int32_t)x_curr[base + 0] - (int32_t)x_reservoir[base + 0];
    int32_t r1 = (int32_t)x_curr[base + 1] - (int32_t)x_reservoir[base + 1];
    int32_t r2 = (int32_t)x_curr[base + 2] - (int32_t)x_reservoir[base + 2];
    int32_t r3 = (int32_t)x_curr[base + 3] - (int32_t)x_reservoir[base + 3];
    if ((r0 | r1 | r2 | r3) == 0) {
        return;
    }

    *delta_nnz += (r0 != 0) + (r1 != 0) + (r2 != 0) + (r3 != 0);
    (*active_groups)++;
    x_reservoir[base + 0] = x_curr[base + 0];
    x_reservoir[base + 1] = x_curr[base + 1];
    x_reservoir[base + 2] = x_curr[base + 2];
    x_reservoir[base + 3] = x_curr[base + 3];

    while ((r0 | r1 | r2 | r3) != 0) {
        if (*n_chunks >= *cap) {
            *cap *= 2;
            ResActiveChunk *grown = (ResActiveChunk *)realloc(
                *chunks_ptr, (size_t)(*cap) * sizeof(ResActiveChunk)
            );
            if (!grown) {
                *n_chunks = -1;
                return;
            }
            *chunks_ptr = grown;
        }
        int16_t c0 = res_take_safe_63(&r0);
        int16_t c1 = res_take_safe_63(&r1);
        int16_t c2 = res_take_safe_63(&r2);
        int16_t c3 = res_take_safe_63(&r3);
        ResActiveChunk *ck = &(*chunks_ptr)[(*n_chunks)++];
        ck->group_idx = g;
        ck->lo_active = (uint8_t)((c0 | c1) != 0);
        ck->hi_active = (uint8_t)((c2 | c3) != 0);
        if (ck->lo_active) res_fill_pair_lut(c0, c1, ck->lut_lo);
        if (ck->hi_active) res_fill_pair_lut(c2, c3, ck->lut_hi);
    }
}

/*
 * Freshness-vs-Compute Pathway:
 *   Reads x_curr - x_reservoir via AVX2 block zero-skipping, updates ONLY changed
 *   neuron state in mem_reservoir via zero-multiplier AVX2 VPSHUFB, and writes exact out_y.
 */
RES_API int leo_reservoir_delta_membrane_step(
    const uint8_t *packed_w,
    const int16_t *x_curr,
    int16_t       *x_reservoir,
    int32_t       *mem_reservoir,
    int32_t       *out_y,
    int32_t        M,
    int32_t        K,
    int32_t       *out_active_groups,
    int32_t       *out_delta_nnz
) {
    if (!packed_w || !x_curr || !x_reservoir || !mem_reservoir || !out_y ||
        M <= 0 || K <= 0 || (M % RES_TILE_M) != 0 || (K % 4) != 0) {
        return -1;
    }

    int32_t groups = K / 4;
    int cap = groups + 64;
    ResActiveChunk *chunks = (ResActiveChunk *)malloc((size_t)cap * sizeof(ResActiveChunk));
    if (!chunks) {
        return -2;
    }

    int n_chunks = 0;
    int32_t active_groups = 0;
    int32_t delta_nnz = 0;

    int32_t k = 0;
    for (; k + 16 <= K; k += 16) {
        __m256i vc = _mm256_loadu_si256((const __m256i *)(x_curr + k));
        __m256i vp = _mm256_loadu_si256((const __m256i *)(x_reservoir + k));
        __m256i vd = _mm256_sub_epi16(vc, vp);
        if (_mm256_testz_si256(vd, vd)) {
            continue;
        }
        int32_t g0 = k / 4;
        for (int s = 0; s < 4; ++s) {
            res_emit_group_chunks(
                g0 + s, x_curr, x_reservoir, &chunks, &n_chunks, &cap, &active_groups, &delta_nnz
            );
            if (n_chunks < 0) {
                free(chunks);
                return -3;
            }
        }
    }
    for (; k < K; k += 4) {
        res_emit_group_chunks(
            k / 4, x_curr, x_reservoir, &chunks, &n_chunks, &cap, &active_groups, &delta_nnz
        );
        if (n_chunks < 0) {
            free(chunks);
            return -3;
        }
    }

    if (n_chunks > 0) {
        int total_tiles = M / RES_TILE_M;
        #ifdef _OPENMP
        #pragma omp parallel for schedule(static) if((size_t)total_tiles * (size_t)n_chunks >= 2048U)
        #endif
        for (int tile = 0; tile < total_tiles; ++tile) {
            int16_t acc16[RES_TILE_M];
            memset(acc16, 0, sizeof(acc16));
            const __m256i mask_0f = _mm256_set1_epi8(0x0F);
            const uint8_t *tile_w = packed_w + (size_t)tile * (size_t)groups * RES_TILE_M;
            int32_t *mem_tile = mem_reservoir + (size_t)tile * RES_TILE_M;
            int flush_ctr = 0;

            for (int c = 0; c < n_chunks; ++c) {
                const ResActiveChunk *ck = &chunks[c];
                const uint8_t *w_slab = tile_w + (size_t)ck->group_idx * RES_TILE_M;

                if (ck->lo_active && ck->hi_active) {
                    __m256i lut_lo = _mm256_broadcastsi128_si256(_mm_loadu_si128((const __m128i *)ck->lut_lo));
                    __m256i lut_hi = _mm256_broadcastsi128_si256(_mm_loadu_si128((const __m128i *)ck->lut_hi));
                    for (int tm = 0; tm < RES_TILE_M; tm += 32) {
                        __m256i p = _mm256_loadu_si256((const __m256i *)(w_slab + tm));
                        __m256i s_lo = _mm256_shuffle_epi8(lut_lo, _mm256_and_si256(p, mask_0f));
                        __m256i s_hi = _mm256_shuffle_epi8(lut_hi, _mm256_and_si256(_mm256_srli_epi16(p, 4), mask_0f));

                        __m256i d_lo = _mm256_add_epi16(
                            _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_lo)),
                            _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_hi))
                        );
                        __m256i d_hi = _mm256_add_epi16(
                            _mm256_cvtepi8_epi16(_mm256_extracti128_si256(s_lo, 1)),
                            _mm256_cvtepi8_epi16(_mm256_extracti128_si256(s_hi, 1))
                        );

                        __m256i a_lo = _mm256_loadu_si256((const __m256i *)(acc16 + tm));
                        __m256i a_hi = _mm256_loadu_si256((const __m256i *)(acc16 + tm + 16));
                        _mm256_storeu_si256((__m256i *)(acc16 + tm),      _mm256_add_epi16(a_lo, d_lo));
                        _mm256_storeu_si256((__m256i *)(acc16 + tm + 16), _mm256_add_epi16(a_hi, d_hi));
                    }
                } else {
                    __m256i lut = _mm256_broadcastsi128_si256(
                        _mm_loadu_si128((const __m128i *)(ck->lo_active ? ck->lut_lo : ck->lut_hi))
                    );
                    int do_hi = ck->hi_active ? 1 : 0;
                    for (int tm = 0; tm < RES_TILE_M; tm += 32) {
                        __m256i p = _mm256_loadu_si256((const __m256i *)(w_slab + tm));
                        __m256i nib = do_hi
                            ? _mm256_and_si256(_mm256_srli_epi16(p, 4), mask_0f)
                            : _mm256_and_si256(p, mask_0f);
                        __m256i prod = _mm256_shuffle_epi8(lut, nib);
                        __m256i a_lo = _mm256_loadu_si256((const __m256i *)(acc16 + tm));
                        __m256i a_hi = _mm256_loadu_si256((const __m256i *)(acc16 + tm + 16));
                        a_lo = _mm256_add_epi16(a_lo, _mm256_cvtepi8_epi16(_mm256_castsi256_si128(prod)));
                        a_hi = _mm256_add_epi16(a_hi, _mm256_cvtepi8_epi16(_mm256_extracti128_si256(prod, 1)));
                        _mm256_storeu_si256((__m256i *)(acc16 + tm), a_lo);
                        _mm256_storeu_si256((__m256i *)(acc16 + tm + 16), a_hi);
                    }
                }

                if (++flush_ctr == 128) {
                    res_flush_acc16_avx2(acc16, mem_tile);
                    flush_ctr = 0;
                }
            }
            if (flush_ctr > 0) {
                res_flush_acc16_avx2(acc16, mem_tile);
            }
        }
    }

    if (out_y != mem_reservoir) {
        memcpy(out_y, mem_reservoir, (size_t)M * sizeof(int32_t));
    }
    if (out_active_groups) *out_active_groups = active_groups;
    if (out_delta_nnz) *out_delta_nnz = delta_nnz;
    free(chunks);
    return n_chunks;
}

static inline float res_hsum256_ps(__m256 v) {
    __m128 lo = _mm256_castps256_ps128(v);
    __m128 hi = _mm256_extractf128_ps(v, 1);
    __m128 s = _mm_add_ps(lo, hi);
    s = _mm_hadd_ps(s, s);
    s = _mm_hadd_ps(s, s);
    return _mm_cvtss_f32(s);
}

/*
 * Precision-vs-Bandwidth Pathway:
 *   Fused AVX2+FMA input norm pass computing ||x||_2, ||x||_1, ||x - s_x q_x||_2
 *   and evaluating two-term Cauchy-Schwarz / Holder pruning bounds B_i across M rows.
 */
RES_API int leo_reservoir_precision_norms_and_prune(
    const float   *x_fp32,
    float          x_scale,
    const int8_t  *x_i8,
    const float   *y_hat,
    const float   *rho_row,
    const float   *mu_row,
    const float   *w0_norm_row,
    float          gamma_k,
    float          tau,
    int32_t        contract_mode,
    int32_t        top_k,
    float         *out_bounds,
    uint8_t       *survivors,
    int32_t       *out_surv_idx,
    int32_t        M,
    int32_t        K,
    int32_t       *out_survivor_count
) {
    if (!x_fp32 || !x_i8 || !y_hat || !rho_row || !mu_row || !w0_norm_row ||
        (!survivors && !out_surv_idx) || M <= 0 || K <= 0) {
        return -1;
    }

    __m256 vx_l2 = _mm256_setzero_ps();
    __m256 vx_l1 = _mm256_setzero_ps();
    __m256 vex_l2 = _mm256_setzero_ps();
    const __m256 vsx = _mm256_set1_ps(x_scale);
    const __m256 abs_mask = _mm256_castsi256_ps(_mm256_set1_epi32(0x7FFFFFFF));

    int32_t k = 0;
    for (; k + 8 <= K; k += 8) {
        __m256 x = _mm256_loadu_ps(x_fp32 + k);
        __m128i qi8 = _mm_loadl_epi64((const __m128i *)(x_i8 + k));
        __m256 qf = _mm256_cvtepi32_ps(_mm256_cvtepi8_epi32(qi8));
        __m256 q_sx = _mm256_mul_ps(qf, vsx);
        __m256 ex = _mm256_sub_ps(x, q_sx);

        vx_l2 = _mm256_fmadd_ps(x, x, vx_l2);
        vx_l1 = _mm256_add_ps(vx_l1, _mm256_and_ps(x, abs_mask));
        vex_l2 = _mm256_fmadd_ps(ex, ex, vex_l2);
    }

    float sum_x2 = res_hsum256_ps(vx_l2);
    float sum_x1 = res_hsum256_ps(vx_l1);
    float sum_ex2 = res_hsum256_ps(vex_l2);
    for (; k < K; ++k) {
        float x = x_fp32[k];
        float ex = x - x_scale * (float)x_i8[k];
        sum_x2 += x * x;
        sum_x1 += fabsf(x);
        sum_ex2 += ex * ex;
    }

    float x_l2 = sqrtf(sum_x2);
    float x_l1 = sum_x1;
    float ex_l2 = sqrtf(sum_ex2);
    float higham_k = 2.0f * (float)K * 1.1920929e-7f;

    /* For Top-K contract (contract_mode == 0 && top_k in 1..64), track k-th largest lower bound inline. */
    int use_topk = (contract_mode == 0 && top_k > 0 && top_k <= 64);
    float top_lowers[64];
    int32_t top_filled = 0;
    int32_t min_pos = 0;
    float min_val = 0.0f;

    float *tmp_upper = NULL;
    float stack_upper[1];
    (void)stack_upper;
    if (use_topk && !out_bounds) {
        tmp_upper = (float *)malloc((size_t)M * sizeof(float));
        if (!tmp_upper) return -2;
    }
    float *ubuf = out_bounds ? out_bounds : tmp_upper;

    int32_t surv_cnt = 0;
    for (int32_t i = 0; i < M; ++i) {
        float b1_l2 = rho_row[i] * x_l2;
        float b1_l1 = mu_row[i] * x_l1;
        float b1 = (b1_l2 < b1_l1) ? b1_l2 : b1_l1;
        float slack = higham_k * (w0_norm_row[i] + rho_row[i]) * x_l2 + 2e-5f * fabsf(y_hat[i]) + 1e-5f + gamma_k;
        float bound = b1 + w0_norm_row[i] * ex_l2 + slack;
        float yh = y_hat[i];
        float upper = yh + bound;

        if (use_topk) {
            ubuf[i] = upper;
            float lower = yh - bound;
            if (top_filled < top_k) {
                top_lowers[top_filled] = lower;
                if (top_filled == 0 || lower < min_val) {
                    min_val = lower;
                    min_pos = top_filled;
                }
                top_filled++;
            } else if (lower > min_val) {
                top_lowers[min_pos] = lower;
                min_pos = 0;
                min_val = top_lowers[0];
                for (int32_t j = 1; j < top_k; ++j) {
                    if (top_lowers[j] < min_val) {
                        min_val = top_lowers[j];
                        min_pos = j;
                    }
                }
            }
        } else {
            if (out_bounds) {
                out_bounds[i] = bound;
            }
            uint8_t keep = (contract_mode == 1) ? (uint8_t)(upper > 0.0f) : (uint8_t)(upper >= tau);
            if (survivors) survivors[i] = keep;
            if (keep) {
                if (out_surv_idx) out_surv_idx[surv_cnt] = i;
                surv_cnt++;
            }
        }
    }

    if (use_topk) {
        float eff_tau = (top_filled == top_k) ? min_val : -1e38f;
        for (int32_t i = 0; i < M; ++i) {
            uint8_t keep = (uint8_t)(ubuf[i] >= eff_tau);
            if (survivors) survivors[i] = keep;
            if (keep) {
                if (out_surv_idx) out_surv_idx[surv_cnt] = i;
                surv_cnt++;
            }
        }
        if (tmp_upper) free(tmp_upper);
    }

    if (out_survivor_count) {
        *out_survivor_count = surv_cnt;
    }
    return 0;
}

/*
 * Live AVX2 read-stream probe for L3 vs DRAM bandwidth headroom estimation.
 */
RES_API float leo_reservoir_stream_probe_f32(const float *buf, uint64_t n_elems, int32_t reps) {
    if (!buf || n_elems < 32 || reps <= 0) {
        return 0.0f;
    }
    __m256 acc0 = _mm256_setzero_ps();
    __m256 acc1 = _mm256_setzero_ps();
    __m256 acc2 = _mm256_setzero_ps();
    __m256 acc3 = _mm256_setzero_ps();
    uint64_t lim = (n_elems / 32ULL) * 32ULL;
    for (int32_t r = 0; r < reps; ++r) {
        for (uint64_t i = 0; i < lim; i += 32ULL) {
            acc0 = _mm256_add_ps(acc0, _mm256_loadu_ps(buf + i));
            acc1 = _mm256_add_ps(acc1, _mm256_loadu_ps(buf + i + 8));
            acc2 = _mm256_add_ps(acc2, _mm256_loadu_ps(buf + i + 16));
            acc3 = _mm256_add_ps(acc3, _mm256_loadu_ps(buf + i + 24));
        }
    }
    __m256 sum01 = _mm256_add_ps(acc0, acc1);
    __m256 sum23 = _mm256_add_ps(acc2, acc3);
    return res_hsum256_ps(_mm256_add_ps(sum01, sum23));
}
