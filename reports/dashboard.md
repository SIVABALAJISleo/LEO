# Project LEO Measured Performance Dashboard

Active focus metric: `latency` (all figures backed by `BENCH_*` IDs in `reports/benchmark_registry.json`).

## Claimed vs. Measured & Boundary Ledger

| Bench ID | Layer | Workload | Focus Value | Speedup | Peak RAM (MB) | Energy (J, Source) | Accuracy | Status |
|---|---|---|---|---:|---:|---|---|---|
| `BENCH_L0_STREAM_ROOFLINE` | Layer_0_Roofline | stream_triad_and_fp32_fp64_peak | 0.421 ms (p95 0.459 ms) | 1.00x | 471.9 | 0.01895 J (estimated_tdp) | EXACT_REFERENCE | PASS |
| `BENCH_L2_SPARSE_CSR` | Layer_2_Complexity | complexity_sparse_csr_2048 | 0.242 ms (p95 0.267 ms) | 4.64x | 471.9 | 0.01090 J (estimated_tdp) | REL_ERR_1.35e-07 | PASS |
| `BENCH_L2_LOWRANK_SVD` | Layer_2_Complexity | complexity_lowrank_svd_1024_r16 | 0.029 ms (p95 0.032 ms) | 12.95x | 471.9 | 0.00130 J (estimated_tdp) | REL_ERR_3.93e-07 | PASS |
| `BENCH_L3_7B_PACKED_FIT` | Layer_3_Compression | llama_7b_packed_sub1bit_bitcos_fit | 1402.733 ms (p95 1472.870 ms) | 24.75x | 555.8 | 378.73800 J (estimated_tdp) | ZERO_DENSE_MAT_fit | PASS |
| `BENCH_L4_KS_1_FUSED_RMSNORM_QUANT_I8` | Layer_4_KernelSynth | kernelsynth_fused_rmsnorm_quant_i8 | 0.541 ms (p95 0.969 ms) | 9.04x | 471.9 | 0.02436 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_L4_KS_2_FUSED_RELU2_SPARSE_GATE` | Layer_4_KernelSynth | kernelsynth_fused_relu2_sparse_gate | 0.227 ms (p95 0.239 ms) | 11.64x | 471.9 | 0.01020 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_L4_KS_3_FUSED_Q4_GEMV` | Layer_4_KernelSynth | kernelsynth_fused_q4_gemv | 0.713 ms (p95 0.752 ms) | 15.88x | 471.9 | 0.03210 J (estimated_tdp) | REL_L2_2.43e-07 | PASS |
| `BENCH_L5_OZAKI_FP64_VIA_FP32` | Layer_5_Precision | ozaki_6slice_fp64_kappa_1e6 | 1.830 ms (p95 1.922 ms) | 1.00x | 471.9 | 0.08235 J (estimated_tdp) | REL_L2_7.39e-16 | PASS |
| `BENCH_L5_VPMADDUBSW_BF16` | Layer_5_Precision | ozaki_int8_vpmaddubsw_bf16 | 1.174 ms (p95 1.291 ms) | 66.73x | 471.9 | 0.05282 J (estimated_tdp) | REL_L2_1.05e-02 | PASS |
| `BENCH_L6_OVERBUDGET_192MB` | Layer_6_Orchestration | mmap_prefetch_192mb_under_64mb | 7.477 ms (p95 8.895 ms) | 0.94x | 64.0 | 0.33647 J (estimated_tdp) | EXACT_0_ABS_ERR | PASS |
| `BENCH_PILLAR_A_ZEROBIT_85PCT` | Pillar_A_ZeroBit | zerobit_4096_85pct_sparse_vpsuhfb | 0.341 ms (p95 0.375 ms) | 5.64x | 4.0 | 0.01534 J (estimated_tdp) | EXACT_0_INT_ERR | PASS |
| `BENCH_PILLAR_D_PTX_1_AXPY_F32` | Pillar_D_PTX_Lifter | ptx_lifted_AXPY_ELEMENTWISE_F32 | 0.588 ms (p95 0.647 ms) | 7.39x | 471.9 | 0.02646 J (estimated_tdp) | REL_L2_4.12e-08 | PASS |
| `BENCH_PILLAR_D_PTX_2_GEMV_F32` | Pillar_D_PTX_Lifter | ptx_lifted_GEMV_REDUCTION_F32 | 0.884 ms (p95 0.972 ms) | 0.31x | 471.9 | 0.03978 J (estimated_tdp) | REL_L2_6.49e-07 | PASS |
| `BENCH_PILLAR_D_PTX_3_IEEE_PRECISION_CONTROL_F32` | Pillar_D_PTX_Lifter | ptx_lifted_IEEE_PRECISION_CONTROL_F32 | 3.162 ms (p95 3.478 ms) | 0.04x | 471.9 | 0.14229 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_PILLAR_D_PTX_4_OZAKI_AXPY_F64` | Pillar_D_PTX_Lifter | ptx_lifted_OZAKI_FP64_EMULATED | 0.065 ms (p95 0.072 ms) | 3.47x | 471.9 | 0.00293 J (estimated_tdp) | REL_L2_7.27e-17 | PASS |
| `BENCH_PILLAR_D_PTX_5_REDUCE_SUM_F32` | Pillar_D_PTX_Lifter | ptx_lifted_REDUCTION_F32 | 0.483 ms (p95 0.531 ms) | 1.16x | 471.9 | 0.02174 J (estimated_tdp) | REL_L2_3.11e-07 | PASS |
| `BENCH_PILLAR_D_PTX_6_RELU2_GATE_F32` | Pillar_D_PTX_Lifter | ptx_lifted_FUSED_RELU2_GATE_F32 | 3.317 ms (p95 3.649 ms) | 2.20x | 471.9 | 0.14927 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_PILLAR_D_PTX_7_STENCIL2D_F32` | Pillar_D_PTX_Lifter | ptx_lifted_STENCIL_2D_F32 | 0.574 ms (p95 0.631 ms) | 10.99x | 471.9 | 0.02583 J (estimated_tdp) | REL_L2_2.71e-08 | PASS |
| `BENCH_PILLAR_D_PTX_8_STENCIL_F32` | Pillar_D_PTX_Lifter | ptx_lifted_STENCIL_1D_F32 | 0.690 ms (p95 0.759 ms) | 9.64x | 471.9 | 0.03105 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_PILLAR_D_PTX_9_TILED_GEMM_F32` | Pillar_D_PTX_Lifter | ptx_lifted_TILED_GEMM_SHARED_F32 | 42.161 ms (p95 46.377 ms) | 0.06x | 471.9 | 1.89725 J (estimated_tdp) | REL_L2_1.48e-07 | PASS |
| `BENCH_MEDIA_QSV_H264_4K` | Media_Intel_QSV | media_4k_h264_qsv | 1880.410 ms (p95 1974.431 ms) | 0.75x | 471.9 | 84.61827 J (estimated_tdp) | PSNR_42.23dB_SSIM_0.9960 | PASS |
| `BENCH_MEDIA_QSV_HEVC_4K` | Media_Intel_QSV | media_4k_hevc_qsv | 1885.000 ms (p95 1979.250 ms) | 1.68x | 471.9 | 84.82499 J (estimated_tdp) | PSNR_42.06dB_SSIM_0.9962 | PASS |
| `BENCH_RENDER_EMBREE_DENOISED_4SPP` | Render_CPU_BVH_OIDN | sah_bvh_4spp_atrous_oidn | 604.660 ms (p95 634.893 ms) | 4.83x | 471.9 | 27.20974 J (estimated_tdp) | PSNR_34.59dB_SSIM_0.9273 | PASS |
| `BENCH_RENDER_EMBREE_TEMPORAL_DELTA_4SPP` | Render_CPU_BVH_OIDN | sah_bvh_4spp_temporal_tile_reuse | 577.960 ms (p95 606.858 ms) | 5.05x | 471.9 | 26.00805 J (estimated_tdp) | PSNR_33.11dB_SSIM_0.9131 | PASS |
| `BENCH_RENDER_CERTIFIED_RAY_PRUNE` | Render_CPU_BVH_OIDN | sah_bvh_16spp_certified_prune | 776.690 ms (p95 815.525 ms) | 1.02x | 471.9 | 34.95105 J (estimated_tdp) | PSNR_50.12dB_PRUNE_9.51% | PASS |
| `BENCH_RENDER_TETRA_CAGE_BVH_32K` | Render_CPU_BVH_OIDN | deformable_tetra_cage_bvh_32768_tris | 0.910 ms (p95 0.956 ms) | 7.45x | 471.9 | 0.04095 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_RENDER_NVME_STREAM_32M` | Render_CPU_BVH_OIDN | out_of_core_nvme_scene_32mb_in_4mb_ring | 25.740 ms (p95 27.027 ms) | 8.00x | 4.0 | 1.15830 J (estimated_tdp) | SHA256_BYTE_IDENTICAL | PASS |
| `BENCH_API_ROUTER_UNIFIED_6LIBS` | Pillar_D_API_Router | cublas_cudnn_nvenc_optix_physx_local_routing | 1834.056 ms (p95 1925.759 ms) | 1.00x | 471.9 | 82.53252 J (estimated_tdp) | 6_OF_6_ROUTES_VERIFIED | PASS |
| `BENCH_P4_INCOMPRESSIBLE_SPLIT` | Parity4_Boundary_Audit | sha256_64mb_and_chaotic_boundary | 59.060 ms (p95 62.013 ms) | 1.00x | 64.0 | 2.65770 J (estimated_tdp) | 0PCT_PRUNABLE_AVALANCHE | PASS |
| `BENCH_PILLAR_C_LEO_IN_C_159M` | Pillar_C_LEO_in_C | leo_in_c_159m_out_of_core_16m | 209.690 ms (p95 220.174 ms) | 2.05x | 21.1 | 9.43605 J (estimated_tdp) | SHA256_BYTE_IDENTICAL | PASS |
| `BENCH_PILLAR_E2_FORMAL_PROOFS` | Pillar_E2_Formal_Verifier | z3_smt_nlsat_zerobit_vpmaddubsw_bitplane | 1.000 ms (p95 1.000 ms) | 1.00x | 471.9 | 0.04500 J (estimated_tdp) | Z3_UNSAT_3_OF_3_PROVED | PASS |
| `BENCH_PILLAR_G_RES_1_PRECISION` | Pillar_G_Reservoir | reservoir_precision_vs_bandwidth_int8_fp16 | 2.701 ms (p95 4.153 ms) | 1.47x | 471.9 | 0.12153 J (estimated_tdp) | TOPK_ERR_0_RELU_0_PRUNE_99.969% | PASS |
| `BENCH_PILLAR_G_RES_2_CAPACITY` | Pillar_G_Reservoir | reservoir_capacity_192mb_ecore_nvme_48mb | 7.696 ms (p95 11.768 ms) | 4.00x | 48.0 | 0.34633 J (estimated_tdp) | SHA256_BYTE_IDENTICAL | PASS |
| `BENCH_PILLAR_G_RES_3_FRESHNESS` | Pillar_G_Reservoir | reservoir_freshness_delta_membrane_8steps | 0.677 ms (p95 0.711 ms) | 3.68x | 4.0 | 0.03047 J (estimated_tdp) | EXACT_0_INT_ERR_SHA256 | PASS |
| `BENCH_PILLAR_G_RES_4_BUS_GATE` | Pillar_G_Reservoir | reservoir_bus_contention_pcore_ecore_igpu_gate | 1.018 ms (p95 1.069 ms) | 1.00x | 471.9 | 0.04580 J (estimated_tdp) | EXACT_0_INT_ERR | PASS |
| `BENCH_MEDIA_QSV_HEVC_120F` | Media_Intel_QSV | media_1080p_120f_hevc_qsv | 2265.590 ms (p95 2378.870 ms) | 2.27x | 471.9 | 101.95137 J (estimated_tdp) | PSNR_41.14dB_SSIM_0.9944 | PASS |
| `BENCH_VGPU_TWO_TIER_DISPATCH` | LEO_VGPU_Two_Tier | vgpu_two_tier_7_subsystems_gate | 1522.064 ms (p95 1598.167 ms) | 20.73x | 471.9 | 68.49274 J (estimated_tdp) | 7_TIER1_3_TIER2_7_SUBSYSTEMS | PASS |
| `BENCH_VGPU_SUBGROUP_KERNEL` | LEO_VGPU_Subgroups | vgpu_level_zero_spirv_opencl_subgroups | 0.036 ms (p95 0.037 ms) | 5.26x | 471.9 | 0.00160 J (estimated_tdp) | GEMV_REL_2.26e-07_SPV_MAX_0.0e+00_SG16 | PASS |
