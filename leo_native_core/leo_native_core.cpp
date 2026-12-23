#define LEO_NATIVE_CORE_BUILDING
#include "leo_native_core.hpp"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <queue>
#include <vector>

#if defined(__x86_64__) || defined(_M_X64) || defined(__i386__) || defined(_M_IX86)
  #include <cpuid.h>
  #include <immintrin.h>
  #define LEO_X86 1
#else
  #define LEO_X86 0
#endif

#ifdef _WIN32
  #include <malloc.h>
#endif

#ifdef _OPENMP
  #include <omp.h>
#endif

namespace {

static inline uint64_t xgetbv0() {
#if LEO_X86
    uint32_t eax = 0, edx = 0;
    __asm__ volatile("xgetbv" : "=a"(eax), "=d"(edx) : "c"(0));
    return (static_cast<uint64_t>(edx) << 32) | eax;
#else
    return 0;
#endif
}

static uint32_t probe_isa_flags_once() {
    static uint32_t cached = 0;
    static std::atomic<bool> ready{false};
    if (ready.load(std::memory_order_acquire)) {
        return cached;
    }
    uint32_t flags = 0;
#if LEO_X86
    unsigned int eax = 0, ebx = 0, ecx = 0, edx = 0;
    if (__get_cpuid(1, &eax, &ebx, &ecx, &edx)) {
        if (ecx & (1u << 20)) flags |= LEO_ISA_SSE42;
        if (ecx & (1u << 23)) flags |= LEO_ISA_POPCNT;
        if (ecx & (1u << 25)) flags |= LEO_ISA_AES_NI;
        bool osxsave = (ecx & (1u << 27)) != 0;
        bool os_avx = osxsave && ((xgetbv0() & 0x6u) == 0x6u);
        if (os_avx) {
            if (ecx & (1u << 12)) flags |= LEO_ISA_FMA3;
            if (ecx & (1u << 29)) flags |= LEO_ISA_F16C;
            unsigned int eax7 = 0, ebx7 = 0, ecx7 = 0, edx7 = 0;
            if (__get_cpuid_count(7, 0, &eax7, &ebx7, &ecx7, &edx7)) {
                if (ebx7 & (1u << 5)) flags |= LEO_ISA_AVX2;
                if (ebx7 & (1u << 29)) flags |= LEO_ISA_SHA_NI;
            }
            unsigned int eax7_1 = 0, ebx7_1 = 0, ecx7_1 = 0, edx7_1 = 0;
            if (__get_cpuid_count(7, 1, &eax7_1, &ebx7_1, &ecx7_1, &edx7_1)) {
                if ((eax7_1 & (1u << 4)) && (flags & LEO_ISA_AVX2)) {
                    flags |= LEO_ISA_AVX_VNNI;
                }
            }
        }
    }
#endif
    cached = flags;
    ready.store(true, std::memory_order_release);
    return flags;
}

static inline uint64_t fnv1a_64_bytes(const void *data, size_t nbytes, uint64_t seed = 14695981039346656037ULL) {
    const uint8_t *p = static_cast<const uint8_t *>(data);
    uint64_t h = seed;
    for (size_t i = 0; i < nbytes; ++i) {
        h ^= static_cast<uint64_t>(p[i]);
        h *= 1099511628211ULL;
    }
    return h;
}

static inline uint64_t splitmix64(uint64_t *state) {
    uint64_t z = (*state += 0x9E3779B97F4A7C15ULL);
    z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
    z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
    return z ^ (z >> 31);
}

static inline int16_t take_safe_63(int32_t *rem) {
    int32_t v = *rem;
    int16_t c = (v > 63) ? 63 : ((v < -63) ? -63 : static_cast<int16_t>(v));
    *rem = v - static_cast<int32_t>(c);
    return c;
}

static inline void fill_pair_lut(int16_t a0, int16_t a1, int8_t lut[16]) {
    std::memset(lut, 0, 16);
    int idx = 0;
    for (int t1 = -1; t1 <= 1; ++t1) {
        for (int t0 = -1; t0 <= 1; ++t0) {
            /* |a0|<=63, |a1|<=63 => |t0*a0 + t1*a1| <= 126 (strictly fits int8) */
            lut[idx++] = static_cast<int8_t>(t0 * a0 + t1 * a1);
        }
    }
}

struct ActiveChunk {
    int32_t group_idx;
    uint8_t lo_active;
    uint8_t hi_active;
    int8_t  lut_lo[16];
    int8_t  lut_hi[16];
};

static int build_active_chunks(
    const int16_t *x,
    int32_t K,
    std::vector<ActiveChunk> &chunks,
    int32_t &active_groups,
    int32_t &skipped_groups
) {
    int32_t groups = K / 4;
    chunks.clear();
    chunks.reserve(static_cast<size_t>(groups));
    active_groups = 0;
    skipped_groups = 0;

    for (int32_t g = 0; g < groups; ++g) {
        int32_t r0 = static_cast<int32_t>(x[4 * g + 0]);
        int32_t r1 = static_cast<int32_t>(x[4 * g + 1]);
        int32_t r2 = static_cast<int32_t>(x[4 * g + 2]);
        int32_t r3 = static_cast<int32_t>(x[4 * g + 3]);

        if ((r0 | r1 | r2 | r3) == 0) {
            skipped_groups++;
            continue;
        }
        active_groups++;

        while ((r0 | r1 | r2 | r3) != 0) {
            int16_t c0 = take_safe_63(&r0);
            int16_t c1 = take_safe_63(&r1);
            int16_t c2 = take_safe_63(&r2);
            int16_t c3 = take_safe_63(&r3);

            ActiveChunk ck{};
            ck.group_idx = g;
            ck.lo_active = static_cast<uint8_t>((c0 | c1) != 0);
            ck.hi_active = static_cast<uint8_t>((c2 | c3) != 0);
            if (ck.lo_active) fill_pair_lut(c0, c1, ck.lut_lo);
            if (ck.hi_active) fill_pair_lut(c2, c3, ck.lut_hi);
            chunks.push_back(ck);
        }
    }
    return static_cast<int>(chunks.size());
}

#if LEO_X86 && defined(__AVX2__)
static inline void flush_acc16_to_out32_avx2(int16_t *acc16, int32_t *out_tile) {
    const __m256i zero = _mm256_setzero_si256();
    for (int tm = 0; tm < LEO_CORE_TILE_M; tm += 16) {
        __m256i a = _mm256_loadu_si256(reinterpret_cast<const __m256i *>(acc16 + tm));
        __m256i o0 = _mm256_loadu_si256(reinterpret_cast<const __m256i *>(out_tile + tm));
        __m256i o1 = _mm256_loadu_si256(reinterpret_cast<const __m256i *>(out_tile + tm + 8));
        o0 = _mm256_add_epi32(o0, _mm256_cvtepi16_epi32(_mm256_castsi256_si128(a)));
        o1 = _mm256_add_epi32(o1, _mm256_cvtepi16_epi32(_mm256_extracti128_si256(a, 1)));
        _mm256_storeu_si256(reinterpret_cast<__m256i *>(out_tile + tm), o0);
        _mm256_storeu_si256(reinterpret_cast<__m256i *>(out_tile + tm + 8), o1);
        _mm256_storeu_si256(reinterpret_cast<__m256i *>(acc16 + tm), zero);
    }
}

__attribute__((target("avx2,avxvnni")))
static void int8_gemv_vnni_impl(
    const uint8_t *x_u8,
    const int8_t *w_s8,
    int32_t *y_i32,
    int32_t M,
    int32_t K
) {
    #pragma omp parallel for schedule(static) if(M >= 64)
    for (int32_t r = 0; r < M; ++r) {
        const int8_t *wrow = w_s8 + static_cast<size_t>(r) * static_cast<size_t>(K);
        __m256i accv = _mm256_setzero_si256();
        int32_t c = 0;
        for (; c + 31 < K; c += 32) {
            __m256i xv = _mm256_loadu_si256(reinterpret_cast<const __m256i *>(x_u8 + c));
            __m256i wv = _mm256_loadu_si256(reinterpret_cast<const __m256i *>(wrow + c));
            accv = _mm256_dpbusd_epi32(accv, xv, wv);
        }
        int32_t buf[8];
        _mm256_storeu_si256(reinterpret_cast<__m256i *>(buf), accv);
        int32_t acc = 0;
        for (int i = 0; i < 8; ++i) acc += buf[i];
        for (; c < K; ++c) acc += static_cast<int32_t>(x_u8[c]) * static_cast<int32_t>(wrow[c]);
        y_i32[r] = acc;
    }
}
#endif

/* ── Dirty-DAG Internal Types ───────────────────────────────────────────── */
struct DagNode {
    int32_t op_kind = LEO_DAG_OP_INPUT;
    float param_a = 1.0f;
    float param_b = 0.0f;
    uint64_t version = 0;
    uint64_t content_hash = 0;
    uint64_t last_eval_hash = 0;
    float min_val = 0.0f;
    float max_val = 0.0f;
    std::atomic<uint8_t> dirty{1};
    std::vector<int32_t> parents;
    std::vector<int32_t> children;
    std::vector<float> state;
    std::vector<float> scratch;

    DagNode() = default;
    DagNode(const DagNode &) = delete;
    DagNode &operator=(const DagNode &) = delete;
    DagNode(DagNode &&o) noexcept
        : op_kind(o.op_kind), param_a(o.param_a), param_b(o.param_b),
          version(o.version), content_hash(o.content_hash),
          last_eval_hash(o.last_eval_hash), min_val(o.min_val), max_val(o.max_val),
          dirty(o.dirty.load()), parents(std::move(o.parents)),
          children(std::move(o.children)), state(std::move(o.state)),
          scratch(std::move(o.scratch)) {}
};

struct LeoDirtyDag {
    int32_t max_nodes = 0;
    int32_t block_dim = 0;
    bool finalized = false;
    std::vector<DagNode> nodes;
    std::vector<int32_t> topo_order;
    std::vector<int32_t> topo_pos;
    std::vector<uint8_t> in_queue;

    void recompute_bounds_and_hash(DagNode &nd) {
        if (nd.state.empty()) {
            nd.min_val = 0.0f;
            nd.max_val = 0.0f;
            nd.content_hash = 0;
            return;
        }
        float mn = nd.state[0], mx = nd.state[0];
        for (float v : nd.state) {
            if (v < mn) mn = v;
            if (v > mx) mx = v;
        }
        nd.min_val = mn;
        nd.max_val = mx;
        nd.content_hash = fnv1a_64_bytes(nd.state.data(), nd.state.size() * sizeof(float));
    }

    /* Returns true if symbolic early-exit resolved the node without scanning state vector */
    bool eval_node(int32_t nid, bool allow_symbolic_exit) {
        DagNode &nd = nodes[nid];
        const int32_t D = block_dim;
        if (nd.op_kind == LEO_DAG_OP_INPUT) {
            nd.last_eval_hash = nd.content_hash;
            return false;
        }

        /* Symbolic short-circuit: constant node */
        if (allow_symbolic_exit && nd.op_kind == LEO_DAG_OP_CONST_SHORT) {
            if (nd.last_eval_hash == 0xC0570001ULL &&
                nd.min_val == nd.param_a && nd.max_val == nd.param_a) {
                return true;
            }
            std::fill(nd.state.begin(), nd.state.end(), nd.param_a);
            nd.min_val = nd.param_a;
            nd.max_val = nd.param_a;
            nd.content_hash = fnv1a_64_bytes(nd.state.data(), nd.state.size() * sizeof(float));
            nd.last_eval_hash = 0xC0570001ULL;
            nd.version++;
            return true;
        }

        /* Build composite parent hash to detect zero-change equivalence */
        uint64_t parent_sig = static_cast<uint64_t>(nd.op_kind) ^ 0x9E3779B97F4A7C15ULL;
        parent_sig = fnv1a_64_bytes(&nd.param_a, sizeof(float), parent_sig);
        parent_sig = fnv1a_64_bytes(&nd.param_b, sizeof(float), parent_sig);
        for (int32_t p : nd.parents) {
            uint64_t ph = nodes[p].content_hash;
            parent_sig = fnv1a_64_bytes(&ph, sizeof(uint64_t), parent_sig);
        }
        if (allow_symbolic_exit && parent_sig == nd.last_eval_hash && nd.version > 0) {
            return true;
        }

        /* Symbolic early-exit on CLAMP_RELU using certified parent [min, max] bounds */
        if (allow_symbolic_exit && nd.op_kind == LEO_DAG_OP_CLAMP_RELU && !nd.parents.empty()) {
            const DagNode &p0 = nodes[nd.parents[0]];
            if (p0.max_val <= nd.param_a) {
                /* Provably all elements <= low threshold -> constant param_a */
                std::fill(nd.state.begin(), nd.state.end(), nd.param_a);
                nd.min_val = nd.param_a;
                nd.max_val = nd.param_a;
                nd.content_hash = fnv1a_64_bytes(nd.state.data(), nd.state.size() * sizeof(float));
                nd.last_eval_hash = parent_sig;
                nd.version++;
                return true;
            }
            if (p0.min_val >= nd.param_a && p0.max_val <= nd.param_b) {
                /* Provably identity pass inside [low, high] */
                std::memcpy(nd.state.data(), p0.state.data(), static_cast<size_t>(D) * sizeof(float));
                nd.min_val = p0.min_val;
                nd.max_val = p0.max_val;
                nd.content_hash = p0.content_hash;
                nd.last_eval_hash = parent_sig;
                nd.version++;
                return true;
            }
        }

        /* Exact numeric evaluation */
        if (nd.op_kind == LEO_DAG_OP_CONST_SHORT) {
            std::fill(nd.state.begin(), nd.state.end(), nd.param_a);
        } else if (nd.op_kind == LEO_DAG_OP_SCALE_BIAS && !nd.parents.empty()) {
            const float *src = nodes[nd.parents[0]].state.data();
            const float a = nd.param_a;
            const float b = nd.param_b;
            for (int32_t i = 0; i < D; ++i) {
                nd.state[i] = src[i] * a + b;
            }
        } else if (nd.op_kind == LEO_DAG_OP_ADD_REDUCE && !nd.parents.empty()) {
            const float *s0 = nodes[nd.parents[0]].state.data();
            std::memcpy(nd.state.data(), s0, static_cast<size_t>(D) * sizeof(float));
            for (size_t k = 1; k < nd.parents.size(); ++k) {
                const float *sk = nodes[nd.parents[k]].state.data();
                for (int32_t i = 0; i < D; ++i) {
                    nd.state[i] += sk[i];
                }
            }
        } else if (nd.op_kind == LEO_DAG_OP_AFFINE_BLEND && nd.parents.size() >= 2) {
            const float *s0 = nodes[nd.parents[0]].state.data();
            const float *s1 = nodes[nd.parents[1]].state.data();
            const float a = nd.param_a;
            const float b = nd.param_b;
            for (int32_t i = 0; i < D; ++i) {
                nd.state[i] = a * s0[i] + b * s1[i];
            }
        } else if (nd.op_kind == LEO_DAG_OP_CLAMP_RELU && !nd.parents.empty()) {
            const float *src = nodes[nd.parents[0]].state.data();
            const float lo = nd.param_a;
            const float hi = nd.param_b;
            for (int32_t i = 0; i < D; ++i) {
                float v = src[i];
                if (v < lo) v = lo;
                else if (v > hi) v = hi;
                nd.state[i] = v;
            }
        }

        recompute_bounds_and_hash(nd);
        nd.last_eval_hash = parent_sig;
        nd.version++;
        return false;
    }
};

/* ZigZag + LEB128 helpers for exact lossless residual delta packing */
static inline uint32_t zigzag_encode_i32(int32_t v) {
    return (static_cast<uint32_t>(v) << 1) ^ static_cast<uint32_t>(v >> 31);
}

static inline int32_t zigzag_decode_i32(uint32_t z) {
    return static_cast<int32_t>((z >> 1) ^ (~(z & 1u) + 1u));
}

static inline bool write_varint(uint8_t *buf, int32_t cap, int32_t &pos, uint32_t v) {
    while (v >= 0x80u) {
        if (pos >= cap) return false;
        buf[pos++] = static_cast<uint8_t>((v & 0x7Fu) | 0x80u);
        v >>= 7;
    }
    if (pos >= cap) return false;
    buf[pos++] = static_cast<uint8_t>(v);
    return true;
}

static inline bool read_varint(const uint8_t *buf, int32_t len, int32_t &pos, uint32_t &out_v) {
    uint32_t res = 0;
    int shift = 0;
    while (pos < len && shift <= 28) {
        uint8_t b = buf[pos++];
        res |= static_cast<uint32_t>(b & 0x7Fu) << shift;
        if ((b & 0x80u) == 0) {
            out_v = res;
            return true;
        }
        shift += 7;
    }
    return false;
}

} /* namespace */

extern "C" {

LEO_CORE_API int32_t leo_core_abi_version(void) {
    return LEO_NATIVE_CORE_ABI_VERSION;
}

LEO_CORE_API uint32_t leo_core_get_isa_flags(void) {
    return probe_isa_flags_once();
}

LEO_CORE_API int32_t leo_core_get_cpu_brand(char *buf, int32_t buf_len) {
    if (!buf || buf_len < 49) return -1;
    std::memset(buf, 0, static_cast<size_t>(buf_len));
#if LEO_X86
    unsigned int max_ext = 0, ebx = 0, ecx = 0, edx = 0;
    if (!__get_cpuid(0x80000000u, &max_ext, &ebx, &ecx, &edx) || max_ext < 0x80000004u) {
        std::strncpy(buf, "x86-64 CPU", static_cast<size_t>(buf_len - 1));
        return static_cast<int32_t>(std::strlen(buf));
    }
    unsigned int regs[12];
    __get_cpuid(0x80000002u, &regs[0], &regs[1], &regs[2], &regs[3]);
    __get_cpuid(0x80000003u, &regs[4], &regs[5], &regs[6], &regs[7]);
    __get_cpuid(0x80000004u, &regs[8], &regs[9], &regs[10], &regs[11]);
    char raw[49];
    std::memcpy(raw, regs, 48);
    raw[48] = '\0';
    const char *start = raw;
    while (*start == ' ') ++start;
    std::strncpy(buf, start, static_cast<size_t>(buf_len - 1));
    return static_cast<int32_t>(std::strlen(buf));
#else
    std::strncpy(buf, "Unknown Non-x86 CPU", static_cast<size_t>(buf_len - 1));
    return static_cast<int32_t>(std::strlen(buf));
#endif
}

LEO_CORE_API int32_t leo_core_get_logical_threads(void) {
#ifdef _OPENMP
    return omp_get_max_threads();
#else
    return 1;
#endif
}

LEO_CORE_API void *leo_core_alloc_aligned(size_t nbytes, size_t alignment) {
    if (nbytes == 0) return nullptr;
    if (alignment < 64) alignment = 64;
#ifdef _WIN32
    return _aligned_malloc(nbytes, alignment);
#else
    void *ptr = nullptr;
    if (posix_memalign(&ptr, alignment, nbytes) != 0) return nullptr;
    return ptr;
#endif
}

LEO_CORE_API void leo_core_free_aligned(void *ptr) {
    if (!ptr) return;
#ifdef _WIN32
    _aligned_free(ptr);
#else
    std::free(ptr);
#endif
}

/* ── Pillar 1A: Tile-Major Ternary LUT Packing & VPSHUFB GEMV ───────────── */

LEO_CORE_API int32_t leo_core_pack_ternary_tile_major(
    const int8_t *w_row_major,
    uint8_t *packed_out,
    int32_t M,
    int32_t K
) {
    if (!w_row_major || !packed_out || M <= 0 || K <= 0 || (M % LEO_CORE_TILE_M) != 0 || (K % 4) != 0) {
        return -1;
    }
    const int32_t tiles = M / LEO_CORE_TILE_M;
    const int32_t groups = K / 4;

    #pragma omp parallel for schedule(static) if(tiles >= 2)
    for (int32_t t = 0; t < tiles; ++t) {
        uint8_t *tile_dst = packed_out + static_cast<size_t>(t) * static_cast<size_t>(groups) * LEO_CORE_TILE_M;
        for (int32_t g = 0; g < groups; ++g) {
            uint8_t *slab = tile_dst + static_cast<size_t>(g) * LEO_CORE_TILE_M;
            int32_t c0 = 4 * g;
            for (int32_t tm = 0; tm < LEO_CORE_TILE_M; ++tm) {
                int32_t r = t * LEO_CORE_TILE_M + tm;
                const int8_t *w = w_row_major + static_cast<size_t>(r) * static_cast<size_t>(K) + c0;
                uint8_t lo = static_cast<uint8_t>((w[0] + 1) + 3 * (w[1] + 1));
                uint8_t hi = static_cast<uint8_t>((w[2] + 1) + 3 * (w[3] + 1));
                slab[tm] = static_cast<uint8_t>(lo | (hi << 4));
            }
        }
    }
    return 0;
}

LEO_CORE_API int32_t leo_core_ternary_lut_gemv_i16(
    const uint8_t *packed_w,
    const int16_t *x,
    int32_t *out,
    int32_t M,
    int32_t K,
    int32_t accumulate,
    int32_t *active_groups_out,
    int32_t *skipped_groups_out
) {
    if (!packed_w || !x || !out || M <= 0 || K <= 0 || (M % LEO_CORE_TILE_M) != 0 || (K % 4) != 0) {
        return -1;
    }
    const int32_t total_tiles = M / LEO_CORE_TILE_M;
    const int32_t groups = K / 4;

    if (!accumulate) {
        std::memset(out, 0, static_cast<size_t>(M) * sizeof(int32_t));
    }

    std::vector<ActiveChunk> chunks;
    int32_t active_groups = 0;
    int32_t skipped_groups = 0;
    int n_chunks = build_active_chunks(x, K, chunks, active_groups, skipped_groups);
    if (active_groups_out) *active_groups_out = active_groups;
    if (skipped_groups_out) *skipped_groups_out = skipped_groups;
    if (n_chunks == 0) return 0;

#if LEO_X86 && defined(__AVX2__)
    #pragma omp parallel for schedule(static) if(total_tiles >= 2)
    for (int32_t tile = 0; tile < total_tiles; ++tile) {
        alignas(64) int16_t acc16[LEO_CORE_TILE_M];
        std::memset(acc16, 0, sizeof(acc16));

        const __m256i mask_0f = _mm256_set1_epi8(0x0F);
        const uint8_t *tile_w = packed_w + static_cast<size_t>(tile) * static_cast<size_t>(groups) * LEO_CORE_TILE_M;
        int32_t *out_tile = out + static_cast<size_t>(tile) * LEO_CORE_TILE_M;
        int flush_ctr = 0;

        for (int c = 0; c < n_chunks; ++c) {
            const ActiveChunk &ck = chunks[c];
            const uint8_t *w_slab = tile_w + static_cast<size_t>(ck.group_idx) * LEO_CORE_TILE_M;

            if (ck.lo_active && ck.hi_active) {
                __m256i lut_lo = _mm256_broadcastsi128_si256(_mm_loadu_si128(reinterpret_cast<const __m128i *>(ck.lut_lo)));
                __m256i lut_hi = _mm256_broadcastsi128_si256(_mm_loadu_si128(reinterpret_cast<const __m128i *>(ck.lut_hi)));
                for (int tm = 0; tm < LEO_CORE_TILE_M; tm += 32) {
                    __m256i p = _mm256_loadu_si256(reinterpret_cast<const __m256i *>(w_slab + tm));
                    __m256i s_lo = _mm256_shuffle_epi8(lut_lo, _mm256_and_si256(p, mask_0f));
                    __m256i s_hi = _mm256_shuffle_epi8(lut_hi, _mm256_and_si256(_mm256_srli_epi16(p, 4), mask_0f));

                    __m256i d0 = _mm256_add_epi16(
                        _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_lo)),
                        _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_hi))
                    );
                    __m256i d1 = _mm256_add_epi16(
                        _mm256_cvtepi8_epi16(_mm256_extracti128_si256(s_lo, 1)),
                        _mm256_cvtepi8_epi16(_mm256_extracti128_si256(s_hi, 1))
                    );
                    __m256i a0 = _mm256_load_si256(reinterpret_cast<const __m256i *>(acc16 + tm));
                    __m256i a1 = _mm256_load_si256(reinterpret_cast<const __m256i *>(acc16 + tm + 16));
                    _mm256_store_si256(reinterpret_cast<__m256i *>(acc16 + tm), _mm256_add_epi16(a0, d0));
                    _mm256_store_si256(reinterpret_cast<__m256i *>(acc16 + tm + 16), _mm256_add_epi16(a1, d1));
                }
                flush_ctr += 2;
            } else if (ck.lo_active) {
                __m256i lut_lo = _mm256_broadcastsi128_si256(_mm_loadu_si128(reinterpret_cast<const __m128i *>(ck.lut_lo)));
                for (int tm = 0; tm < LEO_CORE_TILE_M; tm += 32) {
                    __m256i p = _mm256_loadu_si256(reinterpret_cast<const __m256i *>(w_slab + tm));
                    __m256i s_lo = _mm256_shuffle_epi8(lut_lo, _mm256_and_si256(p, mask_0f));
                    __m256i a0 = _mm256_load_si256(reinterpret_cast<const __m256i *>(acc16 + tm));
                    __m256i a1 = _mm256_load_si256(reinterpret_cast<const __m256i *>(acc16 + tm + 16));
                    _mm256_store_si256(reinterpret_cast<__m256i *>(acc16 + tm), _mm256_add_epi16(a0, _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_lo))));
                    _mm256_store_si256(reinterpret_cast<__m256i *>(acc16 + tm + 16), _mm256_add_epi16(a1, _mm256_cvtepi8_epi16(_mm256_extracti128_si256(s_lo, 1))));
                }
                flush_ctr += 1;
            } else if (ck.hi_active) {
                __m256i lut_hi = _mm256_broadcastsi128_si256(_mm_loadu_si128(reinterpret_cast<const __m128i *>(ck.lut_hi)));
                for (int tm = 0; tm < LEO_CORE_TILE_M; tm += 32) {
                    __m256i p = _mm256_loadu_si256(reinterpret_cast<const __m256i *>(w_slab + tm));
                    __m256i s_hi = _mm256_shuffle_epi8(lut_hi, _mm256_and_si256(_mm256_srli_epi16(p, 4), mask_0f));
                    __m256i a0 = _mm256_load_si256(reinterpret_cast<const __m256i *>(acc16 + tm));
                    __m256i a1 = _mm256_load_si256(reinterpret_cast<const __m256i *>(acc16 + tm + 16));
                    _mm256_store_si256(reinterpret_cast<__m256i *>(acc16 + tm), _mm256_add_epi16(a0, _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_hi))));
                    _mm256_store_si256(reinterpret_cast<__m256i *>(acc16 + tm + 16), _mm256_add_epi16(a1, _mm256_cvtepi8_epi16(_mm256_extracti128_si256(s_hi, 1))));
                }
                flush_ctr += 1;
            }

            /* 256 * 126 = 32,256 <= 32,767 (provably zero int16 overflow) */
            if (flush_ctr >= 254) {
                flush_acc16_to_out32_avx2(acc16, out_tile);
                flush_ctr = 0;
            }
        }
        if (flush_ctr > 0) {
            flush_acc16_to_out32_avx2(acc16, out_tile);
        }
    }
#else
    for (int32_t tile = 0; tile < total_tiles; ++tile) {
        const uint8_t *tile_w = packed_w + static_cast<size_t>(tile) * static_cast<size_t>(groups) * LEO_CORE_TILE_M;
        int32_t *out_tile = out + static_cast<size_t>(tile) * LEO_CORE_TILE_M;
        for (int c = 0; c < n_chunks; ++c) {
            const ActiveChunk &ck = chunks[c];
            const uint8_t *w_slab = tile_w + static_cast<size_t>(ck.group_idx) * LEO_CORE_TILE_M;
            for (int tm = 0; tm < LEO_CORE_TILE_M; ++tm) {
                uint8_t p = w_slab[tm];
                int32_t d = 0;
                if (ck.lo_active) d += ck.lut_lo[p & 0x0F];
                if (ck.hi_active) d += ck.lut_hi[(p >> 4) & 0x0F];
                out_tile[tm] += d;
            }
        }
    }
#endif
    return active_groups;
}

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
) {
    if (!packed_w || !row_scales || !x || !out || M <= 0 || K <= 0 || (M % LEO_CORE_TILE_M) != 0 || (K % 4) != 0) {
        return -1;
    }
    float max_abs = 0.0f;
    for (int32_t i = 0; i < K; ++i) {
        float ax = std::fabs(x[i]);
        if (ax > max_abs) max_abs = ax;
    }
    if (max_abs == 0.0f) {
        std::memset(out, 0, static_cast<size_t>(M) * sizeof(float));
        if (active_groups_out) *active_groups_out = 0;
        if (skipped_groups_out) *skipped_groups_out = K / 4;
        return 0;
    }

    const float q_scale = 127.0f / max_abs;
    const float deq_scale = max_abs / 127.0f;
    std::vector<int16_t> x_q(static_cast<size_t>(K));
    for (int32_t i = 0; i < K; ++i) {
        if (act_threshold > 0.0f && std::fabs(x[i]) < act_threshold) {
            x_q[i] = 0;
        } else {
            x_q[i] = static_cast<int16_t>(std::lrintf(x[i] * q_scale));
        }
    }

    std::vector<int32_t> y_i32(static_cast<size_t>(M));
    int32_t rc = leo_core_ternary_lut_gemv_i16(
        packed_w, x_q.data(), y_i32.data(), M, K, 0, active_groups_out, skipped_groups_out
    );
    if (rc < 0) return rc;

    #pragma omp parallel for schedule(static) if(M >= 256)
    for (int32_t r = 0; r < M; ++r) {
        out[r] = static_cast<float>(y_i32[r]) * deq_scale * row_scales[r];
    }
    return rc;
}

LEO_CORE_API void leo_core_tmac_gemv_2bit_f32(
    const uint8_t *packed_2bit,
    const float *row_scales,
    const float *x,
    float *out,
    int32_t M,
    int32_t K
) {
    if (!packed_2bit || !row_scales || !x || !out || M <= 0 || K <= 0) return;
    const int32_t bytes_per_row = (K + 3) / 4;

#if LEO_X86 && defined(__AVX2__)
    const __m256i mask2 = _mm256_set1_epi8(0x03);
    /* Code 0 -> -1, 1 -> 0, 2 -> +1, 3 -> 0 (matches native_runtime_bridge.py) */
    const __m256i w_lut = _mm256_setr_epi8(
        -1, 0, 1, 0, -1, 0, 1, 0, -1, 0, 1, 0, -1, 0, 1, 0,
        -1, 0, 1, 0, -1, 0, 1, 0, -1, 0, 1, 0, -1, 0, 1, 0
    );
    #pragma omp parallel for schedule(static) if(M >= 64)
    for (int32_t r = 0; r < M; ++r) {
        const uint8_t *wrow = packed_2bit + static_cast<size_t>(r) * static_cast<size_t>(bytes_per_row);
        __m256 accv = _mm256_setzero_ps();
        int32_t c = 0;
        for (; c + 31 < K; c += 32) {
            uint8_t idx_buf[32];
            int32_t p = c >> 2;
            for (int i = 0; i < 8; ++i) {
                uint8_t b = wrow[p + i];
                idx_buf[i * 4 + 0] = b & 0x03u;
                idx_buf[i * 4 + 1] = (b >> 2) & 0x03u;
                idx_buf[i * 4 + 2] = (b >> 4) & 0x03u;
                idx_buf[i * 4 + 3] = (b >> 6) & 0x03u;
            }
            __m256i w8 = _mm256_shuffle_epi8(
                w_lut, _mm256_and_si256(_mm256_loadu_si256(reinterpret_cast<const __m256i *>(idx_buf)), mask2)
            );
            __m128i lo16 = _mm256_castsi256_si128(w8);
            __m128i hi16 = _mm256_extracti128_si256(w8, 1);

            __m256 w0 = _mm256_cvtepi32_ps(_mm256_cvtepi8_epi32(lo16));
            __m256 w1 = _mm256_cvtepi32_ps(_mm256_cvtepi8_epi32(_mm_srli_si128(lo16, 8)));
            __m256 w2 = _mm256_cvtepi32_ps(_mm256_cvtepi8_epi32(hi16));
            __m256 w3 = _mm256_cvtepi32_ps(_mm256_cvtepi8_epi32(_mm_srli_si128(hi16, 8)));

            accv = _mm256_fmadd_ps(w0, _mm256_loadu_ps(x + c + 0), accv);
            accv = _mm256_fmadd_ps(w1, _mm256_loadu_ps(x + c + 8), accv);
            accv = _mm256_fmadd_ps(w2, _mm256_loadu_ps(x + c + 16), accv);
            accv = _mm256_fmadd_ps(w3, _mm256_loadu_ps(x + c + 24), accv);
        }
        float buf[8];
        _mm256_storeu_ps(buf, accv);
        float acc = (buf[0] + buf[1]) + (buf[2] + buf[3]) + (buf[4] + buf[5]) + (buf[6] + buf[7]);
        for (; c < K; ++c) {
            int8_t code = static_cast<int8_t>((wrow[c >> 2] >> ((c & 3) * 2)) & 0x03u);
            int8_t w = (code == 3) ? 0 : static_cast<int8_t>(code - 1);
            if (w == 1) acc += x[c];
            else if (w == -1) acc -= x[c];
        }
        out[r] = acc * row_scales[r];
    }
#else
    for (int32_t r = 0; r < M; ++r) {
        const uint8_t *wrow = packed_2bit + static_cast<size_t>(r) * static_cast<size_t>(bytes_per_row);
        float acc = 0.0f;
        for (int32_t c = 0; c < K; ++c) {
            int8_t code = static_cast<int8_t>((wrow[c >> 2] >> ((c & 3) * 2)) & 0x03u);
            int8_t w = (code == 3) ? 0 : static_cast<int8_t>(code - 1);
            if (w == 1) acc += x[c];
            else if (w == -1) acc -= x[c];
        }
        out[r] = acc * row_scales[r];
    }
#endif
}

/* ── Pillar 1B: Lossless 1.60 bpw (I1) 5-weight/byte VecLUT (1->16) ─────── */

LEO_CORE_API int32_t leo_core_pack_veclut_160bpw(
    const int8_t *w_row_major,
    uint8_t *codes_out,
    int32_t M,
    int32_t K
) {
    if (!w_row_major || !codes_out || M <= 0 || K <= 0 || (K % 5) != 0) return -1;
    const int32_t n_groups = K / 5;
    #pragma omp parallel for schedule(static) if(M >= 64)
    for (int32_t r = 0; r < M; ++r) {
        const int8_t *w = w_row_major + static_cast<size_t>(r) * static_cast<size_t>(K);
        uint8_t *dst = codes_out + static_cast<size_t>(r) * static_cast<size_t>(n_groups);
        for (int32_t g = 0; g < n_groups; ++g) {
            const int8_t *wg = w + g * 5;
            uint32_t code = static_cast<uint32_t>(wg[0] + 1)
                          + 3u * static_cast<uint32_t>(wg[1] + 1)
                          + 9u * static_cast<uint32_t>(wg[2] + 1)
                          + 27u * static_cast<uint32_t>(wg[3] + 1)
                          + 81u * static_cast<uint32_t>(wg[4] + 1);
            dst[g] = static_cast<uint8_t>(code);
        }
    }
    return 0;
}

LEO_CORE_API int32_t leo_core_veclut_build_lut16(
    const int16_t *x_k16,
    int16_t *lut_out,
    int32_t K
) {
    if (!x_k16 || !lut_out || K <= 0 || (K % 5) != 0) return -1;
    const int32_t n_groups = K / 5;
    #pragma omp parallel for schedule(static) if(n_groups >= 16)
    for (int32_t g = 0; g < n_groups; ++g) {
        const int16_t *xg = x_k16 + static_cast<size_t>(g) * 5u * 16u;
        int16_t *gl = lut_out + static_cast<size_t>(g) * 243u * 16u;
        for (int code = 0; code < 243; ++code) {
            int rem = code;
            int w0 = (rem % 3) - 1; rem /= 3;
            int w1 = (rem % 3) - 1; rem /= 3;
            int w2 = (rem % 3) - 1; rem /= 3;
            int w3 = (rem % 3) - 1; rem /= 3;
            int w4 = (rem % 3) - 1;
            int16_t *dst = gl + static_cast<size_t>(code) * 16u;
            for (int n = 0; n < 16; ++n) {
                int32_t s = w0 * xg[0 * 16 + n] + w1 * xg[1 * 16 + n]
                          + w2 * xg[2 * 16 + n] + w3 * xg[3 * 16 + n]
                          + w4 * xg[4 * 16 + n];
                dst[n] = static_cast<int16_t>(s);
            }
        }
    }
    return 0;
}

LEO_CORE_API int32_t leo_core_veclut_1to16_gemm_i32(
    const uint8_t *codes,
    const int16_t *lut_tile,
    int32_t *out_i32,
    int32_t M,
    int32_t n_groups
) {
    if (!codes || !lut_tile || !out_i32 || M <= 0 || n_groups <= 0) return -1;
#if LEO_X86 && defined(__AVX2__)
    #pragma omp parallel for schedule(static) if(M >= 64)
    for (int32_t r = 0; r < M; ++r) {
        const uint8_t *crow = codes + static_cast<size_t>(r) * static_cast<size_t>(n_groups);
        __m256i acc_lo = _mm256_setzero_si256();
        __m256i acc_hi = _mm256_setzero_si256();
        for (int32_t g = 0; g < n_groups; ++g) {
            uint8_t code = crow[g];
            const int16_t *entry = lut_tile + (static_cast<size_t>(g) * 243u + static_cast<size_t>(code)) * 16u;
            __m256i v16 = _mm256_loadu_si256(reinterpret_cast<const __m256i *>(entry));
            acc_lo = _mm256_add_epi32(acc_lo, _mm256_cvtepi16_epi32(_mm256_castsi256_si128(v16)));
            acc_hi = _mm256_add_epi32(acc_hi, _mm256_cvtepi16_epi32(_mm256_extracti128_si256(v16, 1)));
        }
        int32_t *dst = out_i32 + static_cast<size_t>(r) * 16u;
        _mm256_storeu_si256(reinterpret_cast<__m256i *>(dst + 0), acc_lo);
        _mm256_storeu_si256(reinterpret_cast<__m256i *>(dst + 8), acc_hi);
    }
#else
    for (int32_t r = 0; r < M; ++r) {
        const uint8_t *crow = codes + static_cast<size_t>(r) * static_cast<size_t>(n_groups);
        int32_t acc[16] = {0};
        for (int32_t g = 0; g < n_groups; ++g) {
            const int16_t *entry = lut_tile + (static_cast<size_t>(g) * 243u + static_cast<size_t>(crow[g])) * 16u;
            for (int n = 0; n < 16; ++n) acc[n] += entry[n];
        }
        std::memcpy(out_i32 + static_cast<size_t>(r) * 16u, acc, 16 * sizeof(int32_t));
    }
#endif
    return 0;
}

/* ── Pillar 1C: INT8 GEMV (runtime AVX-VNNI / AVX2 exact fallback) ──────── */

LEO_CORE_API int32_t leo_core_int8_gemv(
    const uint8_t *x_u8,
    const int8_t *w_s8,
    int32_t *y_i32,
    int32_t M,
    int32_t K,
    int32_t *used_vnni_out
) {
    if (!x_u8 || !w_s8 || !y_i32 || M <= 0 || K <= 0) return -1;
#if LEO_X86 && defined(__AVX2__)
    if (probe_isa_flags_once() & LEO_ISA_AVX_VNNI) {
        int8_gemv_vnni_impl(x_u8, w_s8, y_i32, M, K);
        if (used_vnni_out) *used_vnni_out = 1;
        return 0;
    }
    if (used_vnni_out) *used_vnni_out = 0;
    /* Exact overflow-free AVX2 fallback: split into 16-bit lanes via maddubs?
       Wait: 255 * 128 + 255 * 128 = 65280 saturates signed int16! So use exact int32 widen. */
    #pragma omp parallel for schedule(static) if(M >= 64)
    for (int32_t r = 0; r < M; ++r) {
        const int8_t *wrow = w_s8 + static_cast<size_t>(r) * static_cast<size_t>(K);
        __m256i accv = _mm256_setzero_si256();
        int32_t c = 0;
        for (; c + 15 < K; c += 16) {
            __m128i xu = _mm_loadu_si128(reinterpret_cast<const __m128i *>(x_u8 + c));
            __m128i ws = _mm_loadu_si128(reinterpret_cast<const __m128i *>(wrow + c));
            __m256i x0 = _mm256_cvtepu8_epi32(xu);
            __m256i w0 = _mm256_cvtepi8_epi32(ws);
            __m256i x1 = _mm256_cvtepu8_epi32(_mm_srli_si128(xu, 8));
            __m256i w1 = _mm256_cvtepi8_epi32(_mm_srli_si128(ws, 8));
            accv = _mm256_add_epi32(accv, _mm256_mullo_epi32(x0, w0));
            accv = _mm256_add_epi32(accv, _mm256_mullo_epi32(x1, w1));
        }
        int32_t buf[8];
        _mm256_storeu_si256(reinterpret_cast<__m256i *>(buf), accv);
        int32_t acc = 0;
        for (int i = 0; i < 8; ++i) acc += buf[i];
        for (; c < K; ++c) acc += static_cast<int32_t>(x_u8[c]) * static_cast<int32_t>(wrow[c]);
        y_i32[r] = acc;
    }
#else
    if (used_vnni_out) *used_vnni_out = 0;
    for (int32_t r = 0; r < M; ++r) {
        const int8_t *wrow = w_s8 + static_cast<size_t>(r) * static_cast<size_t>(K);
        int32_t acc = 0;
        for (int32_t c = 0; c < K; ++c) acc += static_cast<int32_t>(x_u8[c]) * static_cast<int32_t>(wrow[c]);
        y_i32[r] = acc;
    }
#endif
    return 0;
}

/* ── Pillar 1D: Binary Hypervector VSA Primitives ───────────────────────── */

LEO_CORE_API void leo_core_vsa_bind_xor(
    const uint64_t *a,
    const uint64_t *b,
    uint64_t *out,
    int64_t num_qwords
) {
    if (!a || !b || !out || num_qwords <= 0) return;
    int64_t i = 0;
#if LEO_X86 && defined(__AVX2__)
    for (; i + 4 <= num_qwords; i += 4) {
        __m256i va = _mm256_loadu_si256(reinterpret_cast<const __m256i *>(a + i));
        __m256i vb = _mm256_loadu_si256(reinterpret_cast<const __m256i *>(b + i));
        _mm256_storeu_si256(reinterpret_cast<__m256i *>(out + i), _mm256_xor_si256(va, vb));
    }
#endif
    for (; i < num_qwords; ++i) {
        out[i] = a[i] ^ b[i];
    }
}

LEO_CORE_API void leo_core_vsa_permute_rotl(
    const uint64_t *in,
    uint64_t *out,
    int64_t num_qwords,
    int64_t bit_shift
) {
    if (!in || !out || num_qwords <= 0) return;
    const int64_t total_bits = num_qwords * 64;
    int64_t s = bit_shift % total_bits;
    if (s < 0) s += total_bits;
    if (s == 0) {
        if (in != out) std::memcpy(out, in, static_cast<size_t>(num_qwords) * sizeof(uint64_t));
        return;
    }
    const int64_t word_shift = s / 64;
    const int64_t inner = s % 64;
    std::vector<uint64_t> tmp;
    const uint64_t *src = in;
    if (in == out) {
        tmp.assign(in, in + num_qwords);
        src = tmp.data();
    }
    if (inner == 0) {
        for (int64_t i = 0; i < num_qwords; ++i) {
            int64_t dst_i = (i + word_shift) % num_qwords;
            out[dst_i] = src[i];
        }
    } else {
        const int64_t inv = 64 - inner;
        for (int64_t i = 0; i < num_qwords; ++i) {
            int64_t lo_i = (i - word_shift) % num_qwords;
            if (lo_i < 0) lo_i += num_qwords;
            int64_t hi_i = (lo_i - 1) % num_qwords;
            if (hi_i < 0) hi_i += num_qwords;
            out[i] = (src[lo_i] << inner) | (src[hi_i] >> inv);
        }
    }
}

LEO_CORE_API uint64_t leo_core_vsa_hamming(
    const uint64_t *a,
    const uint64_t *b,
    int64_t num_qwords
) {
    if (!a || !b || num_qwords <= 0) return 0;
    uint64_t dist = 0;
    int64_t i = 0;
#if LEO_X86 && defined(__AVX2__)
    for (; i + 4 <= num_qwords; i += 4) {
        __m256i va = _mm256_loadu_si256(reinterpret_cast<const __m256i *>(a + i));
        __m256i vb = _mm256_loadu_si256(reinterpret_cast<const __m256i *>(b + i));
        __m256i vx = _mm256_xor_si256(va, vb);
        alignas(32) uint64_t q[4];
        _mm256_store_si256(reinterpret_cast<__m256i *>(q), vx);
        dist += static_cast<uint64_t>(__builtin_popcountll(q[0]));
        dist += static_cast<uint64_t>(__builtin_popcountll(q[1]));
        dist += static_cast<uint64_t>(__builtin_popcountll(q[2]));
        dist += static_cast<uint64_t>(__builtin_popcountll(q[3]));
    }
#endif
    for (; i < num_qwords; ++i) {
        dist += static_cast<uint64_t>(__builtin_popcountll(a[i] ^ b[i]));
    }
    return dist;
}

LEO_CORE_API int32_t leo_core_vsa_bundle_majority(
    const uint64_t *vectors,
    int32_t n_vecs,
    int64_t num_qwords,
    uint64_t *out,
    uint64_t tie_seed
) {
    if (!vectors || !out || n_vecs <= 0 || num_qwords <= 0) return -1;
    const bool even_n = (n_vecs % 2) == 0;
    const int32_t half = n_vecs / 2;

    #pragma omp parallel for schedule(static) if(num_qwords >= 64)
    for (int64_t q = 0; q < num_qwords; ++q) {
        int32_t counts[64];
        std::memset(counts, 0, sizeof(counts));
        for (int32_t v = 0; v < n_vecs; ++v) {
            uint64_t word = vectors[static_cast<size_t>(v) * static_cast<size_t>(num_qwords) + static_cast<size_t>(q)];
            while (word) {
                int bit = __builtin_ctzll(word);
                counts[bit]++;
                word &= (word - 1ULL);
            }
        }
        uint64_t rng_state = tie_seed ^ (static_cast<uint64_t>(q) * 0x9E3779B97F4A7C15ULL);
        uint64_t tie_mask = even_n ? splitmix64(&rng_state) : 0ULL;
        uint64_t result = 0ULL;
        for (int bit = 0; bit < 64; ++bit) {
            if (counts[bit] > half || (even_n && counts[bit] == half && ((tie_mask >> bit) & 1ULL))) {
                result |= (1ULL << bit);
            }
        }
        out[q] = result;
    }
    return 0;
}

LEO_CORE_API int32_t leo_core_vsa_query_top1(
    const uint64_t *query,
    const uint64_t *bank,
    int32_t n_items,
    int64_t num_qwords,
    int32_t *best_idx_out,
    uint64_t *best_dist_out
) {
    if (!query || !bank || n_items <= 0 || num_qwords <= 0) return -1;
    int32_t global_idx = 0;
    uint64_t global_dist = std::numeric_limits<uint64_t>::max();

    #pragma omp parallel if(n_items >= 64)
    {
        int32_t local_idx = 0;
        uint64_t local_dist = std::numeric_limits<uint64_t>::max();
        #pragma omp for schedule(static)
        for (int32_t i = 0; i < n_items; ++i) {
            uint64_t d = leo_core_vsa_hamming(
                query,
                bank + static_cast<size_t>(i) * static_cast<size_t>(num_qwords),
                num_qwords
            );
            if (d < local_dist || (d == local_dist && i < local_idx)) {
                local_dist = d;
                local_idx = i;
            }
        }
        #pragma omp critical
        {
            if (local_dist < global_dist || (local_dist == global_dist && local_idx < global_idx)) {
                global_dist = local_dist;
                global_idx = local_idx;
            }
        }
    }
    if (best_idx_out) *best_idx_out = global_idx;
    if (best_dist_out) *best_dist_out = global_dist;
    return global_idx;
}

/* ── Pillar 1E: Utility Native Kernels ──────────────────────────────────── */

LEO_CORE_API float leo_core_shannon_entropy_bytes(const uint8_t *data, int64_t nbytes) {
    if (!data || nbytes <= 0) return 0.0f;
    uint32_t counts[256] = {0};
    for (int64_t i = 0; i < nbytes; ++i) {
        counts[data[i]]++;
    }
    double entropy = 0.0;
    const double inv_n = 1.0 / static_cast<double>(nbytes);
    for (int b = 0; b < 256; ++b) {
        if (counts[b] > 0) {
            double p = static_cast<double>(counts[b]) * inv_n;
            entropy -= p * std::log2(p);
        }
    }
    double norm = entropy / 8.0;
    if (norm < 0.0) norm = 0.0;
    if (norm > 1.0) norm = 1.0;
    return static_cast<float>(norm);
}

LEO_CORE_API float leo_core_shannon_entropy_f32(const float *data, int64_t count) {
    if (!data || count <= 0) return 0.0f;
    int64_t sample_bytes = count * static_cast<int64_t>(sizeof(float));
    if (sample_bytes > 512) sample_bytes = 512;
    return leo_core_shannon_entropy_bytes(reinterpret_cast<const uint8_t *>(data), sample_bytes);
}

LEO_CORE_API void leo_core_bilateral_3x3_f32(
    const float *in_img,
    float *out_img,
    int32_t height,
    int32_t width,
    float inv_two_sigma2
) {
    if (!in_img || !out_img || height <= 0 || width <= 0) return;
    #pragma omp parallel for schedule(static) if(height >= 64)
    for (int32_t y = 0; y < height; ++y) {
        for (int32_t x = 0; x < width; ++x) {
            float center = in_img[static_cast<size_t>(y) * width + x];
            float sum = 0.0f;
            float wsum = 0.0f;
            for (int dy = -1; dy <= 1; ++dy) {
                int32_t yy = y + dy;
                if (yy < 0) yy = 0;
                else if (yy >= height) yy = height - 1;
                const float *row = in_img + static_cast<size_t>(yy) * width;
                for (int dx = -1; dx <= 1; ++dx) {
                    int32_t xx = x + dx;
                    if (xx < 0) xx = 0;
                    else if (xx >= width) xx = width - 1;
                    float val = row[xx];
                    float diff = val - center;
                    float w = std::exp(-(diff * diff) * inv_two_sigma2);
                    sum += val * w;
                    wsum += w;
                }
            }
            out_img[static_cast<size_t>(y) * width + x] = (wsum > 0.0f) ? (sum / wsum) : center;
        }
    }
}

LEO_CORE_API void leo_core_mezo_perturb_f32(float *weights, int64_t n, uint64_t seed, float scale) {
    if (!weights || n <= 0) return;
    #pragma omp parallel for schedule(static) if(n >= 4096)
    for (int64_t i = 0; i < n; ++i) {
        uint64_t st = seed ^ (static_cast<uint64_t>(i) * 0x9E3779B97F4A7C15ULL);
        uint64_t r = splitmix64(&st);
        weights[i] += (r & 1ULL) ? scale : -scale;
    }
}

LEO_CORE_API int32_t leo_core_fwht_f32(float *data, int64_t n) {
    if (!data || n <= 0 || (n & (n - 1)) != 0) return -1;
    for (int64_t len = 1; len < n; len <<= 1) {
        for (int64_t i = 0; i < n; i += (len << 1)) {
            int64_t j = 0;
#if LEO_X86 && defined(__AVX2__)
            for (; j + 8 <= len; j += 8) {
                __m256 u = _mm256_loadu_ps(data + i + j);
                __m256 v = _mm256_loadu_ps(data + i + len + j);
                _mm256_storeu_ps(data + i + j, _mm256_add_ps(u, v));
                _mm256_storeu_ps(data + i + len + j, _mm256_sub_ps(u, v));
            }
#endif
            for (; j < len; ++j) {
                float u = data[i + j];
                float v = data[i + len + j];
                data[i + j] = u + v;
                data[i + len + j] = u - v;
            }
        }
    }
    return 0;
}

/* ── Pillar 4A: Incremental Dirty-DAG Engine ────────────────────────────── */

LEO_CORE_API void *leo_dag_create(int32_t max_nodes, int32_t block_dim) {
    if (max_nodes <= 0 || block_dim <= 0) return nullptr;
    auto *dag = new LeoDirtyDag();
    dag->max_nodes = max_nodes;
    dag->block_dim = block_dim;
    dag->nodes.reserve(static_cast<size_t>(max_nodes));
    return dag;
}

LEO_CORE_API void leo_dag_destroy(void *handle) {
    if (!handle) return;
    delete static_cast<LeoDirtyDag *>(handle);
}

LEO_CORE_API int32_t leo_dag_add_node(
    void *handle,
    int32_t op_kind,
    float param_a,
    float param_b,
    const float *init_data,
    int32_t len
) {
    if (!handle) return -1;
    auto *dag = static_cast<LeoDirtyDag *>(handle);
    if (dag->finalized || static_cast<int32_t>(dag->nodes.size()) >= dag->max_nodes) return -2;
    DagNode nd;
    nd.op_kind = op_kind;
    nd.param_a = param_a;
    nd.param_b = param_b;
    nd.state.assign(static_cast<size_t>(dag->block_dim), 0.0f);
    if (init_data && len > 0) {
        int32_t copy_n = std::min(len, dag->block_dim);
        std::memcpy(nd.state.data(), init_data, static_cast<size_t>(copy_n) * sizeof(float));
    }
    dag->recompute_bounds_and_hash(nd);
    nd.dirty.store(1, std::memory_order_release);
    int32_t id = static_cast<int32_t>(dag->nodes.size());
    dag->nodes.push_back(std::move(nd));
    return id;
}

LEO_CORE_API int32_t leo_dag_add_edge(void *handle, int32_t src_id, int32_t dst_id) {
    if (!handle) return -1;
    auto *dag = static_cast<LeoDirtyDag *>(handle);
    if (dag->finalized) return -2;
    int32_t n = static_cast<int32_t>(dag->nodes.size());
    if (src_id < 0 || src_id >= n || dst_id < 0 || dst_id >= n || src_id == dst_id) return -3;
    dag->nodes[src_id].children.push_back(dst_id);
    dag->nodes[dst_id].parents.push_back(src_id);
    return 0;
}

LEO_CORE_API int32_t leo_dag_finalize(void *handle) {
    if (!handle) return -1;
    auto *dag = static_cast<LeoDirtyDag *>(handle);
    int32_t n = static_cast<int32_t>(dag->nodes.size());
    std::vector<int32_t> indeg(static_cast<size_t>(n), 0);
    for (int32_t i = 0; i < n; ++i) {
        indeg[i] = static_cast<int32_t>(dag->nodes[i].parents.size());
    }
    std::queue<int32_t> q;
    for (int32_t i = 0; i < n; ++i) {
        if (indeg[i] == 0) q.push(i);
    }
    dag->topo_order.clear();
    dag->topo_order.reserve(static_cast<size_t>(n));
    while (!q.empty()) {
        int32_t u = q.front();
        q.pop();
        dag->topo_order.push_back(u);
        for (int32_t v : dag->nodes[u].children) {
            if (--indeg[v] == 0) q.push(v);
        }
    }
    if (static_cast<int32_t>(dag->topo_order.size()) != n) {
        return -4; /* cycle detected */
    }
    dag->topo_pos.assign(static_cast<size_t>(n), 0);
    for (int32_t idx = 0; idx < n; ++idx) {
        dag->topo_pos[dag->topo_order[idx]] = idx;
    }
    dag->in_queue.assign(static_cast<size_t>(n), 0);
    dag->finalized = true;
    return 0;
}

LEO_CORE_API int32_t leo_dag_update_input(
    void *handle,
    int32_t node_id,
    const float *data,
    int32_t len
) {
    if (!handle || !data) return -1;
    auto *dag = static_cast<LeoDirtyDag *>(handle);
    if (node_id < 0 || node_id >= static_cast<int32_t>(dag->nodes.size()) || len != dag->block_dim) return -2;
    DagNode &nd = dag->nodes[node_id];
    uint64_t new_hash = fnv1a_64_bytes(data, static_cast<size_t>(len) * sizeof(float));
    if (new_hash == nd.content_hash && std::memcmp(nd.state.data(), data, static_cast<size_t>(len) * sizeof(float)) == 0) {
        return 0; /* exact unchanged block: zero dirty propagation */
    }
    std::memcpy(nd.state.data(), data, static_cast<size_t>(len) * sizeof(float));
    float mn = data[0], mx = data[0];
    for (int32_t i = 1; i < len; ++i) {
        if (data[i] < mn) mn = data[i];
        if (data[i] > mx) mx = data[i];
    }
    nd.min_val = mn;
    nd.max_val = mx;
    nd.content_hash = new_hash;
    nd.version++;
    nd.dirty.store(1, std::memory_order_release);
    for (int32_t child : nd.children) {
        dag->nodes[child].dirty.store(1, std::memory_order_release);
    }
    return 1; /* marked dirty */
}

LEO_CORE_API int32_t leo_dag_step_dirty(
    void *handle,
    int32_t *out_nodes_evaluated,
    int32_t *out_nodes_skipped,
    int32_t *out_symbolic_exits
) {
    if (!handle) return -1;
    auto *dag = static_cast<LeoDirtyDag *>(handle);
    if (!dag->finalized) return -2;

    const int32_t n = static_cast<int32_t>(dag->nodes.size());
    /* Min-heap keyed by topological index guarantees parents evaluate before children in O(Delta log Delta) */
    auto cmp = [&](int32_t a, int32_t b) { return dag->topo_pos[a] > dag->topo_pos[b]; };
    std::priority_queue<int32_t, std::vector<int32_t>, decltype(cmp)> pq(cmp);
    std::fill(dag->in_queue.begin(), dag->in_queue.end(), 0);

    for (int32_t i = 0; i < n; ++i) {
        if (dag->nodes[i].dirty.load(std::memory_order_acquire) != 0) {
            pq.push(i);
            dag->in_queue[i] = 1;
        }
    }

    int32_t evaluated = 0;
    int32_t symbolic_exits = 0;
    while (!pq.empty()) {
        int32_t u = pq.top();
        pq.pop();
        dag->in_queue[u] = 0;
        DagNode &nd = dag->nodes[u];
        uint64_t prev_hash = nd.content_hash;
        bool was_sym = dag->eval_node(u, true);
        nd.dirty.store(0, std::memory_order_release);
        if (was_sym) {
            symbolic_exits++;
        } else if (nd.op_kind != LEO_DAG_OP_INPUT) {
            evaluated++;
        }
        if (nd.content_hash != prev_hash || nd.op_kind == LEO_DAG_OP_INPUT) {
            for (int32_t c : nd.children) {
                dag->nodes[c].dirty.store(1, std::memory_order_release);
                if (!dag->in_queue[c]) {
                    pq.push(c);
                    dag->in_queue[c] = 1;
                }
            }
        }
    }

    if (out_nodes_evaluated) *out_nodes_evaluated = evaluated;
    if (out_symbolic_exits) *out_symbolic_exits = symbolic_exits;
    if (out_nodes_skipped) *out_nodes_skipped = n - evaluated - symbolic_exits;
    return 0;
}

LEO_CORE_API int32_t leo_dag_step_full_baseline(void *handle, int32_t *out_nodes_evaluated) {
    if (!handle) return -1;
    auto *dag = static_cast<LeoDirtyDag *>(handle);
    if (!dag->finalized) return -2;
    int32_t evaluated = 0;
    for (int32_t u : dag->topo_order) {
        dag->eval_node(u, false);
        dag->nodes[u].dirty.store(0, std::memory_order_release);
        if (dag->nodes[u].op_kind != LEO_DAG_OP_INPUT) evaluated++;
    }
    if (out_nodes_evaluated) *out_nodes_evaluated = evaluated;
    return 0;
}

LEO_CORE_API int32_t leo_dag_get_node_state(void *handle, int32_t node_id, float *out_buf, int32_t len) {
    if (!handle || !out_buf) return -1;
    auto *dag = static_cast<LeoDirtyDag *>(handle);
    if (node_id < 0 || node_id >= static_cast<int32_t>(dag->nodes.size()) || len != dag->block_dim) return -2;
    std::memcpy(out_buf, dag->nodes[node_id].state.data(), static_cast<size_t>(len) * sizeof(float));
    return 0;
}

LEO_CORE_API uint64_t leo_dag_get_node_hash(void *handle, int32_t node_id) {
    if (!handle) return 0;
    auto *dag = static_cast<LeoDirtyDag *>(handle);
    if (node_id < 0 || node_id >= static_cast<int32_t>(dag->nodes.size())) return 0;
    return dag->nodes[node_id].content_hash;
}

/* ── Pillar 4B: Entropy-Gated Lossless Residual Delta Packer ────────────── */
/* Header format (16 bytes): magic('LDLT' = 0x544C444C), mode(u32), n(u32), payload_bytes(u32) */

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
) {
    if (!curr || !pred || !out_buf || n <= 0) return -1;
    const int32_t raw_bytes = n * 4;
    if (out_cap < 16 + raw_bytes) return -2;

    std::vector<int32_t> res(static_cast<size_t>(n));
    for (int32_t i = 0; i < n; ++i) {
        /* Wrapping two's-complement difference guarantees exact lossless inverse */
        res[i] = static_cast<int32_t>(static_cast<uint32_t>(curr[i]) - static_cast<uint32_t>(pred[i]));
    }

    int64_t sample_bytes = static_cast<int64_t>(raw_bytes);
    if (sample_bytes > 4096) sample_bytes = 4096;
    float h_norm = leo_core_shannon_entropy_bytes(reinterpret_cast<const uint8_t *>(res.data()), sample_bytes);
    if (out_entropy) *out_entropy = h_norm;

    auto write_header = [&](uint32_t mode, uint32_t payload_len) {
        uint32_t hdr[4] = {0x544C444Cu, mode, static_cast<uint32_t>(n), payload_len};
        std::memcpy(out_buf, hdr, 16);
    };

    /* Entropy gate: bypass compression on high-entropy / incompressible residual streams */
    if (h_norm > entropy_threshold) {
        write_header(0u, static_cast<uint32_t>(raw_bytes));
        std::memcpy(out_buf + 16, res.data(), static_cast<size_t>(raw_bytes));
        if (out_bytes) *out_bytes = 16 + raw_bytes;
        if (out_mode) *out_mode = 0;
        return 0;
    }

    /* Try lossless zero-RLE + ZigZag varint coding:
       Token byte tag (varint): even = 2*k (run of k zeros), odd = 2*z + 1 (non-zero zigzag value? No:
       simpler unambiguous scheme: control varint (0 -> followed by zero_run_len varint; else -> zigzag+1)). */
    int32_t pos = 16;
    bool ok = true;
    int32_t i = 0;
    while (i < n && ok) {
        if (res[i] == 0) {
            int32_t run = 0;
            while (i + run < n && res[i + run] == 0) ++run;
            ok = write_varint(out_buf, out_cap, pos, 0u)
              && write_varint(out_buf, out_cap, pos, static_cast<uint32_t>(run));
            i += run;
        } else {
            uint32_t zz = zigzag_encode_i32(res[i]);
            /* Tag = 1 if zz == 0xFFFFFFFF (escape raw 4B), else zz + 1? Better:
               tag_bit0 == 0 => zero run of length (tag >> 1) >= 1,
               tag_bit0 == 1 => literal with zigzag value? Wait: zz can be 32-bit, so encode
               control byte: 0x00 + varint(zero_run), 0x01 + varint(zz_lo), or 0x02 + 4 raw bytes?
               Even tighter: encode each token with 1-bit prefix inside first varint? Simpler & 100% overflow-free:
               if res[i]==0: write_varint(0), write_varint(run)
               else if res[i] in [-63..63]: single byte 0x80 | (zz & 0x7F) -- wait conflicts with varint!
               Use fixed tiny byte stream:
                 0x00..0x7F: wait zero-run needs varint. Let's use explicit unambiguous opcodes:
                 0x00: followed by varint(run_len)
                 0x01: followed by varint(zz)  (only when zz < (1<<28), fits safely)
                 0x02: followed by 4 raw bytes (little-endian int32) */
            if (zz < (1u << 21)) {
                out_buf[pos++] = 0x01u;
                ok = write_varint(out_buf, out_cap, pos, zz);
            } else {
                if (pos + 5 > out_cap) { ok = false; break; }
                out_buf[pos++] = 0x02u;
                std::memcpy(out_buf + pos, &res[i], 4);
                pos += 4;
            }
            ++i;
        }
        /* Bail out immediately if compressed stream stops beating raw */
        if (pos >= 16 + raw_bytes) {
            ok = false;
            break;
        }
    }

    if (ok && pos < 16 + raw_bytes) {
        write_header(1u, static_cast<uint32_t>(pos - 16));
        if (out_bytes) *out_bytes = pos;
        if (out_mode) *out_mode = 1;
        return 0;
    }

    /* Fallback to raw if encoding did not shrink */
    write_header(0u, static_cast<uint32_t>(raw_bytes));
    std::memcpy(out_buf + 16, res.data(), static_cast<size_t>(raw_bytes));
    if (out_bytes) *out_bytes = 16 + raw_bytes;
    if (out_mode) *out_mode = 0;
    return 0;
}

LEO_CORE_API int32_t leo_core_delta_unpack_i32(
    const uint8_t *in_buf,
    int32_t in_bytes,
    const int32_t *pred,
    int32_t n,
    int32_t *out_curr
) {
    if (!in_buf || !pred || !out_curr || n <= 0 || in_bytes < 16) return -1;
    uint32_t hdr[4];
    std::memcpy(hdr, in_buf, 16);
    if (hdr[0] != 0x544C444Cu || static_cast<int32_t>(hdr[2]) != n) return -2;
    const uint32_t mode = hdr[1];
    const uint32_t payload_len = hdr[3];
    if (16 + static_cast<int64_t>(payload_len) > in_bytes) return -3;

    if (mode == 0u) {
        if (payload_len != static_cast<uint32_t>(n * 4)) return -4;
        const int32_t *res = reinterpret_cast<const int32_t *>(in_buf + 16);
        for (int32_t i = 0; i < n; ++i) {
            out_curr[i] = static_cast<int32_t>(static_cast<uint32_t>(pred[i]) + static_cast<uint32_t>(res[i]));
        }
        return 0;
    }

    if (mode == 1u) {
        int32_t pos = 16;
        const int32_t end_pos = 16 + static_cast<int32_t>(payload_len);
        int32_t idx = 0;
        while (pos < end_pos && idx < n) {
            uint8_t op = in_buf[pos++];
            if (op == 0x00u) {
                uint32_t run = 0;
                if (!read_varint(in_buf, end_pos, pos, run) || idx + static_cast<int64_t>(run) > n) return -5;
                for (uint32_t k = 0; k < run; ++k) {
                    out_curr[idx] = pred[idx];
                    ++idx;
                }
            } else if (op == 0x01u) {
                uint32_t zz = 0;
                if (!read_varint(in_buf, end_pos, pos, zz)) return -6;
                int32_t d = zigzag_decode_i32(zz);
                out_curr[idx] = static_cast<int32_t>(static_cast<uint32_t>(pred[idx]) + static_cast<uint32_t>(d));
                ++idx;
            } else if (op == 0x02u) {
                if (pos + 4 > end_pos) return -7;
                int32_t d = 0;
                std::memcpy(&d, in_buf + pos, 4);
                pos += 4;
                out_curr[idx] = static_cast<int32_t>(static_cast<uint32_t>(pred[idx]) + static_cast<uint32_t>(d));
                ++idx;
            } else {
                return -8;
            }
        }
        if (idx != n) return -9;
        return 0;
    }

    return -10;
}

} /* extern "C" */
