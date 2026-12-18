"""Pluggable image/diagram description engines (everything runs on this computer).

Every engine implements the same small interface (DescriptionEngine):

    is_available() -> bool            can it describe right now (component installed)?
    unavailable_reason() -> str       short SPOKEN reason when it is not
    describe(image, ocr_labels, cancelled) -> EngineDescription(kind, summary, details)
                                      raises EngineError(reason) on failure

settings.json ``image_description.engine`` selects "local" (default) or "off". Everything around
the engine - capture, Ctrl+Alt+I, the in-memory cache, prefetch, the waiting sound, the OCR
fallback and the no-network guarantee - is engine-independent (src/image_description.py,
src/read_aloud_service.py).

Engines:
- OcrLabelsEngine: Windows OCR labels ("Image with labels: A, B."). Always the fallback.
- LocalModelEngine ("local"): Qwen3.5-4B via a local llama-server helper (src/diagram_model.py),
  from the optional "diagram-reading" component (+ "diagram-reading-cuda" for NVIDIA GPUs).
"""

import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable, List, Optional

from src.image_ocr import label_readout
from src.image_utils import ImageData, prepare_for_upload

ENGINE_OFF = "off"
ENGINE_LOCAL = "local"

NOTICE_NOT_INSTALLED = "Diagram reading is not installed."


class EngineError(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass
class EngineDescription:
    kind: str  # "diagram" or "image"
    summary: str  # one or two sentences
    details: str = ""

    def spoken(self) -> str:
        head = "Diagram" if self.kind == "diagram" else "Image"
        return " ".join(part for part in (f"{head}.", self.summary.strip(), self.details.strip()) if part)


class DescriptionEngine:
    name = ""
    uses_ocr_labels = False  # True: describe() gets the OCR labels as a hint (computed offline)

    def is_available(self) -> bool:
        raise NotImplementedError

    def unavailable_reason(self) -> str:
        return "Diagram reading is not available."

    def cache_id(self) -> str:
        return self.name

    def describe(self, image: ImageData, ocr_labels: List[str],
                 cancelled: Callable[[], bool] = lambda: False) -> EngineDescription:
        raise NotImplementedError

    def reset(self) -> None:
        """Release loaded models / helper processes."""


class OcrLabelsEngine(DescriptionEngine):
    """The offline label readout. Used when no engine is selected and as every engine's fallback."""

    name = "labels"
    uses_ocr_labels = True

    def __init__(self, ocr):
        self.ocr = ocr

    def is_available(self) -> bool:
        return self.ocr.available()

    def unavailable_reason(self) -> str:
        return "Image label reading is not installed."

    def readout(self, ocr_labels: List[str]) -> str:
        return label_readout(ocr_labels)


class LocalModelEngine(DescriptionEngine):
    """Qwen3.5-4B on this computer. The OCR labels are NOT passed to the model: measured, they
    never improved the structure and cost time."""

    name = ENGINE_LOCAL
    uses_ocr_labels = False

    def __init__(self, models=None, model_factory: Optional[Callable[[Any], Any]] = None,
                 settings_loader: Optional[Callable[[], dict]] = None):
        self._models = models
        self._model_factory = model_factory  # paths -> DiagramModel-like (tests)
        self._settings_loader = settings_loader
        self._model = None
        self._lock = threading.Lock()

    @property
    def models(self):
        if self._models is None:
            from src.model_manager import ModelManager

            self._models = ModelManager()
        return self._models

    def _paths(self):
        from src.diagram_model import find_paths

        try:
            return find_paths(self.models)
        except Exception as e:
            logging.debug(f"Diagram component lookup failed: {e!r}")
            return None

    def is_available(self) -> bool:
        return self._paths() is not None

    def unavailable_reason(self) -> str:
        return NOTICE_NOT_INSTALLED

    def cache_id(self) -> str:
        from src.diagram_model import MODEL_QWEN

        return f"local:{MODEL_QWEN}"

    def _get_model(self):
        with self._lock:
            if self._model is None:
                paths = self._paths()
                if paths is None:
                    raise EngineError("not_installed")
                if self._model_factory is not None:
                    self._model = self._model_factory(paths)
                else:
                    from src.diagram_model import DiagramModel
                    from src.diagram_selftest import runtime_gpu_check
                    from src.model_manager import default_data_root
                    from src.settings import load_settings

                    s = self._settings_loader() if self._settings_loader else load_settings()
                    self._model = DiagramModel(
                        paths, default_data_root(),
                        device_pref=str(s.get("diagram_device", "auto")),
                        threads=int(s.get("diagram_threads") or 0),
                        idle_seconds=60.0 * float(s.get("diagram_idle_unload_minutes", 5)),
                        selftest=runtime_gpu_check,
                    )
            return self._model

    def describe(self, image: ImageData, ocr_labels: List[str],
                 cancelled: Callable[[], bool] = lambda: False) -> EngineDescription:
        from src.diagram_model import DescribeCancelled, INPUT_EDGE, parse_model_output, spoken_description

        prepared = prepare_for_upload(image, max_edge=INPUT_EDGE)
        if prepared is None:
            raise EngineError("unsupported", f"image format {image.fmt}")
        media_type, data = prepared
        try:
            raw = self._get_model().describe_raw(media_type, data, cancelled=cancelled)
        except EngineError:
            raise
        except DescribeCancelled:
            raise EngineError("cancelled")
        except Exception as e:
            raise EngineError(type(e).__name__, str(e))
        parsed = parse_model_output(raw)
        if not parsed.summary and not parsed.connections:
            raise EngineError("empty")
        summary, details = spoken_description(parsed)
        return EngineDescription(parsed.kind, summary, details)

    def reset(self) -> None:
        with self._lock:
            model, self._model = self._model, None
        if model is not None:
            model.stop()
