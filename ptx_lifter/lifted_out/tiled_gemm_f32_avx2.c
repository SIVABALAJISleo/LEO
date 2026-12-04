/* Auto-lowered from PTX 8.4 (sm_89) SSA Graph -> C99 + OpenMP */
#include <math.h>
#include <stdint.h>
#include <stddef.h>
#ifdef _WIN32
#define PT_API __declspec(dllexport)
#else
#define PT_API
#endif
PT_API void tiled_gemm_f32_cpu(
    const float* A,
    const float* B,
    float* C,
    uint32_t M,
    uint32_t K,
    uint32_t N,
    uint32_t grid_x,
    uint32_t grid_y,
    uint32_t bdim_x_in,
    uint32_t bdim_y_in
) {
    const int bdim_x = (int)bdim_x_in;
    const int bdim_y = (int)bdim_y_in;
    const uint64_t total_blocks = (uint64_t)grid_x * (uint64_t)grid_y;
    #ifdef _OPENMP
    #pragma omp parallel for schedule(static)
    #endif
    for (int64_t blk_lin = 0; blk_lin < (int64_t)total_blocks; ++blk_lin) {
        const int blk_x = (int)(blk_lin % (int64_t)grid_x);
        const int blk_y = (int)(blk_lin / (int64_t)grid_x);
        float tile_a[256];
        float tile_b[256];
        int r_regs[16][16][32]; float f_regs[16][16][16]; int p_regs[16][16][8];
        for (int ty=0;ty<bdim_y;++ty) for (int tx=0;tx<bdim_x;++tx) { for(int i=0;i<32;++i) r_regs[ty][tx][i]=0; for(int i=0;i<16;++i) f_regs[ty][tx][i]=0.0f; for(int i=0;i<8;++i) p_regs[ty][tx][i]=0; }
        for (int tid_y=0; tid_y<bdim_y; ++tid_y) for (int tid_x=0; tid_x<bdim_x; ++tid_x) {
                r_regs[tid_y][tid_x][1] = M;
                r_regs[tid_y][tid_x][2] = K;
                r_regs[tid_y][tid_x][3] = N;
                r_regs[tid_y][tid_x][4] = blk_x;
                r_regs[tid_y][tid_x][5] = blk_y;
                r_regs[tid_y][tid_x][6] = tid_x;
                r_regs[tid_y][tid_x][7] = tid_y;
                r_regs[tid_y][tid_x][8] = bdim_x;
                r_regs[tid_y][tid_x][9] = bdim_y;
                r_regs[tid_y][tid_x][10] = (r_regs[tid_y][tid_x][4]) * (r_regs[tid_y][tid_x][8]) + (r_regs[tid_y][tid_x][6]);
                r_regs[tid_y][tid_x][11] = (r_regs[tid_y][tid_x][5]) * (r_regs[tid_y][tid_x][9]) + (r_regs[tid_y][tid_x][7]);
                r_regs[tid_y][tid_x][12] = (r_regs[tid_y][tid_x][7]) * (16) + (r_regs[tid_y][tid_x][6]);
                f_regs[tid_y][tid_x][1] = 0.0f;
                r_regs[tid_y][tid_x][13] = 0;
        }
        L_L_TILE_LOOP: ;
        for (int tid_y=0; tid_y<bdim_y; ++tid_y) for (int tid_x=0; tid_x<bdim_x; ++tid_x) {
                p_regs[tid_y][tid_x][1] = ((r_regs[tid_y][tid_x][13]) >= (r_regs[tid_y][tid_x][2])) ? 1 : 0;
        }
        { const int tid_x = 0, tid_y = 0; if (p_regs[tid_y][tid_x][1]) goto L_L_TILE_DONE; }
        for (int tid_y=0; tid_y<bdim_y; ++tid_y) for (int tid_x=0; tid_x<bdim_x; ++tid_x) {
                r_regs[tid_y][tid_x][14] = (r_regs[tid_y][tid_x][13]) + (r_regs[tid_y][tid_x][6]);
                p_regs[tid_y][tid_x][2] = ((r_regs[tid_y][tid_x][11]) < (r_regs[tid_y][tid_x][1])) ? 1 : 0;
                p_regs[tid_y][tid_x][3] = ((r_regs[tid_y][tid_x][14]) < (r_regs[tid_y][tid_x][2])) ? 1 : 0;
                p_regs[tid_y][tid_x][2] = (p_regs[tid_y][tid_x][2]) & (p_regs[tid_y][tid_x][3]);
                f_regs[tid_y][tid_x][2] = 0.0f;
                if (p_regs[tid_y][tid_x][2]) r_regs[tid_y][tid_x][15] = (r_regs[tid_y][tid_x][11]) * (r_regs[tid_y][tid_x][2]) + (r_regs[tid_y][tid_x][14]);
                if (p_regs[tid_y][tid_x][2]) f_regs[tid_y][tid_x][2] = A[(size_t)(r_regs[tid_y][tid_x][15])];
                r_regs[tid_y][tid_x][16] = (r_regs[tid_y][tid_x][12]) * (4);
                tile_a[(r_regs[tid_y][tid_x][12])] = f_regs[tid_y][tid_x][2];
                r_regs[tid_y][tid_x][17] = (r_regs[tid_y][tid_x][13]) + (r_regs[tid_y][tid_x][7]);
                p_regs[tid_y][tid_x][4] = ((r_regs[tid_y][tid_x][17]) < (r_regs[tid_y][tid_x][2])) ? 1 : 0;
                p_regs[tid_y][tid_x][5] = ((r_regs[tid_y][tid_x][10]) < (r_regs[tid_y][tid_x][3])) ? 1 : 0;
                p_regs[tid_y][tid_x][4] = (p_regs[tid_y][tid_x][4]) & (p_regs[tid_y][tid_x][5]);
                f_regs[tid_y][tid_x][3] = 0.0f;
                if (p_regs[tid_y][tid_x][4]) r_regs[tid_y][tid_x][18] = (r_regs[tid_y][tid_x][17]) * (r_regs[tid_y][tid_x][3]) + (r_regs[tid_y][tid_x][10]);
                if (p_regs[tid_y][tid_x][4]) f_regs[tid_y][tid_x][3] = B[(size_t)(r_regs[tid_y][tid_x][18])];
                tile_b[(r_regs[tid_y][tid_x][12])] = f_regs[tid_y][tid_x][3];
        }
        for (int tid_y=0; tid_y<bdim_y; ++tid_y) for (int tid_x=0; tid_x<bdim_x; ++tid_x) {
                r_regs[tid_y][tid_x][19] = 0;
        }
        L_L_INNER_K: ;
        for (int tid_y=0; tid_y<bdim_y; ++tid_y) for (int tid_x=0; tid_x<bdim_x; ++tid_x) {
                p_regs[tid_y][tid_x][2] = ((r_regs[tid_y][tid_x][19]) >= (16)) ? 1 : 0;
        }
        { const int tid_x = 0, tid_y = 0; if (p_regs[tid_y][tid_x][2]) goto L_L_INNER_DONE; }
        for (int tid_y=0; tid_y<bdim_y; ++tid_y) for (int tid_x=0; tid_x<bdim_x; ++tid_x) {
                r_regs[tid_y][tid_x][20] = (r_regs[tid_y][tid_x][7]) * (16) + (r_regs[tid_y][tid_x][19]);
                r_regs[tid_y][tid_x][21] = (r_regs[tid_y][tid_x][20]) * (4);
                f_regs[tid_y][tid_x][4] = tile_a[(r_regs[tid_y][tid_x][20])];
                r_regs[tid_y][tid_x][22] = (r_regs[tid_y][tid_x][19]) * (16) + (r_regs[tid_y][tid_x][6]);
                r_regs[tid_y][tid_x][23] = (r_regs[tid_y][tid_x][22]) * (4);
                f_regs[tid_y][tid_x][5] = tile_b[(r_regs[tid_y][tid_x][22])];
                f_regs[tid_y][tid_x][1] = fmaf(f_regs[tid_y][tid_x][4], f_regs[tid_y][tid_x][5], f_regs[tid_y][tid_x][1]);
                r_regs[tid_y][tid_x][19] = (r_regs[tid_y][tid_x][19]) + (1);
        }
        { const int tid_x = 0, tid_y = 0; goto L_L_INNER_K; }
        L_L_INNER_DONE: ;
        for (int tid_y=0; tid_y<bdim_y; ++tid_y) for (int tid_x=0; tid_x<bdim_x; ++tid_x) {
                r_regs[tid_y][tid_x][13] = (r_regs[tid_y][tid_x][13]) + (16);
        }
        { const int tid_x = 0, tid_y = 0; goto L_L_TILE_LOOP; }
        L_L_TILE_DONE: ;
        for (int tid_y=0; tid_y<bdim_y; ++tid_y) for (int tid_x=0; tid_x<bdim_x; ++tid_x) {
                p_regs[tid_y][tid_x][2] = ((r_regs[tid_y][tid_x][11]) < (r_regs[tid_y][tid_x][1])) ? 1 : 0;
                p_regs[tid_y][tid_x][3] = ((r_regs[tid_y][tid_x][10]) < (r_regs[tid_y][tid_x][3])) ? 1 : 0;
                p_regs[tid_y][tid_x][2] = (p_regs[tid_y][tid_x][2]) & (p_regs[tid_y][tid_x][3]);
        }
        { const int tid_x = 0, tid_y = 0; if (!p_regs[tid_y][tid_x][2]) goto L_L_EXIT; }
        for (int tid_y=0; tid_y<bdim_y; ++tid_y) for (int tid_x=0; tid_x<bdim_x; ++tid_x) {
                r_regs[tid_y][tid_x][24] = (r_regs[tid_y][tid_x][11]) * (r_regs[tid_y][tid_x][3]) + (r_regs[tid_y][tid_x][10]);
                C[(size_t)(r_regs[tid_y][tid_x][24])] = f_regs[tid_y][tid_x][1];
        }
        L_L_EXIT: ;
        { const int tid_x = 0, tid_y = 0; goto LEO_THREAD_END; }
        L_EXIT: ; LEO_THREAD_END: ;
    }
}
