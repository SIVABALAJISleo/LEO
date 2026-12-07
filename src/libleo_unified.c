#define LEO_BUILDING_DLL
#include "../include/leo.h"

#include <immintrin.h>
#include <math.h>
#include <string.h>

#ifdef _OPENMP
#include <omp.h>
#endif

LEO_API int32_t leo_abi_version(void) {
    return LEO_API_VERSION;
}

LEO_API uint32_t leo_isa_flags(void) {
    uint32_t flags = 0;
#if defined(__AVX2__)
    flags |= 1u;
#endif
#if defined(__FMA__)
    flags |= 2u;
#endif
#if defined(__F16C__)
    flags |= 4u;
#endif
#if defined(__POPCNT__)
    flags |= 8u;
#endif
    return flags;
}

LEO_API void leo_zerobit_gemv_i8(
    const uint8_t *w_packed,
    const int8_t *x_i8,
    int32_t *y_i32,
    int32_t rows,
    int32_t cols
) {
    int32_t packed_cols = (cols + 3) / 4;
    const __m256i mask2 = _mm256_set1_epi8(0x03);
    /* LUT: 0->0, 1->+1, 2->-1, 3->0 */
    const __m256i lut = _mm256_setr_epi8(
        0, 1, -1, 0, 0, 1, -1, 0, 0, 1, -1, 0, 0, 1, -1, 0,
        0, 1, -1, 0, 0, 1, -1, 0, 0, 1, -1, 0, 0, 1, -1, 0
    );

    #pragma omp parallel for schedule(static) if(rows >= 64)
    for (int32_t r = 0; r < rows; ++r) {
        const uint8_t *wrow = w_packed + (size_t)r * (size_t)packed_cols;
        int32_t acc = 0;
        int32_t c = 0;
        for (; c + 31 < cols; c += 32) {
            /* Unpack 8 bytes -> 32 ternary weights via VPSHUFB */
            uint8_t tmp[32];
            int32_t p = c >> 2;
            for (int i = 0; i < 8; ++i) {
                uint8_t b = wrow[p + i];
                tmp[i * 4 + 0] = b & 0x03u;
                tmp[i * 4 + 1] = (b >> 2) & 0x03u;
                tmp[i * 4 + 2] = (b >> 4) & 0x03u;
                tmp[i * 4 + 3] = (b >> 6) & 0x03u;
            }
            __m256i idx = _mm256_and_si256(_mm256_loadu_si256((const __m256i *)tmp), mask2);
            __m256i wv = _mm256_shuffle_epi8(lut, idx);
            __m256i xv = _mm256_loadu_si256((const __m256i *)(x_i8 + c));
            /* Multiply-free sign select: sign(w, x) */
            __m256i prod = _mm256_sign_epi8(xv, wv);
            __m256i lo = _mm256_cvtepi8_epi16(_mm256_castsi256_si128(prod));
            __m256i hi = _mm256_cvtepi8_epi16(_mm256_extracti128_si256(prod, 1));
            __m256i sum16 = _mm256_add_epi16(lo, hi);
            __m256i ones = _mm256_set1_epi16(1);
            __m256i sum32 = _mm256_madd_epi16(sum16, ones);
            int32_t buf[8];
            _mm256_storeu_si256((__m256i *)buf, sum32);
            for (int i = 0; i < 8; ++i) acc += buf[i];
        }
        for (; c < cols; ++c) {
            uint8_t code = (wrow[c >> 2] >> ((c & 3) * 2)) & 0x03u;
            int32_t w = (code == 1) ? 1 : ((code == 2) ? -1 : 0);
            acc += w * (int32_t)x_i8[c];
        }
        y_i32[r] = acc;
    }
}

LEO_API void leo_bitplane_coarse_i8(
    const int8_t *w_msb,
    const uint8_t *x_u8,
    int32_t *coarse_out,
    int32_t rows,
    int32_t cols
) {
    const __m256i ones16 = _mm256_set1_epi16(1);
    #pragma omp parallel for schedule(static) if(rows >= 64)
    for (int32_t r = 0; r < rows; ++r) {
        const int8_t *wrow = w_msb + (size_t)r * (size_t)cols;
        __m256i accv = _mm256_setzero_si256();
        int32_t c = 0;
        for (; c + 31 < cols; c += 32) {
            __m256i xv = _mm256_loadu_si256((const __m256i *)(x_u8 + c));
            __m256i wv = _mm256_loadu_si256((const __m256i *)(wrow + c));
            __m256i p16 = _mm256_maddubs_epi16(xv, wv);
            accv = _mm256_add_epi32(accv, _mm256_madd_epi16(p16, ones16));
        }
        int32_t buf[8];
        _mm256_storeu_si256((__m256i *)buf, accv);
        int32_t acc = 0;
        for (int i = 0; i < 8; ++i) acc += buf[i];
        for (; c < cols; ++c) acc += (int32_t)x_u8[c] * (int32_t)wrow[c];
        coarse_out[r] = acc;
    }
}

LEO_API void leo_bitplane_gather_f16c(
    const uint16_t *w_fp16,
    const float *x_f32,
    const int32_t *active_rows,
    int32_t n_active,
    int32_t cols,
    float *y_f32
) {
    #pragma omp parallel for schedule(dynamic, 4) if(n_active >= 32)
    for (int32_t idx = 0; idx < n_active; ++idx) {
        int32_t r = active_rows[idx];
        const uint16_t *wrow = w_fp16 + (size_t)r * (size_t)cols;
        __m256 accv = _mm256_setzero_ps();
        int32_t c = 0;
        for (; c + 7 < cols; c += 8) {
            __m128i h = _mm_loadu_si128((const __m128i *)(wrow + c));
            __m256 wf = _mm256_cvtph_ps(h);
            __m256 xf = _mm256_loadu_ps(x_f32 + c);
            accv = _mm256_fmadd_ps(wf, xf, accv);
        }
        float buf[8];
        _mm256_storeu_ps(buf, accv);
        float acc = buf[0] + buf[1] + buf[2] + buf[3] + buf[4] + buf[5] + buf[6] + buf[7];
        for (; c < cols; ++c) {
            uint16_t h = wrow[c];
            float wf = _mm_cvtss_f32(_mm_cvtph_ps(_mm_cvtsi32_si128((int32_t)h)));
            acc += wf * x_f32[c];
        }
        y_f32[r] = acc;
    }
}

LEO_API void leo_ozaki_bf16_gemm_f32(
    const uint16_t *A_bf16,
    const uint16_t *B_bf16,
    float *C_f32,
    int32_t M,
    int32_t N,
    int32_t K
) {
    #pragma omp parallel for schedule(static) if(M * N >= 1024)
    for (int32_t i = 0; i < M; ++i) {
        for (int32_t j = 0; j < N; ++j) {
            __m256 accv = _mm256_setzero_ps();
            int32_t k = 0;
            for (; k + 7 < K; k += 8) {
                uint32_t a32[8], b32[8];
                for (int t = 0; t < 8; ++t) {
                    a32[t] = ((uint32_t)A_bf16[(size_t)i * K + k + t]) << 16;
                    b32[t] = ((uint32_t)B_bf16[(size_t)(k + t) * N + j]) << 16;
                }
                __m256 av = _mm256_loadu_ps((const float *)a32);
                __m256 bv = _mm256_loadu_ps((const float *)b32);
                accv = _mm256_fmadd_ps(av, bv, accv);
            }
            float buf[8];
            _mm256_storeu_ps(buf, accv);
            float acc = buf[0] + buf[1] + buf[2] + buf[3] + buf[4] + buf[5] + buf[6] + buf[7];
            for (; k < K; ++k) {
                uint32_t au = ((uint32_t)A_bf16[(size_t)i * K + k]) << 16;
                uint32_t bu = ((uint32_t)B_bf16[(size_t)k * N + j]) << 16;
                float af, bf;
                memcpy(&af, &au, 4);
                memcpy(&bf, &bu, 4);
                acc += af * bf;
            }
            C_f32[(size_t)i * N + j] = acc;
        }
    }
}

LEO_API int32_t leo_reservoir_delta_membrane_i32(
    const int32_t *prev_state,
    const int32_t *curr_state,
    int32_t *delta_out,
    int32_t n,
    int32_t threshold
) {
    int32_t active = 0;
    for (int32_t i = 0; i < n; ++i) {
        int32_t d = curr_state[i] - prev_state[i];
        int32_t ad = d < 0 ? -d : d;
        if (ad >= threshold) {
            delta_out[i] = d;
            active++;
        } else {
            delta_out[i] = 0;
        }
    }
    return active;
}

LEO_API void leo_render_atrous_pass_f32(
    const float *in_rgb,
    float *out_rgb,
    int32_t width,
    int32_t height,
    int32_t step_size
) {
    static const float kw[3] = {0.25f, 0.5f, 0.25f};
    #pragma omp parallel for schedule(static) if(height >= 64)
    for (int32_t y = 0; y < height; ++y) {
        for (int32_t x = 0; x < width; ++x) {
            float sum[3] = {0.0f, 0.0f, 0.0f};
            float wsum = 0.0f;
            for (int dy = -1; dy <= 1; ++dy) {
                int32_t yy = y + dy * step_size;
                if (yy < 0) yy = 0;
                if (yy >= height) yy = height - 1;
                for (int dx = -1; dx <= 1; ++dx) {
                    int32_t xx = x + dx * step_size;
                    if (xx < 0) xx = 0;
                    if (xx >= width) xx = width - 1;
                    float w = kw[dy + 1] * kw[dx + 1];
                    const float *p = in_rgb + ((size_t)yy * width + xx) * 3;
                    sum[0] += p[0] * w;
                    sum[1] += p[1] * w;
                    sum[2] += p[2] * w;
                    wsum += w;
                }
            }
            float *dst = out_rgb + ((size_t)y * width + x) * 3;
            float inv = 1.0f / wsum;
            dst[0] = sum[0] * inv;
            dst[1] = sum[1] * inv;
            dst[2] = sum[2] * inv;
        }
    }
}

LEO_API int32_t leo_vgpu_select_tier(
    int32_t workload_kind,
    double sparsity_or_coherence,
    int32_t requires_exact_fp64
) {
    if (requires_exact_fp64 != 0) {
        return 2; /* Tier 2: exact universal fallback */
    }
    switch (workload_kind) {
        case 0: /* ternary */
        case 4: /* qsv_media */
            return 1;
        case 1: /* sparse_fp16 */
        case 2: /* delta_membrane */
        case 3: /* bvh_cage */
            return (sparsity_or_coherence >= 0.25) ? 1 : 2;
        case 5: /* dense_fp64 */
        case 6: /* arbitrary_ptx */
        default:
            return 2;
    }
}
