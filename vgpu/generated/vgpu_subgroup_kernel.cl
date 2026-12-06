/* Synthesized by Project LEO VGPU (OpenCL C Subgroup Kernel for Intel Gen12 Xe-LP) */
#ifdef cl_khr_subgroup_non_uniform_arithmetic
#pragma OPENCL EXTENSION cl_khr_subgroup_non_uniform_arithmetic : enable
#endif
#ifdef cl_khr_subgroup_shuffle
#pragma OPENCL EXTENSION cl_khr_subgroup_shuffle : enable
#endif
#ifdef cl_intel_subgroups
#pragma OPENCL EXTENSION cl_intel_subgroups : enable
#endif

__kernel void vgpu_subgroup_gemv_f32(
    __global const float* W,
    __global const float* x,
    __global float* y,
    const uint M,
    const uint K
) {
    uint row = get_group_id(0);
    if (row >= M) return;
    uint lid = get_local_id(0);
    uint lsz = get_local_size(0);
    float acc = 0.0f;
    __global const float* w_row = W + ((ulong)row * (ulong)K);
    for (uint k = lid; k < K; k += lsz) {
        acc += w_row[k] * x[k];
    }
    uint sg_id = get_sub_group_id();
    uint sg_lid = get_sub_group_local_id();
    float sg_sum = sub_group_reduce_add(acc);
    __local float partials[32];
    if (sg_lid == 0 && sg_id < 32U) {
        partials[sg_id] = sg_sum;
    }
    barrier(CLK_LOCAL_MEM_FENCE);
    uint n_sg = get_num_sub_groups();
    if (n_sg > 32U) n_sg = 32U;
    if (lid == 0) {
        float total = 0.0f;
        for (uint s = 0; s < n_sg; ++s) {
            total += partials[s];
        }
        y[row] = total;
    }
}

__kernel void vgpu_subgroup_butterfly_f32(
    __global const float* x,
    __global float* out,
    const uint N
) {
    uint gid = get_global_id(0);
    if (gid >= N) return;
    float v = x[gid];
    float partner = sub_group_shuffle_xor(v, 1U);
    float sg_sum = sub_group_reduce_add(v);
    out[gid] = partner + sg_sum;
}
