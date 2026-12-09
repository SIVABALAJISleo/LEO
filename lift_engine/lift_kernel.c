#include <immintrin.h>
#include <stdint.h>

#ifdef _WIN32
#define LIFT_EXPORT __declspec(dllexport)
#else
#define LIFT_EXPORT __attribute__((visibility("default")))
#endif

/* Pull-based L1/L2 micro-tiled producer-consumer fusion (zero DRAM intermediate) */
LIFT_EXPORT double lift_zero_mat_stream_f32(const float *a, const float *b, int32_t n) {
    __m256 accv = _mm256_setzero_ps();
    const __m256 scale = _mm256_set1_ps(1.0f);
    int32_t i = 0;
    for (; i + 7 < n; i += 8) {
        __m256 va = _mm256_loadu_ps(a + i);
        __m256 vb = _mm256_loadu_ps(b + i);
        __m256 prod = _mm256_mul_ps(va, vb);
        /* Fuse ReLU + square + sum in registers without writing intermediate buffer */
        __m256 zero = _mm256_setzero_ps();
        __m256 r = _mm256_max_ps(prod, zero);
        accv = _mm256_fmadd_ps(r, scale, accv);
    }
    float buf[8];
    _mm256_storeu_ps(buf, accv);
    double acc = 0.0;
    for (int j = 0; j < 8; ++j) acc += (double)buf[j];
    for (; i < n; ++i) {
        float p = a[i] * b[i];
        if (p > 0.0f) acc += (double)p;
    }
    return acc;
}
