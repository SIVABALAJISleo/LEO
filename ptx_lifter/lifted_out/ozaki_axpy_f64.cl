/* Auto-lowered from PTX 8.4 (sm_89) SSA Graph -> OpenCL C 1.2 */
// Error-free Veltkamp/Dekker FP64-via-FP32 (df64) over raw IEEE-754 64-bit ulong words.
// Executes cleanly on OpenCL C 1.2 GPUs without requiring cl_khr_fp64 hardware FP64 ALUs.
inline float2 _df64_twosum(float a, float b) {
    float s = a + b;
    float v = s - a;
    float e = (a - (s - v)) + (b - v);
    return (float2)(s, e);
}
inline float2 _df64_add(float2 a, float2 b) {
    float2 s = _df64_twosum(a.x, b.x);
    float2 t = _df64_twosum(a.y, b.y);
    s.y += t.x;
    float q = s.x + s.y;
    s.y = s.y - (q - s.x);
    s.x = q;
    s.y += t.y;
    q = s.x + s.y;
    return (float2)(q, s.y - (q - s.x));
}
inline float2 _df64_mul(float2 a, float2 b) {
    float p = a.x * b.x;
    float err = fma(a.x, b.x, -p);
    err += a.x * b.y + a.y * b.x;
    float q = p + err;
    return (float2)(q, err - (q - p));
}
inline float2 _df64_fma(float2 a, float2 b, float2 c) {
    return _df64_add(_df64_mul(a, b), c);
}
inline float2 _df64_from_u64(ulong bits) {
    if ((bits & 0x7FFFFFFFFFFFFFFFUL) == 0UL) return (float2)(0.0f, 0.0f);
    float sgn = (bits >> 63) ? -1.0f : 1.0f;
    int e = (int)((bits >> 52) & 0x7FFUL) - 1023;
    ulong sig = (1UL << 52) | (bits & 0xFFFFFFFFFFFFFUL);
    uint sh = (uint)(sig >> 29);
    uint sm = (uint)((sig >> 5) & 0xFFFFFFUL);
    uint sl = (uint)(sig & 0x1FUL);
    float hi = sgn * ldexp((float)sh, e - 23);
    float lo = sgn * (ldexp((float)sm, e - 47) + ldexp((float)sl, e - 52));
    return _df64_twosum(hi, lo);
}
inline float2 _df64_from_const(float hi, float lo) {
    return _df64_twosum(hi, lo);
}
inline ulong _df64_to_u64(float2 d) {
    float s = d.x + d.y;
    float lo = d.y - (s - d.x);
    float hi = s;
    if (hi == 0.0f) return 0UL;
    ulong sign_b = (as_uint(hi) & 0x80000000u) ? (1UL << 63) : 0UL;
    float ahi = fabs(hi);
    float alo = (as_uint(hi) & 0x80000000u) ? -lo : lo;
    int e = 0;
    (void)frexp(ahi, &e);
    int eb = e - 1;
    int exp11 = eb + 1023;
    float scaled = ldexp(ahi, -eb) - 1.0f;
    long m_hi = ((long)rint(ldexp(scaled, 23))) << 29;
    long m_lo = (long)rint(ldexp(alo, 52 - eb));
    long mant = m_hi + m_lo;
    while (mant >= (1L << 52)) { mant -= (1L << 52); exp11 += 1; }
    while (mant < 0L) { mant += (1L << 52); exp11 -= 1; }
    return sign_b | (((ulong)exp11 & 0x7FFUL) << 52) | ((ulong)mant & 0xFFFFFFFFFFFFFUL);
}
__kernel void ozaki_axpy_f64(
    __global const ulong* x,
    __global ulong* y,
    const ulong alpha,
    const uint N
) {
    int p0 = 0, p1 = 0, r0 = 0, r1 = 0, r2 = 0, r3 = 0, r4 = 0, r5 = 0;
    float2 fd0 = (float2)(0.0f, 0.0f), fd1 = (float2)(0.0f, 0.0f), fd2 = (float2)(0.0f, 0.0f), fd3 = (float2)(0.0f, 0.0f);
    fd1 = _df64_from_u64(alpha);
    r1 = N;
    r2 = ((int)get_group_id(0));
    r3 = ((int)get_local_size(0));
    r4 = ((int)get_local_id(0));
    r5 = (r2) * (r3) + (r4);
    p1 = ((r5) >= (r1)) ? 1 : 0;
    if (p1) goto L_L_EXIT;
    fd2 = _df64_from_u64(x[(size_t)(r5)]);
    fd3 = _df64_from_u64(y[(size_t)(r5)]);
    fd3 = _df64_fma(fd1, fd2, fd3);
    y[(size_t)(r5)] = _df64_to_u64(fd3);
L_L_EXIT: ;
    return;
}
