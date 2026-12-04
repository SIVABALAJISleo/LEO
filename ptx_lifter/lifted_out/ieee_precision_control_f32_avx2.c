/* Auto-lowered from PTX 8.4 (sm_89) SSA Graph -> C99 + OpenMP */
#pragma STDC FP_CONTRACT OFF
#include <math.h>
#include <stdint.h>
#include <stddef.h>
#include <fenv.h>
#include <string.h>
static inline float _ptx_ftz_f32(float v) {
    uint32_t u = 0;
    memcpy(&u, &v, 4);
    if ((u & 0x7F800000u) == 0u) {
        u &= 0x80000000u;
        memcpy(&v, &u, 4);
    }
    return v;
}
static inline float _ptx_round_step(float s, float err, int mode) {
    // mode: 1=rz, 2=rm(-inf), 3=rp(+inf)
    if (err == 0.0f) return s;
    uint32_t u = 0;
    memcpy(&u, &s, 4);
    if ((u & 0x7F800000u) == 0x7F800000u) return s; // inf/nan
    int adj = 0;
    if (mode == 1) {
        if ((s > 0.0f && err < 0.0f) || (s < 0.0f && err > 0.0f)) adj = -1;
    } else if (mode == 2) {
        if (s == 0.0f && err < 0.0f) { u = 0x80000001u; memcpy(&s, &u, 4); return s; }
        if (err < 0.0f) adj = (s > 0.0f) ? -1 : 1;
    } else if (mode == 3) {
        if (s == 0.0f && err > 0.0f) { u = 0x00000001u; memcpy(&s, &u, 4); return s; }
        if (err > 0.0f) adj = (s > 0.0f) ? 1 : -1;
    }
    if (adj != 0 && (u & 0x7FFFFFFFu) != 0u) {
        u = (uint32_t)((int32_t)u + adj);
        memcpy(&s, &u, 4);
    }
    return s;
}
static inline float _ptx_add_rmode(float a, float b, int mode, int ftz) {
    if (ftz) { a = _ptx_ftz_f32(a); b = _ptx_ftz_f32(b); }
    float s = a + b;
    if (mode != 0) {
        float v = s - a;
        float err = (a - (s - v)) + (b - v);
        s = _ptx_round_step(s, err, mode);
    }
    return ftz ? _ptx_ftz_f32(s) : s;
}
static inline float _ptx_mul_rmode(float a, float b, int mode, int ftz) {
    if (ftz) { a = _ptx_ftz_f32(a); b = _ptx_ftz_f32(b); }
    float p = a * b;
    if (mode != 0) {
        float err = fmaf(a, b, -p);
        p = _ptx_round_step(p, err, mode);
    }
    return ftz ? _ptx_ftz_f32(p) : p;
}
static inline float _ptx_fma_rmode(float a, float b, float c, int mode, int ftz) {
    if (ftz) { a = _ptx_ftz_f32(a); b = _ptx_ftz_f32(b); c = _ptx_ftz_f32(c); }
    float r = fmaf(a, b, c);
    return ftz ? _ptx_ftz_f32(r) : r;
}
#ifdef _WIN32
#define PT_API __declspec(dllexport)
#else
#define PT_API
#endif
PT_API void ieee_precision_control_f32_cpu(
    const float* a,
    const float* b,
    const float* c,
    float* out_nocontract,
    float* out_rz,
    float* out_ftz,
    uint32_t N,
    uint32_t grid_x,
    uint32_t grid_y,
    uint32_t bdim_x_in,
    uint32_t bdim_y_in
) {
    const int bdim_x = (int)bdim_x_in;
    const int bdim_y = (int)bdim_y_in;
    const uint64_t total_blocks = (uint64_t)grid_x * (uint64_t)grid_y;
    const int lsz_x = bdim_x, lsz_y = bdim_y;
    #ifdef _OPENMP
    #pragma omp parallel for schedule(static)
    #endif
    for (int64_t blk_lin = 0; blk_lin < (int64_t)total_blocks; ++blk_lin) {
        const int blk_x = (int)(blk_lin % (int64_t)grid_x);
        const int blk_y = (int)(blk_lin / (int64_t)grid_x);
        for (int tid_y = 0; tid_y < lsz_y; ++tid_y) {
            for (int tid_x = 0; tid_x < lsz_x; ++tid_x) {
                int p0 = 0, p1 = 0, r0 = 0, r1 = 0, r2 = 0, r3 = 0, r4 = 0, r5 = 0;
                float f0 = 0.0f, f1 = 0.0f, f2 = 0.0f, f3 = 0.0f, f4 = 0.0f, f5 = 0.0f, f6 = 0.0f, f7 = 0.0f, f8 = 0.0f, f9 = 0.0f;
                r1 = N;
                r2 = blk_x;
                r3 = bdim_x;
                r4 = tid_x;
                r5 = (r2) * (r3) + (r4);
                p1 = ((r5) >= (r1)) ? 1 : 0;
                if (p1) goto L_L_EXIT;
                f1 = a[(size_t)(r5)];
                f2 = b[(size_t)(r5)];
                f3 = c[(size_t)(r5)];
                f4 = (f1) * (f2);
                f5 = (f4) + (f3);
                out_nocontract[(size_t)(r5)] = f5;
                f6 = _ptx_add_rmode(f1, f2, 1, 0);
                out_rz[(size_t)(r5)] = f6;
                f7 = _ptx_add_rmode(f1, f2, 0, 1);
                out_ftz[(size_t)(r5)] = f7;
            L_L_EXIT: ;
                goto LEO_THREAD_END;
            LEO_THREAD_END: ;
            }
        }
    }
}
