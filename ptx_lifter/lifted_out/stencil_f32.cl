/* Auto-lowered from PTX 8.4 (sm_89) SSA Graph -> OpenCL C 1.2 */
#pragma OPENCL FP_CONTRACT OFF
__kernel void stencil_f32(
    __global const float* in,
    __global float* out,
    const uint N
) {
    int p0 = 0, p1 = 0, p2 = 0, r0 = 0, r1 = 0, r2 = 0, r3 = 0, r4 = 0, r5 = 0, r6 = 0, r7 = 0, r8 = 0, r9 = 0, r10 = 0, r11 = 0;
    float f0 = 0.0f, f1 = 0.0f, f2 = 0.0f, f3 = 0.0f, f4 = 0.0f, f5 = 0.0f, f6 = 0.0f, f7 = 0.0f, f8 = 0.0f, f9 = 0.0f;
    r1 = N;
    r2 = ((int)get_group_id(0));
    r3 = ((int)get_local_size(0));
    r4 = ((int)get_local_id(0));
    r5 = (r2) * (r3) + (r4);
    p1 = ((r5) >= (r1)) ? 1 : 0;
    if (p1) goto L_L_EXIT;
    r6 = (r5) - (1);
    r6 = ((r6) > (0)) ? (r6) : (0);
    r7 = (r5) + (1);
    r8 = (r1) - (1);
    r7 = ((r7) < (r8)) ? (r7) : (r8);
    f1 = in[(size_t)(r5)];
    f2 = in[(size_t)(r6)];
    f3 = in[(size_t)(r7)];
    f4 = (f2) + (f3);
    f5 = 0.25f;
    f6 = 0.5f;
    f7 = (f1) * (f6);
    f8 = fma(f4, f5, f7);
    out[(size_t)(r5)] = f8;
L_L_EXIT: ;
    return;
}
