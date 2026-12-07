#include <immintrin.h>
#include <stdint.h>
#include <stddef.h>

#ifdef _WIN32
#define VL_EXPORT __declspec(dllexport)
#else
#define VL_EXPORT __attribute__((visibility("default")))
#endif

/* Tiled 1->N token-contiguous Vector LUT accumulation (N=16) with zero multipliers */
VL_EXPORT void veclut_1to16_gemm_i32(
    const uint8_t *codes,     /* [rows, n_groups] in [0..242] */
    const int16_t *lut_tile,  /* [n_groups, 243, 16] */
    int32_t *out_i32,         /* [rows, 16] */
    int32_t rows,
    int32_t n_groups
) {
    #pragma omp parallel for schedule(static) if(rows >= 64)
    for (int32_t r = 0; r < rows; ++r) {
        const uint8_t *crow = codes + (size_t)r * (size_t)n_groups;
        __m256i acc_lo = _mm256_setzero_si256();
        __m256i acc_hi = _mm256_setzero_si256();
        for (int32_t g = 0; g < n_groups; ++g) {
            uint8_t code = crow[g];
            const int16_t *entry = lut_tile + ((size_t)g * 243u + (size_t)code) * 16u;
            __m256i v16 = _mm256_loadu_si256((const __m256i *)entry);
            acc_lo = _mm256_add_epi32(acc_lo, _mm256_cvtepi16_epi32(_mm256_castsi256_si128(v16)));
            acc_hi = _mm256_add_epi32(acc_hi, _mm256_cvtepi16_epi32(_mm256_extracti128_si256(v16, 1)));
        }
        int32_t *dst = out_i32 + (size_t)r * 16u;
        _mm256_storeu_si256((__m256i *)(dst + 0), acc_lo);
        _mm256_storeu_si256((__m256i *)(dst + 8), acc_hi);
    }
}
