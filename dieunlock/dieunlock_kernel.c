#include <immintrin.h>
#include <stdint.h>
#include <stddef.h>

#ifdef _WIN32
#define DU_EXPORT __declspec(dllexport)
#else
#define DU_EXPORT __attribute__((visibility("default")))
#endif

/* AVX-VNNI vpdpbusd INT8 GEMV: uint8_t x * int8_t w -> int32_t y (zero int16 saturation) */
DU_EXPORT void dieunlock_vnni_gemv_i8(
    const uint8_t *x_u8,
    const int8_t *w_i8,
    int32_t *y_i32,
    int32_t rows,
    int32_t cols
) {
    #pragma omp parallel for schedule(static) if(rows >= 64)
    for (int32_t r = 0; r < rows; ++r) {
        const int8_t *wrow = w_i8 + (size_t)r * (size_t)cols;
        __m256i accv = _mm256_setzero_si256();
        int32_t c = 0;
        for (; c + 31 < cols; c += 32) {
            __m256i xv = _mm256_loadu_si256((const __m256i *)(x_u8 + c));
            __m256i wv = _mm256_loadu_si256((const __m256i *)(wrow + c));
            accv = _mm256_dpbusd_epi32(accv, xv, wv);
        }
        int32_t buf[8];
        _mm256_storeu_si256((__m256i *)buf, accv);
        int32_t acc = 0;
        for (int i = 0; i < 8; ++i) acc += buf[i];
        for (; c < cols; ++c) acc += (int32_t)x_u8[c] * (int32_t)wrow[c];
        y_i32[r] = acc;
    }
}

/* SHA-NI hardware SHA-256 single-block compression */
DU_EXPORT void dieunlock_shani_compress_block(uint32_t state[8], const uint8_t block[64]) {
    __m128i STATE0, STATE1, MSG, TMP, MSGTMP0, MSGTMP1, MSGTMP2, MSGTMP3;
    const __m128i MASK = _mm_set_epi64x(0x0c0d0e0f08090a0bULL, 0x0405060700010203ULL);

    TMP = _mm_loadu_si128((const __m128i *)&state[0]);
    STATE1 = _mm_loadu_si128((const __m128i *)&state[4]);
    TMP = _mm_shuffle_epi32(TMP, 0xB1);
    STATE1 = _mm_shuffle_epi32(STATE1, 0x1B);
    STATE0 = _mm_alignr_epi8(TMP, STATE1, 8);
    STATE1 = _mm_blend_epi16(STATE1, TMP, 0xF0);

    MSGTMP0 = _mm_shuffle_epi8(_mm_loadu_si128((const __m128i *)(block + 0)), MASK);
    MSGTMP1 = _mm_shuffle_epi8(_mm_loadu_si128((const __m128i *)(block + 16)), MASK);
    MSGTMP2 = _mm_shuffle_epi8(_mm_loadu_si128((const __m128i *)(block + 32)), MASK);
    MSGTMP3 = _mm_shuffle_epi8(_mm_loadu_si128((const __m128i *)(block + 48)), MASK);

    MSG = _mm_add_epi32(MSGTMP0, _mm_set_epi32(0xab1c5ed5, 0x923f82a4, 0x59f111f1, 0x3956c25b));
    STATE1 = _mm_sha256rnds2_epu32(STATE1, STATE0, MSG);
    MSG = _mm_shuffle_epi32(MSG, 0x0E);
    STATE0 = _mm_sha256rnds2_epu32(STATE0, STATE1, MSG);

    MSGTMP0 = _mm_sha256msg1_epu32(MSGTMP0, MSGTMP1);
    MSGTMP1 = _mm_sha256msg1_epu32(MSGTMP1, MSGTMP2);
    MSGTMP2 = _mm_sha256msg1_epu32(MSGTMP2, MSGTMP3);
    MSGTMP3 = _mm_sha256msg2_epu32(MSGTMP3, MSGTMP2);

    TMP = _mm_shuffle_epi32(STATE0, 0x1B);
    STATE1 = _mm_shuffle_epi32(STATE1, 0xB1);
    STATE0 = _mm_blend_epi16(TMP, STATE1, 0xF0);
    STATE1 = _mm_alignr_epi8(STATE1, TMP, 8);
    _mm_storeu_si128((__m128i *)&state[0], STATE0);
    _mm_storeu_si128((__m128i *)&state[4], STATE1);
}
