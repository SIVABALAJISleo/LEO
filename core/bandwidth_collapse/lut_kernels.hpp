// =============================================================================
// core/bandwidth_collapse/lut_kernels.hpp
// Project LEO (HYPER) - Pillar 2 Native AVX2 / FMA / VPSHUFB Kernel ABI
// =============================================================================

#ifndef LEO_BANDWIDTH_COLLAPSE_LUT_KERNELS_HPP
#define LEO_BANDWIDTH_COLLAPSE_LUT_KERNELS_HPP

#ifdef __cplusplus
  #include <cstddef>
  #include <cstdint>
#else
  #include <stddef.h>
  #include <stdint.h>
#endif

#ifdef _WIN32
  #define LEO_BC_API __declspec(dllexport)
#else
  #define LEO_BC_API __attribute__((visibility("default")))
#endif

#ifdef __cplusplus
extern "C" {
#endif

// Query physical vs logical topology detected via CPUID/OS APIs
LEO_BC_API int leo_bc_get_pcore_count(void);
LEO_BC_API int leo_bc_has_avx2_fma(void);

// Pack row-major 2-bit ternary weights ({-1,0,+1} -> codes {2,0,1}) into
// 32-row-transposed 64B-aligned T-MAC block layout: [M_pad/32, (K_pad/4), 32]
LEO_BC_API void leo_bc_pack_ternary_tmac_blocked(
    const int8_t* W_ternary,
    uint8_t* out_blocked,
    size_t M,
    size_t K
);

// Pack row-major signed INT4 weights ([-8..7] stored as int8) into
// 32-row-transposed T-MAC block layout: [M_pad/32, (K_pad/2), 32]
LEO_BC_API void leo_bc_pack_int4_tmac_blocked(
    const int8_t* W_int4,
    uint8_t* out_blocked,
    size_t M,
    size_t K
);

// Precompute L1-resident group-pair int8 activation LUT for blocked ternary GEMV
// lut_out size: num_tiles * 32 * 16 bytes; tile_scales size: num_tiles floats (tile=64 weights)
LEO_BC_API void leo_bc_build_ternary_lut_i8(
    const float* x,
    size_t K,
    int8_t* lut_out,
    float* tile_scales_out
);

// Real AVX2 _mm256_shuffle_epi8 (vpshufb) multiply-free ternary GEMV across P-cores
LEO_BC_API void leo_bc_vpshufb_ternary_gemv(
    const uint8_t* W_blocked,
    const float* row_scales,
    const float* x,
    float* y_out,
    size_t M,
    size_t K
);

// Precompute INT4 split-byte int16 LUT (lut_lo + lut_hi) and execute
// high-precision AVX2 _mm256_shuffle_epi8 multiply-free INT4 GEMV across P-cores
LEO_BC_API void leo_bc_vpshufb_int4_gemv(
    const uint8_t* W_int4_blocked,
    const float* row_scales,
    const float* x,
    float* y_out,
    size_t M,
    size_t K
);

// Fast AVX2 FMA sparse-tile GEMV skipping dead x tiles (tile_k = 64)
LEO_BC_API size_t leo_bc_sparse_tile_gemv_f32(
    const float* W,
    const float* x,
    float* y_out,
    size_t M,
    size_t K,
    float zero_threshold
);

// Fast normalized 512-byte Shannon entropy in [0.0, 1.0]
LEO_BC_API float leo_bc_shannon_entropy(const uint8_t* data, size_t nbytes);

// Entropy-gated predictive ZigZag + Golomb-Rice codec on int16 streams (0-error exact)
// Returns 0 on success; *out_codec_mode = 1 (GOLOMB_RICE) or 0 (RAW_PASSTHROUGH)
LEO_BC_API int leo_bc_delta_encode_i16(
    const int16_t* input,
    size_t count,
    float entropy_threshold,
    uint8_t* out_buf,
    size_t out_capacity,
    size_t* out_size,
    int* out_codec_mode
);

LEO_BC_API int leo_bc_delta_decode_i16(
    const uint8_t* in_buf,
    size_t in_size,
    int16_t* out_buf,
    size_t expected_count
);

#ifdef __cplusplus
} // extern "C"
#endif

#endif // LEO_BANDWIDTH_COLLAPSE_LUT_KERNELS_HPP
