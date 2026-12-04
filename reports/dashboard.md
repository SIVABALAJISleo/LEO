# Project LEO Measured Performance Dashboard

Active focus metric: `tokens_per_sec` (all figures backed by `BENCH_*` IDs in `reports/benchmark_registry.json`).

## Claimed vs. Measured & Boundary Ledger

| Bench ID | Layer | Workload | Focus Value | Speedup | Peak RAM (MB) | Energy (J, Source) | Accuracy | Status |
|---|---|---|---|---:|---:|---|---|---|
| `BENCH_L0_STREAM_ROOFLINE` | Layer_0_Roofline | stream_triad_and_fp32_fp64_peak | 2403.85 tok/s | 1.00x | 122.0 | 0.01872 J (estimated_tdp) | EXACT_REFERENCE | PASS |
| `BENCH_L2_SPARSE_CSR` | Layer_2_Complexity | complexity_sparse_csr_2048 | 5443.66 tok/s | 4.82x | 122.0 | 0.00827 J (estimated_tdp) | REL_ERR_1.35e-07 | PASS |
| `BENCH_L2_LOWRANK_SVD` | Layer_2_Complexity | complexity_lowrank_svd_1024_r16 | 29761.90 tok/s | 11.30x | 122.0 | 0.00151 J (estimated_tdp) | REL_ERR_3.92e-07 | PASS |
| `BENCH_L3_7B_PACKED_FIT` | Layer_3_Compression | llama_7b_packed_sub1bit_bitcos_fit | 0.36 tok/s | 24.75x | 555.8 | 742.86090 J (estimated_tdp) | ZERO_DENSE_MAT_fit | PASS |
| `BENCH_L4_KS_1_FUSED_RMSNORM_QUANT_I8` | Layer_4_KernelSynth | kernelsynth_fused_rmsnorm_quant_i8 | 1512.63 tok/s | 10.93x | 122.0 | 0.02975 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_L4_KS_2_FUSED_RELU2_SPARSE_GATE` | Layer_4_KernelSynth | kernelsynth_fused_relu2_sparse_gate | 213.52 tok/s | 1.45x | 122.0 | 0.21075 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_L4_KS_3_FUSED_Q4_GEMV` | Layer_4_KernelSynth | kernelsynth_fused_q4_gemv | 613.38 tok/s | 15.47x | 122.0 | 0.07336 J (estimated_tdp) | REL_L2_2.43e-07 | PASS |
| `BENCH_L5_OZAKI_FP64_VIA_FP32` | Layer_5_Precision | ozaki_6slice_fp64_kappa_1e6 | 524.66 tok/s | 1.00x | 122.0 | 0.08577 J (estimated_tdp) | REL_L2_7.39e-16 | PASS |
| `BENCH_L5_VPMADDUBSW_BF16` | Layer_5_Precision | ozaki_int8_vpmaddubsw_bf16 | 1062.36 tok/s | 83.31x | 122.0 | 0.04236 J (estimated_tdp) | REL_L2_1.05e-02 | PASS |
| `BENCH_L6_OVERBUDGET_192MB` | Layer_6_Orchestration | mmap_prefetch_192mb_under_64mb | 98.69 tok/s | 1.17x | 64.0 | 0.45598 J (estimated_tdp) | EXACT_0_ABS_ERR | PASS |
| `BENCH_PILLAR_A_ZEROBIT_85PCT` | Pillar_A_ZeroBit | zerobit_4096_85pct_sparse_vpsuhfb | 1828.15 tok/s | 5.83x | 4.0 | 0.02462 J (estimated_tdp) | EXACT_0_INT_ERR | PASS |
| `BENCH_PILLAR_D_PTX_1_AXPY_F32` | Pillar_D_PTX_Lifter | ptx_lifted_AXPY_ELEMENTWISE_F32 | 3367.00 tok/s | 11.22x | 122.0 | 0.01337 J (estimated_tdp) | REL_L2_4.12e-08 | PASS |
| `BENCH_PILLAR_D_PTX_2_GEMV_F32` | Pillar_D_PTX_Lifter | ptx_lifted_GEMV_REDUCTION_F32 | 2237.14 tok/s | 0.45x | 122.0 | 0.02012 J (estimated_tdp) | REL_L2_6.49e-07 | PASS |
| `BENCH_PILLAR_D_PTX_3_IEEE_PRECISION_CONTROL_F32` | Pillar_D_PTX_Lifter | ptx_lifted_IEEE_PRECISION_CONTROL_F32 | 6060.61 tok/s | 0.23x | 122.0 | 0.00743 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_PILLAR_D_PTX_4_OZAKI_AXPY_F64` | Pillar_D_PTX_Lifter | ptx_lifted_OZAKI_FP64_EMULATED | 33333.33 tok/s | 3.04x | 122.0 | 0.00135 J (estimated_tdp) | REL_L2_7.27e-17 | PASS |
| `BENCH_PILLAR_D_PTX_5_REDUCE_SUM_F32` | Pillar_D_PTX_Lifter | ptx_lifted_REDUCTION_F32 | 190.40 tok/s | 0.11x | 122.0 | 0.23634 J (estimated_tdp) | REL_L2_3.11e-07 | PASS |
| `BENCH_PILLAR_D_PTX_6_RELU2_GATE_F32` | Pillar_D_PTX_Lifter | ptx_lifted_FUSED_RELU2_GATE_F32 | 126.14 tok/s | 0.74x | 122.0 | 0.35676 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_PILLAR_D_PTX_7_STENCIL2D_F32` | Pillar_D_PTX_Lifter | ptx_lifted_STENCIL_2D_F32 | 3623.19 tok/s | 11.06x | 122.0 | 0.01242 J (estimated_tdp) | REL_L2_2.71e-08 | PASS |
| `BENCH_PILLAR_D_PTX_8_STENCIL_F32` | Pillar_D_PTX_Lifter | ptx_lifted_STENCIL_1D_F32 | 205.42 tok/s | 0.75x | 122.0 | 0.21906 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_PILLAR_D_PTX_9_TILED_GEMM_F32` | Pillar_D_PTX_Lifter | ptx_lifted_TILED_GEMM_SHARED_F32 | 40.30 tok/s | 0.01x | 122.0 | 1.11658 J (estimated_tdp) | REL_L2_1.40e-07 | PASS |
| `BENCH_MEDIA_QSV_H264_4K` | Media_Intel_QSV | media_4k_h264_qsv | 3.64 tok/s | 1.01x | 122.0 | 98.96487 J (estimated_tdp) | PSNR_42.23dB_SSIM_0.9960 | PASS |
| `BENCH_MEDIA_QSV_HEVC_4K` | Media_Intel_QSV | media_4k_hevc_qsv | 2.30 tok/s | 1.59x | 122.0 | 156.38471 J (estimated_tdp) | PSNR_42.06dB_SSIM_0.9962 | PASS |
| `BENCH_RENDER_EMBREE_DENOISED_4SPP` | Render_CPU_BVH_OIDN | sah_bvh_4spp_atrous_oidn | 1.65 tok/s | 4.83x | 122.0 | 27.20974 J (estimated_tdp) | PSNR_34.59dB_SSIM_0.9273 | PASS |
| `BENCH_RENDER_EMBREE_TEMPORAL_DELTA_4SPP` | Render_CPU_BVH_OIDN | sah_bvh_4spp_temporal_tile_reuse | 1.73 tok/s | 5.05x | 122.0 | 26.00805 J (estimated_tdp) | PSNR_33.11dB_SSIM_0.9131 | PASS |
| `BENCH_RENDER_CERTIFIED_RAY_PRUNE` | Render_CPU_BVH_OIDN | sah_bvh_16spp_certified_prune | 1.29 tok/s | 1.02x | 122.0 | 34.95105 J (estimated_tdp) | PSNR_50.12dB_PRUNE_9.51% | PASS |
| `BENCH_RENDER_TETRA_CAGE_BVH_32K` | Render_CPU_BVH_OIDN | deformable_tetra_cage_bvh_32768_tris | 1098.90 tok/s | 7.45x | 122.0 | 0.04095 J (estimated_tdp) | REL_L2_0.00e+00 | PASS |
| `BENCH_RENDER_NVME_STREAM_32M` | Render_CPU_BVH_OIDN | out_of_core_nvme_scene_32mb_in_4mb_ring | 38.85 tok/s | 8.00x | 4.0 | 1.15830 J (estimated_tdp) | SHA256_BYTE_IDENTICAL | PASS |
| `BENCH_API_ROUTER_UNIFIED_6LIBS` | Pillar_D_API_Router | cublas_cudnn_nvenc_optix_physx_local_routing | 0.55 tok/s | 1.00x | 122.0 | 82.53252 J (estimated_tdp) | 6_OF_6_ROUTES_VERIFIED | PASS |
| `BENCH_P4_INCOMPRESSIBLE_SPLIT` | Parity4_Boundary_Audit | sha256_64mb_and_chaotic_boundary | 12.99 tok/s | 1.00x | 64.0 | 3.46500 J (estimated_tdp) | 0PCT_PRUNABLE_AVALANCHE | PASS |
| `BENCH_PILLAR_C_LEO_IN_C_159M` | Pillar_C_LEO_in_C | leo_in_c_159m_out_of_core_16m | 56.43 tok/s | 4.96x | 21.1 | 4.78485 J (estimated_tdp) | SHA256_BYTE_IDENTICAL | PASS |
| `BENCH_PILLAR_E2_FORMAL_PROOFS` | Pillar_E2_Formal_Verifier | z3_smt_nlsat_zerobit_vpmaddubsw_bitplane | 1000.00 tok/s | 1.00x | 122.0 | 0.04500 J (estimated_tdp) | Z3_UNSAT_3_OF_3_PROVED | PASS |
| `BENCH_PILLAR_G_RES_1_PRECISION` | Pillar_G_Reservoir | reservoir_precision_vs_bandwidth_int8_fp16 | 333.61 tok/s | 1.44x | 122.0 | 0.13489 J (estimated_tdp) | TOPK_ERR_0_RELU_0_PRUNE_99.969% | PASS |
| `BENCH_PILLAR_G_RES_2_CAPACITY` | Pillar_G_Reservoir | reservoir_capacity_192mb_ecore_nvme_48mb | 109.27 tok/s | 4.00x | 48.0 | 0.41183 J (estimated_tdp) | SHA256_BYTE_IDENTICAL | PASS |
| `BENCH_PILLAR_G_RES_3_FRESHNESS` | Pillar_G_Reservoir | reservoir_freshness_delta_membrane_8steps | 985.51 tok/s | 3.32x | 4.0 | 0.04566 J (estimated_tdp) | EXACT_0_INT_ERR_SHA256 | PASS |
| `BENCH_PILLAR_G_RES_4_BUS_GATE` | Pillar_G_Reservoir | reservoir_bus_contention_pcore_ecore_igpu_gate | 1178.27 tok/s | 1.00x | 122.0 | 0.03819 J (estimated_tdp) | EXACT_0_INT_ERR | PASS |
