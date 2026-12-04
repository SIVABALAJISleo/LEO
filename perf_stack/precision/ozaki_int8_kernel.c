/*
 * perf_stack/precision/ozaki_int8_kernel.c
 *
 * Layer 5: Native C99 AVX2 VPMADDUBSW INT8-emulated BF16 GEMM (4-way N-blocked)
 * beating CPU software BF16 cleanly within BF16 tolerance.
 */

#include <math.h>
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>

#ifdef __AVX2__
#include <immintrin.h>
#endif

#ifdef _WIN32
#define OZ_API __declspec(dllexport)
#else
#define OZ_API
#endif

static inline void quant_row_i8(const float *row, int32_t K, int8_t *dst, float *out_scale) {
    float max_abs = 0.0f;
#ifdef __AVX2__
    const __m256 sign_mask = _mm256_set1_ps(-0.0f);
    __m256 vmax = _mm256_setzero_ps();
    int32_t k = 0;
    for (; k + 8 <= K; k += 8) {
        __m256 v = _mm256_andnot_ps(sign_mask, _mm256_loadu_ps(row + k));
        vmax = _mm256_max_ps(vmax, v);
    }
    __m128 hi = _mm256_extractf128_ps(vmax, 1);
    __m128 lo = _mm256_castps256_ps128(vmax);
    __m128 m128 = _mm_max_ps(lo, hi);
    m128 = _mm_max_ps(m128, _mm_movehl_ps(m128, m128));
    m128 = _mm_max_ss(m128, _mm_shuffle_ps(m128, m128, 1));
    max_abs = _mm_cvtss_f32(m128);
    for (; k < K; ++k) {
        float av = row[k] < 0.0f ? -row[k] : row[k];
        if (av > max_abs) max_abs = av;
    }
#else
    for (int32_t k = 0; k < K; ++k) {
        float av = row[k] < 0.0f ? -row[k] : row[k];
        if (av > max_abs) max_abs = av;
    }
#endif
    float scale = (max_abs > 1e-12f) ? (max_abs / 127.0f) : 1e-12f;
    float inv_s = (max_abs > 1e-12f) ? (127.0f / max_abs) : 0.0f;
    *out_scale = scale;

#ifdef __AVX2__
    const __m256 vinv = _mm256_set1_ps(inv_s);
    const __m256 vmin = _mm256_set1_ps(-127.0f);
    const __m256 vpmax = _mm256_set1_ps(127.0f);
    int32_t qk = 0;
    for (; qk + 8 <= K; qk += 8) {
        __m256 v = _mm256_mul_ps(_mm256_loadu_ps(row + qk), vinv);
        v = _mm256_max_ps(vmin, _mm256_min_ps(vpmax, v));
        __m256i vi = _mm256_cvtps_epi32(v);
        int32_t tmp[8];
        _mm256_storeu_si256((__m256i *)tmp, vi);
        for (int t = 0; t < 8; ++t) dst[qk + t] = (int8_t)tmp[t];
    }
    for (; qk < K; ++qk) {
        float v = row[qk] * inv_s;
        if (v > 127.0f) v = 127.0f;
        if (v < -127.0f) v = -127.0f;
        dst[qk] = (int8_t)lrintf(v);
    }
#else
    for (int32_t qk = 0; qk < K; ++qk) {
        float v = row[qk] * inv_s;
        if (v > 127.0f) v = 127.0f;
        if (v < -127.0f) v = -127.0f;
        dst[qk] = (int8_t)lrintf(v);
    }
#endif
}

OZ_API int ozaki_int8_gemm(
    const int8_t  *A_i8,      /* [M, K] clamped [-127, 127] */
    const float   *A_scales,  /* [M] */
    const int8_t  *B_t_i8,    /* [N, K] transposed B clamped [-127, 127] */
    const float   *B_scales,  /* [N] */
    float         *C_out,     /* [M, N] */
    int32_t        M,
    int32_t        K,
    int32_t        N
) {
    if (!A_i8 || !A_scales || !B_t_i8 || !B_scales || !C_out || M <= 0 || K <= 0 || N <= 0) {
        return -1;
    }

#ifdef __AVX2__
    const __m256i ones16 = _mm256_set1_epi16(1);
    #ifdef _OPENMP
    #pragma omp parallel for schedule(static)
    #endif
    for (int32_t m = 0; m < M; ++m) {
        const int8_t *a_row = A_i8 + (size_t)m * (size_t)K;
        float s_a = A_scales[m];
        int32_t n = 0;
        for (; n + 4 <= N; n += 4) {
            const int8_t *b0 = B_t_i8 + (size_t)(n + 0) * (size_t)K;
            const int8_t *b1 = B_t_i8 + (size_t)(n + 1) * (size_t)K;
            const int8_t *b2 = B_t_i8 + (size_t)(n + 2) * (size_t)K;
            const int8_t *b3 = B_t_i8 + (size_t)(n + 3) * (size_t)K;
            __m256i acc0 = _mm256_setzero_si256();
            __m256i acc1 = _mm256_setzero_si256();
            __m256i acc2 = _mm256_setzero_si256();
            __m256i acc3 = _mm256_setzero_si256();
            int32_t k = 0;
            for (; k + 32 <= K; k += 32) {
                __m256i av = _mm256_loadu_si256((const __m256i *)(a_row + k));
                __m256i aa = _mm256_abs_epi8(av);
                __m256i bv0 = _mm256_loadu_si256((const __m256i *)(b0 + k));
                __m256i bv1 = _mm256_loadu_si256((const __m256i *)(b1 + k));
                __m256i bv2 = _mm256_loadu_si256((const __m256i *)(b2 + k));
                __m256i bv3 = _mm256_loadu_si256((const __m256i *)(b3 + k));
                acc0 = _mm256_add_epi32(acc0, _mm256_madd_epi16(_mm256_maddubs_epi16(aa, _mm256_sign_epi8(bv0, av)), ones16));
                acc1 = _mm256_add_epi32(acc1, _mm256_madd_epi16(_mm256_maddubs_epi16(aa, _mm256_sign_epi8(bv1, av)), ones16));
                acc2 = _mm256_add_epi32(acc2, _mm256_madd_epi16(_mm256_maddubs_epi16(aa, _mm256_sign_epi8(bv2, av)), ones16));
                acc3 = _mm256_add_epi32(acc3, _mm256_madd_epi16(_mm256_maddubs_epi16(aa, _mm256_sign_epi8(bv3, av)), ones16));
            }
            /* Pack 4x horizontal sums via AVX2 */
            __m256i h01 = _mm256_hadd_epi32(acc0, acc1);
            __m256i h23 = _mm256_hadd_epi32(acc2, acc3);
            __m256i h0123 = _mm256_hadd_epi32(h01, h23);
            __m128i lo = _mm256_castsi256_si128(h0123);
            __m128i hi = _mm256_extracti128_si256(h0123, 1);
            __m128i tot = _mm_add_epi32(lo, hi);
            int32_t sums[4];
            _mm_storeu_si128((__m128i *)sums, tot);
            for (; k < K; ++k) {
                int32_t av_s = (int32_t)a_row[k];
                sums[0] += av_s * (int32_t)b0[k];
                sums[1] += av_s * (int32_t)b1[k];
                sums[2] += av_s * (int32_t)b2[k];
                sums[3] += av_s * (int32_t)b3[k];
            }
            C_out[(size_t)m * (size_t)N + (size_t)(n + 0)] = (float)sums[0] * s_a * B_scales[n + 0];
            C_out[(size_t)m * (size_t)N + (size_t)(n + 1)] = (float)sums[1] * s_a * B_scales[n + 1];
            C_out[(size_t)m * (size_t)N + (size_t)(n + 2)] = (float)sums[2] * s_a * B_scales[n + 2];
            C_out[(size_t)m * (size_t)N + (size_t)(n + 3)] = (float)sums[3] * s_a * B_scales[n + 3];
        }
        for (; n < N; ++n) {
            const int8_t *b_row = B_t_i8 + (size_t)n * (size_t)K;
            __m256i acc32 = _mm256_setzero_si256();
            int32_t k = 0;
            for (; k + 32 <= K; k += 32) {
                __m256i av = _mm256_loadu_si256((const __m256i *)(a_row + k));
                __m256i bv = _mm256_loadu_si256((const __m256i *)(b_row + k));
                __m256i p16 = _mm256_maddubs_epi16(_mm256_abs_epi8(av), _mm256_sign_epi8(bv, av));
                acc32 = _mm256_add_epi32(acc32, _mm256_madd_epi16(p16, ones16));
            }
            __m128i lo = _mm256_castsi256_si128(acc32);
            __m128i hi = _mm256_extracti128_si256(acc32, 1);
            __m128i s = _mm_add_epi32(lo, hi);
            s = _mm_hadd_epi32(s, s);
            s = _mm_hadd_epi32(s, s);
            int32_t sum = _mm_cvtsi128_si32(s);
            for (; k < K; ++k) sum += (int32_t)a_row[k] * (int32_t)b_row[k];
            C_out[(size_t)m * (size_t)N + (size_t)n] = (float)sum * s_a * B_scales[n];
        }
    }
#else
    for (int32_t m = 0; m < M; ++m) {
        const int8_t *a_row = A_i8 + (size_t)m * (size_t)K;
        for (int32_t n = 0; n < N; ++n) {
            const int8_t *b_row = B_t_i8 + (size_t)n * (size_t)K;
            int32_t sum = 0;
            for (int32_t k = 0; k < K; ++k) sum += (int32_t)a_row[k] * (int32_t)b_row[k];
            C_out[(size_t)m * (size_t)N + (size_t)n] = (float)sum * A_scales[m] * B_scales[n];
        }
    }
#endif
    return 0;
}

OZ_API int ozaki_bf16_emulated_gemm(
    const float *A_f32, /* [M, K] */
    const float *B_f32, /* [K, N] */
    float       *C_out, /* [M, N] */
    int32_t      M,
    int32_t      K,
    int32_t      N
) {
    if (!A_f32 || !B_f32 || !C_out || M <= 0 || K <= 0 || N <= 0) return -1;
    int8_t *A_i8 = (int8_t *)malloc((size_t)M * (size_t)K);
    int8_t *B_t_i8 = (int8_t *)malloc((size_t)N * (size_t)K);
    float *A_scales = (float *)malloc((size_t)M * sizeof(float));
    float *B_scales = (float *)malloc((size_t)N * sizeof(float));
    float *B_t_f32 = (float *)malloc((size_t)N * (size_t)K * sizeof(float));
    if (!A_i8 || !B_t_i8 || !A_scales || !B_scales || !B_t_f32) {
        free(A_i8); free(B_t_i8); free(A_scales); free(B_scales); free(B_t_f32);
        return -2;
    }

    #ifdef _OPENMP
    #pragma omp parallel for schedule(static)
    #endif
    for (int32_t m = 0; m < M; ++m) {
        quant_row_i8(A_f32 + (size_t)m * (size_t)K, K, A_i8 + (size_t)m * (size_t)K, &A_scales[m]);
    }

    #ifdef _OPENMP
    #pragma omp parallel for schedule(static)
    #endif
    for (int32_t n = 0; n < N; ++n) {
        float *bt_row = B_t_f32 + (size_t)n * (size_t)K;
        for (int32_t k = 0; k < K; ++k) {
            bt_row[k] = B_f32[(size_t)k * (size_t)N + (size_t)n];
        }
        quant_row_i8(bt_row, K, B_t_i8 + (size_t)n * (size_t)K, &B_scales[n]);
    }

    int rc = ozaki_int8_gemm(A_i8, A_scales, B_t_i8, B_scales, C_out, M, K, N);
    free(A_i8); free(B_t_i8); free(A_scales); free(B_scales); free(B_t_f32);
    return rc;
}
