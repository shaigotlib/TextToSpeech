"""Soft, unobtrusive "working" cue played while speech (or a Ctrl+Alt+T translation) is being prepared.

A gentle low-volume pulse repeats roughly once per second while nothing is playing yet (or
while playback stalls waiting for the next chunk). It is stopped the moment speech starts,
and on stop/cancel/error. Ownership tokens make it safe across overlapping read sessions:
a session can only stop the cue it started, while force-stop (owner=None) always stops it.
"""

import logging
import math
import os
import struct
import tempfile
import threading
import wave
from typing import Any, Callable, Optional

CUE_SAMPLE_RATE = 22050
CUE_PERIOD_S = 0.9  # one soft pulse per period
CUE_PULSE_S = 0.07
CUE_FREQ_HZ = 660.0
CUE_AMPLITUDE = 0.055  # ~ -25 dBFS: audible but unobtrusive


def build_cue_wav(path: str) -> None:
    """Write a one-period WAV: a short raised-cosine sine pulse followed by silence."""
    total = int(CUE_SAMPLE_RATE * CUE_PERIOD_S)
    pulse = int(CUE_SAMPLE_RATE * CUE_PULSE_S)
    frames = bytearray()
    for i in range(total):
        if i < pulse:
            env = 0.5 - 0.5 * math.cos(2 * math.pi * i / pulse)  # smooth in/out, no clicks
            t = i / CUE_SAMPLE_RATE
            s = math.sin(2 * math.pi * CUE_FREQ_HZ * t) + 0.25 * math.sin(2 * math.pi * CUE_FREQ_HZ * 1.5 * t)
            val = int(32767 * CUE_AMPLITUDE * env * s / 1.25)
        else:
            val = 0
        frames += struct.pack("<h", val)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(CUE_SAMPLE_RATE)
        w.writeframes(bytes(frames))


class WinsoundLoopPlayer:
    """Plays a WAV file in an asynchronous loop through winsound (separate from MCI speech)."""

    def __init__(self) -> None:
        self._path: Optional[str] = None

    def _ensure_file(self) -> str:
        if self._path and os.path.exists(self._path):
            return self._path
        path = os.path.join(tempfile.gettempdir(), "read_aloud_tts_processing_cue.wav")
        build_cue_wav(path)
        self._path = path
        return path

    def play_loop(self) -> None:
        import winsound

        winsound.PlaySound(
            self._ensure_file(),
            winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP | winsound.SND_NODEFAULT,
        )

    def stop(self) -> None:
        import winsound

        winsound.PlaySound(None, 0)


class ProcessingCue:
    """Thread-safe start/stop controller for the processing sound."""

    def __init__(
        self,
        player: Any = None,
        grace_seconds: float = 0.25,
        enabled: bool = True,
        timer_factory: Callable[..., Any] = threading.Timer,
    ) -> None:
        self._player = player if player is not None else WinsoundLoopPlayer()
        self.grace_seconds = grace_seconds
        self.enabled = enabled
        self._timer_factory = timer_factory
        self._lock = threading.Lock()
        self._owner: Any = None
        self._pending: Any = None  # pending grace timer
        self._playing = False

    def is_playing(self) -> bool:
        with self._lock:
            return self._playing

    def is_pending_or_playing(self) -> bool:
        with self._lock:
            return self._playing or self._pending is not None

    def start(self, owner: Any) -> None:
        """Request the cue for `owner`. Plays after the grace delay unless stopped first.
        Idempotent for the same owner; a new owner takes over."""
        if not self.enabled:
            return
        with self._lock:
            if self._owner is owner and (self._playing or self._pending is not None):
                return
            self._cancel_pending_locked()
            self._owner = owner
            if self.grace_seconds <= 0:
                self._begin_locked(owner)
                return
            timer = self._timer_factory(self.grace_seconds, self._on_grace_elapsed, args=(owner,))
            timer.daemon = True
            self._pending = timer
            timer.start()

    def _on_grace_elapsed(self, owner: Any) -> None:
        with self._lock:
            if self._owner is not owner or self._pending is None:
                return
            self._pending = None
            self._begin_locked(owner)

    def _begin_locked(self, owner: Any) -> None:
        if self._playing:
            return
        try:
            self._player.play_loop()
            self._playing = True
        except Exception as e:  # never let the cue break speech
            logging.debug(f"Processing cue failed to start: {e}")
            self._playing = False

    def _cancel_pending_locked(self) -> None:
        if self._pending is not None:
            try:
                self._pending.cancel()
            except Exception:
                pass
            self._pending = None

    def stop(self, owner: Any = None) -> None:
        """Stop the cue. With an owner, only stops if that owner holds it; owner=None forces."""
        with self._lock:
            if owner is not None and self._owner is not owner:
                return
            self._cancel_pending_locked()
            was_playing = self._playing
            self._playing = False
            self._owner = None
            if was_playing:
                try:
                    self._player.stop()
                except Exception as e:
                    logging.debug(f"Processing cue failed to stop: {e}")
