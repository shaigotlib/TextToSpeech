"""Offline label readout for images: Tesseract OCR (Hebrew + English), on this computer.

Used when diagram reading is off, not installed or fails: the listener hears "Image with labels:
A, B, C." (or just "Image." when no text is found). Uses the ``tesserocr`` wheel and the pinned
``tessdata_best`` Hebrew + English models (src/text_ocr.py), installed with the optional
"image-labels" and "diagram-reading" components. Windows' own OCR is no longer used: it has no
Hebrew and needed the separate ``winrt-*`` packages.
"""

import logging
import re
import threading
from typing import List, Optional

MAX_LABELS = 12
MAX_LABEL_CHARS = 60


class TesseractLabels:
    """The OCR behind "Image with labels: ...": available() and lines(image_bytes)."""

    def __init__(self, models=None, ocr_factory=None):
        self._models = models
        self._ocr_factory = ocr_factory  # () -> TesseractOcr-like or None (tests)
        self._ocr = None
        self._checked = False
        self._lock = threading.Lock()

    def _get(self):
        with self._lock:
            if not self._checked:
                self._checked = True
                try:
                    if self._ocr_factory is not None:
                        self._ocr = self._ocr_factory()
                    else:
                        from src.model_manager import ModelManager
                        from src.text_ocr import tesseract_for

                        self._ocr = tesseract_for(self._models or ModelManager())
                except Exception as e:
                    logging.warning(f"Tesseract could not be loaded: {e!r}")
                    self._ocr = None
                if self._ocr is None:
                    logging.warning("Image label reading is not installed (Tesseract OCR with Hebrew and English): "
                                    "images are announced without labels.")
            return self._ocr

    def available(self) -> bool:
        return self._get() is not None

    def lines(self, image_bytes: bytes) -> List[str]:
        """Recognized text lines in reading order (Hebrew lines in logical order)."""
        ocr = self._get()
        if ocr is None:
            return []
        try:
            return [l for l in ocr.text(image_bytes).splitlines() if l.strip()]
        except Exception as e:
            logging.warning(f"Tesseract failed on an image: {e!r}")
            return []

    def close(self) -> None:
        with self._lock:
            ocr, self._ocr, self._checked = self._ocr, None, False
        if ocr is not None and hasattr(ocr, "close"):
            ocr.close()


def labels_from_lines(lines: List[str]) -> List[str]:
    out, seen = [], set()
    for line in lines:
        text = " ".join(line.split()).strip(" .,;:-|")
        if not text or not any(c.isalnum() for c in text):
            continue
        if len(text) > MAX_LABEL_CHARS:
            text = text[:MAX_LABEL_CHARS].rsplit(" ", 1)[0]
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= MAX_LABELS:
            break
    return out


def label_readout(lines: List[str]) -> str:
    """'Image with labels: A, B, C.' or 'Image.'"""
    labels = labels_from_lines(lines)
    if not labels:
        return "Image."
    body = ", ".join(labels)
    body = re.sub(r"[.!]+$", "", body)
    return f"Image with labels: {body}" + ("" if body.endswith("?") else ".")
