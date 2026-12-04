# `zerobit/` — Project LEO 5-Stage Native Core

Software-only ternary + certified FP16 inference core built for x86-64 AVX2/FMA/F16C + Intel UHD OpenCL C 1.2 Unified Shared Memory.

## Stages
1. **`leo_zerobit_kernel.c` / `run_leo_zerobit_proof.py`:** Tile-Group-Major `[M/512, K/4, 512]` AVX2 `VPSHUFB` GEMV (zero hardware multipliers, zero inactive group DRAM reads, safe `[-63, +63]` split for 0 integer overflow across Dense, 85% Sparse, 95% Delta, and Live Intel UHD OpenCL).
2. **`stage2_hybrid_tuning.py`:** Persistent `ThreadPoolExecutor(max_workers=1)`, compact `gpu_rows` output slice buffers, and `CL_MAP_READ` zero-copy calibration from L3-resident `(4096, 4096)` up to `(16384, 8192)`.
3. **`leo_bitplane_kernel.c` / `stage3_bitplane_engine.py`:** Exact Cauchy-Schwarz & Holder certified pruning for unmodified FP16 weights using Pass 1 AVX2 `VPMADDUBSW` (`|w_i8|, |x_i8| <= 127`) and Pass 2 hardware `F16C` (`_mm256_cvtph_ps`) + FMA gather.
4. **`stage4_real_model_e2e.py`:** 4-layer `41.94M`-parameter BitNet-b1.58 Causal Transformer (`33.55M` ternary + `8.39M` unmodified FP16) in `.safetensors` achieving `16/16` exact token agreement and `0.0` top-logit error.
5. **`run_leo_full_proof.py`:** Sequential verifier producing `leo_full_5stage_verified_proof.json` and `SHA256_SEAL_MANIFEST.json`.

## Run
```bash
python zerobit/run_leo_full_proof.py
```
