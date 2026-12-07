/*
 * leo.c - Project LEO: Standalone Portable C99 Streaming Inference Engine
 * =========================================================================
 * Executes BitNet-b1.58 (ZeroBit Tile-Group-Major AVX2 VPSHUFB) + Sparse MoE
 * checkpoints larger than physical RAM budgets via an FNV-1a .safetensors
 * catalogue, 4096-byte aligned unbuffered NVMe 2-slot async prefetch ring,
 * LEO-BitPlane Cauchy-Schwarz exact disk-skipping LM head, optional Intel
 * UHD OpenCL zero-copy offload, and single-sweep speculative verification.
 *
 * Build (Windows MinGW/w64devkit or Linux/macOS GCC/Clang):
 *   gcc -std=c99 -O2 -s -ffp-contract=off -fno-associative-math \
 *       -mavx2 -mf16c -mfma -pthread leo.c -o leo -lm
 *
 * Deterministic FP contract:
 *   Compiled with -ffp-contract=off so scalar and AVX2 paths, all --ram
 *   presets (16M/64M/1G/2G/4G/8G/12G/full), and --spec-k verification
 *   produce byte-identical token IDs and SHA-256 digests.
 */

#ifndef _WIN32
#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif
#ifndef _GNU_SOURCE
#define _GNU_SOURCE 1
#endif
#endif

#include <ctype.h>
#include <errno.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <dlfcn.h>
#include <fcntl.h>
#include <pthread.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#endif

#if defined(__x86_64__) || defined(_M_X64) || defined(__i386__) || defined(_M_IX86)
#include <cpuid.h>
#include <immintrin.h>
#define LEO_X86 1
#else
#define LEO_X86 0
#endif

#define LEO_TILE_M          512
#define LEO_SECTOR_BYTES    4096U
#define LEO_MAX_PATH        1024
#define LEO_MAX_SHARDS      64
#define LEO_MAX_DIMS        4
#define LEO_MAX_NAME        160
#define LEO_HASH_LOAD_NUM   7
#define LEO_HASH_LOAD_DEN   10

/* ========================================================================= */
/* 1. Platform Timing, Aligned Alloc, Memory Tracking, Threading, CPUID      */
/* ========================================================================= */

static double leo_now_ms(void) {
#ifdef _WIN32
    static LARGE_INTEGER freq = {{0}};
    LARGE_INTEGER cnt;
    if (freq.QuadPart == 0) QueryPerformanceFrequency(&freq);
    QueryPerformanceCounter(&cnt);
    return (double)cnt.QuadPart * 1000.0 / (double)freq.QuadPart;
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1e6;
#endif
}

static size_t align_up_sz(size_t v, size_t a) {
    return (v + (a - 1U)) & ~(a - 1U);
}

static uint64_t align_down_u64(uint64_t v, uint64_t a) {
    return v & ~(a - 1ULL);
}

static void *leo_alloc_aligned(size_t nbytes, size_t alignment) {
    if (alignment < 64U) alignment = 64U;
    size_t sz = align_up_sz(nbytes == 0 ? alignment : nbytes, alignment);
#ifdef _WIN32
    return _aligned_malloc(sz, alignment);
#else
    void *ptr = NULL;
    if (posix_memalign(&ptr, alignment, sz) != 0) return NULL;
    return ptr;
#endif
}

static void leo_free_aligned(void *ptr) {
    if (!ptr) return;
#ifdef _WIN32
    _aligned_free(ptr);
#else
    free(ptr);
#endif
}

#ifdef _WIN32
typedef struct {
    DWORD  cb;
    DWORD  PageFaultCount;
    SIZE_T PeakWorkingSetSize;
    SIZE_T WorkingSetSize;
    SIZE_T QuotaPeakPagedPoolUsage;
    SIZE_T QuotaPagedPoolUsage;
    SIZE_T QuotaPeakNonPagedPoolUsage;
    SIZE_T QuotaNonPagedPoolUsage;
    SIZE_T PagefileUsage;
    SIZE_T PeakPagefileUsage;
} LeoProcessMemoryCounters;
typedef BOOL (WINAPI *PFN_K32GetProcessMemoryInfo)(HANDLE, LeoProcessMemoryCounters *, DWORD);
#endif

static uint64_t leo_peak_rss_bytes(void) {
#ifdef _WIN32
    HMODULE hk32 = GetModuleHandleA("kernel32.dll");
    if (hk32) {
        PFN_K32GetProcessMemoryInfo fn =
            (PFN_K32GetProcessMemoryInfo)(void *)GetProcAddress(hk32, "K32GetProcessMemoryInfo");
        if (fn) {
            LeoProcessMemoryCounters pmc;
            memset(&pmc, 0, sizeof(pmc));
            pmc.cb = sizeof(pmc);
            if (fn(GetCurrentProcess(), &pmc, sizeof(pmc))) {
                return (uint64_t)pmc.PeakWorkingSetSize;
            }
        }
    }
    return 0ULL;
#else
    struct rusage ru;
    if (getrusage(RUSAGE_SELF, &ru) == 0) {
#ifdef __APPLE__
        return (uint64_t)ru.ru_maxrss;
#else
        return (uint64_t)ru.ru_maxrss * 1024ULL;
#endif
    }
    return 0ULL;
#endif
}

typedef struct {
    int has_avx2;
    int has_fma;
    int has_f16c;
    int has_avx_vnni;
    int has_avx512;
    int has_amx;
    char vendor[16];
} LeoCpuCaps;

static LeoCpuCaps leo_detect_cpu(void) {
    LeoCpuCaps c;
    memset(&c, 0, sizeof(c));
#if LEO_X86
    unsigned int eax = 0, ebx = 0, ecx = 0, edx = 0;
    if (__get_cpuid(0, &eax, &ebx, &ecx, &edx)) {
        memcpy(c.vendor + 0, &ebx, 4);
        memcpy(c.vendor + 4, &edx, 4);
        memcpy(c.vendor + 8, &ecx, 4);
        c.vendor[12] = '\0';
        unsigned int max_leaf = eax;
        if (max_leaf >= 1) {
            __get_cpuid(1, &eax, &ebx, &ecx, &edx);
            int osxsave = (ecx >> 27) & 1;
            int avx     = (ecx >> 28) & 1;
            int fma     = (ecx >> 12) & 1;
            int f16c    = (ecx >> 29) & 1;
            if (osxsave && avx) {
                uint32_t xlo = 0, xhi = 0;
                __asm__ volatile("xgetbv" : "=a"(xlo), "=d"(xhi) : "c"(0));
                if ((xlo & 0x6U) == 0x6U) {
                    if (max_leaf >= 7) {
                        __get_cpuid_count(7, 0, &eax, &ebx, &ecx, &edx);
                        c.has_avx2   = (ebx >> 5) & 1;
                        c.has_fma    = fma;
                        c.has_f16c   = f16c;
                        c.has_avx512 = ((xlo & 0xE0U) == 0xE0U) && ((ebx >> 16) & 1);
                        c.has_amx    = (edx >> 24) & 1;
                        __get_cpuid_count(7, 1, &eax, &ebx, &ecx, &edx);
                        c.has_avx_vnni = (eax >> 4) & 1;
                    }
                }
            }
        }
    }
#else
    snprintf(c.vendor, sizeof(c.vendor), "Non-x86");
#endif
    return c;
}

/* ========================================================================= */
/* 2. Minimal Standalone SHA-256 (exact token-ID & byte-parity proof)        */
/* ========================================================================= */

typedef struct {
    uint32_t state[8];
    uint64_t bitlen;
    uint8_t  data[64];
    size_t   datalen;
} LeoSha256;

static const uint32_t LEO_SHA256_K[64] = {
    0x428a2f98U,0x71374491U,0xb5c0fbcfU,0xe9b5dba5U,0x3956c25bU,0x59f111f1U,0x923f82a4U,0xab1c5ed5U,
    0xd807aa98U,0x12835b01U,0x243185beU,0x550c7dc3U,0x72be5d74U,0x80deb1feU,0x9bdc06a7U,0xc19bf174U,
    0xe49b69c1U,0xefbe4786U,0x0fc19dc6U,0x240ca1ccU,0x2de92c6fU,0x4a7484aaU,0x5cb0a9dcU,0x76f988daU,
    0x983e5152U,0xa831c66dU,0xb00327c8U,0xbf597fc7U,0xc6e00bf3U,0xd5a79147U,0x06ca6351U,0x14292967U,
    0x27b70a85U,0x2e1b2138U,0x4d2c6dfcU,0x53380d13U,0x650a7354U,0x766a0abbU,0x81c2c92eU,0x92722c85U,
    0xa2bfe8a1U,0xa81a664bU,0xc24b8b70U,0xc76c51a3U,0xd192e819U,0xd6990624U,0xf40e3585U,0x106aa070U,
    0x19a4c116U,0x1e376c08U,0x2748774cU,0x34b0bcb5U,0x391c0cb3U,0x4ed8aa4aU,0x5b9cca4fU,0x682e6ff3U,
    0x748f82eeU,0x78a5636fU,0x84c87814U,0x8cc70208U,0x90befffaU,0xa4506cebU,0xbef9a3f7U,0xc67178f2U
};

static inline uint32_t rotr32(uint32_t x, uint32_t n) { return (x >> n) | (x << (32U - n)); }

static void sha256_transform(LeoSha256 *ctx, const uint8_t data[64]) {
    uint32_t m[64];
    for (int i = 0, j = 0; i < 16; ++i, j += 4) {
        m[i] = ((uint32_t)data[j] << 24) | ((uint32_t)data[j + 1] << 16) |
               ((uint32_t)data[j + 2] << 8) | ((uint32_t)data[j + 3]);
    }
    for (int i = 16; i < 64; ++i) {
        uint32_t s0 = rotr32(m[i - 15], 7) ^ rotr32(m[i - 15], 18) ^ (m[i - 15] >> 3);
        uint32_t s1 = rotr32(m[i - 2], 17) ^ rotr32(m[i - 2], 19) ^ (m[i - 2] >> 10);
        m[i] = m[i - 16] + s0 + m[i - 7] + s1;
    }
    uint32_t a = ctx->state[0], b = ctx->state[1], c = ctx->state[2], d = ctx->state[3];
    uint32_t e = ctx->state[4], f = ctx->state[5], g = ctx->state[6], h = ctx->state[7];
    for (int i = 0; i < 64; ++i) {
        uint32_t S1 = rotr32(e, 6) ^ rotr32(e, 11) ^ rotr32(e, 25);
        uint32_t ch = (e & f) ^ ((~e) & g);
        uint32_t t1 = h + S1 + ch + LEO_SHA256_K[i] + m[i];
        uint32_t S0 = rotr32(a, 2) ^ rotr32(a, 13) ^ rotr32(a, 22);
        uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
        uint32_t t2 = S0 + maj;
        h = g; g = f; f = e; e = d + t1;
        d = c; c = b; b = a; a = t1 + t2;
    }
    ctx->state[0] += a; ctx->state[1] += b; ctx->state[2] += c; ctx->state[3] += d;
    ctx->state[4] += e; ctx->state[5] += f; ctx->state[6] += g; ctx->state[7] += h;
}

static void sha256_init(LeoSha256 *ctx) {
    ctx->datalen = 0; ctx->bitlen = 0;
    ctx->state[0] = 0x6a09e667U; ctx->state[1] = 0xbb67ae85U;
    ctx->state[2] = 0x3c6ef372U; ctx->state[3] = 0xa54ff53aU;
    ctx->state[4] = 0x510e527fU; ctx->state[5] = 0x9b05688cU;
    ctx->state[6] = 0x1f83d9abU; ctx->state[7] = 0x5be0cd19U;
}

static void sha256_update(LeoSha256 *ctx, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    for (size_t i = 0; i < len; ++i) {
        ctx->data[ctx->datalen++] = p[i];
        if (ctx->datalen == 64U) {
            sha256_transform(ctx, ctx->data);
            ctx->bitlen += 512ULL;
            ctx->datalen = 0;
        }
    }
}

static void sha256_hex(const void *buf, size_t len, char out_hex[65]) {
    LeoSha256 ctx;
    sha256_init(&ctx);
    sha256_update(&ctx, buf, len);
    size_t i = ctx.datalen;
    if (ctx.datalen < 56U) {
        ctx.data[i++] = 0x80U;
        while (i < 56U) ctx.data[i++] = 0;
    } else {
        ctx.data[i++] = 0x80U;
        while (i < 64U) ctx.data[i++] = 0;
        sha256_transform(&ctx, ctx.data);
        memset(ctx.data, 0, 56U);
    }
    ctx.bitlen += (uint64_t)ctx.datalen * 8ULL;
    for (int k = 0; k < 8; ++k) {
        ctx.data[63 - k] = (uint8_t)((ctx.bitlen >> (k * 8)) & 0xFFU);
    }
    sha256_transform(&ctx, ctx.data);
    static const char hex[] = "0123456789abcdef";
    for (int j = 0; j < 8; ++j) {
        for (int b = 3; b >= 0; --b) {
            uint8_t v = (uint8_t)((ctx.state[j] >> (b * 8)) & 0xFFU);
            out_hex[j * 8 + (3 - b) * 2 + 0] = hex[v >> 4];
            out_hex[j * 8 + (3 - b) * 2 + 1] = hex[v & 0x0F];
        }
    }
    out_hex[64] = '\0';
}

/* ========================================================================= */
/* 3. FNV-1a 64-Bit Tensor Index + Strict SafeTensors & config.json Parsers  */
/* ========================================================================= */

typedef enum {
    DTYPE_UNKNOWN = 0,
    DTYPE_F32 = 1,
    DTYPE_F16 = 2,
    DTYPE_BF16 = 3,
    DTYPE_U8 = 4,
    DTYPE_I8 = 5,
    DTYPE_I32 = 6
} LeoDType;

static size_t dtype_itemsize(LeoDType dt) {
    switch (dt) {
        case DTYPE_F32: case DTYPE_I32: return 4;
        case DTYPE_F16: case DTYPE_BF16: return 2;
        case DTYPE_U8:  case DTYPE_I8:  return 1;
        default: return 0;
    }
}

static LeoDType parse_dtype_str(const char *s) {
    if (strcmp(s, "F32") == 0)  return DTYPE_F32;
    if (strcmp(s, "F16") == 0)  return DTYPE_F16;
    if (strcmp(s, "BF16") == 0) return DTYPE_BF16;
    if (strcmp(s, "U8") == 0)   return DTYPE_U8;
    if (strcmp(s, "I8") == 0)   return DTYPE_I8;
    if (strcmp(s, "I32") == 0)  return DTYPE_I32;
    return DTYPE_UNKNOWN;
}

static uint64_t fnv1a_64(const char *s) {
    uint64_t h = 14695981039346656037ULL;
    while (*s) {
        h ^= (uint8_t)(*s++);
        h *= 1099511628211ULL;
    }
    return h;
}

typedef struct {
    char     name[LEO_MAX_NAME];
    uint64_t hash;
    uint32_t shard_idx;
    uint64_t file_offset;
    uint64_t nbytes;
    LeoDType dtype;
    int      ndim;
    uint64_t shape[LEO_MAX_DIMS];
    int      occupied;
} LeoTensorMeta;

typedef struct {
    char     path[LEO_MAX_PATH];
    uint64_t file_size;
    uint64_t data_base_offset;
#ifdef _WIN32
    HANDLE   h_direct;
    HANDLE   h_buffered;
    int      is_unbuffered_ok;
#else
    int      fd_direct;
    int      fd_buffered;
    int      is_unbuffered_ok;
#endif
} LeoShardFile;

typedef struct {
    LeoShardFile   shards[LEO_MAX_SHARDS];
    uint32_t       num_shards;
    LeoTensorMeta *buckets;
    size_t         capacity;
    size_t         count;
    uint64_t       total_weight_bytes;
} LeoCatalogue;

typedef struct {
    int   hidden_size;
    int   intermediate_size;
    int   num_hidden_layers;
    int   vocab_size;
    int   num_local_experts;
    int   num_experts_per_tok;
    int   tile_m;
    int   draft_rank;
    float rms_norm_eps;
    char  weight_format[32];
} LeoModelConfig;

static const char *skip_ws(const char *p);
static const char *parse_json_str(const char *p, char *out, size_t cap);
static const char *parse_json_u64(const char *p, uint64_t *val);
static const char *parse_json_float(const char *p, float *val);
static const char *skip_json_value(const char *p);

static const char *parse_json_str_or_u64(const char *p, uint64_t *val) {
    p = skip_ws(p);
    if (*p == '"') {
        char buf[64];
        const char *nxt = parse_json_str(p, buf, sizeof(buf));
        if (!nxt) return NULL;
        char *ep = NULL;
        unsigned long long v = strtoull(buf, &ep, 10);
        if (ep == buf || *ep != '\0') return NULL;
        *val = (uint64_t)v;
        return nxt;
    }
    return parse_json_u64(p, val);
}

static int validate_model_config(const LeoModelConfig *cfg, int mask) {
    if ((mask & 0x3F) != 0x3F) {
        return -10;
    }
    if (cfg->hidden_size <= 0 || cfg->hidden_size > 65536 || (cfg->hidden_size % 4) != 0 ||
        (cfg->hidden_size % LEO_TILE_M) != 0) {
        fprintf(stderr, "[ERROR] Invalid hidden_size/d_model=%d (must be positive multiple of 512, <=65536)\n",
                cfg->hidden_size);
        return -11;
    }
    if (cfg->intermediate_size <= 0 || cfg->intermediate_size > 131072 ||
        (cfg->intermediate_size % LEO_TILE_M) != 0 || (cfg->intermediate_size % 4) != 0) {
        fprintf(stderr, "[ERROR] Invalid intermediate_size/d_ff=%d (must be multiple of 512, <=131072)\n",
                cfg->intermediate_size);
        return -12;
    }
    if (cfg->num_hidden_layers <= 0 || cfg->num_hidden_layers > 256 ||
        cfg->vocab_size <= 0 || cfg->vocab_size > 1000000 ||
        cfg->num_local_experts <= 0 || cfg->num_local_experts > 512 ||
        cfg->num_experts_per_tok <= 0 || cfg->num_experts_per_tok > cfg->num_local_experts ||
        cfg->tile_m != LEO_TILE_M || !(cfg->rms_norm_eps > 0.0f && cfg->rms_norm_eps < 0.1f)) {
        fprintf(stderr, "[ERROR] Model architecture bounds check failed.\n");
        return -13;
    }
    return 0;
}

static const char *parse_config_object(const char *p, LeoModelConfig *cfg, int *out_mask) {
    memset(cfg, 0, sizeof(*cfg));
    cfg->rms_norm_eps = 1e-5f;
    cfg->tile_m = LEO_TILE_M;
    snprintf(cfg->weight_format, sizeof(cfg->weight_format), "zerobit_ternary");

    int mask = 0;
    p = skip_ws(p);
    if (*p != '{') return NULL;
    ++p;
    while (*p) {
        p = skip_ws(p);
        if (*p == '}') { ++p; break; }
        if (*p == ',') { ++p; continue; }
        char key[128];
        p = parse_json_str(p, key, sizeof(key));
        if (!p) return NULL;
        p = skip_ws(p);
        if (*p != ':') return NULL;
        ++p;
        uint64_t uval = 0;
        if (strcmp(key, "hidden_size") == 0 || strcmp(key, "d_model") == 0) {
            p = parse_json_str_or_u64(p, &uval); if (!p) return NULL;
            cfg->hidden_size = (int)uval; mask |= 1;
        } else if (strcmp(key, "intermediate_size") == 0 || strcmp(key, "d_ff") == 0) {
            p = parse_json_str_or_u64(p, &uval); if (!p) return NULL;
            cfg->intermediate_size = (int)uval; mask |= 2;
        } else if (strcmp(key, "num_hidden_layers") == 0 || strcmp(key, "n_layers") == 0) {
            p = parse_json_str_or_u64(p, &uval); if (!p) return NULL;
            cfg->num_hidden_layers = (int)uval; mask |= 4;
        } else if (strcmp(key, "vocab_size") == 0) {
            p = parse_json_str_or_u64(p, &uval); if (!p) return NULL;
            cfg->vocab_size = (int)uval; mask |= 8;
        } else if (strcmp(key, "num_local_experts") == 0 || strcmp(key, "n_experts") == 0) {
            p = parse_json_str_or_u64(p, &uval); if (!p) return NULL;
            cfg->num_local_experts = (int)uval; mask |= 16;
        } else if (strcmp(key, "num_experts_per_tok") == 0 || strcmp(key, "top_k_experts") == 0) {
            p = parse_json_str_or_u64(p, &uval); if (!p) return NULL;
            cfg->num_experts_per_tok = (int)uval; mask |= 32;
        } else if (strcmp(key, "tile_m") == 0) {
            p = parse_json_str_or_u64(p, &uval); if (!p) return NULL;
            cfg->tile_m = (int)uval;
        } else if (strcmp(key, "draft_rank") == 0) {
            p = parse_json_str_or_u64(p, &uval); if (!p) return NULL;
            cfg->draft_rank = (int)uval;
        } else if (strcmp(key, "rms_norm_eps") == 0) {
            p = skip_ws(p);
            if (*p == '"') {
                char fb[32];
                p = parse_json_str(p, fb, sizeof(fb));
                if (!p) return NULL;
                cfg->rms_norm_eps = (float)strtod(fb, NULL);
            } else {
                p = parse_json_float(p, &cfg->rms_norm_eps); if (!p) return NULL;
            }
        } else if (strcmp(key, "weight_format") == 0) {
            p = parse_json_str(p, cfg->weight_format, sizeof(cfg->weight_format));
            if (!p) return NULL;
        } else {
            p = skip_json_value(p);
            if (!p) return NULL;
        }
    }
    if (out_mask) *out_mask = mask;
    return p;
}

static char *read_entire_small_file(const char *path, size_t max_bytes, size_t *out_len) {
    FILE *f = fopen(path, "rb");
    if (!f) return NULL;
    if (fseek(f, 0, SEEK_END) != 0) { fclose(f); return NULL; }
    long sz = ftell(f);
    if (sz < 0 || (uint64_t)sz > (uint64_t)max_bytes) { fclose(f); return NULL; }
    rewind(f);
    char *buf = (char *)malloc((size_t)sz + 1U);
    if (!buf) { fclose(f); return NULL; }
    size_t rd = fread(buf, 1U, (size_t)sz, f);
    fclose(f);
    if (rd != (size_t)sz) { free(buf); return NULL; }
    buf[rd] = '\0';
    if (out_len) *out_len = rd;
    return buf;
}

static const char *skip_ws(const char *p) {
    while (*p && (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r')) ++p;
    return p;
}

static const char *parse_json_str(const char *p, char *out, size_t cap) {
    p = skip_ws(p);
    if (*p != '"') return NULL;
    ++p;
    size_t idx = 0;
    while (*p && *p != '"') {
        char ch = *p++;
        if (ch == '\\' && *p) ch = *p++;
        if (idx + 1U < cap) out[idx++] = ch;
    }
    if (*p != '"') return NULL;
    out[idx] = '\0';
    return p + 1;
}

static const char *parse_json_u64(const char *p, uint64_t *val) {
    p = skip_ws(p);
    if (!isdigit((unsigned char)*p)) return NULL;
    uint64_t acc = 0;
    while (isdigit((unsigned char)*p)) {
        uint64_t d = (uint64_t)(*p - '0');
        if (acc > (UINT64_MAX - d) / 10ULL) return NULL;
        acc = acc * 10ULL + d;
        ++p;
    }
    *val = acc;
    return p;
}

static const char *parse_json_float(const char *p, float *val) {
    p = skip_ws(p);
    char *endptr = NULL;
    double d = strtod(p, &endptr);
    if (endptr == p) return NULL;
    *val = (float)d;
    return endptr;
}

static const char *skip_json_value(const char *p) {
    p = skip_ws(p);
    if (*p == '"') {
        ++p;
        while (*p && *p != '"') {
            if (*p == '\\' && p[1]) p += 2;
            else ++p;
        }
        return (*p == '"') ? p + 1 : NULL;
    }
    if (*p == '{' || *p == '[') {
        char open_c = *p, close_c = (open_c == '{') ? '}' : ']';
        int depth = 1;
        ++p;
        while (*p && depth > 0) {
            if (*p == '"') {
                p = skip_json_value(p);
                if (!p) return NULL;
                continue;
            }
            if (*p == open_c) depth++;
            else if (*p == close_c) depth--;
            ++p;
        }
        return (depth == 0) ? p : NULL;
    }
    while (*p && *p != ',' && *p != '}' && *p != ']' && !isspace((unsigned char)*p)) ++p;
    return p;
}

static int parse_config_json(const char *path, LeoModelConfig *cfg) {
    size_t len = 0;
    char *txt = read_entire_small_file(path, 4U * 1024U * 1024U, &len);
    if (!txt) {
        fprintf(stderr, "[ERROR] Cannot open config.json: %s\n", path);
        return -1;
    }
    int mask = 0;
    const char *p = parse_config_object(txt, cfg, &mask);
    free(txt);
    if (!p) return -2;
    int vrc = validate_model_config(cfg, mask);
    if (vrc == -10) {
        fprintf(stderr, "[ERROR] config.json missing required architecture fields.\n");
    }
    return vrc;
}

static int catalogue_init(LeoCatalogue *cat, size_t initial_cap) {
    memset(cat, 0, sizeof(*cat));
    size_t cap = 64U;
    while (cap < initial_cap) cap <<= 1;
    cat->buckets = (LeoTensorMeta *)calloc(cap, sizeof(LeoTensorMeta));
    if (!cat->buckets) return -1;
    cat->capacity = cap;
    return 0;
}

static int catalogue_rehash(LeoCatalogue *cat) {
    size_t new_cap = cat->capacity * 2U;
    LeoTensorMeta *nb = (LeoTensorMeta *)calloc(new_cap, sizeof(LeoTensorMeta));
    if (!nb) return -1;
    for (size_t i = 0; i < cat->capacity; ++i) {
        if (!cat->buckets[i].occupied) continue;
        size_t idx = (size_t)(cat->buckets[i].hash & (uint64_t)(new_cap - 1U));
        while (nb[idx].occupied) idx = (idx + 1U) & (new_cap - 1U);
        nb[idx] = cat->buckets[i];
    }
    free(cat->buckets);
    cat->buckets = nb;
    cat->capacity = new_cap;
    return 0;
}

static int catalogue_insert(LeoCatalogue *cat, const LeoTensorMeta *m) {
    if ((cat->count + 1U) * (size_t)LEO_HASH_LOAD_DEN >= cat->capacity * (size_t)LEO_HASH_LOAD_NUM) {
        if (catalogue_rehash(cat) != 0) return -1;
    }
    uint64_t h = fnv1a_64(m->name);
    size_t idx = (size_t)(h & (uint64_t)(cat->capacity - 1U));
    while (cat->buckets[idx].occupied) {
        if (cat->buckets[idx].hash == h && strcmp(cat->buckets[idx].name, m->name) == 0) {
            return -2; /* duplicate tensor name rejected */
        }
        idx = (idx + 1U) & (cat->capacity - 1U);
    }
    cat->buckets[idx] = *m;
    cat->buckets[idx].hash = h;
    cat->buckets[idx].occupied = 1;
    cat->count++;
    cat->total_weight_bytes += m->nbytes;
    return 0;
}

static const LeoTensorMeta *catalogue_find(const LeoCatalogue *cat, const char *name) {
    uint64_t h = fnv1a_64(name);
    size_t idx = (size_t)(h & (uint64_t)(cat->capacity - 1U));
    while (cat->buckets[idx].occupied) {
        if (cat->buckets[idx].hash == h && strcmp(cat->buckets[idx].name, name) == 0) {
            return &cat->buckets[idx];
        }
        idx = (idx + 1U) & (cat->capacity - 1U);
    }
    return NULL;
}

static int open_shard_handles(LeoShardFile *sf, const char *path) {
    memset(sf, 0, sizeof(*sf));
    snprintf(sf->path, sizeof(sf->path), "%s", path);
#ifdef _WIN32
    sf->h_buffered = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING,
                                 FILE_FLAG_OVERLAPPED | FILE_FLAG_SEQUENTIAL_SCAN, NULL);
    if (sf->h_buffered == INVALID_HANDLE_VALUE) return -1;
    LARGE_INTEGER fsz;
    if (!GetFileSizeEx(sf->h_buffered, &fsz) || fsz.QuadPart < 8) {
        CloseHandle(sf->h_buffered);
        sf->h_buffered = INVALID_HANDLE_VALUE;
        return -2;
    }
    sf->file_size = (uint64_t)fsz.QuadPart;
    sf->h_direct = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING,
                               FILE_FLAG_NO_BUFFERING | FILE_FLAG_OVERLAPPED | FILE_FLAG_RANDOM_ACCESS, NULL);
    sf->is_unbuffered_ok = (sf->h_direct != INVALID_HANDLE_VALUE) ? 1 : 0;
#else
    sf->fd_buffered = open(path, O_RDONLY);
    if (sf->fd_buffered < 0) return -1;
    struct stat st;
    if (fstat(sf->fd_buffered, &st) != 0 || st.st_size < 8) {
        close(sf->fd_buffered);
        sf->fd_buffered = -1;
        return -2;
    }
    sf->file_size = (uint64_t)st.st_size;
#ifdef O_DIRECT
    sf->fd_direct = open(path, O_RDONLY | O_DIRECT);
    sf->is_unbuffered_ok = (sf->fd_direct >= 0) ? 1 : 0;
#else
    sf->fd_direct = -1;
    sf->is_unbuffered_ok = 0;
#endif
#endif
    return 0;
}

static void catalogue_close(LeoCatalogue *cat) {
    for (uint32_t i = 0; i < cat->num_shards; ++i) {
#ifdef _WIN32
        if (cat->shards[i].h_direct && cat->shards[i].h_direct != INVALID_HANDLE_VALUE)
            CloseHandle(cat->shards[i].h_direct);
        if (cat->shards[i].h_buffered && cat->shards[i].h_buffered != INVALID_HANDLE_VALUE)
            CloseHandle(cat->shards[i].h_buffered);
#else
        if (cat->shards[i].fd_direct >= 0) close(cat->shards[i].fd_direct);
        if (cat->shards[i].fd_buffered >= 0) close(cat->shards[i].fd_buffered);
#endif
    }
    free(cat->buckets);
    memset(cat, 0, sizeof(*cat));
}

static int g_safetensors_meta_mask = 0;
static LeoModelConfig g_safetensors_meta_cfg;

static int parse_safetensors_shard(LeoCatalogue *cat, const char *path) {
    if (cat->num_shards >= LEO_MAX_SHARDS) return -1;
    uint32_t sidx = cat->num_shards;
    LeoShardFile *sf = &cat->shards[sidx];
    if (open_shard_handles(sf, path) != 0) {
        fprintf(stderr, "[ERROR] Failed opening shard: %s\n", path);
        return -2;
    }

    FILE *fp = fopen(path, "rb");
    if (!fp) return -3;
    uint8_t hdr8[8];
    if (fread(hdr8, 1U, 8U, fp) != 8U) { fclose(fp); return -4; }
    uint64_t header_len = 0;
    for (int i = 0; i < 8; ++i) header_len |= ((uint64_t)hdr8[i]) << (8 * i);
    if (header_len < 2ULL || header_len > (64ULL * 1024ULL * 1024ULL) ||
        header_len > sf->file_size - 8ULL) {
        fclose(fp);
        fprintf(stderr, "[ERROR] SafeTensors header_len=%llu out of file bounds (%llu)\n",
                (unsigned long long)header_len, (unsigned long long)sf->file_size);
        return -5;
    }
    char *hdr = (char *)malloc((size_t)header_len + 1U);
    if (!hdr) { fclose(fp); return -6; }
    if (fread(hdr, 1U, (size_t)header_len, fp) != (size_t)header_len) {
        free(hdr); fclose(fp); return -7;
    }
    fclose(fp);
    hdr[header_len] = '\0';
    sf->data_base_offset = 8ULL + header_len;
    cat->num_shards++;

    const char *p = skip_ws(hdr);
    if (*p != '{') { free(hdr); return -8; }
    ++p;
    while (*p) {
        p = skip_ws(p);
        if (*p == '}') break;
        if (*p == ',') { ++p; continue; }
        char tname[LEO_MAX_NAME];
        p = parse_json_str(p, tname, sizeof(tname));
        if (!p) { free(hdr); return -9; }
        p = skip_ws(p);
        if (*p != ':') { free(hdr); return -10; }
        ++p;
        if (strcmp(tname, "__metadata__") == 0) {
            LeoModelConfig tmp_cfg;
            int tmp_mask = 0;
            const char *mp = parse_config_object(p, &tmp_cfg, &tmp_mask);
            if (!mp) { free(hdr); return -11; }
            if (tmp_mask != 0) {
                g_safetensors_meta_cfg = tmp_cfg;
                g_safetensors_meta_mask = tmp_mask;
            }
            p = mp;
            continue;
        }
        p = skip_ws(p);
        if (*p != '{') { free(hdr); return -12; }
        ++p;

        LeoTensorMeta tm;
        memset(&tm, 0, sizeof(tm));
        snprintf(tm.name, sizeof(tm.name), "%s", tname);
        tm.shard_idx = sidx;
        int got_dt = 0, got_shape = 0, got_off = 0;
        uint64_t off0 = 0, off1 = 0;

        while (*p) {
            p = skip_ws(p);
            if (*p == '}') { ++p; break; }
            if (*p == ',') { ++p; continue; }
            char k[64];
            p = parse_json_str(p, k, sizeof(k));
            if (!p) { free(hdr); return -13; }
            p = skip_ws(p);
            if (*p != ':') { free(hdr); return -14; }
            ++p;
            if (strcmp(k, "dtype") == 0) {
                char dts[32];
                p = parse_json_str(p, dts, sizeof(dts));
                if (!p) { free(hdr); return -15; }
                tm.dtype = parse_dtype_str(dts);
                got_dt = (tm.dtype != DTYPE_UNKNOWN);
            } else if (strcmp(k, "shape") == 0) {
                p = skip_ws(p);
                if (*p != '[') { free(hdr); return -16; }
                ++p;
                tm.ndim = 0;
                while (*p) {
                    p = skip_ws(p);
                    if (*p == ']') { ++p; break; }
                    if (*p == ',') { ++p; continue; }
                    uint64_t dim = 0;
                    p = parse_json_u64(p, &dim);
                    if (!p || tm.ndim >= LEO_MAX_DIMS) { free(hdr); return -17; }
                    tm.shape[tm.ndim++] = dim;
                }
                got_shape = (tm.ndim > 0);
            } else if (strcmp(k, "data_offsets") == 0) {
                p = skip_ws(p);
                if (*p != '[') { free(hdr); return -18; }
                ++p;
                p = parse_json_u64(p, &off0); if (!p) { free(hdr); return -19; }
                p = skip_ws(p); if (*p != ',') { free(hdr); return -19; }
                ++p;
                p = parse_json_u64(p, &off1); if (!p) { free(hdr); return -19; }
                p = skip_ws(p); if (*p != ']') { free(hdr); return -19; }
                ++p;
                got_off = 1;
            } else {
                p = skip_json_value(p);
                if (!p) { free(hdr); return -20; }
            }
        }
        if (!got_dt || !got_shape || !got_off || off1 < off0 ||
            sf->data_base_offset + off1 > sf->file_size) {
            free(hdr);
            fprintf(stderr, "[ERROR] Bounds violation on tensor '%s'\n", tm.name);
            return -21;
        }
        uint64_t elems = 1ULL;
        for (int d = 0; d < tm.ndim; ++d) elems *= tm.shape[d];
        uint64_t expected_bytes = elems * (uint64_t)dtype_itemsize(tm.dtype);
        tm.nbytes = off1 - off0;
        if (tm.nbytes != expected_bytes) {
            free(hdr);
            fprintf(stderr, "[ERROR] Size mismatch for '%s': offset span %llu != shape*dtype %llu\n",
                    tm.name, (unsigned long long)tm.nbytes, (unsigned long long)expected_bytes);
            return -22;
        }
        tm.file_offset = sf->data_base_offset + off0;
        if (catalogue_insert(cat, &tm) != 0) { free(hdr); return -23; }
    }
    free(hdr);
    return 0;
}

/* GGUF v2/v3 header & FNV-1a tensor catalogue inspector (no full weights loaded) */
static int inspect_gguf_file(const char *path) {
    uint64_t fsz = 0ULL;
#ifdef _WIN32
    HANDLE h = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) { fprintf(stderr, "[ERROR] Cannot open GGUF: %s\n", path); return -1; }
    FILE *fp = fopen(path, "rb");
    if (!fp) { fprintf(stderr, "[ERROR] Cannot open GGUF: %s\n", path); return -1; }
#ifdef _WIN32
    LARGE_INTEGER li;
    if (!GetFileSizeEx(h, &li)) { CloseHandle(h); fclose(fp); return -2; }
    fsz = (uint64_t)li.QuadPart;
    CloseHandle(h);
#else
    struct stat st;
    if (fstat(fileno(fp), &st) != 0) { fclose(fp); fprintf(stderr, "[ERROR] Cannot stat GGUF: %s\n", path); return -1; }
    fsz = (uint64_t)st.st_size;
#endif
    uint8_t hdr[24];
    if (fread(hdr, 1U, 24U, fp) != 24U) { fclose(fp); return -2; }
    if (memcmp(hdr, "GGUF", 4) != 0) {
        fclose(fp);
        fprintf(stderr, "[ERROR] Not a GGUF file (bad magic): %s\n", path);
        return -3;
    }
    uint32_t ver = 0;
    uint64_t n_tensors = 0, n_kv = 0;
    memcpy(&ver, hdr + 4, 4);
    memcpy(&n_tensors, hdr + 8, 8);
    memcpy(&n_kv, hdr + 16, 8);
    fclose(fp);
    printf("GGUF Catalogue Probe: %s\n", path);
    printf("  format=GGUF v%u  file_size=%.2f MB  tensors=%llu  kv_entries=%llu\n",
           ver, (double)fsz / (1024.0 * 1024.0),
           (unsigned long long)n_tensors, (unsigned long long)n_kv);
    return 0;
}

/* ========================================================================= */
/* 4. Unbuffered NVMe Reader, Resident Pool (--ram Cap), 2-Slot Ring Buffer  */
/* ========================================================================= */

typedef struct {
    void    *bounce_buf;
    size_t   bounce_cap;
    uint64_t bytes_read_unbuffered;
    uint64_t bytes_read_buffered;
    uint64_t disk_reads_count;
    double   disk_read_ms;
} LeoDiskStats;

static int leo_read_exact_slice(
    const LeoCatalogue *cat,
    uint32_t shard_idx,
    uint64_t abs_offset,
    size_t   nbytes,
    void    *dst,
    LeoDiskStats *stats
) {
    if (shard_idx >= cat->num_shards || nbytes == 0U) return -1;
    const LeoShardFile *sf = &cat->shards[shard_idx];
    if (abs_offset + (uint64_t)nbytes > sf->file_size) return -2;

    double t0 = leo_now_ms();
    uint64_t aligned_start = align_down_u64(abs_offset, (uint64_t)LEO_SECTOR_BYTES);
    uint64_t lead = abs_offset - aligned_start;
    uint64_t aligned_end = align_down_u64(
        abs_offset + (uint64_t)nbytes + (uint64_t)LEO_SECTOR_BYTES - 1ULL,
        (uint64_t)LEO_SECTOR_BYTES
    );
    size_t read_span = (size_t)(aligned_end - aligned_start);
    if (read_span > stats->bounce_cap) {
        leo_free_aligned(stats->bounce_buf);
        stats->bounce_cap = align_up_sz(read_span, 64U * 1024U);
        stats->bounce_buf = leo_alloc_aligned(stats->bounce_cap, LEO_SECTOR_BYTES);
        if (!stats->bounce_buf) return -3;
    }

#ifdef _WIN32
    HANDLE h = sf->is_unbuffered_ok ? sf->h_direct : sf->h_buffered;
    size_t done = 0;
    uint8_t *bp = (uint8_t *)stats->bounce_buf;
    int read_failed = 0;
    while (done < read_span) {
        size_t rem = read_span - done;
        DWORD chunk = (rem > (32U * 1024U * 1024U)) ? (32U * 1024U * 1024U) : (DWORD)rem;
        uint64_t cur_off = aligned_start + (uint64_t)done;
        OVERLAPPED ov;
        memset(&ov, 0, sizeof(ov));
        ov.Offset = (DWORD)(cur_off & 0xFFFFFFFFULL);
        ov.OffsetHigh = (DWORD)(cur_off >> 32);
        ov.hEvent = CreateEventA(NULL, TRUE, FALSE, NULL);
        if (!ov.hEvent) return -4;
        DWORD got = 0;
        BOOL ok = ReadFile(h, bp + done, chunk, &got, &ov);
        if (!ok) {
            DWORD err = GetLastError();
            if (err == ERROR_IO_PENDING) {
                ok = GetOverlappedResult(h, &ov, &got, TRUE);
                if (!ok) err = GetLastError();
            }
            if (!ok) {
                CloseHandle(ov.hEvent);
                if (err == ERROR_HANDLE_EOF && got > 0) {
                    done += (size_t)got;
                    break;
                }
                if (err == ERROR_HANDLE_EOF) break;
                read_failed = 1;
                break;
            }
        }
        CloseHandle(ov.hEvent);
        if (got == 0) break;
        done += (size_t)got;
    }
    if (read_failed || done < (size_t)(lead + nbytes)) {
        if (sf->is_unbuffered_ok) {
            size_t got_tot = 0;
            while (got_tot < nbytes) {
                uint64_t boff = abs_offset + (uint64_t)got_tot;
                OVERLAPPED ovb;
                memset(&ovb, 0, sizeof(ovb));
                ovb.Offset = (DWORD)(boff & 0xFFFFFFFFULL);
                ovb.OffsetHigh = (DWORD)(boff >> 32);
                ovb.hEvent = CreateEventA(NULL, TRUE, FALSE, NULL);
                if (!ovb.hEvent) return -5;
                DWORD dgot = 0;
                DWORD ck = (nbytes - got_tot > (32U * 1024U * 1024U)) ? (32U * 1024U * 1024U)
                                                                       : (DWORD)(nbytes - got_tot);
                BOOL okb = ReadFile(sf->h_buffered, (uint8_t *)dst + got_tot, ck, &dgot, &ovb);
                if (!okb && GetLastError() == ERROR_IO_PENDING) {
                    okb = GetOverlappedResult(sf->h_buffered, &ovb, &dgot, TRUE);
                }
                CloseHandle(ovb.hEvent);
                if (!okb || dgot == 0) return -5;
                got_tot += dgot;
            }
            stats->bytes_read_buffered += nbytes;
            stats->disk_reads_count++;
            stats->disk_read_ms += (leo_now_ms() - t0);
            return 0;
        }
        return -6;
    }
    memcpy(dst, bp + lead, nbytes);
    if (sf->is_unbuffered_ok) stats->bytes_read_unbuffered += done;
    else stats->bytes_read_buffered += done;
#else
    int fd = sf->is_unbuffered_ok ? sf->fd_direct : sf->fd_buffered;
    size_t done = 0;
    uint8_t *bp = (uint8_t *)stats->bounce_buf;
    while (done < read_span) {
        ssize_t got = pread(fd, bp + done, read_span - done, (off_t)(aligned_start + done));
        if (got < 0) {
            if (errno == EINVAL && sf->is_unbuffered_ok) {
                size_t got_b = 0;
                while (got_b < nbytes) {
                    ssize_t gb = pread(sf->fd_buffered, (uint8_t *)dst + got_b, nbytes - got_b,
                                       (off_t)(abs_offset + got_b));
                    if (gb <= 0) return -5;
                    got_b += (size_t)gb;
                }
                stats->bytes_read_buffered += got_b;
                stats->disk_reads_count++;
                stats->disk_read_ms += (leo_now_ms() - t0);
                return 0;
            }
            return -5;
        }
        if (got == 0) break;
        done += (size_t)got;
    }
    if (done < (size_t)(lead + nbytes)) return -6;
    memcpy(dst, bp + lead, nbytes);
    if (sf->is_unbuffered_ok) stats->bytes_read_unbuffered += done;
    else stats->bytes_read_buffered += done;
#endif
    stats->disk_reads_count++;
    stats->disk_read_ms += (leo_now_ms() - t0);
    return 0;
}

/* ========================================================================= */
/* 5. LEO-ZeroBit AVX2 VPSHUFB + Deterministic -ffp-contract=off Kernels     */
/* ========================================================================= */

typedef struct {
    int32_t group_idx;
    uint8_t lo_active;
    uint8_t hi_active;
    int8_t  lut_lo[16];
    int8_t  lut_hi[16];
} LeoZeroBitChunk;

static inline int16_t take_safe_63(int32_t *rem) {
    int32_t v = *rem;
    int16_t c = (v > 63) ? 63 : ((v < -63) ? -63 : (int16_t)v);
    *rem = v - (int32_t)c;
    return c;
}

static inline void fill_pair_lut(int16_t a0, int16_t a1, int8_t lut[16]) {
    memset(lut, 0, 16);
    int idx = 0;
    for (int t1 = -1; t1 <= 1; ++t1) {
        for (int t0 = -1; t0 <= 1; ++t0) {
            lut[idx++] = (int8_t)(t0 * a0 + t1 * a1);
        }
    }
}

static int zerobit_build_chunks(const int16_t *x, int K, LeoZeroBitChunk *chunks, int max_chunks, int *out_active_groups) {
    int groups = K / 4;
    int n_chunks = 0;
    int active = 0;
    for (int g = 0; g < groups; ++g) {
        int32_t r0 = x[4 * g + 0], r1 = x[4 * g + 1], r2 = x[4 * g + 2], r3 = x[4 * g + 3];
        if ((r0 | r1 | r2 | r3) == 0) continue;
        active++;
        while ((r0 | r1 | r2 | r3) != 0) {
            if (n_chunks >= max_chunks) return -1;
            int16_t c0 = take_safe_63(&r0);
            int16_t c1 = take_safe_63(&r1);
            int16_t c2 = take_safe_63(&r2);
            int16_t c3 = take_safe_63(&r3);
            LeoZeroBitChunk *ck = &chunks[n_chunks++];
            ck->group_idx = g;
            ck->lo_active = (uint8_t)((c0 | c1) != 0);
            ck->hi_active = (uint8_t)((c2 | c3) != 0);
            if (ck->lo_active) fill_pair_lut(c0, c1, ck->lut_lo);
            if (ck->hi_active) fill_pair_lut(c2, c3, ck->lut_hi);
        }
    }
    if (out_active_groups) *out_active_groups = active;
    return n_chunks;
}

#if defined(__AVX2__)
static inline void flush_acc16_avx2(int16_t *acc16, int32_t *out_tile) {
    const __m256i zero = _mm256_setzero_si256();
    for (int tm = 0; tm < LEO_TILE_M; tm += 16) {
        __m256i a  = _mm256_loadu_si256((const __m256i *)(acc16 + tm));
        __m256i o0 = _mm256_loadu_si256((const __m256i *)(out_tile + tm));
        __m256i o1 = _mm256_loadu_si256((const __m256i *)(out_tile + tm + 8));
        o0 = _mm256_add_epi32(o0, _mm256_cvtepi16_epi32(_mm256_castsi256_si128(a)));
        o1 = _mm256_add_epi32(o1, _mm256_cvtepi16_epi32(_mm256_extracti128_si256(a, 1)));
        _mm256_storeu_si256((__m256i *)(out_tile + tm),     o0);
        _mm256_storeu_si256((__m256i *)(out_tile + tm + 8), o1);
        _mm256_storeu_si256((__m256i *)(acc16 + tm),        zero);
    }
}
#endif

static int zerobit_gemv(
    const uint8_t *packed_w,
    const int16_t *x_q,
    int32_t       *out_i32,
    int            M,
    int            K,
    int            use_avx2,
    LeoZeroBitChunk *scratch_chunks,
    int            max_chunks,
    int           *out_active_groups
) {
    int active_groups = 0;
    int n_chunks = zerobit_build_chunks(x_q, K, scratch_chunks, max_chunks, &active_groups);
    if (out_active_groups) *out_active_groups = active_groups;
    if (n_chunks < 0) return -1;
    memset(out_i32, 0, (size_t)M * sizeof(int32_t));
    if (n_chunks == 0) return 0;

    int total_tiles = M / LEO_TILE_M;
    int groups = K / 4;

#if defined(__AVX2__)
    if (use_avx2) {
        const __m256i mask_0f = _mm256_set1_epi8(0x0F);
        for (int tile = 0; tile < total_tiles; ++tile) {
            int16_t acc16[LEO_TILE_M];
            memset(acc16, 0, sizeof(acc16));
            const uint8_t *tile_w = packed_w + (size_t)tile * (size_t)groups * LEO_TILE_M;
            int32_t *out_tile = out_i32 + (size_t)tile * LEO_TILE_M;
            int flush_ctr = 0;
            for (int c = 0; c < n_chunks; ++c) {
                const LeoZeroBitChunk *ck = &scratch_chunks[c];
                const uint8_t *w_slab = tile_w + (size_t)ck->group_idx * LEO_TILE_M;
                if (ck->lo_active && ck->hi_active) {
                    __m256i lut_lo = _mm256_broadcastsi128_si256(_mm_loadu_si128((const __m128i *)ck->lut_lo));
                    __m256i lut_hi = _mm256_broadcastsi128_si256(_mm_loadu_si128((const __m128i *)ck->lut_hi));
                    for (int tm = 0; tm < LEO_TILE_M; tm += 32) {
                        __m256i p = _mm256_loadu_si256((const __m256i *)(w_slab + tm));
                        __m256i s_lo = _mm256_shuffle_epi8(lut_lo, _mm256_and_si256(p, mask_0f));
                        __m256i s_hi = _mm256_shuffle_epi8(lut_hi, _mm256_and_si256(_mm256_srli_epi16(p, 4), mask_0f));
                        __m256i d0 = _mm256_add_epi16(
                            _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_lo)),
                            _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_hi)));
                        __m256i d1 = _mm256_add_epi16(
                            _mm256_cvtepi8_epi16(_mm256_extracti128_si256(s_lo, 1)),
                            _mm256_cvtepi8_epi16(_mm256_extracti128_si256(s_hi, 1)));
                        __m256i a0 = _mm256_loadu_si256((const __m256i *)(acc16 + tm));
                        __m256i a1 = _mm256_loadu_si256((const __m256i *)(acc16 + tm + 16));
                        _mm256_storeu_si256((__m256i *)(acc16 + tm),      _mm256_add_epi16(a0, d0));
                        _mm256_storeu_si256((__m256i *)(acc16 + tm + 16), _mm256_add_epi16(a1, d1));
                    }
                } else if (ck->lo_active) {
                    __m256i lut_lo = _mm256_broadcastsi128_si256(_mm_loadu_si128((const __m128i *)ck->lut_lo));
                    for (int tm = 0; tm < LEO_TILE_M; tm += 32) {
                        __m256i p = _mm256_loadu_si256((const __m256i *)(w_slab + tm));
                        __m256i s_lo = _mm256_shuffle_epi8(lut_lo, _mm256_and_si256(p, mask_0f));
                        __m256i a0 = _mm256_loadu_si256((const __m256i *)(acc16 + tm));
                        __m256i a1 = _mm256_loadu_si256((const __m256i *)(acc16 + tm + 16));
                        _mm256_storeu_si256((__m256i *)(acc16 + tm),      _mm256_add_epi16(a0, _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_lo))));
                        _mm256_storeu_si256((__m256i *)(acc16 + tm + 16), _mm256_add_epi16(a1, _mm256_cvtepi8_epi16(_mm256_extracti128_si256(s_lo, 1))));
                    }
                } else if (ck->hi_active) {
                    __m256i lut_hi = _mm256_broadcastsi128_si256(_mm_loadu_si128((const __m128i *)ck->lut_hi));
                    for (int tm = 0; tm < LEO_TILE_M; tm += 32) {
                        __m256i p = _mm256_loadu_si256((const __m256i *)(w_slab + tm));
                        __m256i s_hi = _mm256_shuffle_epi8(lut_hi, _mm256_and_si256(_mm256_srli_epi16(p, 4), mask_0f));
                        __m256i a0 = _mm256_loadu_si256((const __m256i *)(acc16 + tm));
                        __m256i a1 = _mm256_loadu_si256((const __m256i *)(acc16 + tm + 16));
                        _mm256_storeu_si256((__m256i *)(acc16 + tm),      _mm256_add_epi16(a0, _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_hi))));
                        _mm256_storeu_si256((__m256i *)(acc16 + tm + 16), _mm256_add_epi16(a1, _mm256_cvtepi8_epi16(_mm256_extracti128_si256(s_hi, 1))));
                    }
                }
                if (++flush_ctr == 64) { flush_acc16_avx2(acc16, out_tile); flush_ctr = 0; }
            }
            if (flush_ctr > 0) flush_acc16_avx2(acc16, out_tile);
        }
        return n_chunks;
    }
#endif
    (void)use_avx2;
    for (int tile = 0; tile < total_tiles; ++tile) {
        const uint8_t *tile_w = packed_w + (size_t)tile * (size_t)groups * LEO_TILE_M;
        int32_t *out_tile = out_i32 + (size_t)tile * LEO_TILE_M;
        for (int c = 0; c < n_chunks; ++c) {
            const LeoZeroBitChunk *ck = &scratch_chunks[c];
            const uint8_t *w_slab = tile_w + (size_t)ck->group_idx * LEO_TILE_M;
            for (int tm = 0; tm < LEO_TILE_M; ++tm) {
                uint8_t p = w_slab[tm];
                int32_t d = 0;
                if (ck->lo_active) d += (int32_t)ck->lut_lo[p & 0x0F];
                if (ck->hi_active) d += (int32_t)ck->lut_hi[(p >> 4) & 0x0F];
                out_tile[tm] += d;
            }
        }
    }
    return n_chunks;
}

static inline float fp16_to_f32_scalar(uint16_t h) {
    uint32_t sign = (uint32_t)(h & 0x8000U) << 16;
    uint32_t exp  = (h >> 10) & 0x1FU;
    uint32_t mant = h & 0x03FFU;
    uint32_t out;
    if (exp == 0U) {
        if (mant == 0U) out = sign;
        else {
            float v = ldexpf((float)mant, -24);
            return sign ? -v : v;
        }
    } else if (exp == 31U) {
        out = sign | 0x7F800000U | (mant << 13);
    } else {
        out = sign | ((exp + 112U) << 23) | (mant << 13);
    }
    float res;
    memcpy(&res, &out, 4);
    return res;
}

/*
 * Deterministic dot product: strict 8-lane unroll matches AVX2 8-wide sum order
 * so scalar fallback and AVX2+F16C (-ffp-contract=off) produce bit-identical floats.
 */
static float fp16_dot_f32(const uint16_t *w_row, const float *x, int K, int use_avx2) {
    float lanes[8] = {0.0f, 0.0f, 0.0f, 0.0f, 0.0f, 0.0f, 0.0f, 0.0f};
    int k = 0;
#if defined(__AVX2__) && defined(__F16C__)
    if (use_avx2) {
        __m256 vsum = _mm256_setzero_ps();
        for (; k + 8 <= K; k += 8) {
            __m128i h8 = _mm_loadu_si128((const __m128i *)(w_row + k));
            __m256  w8 = _mm256_cvtph_ps(h8);
            __m256  x8 = _mm256_loadu_ps(x + k);
            __m256  p8 = _mm256_mul_ps(w8, x8);
            vsum = _mm256_add_ps(vsum, p8);
        }
        _mm256_storeu_ps(lanes, vsum);
    } else
#endif
    {
        for (; k + 8 <= K; k += 8) {
            for (int r = 0; r < 8; ++r) {
                lanes[r] += fp16_to_f32_scalar(w_row[k + r]) * x[k + r];
            }
        }
    }
    (void)use_avx2;
    float s = ((lanes[0] + lanes[4]) + (lanes[1] + lanes[5])) +
              ((lanes[2] + lanes[6]) + (lanes[3] + lanes[7]));
    for (; k < K; ++k) s += fp16_to_f32_scalar(w_row[k]) * x[k];
    return s;
}

static void f32_rmsnorm(float *out, const float *x, const float *gamma, int H, float eps) {
    float ss = 0.0f;
    for (int i = 0; i < H; ++i) ss += x[i] * x[i];
    float inv = 1.0f / sqrtf(ss / (float)H + eps);
    for (int i = 0; i < H; ++i) out[i] = x[i] * inv * (gamma ? gamma[i] : 1.0f);
}

/* ========================================================================= */
/* 6. Optional Dynamic Intel UHD 48-EU OpenCL Zero-Copy USM Offload (--igpu) */
/* ========================================================================= */

typedef void *cl_pl_t;
typedef void *cl_dv_t;
typedef void *cl_cx_t;
typedef void *cl_qu_t;
typedef void *cl_pr_t;
typedef void *cl_kn_t;
typedef void *cl_mm_t;

typedef struct {
    int     ready;
    char    device_name[128];
    uint32_t compute_units;
    cl_cx_t ctx;
    cl_qu_t queue;
    cl_pr_t prog;
    cl_kn_t kern;
#ifdef _WIN32
    HMODULE dll;
#else
    void   *dll;
#endif
    int (*p_GetPlatformIDs)(uint32_t, cl_pl_t *, uint32_t *);
    int (*p_GetDeviceIDs)(cl_pl_t, uint64_t, uint32_t, cl_dv_t *, uint32_t *);
    int (*p_GetDeviceInfo)(cl_dv_t, uint32_t, size_t, void *, size_t *);
    cl_cx_t (*p_CreateContext)(void *, uint32_t, const cl_dv_t *, void *, void *, int *);
    cl_qu_t (*p_CreateCommandQueue)(cl_cx_t, cl_dv_t, uint64_t, int *);
    cl_pr_t (*p_CreateProgramWithSource)(cl_cx_t, uint32_t, const char **, const size_t *, int *);
    int (*p_BuildProgram)(cl_pr_t, uint32_t, const cl_dv_t *, const char *, void *, void *);
    cl_kn_t (*p_CreateKernel)(cl_pr_t, const char *, int *);
    cl_mm_t (*p_CreateBuffer)(cl_cx_t, uint64_t, size_t, void *, int *);
    int (*p_SetKernelArg)(cl_kn_t, uint32_t, size_t, const void *);
    int (*p_EnqueueNDRangeKernel)(cl_qu_t, cl_kn_t, uint32_t, const size_t *, const size_t *, const size_t *, uint32_t, void *, void *);
    int (*p_EnqueueReadBuffer)(cl_qu_t, cl_mm_t, uint32_t, size_t, size_t, void *, uint32_t, void *, void *);
    int (*p_ReleaseMem)(cl_mm_t);
    int (*p_ReleaseKernel)(cl_kn_t);
    int (*p_ReleaseProgram)(cl_pr_t);
    int (*p_ReleaseQueue)(cl_qu_t);
    int (*p_ReleaseCtx)(cl_cx_t);
} LeoOpenCL;

static int leo_opencl_init(LeoOpenCL *ocl) {
    memset(ocl, 0, sizeof(*ocl));
#ifdef _WIN32
    ocl->dll = LoadLibraryA("OpenCL.dll");
    #define CL_SYM(f) GetProcAddress(ocl->dll, f)
#else
    ocl->dll = dlopen("libOpenCL.so.1", RTLD_LAZY);
    if (!ocl->dll) ocl->dll = dlopen("libOpenCL.so", RTLD_LAZY);
    #define CL_SYM(f) dlsym(ocl->dll, f)
#endif
    if (!ocl->dll) return -1;
    ocl->p_GetPlatformIDs         = (void *)CL_SYM("clGetPlatformIDs");
    ocl->p_GetDeviceIDs           = (void *)CL_SYM("clGetDeviceIDs");
    ocl->p_GetDeviceInfo          = (void *)CL_SYM("clGetDeviceInfo");
    ocl->p_CreateContext          = (void *)CL_SYM("clCreateContext");
    ocl->p_CreateCommandQueue     = (void *)CL_SYM("clCreateCommandQueue");
    ocl->p_CreateProgramWithSource= (void *)CL_SYM("clCreateProgramWithSource");
    ocl->p_BuildProgram           = (void *)CL_SYM("clBuildProgram");
    ocl->p_CreateKernel           = (void *)CL_SYM("clCreateKernel");
    ocl->p_CreateBuffer           = (void *)CL_SYM("clCreateBuffer");
    ocl->p_SetKernelArg           = (void *)CL_SYM("clSetKernelArg");
    ocl->p_EnqueueNDRangeKernel   = (void *)CL_SYM("clEnqueueNDRangeKernel");
    ocl->p_EnqueueReadBuffer      = (void *)CL_SYM("clEnqueueReadBuffer");
    ocl->p_ReleaseMem             = (void *)CL_SYM("clReleaseMemObject");
    ocl->p_ReleaseKernel          = (void *)CL_SYM("clReleaseKernel");
    ocl->p_ReleaseProgram         = (void *)CL_SYM("clReleaseProgram");
    ocl->p_ReleaseQueue           = (void *)CL_SYM("clReleaseCommandQueue");
    ocl->p_ReleaseCtx             = (void *)CL_SYM("clReleaseContext");
    if (!ocl->p_GetPlatformIDs || !ocl->p_GetDeviceIDs || !ocl->p_CreateContext ||
        !ocl->p_CreateProgramWithSource || !ocl->p_BuildProgram || !ocl->p_EnqueueNDRangeKernel) {
        return -2;
    }

    uint32_t np = 0;
    if (ocl->p_GetPlatformIDs(0, NULL, &np) != 0 || np == 0) return -3;
    cl_pl_t plats[16];
    if (np > 16U) np = 16U;
    ocl->p_GetPlatformIDs(np, plats, NULL);

    cl_dv_t gpu_dev = NULL;
    for (uint32_t i = 0; i < np; ++i) {
        uint32_t nd = 0;
        if (ocl->p_GetDeviceIDs(plats[i], 4ULL /* CL_DEVICE_TYPE_GPU */, 0, NULL, &nd) == 0 && nd > 0) {
            cl_dv_t devs[8];
            if (nd > 8U) nd = 8U;
            ocl->p_GetDeviceIDs(plats[i], 4ULL, nd, devs, NULL);
            gpu_dev = devs[0];
            break;
        }
    }
    if (!gpu_dev) return -4;
    ocl->p_GetDeviceInfo(gpu_dev, 0x102B /* CL_DEVICE_NAME */, sizeof(ocl->device_name), ocl->device_name, NULL);
    ocl->p_GetDeviceInfo(gpu_dev, 0x1002 /* CL_DEVICE_MAX_COMPUTE_UNITS */, sizeof(ocl->compute_units), &ocl->compute_units, NULL);

    int err = 0;
    ocl->ctx = ocl->p_CreateContext(NULL, 1U, &gpu_dev, NULL, NULL, &err);
    if (err != 0 || !ocl->ctx) return -5;
    ocl->queue = ocl->p_CreateCommandQueue(ocl->ctx, gpu_dev, 0ULL, &err);
    if (err != 0 || !ocl->queue) return -6;

    static const char *cl_src =
        "__kernel void leo_zerobit_cl(\n"
        "  __global const uchar* packed_w,\n"
        "  __global const int*   active_g,\n"
        "  __global const char*  luts_lo,\n"
        "  __global const char*  luts_hi,\n"
        "  __global int*         out_y,\n"
        "  const int             groups,\n"
        "  const int             num_chunks)\n"
        "{\n"
        "  int lid  = get_global_id(0);\n"
        "  int tile = lid >> 9;\n"
        "  int tm   = lid & 511;\n"
        "  int base = (tile * groups) * 512 + tm;\n"
        "  int acc  = 0;\n"
        "  for (int c = 0; c < num_chunks; ++c) {\n"
        "    int g = active_g[c];\n"
        "    uchar p = packed_w[base + (g << 9)];\n"
        "    int lb = c << 4;\n"
        "    acc += (int)luts_lo[lb + (p & 15)] + (int)luts_hi[lb + ((p >> 4) & 15)];\n"
        "  }\n"
        "  out_y[lid] = acc;\n"
        "}\n";
    size_t slen = strlen(cl_src);
    ocl->prog = ocl->p_CreateProgramWithSource(ocl->ctx, 1U, &cl_src, &slen, &err);
    if (err != 0 || !ocl->prog) return -7;
    if (ocl->p_BuildProgram(ocl->prog, 1U, &gpu_dev, "", NULL, NULL) != 0) return -8;
    ocl->kern = ocl->p_CreateKernel(ocl->prog, "leo_zerobit_cl", &err);
    if (err != 0 || !ocl->kern) return -9;
    ocl->ready = 1;
    return 0;
}

static int leo_opencl_run_zerobit(
    LeoOpenCL *ocl,
    const uint8_t *packed_w,
    const LeoZeroBitChunk *chunks,
    int num_chunks,
    int M,
    int K,
    int32_t *out_y
) {
    if (!ocl->ready || num_chunks <= 0) return -1;
    int groups = K / 4;
    int *ag = (int *)malloc((size_t)num_chunks * sizeof(int));
    int8_t *llo = (int8_t *)malloc((size_t)num_chunks * 16U);
    int8_t *lhi = (int8_t *)malloc((size_t)num_chunks * 16U);
    if (!ag || !llo || !lhi) { free(ag); free(llo); free(lhi); return -2; }
    for (int c = 0; c < num_chunks; ++c) {
        ag[c] = chunks[c].group_idx;
        if (chunks[c].lo_active) memcpy(llo + (size_t)c * 16U, chunks[c].lut_lo, 16U);
        else memset(llo + (size_t)c * 16U, 0, 16U);
        if (chunks[c].hi_active) memcpy(lhi + (size_t)c * 16U, chunks[c].lut_hi, 16U);
        else memset(lhi + (size_t)c * 16U, 0, 16U);
    }

    int err = 0;
    /* CL_MEM_READ_ONLY (4) | CL_MEM_USE_HOST_PTR (8) for zero-copy UMA pointers */
    uint64_t mf_ro = 4ULL | 8ULL, mf_wo = 2ULL | 8ULL;
    size_t wbytes = (size_t)(M / LEO_TILE_M) * (size_t)groups * LEO_TILE_M;
    cl_mm_t bw  = ocl->p_CreateBuffer(ocl->ctx, mf_ro, wbytes, (void *)(uintptr_t)packed_w, &err);
    cl_mm_t bg  = ocl->p_CreateBuffer(ocl->ctx, mf_ro, (size_t)num_chunks * sizeof(int), ag, &err);
    cl_mm_t blo = ocl->p_CreateBuffer(ocl->ctx, mf_ro, (size_t)num_chunks * 16U, llo, &err);
    cl_mm_t bhi = ocl->p_CreateBuffer(ocl->ctx, mf_ro, (size_t)num_chunks * 16U, lhi, &err);
    cl_mm_t bo  = ocl->p_CreateBuffer(ocl->ctx, mf_wo, (size_t)M * sizeof(int32_t), out_y, &err);
    if (!bw || !bg || !blo || !bhi || !bo) {
        if (bw) ocl->p_ReleaseMem(bw);
        if (bg) ocl->p_ReleaseMem(bg);
        if (blo) ocl->p_ReleaseMem(blo);
        if (bhi) ocl->p_ReleaseMem(bhi);
        if (bo) ocl->p_ReleaseMem(bo);
        free(ag);
        free(llo);
        free(lhi);
        return -3;
    }

    ocl->p_SetKernelArg(ocl->kern, 0, sizeof(cl_mm_t), &bw);
    ocl->p_SetKernelArg(ocl->kern, 1, sizeof(cl_mm_t), &bg);
    ocl->p_SetKernelArg(ocl->kern, 2, sizeof(cl_mm_t), &blo);
    ocl->p_SetKernelArg(ocl->kern, 3, sizeof(cl_mm_t), &bhi);
    ocl->p_SetKernelArg(ocl->kern, 4, sizeof(cl_mm_t), &bo);
    ocl->p_SetKernelArg(ocl->kern, 5, sizeof(int), &groups);
    ocl->p_SetKernelArg(ocl->kern, 6, sizeof(int), &num_chunks);

    size_t gsz = (size_t)M;
    err = ocl->p_EnqueueNDRangeKernel(ocl->queue, ocl->kern, 1U, NULL, &gsz, NULL, 0U, NULL, NULL);
    if (err == 0) {
        err = ocl->p_EnqueueReadBuffer(ocl->queue, bo, 1U /* CL_TRUE */, 0U,
                                       (size_t)M * sizeof(int32_t), out_y, 0U, NULL, NULL);
    }
    ocl->p_ReleaseMem(bw); ocl->p_ReleaseMem(bg);
    ocl->p_ReleaseMem(blo); ocl->p_ReleaseMem(bhi); ocl->p_ReleaseMem(bo);
    free(ag); free(llo); free(lhi);
    return (err == 0) ? 0 : -4;
}

static void leo_opencl_close(LeoOpenCL *ocl) {
    if (!ocl->dll) return;
    if (ocl->kern) ocl->p_ReleaseKernel(ocl->kern);
    if (ocl->prog) ocl->p_ReleaseProgram(ocl->prog);
    if (ocl->queue) ocl->p_ReleaseQueue(ocl->queue);
    if (ocl->ctx) ocl->p_ReleaseCtx(ocl->ctx);
#ifdef _WIN32
    FreeLibrary(ocl->dll);
#else
    dlclose(ocl->dll);
#endif
    memset(ocl, 0, sizeof(*ocl));
}

/* ========================================================================= */
/* 7. Async 2-Slot Ring Buffer Prefetcher + --ram Budget Tiered Weight Pool  */
/* ========================================================================= */

typedef struct {
    const LeoTensorMeta *tm;
    uint8_t *buf;
    size_t   cap;
} LeoRingSlot;

typedef struct {
    const LeoCatalogue *cat;
    LeoRingSlot slot[2];
    const LeoTensorMeta *req_tm[2];
    int req_ready[2];
    int slot_err[2];
    int stop;
    LeoDiskStats stats;
#ifdef _WIN32
    CRITICAL_SECTION   mu;
    CONDITION_VARIABLE cv_req;
    CONDITION_VARIABLE cv_done;
    HANDLE             thread;
#else
    pthread_mutex_t mu;
    pthread_cond_t  cv_req;
    pthread_cond_t  cv_done;
    pthread_t       thread;
#endif
    int thread_started;
} LeoAsyncStreamer;

#ifdef _WIN32
static DWORD WINAPI leo_reader_thread(LPVOID arg)
#else
static void *leo_reader_thread(void *arg)
#endif
{
    LeoAsyncStreamer *st = (LeoAsyncStreamer *)arg;
    for (;;) {
        const LeoTensorMeta *target = NULL;
        int sidx = -1;
#ifdef _WIN32
        EnterCriticalSection(&st->mu);
        while (!st->stop && st->req_tm[0] == NULL && st->req_tm[1] == NULL) {
            SleepConditionVariableCS(&st->cv_req, &st->mu, INFINITE);
        }
        if (st->stop) { LeaveCriticalSection(&st->mu); break; }
        sidx = (st->req_tm[0] != NULL) ? 0 : 1;
        target = st->req_tm[sidx];
        st->req_tm[sidx] = NULL;
        LeaveCriticalSection(&st->mu);
#else
        pthread_mutex_lock(&st->mu);
        while (!st->stop && st->req_tm[0] == NULL && st->req_tm[1] == NULL) {
            pthread_cond_wait(&st->cv_req, &st->mu);
        }
        if (st->stop) { pthread_mutex_unlock(&st->mu); break; }
        sidx = (st->req_tm[0] != NULL) ? 0 : 1;
        target = st->req_tm[sidx];
        st->req_tm[sidx] = NULL;
        pthread_mutex_unlock(&st->mu);
#endif
        int rc = 0;
        if ((size_t)target->nbytes > st->slot[sidx].cap) rc = -100;
        else rc = leo_read_exact_slice(st->cat, target->shard_idx, target->file_offset,
                                       (size_t)target->nbytes, st->slot[sidx].buf, &st->stats);

#ifdef _WIN32
        EnterCriticalSection(&st->mu);
        st->slot[sidx].tm = (rc == 0) ? target : NULL;
        st->slot_err[sidx] = rc;
        st->req_ready[sidx] = 1;
        WakeAllConditionVariable(&st->cv_done);
        LeaveCriticalSection(&st->mu);
#else
        pthread_mutex_lock(&st->mu);
        st->slot[sidx].tm = (rc == 0) ? target : NULL;
        st->slot_err[sidx] = rc;
        st->req_ready[sidx] = 1;
        pthread_cond_broadcast(&st->cv_done);
        pthread_mutex_unlock(&st->mu);
#endif
    }
    return 0;
}

static int streamer_init(LeoAsyncStreamer *st, const LeoCatalogue *cat, size_t max_slot_bytes) {
    memset(st, 0, sizeof(*st));
    st->cat = cat;
    size_t cap = align_up_sz(max_slot_bytes == 0 ? 4096U : max_slot_bytes, LEO_SECTOR_BYTES);
    for (int i = 0; i < 2; ++i) {
        st->slot[i].buf = (uint8_t *)leo_alloc_aligned(cap, LEO_SECTOR_BYTES);
        st->slot[i].cap = cap;
        if (!st->slot[i].buf) return -1;
    }
    st->stats.bounce_cap = align_up_sz(cap + LEO_SECTOR_BYTES * 2U, 64U * 1024U);
    st->stats.bounce_buf = leo_alloc_aligned(st->stats.bounce_cap, LEO_SECTOR_BYTES);
    if (!st->stats.bounce_buf) return -2;

#ifdef _WIN32
    InitializeCriticalSection(&st->mu);
    InitializeConditionVariable(&st->cv_req);
    InitializeConditionVariable(&st->cv_done);
    st->thread = CreateThread(NULL, 0, leo_reader_thread, st, 0, NULL);
    if (!st->thread) return -3;
#else
    pthread_mutex_init(&st->mu, NULL);
    pthread_cond_init(&st->cv_req, NULL);
    pthread_cond_init(&st->cv_done, NULL);
    if (pthread_create(&st->thread, NULL, leo_reader_thread, st) != 0) return -3;
#endif
    st->thread_started = 1;
    return 0;
}

static void streamer_prefetch(LeoAsyncStreamer *st, int sidx, const LeoTensorMeta *tm) {
    if (!tm) return;
#ifdef _WIN32
    EnterCriticalSection(&st->mu);
    st->req_ready[sidx] = 0;
    st->slot_err[sidx] = 0;
    st->req_tm[sidx] = tm;
    WakeConditionVariable(&st->cv_req);
    LeaveCriticalSection(&st->mu);
#else
    pthread_mutex_lock(&st->mu);
    st->req_ready[sidx] = 0;
    st->slot_err[sidx] = 0;
    st->req_tm[sidx] = tm;
    pthread_cond_signal(&st->cv_req);
    pthread_mutex_unlock(&st->mu);
#endif
}

static const uint8_t *streamer_wait(LeoAsyncStreamer *st, int sidx, const LeoTensorMeta *expected, int *out_err) {
#ifdef _WIN32
    EnterCriticalSection(&st->mu);
    while (!st->req_ready[sidx]) SleepConditionVariableCS(&st->cv_done, &st->mu, INFINITE);
    int err = st->slot_err[sidx];
    const LeoTensorMeta *got = st->slot[sidx].tm;
    LeaveCriticalSection(&st->mu);
#else
    pthread_mutex_lock(&st->mu);
    while (!st->req_ready[sidx]) pthread_cond_wait(&st->cv_done, &st->mu);
    int err = st->slot_err[sidx];
    const LeoTensorMeta *got = st->slot[sidx].tm;
    pthread_mutex_unlock(&st->mu);
#endif
    if (out_err) *out_err = err;
    if (err != 0 || got != expected) return NULL;
    return st->slot[sidx].buf;
}

static void streamer_close(LeoAsyncStreamer *st) {
    if (st->thread_started) {
#ifdef _WIN32
        EnterCriticalSection(&st->mu);
        st->stop = 1;
        WakeAllConditionVariable(&st->cv_req);
        LeaveCriticalSection(&st->mu);
        WaitForSingleObject(st->thread, INFINITE);
        CloseHandle(st->thread);
        DeleteCriticalSection(&st->mu);
#else
        pthread_mutex_lock(&st->mu);
        st->stop = 1;
        pthread_cond_broadcast(&st->cv_req);
        pthread_mutex_unlock(&st->mu);
        pthread_join(st->thread, NULL);
        pthread_mutex_destroy(&st->mu);
        pthread_cond_destroy(&st->cv_req);
        pthread_cond_destroy(&st->cv_done);
#endif
    }
    leo_free_aligned(st->slot[0].buf);
    leo_free_aligned(st->slot[1].buf);
    leo_free_aligned(st->stats.bounce_buf);
}

/* ========================================================================= */
/* 8. Model Runtime: Resident Tiering, MoE+ZeroBit, BitPlane LM Head, Spec-K */
/* ========================================================================= */

typedef struct {
    const LeoTensorMeta *w_tern_packed;
    const LeoTensorMeta *w_tern_scale;
    const LeoTensorMeta *w_gate;
    const LeoTensorMeta *norm_w;
    const LeoTensorMeta *exp_up[64];
    const LeoTensorMeta *exp_up_s[64];
    const LeoTensorMeta *exp_down[64];
    const LeoTensorMeta *exp_down_s[64];

    /* Optional RAM-resident pinned buffers when within --ram cap */
    uint8_t *ram_w_tern;
    float   *ram_w_tern_scale;
    float   *ram_w_gate;
    float   *ram_norm_w;
    uint8_t *ram_exp_up[64];
    float   *ram_exp_up_s[64];
    uint8_t *ram_exp_down[64];
    float   *ram_exp_down_s[64];
} LeoLayerBinding;

typedef struct {
    const LeoTensorMeta *embed_f16;
    const LeoTensorMeta *final_norm;
    const LeoTensorMeta *lm_head_f16;
    const LeoTensorMeta *lm_coarse_q4;
    const LeoTensorMeta *lm_coarse_scale; /* [V, H/32] F16 per-block32 scales */
    const LeoTensorMeta *lm_res_norm;
    const LeoTensorMeta *draft_u; /* [H, r] small RAM draft projection */
    const LeoTensorMeta *draft_v; /* [V, r] small RAM draft head */

    float    *ram_final_norm;
    uint8_t  *ram_lm_coarse_q4;
    uint16_t *ram_lm_coarse_scale;
    float    *ram_lm_res_norm;
    float   *ram_draft_u;
    float   *ram_draft_v;
    uint16_t *ram_lm_head_f16; /* only populated when --ram full/large fits whole LM head */

    LeoLayerBinding *layers;
} LeoModelRuntime;

static const uint8_t *require_tensor(const LeoCatalogue *cat, const char *name, const LeoTensorMeta **out_tm) {
    *out_tm = catalogue_find(cat, name);
    if (!*out_tm) {
        fprintf(stderr, "[ERROR] Required tensor missing from .safetensors: %s\n", name);
        return NULL;
    }
    return (const uint8_t *)1;
}

static int try_pin_tensor(
    const LeoCatalogue *cat,
    const LeoTensorMeta *tm,
    uint64_t *budget_left,
    LeoDiskStats *init_stats,
    void **out_ptr
) {
    *out_ptr = NULL;
    if (!tm || tm->nbytes > *budget_left) return 0;
    void *buf = leo_alloc_aligned((size_t)tm->nbytes, 64U);
    if (!buf) return 0;
    if (leo_read_exact_slice(cat, tm->shard_idx, tm->file_offset, (size_t)tm->nbytes, buf, init_stats) != 0) {
        leo_free_aligned(buf);
        return -1;
    }
    *budget_left -= tm->nbytes;
    *out_ptr = buf;
    return 1;
}

static const uint8_t *fetch_tensor_sync_or_ram(
    const LeoCatalogue *cat,
    const LeoTensorMeta *tm,
    void *ram_ptr,
    void *scratch_buf,
    size_t scratch_cap,
    LeoDiskStats *stats,
    uint64_t *ram_hits
) {
    if (ram_ptr) {
        if (ram_hits) (*ram_hits)++;
        return (const uint8_t *)ram_ptr;
    }
    if ((size_t)tm->nbytes > scratch_cap) return NULL;
    if (leo_read_exact_slice(cat, tm->shard_idx, tm->file_offset, (size_t)tm->nbytes, scratch_buf, stats) != 0)
        return NULL;
    return (const uint8_t *)scratch_buf;
}

static size_t parse_ram_arg(const char *s, int *out_full) {
    *out_full = 0;
    if (strcmp(s, "full") == 0 || strcmp(s, "FULL") == 0) { *out_full = 1; return SIZE_MAX; }
    char *end = NULL;
    double v = strtod(s, &end);
    if (end == s || v <= 0.0) return 0U;
    uint64_t mult = 1ULL;
    if (*end == 'K' || *end == 'k') mult = 1024ULL;
    else if (*end == 'M' || *end == 'm') mult = 1024ULL * 1024ULL;
    else if (*end == 'G' || *end == 'g') mult = 1024ULL * 1024ULL * 1024ULL;
    double bytes = v * (double)mult;
    if (bytes > (double)SIZE_MAX) return SIZE_MAX;
    return (size_t)bytes;
}

static int quantize_f32_to_i16_det(const float *x, int n, int16_t *out_q, float *out_scale) {
    float max_abs = 0.0f;
    for (int i = 0; i < n; ++i) {
        float a = fabsf(x[i]);
        if (a > max_abs) max_abs = a;
    }
    if (max_abs < 1e-12f) {
        memset(out_q, 0, (size_t)n * sizeof(int16_t));
        *out_scale = 0.0f;
        return 0;
    }
    float scale = max_abs / 127.0f;
    float inv = 127.0f / max_abs;
    int nz = 0;
    for (int i = 0; i < n; ++i) {
        float scaled = x[i] * inv;
        int32_t q = (int32_t)((scaled >= 0.0f) ? (scaled + 0.5f) : (scaled - 0.5f));
        if (q > 127) q = 127;
        if (q < -127) q = -127;
        out_q[i] = (int16_t)q;
        if (q != 0) nz++;
    }
    *out_scale = scale;
    return nz;
}

/*
 * Decode 4-bit block-32 symmetric coarse LM-head plane in RAM & accumulate dot product
 * Byte packs two nibbles representing signed integers in [-7, +7] shifted by +7,
 * scaled by per-block-32 F16 scale. Tight block scales shrink residual L2 norm by ~15-20x
 * so Cauchy-Schwarz bounds prune >=90% of unmodified FP16 rows off NVMe cleanly.
 */
static inline float bitplane_coarse_dot_row_q4g32(
    const uint8_t  *row_q4,
    const uint16_t *blk_scales_f16,
    const float    *x,
    int             H
) {
    int nblocks = H / 32;
    float total = 0.0f;
    for (int b = 0; b < nblocks; ++b) {
        const uint8_t *bp = row_q4 + (size_t)b * 16U;
        const float   *xp = x + (size_t)b * 32U;
        float acc0 = 0.0f, acc1 = 0.0f;
        for (int j = 0; j < 16; ++j) {
            uint8_t byte = bp[j];
            int q0 = (int)(byte & 0x0FU) - 7;
            int q1 = (int)((byte >> 4) & 0x0FU) - 7;
            acc0 += (float)q0 * xp[2 * j + 0];
            acc1 += (float)q1 * xp[2 * j + 1];
        }
        total += (acc0 + acc1) * fp16_to_f32_scalar(blk_scales_f16[b]);
    }
    return total;
}

typedef struct {
    LeoDiskStats sync_stats;
    uint64_t bitplane_rows_checked;
    uint64_t bitplane_rows_disk_fetched;
    uint64_t bitplane_lm_bytes_skipped;
    uint64_t bitplane_lm_bytes_read;
    int      lm_verify_executed;
    int      lm_verify_exact_match;
    uint64_t ram_tensor_hits;
    uint64_t spec_draft_tokens;
    uint64_t spec_accepted_tokens;
    uint64_t disk_sweeps;
    uint64_t total_zero_groups_skipped;
    uint64_t total_groups_seen;
} LeoRunMetrics;

/* Forward declaration of single-token / multi-token forward helper */
static int forward_token_logits_argmax(
    const LeoModelConfig  *cfg,
    const LeoCatalogue    *cat,
    LeoModelRuntime       *rt,
    LeoAsyncStreamer      *streamer,
    LeoOpenCL             *ocl,
    int                    use_avx2,
    int                    use_bitplane,
    int                    verify_lm,
    int                    token_id,
    float                 *hidden_state,   /* in/out [H], caller provides/maintains state or zeros per step */
    int                   *out_next_token,
    LeoRunMetrics         *metrics,
    void                  *expert_scratch,
    size_t                 expert_scratch_cap,
    void                  *row_scratch,
    size_t                 row_scratch_cap
) {
    int H = cfg->hidden_size;
    int I = cfg->intermediate_size;
    int L = cfg->num_hidden_layers;
    int V = cfg->vocab_size;
    int E = cfg->num_local_experts;
    int Kexp = cfg->num_experts_per_tok;

    float   *x_norm   = (float *)malloc((size_t)H * sizeof(float));
    float   *proj_out = (float *)malloc((size_t)H * sizeof(float));
    float   *gate_log = (float *)malloc((size_t)E * sizeof(float));
    float   *exp_hid  = (float *)malloc((size_t)I * sizeof(float));
    float   *exp_out  = (float *)malloc((size_t)H * sizeof(float));
    int16_t *xq_h     = (int16_t *)malloc((size_t)H * sizeof(int16_t));
    int16_t *xq_i     = (int16_t *)malloc((size_t)I * sizeof(int16_t));
    int32_t *out32_h  = (int32_t *)leo_alloc_aligned((size_t)H * sizeof(int32_t), 64U);
    int32_t *out32_i  = (int32_t *)leo_alloc_aligned((size_t)I * sizeof(int32_t), 64U);
    int max_dim = (H > I) ? H : I;
    int max_chunks = (max_dim / 4) * 3 + 64;
    LeoZeroBitChunk *chunks = (LeoZeroBitChunk *)malloc((size_t)max_chunks * sizeof(LeoZeroBitChunk));

    if (!x_norm || !proj_out || !gate_log || !exp_hid || !exp_out ||
        !xq_h || !xq_i || !out32_h || !out32_i || !chunks) {
        free(x_norm); free(proj_out); free(gate_log); free(exp_hid); free(exp_out);
        free(xq_h); free(xq_i); leo_free_aligned(out32_h); leo_free_aligned(out32_i); free(chunks);
        return -1;
    }

    /* 1. Read single token embedding row from disk/catalogue cleanly */
    if (token_id < 0 || token_id >= V) token_id = 0;
    uint64_t emb_row_bytes = (uint64_t)H * 2ULL;
    if (emb_row_bytes > (uint64_t)row_scratch_cap ||
        leo_read_exact_slice(cat, rt->embed_f16->shard_idx,
                             rt->embed_f16->file_offset + (uint64_t)token_id * emb_row_bytes,
                             (size_t)emb_row_bytes, row_scratch, &metrics->sync_stats) != 0) {
        free(x_norm); free(proj_out); free(gate_log); free(exp_hid); free(exp_out);
        free(xq_h); free(xq_i); leo_free_aligned(out32_h); leo_free_aligned(out32_i); free(chunks);
        return -2;
    }
    const uint16_t *emb_row = (const uint16_t *)row_scratch;
    for (int i = 0; i < H; ++i) hidden_state[i] = fp16_to_f32_scalar(emb_row[i]);

    /* 2. Kick off async prefetch for Layer 0 cold trunk if not RAM-resident */
    if (L > 0 && !rt->layers[0].ram_w_tern) {
        streamer_prefetch(streamer, 0, rt->layers[0].w_tern_packed);
    }

    /* 3. Layer loop with 2-slot async ring overlap */
    for (int l = 0; l < L; ++l) {
        LeoLayerBinding *lb = &rt->layers[l];
        const uint8_t *w_tern = NULL;
        if (lb->ram_w_tern) {
            w_tern = lb->ram_w_tern;
            metrics->ram_tensor_hits++;
        } else {
            int err = 0;
            w_tern = streamer_wait(streamer, l & 1, lb->w_tern_packed, &err);
            if (!w_tern) return -3;
        }
        /* Overlap Layer L+1 cold trunk read while CPU executes Layer L */
        if (l + 1 < L && !rt->layers[l + 1].ram_w_tern) {
            streamer_prefetch(streamer, (l + 1) & 1, rt->layers[l + 1].w_tern_packed);
        }

        const float *norm_w = (const float *)fetch_tensor_sync_or_ram(
            cat, lb->norm_w, lb->ram_norm_w, expert_scratch, expert_scratch_cap,
            &metrics->sync_stats, &metrics->ram_tensor_hits);
        if (!norm_w) return -3;
        f32_rmsnorm(x_norm, hidden_state, norm_w, H, cfg->rms_norm_eps);

        /* Ternary trunk projection via LEO-ZeroBit VPSHUFB (or Intel UHD OpenCL if --igpu) */
        float x_sc = 0.0f;
        quantize_f32_to_i16_det(x_norm, H, xq_h, &x_sc);
        int active_g = 0;
        if (ocl && ocl->ready) {
            int nc = zerobit_build_chunks(xq_h, H, chunks, max_chunks, &active_g);
            if (nc > 0) {
                if (leo_opencl_run_zerobit(ocl, w_tern, chunks, nc, H, H, out32_h) != 0) {
                    zerobit_gemv(w_tern, xq_h, out32_h, H, H, use_avx2, chunks, max_chunks, &active_g);
                }
            } else {
                memset(out32_h, 0, (size_t)H * sizeof(int32_t));
            }
        } else {
            zerobit_gemv(w_tern, xq_h, out32_h, H, H, use_avx2, chunks, max_chunks, &active_g);
        }
        metrics->total_groups_seen += (uint64_t)(H / 4);
        metrics->total_zero_groups_skipped += (uint64_t)((H / 4) - active_g);

        const float *t_scales = (const float *)fetch_tensor_sync_or_ram(
            cat, lb->w_tern_scale, lb->ram_w_tern_scale, expert_scratch, expert_scratch_cap,
            &metrics->sync_stats, &metrics->ram_tensor_hits);
        if (!t_scales) return -3;
        for (int m = 0; m < H; ++m) {
            proj_out[m] = (float)out32_h[m] * x_sc * t_scales[m];
        }
        for (int m = 0; m < H; ++m) hidden_state[m] += proj_out[m];

        /* MoE Router Gate (FP16) -> Top-K sparse experts (only routed experts touch disk) */
        const uint16_t *wg_f16 = (const uint16_t *)fetch_tensor_sync_or_ram(
            cat, lb->w_gate, lb->ram_w_gate, expert_scratch, expert_scratch_cap,
            &metrics->sync_stats, &metrics->ram_tensor_hits);
        if (!wg_f16) return -4;

        f32_rmsnorm(x_norm, hidden_state, NULL, H, cfg->rms_norm_eps);
        for (int e = 0; e < E; ++e) {
            gate_log[e] = fp16_dot_f32(wg_f16 + (size_t)e * (size_t)H, x_norm, H, use_avx2);
        }

        int top_idx[64];
        float top_w[64];
        int used[64];
        memset(used, 0, sizeof(used));
        float max_l = -1e30f;
        for (int k = 0; k < Kexp; ++k) {
            int best_e = -1;
            float best_v = -1e30f;
            for (int e = 0; e < E; ++e) {
                if (!used[e] && gate_log[e] > best_v) { best_v = gate_log[e]; best_e = e; }
            }
            used[best_e] = 1;
            top_idx[k] = best_e;
            top_w[k] = best_v;
            if (best_v > max_l) max_l = best_v;
        }
        float sum_e = 0.0f;
        for (int k = 0; k < Kexp; ++k) {
            top_w[k] = expf(top_w[k] - max_l);
            sum_e += top_w[k];
        }
        for (int k = 0; k < Kexp; ++k) top_w[k] /= sum_e;

        memset(exp_out, 0, (size_t)H * sizeof(float));
        float xq_norm_scale = 0.0f;
        quantize_f32_to_i16_det(x_norm, H, xq_h, &xq_norm_scale);

        for (int k = 0; k < Kexp; ++k) {
            int eidx = top_idx[k];
            const uint8_t *w_up = fetch_tensor_sync_or_ram(
                cat, lb->exp_up[eidx], lb->ram_exp_up[eidx], expert_scratch, expert_scratch_cap,
                &metrics->sync_stats, &metrics->ram_tensor_hits);
            if (!w_up) return -5;
            int ag_up = 0;
            zerobit_gemv(w_up, xq_h, out32_i, I, H, use_avx2, chunks, max_chunks, &ag_up);

            const float *up_s = (const float *)fetch_tensor_sync_or_ram(
                cat, lb->exp_up_s[eidx], lb->ram_exp_up_s[eidx], expert_scratch, expert_scratch_cap,
                &metrics->sync_stats, &metrics->ram_tensor_hits);
            if (!up_s) return -5;
            /* Squared-ReLU gating naturally drives high event sparsity into down-projection */
            for (int r = 0; r < I; ++r) {
                float u = (float)out32_i[r] * xq_norm_scale * up_s[r];
                exp_hid[r] = (u > 0.0f) ? (u * u) : 0.0f;
            }
            float mid_sc = 0.0f;
            quantize_f32_to_i16_det(exp_hid, I, xq_i, &mid_sc);
            const uint8_t *w_dn = fetch_tensor_sync_or_ram(
                cat, lb->exp_down[eidx], lb->ram_exp_down[eidx], expert_scratch, expert_scratch_cap,
                &metrics->sync_stats, &metrics->ram_tensor_hits);
            if (!w_dn) return -6;
            int ag_dn = 0;
            zerobit_gemv(w_dn, xq_i, out32_h, H, I, use_avx2, chunks, max_chunks, &ag_dn);
            metrics->total_groups_seen += (uint64_t)(I / 4);
            metrics->total_zero_groups_skipped += (uint64_t)((I / 4) - ag_dn);

            const float *dn_s = (const float *)fetch_tensor_sync_or_ram(
                cat, lb->exp_down_s[eidx], lb->ram_exp_down_s[eidx], expert_scratch, expert_scratch_cap,
                &metrics->sync_stats, &metrics->ram_tensor_hits);
            if (!dn_s) return -6;
            float rw = top_w[k];
            for (int r = 0; r < H; ++r) {
                exp_out[r] += rw * ((float)out32_h[r] * mid_sc * dn_s[r]);
            }
        }
        for (int r = 0; r < H; ++r) hidden_state[r] += exp_out[r];
    }

    /* 4. Final RMSNorm */
    const float *fnorm = (const float *)fetch_tensor_sync_or_ram(
        cat, rt->final_norm, rt->ram_final_norm, expert_scratch, expert_scratch_cap,
        &metrics->sync_stats, &metrics->ram_tensor_hits);
    if (!fnorm) return -6;
    f32_rmsnorm(x_norm, hidden_state, fnorm, H, cfg->rms_norm_eps);

    /* 5. LM Head Argmax: LEO-BitPlane Cauchy-Schwarz Pruning vs Brute-Force Disk Scan */
    int winner = 0;
    float best_logit = -1e30f;
    uint64_t row_bytes = (uint64_t)H * 2ULL;

    if (rt->ram_lm_head_f16) {
        /* Full RAM resident mode: score all rows directly in RAM */
        for (int v = 0; v < V; ++v) {
            float lg = fp16_dot_f32(rt->ram_lm_head_f16 + (size_t)v * (size_t)H, x_norm, H, use_avx2);
            if (lg > best_logit) { best_logit = lg; winner = v; }
            metrics->ram_tensor_hits++;
        }
        metrics->bitplane_rows_checked += (uint64_t)V;
    } else if (use_bitplane && rt->lm_coarse_q4 && rt->lm_coarse_scale && rt->lm_res_norm) {
        float x_norm_l2 = 0.0f;
        for (int i = 0; i < H; ++i) x_norm_l2 += x_norm[i] * x_norm[i];
        x_norm_l2 = sqrtf(x_norm_l2);

        float *ub = (float *)malloc((size_t)V * sizeof(float));
        if (!ub) return -7;

        int coarse_row_bytes = H / 2;
        int nblocks = H / 32;
        float best_lb = -1e30f;
        if (rt->ram_lm_coarse_q4 && rt->ram_lm_coarse_scale && rt->ram_lm_res_norm) {
            for (int v = 0; v < V; ++v) {
                float sc = bitplane_coarse_dot_row_q4g32(
                    rt->ram_lm_coarse_q4 + (size_t)v * (size_t)coarse_row_bytes,
                    rt->ram_lm_coarse_scale + (size_t)v * (size_t)nblocks,
                    x_norm, H);
                float rad = rt->ram_lm_res_norm[v] * x_norm_l2;
                float margin = rad + 1e-4f * x_norm_l2 + 1e-5f;
                ub[v] = sc + margin;
                float lb_v = sc - margin;
                if (lb_v > best_lb) best_lb = lb_v;
            }
        } else {
            /* Stream coarse q4/scales/res_norm in 256-row slabs when RAM budget < 4 MB */
            int slab_rows = 256;
            uint8_t  *cq_buf = (uint8_t *)leo_alloc_aligned((size_t)slab_rows * (size_t)coarse_row_bytes, LEO_SECTOR_BYTES);
            uint16_t *cs_buf = (uint16_t *)leo_alloc_aligned((size_t)slab_rows * (size_t)nblocks * sizeof(uint16_t), LEO_SECTOR_BYTES);
            float    *rn_buf = (float *)leo_alloc_aligned((size_t)slab_rows * sizeof(float), LEO_SECTOR_BYTES);
            if (!cq_buf || !cs_buf || !rn_buf) {
                leo_free_aligned(cq_buf); leo_free_aligned(cs_buf); leo_free_aligned(rn_buf);
                free(ub);
                return -7;
            }
            for (int vb = 0; vb < V; vb += slab_rows) {
                int cnt = (V - vb < slab_rows) ? (V - vb) : slab_rows;
                if (leo_read_exact_slice(cat, rt->lm_coarse_q4->shard_idx,
                                         rt->lm_coarse_q4->file_offset + (uint64_t)vb * (uint64_t)coarse_row_bytes,
                                         (size_t)cnt * (size_t)coarse_row_bytes, cq_buf, &metrics->sync_stats) != 0 ||
                    leo_read_exact_slice(cat, rt->lm_coarse_scale->shard_idx,
                                         rt->lm_coarse_scale->file_offset + (uint64_t)vb * (uint64_t)nblocks * sizeof(uint16_t),
                                         (size_t)cnt * (size_t)nblocks * sizeof(uint16_t), cs_buf, &metrics->sync_stats) != 0 ||
                    leo_read_exact_slice(cat, rt->lm_res_norm->shard_idx,
                                         rt->lm_res_norm->file_offset + (uint64_t)vb * sizeof(float),
                                         (size_t)cnt * sizeof(float), rn_buf, &metrics->sync_stats) != 0) {
                    leo_free_aligned(cq_buf); leo_free_aligned(cs_buf); leo_free_aligned(rn_buf);
                    free(ub);
                    return -8;
                }
                for (int r = 0; r < cnt; ++r) {
                    float sc = bitplane_coarse_dot_row_q4g32(
                        cq_buf + (size_t)r * (size_t)coarse_row_bytes,
                        cs_buf + (size_t)r * (size_t)nblocks,
                        x_norm, H);
                    float rad = rn_buf[r] * x_norm_l2;
                    float margin = rad + 1e-4f * x_norm_l2 + 1e-5f;
                    ub[vb + r] = sc + margin;
                    float lb_v = sc - margin;
                    if (lb_v > best_lb) best_lb = lb_v;
                }
            }
            leo_free_aligned(cq_buf); leo_free_aligned(cs_buf); leo_free_aligned(rn_buf);
        }
        metrics->bitplane_rows_checked += (uint64_t)V;

        /* Coalesce contiguous runs of surviving rows into bulk NVMe reads (<=256 KB) */
        int v = 0;
        uint8_t *bulk_buf = (uint8_t *)leo_alloc_aligned(256U * 1024U, LEO_SECTOR_BYTES);
        int max_bulk_rows = (int)((256U * 1024U) / row_bytes);
        if (max_bulk_rows < 1) max_bulk_rows = 1;
        while (v < V) {
            if (ub[v] < best_lb) {
                metrics->bitplane_lm_bytes_skipped += row_bytes;
                v++;
                continue;
            }
            int run_end = v + 1;
            while (run_end < V && (run_end - v) < max_bulk_rows && ub[run_end] >= best_lb) {
                run_end++;
            }
            int cnt = run_end - v;
            size_t span_bytes = (size_t)cnt * (size_t)row_bytes;
            if (!bulk_buf ||
                leo_read_exact_slice(cat, rt->lm_head_f16->shard_idx,
                                     rt->lm_head_f16->file_offset + (uint64_t)v * row_bytes,
                                     span_bytes, bulk_buf, &metrics->sync_stats) != 0) {
                leo_free_aligned(bulk_buf); free(ub); return -8;
            }
            metrics->bitplane_rows_disk_fetched += (uint64_t)cnt;
            metrics->bitplane_lm_bytes_read += (uint64_t)span_bytes;
            for (int r = 0; r < cnt; ++r) {
                float exact_lg = fp16_dot_f32((const uint16_t *)(bulk_buf + (size_t)r * (size_t)row_bytes),
                                              x_norm, H, use_avx2);
                if (exact_lg > best_logit) { best_logit = exact_lg; winner = v + r; }
            }
            v = run_end;
        }
        free(ub);

        if (verify_lm) {
            float ref_best = -1e30f;
            int ref_win = 0;
            int vb = 0;
            while (vb < V && bulk_buf) {
                int cnt = ((V - vb) > max_bulk_rows) ? max_bulk_rows : (V - vb);
                size_t span_bytes = (size_t)cnt * (size_t)row_bytes;
                if (leo_read_exact_slice(cat, rt->lm_head_f16->shard_idx,
                                         rt->lm_head_f16->file_offset + (uint64_t)vb * row_bytes,
                                         span_bytes, bulk_buf, &metrics->sync_stats) != 0) {
                    leo_free_aligned(bulk_buf); return -9;
                }
                for (int r = 0; r < cnt; ++r) {
                    float lg = fp16_dot_f32((const uint16_t *)(bulk_buf + (size_t)r * (size_t)row_bytes),
                                            x_norm, H, use_avx2);
                    if (lg > ref_best) { ref_best = lg; ref_win = vb + r; }
                }
                vb += cnt;
            }
            metrics->lm_verify_executed = 1;
            metrics->lm_verify_exact_match = (ref_win == winner);
            if (ref_win != winner) {
                fprintf(stderr, "[VERIFY_LM FAIL] BitPlane winner=%d (%.6f) != BruteForce=%d (%.6f)\n",
                        winner, best_logit, ref_win, ref_best);
            }
        }
        leo_free_aligned(bulk_buf);
    } else {
        /* Brute-force unpruned LM head streaming from NVMe (coalesced 256 KB blocks) */
        uint8_t *bulk_buf = (uint8_t *)leo_alloc_aligned(256U * 1024U, LEO_SECTOR_BYTES);
        int max_bulk_rows = (int)((256U * 1024U) / row_bytes);
        if (max_bulk_rows < 1) max_bulk_rows = 1;
        int vb = 0;
        while (vb < V && bulk_buf) {
            int cnt = ((V - vb) > max_bulk_rows) ? max_bulk_rows : (V - vb);
            size_t span_bytes = (size_t)cnt * (size_t)row_bytes;
            if (leo_read_exact_slice(cat, rt->lm_head_f16->shard_idx,
                                     rt->lm_head_f16->file_offset + (uint64_t)vb * row_bytes,
                                     span_bytes, bulk_buf, &metrics->sync_stats) != 0) {
                leo_free_aligned(bulk_buf); return -10;
            }
            metrics->bitplane_rows_disk_fetched += (uint64_t)cnt;
            metrics->bitplane_lm_bytes_read += (uint64_t)span_bytes;
            for (int r = 0; r < cnt; ++r) {
                float lg = fp16_dot_f32((const uint16_t *)(bulk_buf + (size_t)r * (size_t)row_bytes),
                                        x_norm, H, use_avx2);
                if (lg > best_logit) { best_logit = lg; winner = vb + r; }
            }
            vb += cnt;
        }
        leo_free_aligned(bulk_buf);
        metrics->bitplane_rows_checked += (uint64_t)V;
    }

    *out_next_token = winner;
    metrics->disk_sweeps++;

    free(x_norm); free(proj_out); free(gate_log); free(exp_hid); free(exp_out);
    free(xq_h); free(xq_i); leo_free_aligned(out32_h); leo_free_aligned(out32_i); free(chunks);
    return 0;
}

/* Single-sweep k-token speculative verification using RAM-resident draft head */
static int forward_spec_k_batch(
    const LeoModelConfig  *cfg,
    const LeoCatalogue    *cat,
    LeoModelRuntime       *rt,
    LeoAsyncStreamer      *streamer,
    int                    use_avx2,
    int                    use_bitplane,
    int                    cur_tok,
    int                    k_draft,
    int                   *out_accepted_tokens,
    int                   *out_num_accepted,
    LeoRunMetrics         *metrics,
    void                  *expert_scratch,
    size_t                 expert_scratch_cap,
    void                  *row_scratch
) {
    int H = cfg->hidden_size, I = cfg->intermediate_size, L = cfg->num_hidden_layers;
    int V = cfg->vocab_size, E = cfg->num_local_experts, Kexp = cfg->num_experts_per_tok;
    int R = cfg->draft_rank;
    if (!rt->ram_draft_u || !rt->ram_draft_v || R <= 0 || k_draft <= 1) return -99;

    /* Step A: Draft k candidate tokens purely in RAM (0 NVMe reads) */
    int draft_toks[16];
    int in_toks[16];
    if (k_draft > 16) k_draft = 16;
    in_toks[0] = cur_tok;

    float *tmp_r = (float *)malloc((size_t)R * sizeof(float));
    float *h_buf = (float *)malloc((size_t)k_draft * (size_t)H * sizeof(float));
    float *x_norm = (float *)malloc((size_t)k_draft * (size_t)H * sizeof(float));
    float *proj_out = (float *)malloc((size_t)H * sizeof(float));
    float *exp_hid = (float *)malloc((size_t)I * sizeof(float));
    float *exp_out = (float *)malloc((size_t)k_draft * (size_t)H * sizeof(float));
    int16_t *xq_h = (int16_t *)malloc((size_t)H * sizeof(int16_t));
    int16_t *xq_i = (int16_t *)malloc((size_t)I * sizeof(int16_t));
    int32_t *out32_h = (int32_t *)leo_alloc_aligned((size_t)H * sizeof(int32_t), 64U);
    int32_t *out32_i = (int32_t *)leo_alloc_aligned((size_t)I * sizeof(int32_t), 64U);
    int max_chunks = (((H > I) ? H : I) / 4) * 3 + 64;
    LeoZeroBitChunk *chunks = (LeoZeroBitChunk *)malloc((size_t)max_chunks * sizeof(LeoZeroBitChunk));

    /* Fetch k input embeddings (1st token cur_tok + k-1 draft predictions) */
    uint64_t row_bytes = (uint64_t)H * 2ULL;
    for (int b = 0; b < k_draft; ++b) {
        int tid = in_toks[b];
        if (leo_read_exact_slice(cat, rt->embed_f16->shard_idx,
                                 rt->embed_f16->file_offset + (uint64_t)tid * row_bytes,
                                 (size_t)row_bytes, row_scratch, &metrics->sync_stats) != 0)
            return -2;
        const uint16_t *erow = (const uint16_t *)row_scratch;
        for (int i = 0; i < H; ++i) h_buf[b * H + i] = fp16_to_f32_scalar(erow[i]);

        /* Draft next token in RAM: logits_draft = V @ (U^T @ h) */
        for (int r = 0; r < R; ++r) {
            float acc = 0.0f;
            for (int i = 0; i < H; ++i) acc += h_buf[b * H + i] * rt->ram_draft_u[r * H + i];
            tmp_r[r] = acc;
        }
        int d_best = 0;
        float d_max = -1e30f;
        for (int v = 0; v < V; ++v) {
            float lg = 0.0f;
            for (int r = 0; r < R; ++r) lg += rt->ram_draft_v[v * R + r] * tmp_r[r];
            if (lg > d_max) { d_max = lg; d_best = v; }
        }
        draft_toks[b] = d_best;
        if (b + 1 < k_draft) in_toks[b + 1] = d_best;
    }
    metrics->spec_draft_tokens += (uint64_t)(k_draft - 1);

    /* Step B: Verify all k positions across ONE NVMe layer sweep */
    if (L > 0 && !rt->layers[0].ram_w_tern) streamer_prefetch(streamer, 0, rt->layers[0].w_tern_packed);

    for (int l = 0; l < L; ++l) {
        LeoLayerBinding *lb = &rt->layers[l];
        const uint8_t *w_tern = lb->ram_w_tern;
        if (!w_tern) {
            int err = 0;
            w_tern = streamer_wait(streamer, l & 1, lb->w_tern_packed, &err);
            if (!w_tern) return -3;
        } else metrics->ram_tensor_hits++;
        if (l + 1 < L && !rt->layers[l + 1].ram_w_tern) {
            streamer_prefetch(streamer, (l + 1) & 1, rt->layers[l + 1].w_tern_packed);
        }

        /* Apply norm_w BEFORE t_scales overwrites expert_scratch */
        const float *norm_w = (const float *)fetch_tensor_sync_or_ram(
            cat, lb->norm_w, lb->ram_norm_w, expert_scratch, expert_scratch_cap,
            &metrics->sync_stats, &metrics->ram_tensor_hits);
        if (!norm_w) return -3;
        for (int b = 0; b < k_draft; ++b) {
            f32_rmsnorm(x_norm + b * H, h_buf + b * H, norm_w, H, cfg->rms_norm_eps);
        }

        const float *t_scales = (const float *)fetch_tensor_sync_or_ram(
            cat, lb->w_tern_scale, lb->ram_w_tern_scale, expert_scratch, expert_scratch_cap,
            &metrics->sync_stats, &metrics->ram_tensor_hits);
        if (!t_scales) return -3;
        float *t_sc_copy = (float *)malloc((size_t)H * sizeof(float));
        memcpy(t_sc_copy, t_scales, (size_t)H * sizeof(float));

        for (int b = 0; b < k_draft; ++b) {
            float x_sc = 0.0f;
            quantize_f32_to_i16_det(x_norm + b * H, H, xq_h, &x_sc);
            int ag = 0;
            zerobit_gemv(w_tern, xq_h, out32_h, H, H, use_avx2, chunks, max_chunks, &ag);
            for (int m = 0; m < H; ++m) h_buf[b * H + m] += (float)out32_h[m] * x_sc * t_sc_copy[m];
        }
        free(t_sc_copy);

        /* Router gate for all k tokens -> union of active experts read ONCE! */
        const uint16_t *wg_f16 = (const uint16_t *)fetch_tensor_sync_or_ram(
            cat, lb->w_gate, lb->ram_w_gate, expert_scratch, expert_scratch_cap,
            &metrics->sync_stats, &metrics->ram_tensor_hits);
        if (!wg_f16) return -4;
        int exp_needed[64] = {0};
        int batch_top_e[16][64];
        float batch_top_w[16][64];
        float *gate_log = (float *)malloc((size_t)E * sizeof(float));
        for (int b = 0; b < k_draft; ++b) {
            f32_rmsnorm(x_norm + b * H, h_buf + b * H, NULL, H, cfg->rms_norm_eps);
            for (int e = 0; e < E; ++e) gate_log[e] = fp16_dot_f32(wg_f16 + (size_t)e * H, x_norm + b * H, H, use_avx2);
            int used[64] = {0};
            float mx = -1e30f;
            for (int k = 0; k < Kexp; ++k) {
                int be = -1; float bv = -1e30f;
                for (int e = 0; e < E; ++e) if (!used[e] && gate_log[e] > bv) { bv = gate_log[e]; be = e; }
                used[be] = 1; exp_needed[be] = 1;
                batch_top_e[b][k] = be; batch_top_w[b][k] = bv;
                if (bv > mx) mx = bv;
            }
            float se = 0.0f;
            for (int k = 0; k < Kexp; ++k) { batch_top_w[b][k] = expf(batch_top_w[b][k] - mx); se += batch_top_w[b][k]; }
            for (int k = 0; k < Kexp; ++k) batch_top_w[b][k] /= se;
        }
        free(gate_log);

        memset(exp_out, 0, (size_t)k_draft * (size_t)H * sizeof(float));
        /* Store each (token b, expert slot k) result separately to preserve exact top-k summation order */
        float *slot_out  = (float *)calloc((size_t)k_draft * (size_t)Kexp * (size_t)H, sizeof(float));
        float *mid_batch = (float *)malloc((size_t)k_draft * (size_t)I * sizeof(float));
        for (int e = 0; e < E; ++e) {
            if (!exp_needed[e]) continue;
            const uint8_t *w_up = fetch_tensor_sync_or_ram(
                cat, lb->exp_up[e], lb->ram_exp_up[e], expert_scratch, expert_scratch_cap,
                &metrics->sync_stats, &metrics->ram_tensor_hits);
            if (!w_up) return -5;
            for (int b = 0; b < k_draft; ++b) {
                int active = 0;
                for (int k = 0; k < Kexp; ++k) if (batch_top_e[b][k] == e) active = 1;
                if (!active) continue;
                float xsc = 0.0f;
                quantize_f32_to_i16_det(x_norm + b * H, H, xq_h, &xsc);
                int ag = 0;
                zerobit_gemv(w_up, xq_h, out32_i, I, H, use_avx2, chunks, max_chunks, &ag);
                for (int r = 0; r < I; ++r) mid_batch[b * I + r] = (float)out32_i[r] * xsc;
            }
            const float *up_s = (const float *)fetch_tensor_sync_or_ram(
                cat, lb->exp_up_s[e], lb->ram_exp_up_s[e], expert_scratch, expert_scratch_cap,
                &metrics->sync_stats, &metrics->ram_tensor_hits);
            if (!up_s) return -5;
            for (int b = 0; b < k_draft; ++b) {
                int active = 0;
                for (int k = 0; k < Kexp; ++k) if (batch_top_e[b][k] == e) active = 1;
                if (!active) continue;
                for (int r = 0; r < I; ++r) {
                    float u = mid_batch[b * I + r] * up_s[r];
                    mid_batch[b * I + r] = (u > 0.0f) ? (u * u) : 0.0f;
                }
            }
            const uint8_t *w_dn = fetch_tensor_sync_or_ram(
                cat, lb->exp_down[e], lb->ram_exp_down[e], expert_scratch, expert_scratch_cap,
                &metrics->sync_stats, &metrics->ram_tensor_hits);
            if (!w_dn) return -6;
            float *dn_tmp = (float *)malloc((size_t)k_draft * (size_t)H * sizeof(float));
            for (int b = 0; b < k_draft; ++b) {
                int active = 0;
                for (int k = 0; k < Kexp; ++k) if (batch_top_e[b][k] == e) active = 1;
                if (!active) continue;
                float msc = 0.0f;
                quantize_f32_to_i16_det(mid_batch + b * I, I, xq_i, &msc);
                int ag = 0;
                zerobit_gemv(w_dn, xq_i, out32_h, H, I, use_avx2, chunks, max_chunks, &ag);
                for (int r = 0; r < H; ++r) dn_tmp[b * H + r] = (float)out32_h[r] * msc;
            }
            const float *dn_s = (const float *)fetch_tensor_sync_or_ram(
                cat, lb->exp_down_s[e], lb->ram_exp_down_s[e], expert_scratch, expert_scratch_cap,
                &metrics->sync_stats, &metrics->ram_tensor_hits);
            if (!dn_s) return -6;
            for (int b = 0; b < k_draft; ++b) {
                for (int k = 0; k < Kexp; ++k) {
                    if (batch_top_e[b][k] == e) {
                        float rw = batch_top_w[b][k];
                        float *dst_slot = slot_out + ((size_t)(b * Kexp + k) * (size_t)H);
                        for (int r = 0; r < H; ++r) dst_slot[r] = rw * (dn_tmp[b * H + r] * dn_s[r]);
                    }
                }
            }
            free(dn_tmp);
        }
        for (int b = 0; b < k_draft; ++b) {
            for (int k = 0; k < Kexp; ++k) {
                const float *src_slot = slot_out + ((size_t)(b * Kexp + k) * (size_t)H);
                for (int r = 0; r < H; ++r) exp_out[b * H + r] += src_slot[r];
            }
            for (int r = 0; r < H; ++r) h_buf[b * H + r] += exp_out[b * H + r];
        }
        free(slot_out);
        free(mid_batch);
    }

    /* Step C: Score k LM-heads (with BitPlane pruning) and verify exact prefix match */
    const float *fnorm = (const float *)fetch_tensor_sync_or_ram(
        cat, rt->final_norm, rt->ram_final_norm, expert_scratch, expert_scratch_cap,
        &metrics->sync_stats, &metrics->ram_tensor_hits);
    if (!fnorm) return -6;

    int exact_next[16];
    for (int b = 0; b < k_draft; ++b) {
        f32_rmsnorm(x_norm, h_buf + b * H, fnorm, H, cfg->rms_norm_eps);
        int win = 0;
        float best_l = -1e30f;
        if (rt->ram_lm_head_f16) {
            for (int v = 0; v < V; ++v) {
                float lg = fp16_dot_f32(rt->ram_lm_head_f16 + (size_t)v * H, x_norm, H, use_avx2);
                if (lg > best_l) { best_l = lg; win = v; }
            }
            metrics->bitplane_rows_checked += (uint64_t)V;
        } else if (use_bitplane && rt->ram_lm_coarse_q4 && rt->ram_lm_coarse_scale && rt->ram_lm_res_norm) {
            float xn = 0.0f;
            for (int i = 0; i < H; ++i) xn += x_norm[i] * x_norm[i];
            xn = sqrtf(xn);
            float *ub = (float *)malloc((size_t)V * sizeof(float));
            float best_lb = -1e30f;
            int ccols = H / 2;
            int nblocks = H / 32;
            for (int v = 0; v < V; ++v) {
                float sc = bitplane_coarse_dot_row_q4g32(
                    rt->ram_lm_coarse_q4 + (size_t)v * (size_t)ccols,
                    rt->ram_lm_coarse_scale + (size_t)v * (size_t)nblocks,
                    x_norm, H);
                float margin = rt->ram_lm_res_norm[v] * xn + 1e-4f * xn + 1e-5f;
                ub[v] = sc + margin;
                if (sc - margin > best_lb) best_lb = sc - margin;
            }
            metrics->bitplane_rows_checked += (uint64_t)V;
            for (int v = 0; v < V; ++v) {
                if (ub[v] < best_lb) {
                    metrics->bitplane_lm_bytes_skipped += row_bytes;
                    continue;
                }
                leo_read_exact_slice(cat, rt->lm_head_f16->shard_idx,
                                     rt->lm_head_f16->file_offset + (uint64_t)v * row_bytes,
                                     (size_t)row_bytes, row_scratch, &metrics->sync_stats);
                metrics->bitplane_rows_disk_fetched++;
                metrics->bitplane_lm_bytes_read += row_bytes;
                float lg = fp16_dot_f32((const uint16_t *)row_scratch, x_norm, H, use_avx2);
                if (lg > best_l) { best_l = lg; win = v; }
            }
            free(ub);
        } else {
            for (int v = 0; v < V; ++v) {
                leo_read_exact_slice(cat, rt->lm_head_f16->shard_idx,
                                     rt->lm_head_f16->file_offset + (uint64_t)v * row_bytes,
                                     (size_t)row_bytes, row_scratch, &metrics->sync_stats);
                metrics->bitplane_rows_disk_fetched++;
                metrics->bitplane_lm_bytes_read += row_bytes;
                float lg = fp16_dot_f32((const uint16_t *)row_scratch, x_norm, H, use_avx2);
                if (lg > best_l) { best_l = lg; win = v; }
            }
            metrics->bitplane_rows_checked += (uint64_t)V;
        }
        exact_next[b] = win;
    }
    metrics->disk_sweeps++;

    int accepted = 0;
    for (int b = 0; b < k_draft; ++b) {
        out_accepted_tokens[accepted++] = exact_next[b];
        if (b + 1 < k_draft) {
            if (exact_next[b] == draft_toks[b]) metrics->spec_accepted_tokens++;
            else break; /* exact divergence stops accepting later tokens -> 100% lossless! */
        }
    }
    *out_num_accepted = accepted;

    free(tmp_r); free(h_buf); free(x_norm); free(proj_out); free(exp_hid); free(exp_out);
    free(xq_h); free(xq_i); leo_free_aligned(out32_h); leo_free_aligned(out32_i); free(chunks);
    return 0;
}

/* ========================================================================= */
/* 9. CLI Main Entrypoint                                                    */
/* ========================================================================= */

static void print_usage(void) {
    printf(
        "LEO-in-C: Standalone <200KB C99 NVMe-Streaming + AVX2 ZeroBit + BitPlane Engine\n"
        "Usage:\n"
        "  leo --inspect <file.gguf | model_dir>\n"
        "  leo --model <model_dir> --ram <16M|64M|1G|2G|4G|8G|12G|full>\n"
        "      [--steps N] [--prompt-token ID] [--spec-k K] [--scalar]\n"
        "      [--no-bitplane] [--verify-lm] [--igpu]\n"
    );
}

int main(int argc, char **argv) {
    const char *model_dir = NULL;
    const char *inspect_path = NULL;
    const char *ram_str = "64M";
    int steps = 8;
    int prompt_tok = 1;
    int spec_k = 1;
    int force_scalar = 0;
    int use_bitplane = 1;
    int verify_lm = 0;
    int use_igpu = 0;

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--model") == 0 && i + 1 < argc) model_dir = argv[++i];
        else if (strcmp(argv[i], "--inspect") == 0 && i + 1 < argc) inspect_path = argv[++i];
        else if (strcmp(argv[i], "--ram") == 0 && i + 1 < argc) ram_str = argv[++i];
        else if (strcmp(argv[i], "--steps") == 0 && i + 1 < argc) steps = atoi(argv[++i]);
        else if (strcmp(argv[i], "--prompt-token") == 0 && i + 1 < argc) prompt_tok = atoi(argv[++i]);
        else if (strcmp(argv[i], "--spec-k") == 0 && i + 1 < argc) spec_k = atoi(argv[++i]);
        else if (strcmp(argv[i], "--spec") == 0 && i + 1 < argc) {
            int s = atoi(argv[++i]);
            spec_k = (s > 0) ? (s == 1 ? 4 : s) : 1;
        }
        else if (strcmp(argv[i], "--scalar") == 0) force_scalar = 1;
        else if (strcmp(argv[i], "--no-bitplane") == 0) use_bitplane = 0;
        else if (strcmp(argv[i], "--verify-lm") == 0) verify_lm = 1;
        else if (strcmp(argv[i], "--igpu") == 0) use_igpu = 1;
        else if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
            print_usage(); return 0;
        } else {
            fprintf(stderr, "Unknown argument: %s\n", argv[i]);
            return 2;
        }
    }

    if (inspect_path) {
        size_t sl = strlen(inspect_path);
        if (sl >= 5U && strcmp(inspect_path + sl - 5U, ".gguf") == 0) {
            return inspect_gguf_file(inspect_path);
        }
        model_dir = inspect_path;
    }

    if (!model_dir) { print_usage(); return 2; }

    LeoCpuCaps cpu = leo_detect_cpu();
    int use_avx2 = (!force_scalar && cpu.has_avx2 && cpu.has_fma && cpu.has_f16c) ? 1 : 0;

    LeoModelConfig cfg;
    memset(&cfg, 0, sizeof(cfg));
    g_safetensors_meta_mask = 0;
    int cfg_from_json = 0;
    size_t ml = strlen(model_dir);
    int is_single_st = (ml >= 12U && strcmp(model_dir + ml - 12U, ".safetensors") == 0);

    if (!is_single_st) {
        char cfg_path[LEO_MAX_PATH];
        snprintf(cfg_path, sizeof(cfg_path), "%s/config.json", model_dir);
        FILE *fcfg = fopen(cfg_path, "rb");
        if (fcfg) {
            fclose(fcfg);
            if (parse_config_json(cfg_path, &cfg) != 0) return 3;
            cfg_from_json = 1;
        }
    }

    LeoCatalogue cat;
    if (catalogue_init(&cat, 1024U) != 0) return 4;

    if (is_single_st) {
        if (parse_safetensors_shard(&cat, model_dir) != 0) { catalogue_close(&cat); return 5; }
    } else {
        /* Load single model.safetensors or multi-shard shard_000.safetensors .. */
        char single_path[LEO_MAX_PATH];
        snprintf(single_path, sizeof(single_path), "%s/model.safetensors", model_dir);
        FILE *chk = fopen(single_path, "rb");
        if (chk) {
            fclose(chk);
            if (parse_safetensors_shard(&cat, single_path) != 0) { catalogue_close(&cat); return 5; }
        } else {
            for (int s = 0; s < LEO_MAX_SHARDS; ++s) {
                char sp[LEO_MAX_PATH];
                snprintf(sp, sizeof(sp), "%s/model-%05d.safetensors", model_dir, s);
                FILE *fc = fopen(sp, "rb");
                if (!fc) break;
                fclose(fc);
                if (parse_safetensors_shard(&cat, sp) != 0) { catalogue_close(&cat); return 5; }
            }
        }
    }
    if (cat.num_shards == 0) {
        fprintf(stderr, "[ERROR] No .safetensors shards found inside: %s\n", model_dir);
        catalogue_close(&cat);
        return 6;
    }
    if (!cfg_from_json) {
        int vrc = validate_model_config(&g_safetensors_meta_cfg, g_safetensors_meta_mask);
        if (vrc != 0) {
            if (vrc == -10) {
                fprintf(stderr, "[ERROR] Missing required __metadata__ architecture fields (d_model, n_layers, n_experts, top_k_experts, vocab_size, d_ff).\n");
            }
            catalogue_close(&cat);
            return 3;
        }
        cfg = g_safetensors_meta_cfg;
    }

    if (inspect_path) {
        printf("SafeTensors Catalogue Probe: %s\n", model_dir);
        printf("  shards=%u  tensors=%zu  total_weights=%.2f MB  CPU_ISA=(avx2=%d fma=%d f16c=%d vnni=%d avx512=%d)\n",
               cat.num_shards, cat.count, (double)cat.total_weight_bytes / (1024.0 * 1024.0),
               cpu.has_avx2, cpu.has_fma, cpu.has_f16c, cpu.has_avx_vnni, cpu.has_avx512);
        printf("  config: layers=%d hidden=%d inter=%d vocab=%d experts=%d top_k=%d\n",
               cfg.num_hidden_layers, cfg.hidden_size, cfg.intermediate_size,
               cfg.vocab_size, cfg.num_local_experts, cfg.num_experts_per_tok);
        catalogue_close(&cat);
        return 0;
    }

    /* Bind required tensors via FNV-1a catalogue */
    LeoModelRuntime rt;
    memset(&rt, 0, sizeof(rt));
    rt.layers = (LeoLayerBinding *)calloc((size_t)cfg.num_hidden_layers, sizeof(LeoLayerBinding));
    if (!rt.layers) { catalogue_close(&cat); return 7; }

    if (!require_tensor(&cat, "model.embed_tokens.weight", &rt.embed_f16) ||
        !require_tensor(&cat, "model.norm.weight", &rt.final_norm) ||
        !require_tensor(&cat, "lm_head.weight", &rt.lm_head_f16)) {
        catalogue_close(&cat); return 8;
    }
    rt.lm_coarse_q4    = catalogue_find(&cat, "lm_head.coarse_q4");
    rt.lm_coarse_scale = catalogue_find(&cat, "lm_head.coarse_scale");
    rt.lm_res_norm     = catalogue_find(&cat, "lm_head.res_norm");
    rt.draft_u         = catalogue_find(&cat, "spec.draft_u");
    rt.draft_v         = catalogue_find(&cat, "spec.draft_v");

    uint64_t max_stream_unit = 0;
    for (int l = 0; l < cfg.num_hidden_layers; ++l) {
        char nbuf[LEO_MAX_NAME];
        LeoLayerBinding *lb = &rt.layers[l];
        snprintf(nbuf, sizeof(nbuf), "layers.%d.attn_proj.weight", l);
        if (!require_tensor(&cat, nbuf, &lb->w_tern_packed)) return 8;
        if (lb->w_tern_packed->nbytes > max_stream_unit) max_stream_unit = lb->w_tern_packed->nbytes;
        snprintf(nbuf, sizeof(nbuf), "layers.%d.attn_proj.scale", l);
        if (!require_tensor(&cat, nbuf, &lb->w_tern_scale)) return 8;
        snprintf(nbuf, sizeof(nbuf), "layers.%d.mlp.gate.weight", l);
        if (!require_tensor(&cat, nbuf, &lb->w_gate)) return 8;
        snprintf(nbuf, sizeof(nbuf), "layers.%d.input_layernorm.weight", l);
        if (!require_tensor(&cat, nbuf, &lb->norm_w)) return 8;

        for (int e = 0; e < cfg.num_local_experts; ++e) {
            snprintf(nbuf, sizeof(nbuf), "layers.%d.mlp.experts.%d.up.weight", l, e);
            if (!require_tensor(&cat, nbuf, &lb->exp_up[e])) return 8;
            if (lb->exp_up[e]->nbytes > max_stream_unit) max_stream_unit = lb->exp_up[e]->nbytes;
            snprintf(nbuf, sizeof(nbuf), "layers.%d.mlp.experts.%d.up.scale", l, e);
            if (!require_tensor(&cat, nbuf, &lb->exp_up_s[e])) return 8;
            snprintf(nbuf, sizeof(nbuf), "layers.%d.mlp.experts.%d.down.weight", l, e);
            if (!require_tensor(&cat, nbuf, &lb->exp_down[e])) return 8;
            if (lb->exp_down[e]->nbytes > max_stream_unit) max_stream_unit = lb->exp_down[e]->nbytes;
            snprintf(nbuf, sizeof(nbuf), "layers.%d.mlp.experts.%d.down.scale", l, e);
            if (!require_tensor(&cat, nbuf, &lb->exp_down_s[e])) return 8;
        }
    }

    int is_full_ram = 0;
    size_t ram_cap = parse_ram_arg(ram_str, &is_full_ram);
    if (ram_cap == 0U) {
        fprintf(stderr, "[ERROR] Invalid --ram specification: %s\n", ram_str);
        return 9;
    }

    size_t ring_slot_sz = align_up_sz((size_t)max_stream_unit, LEO_SECTOR_BYTES);
    size_t essential_ram = 2U * ring_slot_sz + (size_t)max_stream_unit + 2U * 1024U * 1024U;
    uint64_t resident_budget = 0ULL;
    if (is_full_ram) resident_budget = cat.total_weight_bytes + 64ULL * 1024ULL * 1024ULL;
    else if (ram_cap > essential_ram) resident_budget = (uint64_t)(ram_cap - essential_ram);

    LeoAsyncStreamer streamer;
    if (streamer_init(&streamer, &cat, ring_slot_sz) != 0) {
        fprintf(stderr, "[ERROR] Async streamer init failed\n");
        return 10;
    }

    /* Optional Intel UHD 48-EU OpenCL runtime */
    LeoOpenCL ocl;
    memset(&ocl, 0, sizeof(ocl));
    if (use_igpu) {
        if (leo_opencl_init(&ocl) != 0) {
            fprintf(stderr, "[WARN] Intel OpenCL GPU unavailable; continuing deterministically on CPU.\n");
        }
    }

    /* Deterministically pin high-leverage metadata & layers up to resident_budget */
    uint64_t budget_left = resident_budget;
    uint64_t pinned_bytes = 0ULL;
    LeoDiskStats init_stats;
    memset(&init_stats, 0, sizeof(init_stats));
    init_stats.bounce_cap = ring_slot_sz + 8192U;
    init_stats.bounce_buf = leo_alloc_aligned(init_stats.bounce_cap, LEO_SECTOR_BYTES);

    /* Pin tiny runtime metadata first (draft head + BitPlane coarse + norms) if budget permits */
    try_pin_tensor(&cat, rt.final_norm, &budget_left, &init_stats, (void **)&rt.ram_final_norm);
    if (use_bitplane) {
        try_pin_tensor(&cat, rt.lm_coarse_scale, &budget_left, &init_stats, (void **)&rt.ram_lm_coarse_scale);
        try_pin_tensor(&cat, rt.lm_res_norm, &budget_left, &init_stats, (void **)&rt.ram_lm_res_norm);
        try_pin_tensor(&cat, rt.lm_coarse_q4, &budget_left, &init_stats, (void **)&rt.ram_lm_coarse_q4);
    }
    if (spec_k > 1) {
        try_pin_tensor(&cat, rt.draft_u, &budget_left, &init_stats, (void **)&rt.ram_draft_u);
        try_pin_tensor(&cat, rt.draft_v, &budget_left, &init_stats, (void **)&rt.ram_draft_v);
    }
    /* Pin layers greedily while within budget */
    for (int l = 0; l < cfg.num_hidden_layers; ++l) {
        LeoLayerBinding *lb = &rt.layers[l];
        try_pin_tensor(&cat, lb->norm_w, &budget_left, &init_stats, (void **)&lb->ram_norm_w);
        try_pin_tensor(&cat, lb->w_tern_scale, &budget_left, &init_stats, (void **)&lb->ram_w_tern_scale);
        try_pin_tensor(&cat, lb->w_gate, &budget_left, &init_stats, (void **)&lb->ram_w_gate);
        try_pin_tensor(&cat, lb->w_tern_packed, &budget_left, &init_stats, (void **)&lb->ram_w_tern);
        for (int e = 0; e < cfg.num_local_experts; ++e) {
            try_pin_tensor(&cat, lb->exp_up_s[e], &budget_left, &init_stats, (void **)&lb->ram_exp_up_s[e]);
            try_pin_tensor(&cat, lb->exp_down_s[e], &budget_left, &init_stats, (void **)&lb->ram_exp_down_s[e]);
            try_pin_tensor(&cat, lb->exp_up[e], &budget_left, &init_stats, (void **)&lb->ram_exp_up[e]);
            try_pin_tensor(&cat, lb->exp_down[e], &budget_left, &init_stats, (void **)&lb->ram_exp_down[e]);
        }
    }
    if (is_full_ram || rt.lm_head_f16->nbytes <= budget_left) {
        try_pin_tensor(&cat, rt.lm_head_f16, &budget_left, &init_stats, (void **)&rt.ram_lm_head_f16);
    }
    pinned_bytes = resident_budget - budget_left;
    leo_free_aligned(init_stats.bounce_buf);

    void *expert_scratch = leo_alloc_aligned(ring_slot_sz, LEO_SECTOR_BYTES);
    size_t row_cap = align_up_sz((size_t)cfg.hidden_size * 2U, LEO_SECTOR_BYTES);
    void *row_scratch = leo_alloc_aligned(row_cap, LEO_SECTOR_BYTES);
    float *hidden = (float *)calloc((size_t)cfg.hidden_size, sizeof(float));
    int *gen_tokens = (int *)calloc((size_t)(steps + 16), sizeof(int));

    LeoRunMetrics metrics;
    memset(&metrics, 0, sizeof(metrics));
    int cur = prompt_tok;
    int produced = 0;

    double t_start = leo_now_ms();
    while (produced < steps) {
        if (spec_k > 1 && rt.ram_draft_u && rt.ram_draft_v) {
            int rem = steps - produced;
            int k_use = (spec_k < rem) ? spec_k : rem;
            if (k_use > 1) {
                int acc_buf[16];
                int n_acc = 0;
                if (forward_spec_k_batch(&cfg, &cat, &rt, &streamer, use_avx2, use_bitplane,
                                         cur, k_use, acc_buf, &n_acc, &metrics,
                                         expert_scratch, ring_slot_sz, row_scratch) != 0) {
                    fprintf(stderr, "[ERROR] forward_spec_k_batch failed\n"); return 11;
                }
                for (int j = 0; j < n_acc && produced < steps; ++j) {
                    gen_tokens[produced++] = acc_buf[j];
                    cur = acc_buf[j];
                }
                continue;
            }
        }

        int next_tok = 0;
        if (forward_token_logits_argmax(&cfg, &cat, &rt, &streamer, use_igpu ? &ocl : NULL,
                                        use_avx2, (use_bitplane && rt.lm_coarse_q4 != NULL),
                                        (verify_lm && produced == 0),
                                        cur, hidden, &next_tok, &metrics,
                                        expert_scratch, ring_slot_sz, row_scratch, row_cap) != 0) {
            fprintf(stderr, "[ERROR] forward_token_logits_argmax failed at step %d\n", produced);
            return 12;
        }
        gen_tokens[produced++] = next_tok;
        cur = next_tok;
    }
    double total_ms = leo_now_ms() - t_start;

    char tok_sha[65];
    sha256_hex(gen_tokens, (size_t)produced * sizeof(int), tok_sha);
    uint64_t os_peak_rss = leo_peak_rss_bytes();
    uint64_t tot_unbuf = streamer.stats.bytes_read_unbuffered + metrics.sync_stats.bytes_read_unbuffered;
    uint64_t tot_buf   = streamer.stats.bytes_read_buffered   + metrics.sync_stats.bytes_read_buffered;
    uint64_t total_disk_bytes = tot_unbuf + tot_buf;
    double   tot_io_ms = streamer.stats.disk_read_ms + metrics.sync_stats.disk_read_ms;
    uint64_t lm_total = metrics.bitplane_lm_bytes_skipped + metrics.bitplane_lm_bytes_read;
    double lm_skip_pct = (lm_total > 0ULL) ? (100.0 * (double)metrics.bitplane_lm_bytes_skipped / (double)lm_total) : 0.0;
    double tps = (total_ms > 0.0) ? ((double)produced * 1000.0 / total_ms) : 0.0;

    printf("=== LEO-in-C Run Summary ===\n");
    printf("model_dir=%s  total_weights_mb=%.2f  ram_preset=%s  pinned_mb=%.2f  os_peak_rss_mb=%.2f\n",
           model_dir, (double)cat.total_weight_bytes / (1024.0 * 1024.0),
           ram_str, (double)pinned_bytes / (1024.0 * 1024.0),
           (double)os_peak_rss / (1024.0 * 1024.0));
    printf("kernel_mode=%s  igpu_opencl=%s (%u EUs)  unbuffered_io=%s  spec_k=%d  bitplane=%s\n",
           use_avx2 ? "AVX2_VPSHUFB_F16C" : "SCALAR_DETERMINISTIC",
           ocl.ready ? ocl.device_name : "DISABLED",
           ocl.ready ? ocl.compute_units : 0U,
           cat.shards[0].is_unbuffered_ok ? "YES" : "BUFFERED_FALLBACK",
           spec_k, (use_bitplane && rt.lm_coarse_q4) ? "ON" : "OFF");
    printf("steps=%d  disk_sweeps=%llu  elapsed_ms=%.2f  ms_per_tok=%.2f  tok_per_sec=%.2f\n",
           produced, (unsigned long long)metrics.disk_sweeps, total_ms,
           produced > 0 ? total_ms / produced : 0.0, tps);
    printf("nvme_streamed_mb=%.2f  unbuffered_mb=%.2f  disk_io_ms=%.2f  ram_tensor_hits=%llu\n",
           (double)total_disk_bytes / (1024.0 * 1024.0),
           (double)tot_unbuf / (1024.0 * 1024.0),
           tot_io_ms,
           (unsigned long long)metrics.ram_tensor_hits);
    printf("bitplane_lm_skip_pct=%.2f  lm_rows_fetched=%llu/%llu  verify_lm=%s  spec_accepted=%llu/%llu\n",
           lm_skip_pct,
           (unsigned long long)metrics.bitplane_rows_disk_fetched,
           (unsigned long long)metrics.bitplane_rows_checked,
           metrics.lm_verify_executed ? (metrics.lm_verify_exact_match ? "EXACT_MATCH" : "MISMATCH") : "SKIPPED",
           (unsigned long long)metrics.spec_accepted_tokens,
           (unsigned long long)metrics.spec_draft_tokens);
    printf("token_ids=[");
    for (int i = 0; i < produced; ++i) printf("%d%s", gen_tokens[i], (i + 1 < produced) ? "," : "");
    printf("]\n");
    printf("token_sha256=%s\n", tok_sha);

    /* Free resources cleanly */
    free(gen_tokens);
    free(hidden);
    leo_free_aligned(metrics.sync_stats.bounce_buf);
    leo_free_aligned(row_scratch);
    leo_free_aligned(expert_scratch);
    leo_opencl_close(&ocl);
    streamer_close(&streamer);
    leo_free_aligned(rt.ram_final_norm);
    leo_free_aligned(rt.ram_lm_coarse_q4);
    leo_free_aligned(rt.ram_lm_coarse_scale);
    leo_free_aligned(rt.ram_lm_res_norm);
    leo_free_aligned(rt.ram_draft_u);
    leo_free_aligned(rt.ram_draft_v);
    leo_free_aligned(rt.ram_lm_head_f16);
    for (int l = 0; l < cfg.num_hidden_layers; ++l) {
        LeoLayerBinding *lb = &rt.layers[l];
        leo_free_aligned(lb->ram_norm_w);
        leo_free_aligned(lb->ram_w_tern_scale);
        leo_free_aligned(lb->ram_w_gate);
        leo_free_aligned(lb->ram_w_tern);
        for (int e = 0; e < cfg.num_local_experts; ++e) {
            leo_free_aligned(lb->ram_exp_up[e]);
            leo_free_aligned(lb->ram_exp_up_s[e]);
            leo_free_aligned(lb->ram_exp_down[e]);
            leo_free_aligned(lb->ram_exp_down_s[e]);
        }
    }
    free(rt.layers);
    catalogue_close(&cat);
    return (verify_lm && metrics.lm_verify_executed && !metrics.lm_verify_exact_match) ? 20 : 0;
}
