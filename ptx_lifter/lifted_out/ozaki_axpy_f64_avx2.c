/* Auto-lowered from PTX 8.4 (sm_89) SSA Graph -> C99 + OpenMP */
#include <math.h>
#include <stdint.h>
#include <stddef.h>
#ifdef _WIN32
#define PT_API __declspec(dllexport)
#else
#define PT_API
#endif
PT_API void ozaki_axpy_f64_cpu(
    const double* x,
    double* y,
    double alpha,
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
                double fd0 = 0, fd1 = 0, fd2 = 0, fd3 = 0;
                fd1 = alpha;
                r1 = N;
                r2 = blk_x;
                r3 = bdim_x;
                r4 = tid_x;
                r5 = (r2) * (r3) + (r4);
                p1 = ((r5) >= (r1)) ? 1 : 0;
                if (p1) goto L_L_EXIT;
                fd2 = x[(size_t)(r5)];
                fd3 = y[(size_t)(r5)];
                fd3 = fma(fd1, fd2, fd3);
                y[(size_t)(r5)] = fd3;
            L_L_EXIT: ;
                goto LEO_THREAD_END;
            LEO_THREAD_END: ;
            }
        }
    }
}
