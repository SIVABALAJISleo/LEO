#include <immintrin.h>
#include <stdint.h>

#ifdef _WIN32
#define SFC_EXPORT __declspec(dllexport)
#else
#define SFC_EXPORT __attribute__((visibility("default")))
#endif

/* Cache-blocked micro-tile GEMM kernel called along Morton/Z-order SFC traversal */
SFC_EXPORT void sfc_ca_tile_gemm_f32(
    const float *A,
    const float *B,
    float *C,
    int32_t M,
    int32_t N,
    int32_t K,
    int32_t i0,
    int32_t j0,
    int32_t k0,
    int32_t bm,
    int32_t bn,
    int32_t bk
) {
    int32_t i1 = (i0 + bm < M) ? (i0 + bm) : M;
    int32_t j1 = (j0 + bn < N) ? (j0 + bn) : N;
    int32_t k1 = (k0 + bk < K) ? (k0 + bk) : K;
    for (int32_t i = i0; i < i1; ++i) {
        for (int32_t k = k0; k < k1; ++k) {
            float aik = A[(size_t)i * K + k];
            __m256 va = _mm256_set1_ps(aik);
            int32_t j = j0;
            for (; j + 7 < j1; j += 8) {
                __m256 vc = _mm256_loadu_ps(C + (size_t)i * N + j);
                __m256 vb = _mm256_loadu_ps(B + (size_t)k * N + j);
                _mm256_storeu_ps(C + (size_t)i * N + j, _mm256_fmadd_ps(va, vb, vc));
            }
            for (; j < j1; ++j) {
                C[(size_t)i * N + j] += aik * B[(size_t)k * N + j];
            }
        }
    }
}
