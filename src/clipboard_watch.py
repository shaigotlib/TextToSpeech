"""Remembers WHEN an image last arrived on the clipboard, so Ctrl+Alt+R with nothing selected can
describe a fresh Win+Shift+S capture (within FRESH_SECONDS).

Cheap and read-only: it polls GetClipboardSequenceNumber (a counter Windows increments on every
clipboard change) twice a second and checks IsClipboardFormatAvailable for an image format; it never
opens or reads the clipboard. The app's own Ctrl+C / restore round-trips while capturing a selection
are ignored: the capturer calls pause() before and resume() after (resume re-syncs the counter
without treating the restore as a new image).
"""

import threading
import time
from typing import Callable, Optional

FRESH_SECONDS = 60.0
POLL_SECONDS = 0.5
CF_DIB = 8
CF_DIBV5 = 17


def _sequence() -> int:
    import ctypes

    return int(ctypes.windll.user32.GetClipboardSequenceNumber())


def _has_image() -> bool:
    import ctypes

    user32 = ctypes.windll.user32
    if user32.IsClipboardFormatAvailable(CF_DIB) or user32.IsClipboardFormatAvailable(CF_DIBV5):
        return True
    png = user32.RegisterClipboardFormatW("PNG")
    return bool(png and user32.IsClipboardFormatAvailable(png))


class ClipboardImageWatcher:
    def __init__(self, sequence: Callable[[], int] = _sequence, has_image: Callable[[], bool] = _has_image,
                 clock: Callable[[], float] = time.monotonic, poll_seconds: float = POLL_SECONDS):
        self._sequence = sequence
        self._has_image = has_image
        self._clock = clock
        self._poll_seconds = poll_seconds
        self._lock = threading.Lock()
        self._last_seq: Optional[int] = None
        self._image_at: Optional[float] = None
        self._paused = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ---- polling
    def poll(self) -> None:
        """Note a clipboard change (call from the poller, or directly in tests)."""
        try:
            seq = self._sequence()
        except Exception:
            return
        with self._lock:
            if self._paused:
                return
            if self._last_seq is None:
                self._last_seq = seq  # what was there before the app started is not "fresh"
                return
            if seq != self._last_seq:
                self._last_seq = seq
                try:
                    image = self._has_image()
                except Exception:
                    image = False
                self._image_at = self._clock() if image else None

    def start(self) -> None:
        if self._thread is not None:
            return
        self.poll()

        def run():
            while not self._stop.wait(self._poll_seconds):
                self.poll()

        self._thread = threading.Thread(target=run, daemon=True, name="ClipboardImageWatcher")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # ---- the app's own clipboard use
    def pause(self) -> None:
        """Before the app touches the clipboard: first record any change that is already there (a
        Win+Shift+S made just before the hotkey), then ignore changes until resume()."""
        self.poll()
        with self._lock:
            self._paused += 1

    def resume(self) -> None:
        """After the app restored the clipboard: accept its current state as known, unchanged."""
        try:
            seq = self._sequence()
        except Exception:
            seq = None
        with self._lock:
            self._paused = max(0, self._paused - 1)
            if seq is not None:
                self._last_seq = seq

    # ---- query
    def fresh_image_age(self) -> Optional[float]:
        """Seconds since an image arrived on the clipboard, or None (none, or replaced since)."""
        with self._lock:
            return None if self._image_at is None else self._clock() - self._image_at

    def has_fresh_image(self, max_age: float = FRESH_SECONDS) -> bool:
        age = self.fresh_image_age()
        return age is not None and age <= max_age
