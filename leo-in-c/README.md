# `leo-in-c` — Standalone `< 100 KB` C99 NVMe-Streaming + AVX2 ZeroBit + BitPlane Engine

**Same Model. Exact Same Answer. Any RAM Budget.**

`leo-in-c` distills Project LEO's zero-GPU execution primitives into one standalone, zero-dependency C99 binary (**`93.50 KB`** compiled on Windows 11 with embedded GCC 14.1.0) that indexes `.safetensors` / `.gguf` files directly from NVMe storage, enforces strict `--ram` caps via unbuffered OS reads (`FILE_FLAG_NO_BUFFERING` / `O_DIRECT`) into a 2-slot async prefetch ring buffer, and guarantees **100% SHA-256 byte-identical token IDs** across all RAM presets, CPU scalar vs AVX2, Intel UHD 48-EU OpenCL offload, and multi-token speculative verification.

---

## Core Architecture Inside One Single File ([`leo.c`](./leo.c))

1. **Zero-Dependency `< 100 KB` C99 Core:** Compiled strictly with `-std=c99 -O2 -s -ffp-contract=off -fno-associative-math -mavx2 -mf16c -mfma -lm` (no PyTorch, no BLAS, no external frameworks).
2. **FNV-1a `.safetensors` & `.gguf` Weight Catalogue:** Maps tensor names directly to 64-bit byte offsets inside disk shards with fail-closed header/dimension/offset bounds validation (`config.json` strictly checked, zero silent defaults).
3. **Unbuffered 2-Slot Async Ring Buffer (`--ram <16M|64M|128M|1G|2G|4G|8G|12G|full>`):** Prefetches layer `L+1` on a background thread using `FILE_FLAG_NO_BUFFERING | FILE_FLAG_OVERLAPPED` (Windows) / `O_DIRECT` + `pread` (Linux) while compute finishes layer `L`, keeping OS page cache out of cold streaming and locking Peak RSS near `--ram`.
4. **Embedded LEO-ZeroBit AVX2 `VPSHUFB` Ternary + Sparse MoE:** Tile-Group-Major (`TILE_M=512`, 4 ternary `{-1,0,+1}` weights per byte) integer LUT engine with safe `[-63, 63]` chunk splitting and zero hardware multiplications, plus top-k routed MoE expert loading (unrouted experts are never read from disk).
5. **LEO-BitPlane Cauchy-Schwarz Exact Disk-Skipping LM Head (`q4_g32`):** Keeps a compact 4-bit block-32 coarse plane + exact FP16 residual $L_2$ norm in RAM (`9.06 MB` for a `32.00 MB` FP16 LM head), skipping 99%+ of unreferenced LM-head NVMe rows via certified bounds $[L_v, U_v]$ with **zero** approximation error (`--verify-lm` matches full brute-force FP16 disk scan bit-for-bit).
6. **Intel UHD 48-EU OpenCL Zero-Copy (`--igpu`) + Lossless Speculative Verification (`--spec-k K`):** Dynamically loads `OpenCL.dll` / `libOpenCL.so` at runtime (`CL_MEM_USE_HOST_PTR`), and verifies `k` draft tokens from a tiny RAM head in one NVMe sweep with exact rejection fallback.

---

## Quick Start (Compiles in Seconds)

### Windows 11 (using Project LEO embedded GCC 14.1.0 or MinGW GCC)
```powershell
.\leo-in-c\build.ps1
python .\leo-in-c\verify_parity.py
```

### Linux / macOS / MSYS2
```bash
cd leo-in-c
make
make test
```

### Inspect Real GGUF / SafeTensors Catalogues Without Loading Weights
```powershell
.\leo-in-c\leo.exe --inspect .\models\qwen2.5-0.5b-instruct-q4_k_m.gguf
```

---

## Live Hardware Benchmark & Byte-Identical Parity Table

Measured live on **13th Gen Intel Core i5-13420H** (4P + 4E, AVX2/FMA/F16C/AVX-VNNI), **Intel UHD Graphics (48 EUs)**, **15.7 GB RAM**, and **Micron 512 GB NVMe SSD** (Windows 11) across a **`208.06 MB`** 16-layer Sparse MoE (`8 experts`, `top_k=2`) + BitNet-b1.58 `.safetensors` benchmark (`584` tensors, `vocab=16384`, `hidden=1024`, `inter=2048`):

- **Compiled Executable Size (`leo.exe`):** **`95,744 bytes` (`93.50 KB`)** (`< 200 KB`)

### Multi-RAM Ladder (`--steps 6`)

| Mode / RAM Preset | Pinned Weights | OS Peak RSS | Unbuffered NVMe Read | Latency / Token | Throughput | BitPlane LM Skip % | Token SHA-256 Parity |
|---|---:|---:|---:|---:|---:|---:|---|
| `--ram 16M` (`--no-bitplane` brute-force) | — | — | 397.34 MB | 190.15 ms | 5.26 tok/s | 0.00% (brute-force) | `9e78f0ee1651...` (IDENTICAL) |
| **`--ram 16M` (BitPlane ON)** | 12.50 MB | **24.27 MB** | 220.05 MB | **126.38 ms** | **7.91 tok/s** | **99.95% (53/98,304 rows)** | `9e78f0ee1651...` (IDENTICAL) |
| **`--ram 64M`** | 60.50 MB | **72.51 MB** | 136.05 MB | **92.19 ms** | **10.85 tok/s** | **99.95%** | `9e78f0ee1651...` (IDENTICAL) |
| **`--ram 128M`** | 124.50 MB | **136.52 MB** | 29.78 MB | **38.55 ms** | **25.94 tok/s** | **99.95%** | `9e78f0ee1651...` (IDENTICAL) |
| **`--ram full`** | 174.94 MB | **211.08 MB** | 0.04 MB | **14.12 ms** | **70.83 tok/s** | RAM-resident | `9e78f0ee1651...` (IDENTICAL) |

### Multiplier & Safety Verification Summary

| Check | Result Measured Live |
|---|---|
| **AVX2 `VPSHUFB` + `F16C` vs `--scalar`** | Exact SHA-256 match (`9e78f0ee16515512...`) |
| **LEO-BitPlane `--verify-lm` vs Full FP16 NVMe Sweep** | **`EXACT_MATCH`** (`99.95%` rows skipped, `53 / 98,304` disk rows read) |
| **Lossless Speculative `--spec-k 4` (`--ram 16M`)** | **Exact SHA-256 match**, `4/4` accepted drafts, **3x fewer NVMe sweeps** (`2` vs `6`), `97.14 ms/tok` vs `126.38 ms/tok` |
| **Intel UHD OpenCL Zero-Copy (`--igpu`, `--ram 64M`, `--steps 4`)** | Exact SHA-256 match (`77d9811389bb192c...`) vs CPU |
| **Fail-Closed Header / Bounds Checks** | Invalid `hidden_size` (`rc=3`) and truncated `.safetensors` (`rc=5`) rejected cleanly |
| **Real Local GGUF Probe** | `models/qwen2.5-0.5b-instruct-q4_k_m.gguf` (`GGUF v3`, `468.64 MB`, `291` tensors, `26` KV entries) |

> **Scope & Honesty Boundary:** Full token-generation parity above is verified on the generated `.safetensors` Sparse MoE + BitNet-b1.58 format (and GGUF inspection works directly on local `.gguf` checkpoints). Native GGUF `Q4_K`/`Q6_K` quantized dequantization & transformer RoPE/KV-attention decoding for arbitrary HuggingFace Llama/Qwen checkpoints is separate from this benchmark kernel format.
