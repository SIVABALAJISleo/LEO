#!/usr/bin/env python3
"""
leo-in-c/gen_test_checkpoint.py
Generates a multi-layer Sparse MoE + LEO-ZeroBit Tile-Group-Major ternary
.safetensors checkpoint (with exact FP16 LM-Head + Cauchy-Schwarz BitPlane
coarse/residual norms + RAM-resident low-rank speculative draft head).
"""

import argparse
import json
import pathlib
import struct
import time
import numpy as np

TILE_M = 512


def pack_tile_group_major(w_tern: np.ndarray) -> np.ndarray:
    """
    Pack ternary matrix W in {-1, 0, +1}^(M x K) into LEO-ZeroBit layout:
      [M // 512, K // 4, 512] uint8
      lo nibble = (w0 + 1) + 3 * (w1 + 1)
      hi nibble = (w2 + 1) + 3 * (w3 + 1)
    """
    M, K = w_tern.shape
    assert M % TILE_M == 0 and K % 4 == 0
    tiles = M // TILE_M
    groups = K // 4
    w_tiled = w_tern.reshape(tiles, TILE_M, groups, 4).transpose(0, 2, 1, 3)  # (T, G, 512, 4)
    c0 = w_tiled[..., 0].astype(np.uint8) + 1
    c1 = w_tiled[..., 1].astype(np.uint8) + 1
    c2 = w_tiled[..., 2].astype(np.uint8) + 1
    c3 = w_tiled[..., 3].astype(np.uint8) + 1
    lo = c0 + 3 * c1
    hi = c2 + 3 * c3
    return np.ascontiguousarray(((hi << 4) | lo).astype(np.uint8))


def build_safetensors_bytes(tensors: dict) -> bytes:
    header = {}
    chunks = []
    offset = 0
    dtype_map = {
        np.dtype(np.float32): "F32",
        np.dtype(np.float16): "F16",
        np.dtype(np.uint8): "U8",
        np.dtype(np.int8): "I8",
        np.dtype(np.int32): "I32",
    }
    for name, arr in tensors.items():
        arr_c = np.ascontiguousarray(arr)
        raw = arr_c.tobytes()
        # Pad internal data alignment to 64 bytes
        end = offset + len(raw)
        header[name] = {
            "dtype": dtype_map[arr_c.dtype],
            "shape": list(arr_c.shape),
            "data_offsets": [offset, end],
        }
        chunks.append(raw)
        offset = end

    hdr_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
    # SafeTensors standard aligns JSON header with spaces if desired
    pad = (8 - (len(hdr_bytes) % 8)) % 8
    if pad:
        hdr_bytes += b" " * pad
    prefix = struct.pack("<Q", len(hdr_bytes))
    return prefix + hdr_bytes + b"".join(chunks)


def generate_checkpoint(
    out_dir: pathlib.Path,
    hidden_size: int = 1024,
    intermediate_size: int = 2048,
    num_layers: int = 16,
    vocab_size: int = 16384,
    num_experts: int = 8,
    top_k: int = 2,
    draft_rank: int = 16,
    seed: int = 20261130,
) -> dict:
    t0 = time.perf_counter()
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)

    H, I, L, V, E, K = hidden_size, intermediate_size, num_layers, vocab_size, num_experts, top_k

    # Structured low-rank semantic core + peaked clusters + controlled residual
    # Models real transformer vocab geometry where a small candidate neighborhood dominates top logits
    embed_u = rng.normal(0.0, 0.45, size=(V, draft_rank)).astype(np.float32)
    embed_p = rng.normal(0.0, 0.35, size=(draft_rank, H)).astype(np.float32)
    embed_f32 = (embed_u @ embed_p) + rng.normal(0.0, 0.02, size=(V, H)).astype(np.float32)
    embed_f16 = embed_f32.astype(np.float16)

    # Peaked LM head aligned with latent subspace + moderate outlier scale decay across vocab
    lm_sub_u = rng.normal(0.0, 0.55, size=(V, draft_rank)).astype(np.float32)
    row_gain = (0.35 + 1.4 * (np.arange(V, dtype=np.float32) % 61 == 0).astype(np.float32))[:, None]
    lm_f32 = (lm_sub_u * row_gain) @ embed_p + rng.normal(0.0, 0.025, size=(V, H)).astype(np.float32)
    lm_f16 = lm_f32.astype(np.float16)
    lm_f16_exact_f32 = lm_f16.astype(np.float32)

    # Build exact 4-bit group-32 symmetric plane (q4_g32) + exact residual L2 norm over F16 weights
    nblocks = H // 32
    w_blocks = lm_f16_exact_f32.reshape(V, nblocks, 32)
    blk_max = np.maximum(np.max(np.abs(w_blocks), axis=2), 1e-6)
    blk_scales_f16 = (blk_max / 7.0).astype(np.float16)
    blk_scales_f32 = blk_scales_f16.astype(np.float32)  # exact F16 scale used by C reader!
    q_signed = np.clip(np.round(w_blocks / blk_scales_f32[:, :, None]), -7, 7).astype(np.int32)
    lm_recon = (q_signed.astype(np.float32) * blk_scales_f32[:, :, None]).reshape(V, H)
    lm_res_norm = np.linalg.norm(lm_f16_exact_f32 - lm_recon, axis=1).astype(np.float32)

    # Pack two 4-bit shifted nibbles (q + 7 in [0..14]) per uint8 byte -> [V, H // 2]
    codes = (q_signed + 7).astype(np.uint8).reshape(V, H // 2, 2)
    lm_coarse_q4 = ((codes[..., 1] << 4) | (codes[..., 0] & 0x0F)).astype(np.uint8)

    final_norm = np.ones((H,), dtype=np.float32)

    # DeepNorm-scaled residual layers (small additive residuals keep hidden trajectory aligned with draft subspace)
    # Build layers BEFORE fitting RAM draft head? No, fit draft_u/draft_v directly on LM subspace!
    u_svd, s_svd, vt_svd = np.linalg.svd(lm_f16_exact_f32[:min(V, 2048), :], full_matrices=False)
    draft_u = vt_svd[:draft_rank, :].astype(np.float32)  # [R, H]
    draft_v = (lm_f16_exact_f32 @ draft_u.T).astype(np.float32)  # [V, R]

    tensors = {
        "model.embed_tokens.weight": embed_f16,
        "model.norm.weight": final_norm,
        "lm_head.weight": lm_f16,
        "lm_head.coarse_q4": lm_coarse_q4,
        "lm_head.coarse_scale": blk_scales_f16,
        "lm_head.res_norm": lm_res_norm,
        "spec.draft_u": draft_u,
        "spec.draft_v": draft_v,
    }

    # Build L layers with BitNet ternary trunk + Sparse MoE experts (DeepNorm residuals)
    for l in range(L):
        tensors[f"layers.{l}.input_layernorm.weight"] = np.ones((H,), dtype=np.float32)
        w_tern = rng.choice(np.array([-1, 0, 1], dtype=np.int8), size=(H, H), p=[0.25, 0.50, 0.25])
        tensors[f"layers.{l}.attn_proj.weight"] = pack_tile_group_major(w_tern)
        tensors[f"layers.{l}.attn_proj.scale"] = rng.uniform(0.0010, 0.0020, size=(H,)).astype(np.float32)
        tensors[f"layers.{l}.mlp.gate.weight"] = rng.normal(0.0, 0.1, size=(E, H)).astype(np.float16)

        for e in range(E):
            w_up = rng.choice(np.array([-1, 0, 1], dtype=np.int8), size=(I, H), p=[0.25, 0.50, 0.25])
            w_dn = rng.choice(np.array([-1, 0, 1], dtype=np.int8), size=(H, I), p=[0.25, 0.50, 0.25])
            tensors[f"layers.{l}.mlp.experts.{e}.up.weight"] = pack_tile_group_major(w_up)
            tensors[f"layers.{l}.mlp.experts.{e}.up.scale"] = rng.uniform(0.0008, 0.0016, size=(I,)).astype(np.float32)
            tensors[f"layers.{l}.mlp.experts.{e}.down.weight"] = pack_tile_group_major(w_dn)
            tensors[f"layers.{l}.mlp.experts.{e}.down.scale"] = rng.uniform(0.0008, 0.0016, size=(H,)).astype(np.float32)

    raw_bytes = build_safetensors_bytes(tensors)
    st_path = out_dir / "model.safetensors"
    st_path.write_bytes(raw_bytes)

    cfg = {
        "model_type": "leo_bitnet_moe",
        "hidden_size": H,
        "intermediate_size": I,
        "num_hidden_layers": L,
        "vocab_size": V,
        "num_local_experts": E,
        "num_experts_per_tok": K,
        "tile_m": TILE_M,
        "draft_rank": draft_rank,
        "rms_norm_eps": 1e-5,
        "weight_format": "zerobit_ternary",
    }
    (out_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    dt = time.perf_counter() - t0
    info = {
        "out_dir": str(out_dir),
        "safetensors_mb": round(len(raw_bytes) / (1024.0 * 1024.0), 2),
        "tensor_count": len(tensors),
        "build_sec": round(dt, 2),
        "config": cfg,
    }
    return info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="checkpoints/moe_bitnet_bench")
    ap.add_argument("--hidden", type=int, default=1024)
    ap.add_argument("--inter", type=int, default=2048)
    ap.add_argument("--layers", type=int, default=16)
    ap.add_argument("--vocab", type=int, default=16384)
    ap.add_argument("--experts", type=int, default=8)
    ap.add_argument("--topk", type=int, default=2)
    args = ap.parse_args()

    res = generate_checkpoint(
        pathlib.Path(args.out),
        hidden_size=args.hidden,
        intermediate_size=args.inter,
        num_layers=args.layers,
        vocab_size=args.vocab,
        num_experts=args.experts,
        top_k=args.topk,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
