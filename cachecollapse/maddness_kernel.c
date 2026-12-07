#include <immintrin.h>
#include <stdint.h>

#ifdef _WIN32
#define CC_EXPORT __declspec(dllexport)
#else
#define CC_EXPORT __attribute__((visibility("default")))
#endif

/* Multiply-free AVX2 VPSHUFB lookup over 16-entry quantized MADDNESS codebooks */
CC_EXPORT void maddness_vpshufb_lookup_i8(
    const uint8_t *codes,   /* [n_rows, n_subspaces] values in 0..15 */
    const int8_t *luts,     /* [n_subspaces, 16] */
    int32_t *out_scores,    /* [n_rows] */
    int32_t n_rows,
    int32_t n_subspaces
) {
    const __m256i mask4 = _mm256_set1_epi8(0x0F);
    for (int32_t r = 0; r < n_rows; ++r) {
        const uint8_t *crow = codes + (size_t)r * (size_t)n_subspaces;
        int32_t acc = 0;
        for (int32_t s = 0; s < n_subspaces; ++s) {
            __m128i lut128 = _mm_loadu_si128((const __m128i *)(luts + (size_t)s * 16));
            __m256i lut256 = _mm256_broadcastsi128_si256(lut128);
            __m256i idx = _mm256_and_si256(_mm256_set1_epi8((char)crow[s]), mask4);
            __m256i val = _mm256_shuffle_epi8(lut256, idx);
            int8_t v = (int8_t)_mm256_extract_epi8(val, 0);
            acc += (int32_t)v;
        }
        out_scores[r] = acc;
    }
}
