"""
backend/hardware/openvino_accelerator.py
Handles asymmetric CPU+iGPU acceleration via OpenVINO with persistent CACHE_DIR
and dynamic EU querying (never hardcoded EU counts).
"""
import os
import logging
from pathlib import Path
from typing import Optional, Any

logger = logging.getLogger(__name__)


class OpenVINOAccelerator:
    """
    Manages OpenVINO Core runtime with persistent model binary cache (.hyper_cache/openvino)
    to eliminate multi-second cold GPU JIT compilation stalls across runs.
    """

    def __init__(self, cache_dir: Optional[str] = None):
        self.core: Optional[Any] = None
        self.compiled_model: Optional[Any] = None
        self.gpu_execution_units: int = 0
        self.cache_dir = Path(cache_dir) if cache_dir else (Path.cwd() / ".hyper_cache" / "openvino")
        self._initialize_openvino()

    def _initialize_openvino(self) -> None:
        try:
            try:
                import openvino as ov
                self.core = ov.Core()
            except ImportError:
                from openvino.runtime import Core
                self.core = Core()
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self.core.set_property({"CACHE_DIR": str(self.cache_dir)})
            if "GPU" in getattr(self.core, "available_devices", []):
                try:
                    self.gpu_execution_units = int(self.core.get_property("GPU", "GPU_EXECUTION_UNITS_COUNT"))
                except Exception:
                    self.gpu_execution_units = 0
            logger.info("OpenVINO Core runtime initialized (eu=%s, cache=%s).", self.gpu_execution_units, self.cache_dir)
        except Exception:
            self.core = None
            logger.info("OpenVINO runtime unavailable; running in CPU fallback mode.")

    def compile_model_for_asymmetric_offload(self, model_xml_path: str) -> Optional[Any]:
        """
        Compiles an OpenVINO IR model using cached AUTO:GPU,CPU device selection.
        Queries actual EU count dynamically instead of hardcoding values.
        """
        if not self.core or not os.path.exists(model_xml_path):
            logger.warning("OpenVINO unavailable or model path missing. Skipping compilation.")
            return None

        try:
            cfg = {
                "PERFORMANCE_HINT": "THROUGHPUT",
                "GPU_HOST_TASK_PRIORITY": "MEDIUM",
                "INFERENCE_PRECISION_HINT": "f16",
            }
            self.compiled_model = self.core.compile_model(
                self.core.read_model(model_xml_path),
                "AUTO:GPU,CPU",
                config=cfg,
            )
            logger.info("Cached asymmetric CPU+iGPU model compilation completed (EUs=%s).", self.gpu_execution_units)
            return self.compiled_model
        except Exception as e:
            logger.error("Failed to compile OpenVINO model: %s", e)
            return None
