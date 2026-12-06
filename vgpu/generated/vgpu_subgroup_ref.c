/* Synthesized by Project LEO VGPU (C99 AVX2+FMA+OpenMP Subgroup Emulation Reference) */
#include <stdint.h>
#include <immintrin.h>
#ifdef _OPENMP
#include <omp.h>
#endif

#ifdef _WIN32
#define VGPU_API __declspec(dllexport)
#else
#define VGPU_API
#endif

static inline float _avx2_hsum256(__m256 v) {
    __m128 lo = _mm256_castps256_ps128(v);
    __m128 hi = _mm256_extractf128_ps(v, 1);
    __m128 s1 = _mm_add_ps(lo, hi);
    __m128 s2 = _mm_hadd_ps(s1, s1);
    __m128 s3 = _mm_hadd_ps(s2, s2);
    return _mm_cvtss_f32(s3);
}

VGPU_API void vgpu_cpu_gemv_subgroup_f32(
    const float* W,
    const float* x,
    float*       y,
    uint32_t     M,
    uint32_t     K
) {
    uint32_t k_vec = (K / 8U) * 8U;
    #pragma omp parallel for schedule(static)
    for (int32_t m = 0; m < (int32_t)M; ++m) {
        const float* w_row = W + ((size_t)m * (size_t)K);
        __m256 acc0 = _mm256_setzero_ps();
        __m256 acc1 = _mm256_setzero_ps();
        uint32_t k = 0U;
        for (; k + 16U <= k_vec; k += 16U) {
            __m256 vw0 = _mm256_loadu_ps(w_row + k);
            __m256 vx0 = _mm256_loadu_ps(x + k);
            __m256 vw1 = _mm256_loadu_ps(w_row + k + 8U);
            __m256 vx1 = _mm256_loadu_ps(x + k + 8U);
            acc0 = _mm256_fmadd_ps(vw0, vx0, acc0);
            acc1 = _mm256_fmadd_ps(vw1, vx1, acc1);
        }
        float sum = _avx2_hsum256(_mm256_add_ps(acc0, acc1));
        for (; k < k_vec; k += 8U) {
            __m256 vw = _mm256_loadu_ps(w_row + k);
            __m256 vx = _mm256_loadu_ps(x + k);
            sum += _avx2_hsum256(_mm256_mul_ps(vw, vx));
        }
        for (; k < K; ++k) {
            sum += w_row[k] * x[k];
        }
        y[m] = sum;
    }
}

VGPU_API void vgpu_cpu_subgroup_butterfly_f32(
    const float* x,
    float*       out,
    uint32_t     N,
    uint32_t     sg_width
) {
    uint32_t width = sg_width > 0U ? sg_width : 16U;
    uint32_t n_groups = (N + width - 1U) / width;
    #pragma omp parallel for schedule(static)
    for (int32_t g = 0; g < (int32_t)n_groups; ++g) {
        uint32_t base = (uint32_t)g * width;
        uint32_t end = base + width;
        if (end > N) end = N;
        float sg_sum = 0.0f;
        uint32_t len = end - base;
        if (len >= 8U) {
            __m256 vsum = _mm256_setzero_ps();
            uint32_t j = 0U;
            for (; j + 8U <= len; j += 8U) {
                vsum = _mm256_add_ps(vsum, _mm256_loadu_ps(x + base + j));
            }
            sg_sum = _avx2_hsum256(vsum);
            for (; j < len; ++j) sg_sum += x[base + j];
        } else {
            for (uint32_t j = 0U; j < len; ++j) sg_sum += x[base + j];
        }
        for (uint32_t i = base; i < end; ++i) {
            uint32_t partner = i ^ 1U;
            float pv = (partner < N) ? x[partner] : x[i];
            out[i] = pv + sg_sum;
        }
    }
}
