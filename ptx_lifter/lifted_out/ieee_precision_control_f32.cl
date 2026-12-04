/* Auto-lowered from PTX 8.4 (sm_89) SSA Graph -> OpenCL C 1.2 */
#pragma OPENCL FP_CONTRACT OFF
inline float _ptx_ftz_f32(float v) {
    uint u = as_uint(v);
    if ((u & 0x7F800000u) == 0u) return as_float(u & 0x80000000u);
    return v;
}
inline float _ptx_round_step(float s, float err, int mode) {
    if (err == 0.0f) return s;
    uint u = as_uint(s);
    if ((u & 0x7F800000u) == 0x7F800000u) return s;
    int adj = 0;
    if (mode == 1) {
        if ((s > 0.0f && err < 0.0f) || (s < 0.0f && err > 0.0f)) adj = -1;
    } else if (mode == 2) {
        if (s == 0.0f && err < 0.0f) return as_float(0x80000001u);
        if (err < 0.0f) adj = (s > 0.0f) ? -1 : 1;
    } else if (mode == 3) {
        if (s == 0.0f && err > 0.0f) return as_float(0x00000001u);
        if (err > 0.0f) adj = (s > 0.0f) ? 1 : -1;
    }
    if (adj != 0 && (u & 0x7FFFFFFFu) != 0u) u = (uint)((int)u + adj);
    return as_float(u);
}
inline float _ptx_add_rmode(float a, float b, int mode, int ftz) {
    if (ftz) { a = _ptx_ftz_f32(a); b = _ptx_ftz_f32(b); }
    float s = a + b;
    if (mode != 0) {
        float v = s - a;
        float err = (a - (s - v)) + (b - v);
        s = _ptx_round_step(s, err, mode);
    }
    return ftz ? _ptx_ftz_f32(s) : s;
}
inline float _ptx_mul_rmode(float a, float b, int mode, int ftz) {
    if (ftz) { a = _ptx_ftz_f32(a); b = _ptx_ftz_f32(b); }
    float p = a * b;
    if (mode != 0) {
        float err = fma(a, b, -p);
        p = _ptx_round_step(p, err, mode);
    }
    return ftz ? _ptx_ftz_f32(p) : p;
}
inline float _ptx_fma_rmode(float a, float b, float c, int mode, int ftz) {
    if (ftz) { a = _ptx_ftz_f32(a); b = _ptx_ftz_f32(b); c = _ptx_ftz_f32(c); }
    float r = fma(a, b, c);
    return ftz ? _ptx_ftz_f32(r) : r;
}
__kernel void ieee_precision_control_f32(
    __global const float* a,
    __global const float* b,
    __global const float* c,
    __global float* out_nocontract,
    __global float* out_rz,
    __global float* out_ftz,
    const uint N
) {
    int p0 = 0, p1 = 0, r0 = 0, r1 = 0, r2 = 0, r3 = 0, r4 = 0, r5 = 0;
    float f0 = 0.0f, f1 = 0.0f, f2 = 0.0f, f3 = 0.0f, f4 = 0.0f, f5 = 0.0f, f6 = 0.0f, f7 = 0.0f, f8 = 0.0f, f9 = 0.0f;
    r1 = N;
    r2 = ((int)get_group_id(0));
    r3 = ((int)get_local_size(0));
    r4 = ((int)get_local_id(0));
    r5 = (r2) * (r3) + (r4);
    p1 = ((r5) >= (r1)) ? 1 : 0;
    if (p1) goto L_L_EXIT;
    f1 = a[(size_t)(r5)];
    f2 = b[(size_t)(r5)];
    f3 = c[(size_t)(r5)];
    f4 = (f1) * (f2);
    f5 = (f4) + (f3);
    out_nocontract[(size_t)(r5)] = f5;
    f6 = _ptx_add_rmode(f1, f2, 1, 0);
    out_rz[(size_t)(r5)] = f6;
    f7 = _ptx_add_rmode(f1, f2, 0, 1);
    out_ftz[(size_t)(r5)] = f7;
L_L_EXIT: ;
    return;
}
