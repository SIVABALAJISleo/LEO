# LEO / HYPER Research Roadmap (OCCF)

1. **Phase 1 (Complete):** Complete repository audit, live hardware capability report, baseline snapshot, and implementation matrix.
2. **Phase 2:** Consolidate OCCF entry points in `hyper_cco/` (`contract_engine`, `obligation_analyzer`, `information_analyzer`, `work_elimination`, `proof_engine`, `execution_planner`, `evidence_ledger`).
3. **Phase 3:** Extend Research Engines A–C (E-graphs & equality saturation, Adapton-style incremental computation, IO-aware FlashAttention/tiling).
4. **Phase 4:** Extend Research Engines D–L (FMM, Sparse FFT, Speculative AI, Information Lower Bounds, Energy/Thermal, AI Algorithm Discovery) and `config/hyper_performance.yaml`.
5. **Phase 5:** Independent certification (`scripts/audit_claims.py`, `formal_proofs/verify_invariants.py`, `bench/run_all_layers.py`, `pytest -q tests/`).
