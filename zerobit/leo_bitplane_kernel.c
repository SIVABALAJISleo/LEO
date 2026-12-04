/*
 * leo_bitplane_kernel.c
 *
 * LEO-BitPlane: Certified Two-Stage Exact Pruning Kernel for Unmodified FP16 Weights
 * Target: x86-64 AVX2 + FMA + F16C + OpenMP
 *
 * Exports:
 *   1. leo_bitplane_is_avx2_f16c()
 *   2. leo_bitplane_coarse_i8_gemv(...)   -> Pass 1 via AVX2 _mm256_maddubs_epi16 (VPMADDUBSW)
 *   3. leo_bitplane_gather_exact_fp16(...) -> Pass 2 via hardware F16C _mm256_cvtph_ps + FMA
 *   4. leo_bitplane_full_fp16_gemv(...)    -> Dense AVX2 + F16C + FMA baseline (no strawman)
 *
 * Safety invariant for VPMADDUBSW zero int16 saturation:
 *   |w_i8| <= 127 and |x_i8| <= 127 => |w * x| pairwise sum <= 2*127*127 = 32,258 < 32,767.
 */

#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>

#ifdef __AVX2__
#include <immintrin.h>
#endif

#ifdef _WIN32
#define BP_API __declspec(dllexport)
#else
#define BP_API
#endif

BP_API int leo_bitplane_is_avx2_f16c(void) {
#if defined(__AVX2__) && defined(__F16C__) && defined(__FMA__)
    return 1;
#else
    return 0;
#endif
}

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
static inline float hsum256_ps(__m256 v) {
    __m128 lo = _mm256_castps256_ps128(v);
    __m128 hi = _mm256_extractf128_ps(v, 1);
    __m128 s = _mm_add_ps(lo, hi);
    s = _mm_hadd_ps(s, s);
    s = _mm_hadd_ps(s, s);
    return _mm_cvtss_f32(s);
}

static inline int32_t hsum256_epi32(__m256i v) {
    __m128i lo = _mm256_castsi256_si128(v);
    __m128i hi = _mm256_extracti128_si256(v, 1);
    __m128i s = _mm_add_epi32(lo, hi);
    s = _mm_hadd_epi32(s, s);
    s = _mm_hadd_epi32(s, s);
    return _mm_cvtsi128_si32(s);
}
#endif

/*
 * Pass 1: Signed int8 x int8 -> float32 coarse estimate via AVX2 VPMADDUBSW.
 * w_i8 and x_i8 MUST be clamped to [-127, 127] by caller so pairwise int16 never overflows.
 */
BP_API int leo_bitplane_coarse_i8_gemv(
    const int8_t  *w_i8,       /* [M, K] */
    const float   *row_scales, /* [M] */
    const int8_t  *x_i8,       /* [K] */
    float          x_scale,
    float         *out_hat,    /* [M] */
    int32_t        M,
    int32_t        K
) {
    if (!w_i8 || !row_scales || !x_i8 || !out_hat || M <= 0 || K <= 0) {
        return -1;
    }

#if defined(__AVX2__)
    const __m256i ones16 = _mm256_set1_epi16(1);
    #ifdef _OPENMP
    #pragma omp parallel for schedule(dynamic, 256)
    #endif
    for (int32_t i = 0; i < M; ++i) {
        const int8_t *w_row = w_i8 + (size_t)i * (size_t)K;
        __m256i acc0 = _mm256_setzero_si256();
        __m256i acc1 = _mm256_setzero_si256();
        int32_t k = 0;
        for (; k + 64 <= K; k += 64) {
            __m256i wv0 = _mm256_loadu_si256((const __m256i *)(w_row + k));
            __m256i xv0 = _mm256_loadu_si256((const __m256i *)(x_i8 + k));
            __m256i wv1 = _mm256_loadu_si256((const __m256i *)(w_row + k + 32));
            __m256i xv1 = _mm256_loadu_si256((const __m256i *)(x_i8 + k + 32));
            /* Unsigned |w_i8| in [0..127], x signed accordingly -> max pair 32258 < 32767 */
            __m256i aw0 = _mm256_abs_epi8(wv0);
            __m256i sx0 = _mm256_sign_epi8(xv0, wv0);
            __m256i aw1 = _mm256_abs_epi8(wv1);
            __m256i sx1 = _mm256_sign_epi8(xv1, wv1);
            __m256i p0 = _mm256_maddubs_epi16(aw0, sx0);
            __m256i p1 = _mm256_maddubs_epi16(aw1, sx1);
            acc0 = _mm256_add_epi32(acc0, _mm256_madd_epi16(p0, ones16));
            acc1 = _mm256_add_epi32(acc1, _mm256_madd_epi16(p1, ones16));
        }
        for (; k + 32 <= K; k += 32) {
            __m256i wv = _mm256_loadu_si256((const __m256i *)(w_row + k));
            __m256i xv = _mm256_loadu_si256((const __m256i *)(x_i8 + k));
            __m256i aw = _mm256_abs_epi8(wv);
            __m256i sx = _mm256_sign_epi8(xv, wv);
            __m256i p16 = _mm256_maddubs_epi16(aw, sx);
            acc0 = _mm256_add_epi32(acc0, _mm256_madd_epi16(p16, ones16));
        }
        __m256i acc32 = _mm256_add_epi32(acc0, acc1);
        int32_t sum = 0;
    #if defined(__FMA__) && defined(__F16C__)
        sum = hsum256_epi32(acc32);
    #else
        int32_t tmp[8];
        _mm256_storeu_si256((__m256i *)tmp, acc32);
        for (int t = 0; t < 8; ++t) sum += tmp[t];
    #endif
        for (; k < K; ++k) {
            sum += (int32_t)w_row[k] * (int32_t)x_i8[k];
        }
        out_hat[i] = (float)((double)sum * (double)row_scales[i] * (double)x_scale);
    }
#else
    for (int32_t i = 0; i < M; ++i) {
        const int8_t *w_row = w_i8 + (size_t)i * (size_t)K;
        int32_t sum = 0;
        for (int32_t k = 0; k < K; ++k) {
            sum += (int32_t)w_row[k] * (int32_t)x_i8[k];
        }
        out_hat[i] = (float)((double)sum * (double)row_scales[i] * (double)x_scale);
    }
#endif
    return 0;
}

/*
 * Pass 2: Exact IEEE-754 FP16 inner product for surviving rows ONLY via AVX2 + F16C + FMA.
 */
BP_API int leo_bitplane_gather_exact_fp16(
    const uint16_t *w_f16,         /* [M, K] unmodified IEEE-754 half */
    const float    *x_f32,         /* [K] */
    const int32_t  *surv_indices,  /* [n_surv] */
    int32_t         n_surv,
    int32_t         K,
    float          *out_exact      /* [M] written only at surv_indices */
) {
    if (!w_f16 || !x_f32 || !out_exact || K <= 0 || n_surv < 0) {
        return -1;
    }
    if (n_surv == 0) {
        return 0;
    }
    if (!surv_indices) {
        return -2;
    }

#if defined(__AVX2__) && defined(__F16C__) && defined(__FMA__)
    #ifdef _OPENMP
    #pragma omp parallel for schedule(dynamic, 16) if(n_surv >= 128)
    #endif
    for (int32_t s = 0; s < n_surv; ++s) {
        int32_t row = surv_indices[s];
        const uint16_t *w_row = w_f16 + (size_t)row * (size_t)K;
        __m256 acc0 = _mm256_setzero_ps();
        __m256 acc1 = _mm256_setzero_ps();
        int32_t k = 0;
        for (; k + 16 <= K; k += 16) {
            __m128i h0 = _mm_loadu_si128((const __m128i *)(w_row + k));
            __m128i h1 = _mm_loadu_si128((const __m128i *)(w_row + k + 8));
            __m256 f0 = _mm256_cvtph_ps(h0);
            __m256 f1 = _mm256_cvtph_ps(h1);
            __m256 x0 = _mm256_loadu_ps(x_f32 + k);
            __m256 x1 = _mm256_loadu_ps(x_f32 + k + 8);
            acc0 = _mm256_fmadd_ps(f0, x0, acc0);
            acc1 = _mm256_fmadd_ps(f1, x1, acc1);
        }
        for (; k + 8 <= K; k += 8) {
            __m128i h0 = _mm_loadu_si128((const __m128i *)(w_row + k));
            __m256 f0 = _mm256_cvtph_ps(h0);
            __m256 x0 = _mm256_loadu_ps(x_f32 + k);
            acc0 = _mm256_fmadd_ps(f0, x0, acc0);
        }
        float sum = hsum256_ps(_mm256_add_ps(acc0, acc1));
        for (; k < K; ++k) {
            uint16_t h = w_row[k];
            __m128i hv = _mm_cvtsi32_si128((int32_t)h);
            float fw = _mm_cvtss_f32(_mm256_castps256_ps128(_mm256_cvtph_ps(hv)));
            sum += fw * x_f32[k];
        }
        out_exact[row] = sum;
    }
#else
    (void)w_f16; (void)x_f32; (void)surv_indices; (void)n_surv; (void)out_exact;
    return -3;
#endif
    return 0;
}

/*
 * Strong Native AVX2 + F16C + FMA Dense FP16 Baseline (all M rows)
 */
BP_API int leo_bitplane_full_fp16_gemv(
    const uint16_t *w_f16,
    const float    *x_f32,
    float          *out_exact,
    int32_t         M,
    int32_t         K
) {
    if (!w_f16 || !x_f32 || !out_exact || M <= 0 || K <= 0) {
        return -1;
    }

#if defined(__AVX2__) && defined(__F16C__) && defined(__FMA__)
    #ifdef _OPENMP
    #pragma omp parallel for schedule(dynamic, 256)
    #endif
    for (int32_t row = 0; row < M; ++row) {
        const uint16_t *w_row = w_f16 + (size_t)row * (size_t)K;
        __m256 acc0 = _mm256_setzero_ps();
        __m256 acc1 = _mm256_setzero_ps();
        int32_t k = 0;
        for (; k + 16 <= K; k += 16) {
            __m128i h0 = _mm_loadu_si128((const __m128i *)(w_row + k));
            __m128i h1 = _mm_loadu_si128((const __m128i *)(w_row + k + 8));
            __m256 f0 = _mm256_cvtph_ps(h0);
            __m256 f1 = _mm256_cvtph_ps(h1);
            __m256 x0 = _mm256_loadu_ps(x_f32 + k);
            __m256 x1 = _mm256_loadu_ps(x_f32 + k + 8);
            acc0 = _mm256_fmadd_ps(f0, x0, acc0);
            acc1 = _mm256_fmadd_ps(f1, x1, acc1);
        }
        for (; k + 8 <= K; k += 8) {
            __m128i h0 = _mm_loadu_si128((const __m128i *)(w_row + k));
            __m256 f0 = _mm256_cvtph_ps(h0);
            __m256 x0 = _mm256_loadu_ps(x_f32 + k);
            acc0 = _mm256_fmadd_ps(f0, x0, acc0);
        }
        float sum = hsum256_ps(_mm256_add_ps(acc0, acc1));
        for (; k < K; ++k) {
            uint16_t h = w_row[k];
            __m128i hv = _mm_cvtsi32_si128((int32_t)h);
            float fw = _mm_cvtss_f32(_mm256_castps256_ps128(_mm256_cvtph_ps(hv)));
            sum += fw * x_f32[k];
        }
        out_exact[row] = sum;
    }
#else
    return -3;
#endif
    return 0;
}
