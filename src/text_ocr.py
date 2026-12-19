"""Offline Hebrew + English OCR with Tesseract (tesserocr wheel, Apache-2.0 engine, MIT binding),
used as a HINT for the diagram model when an image is mostly text (flyers, announcements, chat and
e-mail screenshots, tables).

Measured on 10 synthetic HR flyers / screenshots: Tesseract alone reads clean images almost
perfectly but fails on busy backgrounds (photos, patterns); the vision model alone reads busy
backgrounds but garbles Hebrew letters and sometimes reverses times ("30:16"). Feeding Tesseract's
text to the model as a hint gave a character error rate of 0.03 and 100 % exact dates, times and
phone numbers (vs 0.18 / 86 % for the model alone and 0.24 / 79 % for Tesseract alone).

Part of the optional "diagram-reading" component: the ``tesserocr`` wheel (Tesseract 5.5 built in)
and the ``tessdata_best`` heb + eng models (pinned). Windows' own OCR has no Hebrew.
"""

import io
import logging
import os
import threading
from typing import Optional

MODEL_TESSDATA = "tessdata-best-heb-eng"


def tesserocr_available() -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec("tesserocr") is not None
    except Exception:
        return False


def preprocess(image_bytes: bytes):
    """Grayscale, upscale small images (2-3x), auto-contrast: the best variant measured."""
    from PIL import Image, ImageOps

    im = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    g = ImageOps.grayscale(im)
    scale = 3 if max(g.size) < 600 else 2 if max(g.size) < 1600 else 1
    if scale > 1:
        g = g.resize((g.width * scale, g.height * scale), Image.LANCZOS)
    return ImageOps.autocontrast(g, cutoff=1)


class TesseractOcr:
    def __init__(self, tessdata_dir: str, languages: str = "heb+eng"):
        self.tessdata_dir = tessdata_dir
        self.languages = languages
        self._api = None
        self._lock = threading.Lock()

    def text(self, image_bytes: bytes) -> str:
        """All text found, lines in Tesseract's reading order (logical order for Hebrew)."""
        import tesserocr

        with self._lock:
            if self._api is None:
                self._api = tesserocr.PyTessBaseAPI(path=self.tessdata_dir.rstrip("\\/") + os.sep,
                                                    lang=self.languages, psm=tesserocr.PSM.AUTO)
            self._api.SetImage(preprocess(image_bytes))
            raw = self._api.GetUTF8Text() or ""
        raw = raw.replace("‎", "").replace("‏", "")
        return "\n".join(l.strip() for l in raw.splitlines() if l.strip())

    def close(self) -> None:
        with self._lock:
            if self._api is not None:
                try:
                    self._api.End()
                except Exception:
                    pass
                self._api = None


def tesseract_for(models) -> Optional[TesseractOcr]:
    """A TesseractOcr when the wheel and the pinned language models are installed, else None."""
    if not tesserocr_available():
        return None
    try:
        d = models.model_dir(MODEL_TESSDATA)
    except Exception as e:
        logging.debug(f"tessdata lookup failed: {e!r}")
        d = None
    return TesseractOcr(d) if d else None
