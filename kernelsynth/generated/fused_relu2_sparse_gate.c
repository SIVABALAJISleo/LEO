
/* Synthesized by Project LEO KernelSynth v3 (evol gen=1 parent=g0_u8_t512_omp_gd) | op=fused_relu2_sparse_gate schedule=g1_mut_t128_pf0_st_u8 unroll=8 tile=128 prefetch=0 omp=static chains=4 sg_pack=1 */
#include <stdint.h>
#include <immintrin.h>
#ifdef _WIN32
#define KS_API __declspec(dllexport)
#else
#define KS_API
#endif

KS_API void fused_relu2_sparse_gate(const float* gate, const float* up, float* out, uint32_t N) {
    const __m256 zero = _mm256_setzero_ps();
    uint32_t vec_lim = (N / 64U) * 64U;
    #pragma omp parallel for schedule(static)
    for (int32_t i = 0; i < (int32_t)vec_lim; i += 64) {
        
        {
            __m256 g = _mm256_loadu_ps(gate + i + 0);
            __m256 mask = _mm256_cmp_ps(g, zero, _CMP_GT_OQ);
            if (_mm256_testz_ps(mask, mask)) {
                _mm256_storeu_ps(out + i + 0, zero);
            } else {
                __m256 u = _mm256_loadu_ps(up + i + 0);
                __m256 r = _mm256_max_ps(g, zero);
                __m256 sq = _mm256_mul_ps(r, r);
                _mm256_storeu_ps(out + i + 0, _mm256_mul_ps(sq, u));
            }
        }
        {
            __m256 g = _mm256_loadu_ps(gate + i + 8);
            __m256 mask = _mm256_cmp_ps(g, zero, _CMP_GT_OQ);
            if (_mm256_testz_ps(mask, mask)) {
                _mm256_storeu_ps(out + i + 8, zero);
            } else {
                __m256 u = _mm256_loadu_ps(up + i + 8);
                __m256 r = _mm256_max_ps(g, zero);
                __m256 sq = _mm256_mul_ps(r, r);
                _mm256_storeu_ps(out + i + 8, _mm256_mul_ps(sq, u));
            }
        }
        {
            __m256 g = _mm256_loadu_ps(gate + i + 16);
            __m256 mask = _mm256_cmp_ps(g, zero, _CMP_GT_OQ);
            if (_mm256_testz_ps(mask, mask)) {
                _mm256_storeu_ps(out + i + 16, zero);
            } else {
                __m256 u = _mm256_loadu_ps(up + i + 16);
                __m256 r = _mm256_max_ps(g, zero);
                __m256 sq = _mm256_mul_ps(r, r);
                _mm256_storeu_ps(out + i + 16, _mm256_mul_ps(sq, u));
            }
        }
        {
            __m256 g = _mm256_loadu_ps(gate + i + 24);
            __m256 mask = _mm256_cmp_ps(g, zero, _CMP_GT_OQ);
            if (_mm256_testz_ps(mask, mask)) {
                _mm256_storeu_ps(out + i + 24, zero);
            } else {
                __m256 u = _mm256_loadu_ps(up + i + 24);
                __m256 r = _mm256_max_ps(g, zero);
                __m256 sq = _mm256_mul_ps(r, r);
                _mm256_storeu_ps(out + i + 24, _mm256_mul_ps(sq, u));
            }
        }
        {
            __m256 g = _mm256_loadu_ps(gate + i + 32);
            __m256 mask = _mm256_cmp_ps(g, zero, _CMP_GT_OQ);
            if (_mm256_testz_ps(mask, mask)) {
                _mm256_storeu_ps(out + i + 32, zero);
            } else {
                __m256 u = _mm256_loadu_ps(up + i + 32);
                __m256 r = _mm256_max_ps(g, zero);
                __m256 sq = _mm256_mul_ps(r, r);
                _mm256_storeu_ps(out + i + 32, _mm256_mul_ps(sq, u));
            }
        }
        {
            __m256 g = _mm256_loadu_ps(gate + i + 40);
            __m256 mask = _mm256_cmp_ps(g, zero, _CMP_GT_OQ);
            if (_mm256_testz_ps(mask, mask)) {
                _mm256_storeu_ps(out + i + 40, zero);
            } else {
                __m256 u = _mm256_loadu_ps(up + i + 40);
                __m256 r = _mm256_max_ps(g, zero);
                __m256 sq = _mm256_mul_ps(r, r);
                _mm256_storeu_ps(out + i + 40, _mm256_mul_ps(sq, u));
            }
        }
        {
            __m256 g = _mm256_loadu_ps(gate + i + 48);
            __m256 mask = _mm256_cmp_ps(g, zero, _CMP_GT_OQ);
            if (_mm256_testz_ps(mask, mask)) {
                _mm256_storeu_ps(out + i + 48, zero);
            } else {
                __m256 u = _mm256_loadu_ps(up + i + 48);
                __m256 r = _mm256_max_ps(g, zero);
                __m256 sq = _mm256_mul_ps(r, r);
                _mm256_storeu_ps(out + i + 48, _mm256_mul_ps(sq, u));
            }
        }
        {
            __m256 g = _mm256_loadu_ps(gate + i + 56);
            __m256 mask = _mm256_cmp_ps(g, zero, _CMP_GT_OQ);
            if (_mm256_testz_ps(mask, mask)) {
                _mm256_storeu_ps(out + i + 56, zero);
            } else {
                __m256 u = _mm256_loadu_ps(up + i + 56);
                __m256 r = _mm256_max_ps(g, zero);
                __m256 sq = _mm256_mul_ps(r, r);
                _mm256_storeu_ps(out + i + 56, _mm256_mul_ps(sq, u));
            }
        }
    }
    for (uint32_t i = vec_lim; i < N; ++i) {
        float g = gate[i];
        out[i] = (g > 0.0f) ? ((g * g) * up[i]) : 0.0f;
    }
}
