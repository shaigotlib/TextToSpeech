import array
import bisect
import concurrent.futures
import ctypes
import itertools
import logging
import os
import re
import struct
import tempfile
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

import pythoncom
import win32com.client

from src.local_voices import LocalVoices, SynthResult
from src.processing_cue import ProcessingCue
from src.text_chunker import (
    BREAK_CLAUSE,
    BREAK_SENTENCE,
    DEFAULT_CHUNK_RAMP,
    SpeechChunk,
    plan_speech_chunks,
    split_language_runs,
)

__all__ = ["SpeechEngine", "SynthResult", "StreamHandle"]

# SAPI 5 Flags
SVS_FLAGS_ASYNC = 1
SVS_PURGE_BEFORE_SPEAK = 2

# --- Clip pipeline tuning ---
# How many chunks ahead of the playing one are synthesized.
PREFETCH_AHEAD = 2
# Silence appended after each chunk, by the kind of break that follows it (clips are trimmed
# to the spoken audio first, so this is the whole pause between chunks).
TAIL_MARGIN_SECONDS = {BREAK_SENTENCE: 0.30, BREAK_CLAUSE: 0.17, 0: 0.07}
# Start the next prepared clip when the current one has this little left (gapless hand-off).
HANDOFF_REMAINING_MS = 25
# Speed changes take effect inside the playing clip: the rest of the chunk is re-synthesized at
# the new speed and handed off at a word boundary about this far ahead of the play position
# (enough time to synthesize the remainder locally), snapped to the quietest point nearby.
SPEED_SWITCH_LEAD_SECONDS = 0.35
SPEED_SWITCH_SNAP_SECONDS = 0.12
PLAYER_POLL_SECONDS = 0.015
CACHE_MAX_ENTRIES = 96


def pcm_to_wav(pcm: bytes, sample_rate: int, pad_seconds: float = 0.0) -> bytes:
    """16-bit mono WAV file bytes, with optional trailing silence."""
    pad = b"\x00\x00" * int(max(0.0, pad_seconds) * sample_rate)
    data = pcm + pad
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(data), b"WAVE", b"fmt ", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16, b"data", len(data),
    )
    return header + data


@dataclass
class _Clip:
    index: int
    alias: str
    path: str
    length_ms: int
    result: SynthResult
    rate: int
    end_ms: Optional[int] = None  # set when a speed change cut this clip short
    word_starts_used: Optional[int] = None  # estimated word starts that lie before end_ms


def quietest_point(pcm: bytes, sample_rate: int, t: float, window: float = SPEED_SWITCH_SNAP_SECONDS,
                   frame: float = 0.015) -> float:
    """Time (s) of the quietest short frame within +-window of t: a safe place to cut speech
    between words (estimated word timings can be a little off)."""
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    n = len(samples)
    if n == 0 or sample_rate <= 0:
        return t
    step = max(1, int(frame * sample_rate))
    lo = max(0, int((t - window) * sample_rate))
    hi = min(n - step, int((t + window) * sample_rate))
    if hi <= lo:
        return t
    best_i, best_e = int(t * sample_rate), None
    for i in range(lo, hi, max(1, step // 3)):
        e = sum(abs(x) for x in samples[i : i + step])
        if best_e is None or e < best_e:
            best_i, best_e = i, e
    return (best_i + step // 2) / sample_rate


def word_spans(text: str) -> List[Tuple[int, int]]:
    return [(m.start(), m.end()) for m in re.finditer(r"\S+", text)]


def estimated_word_times(res: SynthResult, text: str) -> List[float]:
    """Start time (s) of each whitespace-separated word of `text` within the clip audio."""
    words = word_spans(text)
    if res.word_starts and len(res.word_starts) == len(words):
        return list(res.word_starts)
    duration = len(res.pcm) / 2 / max(1, res.sample_rate)
    weights = [max(1, e - b) for b, e in words]
    total, acc, out = float(sum(weights)) or 1.0, 0, []
    for w in weights:
        out.append(duration * acc / total)
        acc += w
    return out


class _ClipSession:
    """State of one Hebrew/mixed/translated read (a speak(), seek or stream). Each session has
    its own cancel event and MCI aliases so a stopping session can never interfere with its
    successor. Open-ended (streamed) sessions accept more text until finish() is called."""

    _ids = itertools.count(1)

    def __init__(self, text: str, chunks: List[SpeechChunk], word_starts: List[int], word_counts: List[int],
                 open_ended: bool = False, play_cue: bool = True):
        self.id = next(self._ids)
        self.text = text
        self.chunks = chunks
        self.word_starts = word_starts  # absolute document word index at each chunk start
        self.word_counts = word_counts  # document words inside each chunk
        self.cancel = threading.Event()
        self.aliases = (f"read_aloud_tts_{self.id}_a", f"read_aloud_tts_{self.id}_b")
        self.current: Optional[_Clip] = None
        self.prepared: Optional[_Clip] = None
        self.current_pos_ms: int = 0  # updated on ClipPlayer thread for thread-safe word lookup
        self.played_any = False
        self.play_cue = play_cue
        self.timings: Dict[str, float] = {}
        self.open_ended = open_ended
        self.finished = not open_ended
        self.lock = threading.Lock()  # guards text/chunks appends of open-ended sessions
        # Set while everything appended so far has been spoken (open-ended reads wait on it to
        # know that reading has reached the point where more text is needed, e.g. an image).
        self.drained = threading.Event()
        self.t0 = time.perf_counter()
        self.base_word_index = 0  # document word index of the first word of `text`


class StreamHandle:
    """Feeds text into an open-ended read (used by Ctrl+Alt+T: translated sentences are
    appended as they are produced while earlier ones are already playing).

    Word navigation during the stream does not end it: the engine moves the handle to the new
    read that starts at the seek point (see SpeechEngine.seek_and_play), so text appended later
    still lands in the read that is playing. `text` is always the whole translated text."""

    def __init__(self, engine: "SpeechEngine", session: _ClipSession):
        self._engine = engine
        self._session = session
        self._prefix = ""  # text before the current session's start (after a seek)
        self._lock = threading.Lock()

    @property
    def cancelled(self) -> bool:
        return self._session.cancel.is_set()

    @property
    def text(self) -> str:
        return self._prefix + self._session.text

    def append(self, text: str) -> bool:
        with self._lock:
            return self._engine._append_to_session(self._session, text)

    @property
    def is_drained(self) -> bool:
        """True when everything appended so far has been spoken (nothing left to play)."""
        return self._session.drained.is_set()

    def finish(self) -> None:
        with self._lock:
            with self._session.lock:
                self._session.finished = True

    def timings(self) -> Dict[str, float]:
        return dict(self._session.timings)

    def _owns(self, session: Optional[_ClipSession]) -> bool:
        return session is not None and session is self._session and not session.finished


class SpeechEngine:
    """Bilingual (Hebrew/English) speech engine. Everything runs on this computer.

    - Pure-English text (any text without Hebrew letters) is spoken directly by the local
      Windows SAPI5 voice, with native word tracking.
    - Hebrew and mixed Hebrew/English text is spoken in fluent sentence/clause sized chunks by
      local voices (see src.local_voices): Hebrew by the Piper "shaul" neural voice when the
      optional Hebrew voice component is installed, otherwise by the Windows voice Asaf;
      English runs inside Hebrew text by the local SAPI5 English voice. Chunks are synthesized
      ahead of playback (prefetch) on one worker thread, written as WAV clips and played with
      gapless hand-off between two MCI aliases. A soft processing cue plays while audio is
      being prepared.
    - No network access of any kind is used.
    """

    def __init__(
        self,
        processing_cue: Optional[ProcessingCue] = None,
        synthesizer: Optional[Callable[[str, str, int], SynthResult]] = None,
        mci_send: Optional[Callable[..., int]] = None,
        chunk_ramp: Tuple[int, ...] = DEFAULT_CHUNK_RAMP,
        voices: Optional[LocalVoices] = None,
    ):
        pythoncom.CoInitialize()
        self._voice = win32com.client.Dispatch("SAPI.SpVoice")
        self._lock = threading.Lock()
        self._is_external_speaking = False
        self._is_paused = False
        self._mci_send = mci_send or ctypes.windll.winmm.mciSendStringW
        self._sapi_base_char_offset: int = 0
        self._last_word_index: int = 0
        self._current_text: str = ""
        self._rate_cache: int = self._voice.Rate
        self.cue = processing_cue or ProcessingCue()
        self.chunk_ramp = chunk_ramp
        self.voices = voices if voices is not None else (LocalVoices() if synthesizer is None else None)
        # synthesizer(lang, text, rate) -> SynthResult; always called on the synthesis worker.
        self._synthesize_once = synthesizer or self.voices.synthesize
        self._executor = self._new_executor()
        self._inflight = 0  # synthesis jobs currently running on self._executor
        self._inflight_lock = threading.Lock()
        self._cache: "OrderedDict[Tuple[str, str, int, str], SynthResult]" = OrderedDict()
        self._cache_lock = threading.Lock()
        self._session: Optional[_ClipSession] = None
        self._session_lock = threading.Lock()
        self._stream: Optional[StreamHandle] = None  # the latest Ctrl+Alt+T stream
        self._worker: Optional[threading.Thread] = None
        self.last_session_timings: Dict[str, float] = {}

    @staticmethod
    def _new_executor() -> concurrent.futures.ThreadPoolExecutor:
        return concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="LocalTTS", initializer=pythoncom.CoInitialize
        )

    def _fresh_executor_if_busy(self) -> None:
        """A running synthesis (e.g. a prefetched chunk of the read that was just stopped, or
        skipped away from) cannot be interrupted. Instead of making the new read wait behind it,
        retire that worker (it finishes its one job, then exits) and use a fresh one."""
        with self._inflight_lock:
            if self._inflight == 0:
                return
            old = self._executor
            self._executor = self._new_executor()
            self._inflight = 0
        old.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------ text helpers
    def is_hebrew(self, text: Optional[str]) -> bool:
        """Return True if text contains any Hebrew characters (Unicode ֐-׿)."""
        if not text:
            return False
        return any("֐" <= c <= "׿" for c in text)

    def uses_clip_pipeline(self, text: Optional[str]) -> bool:
        """True for text read by the chunked local-voice pipeline (text with Hebrew letters).
        Pure English is spoken directly by SAPI5."""
        return self.is_hebrew(text)

    def segment_bilingual_text(self, text: str) -> List[Tuple[str, str]]:
        """Segments text into contiguous language runs ('he' or 'en') for native pronunciation.
        Returns a list of (lang, text) tuples covering the text in order."""
        if not text or not text.strip():
            return []
        return [(r.lang, text[r.start : r.end]) for r in split_language_runs(text)]

    def plan_chunks(self, text: str) -> List[SpeechChunk]:
        """Fluent sentence/clause sized speech chunks (see src.text_chunker)."""
        return plan_speech_chunks(text, ramp=self.chunk_ramp)

    # ------------------------------------------------------------------ warm-up / notices
    def warm_up_async(self) -> Optional[concurrent.futures.Future]:
        """Load the local voices (Piper + renikud) in the background so the first read is fast."""
        if self.voices is None:
            return None

        def warm() -> None:
            self.voices.warm_up()
            self._warm_up_player()

        return self._executor.submit(warm)

    def _warm_up_player(self) -> None:
        """Open (never play) a tiny silent clip once: the first MCI open of a process pays a
        ~0.1 s one-time media-stack initialization that would otherwise delay the first read."""
        path = None
        try:
            with tempfile.NamedTemporaryFile(prefix="read_aloud_tts_warm_", suffix=".wav", delete=False) as f:
                f.write(pcm_to_wav(b"\x00\x00" * 2205, 22050))
                path = f.name
            if self._mci(f'open "{path}" type mpegvideo alias read_aloud_tts_warmup') == 0:
                self._mci("close read_aloud_tts_warmup")
        except Exception as e:
            logging.debug(f"Player warm-up failed: {e!r}")
        finally:
            if path:
                self._remove_file(path)

    def has_hebrew_voice(self) -> bool:
        return True if self.voices is None else self.voices.has_hebrew_voice()

    def say_notice(self, text: str) -> None:
        """Speak a short spoken notice (English via SAPI5, Hebrew via the local Hebrew voice),
        interrupting any current speech."""
        logging.info(f"Spoken notice: {text}")
        self.stop()
        if self.uses_clip_pipeline(text) and self.has_hebrew_voice():
            self._start_clips(text.strip(), base_word_index=0, async_mode=True, play_cue=False)
            return
        with self._lock:
            pythoncom.CoInitialize()
            self._voice.Speak(text, SVS_PURGE_BEFORE_SPEAK | SVS_FLAGS_ASYNC)

    # ------------------------------------------------------------------ SAPI properties
    def get_voices(self) -> List[str]:
        """Return the names/descriptions of all installed Windows SAPI voices."""
        with self._lock:
            voices = self._voice.GetVoices()
            return [voices.Item(i).GetDescription() for i in range(voices.Count)]

    def set_voice_by_name(self, name: str) -> bool:
        """Select a voice matching the given name or description."""
        with self._lock:
            voices = self._voice.GetVoices()
            for i in range(voices.Count):
                voice_token = voices.Item(i)
                if name.lower() in voice_token.GetDescription().lower():
                    self._voice.Voice = voice_token
                    if self.voices is not None:
                        self.voices.english_voice_name = name
                    return True
            return False

    def set_rate(self, rate: int) -> None:
        """Set speech speed. Valid range is -10 to 10. Clip speech applies it from the next
        chunk (already-prepared chunks with the old speed are re-synthesized)."""
        clamped = max(-10, min(10, rate))
        with self._lock:
            self._voice.Rate = clamped
        self._rate_cache = clamped

    def get_rate(self) -> int:
        """Return current rate setting (-10 to 10)."""
        with self._lock:
            return self._voice.Rate

    def set_volume(self, volume: int) -> None:
        """Set speech volume. Valid range is 0 to 100."""
        clamped = max(0, min(100, volume))
        with self._lock:
            self._voice.Volume = clamped

    def get_volume(self) -> int:
        """Return current volume setting (0 to 100)."""
        with self._lock:
            return self._voice.Volume

    # ------------------------------------------------------------------ state
    def is_speaking(self) -> bool:
        """Return True if speech is active (SAPI, or a clip read including its preparation)."""
        if self._is_external_speaking:
            return True
        with self._lock:
            try:
                return self._voice.Status.RunningState == 2
            except Exception:
                return False

    def is_paused(self) -> bool:
        """Return True if speech is currently paused."""
        return self._is_paused

    def _mci(self, command: str, buf: Any = None, size: int = 0) -> int:
        try:
            return self._mci_send(command, buf, size, 0)
        except Exception as e:
            logging.debug(f"MCI command failed ({command}): {e}")
            return -1

    def _mci_query(self, command: str) -> str:
        buf = ctypes.create_unicode_buffer(128)
        self._mci(command, buf, 128)
        return buf.value

    def _active_alias(self) -> Optional[str]:
        session = self._session
        if session is not None and session.current is not None:
            return session.current.alias
        return None

    def pause(self) -> bool:
        """Pause speech playback if currently speaking."""
        if self._is_paused:
            return False

        if self._is_external_speaking:
            alias = self._active_alias()
            if alias:
                self._mci(f"pause {alias}")
            self._is_paused = True
            self.cue.stop()
            return True
        with self._lock:
            try:
                pythoncom.CoInitialize()
                self._voice.Pause()
                self._is_paused = True
                return True
            except Exception as e:
                logging.error(f"Error pausing SAPI voice: {e}")
                return False

    def resume(self) -> bool:
        """Resume speech playback if currently paused."""
        if not self._is_paused:
            return False

        if self._is_external_speaking:
            alias = self._active_alias()
            if alias:
                self._mci(f"resume {alias}")
            self._is_paused = False
            return True
        with self._lock:
            try:
                pythoncom.CoInitialize()
                self._voice.Resume()
                self._is_paused = False
                return True
            except Exception as e:
                logging.error(f"Error resuming SAPI voice: {e}")
                return False

    def toggle_pause(self) -> bool:
        """Toggle between paused and resumed states. Return True if paused, False if resumed/inactive."""
        if self._is_paused:
            self.resume()
            return False
        elif self.is_speaking():
            self.pause()
            return True
        return False

    # ------------------------------------------------------------------ word tracking
    def get_last_word_index(self) -> int:
        """Return the last known word index."""
        return self._last_word_index

    def _clip_word_index(self, session: _ClipSession) -> int:
        clip = session.current
        if clip is None:
            return self._last_word_index
        base = session.word_starts[clip.index]
        count = max(1, session.word_counts[clip.index])
        try:
            pos_s = int(self._mci_query(f"status {clip.alias} position")) / 1000.0
        except ValueError:
            # Windows MCI aliases are thread-affine; fall back to the position tracked by ClipPlayer.
            pos_s = max(0, getattr(session, "current_pos_ms", 0)) / 1000.0
        starts = clip.result.word_starts
        if clip.word_starts_used is not None:
            starts = starts[: max(1, clip.word_starts_used)]
        if starts:
            local = max(0, bisect.bisect_right(starts, pos_s) - 1)
            # Estimated word timings and document words may tokenize slightly differently.
            local = int(local * count / max(1, len(starts)))
        else:
            dur = max(0.001, clip.length_ms / 1000.0)
            local = int(count * min(1.0, pos_s / dur))
        return base + max(0, min(count - 1, local))

    def get_current_word_index(self, doc: Any = None) -> int:
        """Return the current word index being spoken or last reached."""
        if doc is None or getattr(doc, "total_words", 0) == 0:
            return self._last_word_index

        session = self._session
        if self._is_external_speaking and session is not None:
            idx = self._clip_word_index(session)
            self._last_word_index = max(0, min(idx, doc.total_words - 1))
            return self._last_word_index

        with self._lock:
            try:
                if self._voice.Status.RunningState == 2:
                    char_offset = self._sapi_base_char_offset + self._voice.Status.InputWordPosition
                    self._last_word_index = doc.get_word_index_by_char_offset(char_offset)
            except Exception:
                pass
        return self._last_word_index

    def seek_and_play(self, doc: Any, word_index: int) -> bool:
        """Seek speech to target word index and resume playback."""
        if doc is None or getattr(doc, "total_words", 0) == 0:
            return False

        clamped_idx = doc.clamp_word_index(word_index)
        self._last_word_index = clamped_idx
        char_offset = doc.get_char_offset_for_word_index(clamped_idx)

        # A Ctrl+Alt+T translation is still streaming in: continue the stream from the seek
        # point instead of ending it (otherwise the untranslated rest would be dropped).
        if self._seek_within_stream(doc, clamped_idx):
            return True

        # Hebrew / bilingual document (local clip pipeline)
        if self.uses_clip_pipeline(doc.raw_text):
            self.stop()
            self._start_clips(doc.raw_text[char_offset:], base_word_index=clamped_idx, async_mode=True)
            self._last_word_index = clamped_idx
            return True

        # Pure English (direct SAPI5)
        self._sapi_base_char_offset = char_offset
        slice_text = doc.raw_text[char_offset:]
        with self._lock:
            pythoncom.CoInitialize()
            try:
                self._voice.Resume()
            except Exception:
                pass
            self._voice.Speak(slice_text, SVS_PURGE_BEFORE_SPEAK | SVS_FLAGS_ASYNC)
        self._is_paused = False
        return True

    def _seek_within_stream(self, doc: Any, word_index: int) -> bool:
        handle = self._stream
        if handle is None:
            return False
        with handle._lock:  # no append can slip between reading the text and moving the stream
            old = self._session
            if not handle._owns(old):
                return False
            full = handle.text
            if not full.startswith(doc.raw_text):
                return False  # the document is not this stream's text
            char_offset = doc.get_char_offset_for_word_index(word_index)
            new = self._build_session(full[char_offset:], word_index)
            new.open_ended, new.finished = True, False
            handle._session = new
            handle._prefix = full[:char_offset]
            self.stop()  # ends the old read only; the handle already points at the new one
            self._activate(new, async_mode=True)
        self._last_word_index = word_index
        logging.info(f"Seek to word {word_index} inside a translation that is still streaming.")
        return True

    # ------------------------------------------------------------------ synthesis
    def _cache_get(self, key: Tuple[str, str, int, str]) -> Optional[SynthResult]:
        with self._cache_lock:
            res = self._cache.get(key)
            if res is not None:
                self._cache.move_to_end(key)
            return res

    def _cache_put(self, key: Tuple[str, str, int, str], res: SynthResult) -> None:
        with self._cache_lock:
            self._cache[key] = res
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_MAX_ENTRIES:
                self._cache.popitem(last=False)

    def _synthesize(self, lang: str, text: str, rate: int, cancel: threading.Event) -> Optional[SynthResult]:
        """Runs on the synthesis worker. Cached per (lang, text, rate, voice backend)."""
        if cancel.is_set():
            return None
        executor = self._executor
        with self._inflight_lock:
            self._inflight += 1
        try:
            return self._synthesize_cached(lang, text, rate)
        finally:
            with self._inflight_lock:
                if self._executor is executor:
                    self._inflight -= 1

    def _synthesize_cached(self, lang: str, text: str, rate: int) -> SynthResult:
        tag = self.voices.cache_tag(lang) if self.voices is not None else ""
        key = (lang, text, rate, tag)
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        res = self._synthesize_once(lang, text, rate)
        if res is None or not res.pcm:
            raise RuntimeError("no audio produced")
        tag = self.voices.cache_tag(lang) if self.voices is not None else ""  # may change on first load
        self._cache_put((lang, text, rate, tag), res)
        return res

    # ------------------------------------------------------------------ clip sessions
    def _plan_word_ranges(self, full_text: str, chunks: List[SpeechChunk], base_word_index: int):
        from src.text_model import TextDocument

        span_starts = [s.char_start for s in TextDocument(full_text).spans]
        word_starts, word_counts = [], []
        for c in chunks:
            lo = bisect.bisect_left(span_starts, c.char_start)
            hi = bisect.bisect_left(span_starts, c.char_end)
            word_starts.append(base_word_index + lo)
            word_counts.append(max(1, hi - lo))
        return word_starts, word_counts

    def _build_session(self, text: str, base_word_index: int, play_cue: bool = True) -> _ClipSession:
        chunks = self.plan_chunks(text)
        word_starts, word_counts = self._plan_word_ranges(text, chunks, base_word_index)
        session = _ClipSession(text, chunks, word_starts, word_counts, play_cue=play_cue)
        session.base_word_index = base_word_index
        return session

    def _activate(self, session: _ClipSession, async_mode: bool) -> None:
        self._fresh_executor_if_busy()
        with self._session_lock:
            self._session = session
        self._is_external_speaking = True
        self._is_paused = False
        if async_mode:
            self._worker = threading.Thread(target=self._run_session, args=(session,), daemon=True, name="ClipPlayer")
            self._worker.start()
        else:
            self._run_session(session)

    def _start_clips(self, text: str, base_word_index: int, async_mode: bool, play_cue: bool = True) -> None:
        self._activate(self._build_session(text, base_word_index, play_cue=play_cue), async_mode)

    def start_stream(self) -> StreamHandle:
        """Start an open-ended read: the processing cue plays until text arrives via
        StreamHandle.append(); playback ends after StreamHandle.finish() and the last chunk."""
        self.stop()
        self._current_text = ""
        self._sapi_base_char_offset = 0
        self._last_word_index = 0
        session = _ClipSession("", [], [], [], open_ended=True)
        handle = StreamHandle(self, session)
        self._stream = handle
        self._activate(session, async_mode=True)
        return handle

    def _append_to_session(self, session: _ClipSession, text: str) -> bool:
        text = (text or "").strip()
        if not text or session.cancel.is_set():
            return False
        with session.lock:
            if session.finished:
                return False
            sep = " " if session.text else ""
            offset = len(session.text) + len(sep)
            full = session.text + sep + text
            planned = self.plan_chunks(text)
            shifted = [
                SpeechChunk(c.lang, c.text, c.char_start + offset, c.char_end + offset, c.break_after) for c in planned
            ]
            starts, counts = self._plan_word_ranges(full, shifted, session.base_word_index)
            session.text = full
            session.drained.clear()
            session.chunks.extend(shifted)
            session.word_starts.extend(starts)
            session.word_counts.extend(counts)
        return True

    def _write_clip(self, session: _ClipSession, idx: int, res: SynthResult, rate: int) -> Optional[_Clip]:
        chunk = session.chunks[idx]
        is_last = idx == len(session.chunks) - 1 and session.finished
        pad = 0.05 if is_last else TAIL_MARGIN_SECONDS.get(chunk.break_after, TAIL_MARGIN_SECONDS[0])
        with tempfile.NamedTemporaryFile(prefix="read_aloud_tts_", suffix=".wav", delete=False) as f:
            f.write(pcm_to_wav(res.pcm, res.sample_rate, pad))
            path = f.name
        # Always open into the alias the playing clip is NOT using (a skipped chunk must not
        # make the next clip reuse, and close, the alias that is still playing).
        busy = session.current.alias if session.current is not None else None
        alias = session.aliases[1] if busy == session.aliases[0] else session.aliases[0]
        self._mci(f"close {alias}")
        ret = self._mci(f'open "{path}" type mpegvideo alias {alias}')
        if ret != 0:
            logging.error(f"MCI open failed with code: {ret}")
            self._remove_file(path)
            return None
        try:
            length_ms = int(self._mci_query(f"status {alias} length"))
        except ValueError:
            length_ms = 0
        return _Clip(idx, alias, path, length_ms, res, rate)

    @staticmethod
    def _remove_file(path: str) -> None:
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass

    def _close_clip(self, clip: Optional[_Clip]) -> None:
        if clip is None:
            return
        self._mci(f"close {clip.alias}")
        self._remove_file(clip.path)

    def _fallback_to_sapi(self, session: _ClipSession, from_chunk: int) -> None:
        remaining = session.text[session.chunks[from_chunk].char_start :] if session.chunks else session.text
        logging.error("Local voice synthesis failed. Falling back to direct SAPI speech.")
        with self._session_lock:
            if self._session is session:
                self._is_external_speaking = False
        with self._lock:
            self._voice.Speak(remaining, SVS_PURGE_BEFORE_SPEAK | SVS_FLAGS_ASYNC)

    def _split_for_speed_change(self, session: _ClipSession, cur: _Clip) -> bool:
        """The speed changed while `cur` plays: cut it at a word boundary just ahead and turn the
        rest of its chunk into a new chunk (synthesized at the new speed), so the change is
        heard within about half a second instead of at the next sentence. Returns True if the
        chunk list changed."""
        from src.text_model import TextDocument

        try:
            pos_s = int(self._mci_query(f"status {cur.alias} position")) / 1000.0
        except ValueError:
            return False
        i = cur.index
        chunk = session.chunks[i]
        words = word_spans(chunk.text)
        times = estimated_word_times(cur.result, chunk.text)
        target = pos_s + SPEED_SWITCH_LEAD_SECONDS
        k = next((j for j in range(1, len(words)) if times[j] >= target), None)
        if k is None:
            return False  # near the end of this clip: the next chunk already uses the new speed
        cut_s = max(pos_s + 0.1, quietest_point(cur.result.pcm, cur.result.sample_rate, times[k]))
        split_char = chunk.char_start + words[k][0]
        head = SpeechChunk(chunk.lang, chunk.text[: words[k - 1][1]], chunk.char_start,
                           chunk.char_start + words[k - 1][1], 0)
        tail = SpeechChunk(chunk.lang, chunk.text[words[k][0] :], split_char, chunk.char_end, chunk.break_after)
        with session.lock:
            span_starts = [sp.char_start for sp in TextDocument(session.text).spans]
            base = session.word_starts[i] - bisect.bisect_left(span_starts, chunk.char_start)
            head_count = max(1, bisect.bisect_left(span_starts, split_char) - bisect.bisect_left(span_starts, chunk.char_start))
            tail_lo = bisect.bisect_left(span_starts, split_char)
            tail_hi = bisect.bisect_left(span_starts, chunk.char_end)
            session.chunks[i] = head
            session.chunks.insert(i + 1, tail)
            session.word_counts[i] = head_count
            session.word_starts.insert(i + 1, base + tail_lo)
            session.word_counts.insert(i + 1, max(1, tail_hi - tail_lo))
        cur.end_ms = int(cut_s * 1000)
        cur.word_starts_used = sum(1 for t in cur.result.word_starts if t < cut_s) if cur.result.word_starts else None
        logging.info(f"Speed change: switching at word {k} of the current chunk ({cut_s:.2f}s into the clip).")
        return True

    def _run_session(self, session: _ClipSession) -> None:
        """Prefetch chunks on the synthesis worker, keep the next clip opened in a second MCI
        alias, and hand off between clips without gaps. Plays the processing cue whenever
        nothing is audible because audio is still being prepared."""
        pythoncom.CoInitialize()
        cancel = session.cancel
        chunks = session.chunks
        futures: Dict[int, Tuple[concurrent.futures.Future, int]] = {}
        next_idx = 0  # next chunk to open (prepare)
        t0 = session.t0
        session.timings = {}
        stall_started: Optional[float] = None
        try:
            if not chunks and not session.open_ended:
                return
            if session.play_cue:
                self.cue.start(session)
            while not cancel.is_set():
                rate = self._rate_cache
                with session.lock:
                    n = len(chunks)
                    finished = session.finished

                # 1. Speed changed: switch inside the playing clip (see _split_for_speed_change),
                #    and drop prefetched audio made with the old speed.
                cur = session.current
                if cur is not None and cur.rate != rate and cur.end_ms is None:
                    if self._split_for_speed_change(session, cur):
                        for fut, _ in futures.values():
                            fut.cancel()
                        futures.clear()  # chunk indices after the playing one have shifted
                        # An old-speed synthesis may still be running (it cannot be interrupted):
                        # do not let the new-speed remainder queue behind it.
                        self._fresh_executor_if_busy()
                        if session.prepared is not None:
                            self._close_clip(session.prepared)
                            session.prepared = None
                        next_idx = cur.index + 1
                        continue
                for idx in [i for i, (_, r) in futures.items() if r != rate]:
                    futures.pop(idx)[0].cancel()
                if session.prepared is not None and session.prepared.rate != rate:
                    next_idx = session.prepared.index
                    self._close_clip(session.prepared)
                    session.prepared = None

                # 2. Keep up to PREFETCH_AHEAD chunks requested beyond the playing one.
                for idx in range(next_idx, min(n, next_idx + PREFETCH_AHEAD)):
                    if idx not in futures:
                        c = chunks[idx]
                        futures[idx] = (self._executor.submit(self._synthesize, c.lang, c.text, rate, cancel), rate)

                # 3. Open the next clip as soon as its audio is ready.
                if session.prepared is None and next_idx < n and futures[next_idx][0].done():
                    fut, used_rate = futures.pop(next_idx)
                    try:
                        res = fut.result()
                    except Exception as e:
                        res = None
                        logging.error(f"Local TTS chunk {next_idx} failed: {e!r}")
                    if cancel.is_set():
                        break
                    clip = self._write_clip(session, next_idx, res, used_rate) if res and res.pcm else None
                    if clip is None:
                        if not session.played_any and session.current is None and not session.open_ended:
                            self.cue.stop(session)
                            self._fallback_to_sapi(session, next_idx)
                            return
                        logging.warning(f"Skipping chunk {next_idx} after synthesis failure.")
                    else:
                        session.prepared = clip
                        session.timings.setdefault("first_ready", time.perf_counter() - t0)
                    next_idx += 1
                    continue

                # 4. Drive playback.
                cur = session.current
                handoff = False
                if cur is not None:
                    mode = self._mci_query(f"status {cur.alias} mode").lower()
                    # Windows MCI aliases are thread-affine: enforce pause/resume on this owning
                    # ClipPlayer thread so Ctrl+Alt+Space works reliably every time.
                    if self._is_paused:
                        if mode == "playing":
                            self._mci(f"pause {cur.alias}")
                        self.cue.stop(session)
                        cancel.wait(PLAYER_POLL_SECONDS)
                        continue
                    if mode == "paused":
                        self._mci(f"resume {cur.alias}")
                        mode = "playing"
                    if mode == "playing":
                        end_ms = cur.end_ms if cur.end_ms is not None else cur.length_ms
                        try:
                            pos = int(self._mci_query(f"status {cur.alias} position"))
                            session.current_pos_ms = pos
                        except ValueError:
                            pos = session.current_pos_ms
                        if session.prepared is None:
                            if cur.end_ms is not None and pos >= cur.end_ms:
                                # Re-synthesized remainder not ready yet: stop at the cut
                                # rather than repeat words; the cue covers the short wait.
                                self._close_clip(cur)
                                session.current = None
                                continue
                            cancel.wait(PLAYER_POLL_SECONDS)
                            continue
                        if end_ms - pos > HANDOFF_REMAINING_MS:
                            cancel.wait(PLAYER_POLL_SECONDS)
                            continue
                        handoff = True
                    if not handoff:
                        # Finished.
                        self._close_clip(cur)
                        session.current = None

                if self._is_paused:
                    self.cue.stop(session)
                    cancel.wait(PLAYER_POLL_SECONDS)
                    continue

                nxt = session.prepared
                if nxt is not None:
                    self.cue.stop(session)
                    self._mci(f"play {nxt.alias}")
                    session.prepared = None
                    session.current = nxt
                    session.current_pos_ms = 0
                    session.played_any = True
                    session.timings.setdefault("first_audio", time.perf_counter() - t0)
                    self._last_word_index = session.word_starts[nxt.index]
                    if stall_started is not None:
                        session.timings["stall_seconds"] = session.timings.get("stall_seconds", 0.0) + (
                            time.perf_counter() - stall_started
                        )
                        stall_started = None
                    if handoff and cur is not None:
                        self._close_clip(cur)
                    continue

                if session.current is None:
                    if next_idx >= n and finished:
                        break  # all chunks played
                    if next_idx >= n:
                        with session.lock:
                            if next_idx >= len(chunks):
                                session.drained.set()
                    # Nothing audible and the next chunk is not ready yet: stall.
                    if session.played_any and stall_started is None:
                        stall_started = time.perf_counter()
                        session.timings["stall_count"] = session.timings.get("stall_count", 0) + 1
                    if session.play_cue:
                        self.cue.start(session)
                cancel.wait(PLAYER_POLL_SECONDS)

            session.timings["total"] = time.perf_counter() - t0
        except Exception as e:
            logging.error(f"Local clip pipeline failed: {e!r}")
            if not session.played_any and not cancel.is_set() and session.chunks:
                try:
                    self.cue.stop(session)
                    self._fallback_to_sapi(session, 0)
                except Exception as e2:
                    logging.error(f"SAPI fallback failed: {e2}")
        finally:
            self.cue.stop(session)
            for fut, _ in futures.values():
                fut.cancel()
            self._close_clip(session.current)
            self._close_clip(session.prepared)
            session.current = session.prepared = None
            self.last_session_timings = dict(session.timings)
            with self._session_lock:
                if self._session is session:
                    self._is_external_speaking = False
                    self._is_paused = False

    # ------------------------------------------------------------------ public speak/stop
    def speak(self, text: str, async_mode: bool = True, play_cue: bool = True) -> bool:
        """Speak given text aloud in Hebrew or English automatically."""
        if not text or not text.strip():
            return False

        # First stop any currently playing audio
        self.stop()

        clean_text = text.strip()
        if clean_text != self._current_text:
            self._current_text = clean_text
            self._sapi_base_char_offset = 0
            self._last_word_index = 0

        # Hebrew or mixed Hebrew/English: local clip pipeline
        if self.uses_clip_pipeline(clean_text):
            self._start_clips(clean_text, base_word_index=0, async_mode=async_mode, play_cue=play_cue)
            return True

        # Pure English: direct local SAPI5
        flags = SVS_PURGE_BEFORE_SPEAK
        if async_mode:
            flags |= SVS_FLAGS_ASYNC

        with self._lock:
            pythoncom.CoInitialize()
            self._voice.Speak(clean_text, flags)
            return True

    def stop(self) -> None:
        """Immediately cancel and stop any currently active speech (and the processing cue)."""
        with self._session_lock:
            session = self._session
            self._session = None
            self._is_external_speaking = False
        self._is_paused = False
        if session is not None:
            session.cancel.set()
            for alias in session.aliases:
                self._mci(f"stop {alias}")
        self.cue.stop()

        with self._lock:
            pythoncom.CoInitialize()
            try:
                self._voice.Resume()
            except Exception:
                pass
            self._voice.Speak("", SVS_PURGE_BEFORE_SPEAK | SVS_FLAGS_ASYNC)

    def wait_until_done(self, timeout: float = 30.0) -> bool:
        """Block until the current clip player thread finishes (used by tests/benchmarks)."""
        worker = self._worker
        if worker is None:
            return True
        worker.join(timeout)
        return not worker.is_alive()

    def cleanup(self) -> None:
        """Clean up audio devices and temporary files."""
        self.stop()
        self.wait_until_done(2.0)
        self._executor.shutdown(wait=False, cancel_futures=True)
