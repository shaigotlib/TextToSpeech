"""Describes images found in a selection (or on the clipboard) so they can be read in place.
Everything runs on this computer.

The describing ENGINE is pluggable (src/description_engines.py) and chosen in settings.json
``image_description.engine``:
- "local" (default): the optional local diagram model (Qwen3.5-4B, "diagram-reading" component)
  when installed; otherwise Tesseract OCR reads the labels ("Image with labels: ...") and the reader
  says "Diagram reading is not installed." once per read.
- "off": always just the OCR labels.
Settings written by older versions may say "online" (a removed option): treated as "local" when
the model is installed, else "off".

Engine-independent, the same for every engine: background prefetch (submit), one description at a
time in document order, cancellation of descriptions a stopped read no longer needs, the in-memory
caches (never written to disk) and the fallback to the OCR labels whenever the engine is
unavailable or fails (``engine_failed``).

Caches: what the engine SAW is cached by engine + SHA-256 of the image bytes; what is SPOKEN is
cached by engine + SHA-256 + description language + mode ("read" for Ctrl+Alt+R, "translate" for
Ctrl+Alt+T), so the same image is never described twice and a Hebrew or translated wording is
never served for an English read (src/image_language.py words the description).
"""

import concurrent.futures
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from src.description_engines import (
    ENGINE_LOCAL,
    ENGINE_OFF,
    DescriptionEngine,
    LocalModelEngine,
    OcrLabelsEngine,
)
from src.image_language import LANG_EN, Translate, labels_readout, localize, norm_lang, words
from src.image_ocr import TesseractLabels, labels_from_lines
from src.image_utils import ImageData
from src.settings import LEGACY_ONLINE_ENGINE, image_description_settings

STATUS_OFF = "off"  # engine "off": labels only
STATUS_NOT_SET_UP = "not_set_up"  # an engine is selected but not installed
STATUS_READY = "ready"

CACHE_MAX_ENTRIES = 256

MODE_READ = "read"  # Ctrl+Alt+R: text images as written
MODE_TRANSLATE = "translate"  # Ctrl+Alt+T: text images translated into the description language


def spoken_cache_key(engine_id: str, sha256: str, language: str, translate_text: bool) -> str:
    return f"{engine_id}:{sha256}:{norm_lang(language)}:{MODE_TRANSLATE if translate_text else MODE_READ}"


@dataclass
class DescriptionResult:
    text: str  # what is spoken, e.g. "Diagram. ..." or "Image with labels: A, B."
    engine: str = ""  # engine that produced the text ("" = OCR labels)
    engine_failed: bool = False  # True when the selected engine was tried and failed
    reason: str = ""
    labels_unavailable: bool = False  # the offline OCR component is not installed


class DescriptionFuture(concurrent.futures.Future):
    """A Future whose cancel() also asks a RUNNING description to stop (a stopped read must not
    keep the model busy for the next one)."""

    def __init__(self):
        super().__init__()
        self.cancel_event = threading.Event()
        self.stage = ""  # progress reported by the engine (CancelToken.note)
        self.stage_expected_until = 0.0  # time.monotonic() by which the engine expects to finish

    def cancel(self) -> bool:
        self.cancel_event.set()
        return super().cancel()


class CancelToken:
    """The ``cancelled`` callable handed to an engine. Engines may also call ``note(stage)`` to
    report progress: "text" = transcribing a text image (the reader then waits longer)."""

    def __init__(self, future: Optional[DescriptionFuture] = None):
        self.future = future
        self.stage = ""

    def __call__(self) -> bool:
        return self.future is not None and self.future.cancel_event.is_set()

    def note(self, stage: str, expected_seconds: float = 0.0) -> None:
        """``expected_seconds``: how long the engine expects the new stage to take (measured
        from its previous stage), so the reader can wait for it."""
        self.stage = stage
        if self.future is not None:
            self.future.stage = stage
            if expected_seconds > 0:
                self.future.stage_expected_until = time.monotonic() + expected_seconds


class ImageDescriber:
    def __init__(
        self,
        settings_loader: Callable[[], Dict[str, Any]] = image_description_settings,
        ocr: Optional[TesseractLabels] = None,
        engines: Optional[Dict[str, DescriptionEngine]] = None,
        translate: Optional[Translate] = None,
    ):
        self._settings_loader = settings_loader
        # translate(text, source, target) -> text or None: the local translator, used to word
        # descriptions in Hebrew and to translate text images for Ctrl+Alt+T (None: not installed).
        self.translate: Optional[Translate] = translate
        self.ocr = ocr or TesseractLabels()
        self.labels = OcrLabelsEngine(self.ocr)
        self.engines: Dict[str, DescriptionEngine] = {ENGINE_LOCAL: LocalModelEngine()}
        self.engines.update(engines or {})
        self._lock = threading.Lock()
        self._cache: "OrderedDict[str, Any]" = OrderedDict()
        # One worker: descriptions run one at a time, in the order they were requested.
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="ImageDescribe")

    # ------------------------------------------------------------------ state
    def settings(self) -> Dict[str, Any]:
        try:
            return self._settings_loader()
        except Exception as e:
            logging.warning(f"Image description settings unreadable, using the default: {e!r}")
            return {"engine": ENGINE_LOCAL}

    def engine_name(self) -> str:
        name = str(self.settings().get("engine") or ENGINE_LOCAL)
        if name == LEGACY_ONLINE_ENGINE:  # removed option: local if installed, else off
            local = self.engines.get(ENGINE_LOCAL)
            name = ENGINE_LOCAL if local is not None and local.is_available() else ENGINE_OFF
        return name if name in self.engines else ENGINE_OFF

    def selected_engine(self) -> Optional[DescriptionEngine]:
        return self.engines.get(self.engine_name())

    def status(self) -> str:
        engine = self.selected_engine()
        if engine is None:
            return STATUS_OFF
        return STATUS_READY if engine.is_available() else STATUS_NOT_SET_UP

    def unavailable_reason(self) -> str:
        """Spoken reason why the selected engine cannot describe (empty when off or ready)."""
        engine = self.selected_engine()
        if engine is None or engine.is_available():
            return ""
        return engine.unavailable_reason()

    def forget_client(self) -> None:
        for engine in self.engines.values():
            engine.reset()

    # ------------------------------------------------------------------ cache
    def _cache_get(self, key: str) -> Any:
        with self._lock:
            res = self._cache.get(key)
            if res is not None:
                self._cache.move_to_end(key)
            return res

    def _cache_put(self, key: str, res: Any) -> None:
        with self._lock:
            self._cache[key] = res
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_MAX_ENTRIES:
                self._cache.popitem(last=False)

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    # ------------------------------------------------------------------ describing
    def labels_available(self) -> bool:
        """True when the offline OCR (the optional 'image-labels' packages) can be used."""
        return self.labels.is_available()

    def ocr_labels(self, img: ImageData) -> List[str]:
        if not self.labels_available():
            return []
        t0 = time.perf_counter()
        lines = self.ocr.lines(img.data)
        logging.info(f"OCR in {time.perf_counter() - t0:.3f}s ({img.width}x{img.height} {img.fmt}).")
        return lines

    def _labels(self, img: ImageData) -> List[str]:
        key = "ocr:" + img.sha256
        cached = self._cache_get(key)
        if cached is None:
            cached = labels_from_lines(self.ocr_labels(img))
            self._cache_put(key, cached)
        return cached

    def offline_readout(self, img: ImageData, language: str = LANG_EN) -> str:
        """'Image with labels: A, B.' in ``language`` (labels as written; Tesseract reads Hebrew and English)."""
        language = norm_lang(language)
        if not self.labels_available():
            return labels_readout([], language)
        return labels_readout(self._labels(img), language)

    def _offline(self, img: ImageData, language: str = LANG_EN, **kw) -> DescriptionResult:
        text = self.offline_readout(img, language)
        return DescriptionResult(text, labels_unavailable=not self.labels_available(), **kw)

    def describe(self, img: ImageData, allow_engine: bool = True,
                 cancelled: Callable[[], bool] = lambda: False, language: str = LANG_EN,
                 translate_text: bool = False) -> DescriptionResult:
        """Blocking. Never raises: falls back to the offline label readout. ``language``: the
        description language; ``translate_text``: Ctrl+Alt+T (text images are translated)."""
        try:
            engine = self.selected_engine()
            if allow_engine and engine is not None and engine.is_available():
                return self._describe_with(engine, img, cancelled, language, translate_text)
            return self._offline(img, language)
        except Exception as e:
            logging.error(f"Image description failed unexpectedly: {e!r}")
            return DescriptionResult(labels_readout([], norm_lang(language)), reason="error")

    def _describe_with(self, engine: DescriptionEngine, img: ImageData, cancelled: Callable[[], bool],
                       language: str = LANG_EN, translate_text: bool = False) -> DescriptionResult:
        language = norm_lang(language)
        spoken_key = spoken_cache_key(engine.cache_id(), img.sha256, language, translate_text)
        cached = self._cache_get(spoken_key)
        if cached is not None:
            logging.info("Image description served from the in-memory cache.")
            return cached
        seen_key = f"{engine.cache_id()}:{img.sha256}"
        desc = self._cache_get(seen_key)
        if desc is None:
            t0 = time.perf_counter()
            try:
                labels = self.ocr_labels(img) if engine.uses_ocr_labels else []
                desc = engine.describe(img, labels, cancelled)
            except Exception as e:
                reason = getattr(e, "reason", type(e).__name__)
                if reason == "cancelled" or cancelled():
                    return DescriptionResult("", engine=engine.name, reason="cancelled")
                logging.warning(f"Image description ({engine.name}) failed after {time.perf_counter() - t0:.2f}s: {e} "
                                f"({img.width}x{img.height} {img.source})")
                if reason == "empty":
                    # The model saw nothing to describe even after a second try (a blank or
                    # tiny capture): say so - never silence - then any labels OCR finds.
                    labels = self._labels(img) if self.labels_available() else []
                    text = words(language)["cant_describe"]
                    if labels:
                        text += " " + labels_readout(labels, language)
                    return DescriptionResult(text, engine=engine.name, reason="empty")
                return self._offline(img, language, engine_failed=True, reason=str(reason))
            logging.info(f"Image description ({engine.name}, {desc.kind}) in {time.perf_counter() - t0:.2f}s.")
            self._cache_put(seen_key, desc)
        t0 = time.perf_counter()
        try:
            text = localize(desc, language, self.translate, translate_text)
        except Exception as e:  # wording never loses the description: English as a last resort
            logging.warning(f"Wording the description in {language} failed: {e!r}")
            text = localize(desc, LANG_EN)
        if language != LANG_EN or translate_text:
            logging.info(f"Description worded in {language} ({'translate' if translate_text else 'read'}) "
                         f"in {time.perf_counter() - t0:.2f}s.")
        res = DescriptionResult(text, engine=engine.name)
        self._cache_put(spoken_key, res)
        return res

    def submit(self, img: ImageData, allow_engine: bool = True, language: str = LANG_EN,
               translate_text: bool = False) -> DescriptionFuture:
        fut = DescriptionFuture()

        def run() -> None:
            if not fut.set_running_or_notify_cancel():
                return
            try:
                fut.set_result(self.describe(img, allow_engine, cancelled=CancelToken(fut),
                                             language=language, translate_text=translate_text))
            except BaseException as e:  # describe() never raises; belt and braces
                fut.set_exception(e)

        self._executor.submit(run)
        return fut

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
        self.forget_client()
