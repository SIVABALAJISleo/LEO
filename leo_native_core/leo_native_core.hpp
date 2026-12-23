#ifndef LEO_NATIVE_CORE_HPP
#define LEO_NATIVE_CORE_HPP

#include <stdint.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

#define LEO_NATIVE_CORE_ABI_VERSION 1
#define LEO_CORE_TILE_M 512

#if defined(_WIN32) || defined(__CYGWIN__)
  #ifdef LEO_NATIVE_CORE_BUILDING
    #define LEO_CORE_API __declspec(dllexport)
  #else
    #define LEO_CORE_API __declspec(dllimport)
  #endif
#else
  #define LEO_CORE_API __attribute__((visibility("default")))
#endif

/* ISA bitmask returned by leo_core_get_isa_flags() */
#define LEO_ISA_SSE42     (1u << 0)
#define LEO_ISA_POPCNT    (1u << 1)
#define LEO_ISA_AVX2      (1u << 2)
#define LEO_ISA_FMA3      (1u << 3)
#define LEO_ISA_F16C      (1u << 4)
#define LEO_ISA_AVX_VNNI  (1u << 5)
#define LEO_ISA_SHA_NI    (1u << 6)
#define LEO_ISA_AES_NI    (1u << 7)

/* ── ABI & Live Hardware Probing (CPUID) ────────────────────────────────── */
LEO_CORE_API int32_t leo_core_abi_version(void);
LEO_CORE_API uint32_t leo_core_get_isa_flags(void);
LEO_CORE_API int32_t leo_core_get_cpu_brand(char *buf, int32_t buf_len);
LEO_CORE_API int32_t leo_core_get_logical_threads(void);

/* ── Aligned Memory Helpers (64B cache line / 4096B page) ───────────────── */
LEO_CORE_API void *leo_core_alloc_aligned(size_t nbytes, size_t alignment);
LEO_CORE_API void leo_core_free_aligned(void *ptr);

/* ── Pillar 1A: 1.58/2-bit Tile-Major Ternary LUT (VPSHUFB, 0 multipliers) ─ */
LEO_CORE_API int32_t leo_core_pack_ternary_tile_major(
    const int8_t *w_row_major,
    uint8_t *packed_out,
    int32_t M,
    int32_t K
);

LEO_CORE_API int32_t leo_core_ternary_lut_gemv_i16(
    const uint8_t *packed_w,
    const int16_t *x,
    int32_t *out,
    int32_t M,
    int32_t K,
    int32_t accumulate,
    int32_t *active_groups_out,
    int32_t *skipped_groups_out
);

LEO_CORE_API int32_t leo_core_ternary_lut_gemv_f32(
    const uint8_t *packed_w,
    const float *row_scales,
    const float *x,
    float *out,
    int32_t M,
    int32_t K,
    float act_threshold,
    int32_t *active_groups_out,
    int32_t *skipped_groups_out
);

/* Legacy row-major 2-bit ternary GEMV (4 weights/byte, 0..2 -> -1..+1) */
LEO_CORE_API void leo_core_tmac_gemv_2bit_f32(
    const uint8_t *packed_2bit,
    const float *row_scales,
    const float *x,
    float *out,
    int32_t M,
    int32_t K
);

/* ── Pillar 1B: Lossless 1.60 bpw (I1) 5-weight/byte VecLUT (1->16) ─────── */
LEO_CORE_API int32_t leo_core_pack_veclut_160bpw(
    const int8_t *w_row_major,
    uint8_t *codes_out,
    int32_t M,
    int32_t K
);

LEO_CORE_API int32_t leo_core_veclut_build_lut16(
    const int16_t *x_k16,       /* [K, 16] row-major activations */
    int16_t *lut_out,           /* [K/5, 243, 16] */
    int32_t K
);

LEO_CORE_API int32_t leo_core_veclut_1to16_gemm_i32(
    const uint8_t *codes,       /* [M, K/5] in [0..242] */
    const int16_t *lut_tile,    /* [K/5, 243, 16] */
    int32_t *out_i32,           /* [M, 16] */
    int32_t M,
    int32_t n_groups
);

/* ── Pillar 1C: INT8 GEMV (runtime AVX-VNNI vpdpbusd / AVX2 fallback) ───── */
LEO_CORE_API int32_t leo_core_int8_gemv(
    const uint8_t *x_u8,
    const int8_t *w_s8,
    int32_t *y_i32,
    int32_t M,
    int32_t K,
    int32_t *used_vnni_out
);

/* ── Pillar 1D: Binary Hypervector VSA Primitives (AVX2 XOR/POPCNT) ─────── */
LEO_CORE_API void leo_core_vsa_bind_xor(
    const uint64_t *a,
    const uint64_t *b,
    uint64_t *out,
    int64_t num_qwords
);

LEO_CORE_API void leo_core_vsa_permute_rotl(
    const uint64_t *in,
    uint64_t *out,
    int64_t num_qwords,
    int64_t bit_shift
);

LEO_CORE_API uint64_t leo_core_vsa_hamming(
    const uint64_t *a,
    const uint64_t *b,
    int64_t num_qwords
);

LEO_CORE_API int32_t leo_core_vsa_bundle_majority(
    const uint64_t *vectors,    /* [n_vecs, num_qwords] */
    int32_t n_vecs,
    int64_t num_qwords,
    uint64_t *out,
    uint64_t tie_seed
);

LEO_CORE_API int32_t leo_core_vsa_query_top1(
    const uint64_t *query,
    const uint64_t *bank,       /* [n_items, num_qwords] */
    int32_t n_items,
    int64_t num_qwords,
    int32_t *best_idx_out,
    uint64_t *best_dist_out
);

/* ── Pillar 1E: Utility Native Kernels (Entropy, Bilateral, MeZo, FWHT) ─── */
LEO_CORE_API float leo_core_shannon_entropy_bytes(const uint8_t *data, int64_t nbytes);
LEO_CORE_API float leo_core_shannon_entropy_f32(const float *data, int64_t count);

LEO_CORE_API void leo_core_bilateral_3x3_f32(
    const float *in_img,
    float *out_img,
    int32_t height,
    int32_t width,
    float inv_two_sigma2
);

LEO_CORE_API void leo_core_mezo_perturb_f32(
    float *weights,
    int64_t n,
    uint64_t seed,
    float scale
);

LEO_CORE_API int32_t leo_core_fwht_f32(float *data, int64_t n);

/* ── Pillar 4A: Incremental Dirty-DAG Engine (O(Delta) + Symbolic Gate) ─── */
/* op_kind values */
#define LEO_DAG_OP_INPUT           0
#define LEO_DAG_OP_SCALE_BIAS      1
#define LEO_DAG_OP_ADD_REDUCE      2
#define LEO_DAG_OP_AFFINE_BLEND    3
#define LEO_DAG_OP_CLAMP_RELU      4
#define LEO_DAG_OP_CONST_SHORT     5

LEO_CORE_API void *leo_dag_create(int32_t max_nodes, int32_t block_dim);
LEO_CORE_API void leo_dag_destroy(void *handle);

LEO_CORE_API int32_t leo_dag_add_node(
    void *handle,
    int32_t op_kind,
    float param_a,
    float param_b,
    const float *init_data,
    int32_t len
);

LEO_CORE_API int32_t leo_dag_add_edge(void *handle, int32_t src_id, int32_t dst_id);
LEO_CORE_API int32_t leo_dag_finalize(void *handle);

LEO_CORE_API int32_t leo_dag_update_input(
    void *handle,
    int32_t node_id,
    const float *data,
    int32_t len
);

LEO_CORE_API int32_t leo_dag_step_dirty(
    void *handle,
    int32_t *out_nodes_evaluated,
    int32_t *out_nodes_skipped,
    int32_t *out_symbolic_exits
);

LEO_CORE_API int32_t leo_dag_step_full_baseline(
    void *handle,
    int32_t *out_nodes_evaluated
);

LEO_CORE_API int32_t leo_dag_get_node_state(
    void *handle,
    int32_t node_id,
    float *out_buf,
    int32_t len
);

LEO_CORE_API uint64_t leo_dag_get_node_hash(void *handle, int32_t node_id);

/* ── Pillar 4B: Entropy-Gated Lossless Residual Delta Packer ────────────── */
/* mode_out: 0 = RAW_BYPASS (entropy gate or incompressible), 1 = RLE_ZIGZAG_VARINT */
LEO_CORE_API int32_t leo_core_delta_pack_i32(
    const int32_t *curr,
    const int32_t *pred,
    int32_t n,
    float entropy_threshold,
    uint8_t *out_buf,
    int32_t out_cap,
    int32_t *out_bytes,
    int32_t *out_mode,
    float *out_entropy
);

LEO_CORE_API int32_t leo_core_delta_unpack_i32(
    const uint8_t *in_buf,
    int32_t in_bytes,
    const int32_t *pred,
    int32_t n,
    int32_t *out_curr
);

#ifdef __cplusplus
}
#endif

#endif /* LEO_NATIVE_CORE_HPP */
