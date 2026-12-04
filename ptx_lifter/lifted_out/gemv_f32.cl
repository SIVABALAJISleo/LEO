/* Auto-lowered from PTX 8.4 (sm_89) SSA Graph -> OpenCL C 1.2 */
__kernel void gemv_f32(
    __global const float* W,
    __global const float* x,
    __global float* y,
    const uint M,
    const uint K
) {
    int p0 = 0, p1 = 0, p2 = 0, p3 = 0, r0 = 0, r1 = 0, r2 = 0, r3 = 0, r4 = 0, r5 = 0, r6 = 0, r7 = 0;
    float f0 = 0.0f, f1 = 0.0f, f2 = 0.0f, f3 = 0.0f, f4 = 0.0f, f5 = 0.0f;
    r1 = M;
    r2 = K;
    r3 = ((int)get_group_id(0));
    r4 = ((int)get_local_size(0));
    r5 = ((int)get_local_id(0));
    r3 = (r3) * (r4) + (r5);
    p1 = ((r3) >= (r1)) ? 1 : 0;
    if (p1) goto L_L_EXIT;
    f1 = 0.0f;
    r6 = 0;
L_L_LOOP_K: ;
    p2 = ((r6) >= (r2)) ? 1 : 0;
    if (p2) goto L_L_DONE;
    r7 = (r3) * (r2);
    r7 = (r7) + (r6);
    f2 = W[(size_t)(r7)];
    f3 = x[(size_t)(r6)];
    f1 = fma(f2, f3, f1);
    r6 = (r6) + (1);
    goto L_L_LOOP_K;
L_L_DONE: ;
    y[(size_t)(r3)] = f1;
L_L_EXIT: ;
    return;
}
