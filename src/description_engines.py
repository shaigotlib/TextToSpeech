"""Pluggable image/diagram description engines (everything runs on this computer).

Every engine implements the same small interface (DescriptionEngine):

    is_available() -> bool            can it describe right now (component installed)?
    unavailable_reason() -> str       short SPOKEN reason when it is not
    describe(image, ocr_labels, cancelled) -> EngineDescription(kind, summary, details)
                                      raises EngineError(reason) on failure

settings.json ``image_description.engine`` selects "local" (default) or "off". Everything around
the engine - capture, the language rule, the in-memory caches, prefetch, the waiting sound, the OCR
fallback and the no-network guarantee - is engine-independent (src/image_description.py,
src/read_aloud_service.py).

Engines:
- OcrLabelsEngine: Tesseract OCR labels (Hebrew + English) ("Image with labels: A, B."). Always the fallback.
- LocalModelEngine ("local"): Qwen3.5-4B via a local llama-server helper (src/diagram_model.py),
  from the optional "diagram-reading" component (+ "diagram-reading-cuda" for NVIDIA GPUs).
"""

import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional, Tuple

from src.image_ocr import label_readout
from src.image_utils import ImageData, prepare_for_upload

ENGINE_OFF = "off"
ENGINE_LOCAL = "local"

NOTICE_NOT_INSTALLED = "Diagram reading is not installed."
# Pictures smaller than this (thumbnails, small web pictures) are enlarged before describing.
UPSCALE_BELOW = 512
TEXT_STAGE_FACTOR = 1.5
TEXT_STAGE_MARGIN_S = 10.0


class EngineError(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass
class EngineDescription:
    """What the engine saw, language-independent (src/image_language.py words it in English or
    Hebrew). kind: "diagram", "image" (photo/other) or "text" (an image that is mostly text)."""

    kind: str
    summary: str = ""  # one or two sentences, in English (diagram / image)
    details: str = ""
    connections: List[Tuple[str, str, str]] = field(default_factory=list)  # diagram arrows, labels as written
    text_lines: List[str] = field(default_factory=list)  # text images: transcription, in reading order
    visual: str = ""  # text images: one English sentence about a picture, if any
    small: bool = False  # described from a small picture (a thumbnail): said as "Small image."

    def spoken(self) -> str:
        """English wording (kept for callers that don't localize)."""
        from src.image_language import localize

        return localize(self, "en")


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


def looks_like_text(ocr_text: str) -> bool:
    """Tesseract found real text (not a few stray labels): at least 40 letters/digits in 3+ lines."""
    lines = [l for l in (ocr_text or "").splitlines() if sum(ch.isalnum() for ch in l) >= 3]
    return len(lines) >= 3 and sum(ch.isalnum() for ch in ocr_text) >= 40


class LocalModelEngine(DescriptionEngine):
    """Qwen3.5-4B on this computer. The OCR labels are NOT passed to the model: measured, they
    never improved the structure and cost time."""

    name = ENGINE_LOCAL
    uses_ocr_labels = False

    def __init__(self, models=None, model_factory: Optional[Callable[[Any], Any]] = None,
                 settings_loader: Optional[Callable[[], dict]] = None, ocr_factory: Optional[Callable[[], Any]] = None):
        self._models = models
        self._model_factory = model_factory  # paths -> DiagramModel-like (tests)
        self._settings_loader = settings_loader
        self._ocr_factory = ocr_factory  # () -> TesseractOcr-like or None (tests)
        self._ocr = None
        self._ocr_checked = False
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

        return f"local:{MODEL_QWEN}:v3"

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

    def _tesseract(self):
        """The Hebrew+English OCR used as a hint for text images (None when not installed)."""
        with self._lock:
            if not self._ocr_checked:
                self._ocr_checked = True
                if self._ocr_factory is not None:
                    self._ocr = self._ocr_factory()
                else:
                    from src.text_ocr import tesseract_for

                    self._ocr = tesseract_for(self.models)
                if self._ocr is None:
                    logging.info("Tesseract hint not installed: text images are read by the model alone.")
            return self._ocr

    def _ocr_hint(self, image: ImageData) -> str:
        ocr = self._tesseract()
        if ocr is None:
            return ""
        try:
            return ocr.text(image.data)
        except Exception as e:
            logging.warning(f"Tesseract failed: {e!r}")
            return ""

    def describe(self, image: ImageData, ocr_labels: List[str],
                 cancelled: Callable[[], bool] = lambda: False) -> EngineDescription:
        """Measured pipeline (see src/text_ocr.py and the project report), the same on the NVIDIA
        card and on the processor:
        1) classify + describe at 768 px WITHOUT the OCR hint: diagrams and photos are done here
           (classification 18/18; with the hint a Hebrew flowchart was taken for text);
        2) only if the picture is TEXT: transcribe again at 1024 px with Tesseract's text as a
           hint (character error 0.03, dates/times/numbers exact). The reader is told (note
           "text") so it waits up to TEXT_IMAGE_WAIT_SECONDS.
        GPU: 2-6 s per picture. CPU: ~20 s for stage 1, ~30 s more for a text picture.
        Small pictures are enlarged first; an empty answer is asked once more with the plain
        description prompt at 1024 px, and is an EngineError("empty") only if that is empty too
        (the reader then says so: it is never silent)."""
        from src.diagram_model import (
            COMBINED_PROMPT, INPUT_EDGE, MAX_TOKENS, OCR_HINT, PROMPT, SMALL_HINT, TEXT_EDGE, TEXT_MAX_TOKENS,
            DescribeCancelled, parse_combined,
        )

        import time

        note = getattr(cancelled, "note", None)  # progress for the reader's time cap
        timings = []

        def ask(edge: int, prompt: str, max_tokens: int):
            prepared = prepare_for_upload(image, max_edge=edge, upscale_below=UPSCALE_BELOW)
            if prepared is None:
                raise EngineError("unsupported", f"image format {image.fmt}")
            t0 = time.perf_counter()
            raw = model.describe_raw(prepared[0], prepared[1], cancelled=cancelled, prompt=prompt,
                                     max_tokens=max_tokens)
            timings.append(f"{edge}px {time.perf_counter() - t0:.1f}s")
            return raw

        def empty(r) -> bool:
            if r.kind == "text":
                return not r.text_lines
            return not (r.parsed.summary or r.parsed.connections or r.parsed.extra)

        try:
            model = self._get_model()
            ensure = getattr(model, "ensure_server", None)
            if callable(ensure):
                ensure(cancelled)
            gpu = getattr(model, "device", "cpu") == "cuda"
            t0 = time.perf_counter()
            hint = self._ocr_hint(image)
            timings.append(f"ocr {time.perf_counter() - t0:.1f}s")
            small = 0 < max(image.width or 0, image.height or 0) < UPSCALE_BELOW
            combined = COMBINED_PROMPT + (SMALL_HINT if small else "")
            hinted = combined + (OCR_HINT.format(ocr=hint) if hint else "")
            # Without a hint stage 1 is also the final transcription of a text picture: give it room.
            # On an NVIDIA GPU, send high-res images (>768 px) at 1024 px so small diagram labels stay crisp.
            stage1_edge = TEXT_EDGE if (gpu and max(image.width or 0, image.height or 0) > INPUT_EDGE) else INPUT_EDGE
            t1 = time.perf_counter()
            result = parse_combined(ask(stage1_edge, combined, MAX_TOKENS if hint else TEXT_MAX_TOKENS))
            stage1 = time.perf_counter() - t1
            if result.kind == "text" and hint:
                if callable(note):
                    # The transcription at 1024 px takes ~1.2-1.5x the first pass (measured CPU
                    # 34.7 s -> 42.8 s, GPU 1.8 s -> 1.9 s): the reader waits for it.
                    note("text", TEXT_STAGE_FACTOR * stage1 + TEXT_STAGE_MARGIN_S)
                second = parse_combined(ask(TEXT_EDGE, hinted, TEXT_MAX_TOKENS))
                if second.kind == "text" and second.text_lines:
                    result = second
            if empty(result):
                # Nothing usable (for example only 'TYPE: PHOTO'): ask once more, the other way -
                # the plain description prompt at the other resolution.
                logging.info("Diagram model gave an empty answer; asking once more with the description prompt.")
                result = parse_combined(ask(TEXT_EDGE, PROMPT + (SMALL_HINT if small else ""), MAX_TOKENS))
            logging.info(f"Diagram model stages ({'cuda' if gpu else 'cpu'}, {result.kind}): {', '.join(timings)}.")
        except EngineError:
            raise
        except DescribeCancelled:
            raise EngineError("cancelled")
        except Exception as e:
            raise EngineError(type(e).__name__, str(e))
        if result.kind == "text":
            if not result.text_lines:
                raise EngineError("empty")
            return EngineDescription("text", text_lines=result.text_lines, visual=result.visual, small=small)
        parsed = result.parsed
        if not parsed.summary and not parsed.connections:
            raise EngineError("empty")
        return EngineDescription(parsed.kind, summary=parsed.summary, connections=list(parsed.connections),
                                 details="" if parsed.connections else parsed.extra, small=small)

    def reset(self) -> None:
        with self._lock:
            model, self._model = self._model, None
            ocr, self._ocr, self._ocr_checked = self._ocr, None, False
        if model is not None:
            model.stop()
        if ocr is not None and hasattr(ocr, "close"):
            ocr.close()
