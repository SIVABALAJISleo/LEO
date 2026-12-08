#include <stdint.h>

#ifdef _WIN32
#define QTT_EXPORT __declspec(dllexport)
#else
#define QTT_EXPORT __attribute__((visibility("default")))
#endif

/* QTT core contraction step for 2-way physical index */
QTT_EXPORT double qtt_contract_norm_f64(const double *a, int32_t n) {
    double acc = 0.0;
    for (int32_t i = 0; i < n; ++i) {
        acc += a[i] * a[i];
    }
    return acc;
}
