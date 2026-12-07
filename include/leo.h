#ifndef LEO_H
#define LEO_H

#include <stdint.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

#define LEO_API_VERSION 1

#if defined(_WIN32) || defined(__CYGWIN__)
  #ifdef LEO_BUILDING_DLL
    #define LEO_API __declspec(dllexport)
  #else
    #define LEO_API __declspec(dllimport)
  #endif
#else
  #define LEO_API __attribute__((visibility("default")))
#endif

/* ABI & Hardware Info */
LEO_API int32_t leo_abi_version(void);
LEO_API uint32_t leo_isa_flags(void); /* bit0=AVX2, bit1=FMA, bit2=F16C, bit3=POPCNT */

/* ZeroBit: AVX2 VPSHUFB ternary {-1,0,+1} GEMV (packed 2-bit weights, 4 per byte) */
LEO_API void leo_zerobit_gemv_i8(
    const uint8_t *w_packed,
    const int8_t *x_i8,
    int32_t *y_i32,
    int32_t rows,
    int32_t cols
);

/* BitPlane: AVX2 VPMADDUBSW coarse pass + F16C exact gather */
LEO_API void leo_bitplane_coarse_i8(
    const int8_t *w_msb,
    const uint8_t *x_u8,
    int32_t *coarse_out,
    int32_t rows,
    int32_t cols
);

LEO_API void leo_bitplane_gather_f16c(
    const uint16_t *w_fp16,
    const float *x_f32,
    const int32_t *active_rows,
    int32_t n_active,
    int32_t cols,
    float *y_f32
);

/* Ozaki BF16: AVX2 VPMADDUBSW slice GEMM */
LEO_API void leo_ozaki_bf16_gemm_f32(
    const uint16_t *A_bf16,
    const uint16_t *B_bf16,
    float *C_f32,
    int32_t M,
    int32_t N,
    int32_t K
);

/* Reservoir: Persistent delta membrane update */
LEO_API int32_t leo_reservoir_delta_membrane_i32(
    const int32_t *prev_state,
    const int32_t *curr_state,
    int32_t *delta_out,
    int32_t n,
    int32_t threshold
);

/* Render: A-Trous 3x3 wavelet denoiser pass */
LEO_API void leo_render_atrous_pass_f32(
    const float *in_rgb,
    float *out_rgb,
    int32_t width,
    int32_t height,
    int32_t step_size
);

/* VGPU: Pure-C99 Two-Tier Semantic Gate
 * Returns 1 for Tier 1 (work-eliminating contract path),
 *         2 for Tier 2 (exact universal fallback path).
 */
LEO_API int32_t leo_vgpu_select_tier(
    int32_t workload_kind,   /* 0=ternary, 1=sparse_fp16, 2=delta_membrane, 3=bvh_cage, 4=qsv_media, 5=dense_fp64, 6=arbitrary_ptx */
    double sparsity_or_coherence,
    int32_t requires_exact_fp64
);

#ifdef __cplusplus
}
#endif

#endif /* LEO_H */
