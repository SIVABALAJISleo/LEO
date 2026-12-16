// =============================================================================
// core/bandwidth_collapse/lut_kernels.c
// Project LEO (HYPER) - Pillar 2: Pure C99 AVX2 VPSHUFB LUT-GEMV, Sparse Tiles,
// Hybrid P-Core Thread Pool, and Entropy-Gated Golomb-Rice Delta Codec.
// =============================================================================

#include "lut_kernels.hpp"

#include <immintrin.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
  #ifndef WIN32_LEAN_AND_MEAN
    #define WIN32_LEAN_AND_MEAN
  #endif
  #include <windows.h>
#else
  #include <pthread.h>
  #include <sched.h>
  #include <unistd.h>
#endif

static int clamp_int(int v, int lo, int hi) {
    return (v < lo) ? lo : ((v > hi) ? hi : v);
}

static void* alloc64(size_t bytes) {
    size_t sz = (bytes + 63U) & ~(size_t)63U;
    if (sz == 0) sz = 64U;
#ifdef _WIN32
    return _aligned_malloc(sz, 64);
#else
    void* p = NULL;
    if (posix_memalign(&p, 64, sz) != 0) return NULL;
    return p;
#endif
}

static void free64(void* p) {
    if (!p) return;
#ifdef _WIN32
    _aligned_free(p);
#else
    free(p);
#endif
}

static uint8_t encode_ternary_pair(int8_t w0, int8_t w1) {
    uint8_t c0 = (w0 == 0) ? 0U : ((w0 > 0) ? 1U : 2U);
    uint8_t c1 = (w1 == 0) ? 0U : ((w1 > 0) ? 1U : 2U);
    return (uint8_t)((c1 << 2) | c0);
}

static float hsum_f32_avx2(__m256 v) {
    __m128 lo = _mm256_castps256_ps128(v);
    __m128 hi = _mm256_extractf128_ps(v, 1);
    __m128 s = _mm_add_ps(lo, hi);
    s = _mm_hadd_ps(s, s);
    s = _mm_hadd_ps(s, s);
    return _mm_cvtss_f32(s);
}

// -----------------------------------------------------------------------------
// Hybrid P-Core Detection & Persistent Win32/POSIX Thread Pool
// -----------------------------------------------------------------------------

typedef struct {
    int pcore_threads;
    uint64_t pcore_mask;
} HostTopology;

static HostTopology detect_pcores(void) {
    HostTopology topo = {4, 0ULL};
#ifdef _WIN32
    DWORD len = 0;
    GetLogicalProcessorInformationEx(RelationProcessorCore, NULL, &len);
    if (len > 0) {
        uint8_t* buf = (uint8_t*)malloc(len);
        if (buf && GetLogicalProcessorInformationEx(
                RelationProcessorCore, (PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX)buf, &len)) {
            uint8_t max_eff = 0;
            DWORD off = 0;
            while (off < len) {
                PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX info =
                    (PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX)(buf + off);
                if (info->Relationship == RelationProcessorCore && info->Processor.EfficiencyClass > max_eff) {
                    max_eff = info->Processor.EfficiencyClass;
                }
                off += info->Size;
            }
            int p_threads = 0;
            uint64_t p_mask = 0ULL;
            off = 0;
            while (off < len) {
                PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX info =
                    (PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX)(buf + off);
                if (info->Relationship == RelationProcessorCore && info->Processor.GroupCount > 0) {
                    uint64_t m = (uint64_t)info->Processor.GroupMask[0].Mask;
                    if (max_eff == 0 || info->Processor.EfficiencyClass == max_eff) {
                        p_mask |= m;
                        uint64_t tmp = m;
                        while (tmp) {
                            p_threads += (int)(tmp & 1ULL);
                            tmp >>= 1;
                        }
                    }
                }
                off += info->Size;
            }
            free(buf);
            if (p_threads > 0) {
                topo.pcore_threads = (p_threads > 16) ? 16 : p_threads;
                topo.pcore_mask = p_mask;
                return topo;
            }
        } else if (buf) {
            free(buf);
        }
    }
    SYSTEM_INFO si;
    GetSystemInfo(&si);
    topo.pcore_threads = (si.dwNumberOfProcessors > 8) ? 8 : (int)si.dwNumberOfProcessors;
#else
    long n = sysconf(_SC_NPROCESSORS_ONLN);
    topo.pcore_threads = (n > 0) ? (int)((n > 8) ? 8 : n) : 4;
#endif
    return topo;
}

typedef void (*PoolWorkFn)(void* ctx, size_t begin, size_t end);

#ifdef _WIN32
static CRITICAL_SECTION g_pool_cs;
static CONDITION_VARIABLE g_pool_cv;
static volatile LONG g_pool_init = 0;
static int g_num_threads = 1;
static uint64_t g_pcore_mask = 0ULL;
static volatile uint64_t g_gen = 0ULL;
static volatile LONG g_done_workers = 0;
static PoolWorkFn g_work_fn = NULL;
static void* g_work_ctx = NULL;
static size_t g_total_items = 0;
static size_t g_active_threads = 0;

static DWORD WINAPI pool_worker_proc(LPVOID param) {
    int tid = (int)(intptr_t)param;
    if (g_pcore_mask != 0ULL) {
        SetThreadAffinityMask(GetCurrentThread(), (DWORD_PTR)g_pcore_mask);
    }
    uint64_t local_gen = 0ULL;
    for (;;) {
        EnterCriticalSection(&g_pool_cs);
        while (g_gen == local_gen) {
            SleepConditionVariableCS(&g_pool_cv, &g_pool_cs, INFINITE);
        }
        local_gen = g_gen;
        size_t active = g_active_threads;
        size_t total = g_total_items;
        PoolWorkFn fn = g_work_fn;
        void* ctx = g_work_ctx;
        LeaveCriticalSection(&g_pool_cs);

        if ((size_t)tid < active && fn != NULL) {
            size_t chunk_sz = total / active;
            size_t begin = (size_t)tid * chunk_sz;
            size_t end = ((size_t)tid == active - 1U) ? total : (begin + chunk_sz);
            if (begin < end) {
                fn(ctx, begin, end);
            }
            InterlockedIncrement(&g_done_workers);
        }
    }
    return 0;
}

static void ensure_pool_init(void) {
    if (InterlockedCompareExchange(&g_pool_init, 1, 0) == 0) {
        HostTopology topo = detect_pcores();
        g_num_threads = (topo.pcore_threads > 1) ? topo.pcore_threads : 1;
        g_pcore_mask = topo.pcore_mask;
        InitializeCriticalSection(&g_pool_cs);
        InitializeConditionVariable(&g_pool_cv);
        for (int tid = 1; tid < g_num_threads; ++tid) {
            CreateThread(NULL, 0, pool_worker_proc, (LPVOID)(intptr_t)tid, 0, NULL);
        }
        InterlockedExchange(&g_pool_init, 2);
    } else {
        while (InterlockedCompareExchange(&g_pool_init, 2, 2) != 2) {
            SwitchToThread();
        }
    }
}

static void parallel_for_pcores(size_t total_items, PoolWorkFn fn, void* ctx) {
    ensure_pool_init();
    if (total_items == 0) return;
    if (g_num_threads <= 1 || total_items == 1) {
        fn(ctx, 0, total_items);
        return;
    }
    size_t active = ((size_t)g_num_threads < total_items) ? (size_t)g_num_threads : total_items;

    EnterCriticalSection(&g_pool_cs);
    g_work_fn = fn;
    g_work_ctx = ctx;
    g_total_items = total_items;
    g_active_threads = active;
    InterlockedExchange(&g_done_workers, 0);
    g_gen++;
    LeaveCriticalSection(&g_pool_cs);
    WakeAllConditionVariable(&g_pool_cv);

    size_t chunk0_end = total_items / active;
    if (chunk0_end > 0) {
        fn(ctx, 0, chunk0_end);
    }
    LONG target = (LONG)(active - 1U);
    while (InterlockedCompareExchange(&g_done_workers, 0, 0) < target) {
        SwitchToThread();
    }
}
#else
static int g_num_threads = 1;
static void ensure_pool_init(void) {
    HostTopology topo = detect_pcores();
    g_num_threads = topo.pcore_threads;
}
static void parallel_for_pcores(size_t total_items, PoolWorkFn fn, void* ctx) {
    fn(ctx, 0, total_items);
}
#endif

LEO_BC_API int leo_bc_get_pcore_count(void) {
    ensure_pool_init();
    return g_num_threads;
}

LEO_BC_API int leo_bc_has_avx2_fma(void) {
#if defined(__AVX2__) && defined(__FMA__)
    return 1;
#else
    return 0;
#endif
}

// -----------------------------------------------------------------------------
// Blocked 32-Row Packing
// -----------------------------------------------------------------------------

LEO_BC_API void leo_bc_pack_ternary_tmac_blocked(
    const int8_t* W_ternary, uint8_t* out_blocked, size_t M, size_t K
) {
    if (!W_ternary || !out_blocked || M == 0 || K == 0) return;
    const size_t M_pad = (M + 31U) & ~(size_t)31U;
    const size_t K_pad = (K + 63U) & ~(size_t)63U;
    const size_t bytes_per_row = K_pad / 4U;
    const size_t n_row_blocks = M_pad / 32U;

    memset(out_blocked, 0, n_row_blocks * bytes_per_row * 32U);
    for (size_t rb = 0; rb < n_row_blocks; ++rb) {
        size_t r_base = rb * 32U;
        uint8_t* blk_dst = out_blocked + rb * (bytes_per_row * 32U);
        for (size_t rr = 0; rr < 32U; ++rr) {
            size_t r = r_base + rr;
            if (r >= M) break;
            const int8_t* src_row = W_ternary + r * K;
            for (size_t bg = 0; bg < bytes_per_row; ++bg) {
                size_t k0 = bg * 4U;
                int8_t w0 = (k0 + 0 < K) ? src_row[k0 + 0] : 0;
                int8_t w1 = (k0 + 1 < K) ? src_row[k0 + 1] : 0;
                int8_t w2 = (k0 + 2 < K) ? src_row[k0 + 2] : 0;
                int8_t w3 = (k0 + 3 < K) ? src_row[k0 + 3] : 0;
                uint8_t nib0 = encode_ternary_pair(w0, w1);
                uint8_t nib1 = encode_ternary_pair(w2, w3);
                blk_dst[bg * 32U + rr] = (uint8_t)((nib1 << 4) | (nib0 & 0x0FU));
            }
        }
    }
}

LEO_BC_API void leo_bc_pack_int4_tmac_blocked(
    const int8_t* W_int4, uint8_t* out_blocked, size_t M, size_t K
) {
    if (!W_int4 || !out_blocked || M == 0 || K == 0) return;
    const size_t M_pad = (M + 31U) & ~(size_t)31U;
    const size_t K_pad = (K + 15U) & ~(size_t)15U;
    const size_t bytes_per_row = K_pad / 2U;
    const size_t n_row_blocks = M_pad / 32U;

    memset(out_blocked, 0x88, n_row_blocks * bytes_per_row * 32U);
    for (size_t rb = 0; rb < n_row_blocks; ++rb) {
        size_t r_base = rb * 32U;
        uint8_t* blk_dst = out_blocked + rb * (bytes_per_row * 32U);
        for (size_t rr = 0; rr < 32U; ++rr) {
            size_t r = r_base + rr;
            if (r >= M) break;
            const int8_t* src_row = W_int4 + r * K;
            for (size_t bg = 0; bg < bytes_per_row; ++bg) {
                size_t k0 = bg * 2U;
                int q0 = (k0 < K) ? clamp_int((int)src_row[k0], -8, 7) : 0;
                int q1 = (k0 + 1 < K) ? clamp_int((int)src_row[k0 + 1], -8, 7) : 0;
                blk_dst[bg * 32U + rr] = (uint8_t)(((uint8_t)(q1 + 8) << 4) | ((uint8_t)(q0 + 8) & 0x0FU));
            }
        }
    }
}

// -----------------------------------------------------------------------------
// Ternary AVX2 VPSHUFB GEMV
// -----------------------------------------------------------------------------

LEO_BC_API void leo_bc_build_ternary_lut_i8(
    const float* x, size_t K, int8_t* lut_out, float* tile_scales_out
) {
    if (!x || !lut_out || !tile_scales_out || K == 0) return;
    static const int8_t dec[4] = {0, 1, -1, 0};
    const size_t K_pad = (K + 63U) & ~(size_t)63U;
    const size_t num_tiles = K_pad / 64U;

    for (size_t t = 0; t < num_tiles; ++t) {
        size_t k_start = t * 64U;
        float max_abs = 0.0f;
        for (size_t j = 0; j < 64U; ++j) {
            size_t idx = k_start + j;
            if (idx < K) {
                float av = fabsf(x[idx]);
                if (av > max_abs) max_abs = av;
            }
        }
        float scale = (max_abs > 1e-8f) ? (max_abs / 63.0f) : 1.0f;
        float inv_scale = 1.0f / scale;
        tile_scales_out[t] = (max_abs > 1e-8f) ? scale : 0.0f;

        int8_t* tile_lut = lut_out + t * 32U * 16U;
        for (size_t g = 0; g < 32U; ++g) {
            size_t k0 = k_start + g * 2U;
            size_t k1 = k0 + 1U;
            int a0 = (k0 < K) ? clamp_int((int)llroundf(x[k0] * inv_scale), -63, 63) : 0;
            int a1 = (k1 < K) ? clamp_int((int)llroundf(x[k1] * inv_scale), -63, 63) : 0;
            int8_t* entry = tile_lut + g * 16U;
            for (int nib = 0; nib < 16; ++nib) {
                int s0 = dec[nib & 3];
                int s1 = dec[(nib >> 2) & 3];
                int v = (s0 == 1 ? a0 : (s0 == -1 ? -a0 : 0)) +
                        (s1 == 1 ? a1 : (s1 == -1 ? -a1 : 0));
                entry[nib] = (int8_t)clamp_int(v, -127, 127);
            }
        }
    }
}

typedef struct {
    const uint8_t* W_blocked;
    const float* row_scales;
    const int8_t* lut_buf;
    const float* tile_scales;
    float* y_out;
    size_t M;
    size_t num_tiles;
    size_t bytes_per_row;
} TernaryWorkerCtx;

static void ternary_gemv_worker(void* raw_ctx, size_t rb_begin, size_t rb_end) {
    const TernaryWorkerCtx* c = (const TernaryWorkerCtx*)raw_ctx;
    const __m256i mask_0f = _mm256_set1_epi8(0x0F);

    for (size_t rb = rb_begin; rb < rb_end; ++rb) {
        const uint8_t* blk = c->W_blocked + rb * (c->bytes_per_row * 32U);
        __m256 acc_f0 = _mm256_setzero_ps();
        __m256 acc_f1 = _mm256_setzero_ps();
        __m256 acc_f2 = _mm256_setzero_ps();
        __m256 acc_f3 = _mm256_setzero_ps();

        for (size_t t = 0; t < c->num_tiles; ++t) {
            float t_scale = c->tile_scales[t];
            if (t_scale == 0.0f) continue;

            const int8_t* tile_lut = c->lut_buf + t * 32U * 16U;
            const uint8_t* tile_w = blk + t * (16U * 32U);
            __m256i acc_lo = _mm256_setzero_si256();
            __m256i acc_hi = _mm256_setzero_si256();

            for (size_t bg = 0; bg < 16U; ++bg) {
                __m256i w_bytes = _mm256_load_si256((const __m256i*)(tile_w + bg * 32U));
                __m256i idx_even = _mm256_and_si256(w_bytes, mask_0f);
                __m256i idx_odd = _mm256_and_si256(_mm256_srli_epi16(w_bytes, 4), mask_0f);

                __m256i v_lut0 = _mm256_broadcastsi128_si256(_mm_load_si128((const __m128i*)(tile_lut + (2U * bg) * 16U)));
                __m256i v_lut1 = _mm256_broadcastsi128_si256(_mm_load_si128((const __m128i*)(tile_lut + (2U * bg + 1U) * 16U)));

                __m256i res0 = _mm256_shuffle_epi8(v_lut0, idx_even);
                __m256i res1 = _mm256_shuffle_epi8(v_lut1, idx_odd);

                acc_lo = _mm256_add_epi16(acc_lo, _mm256_add_epi16(
                    _mm256_cvtepi8_epi16(_mm256_castsi256_si128(res0)),
                    _mm256_cvtepi8_epi16(_mm256_castsi256_si128(res1))));
                acc_hi = _mm256_add_epi16(acc_hi, _mm256_add_epi16(
                    _mm256_cvtepi8_epi16(_mm256_extracti128_si256(res0, 1)),
                    _mm256_cvtepi8_epi16(_mm256_extracti128_si256(res1, 1))));
            }

            __m256 vscale = _mm256_set1_ps(t_scale);
            acc_f0 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(_mm256_cvtepi16_epi32(_mm256_castsi256_si128(acc_lo))), vscale, acc_f0);
            acc_f1 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(_mm256_cvtepi16_epi32(_mm256_extracti128_si256(acc_lo, 1))), vscale, acc_f1);
            acc_f2 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(_mm256_cvtepi16_epi32(_mm256_castsi256_si128(acc_hi))), vscale, acc_f2);
            acc_f3 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(_mm256_cvtepi16_epi32(_mm256_extracti128_si256(acc_hi, 1))), vscale, acc_f3);
        }

        size_t r_base = rb * 32U;
        if (r_base + 32U <= c->M) {
            _mm256_storeu_ps(c->y_out + r_base + 0,  _mm256_mul_ps(acc_f0, _mm256_loadu_ps(c->row_scales + r_base + 0)));
            _mm256_storeu_ps(c->y_out + r_base + 8,  _mm256_mul_ps(acc_f1, _mm256_loadu_ps(c->row_scales + r_base + 8)));
            _mm256_storeu_ps(c->y_out + r_base + 16, _mm256_mul_ps(acc_f2, _mm256_loadu_ps(c->row_scales + r_base + 16)));
            _mm256_storeu_ps(c->y_out + r_base + 24, _mm256_mul_ps(acc_f3, _mm256_loadu_ps(c->row_scales + r_base + 24)));
        } else {
            __attribute__((aligned(32))) float tmp[32];
            _mm256_store_ps(tmp + 0, acc_f0);
            _mm256_store_ps(tmp + 8, acc_f1);
            _mm256_store_ps(tmp + 16, acc_f2);
            _mm256_store_ps(tmp + 24, acc_f3);
            for (size_t rr = 0; rr < 32U && (r_base + rr) < c->M; ++rr) {
                c->y_out[r_base + rr] = tmp[rr] * c->row_scales[r_base + rr];
            }
        }
    }
}

LEO_BC_API void leo_bc_vpshufb_ternary_gemv(
    const uint8_t* W_blocked, const float* row_scales, const float* x,
    float* y_out, size_t M, size_t K
) {
    if (!W_blocked || !row_scales || !x || !y_out || M == 0 || K == 0) return;
    const size_t M_pad = (M + 31U) & ~(size_t)31U;
    const size_t K_pad = (K + 63U) & ~(size_t)63U;
    const size_t num_tiles = K_pad / 64U;
    const size_t bytes_per_row = K_pad / 4U;
    const size_t n_row_blocks = M_pad / 32U;

    int8_t* lut_buf = (int8_t*)alloc64(num_tiles * 32U * 16U);
    float* tile_scales = (float*)alloc64(num_tiles * sizeof(float));
    if (!lut_buf || !tile_scales) { free64(lut_buf); free64(tile_scales); return; }

    leo_bc_build_ternary_lut_i8(x, K, lut_buf, tile_scales);
    TernaryWorkerCtx ctx = {W_blocked, row_scales, lut_buf, tile_scales, y_out, M, num_tiles, bytes_per_row};
    if (M * K >= 131072U && n_row_blocks >= 4U) {
        parallel_for_pcores(n_row_blocks, ternary_gemv_worker, &ctx);
    } else {
        ternary_gemv_worker(&ctx, 0, n_row_blocks);
    }
    free64(lut_buf);
    free64(tile_scales);
}

// -----------------------------------------------------------------------------
// INT4 Split-Byte AVX2 VPSHUFB GEMV
// -----------------------------------------------------------------------------

typedef struct {
    const uint8_t* W_blocked;
    const float* row_scales;
    const uint8_t* lut_lo;
    const uint8_t* lut_hi;
    const float* tile_scales;
    float* y_out;
    size_t M;
    size_t num_tiles;
    size_t bytes_per_row;
} Int4WorkerCtx;

static void int4_gemv_worker(void* raw_ctx, size_t rb_begin, size_t rb_end) {
    const Int4WorkerCtx* c = (const Int4WorkerCtx*)raw_ctx;
    const __m256i mask_0f = _mm256_set1_epi8(0x0F);

    for (size_t rb = rb_begin; rb < rb_end; ++rb) {
        const uint8_t* blk = c->W_blocked + rb * (c->bytes_per_row * 32U);
        __m256 acc_f0 = _mm256_setzero_ps();
        __m256 acc_f1 = _mm256_setzero_ps();
        __m256 acc_f2 = _mm256_setzero_ps();
        __m256 acc_f3 = _mm256_setzero_ps();

        for (size_t t = 0; t < c->num_tiles; ++t) {
            float t_scale = c->tile_scales[t];
            if (t_scale == 0.0f) continue;

            const uint8_t* t_lo = c->lut_lo + t * 16U * 16U;
            const uint8_t* t_hi = c->lut_hi + t * 16U * 16U;
            const uint8_t* tile_w = blk + t * (8U * 32U);

            __m256i acc_p0 = _mm256_setzero_si256();
            __m256i acc_p1 = _mm256_setzero_si256();

            for (size_t bg = 0; bg < 8U; ++bg) {
                __m256i w_bytes = _mm256_load_si256((const __m256i*)(tile_w + bg * 32U));
                __m256i idx0 = _mm256_and_si256(w_bytes, mask_0f);
                __m256i idx1 = _mm256_and_si256(_mm256_srli_epi16(w_bytes, 4), mask_0f);

                size_t c0 = 2U * bg;
                size_t c1 = 2U * bg + 1U;

                __m256i v0_lo = _mm256_shuffle_epi8(_mm256_broadcastsi128_si256(_mm_load_si128((const __m128i*)(t_lo + c0 * 16U))), idx0);
                __m256i v0_hi = _mm256_shuffle_epi8(_mm256_broadcastsi128_si256(_mm_load_si128((const __m128i*)(t_hi + c0 * 16U))), idx0);
                __m256i v1_lo = _mm256_shuffle_epi8(_mm256_broadcastsi128_si256(_mm_load_si128((const __m128i*)(t_lo + c1 * 16U))), idx1);
                __m256i v1_hi = _mm256_shuffle_epi8(_mm256_broadcastsi128_si256(_mm_load_si128((const __m128i*)(t_hi + c1 * 16U))), idx1);

                acc_p0 = _mm256_add_epi16(acc_p0, _mm256_add_epi16(_mm256_unpacklo_epi8(v0_lo, v0_hi), _mm256_unpacklo_epi8(v1_lo, v1_hi)));
                acc_p1 = _mm256_add_epi16(acc_p1, _mm256_add_epi16(_mm256_unpackhi_epi8(v0_lo, v0_hi), _mm256_unpackhi_epi8(v1_lo, v1_hi)));
            }

            __m256 vscale = _mm256_set1_ps(t_scale);
            acc_f0 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(_mm256_cvtepi16_epi32(_mm256_castsi256_si128(acc_p0))), vscale, acc_f0);
            acc_f1 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(_mm256_cvtepi16_epi32(_mm256_castsi256_si128(acc_p1))), vscale, acc_f1);
            acc_f2 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(_mm256_cvtepi16_epi32(_mm256_extracti128_si256(acc_p0, 1))), vscale, acc_f2);
            acc_f3 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(_mm256_cvtepi16_epi32(_mm256_extracti128_si256(acc_p1, 1))), vscale, acc_f3);
        }

        size_t r_base = rb * 32U;
        if (r_base + 32U <= c->M) {
            _mm256_storeu_ps(c->y_out + r_base + 0,  _mm256_mul_ps(acc_f0, _mm256_loadu_ps(c->row_scales + r_base + 0)));
            _mm256_storeu_ps(c->y_out + r_base + 8,  _mm256_mul_ps(acc_f1, _mm256_loadu_ps(c->row_scales + r_base + 8)));
            _mm256_storeu_ps(c->y_out + r_base + 16, _mm256_mul_ps(acc_f2, _mm256_loadu_ps(c->row_scales + r_base + 16)));
            _mm256_storeu_ps(c->y_out + r_base + 24, _mm256_mul_ps(acc_f3, _mm256_loadu_ps(c->row_scales + r_base + 24)));
        } else {
            __attribute__((aligned(32))) float tmp[32];
            _mm256_store_ps(tmp + 0, acc_f0);
            _mm256_store_ps(tmp + 8, acc_f1);
            _mm256_store_ps(tmp + 16, acc_f2);
            _mm256_store_ps(tmp + 24, acc_f3);
            for (size_t rr = 0; rr < 32U && (r_base + rr) < c->M; ++rr) {
                c->y_out[r_base + rr] = tmp[rr] * c->row_scales[r_base + rr];
            }
        }
    }
}

LEO_BC_API void leo_bc_vpshufb_int4_gemv(
    const uint8_t* W_int4_blocked, const float* row_scales, const float* x,
    float* y_out, size_t M, size_t K
) {
    if (!W_int4_blocked || !row_scales || !x || !y_out || M == 0 || K == 0) return;
    const size_t M_pad = (M + 31U) & ~(size_t)31U;
    const size_t K_pad = (K + 15U) & ~(size_t)15U;
    const size_t num_tiles = K_pad / 16U;
    const size_t bytes_per_row = K_pad / 2U;
    const size_t n_row_blocks = M_pad / 32U;

    uint8_t* lut_lo = (uint8_t*)alloc64(num_tiles * 16U * 16U);
    uint8_t* lut_hi = (uint8_t*)alloc64(num_tiles * 16U * 16U);
    float* tile_scales = (float*)alloc64(num_tiles * sizeof(float));
    if (!lut_lo || !lut_hi || !tile_scales) { free64(lut_lo); free64(lut_hi); free64(tile_scales); return; }

    for (size_t t = 0; t < num_tiles; ++t) {
        size_t k_start = t * 16U;
        float max_abs = 0.0f;
        for (size_t j = 0; j < 16U; ++j) {
            size_t idx = k_start + j;
            if (idx < K) {
                float av = fabsf(x[idx]);
                if (av > max_abs) max_abs = av;
            }
        }
        float scale = (max_abs > 1e-8f) ? (max_abs / 255.0f) : 1.0f;
        float inv_scale = 1.0f / scale;
        tile_scales[t] = (max_abs > 1e-8f) ? scale : 0.0f;

        for (size_t j = 0; j < 16U; ++j) {
            size_t k_idx = k_start + j;
            int a = (k_idx < K) ? clamp_int((int)llroundf(x[k_idx] * inv_scale), -255, 255) : 0;
            uint8_t* e_lo = lut_lo + (t * 16U + j) * 16U;
            uint8_t* e_hi = lut_hi + (t * 16U + j) * 16U;
            int cur = -8 * a;
            for (int u = 0; u < 16; ++u) {
                uint16_t u16 = (uint16_t)(int16_t)cur;
                e_lo[u] = (uint8_t)(u16 & 0xFFU);
                e_hi[u] = (uint8_t)((u16 >> 8) & 0xFFU);
                cur += a;
            }
        }
    }

    Int4WorkerCtx ctx = {W_int4_blocked, row_scales, lut_lo, lut_hi, tile_scales, y_out, M, num_tiles, bytes_per_row};
    if (M * K >= 131072U && n_row_blocks >= 4U) {
        parallel_for_pcores(n_row_blocks, int4_gemv_worker, &ctx);
    } else {
        int4_gemv_worker(&ctx, 0, n_row_blocks);
    }

    free64(lut_lo);
    free64(lut_hi);
    free64(tile_scales);
}

// -----------------------------------------------------------------------------
// Sparse Tile GEMV & Shannon Entropy + Golomb-Rice Codec
// -----------------------------------------------------------------------------

LEO_BC_API size_t leo_bc_sparse_tile_gemv_f32(
    const float* W, const float* x, float* y_out, size_t M, size_t K, float zero_threshold
) {
    if (!W || !x || !y_out || M == 0 || K == 0) return 0;
    const size_t tile_k = 64U;
    const size_t num_tiles = (K + tile_k - 1U) / tile_k;
    size_t* active_tiles = (size_t*)malloc(num_tiles * sizeof(size_t));
    if (!active_tiles) return 0;
    size_t active_cnt = 0;

    const __m256 sign_mask = _mm256_set1_ps(-0.0f);
    for (size_t t = 0; t < num_tiles; ++t) {
        size_t start = t * tile_k;
        size_t end = (start + tile_k < K) ? (start + tile_k) : K;
        __m256 vmax = _mm256_setzero_ps();
        size_t k = start;
        for (; k + 8U <= end; k += 8U) {
            vmax = _mm256_max_ps(vmax, _mm256_andnot_ps(sign_mask, _mm256_loadu_ps(x + k)));
        }
        __attribute__((aligned(32))) float buf[8];
        _mm256_store_ps(buf, vmax);
        float peak = 0.0f;
        for (int i = 0; i < 8; ++i) if (buf[i] > peak) peak = buf[i];
        for (; k < end; ++k) {
            float av = fabsf(x[k]);
            if (av > peak) peak = av;
        }
        if (peak > zero_threshold) active_tiles[active_cnt++] = t;
    }

    if (active_cnt == 0) {
        memset(y_out, 0, M * sizeof(float));
        free(active_tiles);
        return num_tiles;
    }

    for (size_t r = 0; r < M; ++r) {
        const float* w_row = W + r * K;
        __m256 vacc = _mm256_setzero_ps();
        float scalar_tail = 0.0f;
        for (size_t ti = 0; ti < active_cnt; ++ti) {
            size_t start = active_tiles[ti] * tile_k;
            size_t end = (start + tile_k < K) ? (start + tile_k) : K;
            size_t k = start;
            for (; k + 8U <= end; k += 8U) {
                vacc = _mm256_fmadd_ps(_mm256_loadu_ps(w_row + k), _mm256_loadu_ps(x + k), vacc);
            }
            for (; k < end; ++k) scalar_tail += w_row[k] * x[k];
        }
        y_out[r] = hsum_f32_avx2(vacc) + scalar_tail;
    }
    free(active_tiles);
    return num_tiles - active_cnt;
}

LEO_BC_API float leo_bc_shannon_entropy(const uint8_t* data, size_t nbytes) {
    if (!data || nbytes == 0) return 0.0f;
    size_t sample = (nbytes < 4096U) ? nbytes : 4096U;
    uint32_t counts[256] = {0};
    for (size_t i = 0; i < sample; ++i) counts[data[i]]++;
    double h = 0.0;
    double inv_n = 1.0 / (double)sample;
    for (int b = 0; b < 256; ++b) {
        if (counts[b] > 0) {
            double p = (double)counts[b] * inv_n;
            h -= p * log2(p);
        }
    }
    float out = (float)(h / 8.0);
    return (out < 0.0f) ? 0.0f : ((out > 1.0f) ? 1.0f : out);
}

typedef struct {
    uint8_t* buf;
    size_t cap;
    size_t byte_pos;
    uint64_t bit_accum;
    int bit_count;
} BitWriter;

static int bw_push_bits(BitWriter* bw, uint32_t val, int nbits) {
    bw->bit_accum |= ((uint64_t)val << bw->bit_count);
    bw->bit_count += nbits;
    while (bw->bit_count >= 8) {
        if (bw->byte_pos >= bw->cap) return 0;
        bw->buf[bw->byte_pos++] = (uint8_t)(bw->bit_accum & 0xFFU);
        bw->bit_accum >>= 8;
        bw->bit_count -= 8;
    }
    return 1;
}

static int bw_push_unary_zeros(BitWriter* bw, uint32_t q) {
    while (q >= 24U) {
        if (!bw_push_bits(bw, 0U, 24)) return 0;
        q -= 24U;
    }
    if (q > 0U && !bw_push_bits(bw, 0U, (int)q)) return 0;
    return bw_push_bits(bw, 1U, 1);
}

static int bw_flush(BitWriter* bw) {
    if (bw->bit_count > 0) {
        if (bw->byte_pos >= bw->cap) return 0;
        bw->buf[bw->byte_pos++] = (uint8_t)(bw->bit_accum & 0xFFU);
        bw->bit_accum = 0ULL;
        bw->bit_count = 0;
    }
    return 1;
}

typedef struct {
    const uint8_t* buf;
    size_t size;
    size_t byte_pos;
    uint64_t bit_accum;
    int bit_count;
} BitReader;

static void br_refill(BitReader* br) {
    while (br->bit_count <= 48 && br->byte_pos < br->size) {
        br->bit_accum |= ((uint64_t)br->buf[br->byte_pos++] << br->bit_count);
        br->bit_count += 8;
    }
}

static uint32_t br_read_unary_zeros(BitReader* br) {
    uint32_t q = 0;
    for (;;) {
        br_refill(br);
        if (br->bit_count == 0) return q;
        uint32_t bit = (uint32_t)(br->bit_accum & 1ULL);
        br->bit_accum >>= 1;
        br->bit_count--;
        if (bit == 1U) return q;
        q++;
    }
}

static uint32_t br_read_bits(BitReader* br, int nbits) {
    if (nbits == 0) return 0;
    br_refill(br);
    uint32_t val = (uint32_t)(br->bit_accum & ((1ULL << nbits) - 1ULL));
    br->bit_accum >>= nbits;
    br->bit_count -= nbits;
    return val;
}

LEO_BC_API int leo_bc_delta_encode_i16(
    const int16_t* input, size_t count, float entropy_threshold,
    uint8_t* out_buf, size_t out_capacity, size_t* out_size, int* out_codec_mode
) {
    if (!input || !out_buf || !out_size || !out_codec_mode || count == 0) return -1;
    const size_t raw_bytes = count * sizeof(int16_t);
    const size_t hdr_bytes = 12U;

    float h_raw = leo_bc_shannon_entropy((const uint8_t*)input, raw_bytes);
    uint16_t* zz = (uint16_t*)malloc(count * sizeof(uint16_t));
    if (!zz) return -2;

    uint64_t zz_sum = 0;
    int32_t prev = 0;
    int overflow_flag = 0;
    for (size_t i = 0; i < count; ++i) {
        int32_t cur = (int32_t)input[i];
        int32_t diff = cur - prev;
        prev = cur;
        uint32_t u = ((uint32_t)diff << 1) ^ (uint32_t)(diff >> 31);
        if (u > 0xFFFFU) { overflow_flag = 1; break; }
        zz[i] = (uint16_t)(u & 0xFFFFU);
        zz_sum += zz[i];
    }

    float h_res = overflow_flag ? 1.0f : leo_bc_shannon_entropy((const uint8_t*)zz, raw_bytes);
    float min_h = (h_raw < h_res) ? h_raw : h_res;

    if (overflow_flag || min_h > entropy_threshold || out_capacity <= hdr_bytes) {
        free(zz);
        if (out_capacity < hdr_bytes + raw_bytes) return -3;
        out_buf[0] = 0U; out_buf[1] = 0U; out_buf[2] = 0U; out_buf[3] = 0U;
        uint64_t c64 = (uint64_t)count;
        memcpy(out_buf + 4, &c64, 8);
        memcpy(out_buf + hdr_bytes, input, raw_bytes);
        *out_size = hdr_bytes + raw_bytes;
        *out_codec_mode = 0;
        return 0;
    }

    double mean_u = (double)zz_sum / (double)count;
    int k = 0;
    while (k < 13 && (1ULL << k) < (uint64_t)(mean_u * 0.69)) k++;

    out_buf[0] = 1U; out_buf[1] = (uint8_t)k; out_buf[2] = 0U; out_buf[3] = 0U;
    uint64_t c64 = (uint64_t)count;
    memcpy(out_buf + 4, &c64, 8);

    size_t max_comp = (out_capacity - hdr_bytes < raw_bytes) ? (out_capacity - hdr_bytes) : raw_bytes;
    BitWriter bw = {out_buf + hdr_bytes, max_comp, 0U, 0ULL, 0};
    const uint32_t r_mask = (1U << k) - 1U;

    int ok = 1;
    for (size_t i = 0; i < count; ++i) {
        uint32_t u = zz[i];
        if (!bw_push_unary_zeros(&bw, u >> k) || !bw_push_bits(&bw, u & r_mask, k)) {
            ok = 0; break;
        }
    }
    if (ok) ok = bw_flush(&bw);
    free(zz);

    size_t total_len = hdr_bytes + bw.byte_pos;
    if (!ok || total_len >= (size_t)(0.96 * (double)raw_bytes)) {
        if (out_capacity < hdr_bytes + raw_bytes) return -3;
        out_buf[0] = 0U; out_buf[1] = 0U; out_buf[2] = 0U; out_buf[3] = 0U;
        memcpy(out_buf + 4, &c64, 8);
        memcpy(out_buf + hdr_bytes, input, raw_bytes);
        *out_size = hdr_bytes + raw_bytes;
        *out_codec_mode = 0;
        return 0;
    }

    *out_size = total_len;
    *out_codec_mode = 1;
    return 0;
}

LEO_BC_API int leo_bc_delta_decode_i16(
    const uint8_t* in_buf, size_t in_size, int16_t* out_buf, size_t expected_count
) {
    const size_t hdr_bytes = 12U;
    if (!in_buf || !out_buf || in_size < hdr_bytes) return -1;
    uint8_t mode = in_buf[0];
    int k = (int)in_buf[1];
    uint64_t count = 0;
    memcpy(&count, in_buf + 4, 8);
    if (count != expected_count) return -2;

    if (mode == 0U) {
        size_t need = expected_count * sizeof(int16_t);
        if (in_size < hdr_bytes + need) return -3;
        memcpy(out_buf, in_buf + hdr_bytes, need);
        return 0;
    }

    BitReader br = {in_buf + hdr_bytes, in_size - hdr_bytes, 0U, 0ULL, 0};
    int32_t prev = 0;
    for (size_t i = 0; i < expected_count; ++i) {
        uint32_t q = br_read_unary_zeros(&br);
        uint32_t r = br_read_bits(&br, k);
        uint32_t u = (q << k) | r;
        int32_t diff = (int32_t)((u >> 1) ^ (~(u & 1U) + 1U));
        int32_t cur = prev + diff;
        prev = cur;
        out_buf[i] = (int16_t)cur;
    }
    return 0;
}
