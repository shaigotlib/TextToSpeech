"""Offline label readout for images: Windows' built-in OCR (Windows.Media.Ocr, English).

Used whenever online diagram reading is off, not set up, offline or failing: the listener hears
"Image with labels: A, B, C." (or just "Image." when no text is found). Runs entirely on this
computer, in ~20-50 ms per diagram. Needs the small ``winrt-Windows.Media.Ocr`` family of Python
projection packages (installed with the app); without them every image is simply "Image.".
"""

import logging
import re
import threading
from typing import List, Optional

MAX_LABELS = 12
MAX_LABEL_CHARS = 60


def _wait(op):
    """Result of a WinRT async operation, blocking (call from a worker thread, not an STA)."""
    return op.get()


class WindowsOcr:
    def __init__(self, language: str = "en-US"):
        self.language = language
        self._engine = None
        self._lock = threading.Lock()
        self._unavailable_logged = False

    def _get_engine(self):
        if self._engine is not None:
            return self._engine
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        engine = OcrEngine.try_create_from_language(Language(self.language))
        if engine is None:
            engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            raise RuntimeError("no Windows OCR language is installed")
        self._engine = engine
        return engine

    def available(self) -> bool:
        try:
            with self._lock:
                self._get_engine()
            return True
        except Exception as e:
            self._log_unavailable(e)
            return False

    def _log_unavailable(self, e: Exception) -> None:
        if not self._unavailable_logged:
            self._unavailable_logged = True
            logging.warning(f"Windows OCR is not available, images are announced without labels: {e!r}")

    def lines(self, image_bytes: bytes) -> List[str]:
        """Recognized text lines in reading order (top to bottom, left to right)."""
        try:
            from winrt.windows.graphics.imaging import BitmapDecoder
            from winrt.windows.media.ocr import OcrEngine
            from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

            with self._lock:
                engine = self._get_engine()
            stream = InMemoryRandomAccessStream()
            writer = DataWriter(stream)
            writer.write_bytes(image_bytes)
            _wait(writer.store_async())
            _wait(writer.flush_async())
            writer.detach_stream()
            stream.seek(0)
            decoder = _wait(BitmapDecoder.create_async(stream))
            limit = OcrEngine.max_image_dimension
            if decoder.pixel_width > limit or decoder.pixel_height > limit:
                logging.info("Image is larger than the OCR limit; announced without labels.")
                return []
            bitmap = _wait(decoder.get_software_bitmap_async())
            result = _wait(engine.recognize_async(bitmap))
        except Exception as e:
            self._log_unavailable(e)
            return []
        found = []
        for line in result.lines:
            words = list(line.words)
            if not words:
                continue
            x = min(w.bounding_rect.x for w in words)
            y = min(w.bounding_rect.y for w in words)
            h = max(w.bounding_rect.height for w in words)
            found.append((y, x, h, line.text))
        # Group lines whose tops are within half a line height into the same row.
        found.sort(key=lambda t: (t[0], t[1]))
        rows, current, row_y = [], [], None
        for y, x, h, text in found:
            if row_y is not None and y - row_y > max(4.0, h * 0.5):
                rows.append(current)
                current = []
            if not current:
                row_y = y
            current.append((x, text))
        if current:
            rows.append(current)
        return [text for row in rows for _, text in sorted(row)]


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
