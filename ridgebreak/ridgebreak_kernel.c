#include <immintrin.h>
#include <stdint.h>

#ifdef _WIN32
#define RB_EXPORT __declspec(dllexport)
#else
#define RB_EXPORT __attribute__((visibility("default")))
#endif

/* Batched AVX2 GEMM for (gamma + 1) speculative positions in one DRAM pass */
RB_EXPORT void ridgebreak_batched_verify_f32(
    const float *W,      /* [vocab, dim] */
    const float *X,      /* [batch, dim] */
    float *logits_out,   /* [batch, vocab] */
    int32_t batch,
    int32_t vocab,
    int32_t dim
) {
    #pragma omp parallel for schedule(static) if(vocab >= 64)
    for (int32_t v = 0; v < vocab; ++v) {
        const float *wrow = W + (size_t)v * (size_t)dim;
        for (int32_t b = 0; b < batch; ++b) {
            const float *xrow = X + (size_t)b * (size_t)dim;
            __m256 accv = _mm256_setzero_ps();
            int32_t d = 0;
            for (; d + 7 < dim; d += 8) {
                __m256 wv = _mm256_loadu_ps(wrow + d);
                __m256 xv = _mm256_loadu_ps(xrow + d);
                accv = _mm256_fmadd_ps(wv, xv, accv);
            }
            float buf[8];
            _mm256_storeu_ps(buf, accv);
            float acc = buf[0] + buf[1] + buf[2] + buf[3] + buf[4] + buf[5] + buf[6] + buf[7];
            for (; d < dim; ++d) {
                acc += wrow[d] * xrow[d];
            }
            logits_out[(size_t)b * (size_t)vocab + v] = acc;
        }
    }
}
