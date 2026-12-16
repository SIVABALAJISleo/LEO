// =============================================================================
// core/bandwidth_collapse/lut_kernels.cpp
// Project LEO (HYPER) - Pillar 2: Native AVX2 VPSHUFB LUT-GEMV, Sparse Tiles,
// Hybrid P-Core Thread Pool, and Entropy-Gated Golomb-Rice Delta Codec.
// =============================================================================

#include "lut_kernels.hpp"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <condition_variable>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <immintrin.h>
#include <mutex>
#include <thread>
#include <vector>

#ifdef _WIN32
  #ifndef WIN32_LEAN_AND_MEAN
    #define WIN32_LEAN_AND_MEAN
  #endif
  #include <windows.h>
#else
  #include <sched.h>
  #include <unistd.h>
#endif

namespace {

// Dynamically detect hybrid CPU P-core affinity mask and physical P-core thread count
struct HostTopology {
    int pcore_threads;
    uint64_t pcore_mask;
};

HostTopology detect_pcores() {
    HostTopology topo{4, 0ULL};
#ifdef _WIN32
    DWORD len = 0;
    GetLogicalProcessorInformationEx(RelationProcessorCore, nullptr, &len);
    if (len > 0) {
        std::vector<uint8_t> buf(len);
        auto* raw = reinterpret_cast<PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX>(buf.data());
        if (GetLogicalProcessorInformationEx(RelationProcessorCore, raw, &len)) {
            uint8_t max_eff = 0;
            DWORD off = 0;
            while (off < len) {
                auto* info = reinterpret_cast<PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX>(buf.data() + off);
                if (info->Relationship == RelationProcessorCore) {
                    if (info->Processor.EfficiencyClass > max_eff) {
                        max_eff = info->Processor.EfficiencyClass;
                    }
                }
                off += info->Size;
            }
            int p_threads = 0;
            uint64_t p_mask = 0ULL;
            off = 0;
            while (off < len) {
                auto* info = reinterpret_cast<PSYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX>(buf.data() + off);
                if (info->Relationship == RelationProcessorCore && info->Processor.GroupCount > 0) {
                    uint64_t m = static_cast<uint64_t>(info->Processor.GroupMask[0].Mask);
                    if (max_eff == 0 || info->Processor.EfficiencyClass == max_eff) {
                        p_mask |= m;
                        // Count logical bits in this core's mask
                        uint64_t tmp = m;
                        while (tmp) {
                            p_threads += static_cast<int>(tmp & 1ULL);
                            tmp >>= 1;
                        }
                    }
                }
                off += info->Size;
            }
            if (p_threads > 0) {
                topo.pcore_threads = std::min(p_threads, 16);
                topo.pcore_mask = p_mask;
                return topo;
            }
        }
    }
#endif
    unsigned hw = std::thread::hardware_concurrency();
    topo.pcore_threads = (hw > 0) ? static_cast<int>(std::min(hw, 8U)) : 4;
    return topo;
}

inline void pin_thread_to_mask(uint64_t mask) {
    if (mask == 0ULL) return;
#ifdef _WIN32
    SetThreadAffinityMask(GetCurrentThread(), static_cast<DWORD_PTR>(mask));
#elif defined(__linux__)
    cpu_set_t set;
    CPU_ZERO(&set);
    for (int i = 0; i < 64; ++i) {
        if ((mask >> i) & 1ULL) CPU_SET(i, &set);
    }
    sched_setaffinity(0, sizeof(set), &set);
#endif
}

// Persistent P-core thread pool eliminating per-GEMV thread spawn latency
class PcoreThreadPool {
public:
    static PcoreThreadPool& instance() {
        static PcoreThreadPool pool;
        return pool;
    }

    int worker_count() const { return num_threads_; }

    void parallel_for(size_t total_items, const std::function<void(size_t begin, size_t end)>& fn) {
        if (total_items == 0) return;
        if (num_threads_ <= 1 || total_items == 1) {
            fn(0, total_items);
            return;
        }
        size_t active_threads = std::min(static_cast<size_t>(num_threads_), total_items);
        {
            std::lock_guard<std::mutex> lk(mu_);
            task_fn_ = &fn;
            total_items_ = total_items;
            active_workers_ = active_threads;
            completed_workers_.store(0, std::memory_order_relaxed);
            generation_.fetch_add(1, std::memory_order_release);
        }
        cv_work_.notify_all();

        // Calling thread executes chunk 0 cleanly alongside P-core workers
        size_t chunk0_end = total_items / active_threads;
        if (chunk0_end > 0) {
            fn(0, chunk0_end);
        }

        // Wait until all worker chunks finish (hybrid spin then condition wait)
        size_t target_done = active_threads - 1;
        while (completed_workers_.load(std::memory_order_acquire) < target_done) {
            std::this_thread::yield();
        }
    }

    ~PcoreThreadPool() {
        {
            std::lock_guard<std::mutex> lk(mu_);
            stop_ = true;
            generation_.fetch_add(1, std::memory_order_release);
        }
        cv_work_.notify_all();
        for (auto& t : workers_) {
            if (t.joinable()) t.join();
        }
    }

private:
    PcoreThreadPool() {
        HostTopology topo = detect_pcores();
        num_threads_ = std::max(1, topo.pcore_threads);
        uint64_t mask = topo.pcore_mask;
        for (int tid = 1; tid < num_threads_; ++tid) {
            workers_.emplace_back([this, tid, mask]() {
                if (mask != 0ULL) {
                    pin_thread_to_mask(mask);
                }
                uint64_t local_gen = 0;
                while (true) {
                    std::unique_lock<std::mutex> lk(mu_);
                    cv_work_.wait(lk, [&]() {
                        return stop_ || generation_.load(std::memory_order_acquire) != local_gen;
                    });
                    if (stop_) return;
                    local_gen = generation_.load(std::memory_order_acquire);
                    size_t active = active_workers_;
                    size_t total = total_items_;
                    const auto* fn_ptr = task_fn_;
                    lk.unlock();

                    if (static_cast<size_t>(tid) < active && fn_ptr != nullptr) {
                        size_t chunk_sz = total / active;
                        size_t begin = static_cast<size_t>(tid) * chunk_sz;
                        size_t end = (static_cast<size_t>(tid) == active - 1) ? total : (begin + chunk_sz);
                        if (begin < end) {
                            (*fn_ptr)(begin, end);
                        }
                        completed_workers_.fetch_add(1, std::memory_order_release);
                    }
                }
            });
        }
    }

    int num_threads_ = 1;
    std::vector<std::thread> workers_;
    std::mutex mu_;
    std::condition_variable cv_work_;
    std::atomic<uint64_t> generation_{0};
    std::atomic<size_t> completed_workers_{0};
    const std::function<void(size_t, size_t)>* task_fn_ = nullptr;
    size_t total_items_ = 0;
    size_t active_workers_ = 0;
    bool stop_ = false;
};

inline void* alloc64(size_t bytes) {
    size_t sz = (bytes + 63U) & ~size_t(63U);
    if (sz == 0) sz = 64U;
#if defined(_WIN32)
    return _aligned_malloc(sz, 64);
#else
    void* p = nullptr;
    if (posix_memalign(&p, 64, sz) != 0) return nullptr;
    return p;
#endif
}

inline void free64(void* p) {
    if (!p) return;
#if defined(_WIN32)
    _aligned_free(p);
#else
    std::free(p);
#endif
}

inline uint8_t encode_ternary_pair(int8_t w0, int8_t w1) {
    uint8_t c0 = (w0 == 0) ? 0U : ((w0 > 0) ? 1U : 2U);
    uint8_t c1 = (w1 == 0) ? 0U : ((w1 > 0) ? 1U : 2U);
    return static_cast<uint8_t>((c1 << 2) | c0);
}

inline float hsum_f32_avx2(__m256 v) {
    __m128 lo = _mm256_castps256_ps128(v);
    __m128 hi = _mm256_extractf128_ps(v, 1);
    __m128 s = _mm_add_ps(lo, hi);
    s = _mm_hadd_ps(s, s);
    s = _mm_hadd_ps(s, s);
    return _mm_cvtss_f32(s);
}

} // namespace

extern "C" {

LEO_BC_API int leo_bc_get_pcore_count(void) {
    return PcoreThreadPool::instance().worker_count();
}

LEO_BC_API int leo_bc_has_avx2_fma(void) {
#if defined(__AVX2__) && defined(__FMA__)
    return 1;
#elif defined(_MSC_VER)
    return 1;
#else
    return 0;
#endif
}

// -----------------------------------------------------------------------------
// Blocked 32-Row Packing for Coalesced AVX2 VPSHUFB Reads
// -----------------------------------------------------------------------------

LEO_BC_API void leo_bc_pack_ternary_tmac_blocked(
    const int8_t* W_ternary,
    uint8_t* out_blocked,
    size_t M,
    size_t K
) {
    if (!W_ternary || !out_blocked || M == 0 || K == 0) return;

    const size_t M_pad = (M + 31U) & ~size_t(31U);
    const size_t K_pad = (K + 63U) & ~size_t(63U); // Pad to 64-weight L1 tile boundary
    const size_t bytes_per_row = K_pad / 4U;
    const size_t n_row_blocks = M_pad / 32U;

    std::memset(out_blocked, 0, n_row_blocks * bytes_per_row * 32U);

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
                blk_dst[bg * 32U + rr] = static_cast<uint8_t>((nib1 << 4) | (nib0 & 0x0FU));
            }
        }
    }
}

LEO_BC_API void leo_bc_pack_int4_tmac_blocked(
    const int8_t* W_int4,
    uint8_t* out_blocked,
    size_t M,
    size_t K
) {
    if (!W_int4 || !out_blocked || M == 0 || K == 0) return;

    const size_t M_pad = (M + 31U) & ~size_t(31U);
    const size_t K_pad = (K + 15U) & ~size_t(15U); // Tile by 16 weights for 9-bit int16 non-overflow
    const size_t bytes_per_row = K_pad / 2U;
    const size_t n_row_blocks = M_pad / 32U;

    // Code 8 corresponds to integer 0 (q + 8 in [0..15])
    std::memset(out_blocked, 0x88, n_row_blocks * bytes_per_row * 32U);

    for (size_t rb = 0; rb < n_row_blocks; ++rb) {
        size_t r_base = rb * 32U;
        uint8_t* blk_dst = out_blocked + rb * (bytes_per_row * 32U);

        for (size_t rr = 0; rr < 32U; ++rr) {
            size_t r = r_base + rr;
            if (r >= M) break;
            const int8_t* src_row = W_int4 + r * K;

            for (size_t bg = 0; bg < bytes_per_row; ++bg) {
                size_t k0 = bg * 2U;
                int q0 = (k0 < K) ? std::clamp(static_cast<int>(src_row[k0]), -8, 7) : 0;
                int q1 = (k0 + 1 < K) ? std::clamp(static_cast<int>(src_row[k0 + 1]), -8, 7) : 0;
                uint8_t u0 = static_cast<uint8_t>(q0 + 8);
                uint8_t u1 = static_cast<uint8_t>(q1 + 8);
                blk_dst[bg * 32U + rr] = static_cast<uint8_t>((u1 << 4) | (u0 & 0x0FU));
            }
        }
    }
}

// -----------------------------------------------------------------------------
// L1-Pinned Precomputation + AVX2 VPSHUFB Ternary 2-Bit GEMV
// -----------------------------------------------------------------------------

LEO_BC_API void leo_bc_build_ternary_lut_i8(
    const float* x,
    size_t K,
    int8_t* lut_out,
    float* tile_scales_out
) {
    if (!x || !lut_out || !tile_scales_out || K == 0) return;
    static const int8_t dec[4] = {0, 1, -1, 0};

    const size_t K_pad = (K + 63U) & ~size_t(63U);
    const size_t num_tiles = K_pad / 64U;

    for (size_t t = 0; t < num_tiles; ++t) {
        size_t k_start = t * 64U;
        float max_abs = 0.0f;
        for (size_t j = 0; j < 64U; ++j) {
            size_t idx = k_start + j;
            if (idx < K) {
                float av = std::abs(x[idx]);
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
            int a0 = (k0 < K) ? static_cast<int>(std::llround(x[k0] * inv_scale)) : 0;
            int a1 = (k1 < K) ? static_cast<int>(std::llround(x[k1] * inv_scale)) : 0;
            a0 = std::clamp(a0, -63, 63);
            a1 = std::clamp(a1, -63, 63);

            int8_t* entry = tile_lut + g * 16U;
            // Pure addition/negation combinations
            for (int nib = 0; nib < 16; ++nib) {
                int s0 = dec[nib & 3];
                int s1 = dec[(nib >> 2) & 3];
                int v = (s0 == 1 ? a0 : (s0 == -1 ? -a0 : 0)) +
                        (s1 == 1 ? a1 : (s1 == -1 ? -a1 : 0));
                entry[nib] = static_cast<int8_t>(std::clamp(v, -127, 127));
            }
        }
    }
}

LEO_BC_API void leo_bc_vpshufb_ternary_gemv(
    const uint8_t* W_blocked,
    const float* row_scales,
    const float* x,
    float* y_out,
    size_t M,
    size_t K
) {
    if (!W_blocked || !row_scales || !x || !y_out || M == 0 || K == 0) return;

    const size_t M_pad = (M + 31U) & ~size_t(31U);
    const size_t K_pad = (K + 63U) & ~size_t(63U);
    const size_t num_tiles = K_pad / 64U;
    const size_t bytes_per_row = K_pad / 4U;
    const size_t n_row_blocks = M_pad / 32U;

    // L1/L2 shared activation LUT built once per call
    size_t lut_bytes = num_tiles * 32U * 16U;
    int8_t* lut_buf = static_cast<int8_t*>(alloc64(lut_bytes));
    float* tile_scales = static_cast<float*>(alloc64(num_tiles * sizeof(float)));
    if (!lut_buf || !tile_scales) {
        free64(lut_buf);
        free64(tile_scales);
        return;
    }

    leo_bc_build_ternary_lut_i8(x, K, lut_buf, tile_scales);

    auto worker = [&](size_t rb_begin, size_t rb_end) {
        const __m256i mask_0f = _mm256_set1_epi8(0x0F);

        for (size_t rb = rb_begin; rb < rb_end; ++rb) {
            const uint8_t* blk = W_blocked + rb * (bytes_per_row * 32U);

            __m256 acc_f0 = _mm256_setzero_ps(); // rows 0..7
            __m256 acc_f1 = _mm256_setzero_ps(); // rows 8..15
            __m256 acc_f2 = _mm256_setzero_ps(); // rows 16..23
            __m256 acc_f3 = _mm256_setzero_ps(); // rows 24..31

            for (size_t t = 0; t < num_tiles; ++t) {
                float t_scale = tile_scales[t];
                if (t_scale == 0.0f) continue; // Structured zero-tile skip!

                const int8_t* tile_lut = lut_buf + t * 32U * 16U;
                const uint8_t* tile_w = blk + t * (16U * 32U);

                __m256i acc_lo = _mm256_setzero_si256(); // 16 x int16 (rows 0..15)
                __m256i acc_hi = _mm256_setzero_si256(); // 16 x int16 (rows 16..31)

                // 16 byte columns = 32 group lookups = 64 weights across 32 rows!
                for (size_t bg = 0; bg < 16U; ++bg) {
                    __m256i w_bytes = _mm256_load_si256(reinterpret_cast<const __m256i*>(tile_w + bg * 32U));
                    __m256i idx_even = _mm256_and_si256(w_bytes, mask_0f);
                    __m256i idx_odd = _mm256_and_si256(_mm256_srli_epi16(w_bytes, 4), mask_0f);

                    __m128i raw_lut0 = _mm_load_si128(reinterpret_cast<const __m128i*>(tile_lut + (2U * bg) * 16U));
                    __m128i raw_lut1 = _mm_load_si128(reinterpret_cast<const __m128i*>(tile_lut + (2U * bg + 1U) * 16U));
                    __m256i v_lut0 = _mm256_broadcastsi128_si256(raw_lut0);
                    __m256i v_lut1 = _mm256_broadcastsi128_si256(raw_lut1);

                    // Multiply-free 32-lane SIMD lookups
                    __m256i res0 = _mm256_shuffle_epi8(v_lut0, idx_even);
                    __m256i res1 = _mm256_shuffle_epi8(v_lut1, idx_odd);

                    // Exact sign-extension to int16 (no overflow across 32 groups: max 32*126 = 4032 < 32767)
                    __m256i r0_lo = _mm256_cvtepi8_epi16(_mm256_castsi256_si128(res0));
                    __m256i r0_hi = _mm256_cvtepi8_epi16(_mm256_extracti128_si256(res0, 1));
                    __m256i r1_lo = _mm256_cvtepi8_epi16(_mm256_castsi256_si128(res1));
                    __m256i r1_hi = _mm256_cvtepi8_epi16(_mm256_extracti128_si256(res1, 1));

                    acc_lo = _mm256_add_epi16(acc_lo, _mm256_add_epi16(r0_lo, r1_lo));
                    acc_hi = _mm256_add_epi16(acc_hi, _mm256_add_epi16(r0_hi, r1_hi));
                }

                __m256 vscale = _mm256_set1_ps(t_scale);
                __m256i lo_0 = _mm256_cvtepi16_epi32(_mm256_castsi256_si128(acc_lo));
                __m256i lo_1 = _mm256_cvtepi16_epi32(_mm256_extracti128_si256(acc_lo, 1));
                __m256i hi_0 = _mm256_cvtepi16_epi32(_mm256_castsi256_si128(acc_hi));
                __m256i hi_1 = _mm256_cvtepi16_epi32(_mm256_extracti128_si256(acc_hi, 1));

                acc_f0 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(lo_0), vscale, acc_f0);
                acc_f1 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(lo_1), vscale, acc_f1);
                acc_f2 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(hi_0), vscale, acc_f2);
                acc_f3 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(hi_1), vscale, acc_f3);
            }

            size_t r_base = rb * 32U;
            if (r_base + 32U <= M) {
                acc_f0 = _mm256_mul_ps(acc_f0, _mm256_loadu_ps(row_scales + r_base + 0));
                acc_f1 = _mm256_mul_ps(acc_f1, _mm256_loadu_ps(row_scales + r_base + 8));
                acc_f2 = _mm256_mul_ps(acc_f2, _mm256_loadu_ps(row_scales + r_base + 16));
                acc_f3 = _mm256_mul_ps(acc_f3, _mm256_loadu_ps(row_scales + r_base + 24));
                _mm256_storeu_ps(y_out + r_base + 0, acc_f0);
                _mm256_storeu_ps(y_out + r_base + 8, acc_f1);
                _mm256_storeu_ps(y_out + r_base + 16, acc_f2);
                _mm256_storeu_ps(y_out + r_base + 24, acc_f3);
            } else {
                alignas(32) float tmp[32];
                _mm256_store_ps(tmp + 0, acc_f0);
                _mm256_store_ps(tmp + 8, acc_f1);
                _mm256_store_ps(tmp + 16, acc_f2);
                _mm256_store_ps(tmp + 24, acc_f3);
                for (size_t rr = 0; rr < 32U && (r_base + rr) < M; ++rr) {
                    y_out[r_base + rr] = tmp[rr] * row_scales[r_base + rr];
                }
            }
        }
    };

    if (M * K >= 131072U && n_row_blocks >= 4U) {
        PcoreThreadPool::instance().parallel_for(n_row_blocks, worker);
    } else {
        worker(0, n_row_blocks);
    }

    free64(lut_buf);
    free64(tile_scales);
}

// -----------------------------------------------------------------------------
// Split-Byte 16-bit Precision AVX2 VPSHUFB INT4 GEMV (8x Compression)
// -----------------------------------------------------------------------------

LEO_BC_API void leo_bc_vpshufb_int4_gemv(
    const uint8_t* W_int4_blocked,
    const float* row_scales,
    const float* x,
    float* y_out,
    size_t M,
    size_t K
) {
    if (!W_int4_blocked || !row_scales || !x || !y_out || M == 0 || K == 0) return;

    const size_t M_pad = (M + 31U) & ~size_t(31U);
    const size_t K_pad = (K + 15U) & ~size_t(15U); // Tile of 16 weights -> max 16 * 8 * 255 = 32640 < 32767
    const size_t num_tiles = K_pad / 16U;
    const size_t bytes_per_row = K_pad / 2U;
    const size_t n_row_blocks = M_pad / 32U;

    // 16 columns per tile -> 16 pairs of 16-byte tables (lut_lo and lut_hi) = 512 bytes per tile
    uint8_t* lut_lo = static_cast<uint8_t*>(alloc64(num_tiles * 16U * 16U));
    uint8_t* lut_hi = static_cast<uint8_t*>(alloc64(num_tiles * 16U * 16U));
    float* tile_scales = static_cast<float*>(alloc64(num_tiles * sizeof(float)));
    if (!lut_lo || !lut_hi || !tile_scales) {
        free64(lut_lo);
        free64(lut_hi);
        free64(tile_scales);
        return;
    }

    // Precompute split-byte 16-bit activation LUT (multiply-free via repeated additions)
    for (size_t t = 0; t < num_tiles; ++t) {
        size_t k_start = t * 16U;
        float max_abs = 0.0f;
        for (size_t j = 0; j < 16U; ++j) {
            size_t idx = k_start + j;
            if (idx < K) {
                float av = std::abs(x[idx]);
                if (av > max_abs) max_abs = av;
            }
        }
        float scale = (max_abs > 1e-8f) ? (max_abs / 255.0f) : 1.0f;
        float inv_scale = 1.0f / scale;
        tile_scales[t] = (max_abs > 1e-8f) ? scale : 0.0f;

        for (size_t j = 0; j < 16U; ++j) {
            size_t k_idx = k_start + j;
            int a = (k_idx < K) ? static_cast<int>(std::llround(x[k_idx] * inv_scale)) : 0;
            a = std::clamp(a, -255, 255);

            uint8_t* e_lo = lut_lo + (t * 16U + j) * 16U;
            uint8_t* e_hi = lut_hi + (t * 16U + j) * 16U;

            // Compute q * a for q = -8..7 incrementally with zero multiplications
            int cur = -8 * a;
            for (int u = 0; u < 16; ++u) {
                int16_t s16 = static_cast<int16_t>(cur);
                uint16_t u16 = static_cast<uint16_t>(s16);
                e_lo[u] = static_cast<uint8_t>(u16 & 0xFFU);
                e_hi[u] = static_cast<uint8_t>((u16 >> 8) & 0xFFU);
                cur += a;
            }
        }
    }

    auto worker = [&](size_t rb_begin, size_t rb_end) {
        const __m256i mask_0f = _mm256_set1_epi8(0x0F);

        for (size_t rb = rb_begin; rb < rb_end; ++rb) {
            const uint8_t* blk = W_int4_blocked + rb * (bytes_per_row * 32U);

            __m256 acc_f0 = _mm256_setzero_ps(); // rows 0..7
            __m256 acc_f1 = _mm256_setzero_ps(); // rows 8..15
            __m256 acc_f2 = _mm256_setzero_ps(); // rows 16..23
            __m256 acc_f3 = _mm256_setzero_ps(); // rows 24..31

            for (size_t t = 0; t < num_tiles; ++t) {
                float t_scale = tile_scales[t];
                if (t_scale == 0.0f) continue;

                const uint8_t* t_lo = lut_lo + t * 16U * 16U;
                const uint8_t* t_hi = lut_hi + t * 16U * 16U;
                const uint8_t* tile_w = blk + t * (8U * 32U);

                // Note AVX2 in-lane unpack order:
                // acc_p0 holds int16 rows [0..7] in lower 128b, [16..23] in upper 128b
                // acc_p1 holds int16 rows [8..15] in lower 128b, [24..31] in upper 128b
                __m256i acc_p0 = _mm256_setzero_si256();
                __m256i acc_p1 = _mm256_setzero_si256();

                for (size_t bg = 0; bg < 8U; ++bg) {
                    __m256i w_bytes = _mm256_load_si256(reinterpret_cast<const __m256i*>(tile_w + bg * 32U));
                    __m256i idx0 = _mm256_and_si256(w_bytes, mask_0f);
                    __m256i idx1 = _mm256_and_si256(_mm256_srli_epi16(w_bytes, 4), mask_0f);

                    size_t c0 = 2U * bg;
                    size_t c1 = 2U * bg + 1U;

                    __m256i l0_lo = _mm256_broadcastsi128_si256(_mm_load_si128(reinterpret_cast<const __m128i*>(t_lo + c0 * 16U)));
                    __m256i l0_hi = _mm256_broadcastsi128_si256(_mm_load_si128(reinterpret_cast<const __m128i*>(t_hi + c0 * 16U)));
                    __m256i v0_lo = _mm256_shuffle_epi8(l0_lo, idx0);
                    __m256i v0_hi = _mm256_shuffle_epi8(l0_hi, idx0);

                    __m256i l1_lo = _mm256_broadcastsi128_si256(_mm_load_si128(reinterpret_cast<const __m128i*>(t_lo + c1 * 16U)));
                    __m256i l1_hi = _mm256_broadcastsi128_si256(_mm_load_si128(reinterpret_cast<const __m128i*>(t_hi + c1 * 16U)));
                    __m256i v1_lo = _mm256_shuffle_epi8(l1_lo, idx1);
                    __m256i v1_hi = _mm256_shuffle_epi8(l1_hi, idx1);

                    __m256i p0_0 = _mm256_unpacklo_epi8(v0_lo, v0_hi);
                    __m256i p0_1 = _mm256_unpackhi_epi8(v0_lo, v0_hi);
                    __m256i p1_0 = _mm256_unpacklo_epi8(v1_lo, v1_hi);
                    __m256i p1_1 = _mm256_unpackhi_epi8(v1_lo, v1_hi);

                    acc_p0 = _mm256_add_epi16(acc_p0, _mm256_add_epi16(p0_0, p1_0));
                    acc_p1 = _mm256_add_epi16(acc_p1, _mm256_add_epi16(p0_1, p1_1));
                }

                __m256 vscale = _mm256_set1_ps(t_scale);
                __m256i r_0_7   = _mm256_cvtepi16_epi32(_mm256_castsi256_si128(acc_p0));
                __m256i r_16_23 = _mm256_cvtepi16_epi32(_mm256_extracti128_si256(acc_p0, 1));
                __m256i r_8_15  = _mm256_cvtepi16_epi32(_mm256_castsi256_si128(acc_p1));
                __m256i r_24_31 = _mm256_cvtepi16_epi32(_mm256_extracti128_si256(acc_p1, 1));

                acc_f0 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(r_0_7), vscale, acc_f0);
                acc_f1 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(r_8_15), vscale, acc_f1);
                acc_f2 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(r_16_23), vscale, acc_f2);
                acc_f3 = _mm256_fmadd_ps(_mm256_cvtepi32_ps(r_24_31), vscale, acc_f3);
            }

            size_t r_base = rb * 32U;
            if (r_base + 32U <= M) {
                acc_f0 = _mm256_mul_ps(acc_f0, _mm256_loadu_ps(row_scales + r_base + 0));
                acc_f1 = _mm256_mul_ps(acc_f1, _mm256_loadu_ps(row_scales + r_base + 8));
                acc_f2 = _mm256_mul_ps(acc_f2, _mm256_loadu_ps(row_scales + r_base + 16));
                acc_f3 = _mm256_mul_ps(acc_f3, _mm256_loadu_ps(row_scales + r_base + 24));
                _mm256_storeu_ps(y_out + r_base + 0, acc_f0);
                _mm256_storeu_ps(y_out + r_base + 8, acc_f1);
                _mm256_storeu_ps(y_out + r_base + 16, acc_f2);
                _mm256_storeu_ps(y_out + r_base + 24, acc_f3);
            } else {
                alignas(32) float tmp[32];
                _mm256_store_ps(tmp + 0, acc_f0);
                _mm256_store_ps(tmp + 8, acc_f1);
                _mm256_store_ps(tmp + 16, acc_f2);
                _mm256_store_ps(tmp + 24, acc_f3);
                for (size_t rr = 0; rr < 32U && (r_base + rr) < M; ++rr) {
                    y_out[r_base + rr] = tmp[rr] * row_scales[r_base + rr];
                }
            }
        }
    };

    if (M * K >= 131072U && n_row_blocks >= 4U) {
        PcoreThreadPool::instance().parallel_for(n_row_blocks, worker);
    } else {
        worker(0, n_row_blocks);
    }

    free64(lut_lo);
    free64(lut_hi);
    free64(tile_scales);
}

// -----------------------------------------------------------------------------
// Structured Sparse-Tile AVX2+FMA FP32 GEMV (Tile = 64 floats)
// -----------------------------------------------------------------------------

LEO_BC_API size_t leo_bc_sparse_tile_gemv_f32(
    const float* W,
    const float* x,
    float* y_out,
    size_t M,
    size_t K,
    float zero_threshold
) {
    if (!W || !x || !y_out || M == 0 || K == 0) return 0;

    const size_t tile_k = 64U;
    const size_t num_tiles = (K + tile_k - 1U) / tile_k;
    std::vector<size_t> active_tiles;
    active_tiles.reserve(num_tiles);

    const __m256 sign_mask = _mm256_set1_ps(-0.0f);
    for (size_t t = 0; t < num_tiles; ++t) {
        size_t start = t * tile_k;
        size_t end = std::min(K, start + tile_k);
        __m256 vmax = _mm256_setzero_ps();
        size_t k = start;
        for (; k + 8U <= end; k += 8U) {
            __m256 vx = _mm256_andnot_ps(sign_mask, _mm256_loadu_ps(x + k));
            vmax = _mm256_max_ps(vmax, vx);
        }
        alignas(32) float buf[8];
        _mm256_store_ps(buf, vmax);
        float peak = 0.0f;
        for (int i = 0; i < 8; ++i) {
            if (buf[i] > peak) peak = buf[i];
        }
        for (; k < end; ++k) {
            float av = std::abs(x[k]);
            if (av > peak) peak = av;
        }
        if (peak > zero_threshold) {
            active_tiles.push_back(t);
        }
    }

    if (active_tiles.empty()) {
        std::memset(y_out, 0, M * sizeof(float));
        return num_tiles;
    }

    auto row_worker = [&](size_t r_begin, size_t r_end) {
        for (size_t r = r_begin; r < r_end; ++r) {
            const float* w_row = W + r * K;
            __m256 vacc = _mm256_setzero_ps();
            float scalar_tail = 0.0f;
            for (size_t t : active_tiles) {
                size_t start = t * tile_k;
                size_t end = std::min(K, start + tile_k);
                size_t k = start;
                for (; k + 8U <= end; k += 8U) {
                    __m256 vw = _mm256_loadu_ps(w_row + k);
                    __m256 vx = _mm256_loadu_ps(x + k);
                    vacc = _mm256_fmadd_ps(vw, vx, vacc);
                }
                for (; k < end; ++k) {
                    scalar_tail += w_row[k] * x[k];
                }
            }
            y_out[r] = hsum_f32_avx2(vacc) + scalar_tail;
        }
    };

    if (M * active_tiles.size() * tile_k >= 65536U && M >= 64U) {
        PcoreThreadPool::instance().parallel_for(M, row_worker);
    } else {
        row_worker(0, M);
    }
    return num_tiles - active_tiles.size();
}

// -----------------------------------------------------------------------------
// Shannon Entropy Guard & Entropy-Gated ZigZag Golomb-Rice Codec (Bit-Exact)
// -----------------------------------------------------------------------------

LEO_BC_API float leo_bc_shannon_entropy(const uint8_t* data, size_t nbytes) {
    if (!data || nbytes == 0) return 0.0f;
    size_t sample = std::min<size_t>(nbytes, 4096U);
    uint32_t counts[256] = {0};
    for (size_t i = 0; i < sample; ++i) {
        counts[data[i]]++;
    }
    double h = 0.0;
    double inv_n = 1.0 / static_cast<double>(sample);
    for (int b = 0; b < 256; ++b) {
        if (counts[b] > 0) {
            double p = static_cast<double>(counts[b]) * inv_n;
            h -= p * std::log2(p);
        }
    }
    return static_cast<float>(std::clamp(h / 8.0, 0.0, 1.0));
}

struct BitWriter {
    uint8_t* buf;
    size_t cap;
    size_t byte_pos;
    uint64_t bit_accum;
    int bit_count;

    bool push_bits(uint32_t val, int nbits) {
        bit_accum |= (static_cast<uint64_t>(val) << bit_count);
        bit_count += nbits;
        while (bit_count >= 8) {
            if (byte_pos >= cap) return false;
            buf[byte_pos++] = static_cast<uint8_t>(bit_accum & 0xFFU);
            bit_accum >>= 8;
            bit_count -= 8;
        }
        return true;
    }

    bool push_unary_zeros(uint32_t q) {
        // q zero bits followed by a single 1 stop bit
        while (q >= 24U) {
            if (!push_bits(0U, 24)) return false;
            q -= 24U;
        }
        if (q > 0U) {
            if (!push_bits(0U, static_cast<int>(q))) return false;
        }
        return push_bits(1U, 1);
    }

    bool flush() {
        if (bit_count > 0) {
            if (byte_pos >= cap) return false;
            buf[byte_pos++] = static_cast<uint8_t>(bit_accum & 0xFFU);
            bit_accum = 0ULL;
            bit_count = 0;
        }
        return true;
    }
};

struct BitReader {
    const uint8_t* buf;
    size_t size;
    size_t byte_pos;
    uint64_t bit_accum;
    int bit_count;

    void refill() {
        while (bit_count <= 48 && byte_pos < size) {
            bit_accum |= (static_cast<uint64_t>(buf[byte_pos++]) << bit_count);
            bit_count += 8;
        }
    }

    uint32_t read_unary_zeros() {
        uint32_t q = 0;
        while (true) {
            refill();
            if (bit_count == 0) return q;
            uint32_t bit = static_cast<uint32_t>(bit_accum & 1ULL);
            bit_accum >>= 1;
            bit_count--;
            if (bit == 1U) return q;
            q++;
        }
    }

    uint32_t read_bits(int nbits) {
        if (nbits == 0) return 0;
        refill();
        uint32_t val = static_cast<uint32_t>(bit_accum & ((1ULL << nbits) - 1ULL));
        bit_accum >>= nbits;
        bit_count -= nbits;
        return val;
    }
};

LEO_BC_API int leo_bc_delta_encode_i16(
    const int16_t* input,
    size_t count,
    float entropy_threshold,
    uint8_t* out_buf,
    size_t out_capacity,
    size_t* out_size,
    int* out_codec_mode
) {
    if (!input || !out_buf || !out_size || !out_codec_mode || count == 0) return -1;
    const size_t raw_bytes = count * sizeof(int16_t);
    const size_t hdr_bytes = 12U; // [magic/mode(1), k(1), pad(2), count(8)]

    auto write_raw = [&]() -> int {
        if (out_capacity < hdr_bytes + raw_bytes) return -3;
        out_buf[0] = 0U; // RAW_PASSTHROUGH
        out_buf[1] = 0U;
        out_buf[2] = 0U;
        out_buf[3] = 0U;
        uint64_t c64 = static_cast<uint64_t>(count);
        std::memcpy(out_buf + 4, &c64, 8);
        std::memcpy(out_buf + hdr_bytes, input, raw_bytes);
        *out_size = hdr_bytes + raw_bytes;
        *out_codec_mode = 0;
        return 0;
    };

    float h_raw = leo_bc_shannon_entropy(reinterpret_cast<const uint8_t*>(input), raw_bytes);

    // Compute 1st-order predictive residuals and ZigZag encode
    std::vector<uint16_t> zz(count);
    uint64_t zz_sum = 0;
    int32_t prev = 0;
    for (size_t i = 0; i < count; ++i) {
        int32_t cur = static_cast<int32_t>(input[i]);
        int32_t diff = cur - prev;
        prev = cur;
        uint32_t u = (static_cast<uint32_t>(diff) << 1) ^ static_cast<uint32_t>(diff >> 31);
        zz[i] = static_cast<uint16_t>(u & 0xFFFFU);
        // Handle edge case diff == -32768..32767 overflow cleanly using 17-bit fallback? Wait:
        // difference of two arbitrary int16 can reach +-65535 -> needs uint32 in worst case!
        if (u > 0xFFFFU) {
            return write_raw();
        }
        zz_sum += zz[i];
    }

    float h_res = leo_bc_shannon_entropy(reinterpret_cast<const uint8_t*>(zz.data()), raw_bytes);
    if (std::min(h_raw, h_res) > entropy_threshold) {
        return write_raw();
    }

    double mean_u = static_cast<double>(zz_sum) / static_cast<double>(count);
    int k = 0;
    while (k < 13 && (1ULL << k) < static_cast<uint64_t>(mean_u * 0.69)) {
        k++;
    }

    if (out_capacity <= hdr_bytes) return -3;
    out_buf[0] = 1U; // GOLOMB_RICE_DELTA
    out_buf[1] = static_cast<uint8_t>(k);
    out_buf[2] = 0U;
    out_buf[3] = 0U;
    uint64_t c64 = static_cast<uint64_t>(count);
    std::memcpy(out_buf + 4, &c64, 8);

    size_t max_compressed_cap = std::min(out_capacity - hdr_bytes, raw_bytes);
    BitWriter bw{out_buf + hdr_bytes, max_compressed_cap, 0U, 0ULL, 0};

    const uint32_t r_mask = (1U << k) - 1U;
    for (size_t i = 0; i < count; ++i) {
        uint32_t u = zz[i];
        uint32_t q = u >> k;
        uint32_t r = u & r_mask;
        if (!bw.push_unary_zeros(q) || !bw.push_bits(r, k)) {
            return write_raw(); // Automatic incompressible bypass
        }
    }
    if (!bw.flush()) {
        return write_raw();
    }

    size_t total_len = hdr_bytes + bw.byte_pos;
    if (total_len >= static_cast<size_t>(0.96 * static_cast<double>(raw_bytes))) {
        return write_raw();
    }

    *out_size = total_len;
    *out_codec_mode = 1;
    return 0;
}

LEO_BC_API int leo_bc_delta_decode_i16(
    const uint8_t* in_buf,
    size_t in_size,
    int16_t* out_buf,
    size_t expected_count
) {
    const size_t hdr_bytes = 12U;
    if (!in_buf || !out_buf || in_size < hdr_bytes) return -1;

    uint8_t mode = in_buf[0];
    int k = static_cast<int>(in_buf[1]);
    uint64_t count = 0;
    std::memcpy(&count, in_buf + 4, 8);
    if (count != expected_count) return -2;

    if (mode == 0U) {
        size_t need = expected_count * sizeof(int16_t);
        if (in_size < hdr_bytes + need) return -3;
        std::memcpy(out_buf, in_buf + hdr_bytes, need);
        return 0;
    }

    BitReader br{in_buf + hdr_bytes, in_size - hdr_bytes, 0U, 0ULL, 0};
    int32_t prev = 0;
    for (size_t i = 0; i < expected_count; ++i) {
        uint32_t q = br.read_unary_zeros();
        uint32_t r = br.read_bits(k);
        uint32_t u = (q << k) | r;
        int32_t diff = static_cast<int32_t>((u >> 1) ^ (~(u & 1U) + 1U));
        int32_t cur = prev + diff;
        prev = cur;
        out_buf[i] = static_cast<int16_t>(cur);
    }
    return 0;
}

} // extern "C"
