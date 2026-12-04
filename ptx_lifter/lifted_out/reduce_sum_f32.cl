/* Auto-lowered from PTX 8.4 (sm_89) SSA Graph -> OpenCL C 1.2 */
#pragma OPENCL FP_CONTRACT OFF
__kernel void reduce_sum_f32(
    __global const float* x,
    __global float* out,
    const uint N,
    const uint chunk
) {
    int p0 = 0, p1 = 0, p2 = 0, r0 = 0, r1 = 0, r2 = 0, r3 = 0, r4 = 0, r5 = 0, r6 = 0, r7 = 0, r8 = 0, r9 = 0;
    float f0 = 0.0f, f1 = 0.0f, f2 = 0.0f, f3 = 0.0f;
    r1 = N;
    r2 = chunk;
    r3 = ((int)get_group_id(0));
    r4 = (r3) * (r2);
    r5 = (r4) + (r2);
    p1 = ((r4) >= (r1)) ? 1 : 0;
    if (p1) goto L_L_EXIT;
    r5 = ((r5) < (r1)) ? (r5) : (r1);
    f1 = 0.0f;
    r6 = r4;
L_L_LOOP: ;
    p2 = ((r6) >= (r5)) ? 1 : 0;
    if (p2) goto L_L_DONE;
    f2 = x[(size_t)(r6)];
    f1 = (f1) + (f2);
    r6 = (r6) + (1);
    goto L_L_LOOP;
L_L_DONE: ;
    out[(size_t)(r3)] = f1;
L_L_EXIT: ;
    return;
}
