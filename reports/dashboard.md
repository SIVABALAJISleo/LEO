# Project LEO Measured Performance Dashboard

Active focus metric: `latency` (all figures backed by `BENCH_*` IDs in `reports/benchmark_registry.json`).

## Claimed vs. Measured & Boundary Ledger

| Bench ID | Layer | Workload | Focus Value | Speedup | Peak RAM (MB) | Energy (J, Source) | Accuracy | Status |
|---|---|---|---|---:|---:|---|---|---|
| `BENCH_L0_STREAM_ROOFLINE` | Layer_0_Roofline | stream_triad_and_fp32_fp64_peak | 0.475 ms (p95 0.828 ms) | 1.00x | 119.7 | 0.02136 J (estimated_tdp) | EXACT_REFERENCE | PASS |
| `BENCH_L2_SPARSE_CSR` | Layer_2_Complexity | complexity_sparse_csr_2048 | 0.187 ms (p95 0.205 ms) | 5.17x | 119.7 | 0.00840 J (estimated_tdp) | REL_ERR_1.35e-07 | PASS |
| `BENCH_L2_LOWRANK_SVD` | Layer_2_Complexity | complexity_lowrank_svd_1024_r16 | 0.028 ms (p95 0.030 ms) | 11.55x | 119.7 | 0.00124 J (estimated_tdp) | REL_ERR_3.93e-07 | PASS |
| `BENCH_L3_7B_PACKED_FIT` | Layer_3_Compression | llama_7b_packed_sub1bit_bitcos_fit | 3740.102 ms (p95 3927.107 ms) | 24.75x | 555.8 | 1009.82745 J (estimated_tdp) | ZERO_DENSE_MAT_fit | PASS |
| `BENCH_L4_KS_1_FUSED_RMSNORM_QUANT_I8` | Layer_4_KernelSynth | kernelsynth_fused_rmsnorm_quant_i8 | 1.665 ms (p95 5.748 ms) | 3.62x | 119.7 | 0.07492 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_L4_KS_2_FUSED_RELU2_SPARSE_GATE` | Layer_4_KernelSynth | kernelsynth_fused_relu2_sparse_gate | 1.439 ms (p95 3.516 ms) | 2.21x | 119.7 | 0.06475 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_L4_KS_3_FUSED_Q4_GEMV` | Layer_4_KernelSynth | kernelsynth_fused_q4_gemv | 1.728 ms (p95 2.220 ms) | 10.47x | 119.7 | 0.07775 J (estimated_tdp) | REL_L2_2.43e-07 | PASS |
| `BENCH_L5_OZAKI_FP64_VIA_FP32` | Layer_5_Precision | ozaki_6slice_fp64_kappa_1e6 | 1.311 ms (p95 1.377 ms) | 1.00x | 119.7 | 0.05899 J (estimated_tdp) | REL_L2_7.39e-16 | PASS |
| `BENCH_L5_VPMADDUBSW_BF16` | Layer_5_Precision | ozaki_int8_vpmaddubsw_bf16 | 1.336 ms (p95 1.470 ms) | 51.74x | 119.7 | 0.06012 J (estimated_tdp) | REL_L2_1.05e-02 | PASS |
| `BENCH_L6_OVERBUDGET_192MB` | Layer_6_Orchestration | mmap_prefetch_192mb_under_64mb | 8.030 ms (p95 10.204 ms) | 0.96x | 64.0 | 0.36135 J (estimated_tdp) | EXACT_0_ABS_ERR | PASS |
| `BENCH_PILLAR_A_ZEROBIT_85PCT` | Pillar_A_ZeroBit | zerobit_4096_85pct_sparse_vpsuhfb | 0.205 ms (p95 0.226 ms) | 10.06x | 4.0 | 0.00923 J (estimated_tdp) | EXACT_0_INT_ERR | PASS |
| `BENCH_PILLAR_D_PTX_1_AXPY_F32` | Pillar_D_PTX_Lifter | ptx_lifted_AXPY_ELEMENTWISE_F32 | 0.609 ms (p95 0.670 ms) | 10.12x | 119.7 | 0.02740 J (estimated_tdp) | REL_L2_4.12e-08 | PASS |
| `BENCH_PILLAR_D_PTX_2_GEMV_F32` | Pillar_D_PTX_Lifter | ptx_lifted_GEMV_REDUCTION_F32 | 0.631 ms (p95 0.694 ms) | 0.48x | 119.7 | 0.02840 J (estimated_tdp) | REL_L2_6.49e-07 | PASS |
| `BENCH_PILLAR_D_PTX_3_IEEE_PRECISION_CONTROL_F32` | Pillar_D_PTX_Lifter | ptx_lifted_IEEE_PRECISION_CONTROL_F32 | 1.136 ms (p95 1.250 ms) | 0.08x | 119.7 | 0.05112 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_PILLAR_D_PTX_4_OZAKI_AXPY_F64` | Pillar_D_PTX_Lifter | ptx_lifted_OZAKI_FP64_EMULATED | 0.062 ms (p95 0.068 ms) | 2.53x | 119.7 | 0.00279 J (estimated_tdp) | REL_L2_7.27e-17 | PASS |
| `BENCH_PILLAR_D_PTX_5_REDUCE_SUM_F32` | Pillar_D_PTX_Lifter | ptx_lifted_REDUCTION_F32 | 16.273 ms (p95 17.900 ms) | 0.07x | 119.7 | 0.73228 J (estimated_tdp) | REL_L2_3.11e-07 | PASS |
| `BENCH_PILLAR_D_PTX_6_RELU2_GATE_F32` | Pillar_D_PTX_Lifter | ptx_lifted_FUSED_RELU2_GATE_F32 | 19.258 ms (p95 21.184 ms) | 0.90x | 119.7 | 0.86661 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_PILLAR_D_PTX_7_STENCIL2D_F32` | Pillar_D_PTX_Lifter | ptx_lifted_STENCIL_2D_F32 | 25.174 ms (p95 27.691 ms) | 0.43x | 119.7 | 1.13283 J (estimated_tdp) | REL_L2_2.71e-08 | PASS |
| `BENCH_PILLAR_D_PTX_8_STENCIL_F32` | Pillar_D_PTX_Lifter | ptx_lifted_STENCIL_1D_F32 | 22.637 ms (p95 24.901 ms) | 0.53x | 119.7 | 1.01866 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_PILLAR_D_PTX_9_TILED_GEMM_F32` | Pillar_D_PTX_Lifter | ptx_lifted_TILED_GEMM_SHARED_F32 | 46.572 ms (p95 51.229 ms) | 0.02x | 119.7 | 2.09574 J (estimated_tdp) | REL_L2_1.48e-07 | PASS |
| `BENCH_MEDIA_QSV_H264_4K` | Media_Intel_QSV | media_4k_h264_qsv | 1880.410 ms (p95 1974.431 ms) | 0.75x | 119.7 | 84.61827 J (estimated_tdp) | PSNR_42.23dB_SSIM_0.9960 | PASS |
| `BENCH_MEDIA_QSV_HEVC_4K` | Media_Intel_QSV | media_4k_hevc_qsv | 1885.000 ms (p95 1979.250 ms) | 1.68x | 119.7 | 84.82499 J (estimated_tdp) | PSNR_42.06dB_SSIM_0.9962 | PASS |
| `BENCH_RENDER_EMBREE_DENOISED_4SPP` | Render_CPU_BVH_OIDN | sah_bvh_4spp_atrous_oidn | 1108.050 ms (p95 1163.453 ms) | 2.80x | 119.7 | 49.86216 J (estimated_tdp) | PSNR_34.59dB_SSIM_0.9273 | PASS |
| `BENCH_RENDER_EMBREE_TEMPORAL_DELTA_4SPP` | Render_CPU_BVH_OIDN | sah_bvh_4spp_temporal_tile_reuse | 1059.920 ms (p95 1112.916 ms) | 2.93x | 119.7 | 47.69621 J (estimated_tdp) | PSNR_33.11dB_SSIM_0.9131 | PASS |
| `BENCH_RENDER_CERTIFIED_RAY_PRUNE` | Render_CPU_BVH_OIDN | sah_bvh_16spp_certified_prune | 2076.980 ms (p95 2180.829 ms) | 0.99x | 119.7 | 93.46410 J (estimated_tdp) | PSNR_50.12dB_PRUNE_9.51% | PASS |
| `BENCH_RENDER_TETRA_CAGE_BVH_32K` | Render_CPU_BVH_OIDN | deformable_tetra_cage_bvh_32768_tris | 1.760 ms (p95 1.848 ms) | 7.26x | 119.7 | 0.07920 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_RENDER_NVME_STREAM_32M` | Render_CPU_BVH_OIDN | out_of_core_nvme_scene_32mb_in_4mb_ring | 59.960 ms (p95 62.958 ms) | 8.00x | 4.0 | 2.69820 J (estimated_tdp) | SHA256_BYTE_IDENTICAL | PASS |
| `BENCH_API_ROUTER_UNIFIED_6LIBS` | Pillar_D_API_Router | cublas_cudnn_nvenc_optix_physx_local_routing | 1331.912 ms (p95 1398.508 ms) | 1.00x | 119.7 | 59.93604 J (estimated_tdp) | 6_OF_6_ROUTES_VERIFIED | PASS |
| `BENCH_P4_INCOMPRESSIBLE_SPLIT` | Parity4_Boundary_Audit | sha256_64mb_and_chaotic_boundary | 71.550 ms (p95 75.127 ms) | 1.00x | 64.0 | 3.21975 J (estimated_tdp) | 0PCT_PRUNABLE_AVALANCHE | PASS |
| `BENCH_PILLAR_C_LEO_IN_C_159M` | Pillar_C_LEO_in_C | leo_in_c_159m_out_of_core_16m | 248.970 ms (p95 261.418 ms) | 2.48x | 21.1 | 11.20365 J (estimated_tdp) | SHA256_BYTE_IDENTICAL | PASS |
| `BENCH_PILLAR_E2_FORMAL_PROOFS` | Pillar_E2_Formal_Verifier | z3_smt_nlsat_zerobit_vpmaddubsw_bitplane | 1.000 ms (p95 1.000 ms) | 1.00x | 119.7 | 0.04500 J (estimated_tdp) | Z3_UNSAT_5_OF_5_PROVED | PASS |
| `BENCH_PILLAR_G_RES_1_PRECISION` | Pillar_G_Reservoir | reservoir_precision_vs_bandwidth_int8_fp16 | 2.647 ms (p95 3.714 ms) | 1.47x | 119.7 | 0.11914 J (estimated_tdp) | TOPK_ERR_0_RELU_0_PRUNE_99.969% | PASS |
| `BENCH_PILLAR_G_RES_2_CAPACITY` | Pillar_G_Reservoir | reservoir_capacity_192mb_ecore_nvme_48mb | 10.105 ms (p95 12.656 ms) | 4.00x | 48.0 | 0.45474 J (estimated_tdp) | SHA256_BYTE_IDENTICAL | PASS |
| `BENCH_PILLAR_G_RES_3_FRESHNESS` | Pillar_G_Reservoir | reservoir_freshness_delta_membrane_8steps | 0.609 ms (p95 0.639 ms) | 5.37x | 4.0 | 0.02740 J (estimated_tdp) | EXACT_0_INT_ERR_SHA256 | PASS |
| `BENCH_PILLAR_G_RES_4_BUS_GATE` | Pillar_G_Reservoir | reservoir_bus_contention_pcore_ecore_igpu_gate | 1.169 ms (p95 1.227 ms) | 1.00x | 119.7 | 0.05260 J (estimated_tdp) | EXACT_0_INT_ERR | PASS |
| `BENCH_MEDIA_QSV_HEVC_120F` | Media_Intel_QSV | media_1080p_120f_hevc_qsv | 13448.690 ms (p95 14121.125 ms) | 2.20x | 119.7 | 605.19101 J (estimated_tdp) | PSNR_41.14dB_SSIM_0.9944 | PASS |
| `BENCH_VGPU_TWO_TIER_DISPATCH` | LEO_VGPU_Two_Tier | vgpu_two_tier_7_subsystems_gate | 2168.725 ms (p95 2277.161 ms) | 60.69x | 119.7 | 97.59258 J (estimated_tdp) | 7_TIER1_3_TIER2_7_SUBSYSTEMS | PASS |
| `BENCH_VGPU_SUBGROUP_KERNEL` | LEO_VGPU_Subgroups | vgpu_level_zero_spirv_opencl_subgroups | 0.034 ms (p95 0.036 ms) | 9.75x | 119.7 | 0.00154 J (estimated_tdp) | GEMV_REL_2.26e-07_SPV_MAX_0.0e+00_SG16 | PASS |
