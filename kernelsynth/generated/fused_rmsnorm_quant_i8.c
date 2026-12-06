
/* Synthesized by Project LEO KernelSynth v3 (evol gen=1 parent=g0_u8_t512_omp_gd) | op=fused_rmsnorm_quant_i8 schedule=g1_mut_u4_t512_gu_ac4 unroll=4 tile=512 prefetch=1 omp=guided chains=4 sg_pack=1 */
#include <math.h>
#include <stdint.h>
#include <immintrin.h>
#ifdef _WIN32
#define KS_API __declspec(dllexport)
#else
#define KS_API
#endif

KS_API float fused_rmsnorm_quant_i8(const float* x, const float* weight, int8_t* out_q, uint32_t N, float eps) {
    double sum_sq = 0.0;
    uint32_t red_lim = (N / 4U) * 4U;
    #pragma omp parallel for reduction(+:sum_sq) schedule(guided)
    for (int32_t i = 0; i < (int32_t)red_lim; i += 4) {
        _mm_prefetch((const char*)(x + i + 96), _MM_HINT_T0);
        double local_s = 0.0;
        double v0 = (double)x[i + 0]; local_s += v0 * v0;
        double v1 = (double)x[i + 1]; local_s += v1 * v1;
        double v2 = (double)x[i + 2]; local_s += v2 * v2;
        double v3 = (double)x[i + 3]; local_s += v3 * v3;
        sum_sq += local_s;
    }
    for (uint32_t i = red_lim; i < N; ++i) {
        double v = (double)x[i];
        sum_sq += v * v;
    }
    float inv_rms = 1.0f / sqrtf((float)(sum_sq / (double)N) + eps);
    float max_abs = 0.0f;
    #pragma omp parallel for reduction(max:max_abs) schedule(guided)
    for (int32_t i = 0; i < (int32_t)N; ++i) {
        float y = x[i] * inv_rms * weight[i];
        float ay = y < 0.0f ? -y : y;
        if (ay > max_abs) max_abs = ay;
    }
    float scale = (max_abs > 0.0f) ? (max_abs / 127.0f) : 1.0f;
    float inv_scale = (max_abs > 0.0f) ? (127.0f / max_abs) : 0.0f;
    float comb = inv_rms * inv_scale;
    const __m256 vcomb = _mm256_set1_ps(comb);
    const __m256 vmin = _mm256_set1_ps(-127.0f);
    const __m256 vmax = _mm256_set1_ps(127.0f);
    uint32_t vec_lim = (N / 32U) * 32U;
    #pragma omp parallel for schedule(guided)
    for (int32_t i = 0; i < (int32_t)vec_lim; i += 32) {
        _mm_prefetch((const char*)(x + i + 96), _MM_HINT_T0);
        _mm_prefetch((const char*)(weight + i + 96), _MM_HINT_T0);
        {
            __m256 vx = _mm256_loadu_ps(x + i + 0);
            __m256 vw = _mm256_loadu_ps(weight + i + 0);
            __m256 vy = _mm256_mul_ps(_mm256_mul_ps(vx, vw), vcomb);
            vy = _mm256_max_ps(vmin, _mm256_min_ps(vmax, vy));
            __m256i vi = _mm256_cvtps_epi32(vy);
            int32_t tmp[8];
            _mm256_storeu_si256((__m256i*)tmp, vi);
            for (int t = 0; t < 8; ++t) out_q[i + 0 + t] = (int8_t)tmp[t];
        }
        {
            __m256 vx = _mm256_loadu_ps(x + i + 8);
            __m256 vw = _mm256_loadu_ps(weight + i + 8);
            __m256 vy = _mm256_mul_ps(_mm256_mul_ps(vx, vw), vcomb);
            vy = _mm256_max_ps(vmin, _mm256_min_ps(vmax, vy));
            __m256i vi = _mm256_cvtps_epi32(vy);
            int32_t tmp[8];
            _mm256_storeu_si256((__m256i*)tmp, vi);
            for (int t = 0; t < 8; ++t) out_q[i + 8 + t] = (int8_t)tmp[t];
        }
        {
            __m256 vx = _mm256_loadu_ps(x + i + 16);
            __m256 vw = _mm256_loadu_ps(weight + i + 16);
            __m256 vy = _mm256_mul_ps(_mm256_mul_ps(vx, vw), vcomb);
            vy = _mm256_max_ps(vmin, _mm256_min_ps(vmax, vy));
            __m256i vi = _mm256_cvtps_epi32(vy);
            int32_t tmp[8];
            _mm256_storeu_si256((__m256i*)tmp, vi);
            for (int t = 0; t < 8; ++t) out_q[i + 16 + t] = (int8_t)tmp[t];
        }
        {
            __m256 vx = _mm256_loadu_ps(x + i + 24);
            __m256 vw = _mm256_loadu_ps(weight + i + 24);
            __m256 vy = _mm256_mul_ps(_mm256_mul_ps(vx, vw), vcomb);
            vy = _mm256_max_ps(vmin, _mm256_min_ps(vmax, vy));
            __m256i vi = _mm256_cvtps_epi32(vy);
            int32_t tmp[8];
            _mm256_storeu_si256((__m256i*)tmp, vi);
            for (int t = 0; t < 8; ++t) out_q[i + 24 + t] = (int8_t)tmp[t];
        }
    }
    for (uint32_t i = vec_lim; i < N; ++i) {
        float v = x[i] * weight[i] * comb;
        if (v > 127.0f) v = 127.0f;
        if (v < -127.0f) v = -127.0f;
        int iv = (int)lrintf(v);
        out_q[i] = (int8_t)iv;
    }
    return scale;
}
