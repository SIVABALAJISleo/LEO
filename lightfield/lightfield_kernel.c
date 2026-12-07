#include <immintrin.h>
#include <stdint.h>

#ifdef _WIN32
#define LF_EXPORT __declspec(dllexport)
#else
#define LF_EXPORT __attribute__((visibility("default")))
#endif

/* Spatiotemporal ReSTIR reservoir blend + spatial hash radiance cache lookup */
LF_EXPORT void lightfield_restir_merge_f32(
    const float *curr_1spp,
    const float *prev_reservoir,
    const float *hash_cache,
    float *out_rgb,
    int32_t n_pixels,
    float temporal_alpha
) {
    float keep = 1.0f - temporal_alpha;
    __m256 va = _mm256_set1_ps(temporal_alpha);
    __m256 vk = _mm256_set1_ps(keep);
    __m256 vh = _mm256_set1_ps(0.15f);
    int32_t n3 = n_pixels * 3;
    int32_t i = 0;
    for (; i + 7 < n3; i += 8) {
        __m256 c = _mm256_loadu_ps(curr_1spp + i);
        __m256 p = _mm256_loadu_ps(prev_reservoir + i);
        __m256 h = _mm256_loadu_ps(hash_cache + i);
        __m256 blend = _mm256_fmadd_ps(va, c, _mm256_mul_ps(vk, p));
        __m256 res = _mm256_fmadd_ps(vh, _mm256_sub_ps(h, blend), blend);
        _mm256_storeu_ps(out_rgb + i, res);
    }
    for (; i < n3; ++i) {
        float blend = temporal_alpha * curr_1spp[i] + keep * prev_reservoir[i];
        out_rgb[i] = blend + 0.15f * (hash_cache[i] - blend);
    }
}
