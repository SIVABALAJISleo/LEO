/* Auto-lowered from PTX 8.4 (sm_89) SSA Graph -> OpenCL C 1.2 */
__kernel void tiled_gemm_f32(
    __global const float* A,
    __global const float* B,
    __global float* C,
    const uint M,
    const uint K,
    const uint N
) {
    __local float tile_a[256];
    __local float tile_b[256];
    int p0 = 0, p1 = 0, p2 = 0, p3 = 0, p4 = 0, p5 = 0, r0 = 0, r1 = 0, r2 = 0, r3 = 0, r4 = 0, r5 = 0, r6 = 0, r7 = 0, r8 = 0, r9 = 0, r10 = 0, r11 = 0, r12 = 0, r13 = 0, r14 = 0, r15 = 0, r16 = 0, r17 = 0, r18 = 0, r19 = 0, r20 = 0, r21 = 0, r22 = 0, r23 = 0, r24 = 0, r25 = 0;
    float f0 = 0.0f, f1 = 0.0f, f2 = 0.0f, f3 = 0.0f, f4 = 0.0f, f5 = 0.0f, f6 = 0.0f, f7 = 0.0f, f8 = 0.0f, f9 = 0.0f;
    r1 = M;
    r2 = K;
    r3 = N;
    r4 = ((int)get_group_id(0));
    r5 = ((int)get_group_id(1));
    r6 = ((int)get_local_id(0));
    r7 = ((int)get_local_id(1));
    r8 = ((int)get_local_size(0));
    r9 = ((int)get_local_size(1));
    r10 = (r4) * (r8) + (r6);
    r11 = (r5) * (r9) + (r7);
    r12 = (r7) * (16) + (r6);
    f1 = 0.0f;
    r13 = 0;
L_L_TILE_LOOP: ;
    p1 = ((r13) >= (r2)) ? 1 : 0;
    if (p1) goto L_L_TILE_DONE;
    r14 = (r13) + (r6);
    p2 = ((r11) < (r1)) ? 1 : 0;
    p3 = ((r14) < (r2)) ? 1 : 0;
    p2 = (p2) & (p3);
    f2 = 0.0f;
    if (p2) r15 = (r11) * (r2) + (r14);
    if (p2) f2 = A[(size_t)(r15)];
    r16 = (r12) * (4);
    tile_a[(r12)] = f2;
    r17 = (r13) + (r7);
    p4 = ((r17) < (r2)) ? 1 : 0;
    p5 = ((r10) < (r3)) ? 1 : 0;
    p4 = (p4) & (p5);
    f3 = 0.0f;
    if (p4) r18 = (r17) * (r3) + (r10);
    if (p4) f3 = B[(size_t)(r18)];
    tile_b[(r12)] = f3;
    barrier(CLK_LOCAL_MEM_FENCE);
    r19 = 0;
L_L_INNER_K: ;
    p2 = ((r19) >= (16)) ? 1 : 0;
    if (p2) goto L_L_INNER_DONE;
    r20 = (r7) * (16) + (r19);
    r21 = (r20) * (4);
    f4 = tile_a[(r20)];
    r22 = (r19) * (16) + (r6);
    r23 = (r22) * (4);
    f5 = tile_b[(r22)];
    f1 = fma(f4, f5, f1);
    r19 = (r19) + (1);
    goto L_L_INNER_K;
L_L_INNER_DONE: ;
    barrier(CLK_LOCAL_MEM_FENCE);
    r13 = (r13) + (16);
    goto L_L_TILE_LOOP;
L_L_TILE_DONE: ;
    p2 = ((r11) < (r1)) ? 1 : 0;
    p3 = ((r10) < (r3)) ? 1 : 0;
    p2 = (p2) & (p3);
    if (!p2) goto L_L_EXIT;
    r24 = (r11) * (r3) + (r10);
    C[(size_t)(r24)] = f1;
L_L_EXIT: ;
    return;
}
