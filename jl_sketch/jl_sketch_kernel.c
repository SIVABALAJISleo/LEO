#include <immintrin.h>
#include <stdint.h>

#ifdef _WIN32
#define JL_EXPORT __declspec(dllexport)
#else
#define JL_EXPORT __attribute__((visibility("default")))
#endif

/* AVX2 FMA inner-product kernel over JL-sketched subspace vectors */
JL_EXPORT float jl_sketch_dot_f32(const float *a, const float *b, int32_t k) {
    __m256 accv = _mm256_setzero_ps();
    int32_t i = 0;
    for (; i + 7 < k; i += 8) {
        __m256 va = _mm256_loadu_ps(a + i);
        __m256 vb = _mm256_loadu_ps(b + i);
        accv = _mm256_fmadd_ps(va, vb, accv);
    }
    float buf[8];
    _mm256_storeu_ps(buf, accv);
    float acc = buf[0] + buf[1] + buf[2] + buf[3] + buf[4] + buf[5] + buf[6] + buf[7];
    for (; i < k; ++i) {
        acc += a[i] * b[i];
    }
    return acc;
}
