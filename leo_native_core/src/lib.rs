#![no_std]
#![allow(clippy::missing_safety_doc, clippy::too_many_arguments, dead_code)]

use core::ffi::c_void;
use core::panic::PanicInfo;
use core::sync::atomic::{AtomicBool, AtomicU32, AtomicU8, Ordering};

#[cfg(target_arch = "x86_64")]
use core::arch::x86_64::*;

#[panic_handler]
fn panic(_info: &PanicInfo) -> ! {
    loop {
        core::hint::spin_loop();
    }
}

/* Minimal freestanding memory intrinsics so /NODEFAULTLIB links with zero CRT.
 * Volatile prevents LLVM from folding loops into recursive calls. */
#[unsafe(no_mangle)]
pub unsafe extern "C" fn memcpy(dst: *mut c_void, src: *const c_void, n: usize) -> *mut c_void {
    let d = dst as *mut u8;
    let s = src as *const u8;
    let mut i = 0;
    while i < n {
        let b = core::ptr::read_volatile(s.add(i));
        core::ptr::write_volatile(d.add(i), b);
        i += 1;
    }
    dst
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn memmove(dst: *mut c_void, src: *const c_void, n: usize) -> *mut c_void {
    let d = dst as *mut u8;
    let s = src as *const u8;
    if (d as usize) < (s as usize) {
        let mut i = 0;
        while i < n {
            let b = core::ptr::read_volatile(s.add(i));
            core::ptr::write_volatile(d.add(i), b);
            i += 1;
        }
    } else if (d as usize) > (s as usize) {
        let mut i = n;
        while i > 0 {
            i -= 1;
            let b = core::ptr::read_volatile(s.add(i));
            core::ptr::write_volatile(d.add(i), b);
        }
    }
    dst
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn memset(dst: *mut c_void, c: i32, n: usize) -> *mut c_void {
    let d = dst as *mut u8;
    let b = c as u8;
    let mut i = 0;
    while i < n {
        core::ptr::write_volatile(d.add(i), b);
        i += 1;
    }
    dst
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn memcmp(a: *const c_void, b: *const c_void, n: usize) -> i32 {
    let pa = a as *const u8;
    let pb = b as *const u8;
    let mut i = 0;
    while i < n {
        let va = core::ptr::read_volatile(pa.add(i));
        let vb = core::ptr::read_volatile(pb.add(i));
        if va != vb {
            return (va as i32) - (vb as i32);
        }
        i += 1;
    }
    0
}

/* Referenced only by dead .xdata tables inside libcore under panic=abort. */
#[unsafe(no_mangle)]
pub extern "C" fn __CxxFrameHandler3() -> i32 {
    0
}

#[unsafe(no_mangle)]
pub static _fltused: i32 = 0;

/* Constants matching leo_native_core.hpp */
const LEO_NATIVE_CORE_ABI_VERSION: i32 = 1;
const LEO_CORE_TILE_M: usize = 512;

const LEO_ISA_SSE42: u32 = 1 << 0;
const LEO_ISA_POPCNT: u32 = 1 << 1;
const LEO_ISA_AVX2: u32 = 1 << 2;
const LEO_ISA_FMA3: u32 = 1 << 3;
const LEO_ISA_F16C: u32 = 1 << 4;
const LEO_ISA_AVX_VNNI: u32 = 1 << 5;
const LEO_ISA_SHA_NI: u32 = 1 << 6;
const LEO_ISA_AES_NI: u32 = 1 << 7;

const LEO_DAG_OP_INPUT: i32 = 0;
const LEO_DAG_OP_SCALE_BIAS: i32 = 1;
const LEO_DAG_OP_ADD_REDUCE: i32 = 2;
const LEO_DAG_OP_AFFINE_BLEND: i32 = 3;
const LEO_DAG_OP_CLAMP_RELU: i32 = 4;
const LEO_DAG_OP_CONST_SHORT: i32 = 5;

const DELTA_MAGIC: u32 = 0x544C444C; /* 'LDLT' */

/* ── Freestanding accurate math helpers (zero libm dependency) ──────────── */
#[inline(always)]
fn fast_exp_neg_f32(x: f32) -> f32 {
    /* Range-reduced exp(x) for x <= 0 using e^x = 2^k * e^r, |r| <= ln(2)/2 */
    if x <= -87.0 {
        return 0.0;
    }
    if x >= 0.0 {
        return 1.0;
    }
    const INV_LN2: f32 = 1.4426950408889634;
    const LN2: f32 = 0.6931471805599453;
    let kf = (x * INV_LN2 - 0.5) as i32; /* floor approx for negative */
    let mut k = kf;
    let mut r = x - (k as f32) * LN2;
    if r > 0.34657359 {
        k += 1;
        r -= LN2;
    } else if r < -0.34657359 {
        k -= 1;
        r += LN2;
    }
    /* Degree-6 Taylor polynomial on [-ln2/2, ln2/2] -> max err < 1e-6 */
    let p = 1.0
        + r * (1.0
            + r * (0.5
                + r * (0.16666667
                    + r * (0.041666668 + r * (0.008333334 + r * 0.0013888889)))));
    let exp_bits = ((k + 127).max(0) as u32) << 23;
    p * f32::from_bits(exp_bits)
}

#[inline(always)]
fn log2_f64(x: f64) -> f64 {
    /* Exact IEEE-754 exponent extraction + atanh series on m in [sqrt(0.5), sqrt(2)] */
    let bits = x.to_bits();
    let exp = (((bits >> 52) & 0x7FF) as i32) - 1023;
    let mut m = f64::from_bits((bits & 0x000F_FFFF_FFFF_FFFF) | 0x3FF0_0000_0000_0000);
    let mut e = exp as f64;
    if m > 1.4142135623730951 {
        m *= 0.5;
        e += 1.0;
    }
    let y = (m - 1.0) / (m + 1.0);
    let y2 = y * y;
    let ln_m = 2.0
        * y
        * (1.0
            + y2 * (1.0 / 3.0
                + y2 * (1.0 / 5.0
                    + y2 * (1.0 / 7.0 + y2 * (1.0 / 9.0 + y2 * (1.0 / 11.0 + y2 * (1.0 / 13.0)))))));
    e + ln_m * core::f64::consts::LOG2_E
}

#[inline(always)]
fn fnv1a_64_bytes(data: *const u8, nbytes: usize, seed: u64) -> u64 {
    let mut h = seed;
    let mut i = 0;
    while i < nbytes {
        let b = unsafe { *data.add(i) };
        h ^= b as u64;
        h = h.wrapping_mul(1099511628211);
        i += 1;
    }
    h
}

#[inline(always)]
fn splitmix64(state: &mut u64) -> u64 {
    *state = state.wrapping_add(0x9E37_79B9_7F4A_7C15);
    let mut z = *state;
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    z ^ (z >> 31)
}

/* ── Live CPUID & XGETBV Probing ────────────────────────────────────────── */
static ISA_CACHE_READY: AtomicBool = AtomicBool::new(false);
static ISA_CACHE_VAL: AtomicU32 = AtomicU32::new(0);

fn probe_isa_flags() -> u32 {
    if ISA_CACHE_READY.load(Ordering::Acquire) {
        return ISA_CACHE_VAL.load(Ordering::Relaxed);
    }
    #[allow(unused_mut)]
    let mut flags: u32 = 0;
    #[cfg(target_arch = "x86_64")]
    unsafe {
        let l1 = __cpuid(1);
        if (l1.ecx & (1 << 20)) != 0 {
            flags |= LEO_ISA_SSE42;
        }
        if (l1.ecx & (1 << 23)) != 0 {
            flags |= LEO_ISA_POPCNT;
        }
        if (l1.ecx & (1 << 25)) != 0 {
            flags |= LEO_ISA_AES_NI;
        }
        let osxsave = (l1.ecx & (1 << 27)) != 0;
        let os_avx = osxsave && ((_xgetbv(0) & 0x6) == 0x6);
        if os_avx {
            if (l1.ecx & (1 << 12)) != 0 {
                flags |= LEO_ISA_FMA3;
            }
            if (l1.ecx & (1 << 29)) != 0 {
                flags |= LEO_ISA_F16C;
            }
            let l7 = __cpuid_count(7, 0);
            if (l7.ebx & (1 << 5)) != 0 {
                flags |= LEO_ISA_AVX2;
            }
            if (l7.ebx & (1 << 29)) != 0 {
                flags |= LEO_ISA_SHA_NI;
            }
            let l7_1 = __cpuid_count(7, 1);
            if (l7_1.eax & (1 << 4)) != 0 && (flags & LEO_ISA_AVX2) != 0 {
                flags |= LEO_ISA_AVX_VNNI;
            }
        }
    }
    ISA_CACHE_VAL.store(flags, Ordering::Relaxed);
    ISA_CACHE_READY.store(true, Ordering::Release);
    flags
}

#[unsafe(no_mangle)]
pub extern "C" fn leo_core_abi_version() -> i32 {
    LEO_NATIVE_CORE_ABI_VERSION
}

#[unsafe(no_mangle)]
pub extern "C" fn leo_core_get_isa_flags() -> u32 {
    probe_isa_flags()
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_get_cpu_brand(buf: *mut u8, buf_len: i32) -> i32 {
    if buf.is_null() || buf_len < 49 {
        return -1;
    }
    let cap = buf_len as usize;
    let mut i = 0;
    while i < cap {
        *buf.add(i) = 0;
        i += 1;
    }
    #[cfg(target_arch = "x86_64")]
    {
        let max_ext = __cpuid(0x8000_0000).eax;
        if max_ext < 0x8000_0004 {
            let s = b"x86-64 CPU";
            let mut k = 0;
            while k < s.len() {
                *buf.add(k) = s[k];
                k += 1;
            }
            return s.len() as i32;
        }
        let mut raw = [0u8; 48];
        let r0 = __cpuid(0x8000_0002);
        let r1 = __cpuid(0x8000_0003);
        let r2 = __cpuid(0x8000_0004);
        let words: [u32; 12] = [
            r0.eax, r0.ebx, r0.ecx, r0.edx,
            r1.eax, r1.ebx, r1.ecx, r1.edx,
            r2.eax, r2.ebx, r2.ecx, r2.edx,
        ];
        let mut w = 0;
        while w < 12 {
            let b = words[w].to_le_bytes();
            raw[w * 4] = b[0];
            raw[w * 4 + 1] = b[1];
            raw[w * 4 + 2] = b[2];
            raw[w * 4 + 3] = b[3];
            w += 1;
        }
        let mut start = 0;
        while start < 48 && raw[start] == b' ' {
            start += 1;
        }
        let mut end = 48;
        while end > start && (raw[end - 1] == 0 || raw[end - 1] == b' ') {
            end -= 1;
        }
        let len = (end - start).min(cap - 1);
        let mut k = 0;
        while k < len {
            *buf.add(k) = raw[start + k];
            k += 1;
        }
        *buf.add(len) = 0;
        len as i32
    }
    #[cfg(not(target_arch = "x86_64"))]
    {
        -1
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn leo_core_get_logical_threads() -> i32 {
    /* Thread pool parallelism is driven cleanly from Python ThreadPoolExecutor (GIL-free ctypes). */
    1
}

/* ── Pillar 1A: Tile-Major 2-bit/1.58-bit Ternary LUT (VPSHUFB) ─────────── */
#[derive(Copy, Clone)]
struct ActiveChunk {
    group_idx: i32,
    lo_active: u8,
    hi_active: u8,
    lut_lo: [i8; 16],
    lut_hi: [i8; 16],
}

impl ActiveChunk {
    const ZERO: Self = Self {
        group_idx: 0,
        lo_active: 0,
        hi_active: 0,
        lut_lo: [0; 16],
        lut_hi: [0; 16],
    };
}

#[inline(always)]
fn take_safe_63(rem: &mut i32) -> i16 {
    let v = *rem;
    let c = if v > 63 {
        63
    } else if v < -63 {
        -63
    } else {
        v as i16
    };
    *rem = v - (c as i32);
    c
}

#[inline(always)]
fn fill_pair_lut(a0: i16, a1: i16, lut: &mut [i8; 16]) {
    *lut = [0i8; 16];
    let mut idx = 0usize;
    let mut t1: i16 = -1;
    while t1 <= 1 {
        let mut t0: i16 = -1;
        while t0 <= 1 {
            /* |a0|<=63, |a1|<=63 => |t0*a0 + t1*a1| <= 126 (strictly fits i8) */
            lut[idx] = (t0 * a0 + t1 * a1) as i8;
            idx += 1;
            t0 += 1;
        }
        t1 += 1;
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_pack_ternary_tile_major(
    w_row_major: *const i8,
    packed_out: *mut u8,
    m: i32,
    k: i32,
) -> i32 {
    if w_row_major.is_null()
        || packed_out.is_null()
        || m <= 0
        || k <= 0
        || (m as usize % LEO_CORE_TILE_M) != 0
        || (k % 4) != 0
    {
        return -1;
    }
    let m_u = m as usize;
    let k_u = k as usize;
    let tiles = m_u / LEO_CORE_TILE_M;
    let groups = k_u / 4;

    let mut t = 0usize;
    while t < tiles {
        let tile_dst = packed_out.add(t * groups * LEO_CORE_TILE_M);
        let mut g = 0usize;
        while g < groups {
            let slab = tile_dst.add(g * LEO_CORE_TILE_M);
            let c0 = 4 * g;
            let mut tm = 0usize;
            while tm < LEO_CORE_TILE_M {
                let r = t * LEO_CORE_TILE_M + tm;
                let w = w_row_major.add(r * k_u + c0);
                let lo = ((*w.add(0) as i32 + 1) + 3 * (*w.add(1) as i32 + 1)) as u8;
                let hi = ((*w.add(2) as i32 + 1) + 3 * (*w.add(3) as i32 + 1)) as u8;
                *slab.add(tm) = lo | (hi << 4);
                tm += 1;
            }
            g += 1;
        }
        t += 1;
    }
    0
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
unsafe fn flush_acc16_to_out32_avx2(acc16: *mut i16, out_tile: *mut i32) {
    let zero = _mm256_setzero_si256();
    let mut tm = 0usize;
    while tm < LEO_CORE_TILE_M {
        let a = _mm256_load_si256(acc16.add(tm) as *const __m256i);
        let o0 = _mm256_loadu_si256(out_tile.add(tm) as *const __m256i);
        let o1 = _mm256_loadu_si256(out_tile.add(tm + 8) as *const __m256i);
        let lo = _mm256_cvtepi16_epi32(_mm256_castsi256_si128(a));
        let hi = _mm256_cvtepi16_epi32(_mm256_extracti128_si256::<1>(a));
        _mm256_storeu_si256(out_tile.add(tm) as *mut __m256i, _mm256_add_epi32(o0, lo));
        _mm256_storeu_si256(out_tile.add(tm + 8) as *mut __m256i, _mm256_add_epi32(o1, hi));
        _mm256_store_si256(acc16.add(tm) as *mut __m256i, zero);
        tm += 16;
    }
}

#[repr(C, align(64))]
struct AlignedAcc16([i16; LEO_CORE_TILE_M]);

#[cfg(target_arch = "x86_64")]
#[inline(never)]
#[target_feature(enable = "avx2")]
unsafe fn run_chunk_batch_on_tile_avx2(
    tile_w: *const u8,
    out_tile: *mut i32,
    chunks: &[ActiveChunk],
    n_chunks: usize,
    acc16: &mut AlignedAcc16,
) {
    let mask_0f = _mm256_set1_epi8(0x0F);
    let mut flush_ctr: i32 = 0;
    let mut c = 0usize;
    while c < n_chunks {
        let ck = &chunks[c];
        let w_slab = tile_w.add((ck.group_idx as usize) * LEO_CORE_TILE_M);

        if ck.lo_active != 0 && ck.hi_active != 0 {
            let lut_lo = _mm256_broadcastsi128_si256(_mm_loadu_si128(ck.lut_lo.as_ptr() as *const __m128i));
            let lut_hi = _mm256_broadcastsi128_si256(_mm_loadu_si128(ck.lut_hi.as_ptr() as *const __m128i));
            let mut tm = 0usize;
            while tm < LEO_CORE_TILE_M {
                let p = _mm256_loadu_si256(w_slab.add(tm) as *const __m256i);
                let s_lo = _mm256_shuffle_epi8(lut_lo, _mm256_and_si256(p, mask_0f));
                let s_hi = _mm256_shuffle_epi8(
                    lut_hi,
                    _mm256_and_si256(_mm256_srli_epi16::<4>(p), mask_0f),
                );
                let d0 = _mm256_add_epi16(
                    _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_lo)),
                    _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_hi)),
                );
                let d1 = _mm256_add_epi16(
                    _mm256_cvtepi8_epi16(_mm256_extracti128_si256::<1>(s_lo)),
                    _mm256_cvtepi8_epi16(_mm256_extracti128_si256::<1>(s_hi)),
                );
                let a0 = _mm256_load_si256(acc16.0.as_ptr().add(tm) as *const __m256i);
                let a1 = _mm256_load_si256(acc16.0.as_ptr().add(tm + 16) as *const __m256i);
                _mm256_store_si256(acc16.0.as_mut_ptr().add(tm) as *mut __m256i, _mm256_add_epi16(a0, d0));
                _mm256_store_si256(acc16.0.as_mut_ptr().add(tm + 16) as *mut __m256i, _mm256_add_epi16(a1, d1));
                tm += 32;
            }
            flush_ctr += 2;
        } else if ck.lo_active != 0 {
            let lut_lo = _mm256_broadcastsi128_si256(_mm_loadu_si128(ck.lut_lo.as_ptr() as *const __m128i));
            let mut tm = 0usize;
            while tm < LEO_CORE_TILE_M {
                let p = _mm256_loadu_si256(w_slab.add(tm) as *const __m256i);
                let s_lo = _mm256_shuffle_epi8(lut_lo, _mm256_and_si256(p, mask_0f));
                let a0 = _mm256_load_si256(acc16.0.as_ptr().add(tm) as *const __m256i);
                let a1 = _mm256_load_si256(acc16.0.as_ptr().add(tm + 16) as *const __m256i);
                _mm256_store_si256(
                    acc16.0.as_mut_ptr().add(tm) as *mut __m256i,
                    _mm256_add_epi16(a0, _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_lo))),
                );
                _mm256_store_si256(
                    acc16.0.as_mut_ptr().add(tm + 16) as *mut __m256i,
                    _mm256_add_epi16(a1, _mm256_cvtepi8_epi16(_mm256_extracti128_si256::<1>(s_lo))),
                );
                tm += 32;
            }
            flush_ctr += 1;
        } else if ck.hi_active != 0 {
            let lut_hi = _mm256_broadcastsi128_si256(_mm_loadu_si128(ck.lut_hi.as_ptr() as *const __m128i));
            let mut tm = 0usize;
            while tm < LEO_CORE_TILE_M {
                let p = _mm256_loadu_si256(w_slab.add(tm) as *const __m256i);
                let s_hi = _mm256_shuffle_epi8(
                    lut_hi,
                    _mm256_and_si256(_mm256_srli_epi16::<4>(p), mask_0f),
                );
                let a0 = _mm256_load_si256(acc16.0.as_ptr().add(tm) as *const __m256i);
                let a1 = _mm256_load_si256(acc16.0.as_ptr().add(tm + 16) as *const __m256i);
                _mm256_store_si256(
                    acc16.0.as_mut_ptr().add(tm) as *mut __m256i,
                    _mm256_add_epi16(a0, _mm256_cvtepi8_epi16(_mm256_castsi256_si128(s_hi))),
                );
                _mm256_store_si256(
                    acc16.0.as_mut_ptr().add(tm + 16) as *mut __m256i,
                    _mm256_add_epi16(a1, _mm256_cvtepi8_epi16(_mm256_extracti128_si256::<1>(s_hi))),
                );
                tm += 32;
            }
            flush_ctr += 1;
        }

        /* Guarantee zero int16 overflow: 254 * 126 = 32,004 <= 32,767 */
        if flush_ctr >= 252 {
            flush_acc16_to_out32_avx2(acc16.0.as_mut_ptr(), out_tile);
            flush_ctr = 0;
        }
        c += 1;
    }
    if flush_ctr > 0 {
        flush_acc16_to_out32_avx2(acc16.0.as_mut_ptr(), out_tile);
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_ternary_lut_gemv_i16_tiles(
    packed_w: *const u8,
    x: *const i16,
    out: *mut i32,
    m: i32,
    k: i32,
    tile_start: i32,
    tile_end: i32,
    accumulate: i32,
    active_groups_out: *mut i32,
    skipped_groups_out: *mut i32,
) -> i32 {
    if packed_w.is_null()
        || x.is_null()
        || out.is_null()
        || m <= 0
        || k <= 0
        || (m as usize % LEO_CORE_TILE_M) != 0
        || (k % 4) != 0
    {
        return -1;
    }
    let total_tiles = (m as usize) / LEO_CORE_TILE_M;
    if tile_start < 0 || tile_end < tile_start || (tile_end as usize) > total_tiles {
        return -2;
    }
    let t0 = tile_start as usize;
    let t1 = tile_end as usize;
    let groups = (k as usize) / 4;

    if accumulate == 0 {
        let mut t = t0;
        while t < t1 {
            let out_tile = out.add(t * LEO_CORE_TILE_M);
            let mut tm = 0usize;
            while tm < LEO_CORE_TILE_M {
                *out_tile.add(tm) = 0;
                tm += 1;
            }
            t += 1;
        }
    }

    /* Stream active chunks in L1-resident batches of 64 (~2.5 KB stack, zero heap, <4 KB frame). */
    const BATCH: usize = 64;
    let mut batch = [ActiveChunk::ZERO; BATCH];
    let mut batch_len = 0usize;
    let mut active_groups: i32 = 0;
    let mut skipped_groups: i32 = 0;
    let mut acc16 = AlignedAcc16([0i16; LEO_CORE_TILE_M]);

    let flush_batch = |b: &[ActiveChunk], blen: usize, acc: &mut AlignedAcc16| {
        if blen == 0 {
            return;
        }
        let mut t = t0;
        while t < t1 {
            let tile_w = packed_w.add(t * groups * LEO_CORE_TILE_M);
            let out_tile = out.add(t * LEO_CORE_TILE_M);
            run_chunk_batch_on_tile_avx2(tile_w, out_tile, b, blen, acc);
            t += 1;
        }
    };

    let mut g = 0usize;
    while g < groups {
        let mut r0 = *x.add(4 * g + 0) as i32;
        let mut r1 = *x.add(4 * g + 1) as i32;
        let mut r2 = *x.add(4 * g + 2) as i32;
        let mut r3 = *x.add(4 * g + 3) as i32;

        if (r0 | r1 | r2 | r3) == 0 {
            skipped_groups += 1;
            g += 1;
            continue;
        }
        active_groups += 1;

        while (r0 | r1 | r2 | r3) != 0 {
            let c0 = take_safe_63(&mut r0);
            let c1 = take_safe_63(&mut r1);
            let c2 = take_safe_63(&mut r2);
            let c3 = take_safe_63(&mut r3);

            let ck = &mut batch[batch_len];
            ck.group_idx = g as i32;
            ck.lo_active = ((c0 | c1) != 0) as u8;
            ck.hi_active = ((c2 | c3) != 0) as u8;
            if ck.lo_active != 0 {
                fill_pair_lut(c0, c1, &mut ck.lut_lo);
            }
            if ck.hi_active != 0 {
                fill_pair_lut(c2, c3, &mut ck.lut_hi);
            }
            batch_len += 1;
            if batch_len == BATCH {
                flush_batch(&batch, batch_len, &mut acc16);
                batch_len = 0;
            }
        }
        g += 1;
    }
    if batch_len > 0 {
        flush_batch(&batch, batch_len, &mut acc16);
    }

    if !active_groups_out.is_null() {
        *active_groups_out = active_groups;
    }
    if !skipped_groups_out.is_null() {
        *skipped_groups_out = skipped_groups;
    }
    active_groups
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_ternary_lut_gemv_i16(
    packed_w: *const u8,
    x: *const i16,
    out: *mut i32,
    m: i32,
    k: i32,
    accumulate: i32,
    active_groups_out: *mut i32,
    skipped_groups_out: *mut i32,
) -> i32 {
    if m <= 0 || (m as usize % LEO_CORE_TILE_M) != 0 {
        return -1;
    }
    let tiles = (m as usize) / LEO_CORE_TILE_M;
    leo_core_ternary_lut_gemv_i16_tiles(
        packed_w,
        x,
        out,
        m,
        k,
        0,
        tiles as i32,
        accumulate,
        active_groups_out,
        skipped_groups_out,
    )
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_ternary_lut_gemv_f32(
    packed_w: *const u8,
    row_scales: *const f32,
    x: *const f32,
    out: *mut f32,
    m: i32,
    k: i32,
    act_threshold: f32,
    active_groups_out: *mut i32,
    skipped_groups_out: *mut i32,
) -> i32 {
    if packed_w.is_null()
        || row_scales.is_null()
        || x.is_null()
        || out.is_null()
        || m <= 0
        || k <= 0
        || (m as usize % LEO_CORE_TILE_M) != 0
        || (k % 4) != 0
    {
        return -1;
    }
    let m_u = m as usize;
    let k_u = k as usize;
    let mut max_abs: f32 = 0.0;
    let mut i = 0usize;
    while i < k_u {
        let ax = (*x.add(i)).abs();
        if ax > max_abs {
            max_abs = ax;
        }
        i += 1;
    }
    if max_abs == 0.0 {
        let mut r = 0usize;
        while r < m_u {
            *out.add(r) = 0.0;
            r += 1;
        }
        if !active_groups_out.is_null() {
            *active_groups_out = 0;
        }
        if !skipped_groups_out.is_null() {
            *skipped_groups_out = k / 4;
        }
        return 0;
    }
    /* Process in stack-safe 512-element slices (2 KB stack total, works for arbitrary M and K). */
    let q_scale = 127.0 / max_abs;
    let deq_scale = max_abs / 127.0;
    let mut r_tile = 0usize;
    let total_tiles = m_u / LEO_CORE_TILE_M;
    let groups = k_u / 4;
    let mut out_tile_i32 = [0i32; LEO_CORE_TILE_M];
    let mut acc16 = AlignedAcc16([0i16; LEO_CORE_TILE_M]);
    let mut active_groups: i32 = 0;
    let mut skipped_groups: i32 = 0;
    let mut counted = false;

    while r_tile < total_tiles {
        let mut ti = 0usize;
        while ti < LEO_CORE_TILE_M {
            out_tile_i32[ti] = 0;
            ti += 1;
        }
        let tile_w = packed_w.add(r_tile * groups * LEO_CORE_TILE_M);
        let mut batch = [ActiveChunk::ZERO; 8];
        let mut batch_len = 0usize;

        let mut g = 0usize;
        while g < groups {
            let mut rem = [0i32; 4];
            let mut l = 0usize;
            while l < 4 {
                let v = *x.add(4 * g + l);
                if act_threshold > 0.0 && v.abs() < act_threshold {
                    rem[l] = 0;
                } else {
                    let s = v * q_scale;
                    rem[l] = (if s >= 0.0 { s + 0.5 } else { s - 0.5 }) as i32;
                }
                l += 1;
            }
            if (rem[0] | rem[1] | rem[2] | rem[3]) == 0 {
                if !counted { skipped_groups += 1; }
                g += 1;
                continue;
            }
            if !counted { active_groups += 1; }
            while (rem[0] | rem[1] | rem[2] | rem[3]) != 0 {
                let c0 = take_safe_63(&mut rem[0]);
                let c1 = take_safe_63(&mut rem[1]);
                let c2 = take_safe_63(&mut rem[2]);
                let c3 = take_safe_63(&mut rem[3]);
                let ck = &mut batch[batch_len];
                ck.group_idx = g as i32;
                ck.lo_active = ((c0 | c1) != 0) as u8;
                ck.hi_active = ((c2 | c3) != 0) as u8;
                if ck.lo_active != 0 { fill_pair_lut(c0, c1, &mut ck.lut_lo); }
                if ck.hi_active != 0 { fill_pair_lut(c2, c3, &mut ck.lut_hi); }
                batch_len += 1;
                if batch_len == 8 {
                    run_chunk_batch_on_tile_avx2(tile_w, out_tile_i32.as_mut_ptr(), &batch, batch_len, &mut acc16);
                    batch_len = 0;
                }
            }
            g += 1;
        }
        if batch_len > 0 {
            run_chunk_batch_on_tile_avx2(tile_w, out_tile_i32.as_mut_ptr(), &batch, batch_len, &mut acc16);
        }
        counted = true;
        let base_r = r_tile * LEO_CORE_TILE_M;
        let mut tm = 0usize;
        while tm < LEO_CORE_TILE_M {
            *out.add(base_r + tm) = (out_tile_i32[tm] as f32) * deq_scale * (*row_scales.add(base_r + tm));
            tm += 1;
        }
        r_tile += 1;
    }
    if !active_groups_out.is_null() { *active_groups_out = active_groups; }
    if !skipped_groups_out.is_null() { *skipped_groups_out = skipped_groups; }
    active_groups
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma")]
unsafe fn tmac_gemv_2bit_f32_avx2(
    packed_2bit: *const u8,
    row_scales: *const f32,
    x: *const f32,
    out: *mut f32,
    m: usize,
    k: usize,
) {
    let bytes_per_row = (k + 3) / 4;
    let mask2 = _mm256_set1_epi8(0x03);
    /* Code 0->-1, 1->0, 2->+1, 3->0 */
    let w_lut = _mm256_setr_epi8(
        -1, 0, 1, 0, -1, 0, 1, 0, -1, 0, 1, 0, -1, 0, 1, 0,
        -1, 0, 1, 0, -1, 0, 1, 0, -1, 0, 1, 0, -1, 0, 1, 0,
    );
    let mut r = 0usize;
    while r < m {
        let wrow = packed_2bit.add(r * bytes_per_row);
        let mut accv = _mm256_setzero_ps();
        let mut c = 0usize;
        while c + 31 < k {
            let mut idx_buf = [0u8; 32];
            let p = c >> 2;
            let mut i = 0usize;
            while i < 8 {
                let b = *wrow.add(p + i);
                idx_buf[i * 4 + 0] = b & 0x03;
                idx_buf[i * 4 + 1] = (b >> 2) & 0x03;
                idx_buf[i * 4 + 2] = (b >> 4) & 0x03;
                idx_buf[i * 4 + 3] = (b >> 6) & 0x03;
                i += 1;
            }
            let idx = _mm256_and_si256(_mm256_loadu_si256(idx_buf.as_ptr() as *const __m256i), mask2);
            let w8 = _mm256_shuffle_epi8(w_lut, idx);
            let lo16 = _mm256_castsi256_si128(w8);
            let hi16 = _mm256_extracti128_si256::<1>(w8);

            let w0 = _mm256_cvtepi32_ps(_mm256_cvtepi8_epi32(lo16));
            let w1 = _mm256_cvtepi32_ps(_mm256_cvtepi8_epi32(_mm_srli_si128::<8>(lo16)));
            let w2 = _mm256_cvtepi32_ps(_mm256_cvtepi8_epi32(hi16));
            let w3 = _mm256_cvtepi32_ps(_mm256_cvtepi8_epi32(_mm_srli_si128::<8>(hi16)));

            accv = _mm256_fmadd_ps(w0, _mm256_loadu_ps(x.add(c + 0)), accv);
            accv = _mm256_fmadd_ps(w1, _mm256_loadu_ps(x.add(c + 8)), accv);
            accv = _mm256_fmadd_ps(w2, _mm256_loadu_ps(x.add(c + 16)), accv);
            accv = _mm256_fmadd_ps(w3, _mm256_loadu_ps(x.add(c + 24)), accv);
            c += 32;
        }
        let mut buf = [0.0f32; 8];
        _mm256_storeu_ps(buf.as_mut_ptr(), accv);
        let mut acc = (buf[0] + buf[1]) + (buf[2] + buf[3]) + (buf[4] + buf[5]) + (buf[6] + buf[7]);
        while c < k {
            let code = (*wrow.add(c >> 2) >> ((c & 3) * 2)) & 0x03;
            let xv = *x.add(c);
            if code == 2 {
                acc += xv;
            } else if code == 0 {
                acc -= xv;
            }
            c += 1;
        }
        *out.add(r) = acc * (*row_scales.add(r));
        r += 1;
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_tmac_gemv_2bit_f32(
    packed_2bit: *const u8,
    row_scales: *const f32,
    x: *const f32,
    out: *mut f32,
    m: i32,
    k: i32,
) {
    if packed_2bit.is_null() || row_scales.is_null() || x.is_null() || out.is_null() || m <= 0 || k <= 0 {
        return;
    }
    tmac_gemv_2bit_f32_avx2(packed_2bit, row_scales, x, out, m as usize, k as usize);
}

/* ── Pillar 1B: Lossless 1.60 bpw (I1) 5-weight/byte VecLUT (1->16) ─────── */
#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_pack_veclut_160bpw(
    w_row_major: *const i8,
    codes_out: *mut u8,
    m: i32,
    k: i32,
) -> i32 {
    if w_row_major.is_null() || codes_out.is_null() || m <= 0 || k <= 0 || (k % 5) != 0 {
        return -1;
    }
    let m_u = m as usize;
    let k_u = k as usize;
    let n_groups = k_u / 5;
    let mut r = 0usize;
    while r < m_u {
        let w = w_row_major.add(r * k_u);
        let dst = codes_out.add(r * n_groups);
        let mut g = 0usize;
        while g < n_groups {
            let wg = w.add(g * 5);
            let code = (*wg.add(0) as i32 + 1)
                + 3 * (*wg.add(1) as i32 + 1)
                + 9 * (*wg.add(2) as i32 + 1)
                + 27 * (*wg.add(3) as i32 + 1)
                + 81 * (*wg.add(4) as i32 + 1);
            *dst.add(g) = code as u8;
            g += 1;
        }
        r += 1;
    }
    0
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_veclut_build_lut16(
    x_k16: *const i16,
    lut_out: *mut i16,
    k: i32,
) -> i32 {
    if x_k16.is_null() || lut_out.is_null() || k <= 0 || (k % 5) != 0 {
        return -1;
    }
    let n_groups = (k as usize) / 5;
    let mut g = 0usize;
    while g < n_groups {
        let xg = x_k16.add(g * 5 * 16);
        let gl = lut_out.add(g * 243 * 16);
        let mut code = 0usize;
        while code < 243 {
            let mut rem = code as i32;
            let w0 = (rem % 3) - 1; rem /= 3;
            let w1 = (rem % 3) - 1; rem /= 3;
            let w2 = (rem % 3) - 1; rem /= 3;
            let w3 = (rem % 3) - 1; rem /= 3;
            let w4 = (rem % 3) - 1;
            let dst = gl.add(code * 16);
            let mut n = 0usize;
            while n < 16 {
                let s = w0 * (*xg.add(0 * 16 + n) as i32)
                    + w1 * (*xg.add(1 * 16 + n) as i32)
                    + w2 * (*xg.add(2 * 16 + n) as i32)
                    + w3 * (*xg.add(3 * 16 + n) as i32)
                    + w4 * (*xg.add(4 * 16 + n) as i32);
                *dst.add(n) = s as i16;
                n += 1;
            }
            code += 1;
        }
        g += 1;
    }
    0
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
unsafe fn veclut_1to16_avx2(
    codes: *const u8,
    lut_tile: *const i16,
    out_i32: *mut i32,
    m: usize,
    n_groups: usize,
) {
    let mut r = 0usize;
    while r < m {
        let crow = codes.add(r * n_groups);
        let mut acc_lo = _mm256_setzero_si256();
        let mut acc_hi = _mm256_setzero_si256();
        let mut g = 0usize;
        while g < n_groups {
            let code = *crow.add(g) as usize;
            let entry = lut_tile.add((g * 243 + code) * 16);
            let v16 = _mm256_loadu_si256(entry as *const __m256i);
            acc_lo = _mm256_add_epi32(acc_lo, _mm256_cvtepi16_epi32(_mm256_castsi256_si128(v16)));
            acc_hi = _mm256_add_epi32(acc_hi, _mm256_cvtepi16_epi32(_mm256_extracti128_si256::<1>(v16)));
            g += 1;
        }
        let dst = out_i32.add(r * 16);
        _mm256_storeu_si256(dst as *mut __m256i, acc_lo);
        _mm256_storeu_si256(dst.add(8) as *mut __m256i, acc_hi);
        r += 1;
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_veclut_1to16_gemm_i32(
    codes: *const u8,
    lut_tile: *const i16,
    out_i32: *mut i32,
    m: i32,
    n_groups: i32,
) -> i32 {
    if codes.is_null() || lut_tile.is_null() || out_i32.is_null() || m <= 0 || n_groups <= 0 {
        return -1;
    }
    veclut_1to16_avx2(codes, lut_tile, out_i32, m as usize, n_groups as usize);
    0
}

/* ── Pillar 1C: INT8 GEMV (runtime AVX-VNNI vpdpbusd / exact AVX2) ──────── */
#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,avxvnni")]
unsafe fn int8_gemv_vnni(x_u8: *const u8, w_s8: *const i8, y_i32: *mut i32, m: usize, k: usize) {
    let mut r = 0usize;
    while r < m {
        let wrow = w_s8.add(r * k);
        let mut accv = _mm256_setzero_si256();
        let mut c = 0usize;
        while c + 31 < k {
            let xv = _mm256_loadu_si256(x_u8.add(c) as *const __m256i);
            let wv = _mm256_loadu_si256(wrow.add(c) as *const __m256i);
            /* True VEX-encoded AVX-VNNI (not EVEX AVX-512-VNNI). */
            core::arch::asm!(
                "{{vex}} vpdpbusd {acc}, {x}, {w}",
                acc = inout(ymm_reg) accv,
                x = in(ymm_reg) xv,
                w = in(ymm_reg) wv,
                options(nostack, nomem, pure)
            );
            c += 32;
        }
        let mut buf = [0i32; 8];
        _mm256_storeu_si256(buf.as_mut_ptr() as *mut __m256i, accv);
        let mut acc = buf[0] + buf[1] + buf[2] + buf[3] + buf[4] + buf[5] + buf[6] + buf[7];
        while c < k {
            acc += (*x_u8.add(c) as i32) * (*wrow.add(c) as i32);
            c += 1;
        }
        *y_i32.add(r) = acc;
        r += 1;
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
unsafe fn int8_gemv_avx2_exact(x_u8: *const u8, w_s8: *const i8, y_i32: *mut i32, m: usize, k: usize) {
    let mut r = 0usize;
    while r < m {
        let wrow = w_s8.add(r * k);
        let mut accv = _mm256_setzero_si256();
        let mut c = 0usize;
        while c + 15 < k {
            let xu = _mm_loadu_si128(x_u8.add(c) as *const __m128i);
            let ws = _mm_loadu_si128(wrow.add(c) as *const __m128i);
            let x0 = _mm256_cvtepu8_epi32(xu);
            let w0 = _mm256_cvtepi8_epi32(ws);
            let x1 = _mm256_cvtepu8_epi32(_mm_srli_si128::<8>(xu));
            let w1 = _mm256_cvtepi8_epi32(_mm_srli_si128::<8>(ws));
            accv = _mm256_add_epi32(accv, _mm256_mullo_epi32(x0, w0));
            accv = _mm256_add_epi32(accv, _mm256_mullo_epi32(x1, w1));
            c += 16;
        }
        let mut buf = [0i32; 8];
        _mm256_storeu_si256(buf.as_mut_ptr() as *mut __m256i, accv);
        let mut acc = buf[0] + buf[1] + buf[2] + buf[3] + buf[4] + buf[5] + buf[6] + buf[7];
        while c < k {
            acc += (*x_u8.add(c) as i32) * (*wrow.add(c) as i32);
            c += 1;
        }
        *y_i32.add(r) = acc;
        r += 1;
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_int8_gemv(
    x_u8: *const u8,
    w_s8: *const i8,
    y_i32: *mut i32,
    m: i32,
    k: i32,
    used_vnni_out: *mut i32,
) -> i32 {
    if x_u8.is_null() || w_s8.is_null() || y_i32.is_null() || m <= 0 || k <= 0 {
        return -1;
    }
    if (probe_isa_flags() & LEO_ISA_AVX_VNNI) != 0 {
        int8_gemv_vnni(x_u8, w_s8, y_i32, m as usize, k as usize);
        if !used_vnni_out.is_null() {
            *used_vnni_out = 1;
        }
    } else {
        int8_gemv_avx2_exact(x_u8, w_s8, y_i32, m as usize, k as usize);
        if !used_vnni_out.is_null() {
            *used_vnni_out = 0;
        }
    }
    0
}

/* ── Pillar 1D: Binary Hypervector VSA Primitives (AVX2 XOR/POPCNT) ─────── */
#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_vsa_bind_xor(
    a: *const u64,
    b: *const u64,
    out: *mut u64,
    num_qwords: i64,
) {
    if a.is_null() || b.is_null() || out.is_null() || num_qwords <= 0 {
        return;
    }
    let n = num_qwords as usize;
    let mut i = 0usize;
    while i + 4 <= n {
        let va = _mm256_loadu_si256(a.add(i) as *const __m256i);
        let vb = _mm256_loadu_si256(b.add(i) as *const __m256i);
        _mm256_storeu_si256(out.add(i) as *mut __m256i, _mm256_xor_si256(va, vb));
        i += 4;
    }
    while i < n {
        *out.add(i) = *a.add(i) ^ *b.add(i);
        i += 1;
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_vsa_permute_rotl(
    inp: *const u64,
    out: *mut u64,
    num_qwords: i64,
    bit_shift: i64,
) {
    if inp.is_null() || out.is_null() || num_qwords <= 0 {
        return;
    }
    let n = num_qwords;
    let total_bits = n * 64;
    let mut s = bit_shift % total_bits;
    if s < 0 {
        s += total_bits;
    }
    if s == 0 {
        let mut i = 0usize;
        while i < n as usize {
            *out.add(i) = *inp.add(i);
            i += 1;
        }
        return;
    }
    let word_shift = s / 64;
    let inner = (s % 64) as u32;
    if inner == 0 {
        let mut i = 0i64;
        while i < n {
            let dst_i = ((i + word_shift) % n) as usize;
            *out.add(dst_i) = *inp.add(i as usize);
            i += 1;
        }
    } else {
        let inv = 64 - inner;
        let mut i = 0i64;
        while i < n {
            let mut lo_i = (i - word_shift) % n;
            if lo_i < 0 {
                lo_i += n;
            }
            let mut hi_i = (lo_i - 1) % n;
            if hi_i < 0 {
                hi_i += n;
            }
            *out.add(i as usize) = (*inp.add(lo_i as usize) << inner) | (*inp.add(hi_i as usize) >> inv);
            i += 1;
        }
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_vsa_hamming(
    a: *const u64,
    b: *const u64,
    num_qwords: i64,
) -> u64 {
    if a.is_null() || b.is_null() || num_qwords <= 0 {
        return 0;
    }
    let n = num_qwords as usize;
    let mut dist: u64 = 0;
    let mut i = 0usize;
    while i + 4 <= n {
        let va = _mm256_loadu_si256(a.add(i) as *const __m256i);
        let vb = _mm256_loadu_si256(b.add(i) as *const __m256i);
        let vx = _mm256_xor_si256(va, vb);
        let mut q = [0u64; 4];
        _mm256_storeu_si256(q.as_mut_ptr() as *mut __m256i, vx);
        dist += q[0].count_ones() as u64;
        dist += q[1].count_ones() as u64;
        dist += q[2].count_ones() as u64;
        dist += q[3].count_ones() as u64;
        i += 4;
    }
    while i < n {
        dist += (*a.add(i) ^ *b.add(i)).count_ones() as u64;
        i += 1;
    }
    dist
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_vsa_bundle_majority(
    vectors: *const u64,
    n_vecs: i32,
    num_qwords: i64,
    out: *mut u64,
    tie_seed: u64,
) -> i32 {
    if vectors.is_null() || out.is_null() || n_vecs <= 0 || num_qwords <= 0 {
        return -1;
    }
    let nv = n_vecs as usize;
    let nq = num_qwords as usize;
    let even_n = (n_vecs & 1) == 0;
    let half = n_vecs / 2;

    let mut q = 0usize;
    while q < nq {
        let mut counts = [0i32; 64];
        let mut v = 0usize;
        while v < nv {
            let mut word = *vectors.add(v * nq + q);
            while word != 0 {
                let bit = word.trailing_zeros() as usize;
                counts[bit] += 1;
                word &= word - 1;
            }
            v += 1;
        }
        let mut rng_state = tie_seed ^ ((q as u64).wrapping_mul(0x9E37_79B9_7F4A_7C15));
        let tie_mask = if even_n { splitmix64(&mut rng_state) } else { 0 };
        let mut res: u64 = 0;
        let mut bit = 0usize;
        while bit < 64 {
            if counts[bit] > half || (even_n && counts[bit] == half && ((tie_mask >> bit) & 1) != 0) {
                res |= 1u64 << bit;
            }
            bit += 1;
        }
        *out.add(q) = res;
        q += 1;
    }
    0
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_vsa_query_top1(
    query: *const u64,
    bank: *const u64,
    n_items: i32,
    num_qwords: i64,
    best_idx_out: *mut i32,
    best_dist_out: *mut u64,
) -> i32 {
    if query.is_null() || bank.is_null() || n_items <= 0 || num_qwords <= 0 {
        return -1;
    }
    let nq = num_qwords as usize;
    let mut best_idx = 0i32;
    let mut best_dist = u64::MAX;
    let mut i = 0i32;
    while i < n_items {
        let d = leo_core_vsa_hamming(query, bank.add((i as usize) * nq), num_qwords);
        if d < best_dist {
            best_dist = d;
            best_idx = i;
        }
        i += 1;
    }
    if !best_idx_out.is_null() {
        *best_idx_out = best_idx;
    }
    if !best_dist_out.is_null() {
        *best_dist_out = best_dist;
    }
    best_idx
}

/* ── Pillar 1E: Utility Native Kernels ──────────────────────────────────── */
#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_shannon_entropy_bytes(data: *const u8, nbytes: i64) -> f32 {
    if data.is_null() || nbytes <= 0 {
        return 0.0;
    }
    let n = nbytes as usize;
    let mut counts = [0u32; 256];
    let mut i = 0usize;
    while i < n {
        counts[*data.add(i) as usize] += 1;
        i += 1;
    }
    let inv_n = 1.0f64 / (n as f64);
    let mut entropy = 0.0f64;
    let mut b = 0usize;
    while b < 256 {
        if counts[b] > 0 {
            let p = (counts[b] as f64) * inv_n;
            entropy -= p * log2_f64(p);
        }
        b += 1;
    }
    let norm = (entropy / 8.0).clamp(0.0, 1.0);
    norm as f32
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_shannon_entropy_f32(data: *const f32, count: i64) -> f32 {
    if data.is_null() || count <= 0 {
        return 0.0;
    }
    let sample_bytes = (count * 4).min(512);
    leo_core_shannon_entropy_bytes(data as *const u8, sample_bytes)
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_bilateral_3x3_f32(
    in_img: *const f32,
    out_img: *mut f32,
    height: i32,
    width: i32,
    inv_two_sigma2: f32,
) {
    if in_img.is_null() || out_img.is_null() || height <= 0 || width <= 0 {
        return;
    }
    let h = height;
    let w = width;
    let wu = w as usize;
    let mut y = 0i32;
    while y < h {
        let mut x = 0i32;
        while x < w {
            let center = *in_img.add((y as usize) * wu + (x as usize));
            let mut sum = 0.0f32;
            let mut wsum = 0.0f32;
            let mut dy = -1i32;
            while dy <= 1 {
                let yy = (y + dy).clamp(0, h - 1) as usize;
                let row = in_img.add(yy * wu);
                let mut dx = -1i32;
                while dx <= 1 {
                    let xx = (x + dx).clamp(0, w - 1) as usize;
                    let val = *row.add(xx);
                    let diff = val - center;
                    let wt = fast_exp_neg_f32(-(diff * diff) * inv_two_sigma2);
                    sum += val * wt;
                    wsum += wt;
                    dx += 1;
                }
                dy += 1;
            }
            *out_img.add((y as usize) * wu + (x as usize)) = if wsum > 0.0 { sum / wsum } else { center };
            x += 1;
        }
        y += 1;
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_mezo_perturb_f32(
    weights: *mut f32,
    n: i64,
    seed: u64,
    scale: f32,
) {
    if weights.is_null() || n <= 0 {
        return;
    }
    let nu = n as usize;
    let mut i = 0usize;
    while i < nu {
        let mut st = seed ^ ((i as u64).wrapping_mul(0x9E37_79B9_7F4A_7C15));
        let r = splitmix64(&mut st);
        *weights.add(i) += if (r & 1) != 0 { scale } else { -scale };
        i += 1;
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_fwht_f32(data: *mut f32, n: i64) -> i32 {
    if data.is_null() || n <= 0 || (n & (n - 1)) != 0 {
        return -1;
    }
    let nu = n as usize;
    let mut len = 1usize;
    while len < nu {
        let step = len << 1;
        let mut i = 0usize;
        while i < nu {
            let mut j = 0usize;
            while j + 8 <= len {
                let u = _mm256_loadu_ps(data.add(i + j));
                let v = _mm256_loadu_ps(data.add(i + len + j));
                _mm256_storeu_ps(data.add(i + j), _mm256_add_ps(u, v));
                _mm256_storeu_ps(data.add(i + len + j), _mm256_sub_ps(u, v));
                j += 8;
            }
            while j < len {
                let u = *data.add(i + j);
                let v = *data.add(i + len + j);
                *data.add(i + j) = u + v;
                *data.add(i + len + j) = u - v;
                j += 1;
            }
            i += step;
        }
        len = step;
    }
    0
}

/* ── Pillar 4A: Stateless Incremental Dirty-DAG (Caller-Owned Flat Buffers) ─ */
#[inline(always)]
unsafe fn recompute_bounds_and_hash(
    state: *const f32,
    dim: usize,
    out_min: &mut f32,
    out_max: &mut f32,
    out_hash: &mut u64,
) {
    let mut mn = *state;
    let mut mx = mn;
    let mut i = 1usize;
    while i < dim {
        let v = *state.add(i);
        if v < mn {
            mn = v;
        }
        if v > mx {
            mx = v;
        }
        i += 1;
    }
    *out_min = mn;
    *out_max = mx;
    *out_hash = fnv1a_64_bytes(state as *const u8, dim * 4, 14695981039346656037);
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_dag_update_input_raw(
    node_id: i32,
    block_dim: i32,
    new_data: *const f32,
    state: *mut f32,
    content_hash: *mut u64,
    min_val: *mut f32,
    max_val: *mut f32,
    version: *mut u64,
    dirty: *mut u8,
    child_offsets: *const i32,
    child_ids: *const i32,
) -> i32 {
    if new_data.is_null() || state.is_null() || content_hash.is_null() || block_dim <= 0 || node_id < 0 {
        return -1;
    }
    let nid = node_id as usize;
    let dim = block_dim as usize;
    let dst = state.add(nid * dim);
    let new_hash = fnv1a_64_bytes(new_data as *const u8, dim * 4, 14695981039346656037);
    if new_hash == *content_hash.add(nid)
        && memcmp(dst as *const c_void, new_data as *const c_void, dim * 4) == 0
    {
        return 0; /* exact unchanged block: zero propagation */
    }
    let mut mn = *new_data;
    let mut mx = mn;
    let mut i = 0usize;
    while i < dim {
        let v = *new_data.add(i);
        *dst.add(i) = v;
        if v < mn { mn = v; }
        if v > mx { mx = v; }
        i += 1;
    }
    *min_val.add(nid) = mn;
    *max_val.add(nid) = mx;
    *content_hash.add(nid) = new_hash;
    *version.add(nid) = (*version.add(nid)).wrapping_add(1);
    AtomicU8::from_ptr(dirty.add(nid)).store(1, Ordering::Release);

    let c0 = *child_offsets.add(nid) as usize;
    let c1 = *child_offsets.add(nid + 1) as usize;
    let mut ci = c0;
    while ci < c1 {
        let child = *child_ids.add(ci) as usize;
        AtomicU8::from_ptr(dirty.add(child)).store(1, Ordering::Release);
        ci += 1;
    }
    1
}

unsafe fn eval_dag_node_raw(
    nid: usize,
    block_dim: usize,
    allow_symbolic_exit: bool,
    op_kind: *const i32,
    param_a: *const f32,
    param_b: *const f32,
    state: *mut f32,
    content_hash: *mut u64,
    last_eval_hash: *mut u64,
    min_val: *mut f32,
    max_val: *mut f32,
    version: *mut u64,
    parent_offsets: *const i32,
    parent_ids: *const i32,
) -> bool {
    let op = *op_kind.add(nid);
    let pa = *param_a.add(nid);
    let pb = *param_b.add(nid);
    let dst = state.add(nid * block_dim);

    if op == LEO_DAG_OP_INPUT {
        *last_eval_hash.add(nid) = *content_hash.add(nid);
        return false;
    }

    if allow_symbolic_exit && op == LEO_DAG_OP_CONST_SHORT {
        if *last_eval_hash.add(nid) == 0xC057_0001 && *min_val.add(nid) == pa && *max_val.add(nid) == pa {
            return true;
        }
        let mut i = 0usize;
        while i < block_dim {
            *dst.add(i) = pa;
            i += 1;
        }
        *min_val.add(nid) = pa;
        *max_val.add(nid) = pa;
        *content_hash.add(nid) = fnv1a_64_bytes(dst as *const u8, block_dim * 4, 14695981039346656037);
        *last_eval_hash.add(nid) = 0xC057_0001;
        *version.add(nid) = (*version.add(nid)).wrapping_add(1);
        return true;
    }

    let p0_idx = *parent_offsets.add(nid) as usize;
    let p1_idx = *parent_offsets.add(nid + 1) as usize;

    let mut psig = (op as u64) ^ 0x9E37_79B9_7F4A_7C15;
    psig = fnv1a_64_bytes(pa.to_le_bytes().as_ptr(), 4, psig);
    psig = fnv1a_64_bytes(pb.to_le_bytes().as_ptr(), 4, psig);
    let mut pi = p0_idx;
    while pi < p1_idx {
        let p = *parent_ids.add(pi) as usize;
        psig = fnv1a_64_bytes((*content_hash.add(p)).to_le_bytes().as_ptr(), 8, psig);
        pi += 1;
    }

    if allow_symbolic_exit && psig == *last_eval_hash.add(nid) && *version.add(nid) > 0 {
        return true;
    }

    /* Symbolic early-exit on CLAMP_RELU from certified [min, max] bounds */
    if allow_symbolic_exit && op == LEO_DAG_OP_CLAMP_RELU && p0_idx < p1_idx {
        let p = *parent_ids.add(p0_idx) as usize;
        let pmin = *min_val.add(p);
        let pmax = *max_val.add(p);
        if pmax <= pa {
            let mut i = 0usize;
            while i < block_dim {
                *dst.add(i) = pa;
                i += 1;
            }
            *min_val.add(nid) = pa;
            *max_val.add(nid) = pa;
            *content_hash.add(nid) = fnv1a_64_bytes(dst as *const u8, block_dim * 4, 14695981039346656037);
            *last_eval_hash.add(nid) = psig;
            *version.add(nid) = (*version.add(nid)).wrapping_add(1);
            return true;
        }
        if pmin >= pa && pmax <= pb {
            let src = state.add(p * block_dim);
            let mut i = 0usize;
            while i < block_dim {
                *dst.add(i) = *src.add(i);
                i += 1;
            }
            *min_val.add(nid) = pmin;
            *max_val.add(nid) = pmax;
            *content_hash.add(nid) = *content_hash.add(p);
            *last_eval_hash.add(nid) = psig;
            *version.add(nid) = (*version.add(nid)).wrapping_add(1);
            return true;
        }
    }

    /* Exact numerical fallback */
    if op == LEO_DAG_OP_CONST_SHORT {
        let mut i = 0usize;
        while i < block_dim { *dst.add(i) = pa; i += 1; }
    } else if op == LEO_DAG_OP_SCALE_BIAS && p0_idx < p1_idx {
        let src = state.add((*parent_ids.add(p0_idx) as usize) * block_dim);
        let mut i = 0usize;
        while i < block_dim {
            *dst.add(i) = (*src.add(i)) * pa + pb;
            i += 1;
        }
    } else if op == LEO_DAG_OP_ADD_REDUCE && p0_idx < p1_idx {
        let s0 = state.add((*parent_ids.add(p0_idx) as usize) * block_dim);
        let mut i = 0usize;
        while i < block_dim { *dst.add(i) = *s0.add(i); i += 1; }
        let mut pk = p0_idx + 1;
        while pk < p1_idx {
            let sk = state.add((*parent_ids.add(pk) as usize) * block_dim);
            let mut j = 0usize;
            while j < block_dim { *dst.add(j) += *sk.add(j); j += 1; }
            pk += 1;
        }
    } else if op == LEO_DAG_OP_AFFINE_BLEND && (p1_idx - p0_idx) >= 2 {
        let s0 = state.add((*parent_ids.add(p0_idx) as usize) * block_dim);
        let s1 = state.add((*parent_ids.add(p0_idx + 1) as usize) * block_dim);
        let mut i = 0usize;
        while i < block_dim {
            *dst.add(i) = pa * (*s0.add(i)) + pb * (*s1.add(i));
            i += 1;
        }
    } else if op == LEO_DAG_OP_CLAMP_RELU && p0_idx < p1_idx {
        let src = state.add((*parent_ids.add(p0_idx) as usize) * block_dim);
        let mut i = 0usize;
        while i < block_dim {
            let mut v = *src.add(i);
            if v < pa { v = pa; } else if v > pb { v = pb; }
            *dst.add(i) = v;
            i += 1;
        }
    }

    recompute_bounds_and_hash(
        dst,
        block_dim,
        &mut *min_val.add(nid),
        &mut *max_val.add(nid),
        &mut *content_hash.add(nid),
    );
    *last_eval_hash.add(nid) = psig;
    *version.add(nid) = (*version.add(nid)).wrapping_add(1);
    false
}

/* Binary min-heap helpers keyed on topo_pos */
#[inline(always)]
unsafe fn heap_push(heap: *mut i32, len: &mut usize, node: i32, topo_pos: *const i32) {
    let mut i = *len;
    *heap.add(i) = node;
    *len += 1;
    let key = *topo_pos.add(node as usize);
    while i > 0 {
        let parent = (i - 1) >> 1;
        let pn = *heap.add(parent);
        if *topo_pos.add(pn as usize) <= key {
            break;
        }
        *heap.add(i) = pn;
        *heap.add(parent) = node;
        i = parent;
    }
}

#[inline(always)]
unsafe fn heap_pop(heap: *mut i32, len: &mut usize, topo_pos: *const i32) -> i32 {
    let top = *heap;
    *len -= 1;
    let n = *len;
    if n == 0 {
        return top;
    }
    let last = *heap.add(n);
    *heap = last;
    let last_key = *topo_pos.add(last as usize);
    let mut i = 0usize;
    loop {
        let l = (i << 1) + 1;
        if l >= n {
            break;
        }
        let r = l + 1;
        let mut best = l;
        let mut best_key = *topo_pos.add(*heap.add(l) as usize);
        if r < n {
            let rkey = *topo_pos.add(*heap.add(r) as usize);
            if rkey < best_key {
                best = r;
                best_key = rkey;
            }
        }
        if best_key >= last_key {
            break;
        }
        *heap.add(i) = *heap.add(best);
        *heap.add(best) = last;
        i = best;
    }
    top
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_dag_eval_dirty_step(
    n_nodes: i32,
    block_dim: i32,
    op_kind: *const i32,
    param_a: *const f32,
    param_b: *const f32,
    state: *mut f32,
    content_hash: *mut u64,
    last_eval_hash: *mut u64,
    min_val: *mut f32,
    max_val: *mut f32,
    version: *mut u64,
    dirty: *mut u8,
    parent_offsets: *const i32,
    parent_ids: *const i32,
    child_offsets: *const i32,
    child_ids: *const i32,
    topo_pos: *const i32,
    heap_buf: *mut i32,
    in_queue: *mut u8,
    out_evaluated: *mut i32,
    out_skipped: *mut i32,
    out_symbolic_exits: *mut i32,
) -> i32 {
    if n_nodes <= 0 || block_dim <= 0 {
        return -1;
    }
    let n = n_nodes as usize;
    let dim = block_dim as usize;
    let mut heap_len = 0usize;

    let mut i = 0usize;
    while i < n {
        *in_queue.add(i) = 0;
        if AtomicU8::from_ptr(dirty.add(i)).load(Ordering::Acquire) != 0 {
            heap_push(heap_buf, &mut heap_len, i as i32, topo_pos);
            *in_queue.add(i) = 1;
        }
        i += 1;
    }

    let mut evaluated = 0i32;
    let mut symbolic_exits = 0i32;
    while heap_len > 0 {
        let u = heap_pop(heap_buf, &mut heap_len, topo_pos) as usize;
        *in_queue.add(u) = 0;
        let prev_hash = *content_hash.add(u);
        let was_sym = eval_dag_node_raw(
            u, dim, true, op_kind, param_a, param_b, state,
            content_hash, last_eval_hash, min_val, max_val, version,
            parent_offsets, parent_ids,
        );
        AtomicU8::from_ptr(dirty.add(u)).store(0, Ordering::Release);
        if was_sym {
            symbolic_exits += 1;
        } else if *op_kind.add(u) != LEO_DAG_OP_INPUT {
            evaluated += 1;
        }
        if *content_hash.add(u) != prev_hash || *op_kind.add(u) == LEO_DAG_OP_INPUT {
            let c0 = *child_offsets.add(u) as usize;
            let c1 = *child_offsets.add(u + 1) as usize;
            let mut ci = c0;
            while ci < c1 {
                let c = *child_ids.add(ci) as usize;
                AtomicU8::from_ptr(dirty.add(c)).store(1, Ordering::Release);
                if *in_queue.add(c) == 0 {
                    heap_push(heap_buf, &mut heap_len, c as i32, topo_pos);
                    *in_queue.add(c) = 1;
                }
                ci += 1;
            }
        }
    }

    if !out_evaluated.is_null() { *out_evaluated = evaluated; }
    if !out_symbolic_exits.is_null() { *out_symbolic_exits = symbolic_exits; }
    if !out_skipped.is_null() { *out_skipped = n_nodes - evaluated - symbolic_exits; }
    0
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_dag_eval_full_step(
    n_nodes: i32,
    block_dim: i32,
    op_kind: *const i32,
    param_a: *const f32,
    param_b: *const f32,
    state: *mut f32,
    content_hash: *mut u64,
    last_eval_hash: *mut u64,
    min_val: *mut f32,
    max_val: *mut f32,
    version: *mut u64,
    dirty: *mut u8,
    parent_offsets: *const i32,
    parent_ids: *const i32,
    topo_order: *const i32,
    out_evaluated: *mut i32,
) -> i32 {
    if n_nodes <= 0 || block_dim <= 0 {
        return -1;
    }
    let n = n_nodes as usize;
    let dim = block_dim as usize;
    let mut evaluated = 0i32;
    let mut idx = 0usize;
    while idx < n {
        let u = *topo_order.add(idx) as usize;
        eval_dag_node_raw(
            u, dim, false, op_kind, param_a, param_b, state,
            content_hash, last_eval_hash, min_val, max_val, version,
            parent_offsets, parent_ids,
        );
        AtomicU8::from_ptr(dirty.add(u)).store(0, Ordering::Release);
        if *op_kind.add(u) != LEO_DAG_OP_INPUT {
            evaluated += 1;
        }
        idx += 1;
    }
    if !out_evaluated.is_null() { *out_evaluated = evaluated; }
    0
}

/* ── Pillar 4B: Entropy-Gated Lossless Residual Delta Packer ────────────── */
#[inline(always)]
fn zigzag_encode_i32(v: i32) -> u32 {
    ((v as u32) << 1) ^ ((v >> 31) as u32)
}

#[inline(always)]
fn zigzag_decode_i32(z: u32) -> i32 {
    ((z >> 1) ^ (0u32.wrapping_sub(z & 1))) as i32
}

#[inline(always)]
unsafe fn write_varint(buf: *mut u8, cap: usize, pos: &mut usize, mut v: u32) -> bool {
    while v >= 0x80 {
        if *pos >= cap { return false; }
        *buf.add(*pos) = ((v & 0x7F) | 0x80) as u8;
        *pos += 1;
        v >>= 7;
    }
    if *pos >= cap { return false; }
    *buf.add(*pos) = v as u8;
    *pos += 1;
    true
}

#[inline(always)]
unsafe fn read_varint(buf: *const u8, len: usize, pos: &mut usize, out_v: &mut u32) -> bool {
    let mut res = 0u32;
    let mut shift = 0u32;
    while *pos < len && shift <= 28 {
        let b = *buf.add(*pos);
        *pos += 1;
        res |= ((b & 0x7F) as u32) << shift;
        if (b & 0x80) == 0 {
            *out_v = res;
            return true;
        }
        shift += 7;
    }
    false
}

#[inline(always)]
unsafe fn write_u32_le(dst: *mut u8, v: u32) {
    let b = v.to_le_bytes();
    *dst.add(0) = b[0];
    *dst.add(1) = b[1];
    *dst.add(2) = b[2];
    *dst.add(3) = b[3];
}

#[inline(always)]
unsafe fn read_u32_le(src: *const u8) -> u32 {
    u32::from_le_bytes([*src.add(0), *src.add(1), *src.add(2), *src.add(3)])
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_delta_pack_i32(
    curr: *const i32,
    pred: *const i32,
    n: i32,
    entropy_threshold: f32,
    out_buf: *mut u8,
    out_cap: i32,
    out_bytes: *mut i32,
    out_mode: *mut i32,
    out_entropy: *mut f32,
) -> i32 {
    if curr.is_null() || pred.is_null() || out_buf.is_null() || n <= 0 {
        return -1;
    }
    let nu = n as usize;
    let raw_bytes = nu * 4;
    let cap = out_cap as usize;
    if cap < 16 + raw_bytes {
        return -2;
    }

    /* Sample normalized byte Shannon entropy of residuals directly (zero heap alloc!) */
    let sample_elems = nu.min(1024);
    let mut counts = [0u32; 256];
    let mut si = 0usize;
    while si < sample_elems {
        let r = (*curr.add(si)).wrapping_sub(*pred.add(si));
        let b = r.to_le_bytes();
        counts[b[0] as usize] += 1;
        counts[b[1] as usize] += 1;
        counts[b[2] as usize] += 1;
        counts[b[3] as usize] += 1;
        si += 1;
    }
    let inv_n = 1.0f64 / ((sample_elems * 4) as f64);
    let mut ent = 0.0f64;
    let mut b = 0usize;
    while b < 256 {
        if counts[b] > 0 {
            let p = (counts[b] as f64) * inv_n;
            ent -= p * log2_f64(p);
        }
        b += 1;
    }
    let h_norm = (ent / 8.0).clamp(0.0, 1.0) as f32;
    if !out_entropy.is_null() {
        *out_entropy = h_norm;
    }

    let write_raw = || {
        write_u32_le(out_buf.add(0), DELTA_MAGIC);
        write_u32_le(out_buf.add(4), 0);
        write_u32_le(out_buf.add(8), n as u32);
        write_u32_le(out_buf.add(12), raw_bytes as u32);
        let mut i = 0usize;
        while i < nu {
            let r = (*curr.add(i)).wrapping_sub(*pred.add(i));
            write_u32_le(out_buf.add(16 + i * 4), r as u32);
            i += 1;
        }
        if !out_bytes.is_null() { *out_bytes = (16 + raw_bytes) as i32; }
        if !out_mode.is_null() { *out_mode = 0; }
    };

    if h_norm > entropy_threshold {
        write_raw();
        return 0;
    }

    let mut pos = 16usize;
    let mut ok = true;
    let mut i = 0usize;
    while i < nu && ok {
        let r = (*curr.add(i)).wrapping_sub(*pred.add(i));
        if r == 0 {
            let mut run = 0usize;
            while i + run < nu && (*curr.add(i + run)).wrapping_sub(*pred.add(i + run)) == 0 {
                run += 1;
            }
            if pos >= cap { ok = false; break; }
            *out_buf.add(pos) = 0x00;
            pos += 1;
            ok = write_varint(out_buf, cap, &mut pos, run as u32);
            i += run;
        } else {
            let zz = zigzag_encode_i32(r);
            if zz < (1u32 << 21) {
                if pos >= cap { ok = false; break; }
                *out_buf.add(pos) = 0x01;
                pos += 1;
                ok = write_varint(out_buf, cap, &mut pos, zz);
            } else {
                if pos + 5 > cap { ok = false; break; }
                *out_buf.add(pos) = 0x02;
                pos += 1;
                write_u32_le(out_buf.add(pos), r as u32);
                pos += 4;
            }
            i += 1;
        }
        if pos >= 16 + raw_bytes {
            ok = false;
            break;
        }
    }

    if ok && pos < 16 + raw_bytes {
        write_u32_le(out_buf.add(0), DELTA_MAGIC);
        write_u32_le(out_buf.add(4), 1);
        write_u32_le(out_buf.add(8), n as u32);
        write_u32_le(out_buf.add(12), (pos - 16) as u32);
        if !out_bytes.is_null() { *out_bytes = pos as i32; }
        if !out_mode.is_null() { *out_mode = 1; }
        return 0;
    }

    write_raw();
    0
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_delta_unpack_i32(
    in_buf: *const u8,
    in_bytes: i32,
    pred: *const i32,
    n: i32,
    out_curr: *mut i32,
) -> i32 {
    if in_buf.is_null() || pred.is_null() || out_curr.is_null() || n <= 0 || in_bytes < 16 {
        return -1;
    }
    let magic = read_u32_le(in_buf.add(0));
    let mode = read_u32_le(in_buf.add(4));
    let hdr_n = read_u32_le(in_buf.add(8));
    let payload_len = read_u32_le(in_buf.add(12)) as usize;
    if magic != DELTA_MAGIC || hdr_n != n as u32 {
        return -2;
    }
    if 16 + payload_len > in_bytes as usize {
        return -3;
    }
    let nu = n as usize;
    if mode == 0 {
        if payload_len != nu * 4 { return -4; }
        let mut i = 0usize;
        while i < nu {
            let r = read_u32_le(in_buf.add(16 + i * 4)) as i32;
            *out_curr.add(i) = (*pred.add(i)).wrapping_add(r);
            i += 1;
        }
        return 0;
    }
    if mode == 1 {
        let mut pos = 16usize;
        let end_pos = 16 + payload_len;
        let mut idx = 0usize;
        while pos < end_pos && idx < nu {
            let op = *in_buf.add(pos);
            pos += 1;
            if op == 0x00 {
                let mut run = 0u32;
                if !read_varint(in_buf, end_pos, &mut pos, &mut run) { return -5; }
                if idx + (run as usize) > nu { return -5; }
                let mut k = 0usize;
                while k < run as usize {
                    *out_curr.add(idx) = *pred.add(idx);
                    idx += 1;
                    k += 1;
                }
            } else if op == 0x01 {
                let mut zz = 0u32;
                if !read_varint(in_buf, end_pos, &mut pos, &mut zz) { return -6; }
                let d = zigzag_decode_i32(zz);
                *out_curr.add(idx) = (*pred.add(idx)).wrapping_add(d);
                idx += 1;
            } else if op == 0x02 {
                if pos + 4 > end_pos { return -7; }
                let d = read_u32_le(in_buf.add(pos)) as i32;
                pos += 4;
                *out_curr.add(idx) = (*pred.add(idx)).wrapping_add(d);
                idx += 1;
            } else {
                return -8;
            }
        }
        if idx != nu { return -9; }
        return 0;
    }
    -10
}

/* ── Stage 3B: Dual Zero/Underflow-Safeguarded L-Mul (AVX2 Integer Add) ─── */
/* Uses _mm256_add_epi32, _mm256_xor_si256, _mm256_cmpgt_epi32 — ZERO vmulps!
 * Intended strictly for software FP8/sub-byte paths lacking native FP8 mul. */
#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
unsafe fn lmul_f32_avx2_slice(x: *const f32, y: *const f32, out: *mut f32, n: usize, l_offset_bits: i32) {
    let abs_mask = _mm256_set1_epi32(0x7FFF_FFFFu32 as i32);
    let sign_mask = _mm256_set1_epi32(0x8000_0000u32 as i32);
    let bias_minus_l = _mm256_set1_epi32((0x3F80_0000i32).wrapping_sub(l_offset_bits));
    let min_norm = _mm256_set1_epi32(0x007F_FFFFi32); /* > min normal - 1 */
    let max_norm = _mm256_set1_epi32(0x7F80_0000i32); /* < +inf */
    let max_fin = _mm256_set1_epi32(0x7F7F_FFFFi32);

    let mut i = 0usize;
    while i + 8 <= n {
        let xi = _mm256_loadu_si256(x.add(i) as *const __m256i);
        let yi = _mm256_loadu_si256(y.add(i) as *const __m256i);

        let sign = _mm256_and_si256(_mm256_xor_si256(xi, yi), sign_mask);
        let ax = _mm256_and_si256(xi, abs_mask);
        let ay = _mm256_and_si256(yi, abs_mask);

        /* Dual safeguard 1: zero/subnormal operand => result is 0 */
        let nz_x = _mm256_cmpgt_epi32(ax, min_norm);
        let nz_y = _mm256_cmpgt_epi32(ay, min_norm);
        let nz = _mm256_and_si256(nz_x, nz_y);

        /* Core L-Mul: z_mag = xd + yd - b + l */
        let sum_raw = _mm256_add_epi32(ax, ay);
        let z_mag = _mm256_sub_epi32(sum_raw, bias_minus_l);

        /* Dual safeguard 2: underflow => 0; overflow => +/-FLT_MAX */
        let no_uf = _mm256_cmpgt_epi32(z_mag, min_norm);
        let valid = _mm256_and_si256(nz, no_uf);
        let not_ov = _mm256_cmpgt_epi32(max_norm, z_mag);
        let z_clamped = _mm256_or_si256(
            _mm256_and_si256(not_ov, z_mag),
            _mm256_andnot_si256(not_ov, max_fin),
        );
        let z_out = _mm256_and_si256(valid, _mm256_or_si256(z_clamped, sign));
        _mm256_storeu_si256(out.add(i) as *mut __m256i, z_out);
        i += 8;
    }
    while i < n {
        let xi = (*x.add(i)).to_bits() as i32;
        let yi = (*y.add(i)).to_bits() as i32;
        let sign = (xi ^ yi) & (0x8000_0000u32 as i32);
        let ax = xi & 0x7FFF_FFFF;
        let ay = yi & 0x7FFF_FFFF;
        if ax <= 0x007F_FFFF || ay <= 0x007F_FFFF {
            *out.add(i) = 0.0;
        } else {
            let z_mag = ax.wrapping_add(ay).wrapping_sub(0x3F80_0000i32.wrapping_sub(l_offset_bits));
            if z_mag <= 0x007F_FFFF {
                *out.add(i) = 0.0;
            } else {
                let c = if z_mag >= 0x7F80_0000 { 0x7F7F_FFFF } else { z_mag };
                *out.add(i) = f32::from_bits((c | sign) as u32);
            }
        }
        i += 1;
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_lmul_f32x8_avx2(
    x: *const f32,
    y: *const f32,
    out: *mut f32,
    n: i32,
    l_offset_bits: i32,
) -> i32 {
    if x.is_null() || y.is_null() || out.is_null() || n <= 0 {
        return -1;
    }
    /* Default optimal FP32/FP8 offset 0x00080000 (2^-4 mantissa bias correction) if <= 0 */
    let l_bits = if l_offset_bits >= 0 { l_offset_bits } else { 0x0008_0000 };
    lmul_f32_avx2_slice(x, y, out, n as usize, l_bits);
    0
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_lmul_dot_f32(
    x: *const f32,
    y: *const f32,
    n: i32,
    l_offset_bits: i32,
) -> f32 {
    if x.is_null() || y.is_null() || n <= 0 {
        return 0.0;
    }
    let l_bits = if l_offset_bits >= 0 { l_offset_bits } else { 0x0008_0000 };
    let nu = n as usize;
    let abs_mask = _mm256_set1_epi32(0x7FFF_FFFFu32 as i32);
    let sign_mask = _mm256_set1_epi32(0x8000_0000u32 as i32);
    let bias_minus_l = _mm256_set1_epi32((0x3F80_0000i32).wrapping_sub(l_bits));
    let min_norm = _mm256_set1_epi32(0x007F_FFFFi32);
    let max_norm = _mm256_set1_epi32(0x7F80_0000i32);
    let max_fin = _mm256_set1_epi32(0x7F7F_FFFFi32);
    let mut accv = _mm256_setzero_ps();
    let mut i = 0usize;
    while i + 8 <= nu {
        let xi = _mm256_loadu_si256(x.add(i) as *const __m256i);
        let yi = _mm256_loadu_si256(y.add(i) as *const __m256i);
        let sign = _mm256_and_si256(_mm256_xor_si256(xi, yi), sign_mask);
        let ax = _mm256_and_si256(xi, abs_mask);
        let ay = _mm256_and_si256(yi, abs_mask);
        let nz = _mm256_and_si256(_mm256_cmpgt_epi32(ax, min_norm), _mm256_cmpgt_epi32(ay, min_norm));
        let z_mag = _mm256_sub_epi32(_mm256_add_epi32(ax, ay), bias_minus_l);
        let valid = _mm256_and_si256(nz, _mm256_cmpgt_epi32(z_mag, min_norm));
        let not_ov = _mm256_cmpgt_epi32(max_norm, z_mag);
        let z_c = _mm256_or_si256(_mm256_and_si256(not_ov, z_mag), _mm256_andnot_si256(not_ov, max_fin));
        let prod = _mm256_castsi256_ps(_mm256_and_si256(valid, _mm256_or_si256(z_c, sign)));
        accv = _mm256_add_ps(accv, prod);
        i += 8;
    }
    let mut buf = [0.0f32; 8];
    _mm256_storeu_ps(buf.as_mut_ptr(), accv);
    let mut acc = (buf[0] + buf[1]) + (buf[2] + buf[3]) + (buf[4] + buf[5]) + (buf[6] + buf[7]);
    while i < nu {
        let xi = (*x.add(i)).to_bits() as i32;
        let yi = (*y.add(i)).to_bits() as i32;
        let sign = (xi ^ yi) & (0x8000_0000u32 as i32);
        let ax = xi & 0x7FFF_FFFF;
        let ay = yi & 0x7FFF_FFFF;
        if ax > 0x007F_FFFF && ay > 0x007F_FFFF {
            let z_mag = ax.wrapping_add(ay).wrapping_sub(0x3F80_0000i32.wrapping_sub(l_bits));
            if z_mag > 0x007F_FFFF {
                let c = if z_mag >= 0x7F80_0000 { 0x7F7F_FFFF } else { z_mag };
                acc += f32::from_bits((c | sign) as u32);
            }
        }
        i += 1;
    }
    acc
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_fma_dot_f32(x: *const f32, y: *const f32, n: i32) -> f32 {
    if x.is_null() || y.is_null() || n <= 0 {
        return 0.0;
    }
    let nu = n as usize;
    let mut accv = _mm256_setzero_ps();
    let mut i = 0usize;
    while i + 8 <= nu {
        accv = _mm256_fmadd_ps(_mm256_loadu_ps(x.add(i)), _mm256_loadu_ps(y.add(i)), accv);
        i += 8;
    }
    let mut buf = [0.0f32; 8];
    _mm256_storeu_ps(buf.as_mut_ptr(), accv);
    let mut acc = (buf[0] + buf[1]) + (buf[2] + buf[3]) + (buf[4] + buf[5]) + (buf[6] + buf[7]);
    while i < nu {
        acc += (*x.add(i)) * (*y.add(i));
        i += 1;
    }
    acc
}

/* ── Stage 3C: FWHT + PolarQuant / 1-Bit QJL KV Compression ─────────────── */
#[inline(always)]
fn fast_sqrt_f32(v: f32) -> f32 {
    if v <= 0.0 {
        return 0.0;
    }
    /* Newton-Raphson refined IEEE-754 initial guess (err < 1e-6) */
    let mut x = f32::from_bits(0x1FBD_1DF5u32.wrapping_add(v.to_bits() >> 1));
    x = 0.5 * (x + v / x);
    x = 0.5 * (x + v / x);
    x = 0.5 * (x + v / x);
    x
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_kv_qjl_encode(
    x: *const f32,
    dim: i32,
    entropy_threshold: f32,
    rot_ws: *mut f32,
    q_i8_out: *mut i8,
    qjl_signs_out: *mut u64,
    out_scale: *mut f32,
    out_res_norm: *mut f32,
    out_mode: *mut i32,
    out_entropy: *mut f32,
) -> i32 {
    if x.is_null() || rot_ws.is_null() || q_i8_out.is_null() || qjl_signs_out.is_null() || dim <= 0 {
        return -1;
    }
    let d = dim as usize;
    if (d & (d - 1)) != 0 || (d % 64) != 0 {
        return -2;
    }
    let h_norm = leo_core_shannon_entropy_f32(x, dim as i64);
    if !out_entropy.is_null() {
        *out_entropy = h_norm;
    }
    if h_norm > entropy_threshold {
        if !out_mode.is_null() { *out_mode = 0; } /* ENTROPY_BYPASS -> exact FP32 escalation */
        if !out_scale.is_null() { *out_scale = 1.0; }
        if !out_res_norm.is_null() { *out_res_norm = 0.0; }
        return 0;
    }

    /* Copy & apply deterministic Rademacher sign flip before FWHT (spreads outliers evenly) */
    let inv_sqrt_d = 1.0f32 / fast_sqrt_f32(d as f32);
    let mut i = 0usize;
    while i < d {
        let mut st = 0x51A7_C0DE_2026_1222u64 ^ ((i as u64).wrapping_mul(0x9E37_79B9_7F4A_7C15));
        let sgn = if (splitmix64(&mut st) & 1) != 0 { 1.0f32 } else { -1.0f32 };
        *rot_ws.add(i) = (*x.add(i)) * sgn;
        i += 1;
    }
    leo_core_fwht_f32(rot_ws, dim as i64);

    let mut max_abs = 0.0f32;
    i = 0;
    while i < d {
        let v = (*rot_ws.add(i)) * inv_sqrt_d;
        *rot_ws.add(i) = v;
        let av = v.abs();
        if av > max_abs { max_abs = av; }
        i += 1;
    }
    let scale = if max_abs > 1e-12 { max_abs / 127.0 } else { 1.0 };
    let inv_scale = if max_abs > 1e-12 { 127.0 / max_abs } else { 0.0 };

    /* Quantize rotated vector + accumulate residual L2 norm & pack 1-bit QJL sign sketch */
    let mut res_sq = 0.0f32;
    let n_words = d / 64;
    let mut w = 0usize;
    while w < n_words {
        let mut bits = 0u64;
        let mut b = 0usize;
        while b < 64 {
            let idx = w * 64 + b;
            let v = *rot_ws.add(idx);
            let qf = v * inv_scale;
            let qi = ((if qf >= 0.0 { qf + 0.5 } else { qf - 0.5 }) as i32).clamp(-127, 127) as i8;
            *q_i8_out.add(idx) = qi;
            let res = v - (qi as f32) * scale;
            res_sq += res * res;
            if res >= 0.0 {
                bits |= 1u64 << b;
            }
            b += 1;
        }
        *qjl_signs_out.add(w) = bits;
        w += 1;
    }

    if !out_scale.is_null() { *out_scale = scale; }
    if !out_res_norm.is_null() { *out_res_norm = fast_sqrt_f32(res_sq); }
    if !out_mode.is_null() { *out_mode = 1; }
    0
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_kv_qjl_dot(
    q_rot: *const f32,
    q_i8: *const i8,
    qjl_signs: *const u64,
    scale: f32,
    res_norm: f32,
    dim: i32,
) -> f32 {
    if q_rot.is_null() || q_i8.is_null() || qjl_signs.is_null() || dim <= 0 || (dim % 64) != 0 {
        return 0.0;
    }
    let d = dim as usize;
    let mut main_dot = 0.0f32;
    let mut res_dot = 0.0f32;
    let n_words = d / 64;
    let mut w = 0usize;
    while w < n_words {
        let bits = *qjl_signs.add(w);
        let mut b = 0usize;
        while b < 64 {
            let idx = w * 64 + b;
            let qv = *q_rot.add(idx);
            main_dot += qv * (*q_i8.add(idx) as f32);
            let sgn = if ((bits >> b) & 1) != 0 { 1.0f32 } else { -1.0f32 };
            res_dot += qv * sgn;
            b += 1;
        }
        w += 1;
    }
    /* Unbiased QJL correction: E[<q, r>] ~= sqrt(pi/2) * (||r||_2 / d) * <q, sign(r)> */
    const SQRT_PI_OVER_2: f32 = 1.2533141;
    let corr = SQRT_PI_OVER_2 * (res_norm / (d as f32)) * res_dot;
    main_dot * scale + corr
}

/* ── Stage 1C: Model-Free Online Suffix-Tree / Context Drafter ──────────── */
#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_suffix_draft(
    tokens: *const i32,
    len: i32,
    max_ctx: i32,
    draft_k: i32,
    out_drafts: *mut i32,
    out_match_len: *mut i32,
) -> i32 {
    if tokens.is_null() || out_drafts.is_null() || len < 2 || draft_k <= 0 {
        if !out_match_len.is_null() { *out_match_len = 0; }
        return 0;
    }
    let l = len as usize;
    let mctx = (max_ctx.max(1) as usize).min(l - 1);
    let dk = draft_k as usize;

    let mut best_match_len = 0usize;
    let mut best_cont_start = 0usize;

    /* Search most recent occurrences first (recency preference for local patterns) */
    let mut end_pos = l - 1;
    while end_pos >= 1 {
        if *tokens.add(end_pos - 1) == *tokens.add(l - 1) {
            let mut ml = 1usize;
            while ml < mctx && end_pos > ml && *tokens.add(end_pos - 1 - ml) == *tokens.add(l - 1 - ml) {
                ml += 1;
            }
            if ml > best_match_len {
                best_match_len = ml;
                best_cont_start = end_pos;
                if best_match_len == mctx {
                    break;
                }
            }
        }
        if end_pos == 1 { break; }
        end_pos -= 1;
    }

    if best_match_len == 0 {
        if !out_match_len.is_null() { *out_match_len = 0; }
        return 0;
    }
    let mut n_emit = 0usize;
    while n_emit < dk && (best_cont_start + n_emit) < l {
        *out_drafts.add(n_emit) = *tokens.add(best_cont_start + n_emit);
        n_emit += 1;
    }
    if !out_match_len.is_null() {
        *out_match_len = best_match_len as i32;
    }
    n_emit as i32
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_suffix_update_ema(
    prev_ema: f32,
    accepted: i32,
    proposed: i32,
    decay: f32,
    min_alpha_breakeven: f32,
    out_enable: *mut i32,
) -> f32 {
    let obs = if proposed > 0 {
        (accepted as f32 / proposed as f32).clamp(0.0, 1.0)
    } else {
        prev_ema
    };
    let d = decay.clamp(0.0, 1.0);
    let ema = d * prev_ema + (1.0 - d) * obs;
    if !out_enable.is_null() {
        *out_enable = (ema >= min_alpha_breakeven) as i32;
    }
    ema
}

/* ── Stage 1B: Engram O(1) Hashed N-Gram Static Memory Lookup ───────────── */
#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_engram_hash_ngram(tokens: *const i32, len: i32) -> u64 {
    if tokens.is_null() || len <= 0 {
        return 0;
    }
    fnv1a_64_bytes(tokens as *const u8, (len as usize) * 4, 14695981039346656037)
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_engram_lookup(
    key_hash: u64,
    table_cap: i32,
    keys: *const u64,
    confs: *const f32,
    vals: *const f32,
    dim: i32,
    conf_threshold: f32,
    out_val: *mut f32,
    out_conf: *mut f32,
) -> i32 {
    if table_cap <= 0 || keys.is_null() || confs.is_null() || vals.is_null() || dim <= 0 || out_val.is_null() {
        return 0;
    }
    let cap = table_cap as usize;
    let d = dim as usize;
    let mut slot = (key_hash as usize) % cap;
    /* Open-address linear probe capped at 4 steps -> strict O(1) lookup */
    let mut step = 0usize;
    while step < 4 {
        let k = *keys.add(slot);
        if k == 0 {
            if !out_conf.is_null() { *out_conf = 0.0; }
            return 0;
        }
        if k == key_hash {
            let c = *confs.add(slot);
            if !out_conf.is_null() { *out_conf = c; }
            if c > conf_threshold {
                let src = vals.add(slot * d);
                let mut i = 0usize;
                while i < d {
                    *out_val.add(i) = *src.add(i);
                    i += 1;
                }
                return 1; /* high-confidence static recall hit */
            }
            return 0; /* low-confidence hash: never skip reasoning */
        }
        slot = (slot + 1) % cap;
        step += 1;
    }
    if !out_conf.is_null() { *out_conf = 0.0; }
    0
}

/* ── Stage 3D: 2-Core MPO Local Tensor Contraction (No Dense Materialize) ─ */
#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_mpo_contract2_f32(
    c0: *const f32,   /* [o0, i0, r_bond] */
    c1: *const f32,   /* [r_bond, o1, i1] */
    o0: i32,
    i0: i32,
    r_bond: i32,
    o1: i32,
    i1: i32,
    x: *const f32,    /* [i0, i1] */
    y: *mut f32,      /* [o0, o1] */
    ws: *mut f32,     /* [r_bond, o1, i0] caller workspace */
) -> i32 {
    if c0.is_null() || c1.is_null() || x.is_null() || y.is_null() || ws.is_null() {
        return -1;
    }
    let (o0u, i0u, ru, o1u, i1u) = (o0 as usize, i0 as usize, r_bond as usize, o1 as usize, i1 as usize);

    /* Step 1: T[r, c, b] = sum_d C1[r, c, d] * X[b, d] */
    let mut r = 0usize;
    while r < ru {
        let mut c = 0usize;
        while c < o1u {
            let c1_row = c1.add((r * o1u + c) * i1u);
            let mut b = 0usize;
            while b < i0u {
                let x_row = x.add(b * i1u);
                let mut accv = _mm256_setzero_ps();
                let mut d = 0usize;
                while d + 8 <= i1u {
                    accv = _mm256_fmadd_ps(
                        _mm256_loadu_ps(c1_row.add(d)),
                        _mm256_loadu_ps(x_row.add(d)),
                        accv,
                    );
                    d += 8;
                }
                let mut buf = [0.0f32; 8];
                _mm256_storeu_ps(buf.as_mut_ptr(), accv);
                let mut acc = (buf[0] + buf[1]) + (buf[2] + buf[3]) + (buf[4] + buf[5]) + (buf[6] + buf[7]);
                while d < i1u {
                    acc += (*c1_row.add(d)) * (*x_row.add(d));
                    d += 1;
                }
                *ws.add((r * o1u + c) * i0u + b) = acc;
                b += 1;
            }
            c += 1;
        }
        r += 1;
    }

    /* Step 2: Y[a, c] = sum_{b, r} C0[a, b, r] * T[r, c, b] */
    let mut a = 0usize;
    while a < o0u {
        let mut c = 0usize;
        while c < o1u {
            let mut acc = 0.0f32;
            let mut b = 0usize;
            while b < i0u {
                let c0_row = c0.add((a * i0u + b) * ru);
                let mut r2 = 0usize;
                while r2 < ru {
                    acc += (*c0_row.add(r2)) * (*ws.add((r2 * o1u + c) * i0u + b));
                    r2 += 1;
                }
                b += 1;
            }
            *y.add(a * o1u + c) = acc;
            c += 1;
        }
        a += 1;
    }
    0
}

/* ── Stage 2A: Periodic Lookahead Sparse KV Chunk Scorer ────────────────── */
#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_kv_score_chunks_f32(
    query: *const f32,      /* [dim] */
    centroids: *const f32,  /* [n_chunks, dim] */
    n_chunks: i32,
    dim: i32,
    scores_out: *mut f32,   /* [n_chunks] */
) -> i32 {
    if query.is_null() || centroids.is_null() || scores_out.is_null() || n_chunks <= 0 || dim <= 0 {
        return -1;
    }
    let nc = n_chunks as usize;
    let d = dim as usize;
    let mut c = 0usize;
    while c < nc {
        let row = centroids.add(c * d);
        let mut accv = _mm256_setzero_ps();
        let mut j = 0usize;
        while j + 8 <= d {
            accv = _mm256_fmadd_ps(_mm256_loadu_ps(query.add(j)), _mm256_loadu_ps(row.add(j)), accv);
            j += 8;
        }
        let mut buf = [0.0f32; 8];
        _mm256_storeu_ps(buf.as_mut_ptr(), accv);
        let mut acc = (buf[0] + buf[1]) + (buf[2] + buf[3]) + (buf[4] + buf[5]) + (buf[6] + buf[7]);
        while j < d {
            acc += (*query.add(j)) * (*row.add(j));
            j += 1;
        }
        *scores_out.add(c) = acc;
        c += 1;
    }
    0
}

/* ── Stage 5A: Freivalds' Exact-Matrix Audit Gate (O(k*m*n)) ────────────── */
#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_freivalds_verify_f32(
    a: *const f32,    /* [M, K] */
    b: *const f32,    /* [K, N] */
    c: *const f32,    /* [M, N] */
    m: i32,
    k: i32,
    n: i32,
    trials: i32,
    rel_tol: f32,
    seed: u64,
    ws_r: *mut f32,   /* [N] */
    ws_br: *mut f32,  /* [K] */
    ws_abr: *mut f32, /* [M] */
    ws_cr: *mut f32,  /* [M] */
    out_max_rel_err: *mut f32,
) -> i32 {
    if a.is_null() || b.is_null() || c.is_null() || ws_r.is_null() || ws_br.is_null()
        || ws_abr.is_null() || ws_cr.is_null() || m <= 0 || k <= 0 || n <= 0 || trials <= 0
    {
        return -1;
    }
    let (mu, ku, nu) = (m as usize, k as usize, n as usize);
    let mut rng = seed;
    let mut max_rel = 0.0f32;
    let mut t = 0i32;
    while t < trials {
        /* Fresh binary vector r in {0, 1}^N per trial */
        let mut j = 0usize;
        while j < nu {
            *ws_r.add(j) = (splitmix64(&mut rng) & 1) as f32;
            j += 1;
        }
        /* Br = B * r */
        let mut kk = 0usize;
        while kk < ku {
            let brow = b.add(kk * nu);
            let mut sum = 0.0f32;
            j = 0;
            while j < nu {
                sum += (*brow.add(j)) * (*ws_r.add(j));
                j += 1;
            }
            *ws_br.add(kk) = sum;
            kk += 1;
        }
        /* ABr = A * Br, Cr = C * r */
        let mut diff_sq = 0.0f64;
        let mut ref_sq = 0.0f64;
        let mut i = 0usize;
        while i < mu {
            let arow = a.add(i * ku);
            let crow = c.add(i * nu);
            let mut sa = 0.0f32;
            let mut sc = 0.0f32;
            kk = 0;
            while kk < ku {
                sa += (*arow.add(kk)) * (*ws_br.add(kk));
                kk += 1;
            }
            j = 0;
            while j < nu {
                sc += (*crow.add(j)) * (*ws_r.add(j));
                j += 1;
            }
            *ws_abr.add(i) = sa;
            *ws_cr.add(i) = sc;
            let d = (sa as f64) - (sc as f64);
            diff_sq += d * d;
            ref_sq += (sa as f64) * (sa as f64);
            i += 1;
        }
        let denom = fast_sqrt_f32(ref_sq as f32) + 1e-12;
        let rel = fast_sqrt_f32(diff_sq as f32) / denom;
        if rel > max_rel {
            max_rel = rel;
        }
        if rel > rel_tol {
            if !out_max_rel_err.is_null() { *out_max_rel_err = max_rel; }
            return 0; /* FAILED verification -> escalate to EXACT_FALLBACK */
        }
        t += 1;
    }
    if !out_max_rel_err.is_null() { *out_max_rel_err = max_rel; }
    1 /* PASSED */
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn leo_core_freivalds_verify_i32(
    a: *const i32,
    b: *const i32,
    c: *const i32,
    m: i32,
    k: i32,
    n: i32,
    trials: i32,
    seed: u64,
    ws_r: *mut i64,
    ws_br: *mut i64,
) -> i32 {
    if a.is_null() || b.is_null() || c.is_null() || ws_r.is_null() || ws_br.is_null()
        || m <= 0 || k <= 0 || n <= 0 || trials <= 0
    {
        return -1;
    }
    let (mu, ku, nu) = (m as usize, k as usize, n as usize);
    let mut rng = seed;
    let mut t = 0i32;
    while t < trials {
        let mut j = 0usize;
        while j < nu {
            *ws_r.add(j) = (splitmix64(&mut rng) & 1) as i64;
            j += 1;
        }
        let mut kk = 0usize;
        while kk < ku {
            let brow = b.add(kk * nu);
            let mut sum = 0i64;
            j = 0;
            while j < nu {
                if *ws_r.add(j) != 0 { sum = sum.wrapping_add(*brow.add(j) as i64); }
                j += 1;
            }
            *ws_br.add(kk) = sum;
            kk += 1;
        }
        let mut i = 0usize;
        while i < mu {
            let arow = a.add(i * ku);
            let crow = c.add(i * nu);
            let mut sa = 0i64;
            let mut sc = 0i64;
            kk = 0;
            while kk < ku {
                sa = sa.wrapping_add((*arow.add(kk) as i64).wrapping_mul(*ws_br.add(kk)));
                kk += 1;
            }
            j = 0;
            while j < nu {
                if *ws_r.add(j) != 0 { sc = sc.wrapping_add(*crow.add(j) as i64); }
                j += 1;
            }
            if sa != sc {
                return 0; /* exact mismatch caught */
            }
            i += 1;
        }
        t += 1;
    }
    1
}
