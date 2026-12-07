# Project LEO Measured Performance Dashboard

Active focus metric: `latency` (all figures backed by `BENCH_*` IDs in `reports/benchmark_registry.json`).

## Claimed vs. Measured & Boundary Ledger

| Bench ID | Layer | Workload | Focus Value | Speedup | Peak RAM (MB) | Energy (J, Source) | Accuracy | Status |
|---|---|---|---|---:|---:|---|---|---|
| `BENCH_L0_STREAM_ROOFLINE` | Layer_0_Roofline | stream_triad_and_fp32_fp64_peak | 0.418 ms (p95 0.596 ms) | 1.00x | 119.5 | 0.01880 J (estimated_tdp) | EXACT_REFERENCE | PASS |
| `BENCH_L2_SPARSE_CSR` | Layer_2_Complexity | complexity_sparse_csr_2048 | 0.467 ms (p95 0.514 ms) | 2.62x | 119.5 | 0.02101 J (estimated_tdp) | REL_ERR_1.35e-07 | PASS |
| `BENCH_L2_LOWRANK_SVD` | Layer_2_Complexity | complexity_lowrank_svd_1024_r16 | 0.030 ms (p95 0.033 ms) | 10.83x | 119.5 | 0.00134 J (estimated_tdp) | REL_ERR_3.93e-07 | PASS |
| `BENCH_L3_7B_PACKED_FIT` | Layer_3_Compression | llama_7b_packed_sub1bit_bitcos_fit | 1668.405 ms (p95 1751.825 ms) | 24.75x | 555.8 | 450.46935 J (estimated_tdp) | ZERO_DENSE_MAT_fit | PASS |
| `BENCH_L4_KS_1_FUSED_RMSNORM_QUANT_I8` | Layer_4_KernelSynth | kernelsynth_fused_rmsnorm_quant_i8 | 0.600 ms (p95 0.672 ms) | 9.14x | 119.5 | 0.02699 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_L4_KS_2_FUSED_RELU2_SPARSE_GATE` | Layer_4_KernelSynth | kernelsynth_fused_relu2_sparse_gate | 1.732 ms (p95 3.828 ms) | 2.13x | 119.5 | 0.07795 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_L4_KS_3_FUSED_Q4_GEMV` | Layer_4_KernelSynth | kernelsynth_fused_q4_gemv | 1.124 ms (p95 1.360 ms) | 10.47x | 119.5 | 0.05058 J (estimated_tdp) | REL_L2_2.43e-07 | PASS |
| `BENCH_L5_OZAKI_FP64_VIA_FP32` | Layer_5_Precision | ozaki_6slice_fp64_kappa_1e6 | 1.790 ms (p95 1.880 ms) | 1.00x | 119.5 | 0.08055 J (estimated_tdp) | REL_L2_7.39e-16 | PASS |
| `BENCH_L5_VPMADDUBSW_BF16` | Layer_5_Precision | ozaki_int8_vpmaddubsw_bf16 | 1.047 ms (p95 1.151 ms) | 79.67x | 119.5 | 0.04710 J (estimated_tdp) | REL_L2_1.05e-02 | PASS |
| `BENCH_L6_OVERBUDGET_192MB` | Layer_6_Orchestration | mmap_prefetch_192mb_under_64mb | 6.999 ms (p95 7.676 ms) | 0.97x | 64.0 | 0.31495 J (estimated_tdp) | EXACT_0_ABS_ERR | PASS |
| `BENCH_PILLAR_A_ZEROBIT_85PCT` | Pillar_A_ZeroBit | zerobit_4096_85pct_sparse_vpsuhfb | 0.303 ms (p95 0.333 ms) | 6.82x | 4.0 | 0.01363 J (estimated_tdp) | EXACT_0_INT_ERR | PASS |
| `BENCH_PILLAR_D_PTX_1_AXPY_F32` | Pillar_D_PTX_Lifter | ptx_lifted_AXPY_ELEMENTWISE_F32 | 1.045 ms (p95 1.149 ms) | 4.15x | 119.5 | 0.04702 J (estimated_tdp) | REL_L2_4.12e-08 | PASS |
| `BENCH_PILLAR_D_PTX_2_GEMV_F32` | Pillar_D_PTX_Lifter | ptx_lifted_GEMV_REDUCTION_F32 | 1.459 ms (p95 1.605 ms) | 0.11x | 119.5 | 0.06566 J (estimated_tdp) | REL_L2_6.49e-07 | PASS |
| `BENCH_PILLAR_D_PTX_3_IEEE_PRECISION_CONTROL_F32` | Pillar_D_PTX_Lifter | ptx_lifted_IEEE_PRECISION_CONTROL_F32 | 0.231 ms (p95 0.254 ms) | 0.25x | 119.5 | 0.01039 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_PILLAR_D_PTX_4_OZAKI_AXPY_F64` | Pillar_D_PTX_Lifter | ptx_lifted_OZAKI_FP64_EMULATED | 0.030 ms (p95 0.033 ms) | 4.48x | 119.5 | 0.00135 J (estimated_tdp) | REL_L2_7.27e-17 | PASS |
| `BENCH_PILLAR_D_PTX_5_REDUCE_SUM_F32` | Pillar_D_PTX_Lifter | ptx_lifted_REDUCTION_F32 | 3.585 ms (p95 3.944 ms) | 0.18x | 119.5 | 0.16132 J (estimated_tdp) | REL_L2_3.11e-07 | PASS |
| `BENCH_PILLAR_D_PTX_6_RELU2_GATE_F32` | Pillar_D_PTX_Lifter | ptx_lifted_FUSED_RELU2_GATE_F32 | 2.032 ms (p95 2.235 ms) | 2.41x | 119.5 | 0.09144 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_PILLAR_D_PTX_7_STENCIL2D_F32` | Pillar_D_PTX_Lifter | ptx_lifted_STENCIL_2D_F32 | 0.788 ms (p95 0.867 ms) | 6.36x | 119.5 | 0.03546 J (estimated_tdp) | REL_L2_2.71e-08 | PASS |
| `BENCH_PILLAR_D_PTX_8_STENCIL_F32` | Pillar_D_PTX_Lifter | ptx_lifted_STENCIL_1D_F32 | 1.609 ms (p95 1.770 ms) | 3.77x | 119.5 | 0.07240 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_PILLAR_D_PTX_9_TILED_GEMM_F32` | Pillar_D_PTX_Lifter | ptx_lifted_TILED_GEMM_SHARED_F32 | 19.698 ms (p95 21.668 ms) | 0.02x | 119.5 | 0.88641 J (estimated_tdp) | REL_L2_1.48e-07 | PASS |
| `BENCH_MEDIA_QSV_H264_4K` | Media_Intel_QSV | media_4k_h264_qsv | 1880.410 ms (p95 1974.431 ms) | 0.75x | 119.5 | 84.61827 J (estimated_tdp) | PSNR_42.23dB_SSIM_0.9960 | PASS |
| `BENCH_MEDIA_QSV_HEVC_4K` | Media_Intel_QSV | media_4k_hevc_qsv | 1885.000 ms (p95 1979.250 ms) | 1.68x | 119.5 | 84.82499 J (estimated_tdp) | PSNR_42.06dB_SSIM_0.9962 | PASS |
| `BENCH_RENDER_EMBREE_DENOISED_4SPP` | Render_CPU_BVH_OIDN | sah_bvh_4spp_atrous_oidn | 794.670 ms (p95 834.404 ms) | 4.06x | 119.5 | 35.76005 J (estimated_tdp) | PSNR_34.59dB_SSIM_0.9273 | PASS |
| `BENCH_RENDER_EMBREE_TEMPORAL_DELTA_4SPP` | Render_CPU_BVH_OIDN | sah_bvh_4spp_temporal_tile_reuse | 712.420 ms (p95 748.041 ms) | 4.53x | 119.5 | 32.05895 J (estimated_tdp) | PSNR_33.11dB_SSIM_0.9131 | PASS |
| `BENCH_RENDER_CERTIFIED_RAY_PRUNE` | Render_CPU_BVH_OIDN | sah_bvh_16spp_certified_prune | 1296.420 ms (p95 1361.241 ms) | 0.92x | 119.5 | 58.33890 J (estimated_tdp) | PSNR_50.12dB_PRUNE_9.51% | PASS |
| `BENCH_RENDER_TETRA_CAGE_BVH_32K` | Render_CPU_BVH_OIDN | deformable_tetra_cage_bvh_32768_tris | 1.360 ms (p95 1.428 ms) | 8.82x | 119.5 | 0.06120 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_RENDER_NVME_STREAM_32M` | Render_CPU_BVH_OIDN | out_of_core_nvme_scene_32mb_in_4mb_ring | 36.520 ms (p95 38.346 ms) | 8.00x | 4.0 | 1.64340 J (estimated_tdp) | SHA256_BYTE_IDENTICAL | PASS |
| `BENCH_API_ROUTER_UNIFIED_6LIBS` | Pillar_D_API_Router | cublas_cudnn_nvenc_optix_physx_local_routing | 1834.056 ms (p95 1925.759 ms) | 1.00x | 119.5 | 82.53252 J (estimated_tdp) | 6_OF_6_ROUTES_VERIFIED | PASS |
| `BENCH_P4_INCOMPRESSIBLE_SPLIT` | Parity4_Boundary_Audit | sha256_64mb_and_chaotic_boundary | 332.640 ms (p95 349.272 ms) | 1.00x | 64.0 | 14.96880 J (estimated_tdp) | 0PCT_PRUNABLE_AVALANCHE | PASS |
| `BENCH_PILLAR_C_LEO_IN_C_159M` | Pillar_C_LEO_in_C | leo_in_c_159m_out_of_core_16m | 208.690 ms (p95 219.125 ms) | 2.65x | 20.8 | 9.39105 J (estimated_tdp) | SHA256_BYTE_IDENTICAL | PASS |
| `BENCH_PILLAR_E2_FORMAL_PROOFS` | Pillar_E2_Formal_Verifier | z3_smt_nlsat_zerobit_vpmaddubsw_bitplane | 1.000 ms (p95 1.000 ms) | 1.00x | 119.5 | 0.04500 J (estimated_tdp) | Z3_UNSAT_3_OF_3_PROVED | PASS |
| `BENCH_PILLAR_G_RES_1_PRECISION` | Pillar_G_Reservoir | reservoir_precision_vs_bandwidth_int8_fp16 | 2.425 ms (p95 2.764 ms) | 1.42x | 119.5 | 0.10914 J (estimated_tdp) | TOPK_ERR_0_RELU_0_PRUNE_99.969% | PASS |
| `BENCH_PILLAR_G_RES_2_CAPACITY` | Pillar_G_Reservoir | reservoir_capacity_192mb_ecore_nvme_48mb | 6.878 ms (p95 10.358 ms) | 4.00x | 48.0 | 0.30952 J (estimated_tdp) | SHA256_BYTE_IDENTICAL | PASS |
| `BENCH_PILLAR_G_RES_3_FRESHNESS` | Pillar_G_Reservoir | reservoir_freshness_delta_membrane_8steps | 0.620 ms (p95 0.651 ms) | 4.16x | 4.0 | 0.02788 J (estimated_tdp) | EXACT_0_INT_ERR_SHA256 | PASS |
| `BENCH_PILLAR_G_RES_4_BUS_GATE` | Pillar_G_Reservoir | reservoir_bus_contention_pcore_ecore_igpu_gate | 0.741 ms (p95 0.778 ms) | 1.00x | 119.5 | 0.03334 J (estimated_tdp) | EXACT_0_INT_ERR | PASS |
| `BENCH_MEDIA_QSV_HEVC_120F` | Media_Intel_QSV | media_1080p_120f_hevc_qsv | 13448.690 ms (p95 14121.125 ms) | 2.20x | 119.5 | 605.19101 J (estimated_tdp) | PSNR_41.14dB_SSIM_0.9944 | PASS |
| `BENCH_VGPU_TWO_TIER_DISPATCH` | LEO_VGPU_Two_Tier | vgpu_two_tier_7_subsystems_gate | 1839.365 ms (p95 1931.333 ms) | 8.48x | 119.5 | 82.77133 J (estimated_tdp) | 7_TIER1_3_TIER2_7_SUBSYSTEMS | PASS |
| `BENCH_VGPU_SUBGROUP_KERNEL` | LEO_VGPU_Subgroups | vgpu_level_zero_spirv_opencl_subgroups | 0.039 ms (p95 0.041 ms) | 9.78x | 119.5 | 0.00176 J (estimated_tdp) | GEMV_REL_2.26e-07_SPV_MAX_0.0e+00_SG16 | PASS |
