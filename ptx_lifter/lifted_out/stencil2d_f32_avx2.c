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
PT_API void stencil2d_f32_cpu(
    const float* in,
    float* out,
    uint32_t H,
    uint32_t W,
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
                int p0 = 0, p1 = 0, p2 = 0, p3 = 0, p4 = 0, p5 = 0, r0 = 0, r1 = 0, r2 = 0, r3 = 0, r4 = 0, r5 = 0, r6 = 0, r7 = 0, r8 = 0, r9 = 0, r10 = 0, r11 = 0, r12 = 0, r13 = 0, r14 = 0, r15 = 0, r16 = 0, r17 = 0, r18 = 0, r19 = 0;
                float f0 = 0.0f, f1 = 0.0f, f2 = 0.0f, f3 = 0.0f, f4 = 0.0f, f5 = 0.0f, f6 = 0.0f, f7 = 0.0f, f8 = 0.0f, f9 = 0.0f, f10 = 0.0f, f11 = 0.0f;
                r1 = H;
                r2 = W;
                r3 = blk_x;
                r4 = bdim_x;
                r5 = tid_x;
                r6 = (r3) * (r4) + (r5);
                r7 = blk_y;
                r8 = bdim_y;
                r9 = tid_y;
                r10 = (r7) * (r8) + (r9);
                p1 = ((r6) >= (r2)) ? 1 : 0;
                if (p1) goto L_L_EXIT;
                p2 = ((r10) >= (r1)) ? 1 : 0;
                if (p2) goto L_L_EXIT;
                r11 = (r10) - (1);
                r11 = ((r11) > (0)) ? (r11) : (0);
                r12 = (r10) + (1);
                r13 = (r1) - (1);
                r12 = ((r12) < (r13)) ? (r12) : (r13);
                r14 = (r6) - (1);
                r14 = ((r14) > (0)) ? (r14) : (0);
                r15 = (r6) + (1);
                r16 = (r2) - (1);
                r15 = ((r15) < (r16)) ? (r15) : (r16);
                r17 = (r10) * (r2) + (r6);
                f1 = in[(size_t)(r17)];
                r18 = (r11) * (r2) + (r6);
                f2 = in[(size_t)(r18)];
                r18 = (r12) * (r2) + (r6);
                f3 = in[(size_t)(r18)];
                r18 = (r10) * (r2) + (r14);
                f4 = in[(size_t)(r18)];
                r18 = (r10) * (r2) + (r15);
                f5 = in[(size_t)(r18)];
                f6 = (f2) + (f3);
                f7 = (f4) + (f5);
                f6 = (f6) + (f7);
                f8 = 0.125f;
                f9 = 0.5f;
                f10 = (f1) * (f9);
                f11 = fmaf(f6, f8, f10);
                out[(size_t)(r17)] = f11;
            L_L_EXIT: ;
                goto LEO_THREAD_END;
            LEO_THREAD_END: ;
            }
        }
    }
}
