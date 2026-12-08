#include <immintrin.h>
#include <stdint.h>

#ifdef _WIN32
#define OC_EXPORT __declspec(dllexport)
#else
#define OC_EXPORT __attribute__((visibility("default")))
#endif

/* Modular dot product mod m over INT8-friendly residue slices */
OC_EXPORT void ozakicrt_mod_gemv_i32(
    const int32_t *A_mod,
    const int32_t *x_mod,
    int32_t *y_mod,
    int32_t rows,
    int32_t cols,
    int32_t modulus
) {
    #pragma omp parallel for schedule(static) if(rows >= 64)
    for (int32_t r = 0; r < rows; ++r) {
        const int32_t *arow = A_mod + (size_t)r * (size_t)cols;
        int64_t acc = 0;
        for (int32_t c = 0; c < cols; ++c) {
            acc += (int64_t)arow[c] * (int64_t)x_mod[c];
        }
        int32_t res = (int32_t)(acc % modulus);
        if (res < 0) res += modulus;
        y_mod[r] = res;
    }
}
