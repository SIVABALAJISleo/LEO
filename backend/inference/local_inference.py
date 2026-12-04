"""
backend/inference/local_inference.py
Production-grade Local-First inference execution engine wrapper (Layer 5).
Lazily loads local GGUF models (e.g. models/qwen2.5-0.5b-instruct-q4_k_m.gguf) via llama.cpp,
measuring genuine decode throughput and latency with zero fabricated metrics.
"""
import os
import time
import logging
from pathlib import Path
from typing import Dict, Any, Optional

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOCAL_GGUF_PATH = _REPO_ROOT / "models" / "qwen2.5-0.5b-instruct-q4_k_m.gguf"


class LocalInferenceRunner:
    """
    Orchestrates local GGUF inference via llama.cpp with lazy P-core initialization
    so importing orchestrators remains instantaneous while live inference executes real weights.
    """

    def __init__(self, target_model_path: Optional[str] = None, draft_model_path: Optional[str] = None):
        env_target = os.getenv("LEO_TARGET_MODEL_PATH")
        if target_model_path:
            self.target_model_path: Optional[str] = target_model_path
            eager_load = True
        elif env_target:
            self.target_model_path = env_target
            eager_load = True
        elif DEFAULT_LOCAL_GGUF_PATH.exists():
            self.target_model_path = str(DEFAULT_LOCAL_GGUF_PATH)
            eager_load = False
        else:
            self.target_model_path = None
            eager_load = False

        self.draft_model_path = draft_model_path or os.getenv("LEO_DRAFT_MODEL_PATH")
        self.target_model = None
        self.draft_model = None
        self.use_vulkan = False
        self._load_attempted = False

        if eager_load and not os.getenv("LEO_DISABLE_GGUF_AUTOLOAD"):
            self._ensure_backends_loaded()

    def _recommended_threads(self) -> int:
        try:
            from backend.hardware.detector import HardwareDetector

            prof = HardwareDetector().get_system_profile()
            if prof.cpu.p_cores > 0:
                return int(prof.cpu.p_cores)
        except Exception as exc:
            logger.debug(f"HardwareDetector unavailable during thread sizing: {exc}")
        return max(2, min(4, os.cpu_count() or 4))

    def _ensure_backends_loaded(self) -> None:
        """Load GGUF target (and optional draft) model via llama.cpp on first inference use."""
        if self._load_attempted:
            return
        self._load_attempted = True

        if os.getenv("LEO_DISABLE_GGUF_AUTOLOAD"):
            return

        try:
            import llama_cpp
        except Exception as exc:
            logger.info(f"llama_cpp unavailable: {exc}")
            return

        n_threads = self._recommended_threads()

        if self.draft_model_path and os.path.exists(self.draft_model_path):
            try:
                self.draft_model = llama_cpp.Llama(
                    model_path=self.draft_model_path,
                    n_ctx=2048,
                    n_threads=max(2, n_threads // 2),
                    n_gpu_layers=0,
                    logits_all=True,
                    use_mmap=True,
                    use_mlock=False,
                    verbose=False,
                )
            except Exception as exc:
                logger.warning(f"Failed to load draft GGUF model {self.draft_model_path}: {exc}")
                self.draft_model = None

        if self.target_model_path and os.path.exists(self.target_model_path):
            try:
                self.target_model = llama_cpp.Llama(
                    model_path=self.target_model_path,
                    n_ctx=2048,
                    n_threads=n_threads,
                    n_gpu_layers=0,
                    use_mmap=True,
                    use_mlock=False,
                    verbose=False,
                )
                logger.info(
                    f"Loaded GGUF target model {os.path.basename(self.target_model_path)} with {n_threads} P-core threads."
                )
            except Exception as exc:
                logger.warning(f"Failed to load target GGUF model {self.target_model_path}: {exc}")
                self.target_model = None

    def _generate_with_target(
        self,
        prompt: str,
        system_prompt: str = "",
        max_tokens: int = 128,
        use_draft: bool = False,
    ) -> Dict[str, Any]:
        """Run real generation against the loaded GGUF model and compute genuine telemetry."""
        t0 = time.perf_counter()
        generated_text = ""
        prompt_tokens = 0
        completion_tokens = 0

        if use_draft and self.draft_model is not None:
            formatted = f"<|system|>\n{system_prompt}<|end|>\n<|user|>\n{prompt}<|end|>\n<|assistant|>"
            response = self.target_model(
                formatted,
                max_tokens=max_tokens,
                draft_model=self.draft_model,
                stop=["<|end|>"],
            )
            generated_text = response["choices"][0]["text"]
            usage = response.get("usage", {})
            prompt_tokens = int(usage.get("prompt_tokens", 0))
            completion_tokens = int(usage.get("completion_tokens", len(generated_text.split())))
        elif hasattr(self.target_model, "create_chat_completion"):
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": prompt})
            response = self.target_model.create_chat_completion(
                messages=messages,
                max_tokens=max_tokens,
                temperature=0.2,
            )
            generated_text = response["choices"][0]["message"]["content"]
            usage = response.get("usage", {})
            prompt_tokens = int(usage.get("prompt_tokens", 0))
            completion_tokens = int(usage.get("completion_tokens", len(generated_text.split())))
        else:
            response = self.target_model(prompt, max_tokens=max_tokens)
            generated_text = response["choices"][0]["text"]
            usage = response.get("usage", {})
            prompt_tokens = int(usage.get("prompt_tokens", 0))
            completion_tokens = int(usage.get("completion_tokens", len(generated_text.split())))

        elapsed_s = max(time.perf_counter() - t0, 1e-6)
        latency_ms = round(elapsed_s * 1000.0, 2)
        toks_per_sec = round(float(completion_tokens) / elapsed_s, 2)
        model_label = os.path.basename(self.target_model_path) if self.target_model_path else "unknown.gguf"
        return {
            "result": generated_text,
            "engine": "llama.cpp-Speculative-Dec" if (use_draft and self.draft_model is not None) else "llama.cpp-GGUF-CPU",
            "model": model_label,
            "metrics": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
                "tokens_per_sec": toks_per_sec,
                "latency_ms": latency_ms,
            },
        }

    def run_speculative_decoding(
        self,
        prompt: str,
        system_prompt: str = "",
        max_tokens: int = 128,
    ) -> Dict[str, Any]:
        """Executes speculative or single-model GGUF inference with genuine timing."""
        t0 = time.perf_counter()
        self._ensure_backends_loaded()

        if self.target_model is not None:
            try:
                return self._generate_with_target(
                    prompt=prompt,
                    system_prompt=system_prompt,
                    max_tokens=max_tokens,
                    use_draft=self.draft_model is not None,
                )
            except Exception as exc:
                logger.warning(f"Target GGUF generation failed: {exc}")

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "result": f"LEO local inference unavailable (no loaded GGUF model) for query: {prompt.strip()}",
            "engine": "LEO-Local-Unavailable",
            "model": os.path.basename(self.target_model_path) if self.target_model_path else None,
            "metrics": {
                "total_tokens": 0,
                "tokens_per_sec": 0.0,
                "latency_ms": elapsed_ms,
            },
        }

    def execute_inference(
        self,
        prompt: str,
        system_prompt: str = "",
        max_tokens: int = 128,
    ) -> Dict[str, Any]:
        """Runs local GGUF inference using the loaded target model cleanly."""
        self._ensure_backends_loaded()
        if self.target_model is not None:
            try:
                return self._generate_with_target(
                    prompt=prompt,
                    system_prompt=system_prompt,
                    max_tokens=max_tokens,
                    use_draft=False,
                )
            except Exception as exc:
                logger.warning(f"GGUF execution failed, delegating to fallback path: {exc}")
        return self.run_speculative_decoding(prompt=prompt, system_prompt=system_prompt, max_tokens=max_tokens)
