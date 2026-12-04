/* Auto-lowered from PTX 8.4 (sm_89) SSA Graph -> OpenCL C 1.2 */
#pragma OPENCL FP_CONTRACT OFF
__kernel void relu2_gate_f32(
    __global const float* gate,
    __global const float* up,
    __global float* out,
    const uint N
) {
    int p0 = 0, p1 = 0, r0 = 0, r1 = 0, r2 = 0, r3 = 0, r4 = 0;
    float f0 = 0.0f, f1 = 0.0f, f2 = 0.0f, f3 = 0.0f, f4 = 0.0f, f5 = 0.0f;
    r1 = N;
    r2 = ((int)get_group_id(0));
    r3 = ((int)get_local_size(0));
    r4 = ((int)get_local_id(0));
    r2 = (r2) * (r3) + (r4);
    p1 = ((r2) >= (r1)) ? 1 : 0;
    if (p1) goto L_L_EXIT;
    f1 = gate[(size_t)(r2)];
    f2 = up[(size_t)(r2)];
    f3 = 0.0f;
    f4 = fmax(f1, f3);
    f5 = (f4) * (f4);
    f5 = (f5) * (f2);
    out[(size_t)(r2)] = f5;
L_L_EXIT: ;
    return;
}
