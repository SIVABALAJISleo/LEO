/* Auto-lowered from PTX 8.4 (sm_89) SSA Graph -> C99 + OpenMP */
#pragma STDC FP_CONTRACT OFF
#include <math.h>
#include <stdint.h>
#include <stddef.h>
#ifdef _WIN32
#define PT_API __declspec(dllexport)
#else
#define PT_API
#endif
PT_API void stencil_f32_cpu(
    const float* in,
    float* out,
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
                int p0 = 0, p1 = 0, p2 = 0, r0 = 0, r1 = 0, r2 = 0, r3 = 0, r4 = 0, r5 = 0, r6 = 0, r7 = 0, r8 = 0, r9 = 0, r10 = 0, r11 = 0;
                float f0 = 0.0f, f1 = 0.0f, f2 = 0.0f, f3 = 0.0f, f4 = 0.0f, f5 = 0.0f, f6 = 0.0f, f7 = 0.0f, f8 = 0.0f, f9 = 0.0f;
                r1 = N;
                r2 = blk_x;
                r3 = bdim_x;
                r4 = tid_x;
                r5 = (r2) * (r3) + (r4);
                p1 = ((r5) >= (r1)) ? 1 : 0;
                if (p1) goto L_L_EXIT;
                r6 = (r5) - (1);
                r6 = ((r6) > (0)) ? (r6) : (0);
                r7 = (r5) + (1);
                r8 = (r1) - (1);
                r7 = ((r7) < (r8)) ? (r7) : (r8);
                f1 = in[(size_t)(r5)];
                f2 = in[(size_t)(r6)];
                f3 = in[(size_t)(r7)];
                f4 = (f2) + (f3);
                f5 = 0.25f;
                f6 = 0.5f;
                f7 = (f1) * (f6);
                f8 = fmaf(f4, f5, f7);
                out[(size_t)(r5)] = f8;
            L_L_EXIT: ;
                goto LEO_THREAD_END;
            LEO_THREAD_END: ;
            }
        }
    }
}
