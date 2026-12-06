
/* Synthesized by Project LEO KernelSynth v3 (evol gen=1 parent=g0_u2_t128_single) | op=fused_q4_gemv schedule=g1_mut_ac2_t256_u2 unroll=2 tile=256 prefetch=1 omp=static chains=2 sg_pack=1 */
#include <stdint.h>
#include <immintrin.h>
#ifdef _WIN32
#define KS_API __declspec(dllexport)
#else
#define KS_API
#endif

KS_API void fused_q4_gemv(
    const uint8_t* q4,
    const float*   scales,
    const float*   x,
    float*         out,
    uint32_t       M,
    uint32_t       K,
    uint32_t       group
) {
    uint32_t num_groups = K / group;
    uint32_t half_group = group / 2U;
    uint32_t j_lim = (half_group / 2U) * 2U;
    
    for (int32_t m = 0; m < (int32_t)M; ++m) {
        const uint8_t* w_bytes = q4 + ((size_t)m * (size_t)K) / 2U;
        const float* sc_row = scales + (size_t)m * (size_t)num_groups;
        float row_acc = 0.0f;
        for (uint32_t g = 0; g < num_groups; ++g) {
            const uint8_t* gb = w_bytes + (size_t)g * (size_t)half_group;
            const float* xg = x + (size_t)g * (size_t)group;
            _mm_prefetch((const char*)(gb + 64), _MM_HINT_T0);
            _mm_prefetch((const char*)(xg + 128), _MM_HINT_T0);
            float acc0 = 0.0f;
            float acc1 = 0.0f;
            for (uint32_t j = 0; j < j_lim; j += 2U) {
                { uint8_t b = gb[j + 0U]; float w0 = (float)((int)(b & 0x0FU) - 8); float w1 = (float)((int)((b >> 4) & 0x0FU) - 8); acc0 += w0 * xg[2U * (j + 0U)] + w1 * xg[2U * (j + 0U) + 1U]; }
                { uint8_t b = gb[j + 1U]; float w0 = (float)((int)(b & 0x0FU) - 8); float w1 = (float)((int)((b >> 4) & 0x0FU) - 8); acc1 += w0 * xg[2U * (j + 1U)] + w1 * xg[2U * (j + 1U) + 1U]; }
            }
            for (uint32_t j = j_lim; j < half_group; ++j) {
                uint8_t b = gb[j];
                float w0 = (float)((int)(b & 0x0FU) - 8);
                float w1 = (float)((int)((b >> 4) & 0x0FU) - 8);
                acc0 += w0 * xg[2U * j] + w1 * xg[2U * j + 1U];
            }
            row_acc += (acc0 + acc1) * sc_row[g];
        }
        out[m] = row_acc;
    }
}
