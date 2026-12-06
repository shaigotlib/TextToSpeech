import threading
import asyncio
import concurrent.futures
import os
import tempfile
import ctypes
import logging
import bisect
import itertools
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple
import win32com.client
import pythoncom

from src.text_chunker import (
    BREAK_CLAUSE,
    BREAK_SENTENCE,
    DEFAULT_CHUNK_RAMP,
    SpeechChunk,
    plan_speech_chunks,
    split_language_runs,
)
from src.mp3_utils import trim_mp3_tail
from src.processing_cue import ProcessingCue

try:
    import edge_tts
    EDGE_TTS_AVAILABLE = True
except ImportError:
    EDGE_TTS_AVAILABLE = False

# SAPI 5 Flags
SVS_FLAGS_ASYNC = 1
SVS_PURGE_BEFORE_SPEAK = 2

# Default natural neural voices
DEFAULT_HEBREW_VOICE = "he-IL-HilaNeural"
DEFAULT_ENGLISH_NEURAL_VOICE = "en-US-JennyNeural"

# --- Neural pipeline tuning (values chosen from measurements against the edge-tts service) ---
# At most this many chunk requests in flight; more parallel connections get throttled.
MAX_CONCURRENT_REQUESTS = 2
# How many chunks ahead of the playing one are synthesized.
PREFETCH_AHEAD = 2
# If a request has produced no audio bytes after this long, a duplicate (hedged) request is
# started and whichever finishes first wins. Typical first byte is ~0.8s; tails reach 4-12s.
HEDGE_AFTER_SECONDS = 1.6
# Tighter hedge for the very first chunk of a read: nothing is playing yet.
FIRST_CHUNK_HEDGE_AFTER_SECONDS = 1.2
# Hard per-attempt timeout and retry count (the service intermittently returns no audio).
REQUEST_TIMEOUT_SECONDS = 15.0
REQUEST_ATTEMPTS = 3
# Silence kept after the last spoken word of a chunk, by the kind of break that follows.
# (Raw clips carry ~1s of trailing silence, which made chunked playback choppy.)
TAIL_MARGIN_SECONDS = {BREAK_SENTENCE: 0.30, BREAK_CLAUSE: 0.17, 0: 0.07}
MP3_DECODER_DELAY_SECONDS = 0.03
# Start the next prepared clip when the current one has this little left (gapless hand-off).
HANDOFF_REMAINING_MS = 25
PLAYER_POLL_SECONDS = 0.015
CACHE_MAX_ENTRIES = 96


@dataclass
class SynthResult:
    audio: bytes
    word_starts: List[float] = field(default_factory=list)  # seconds, per spoken word
    speech_end: Optional[float] = None  # seconds; end of last spoken word


@dataclass
class _Clip:
    index: int
    alias: str
    path: str
    length_ms: int
    result: SynthResult
    rate_str: str


class _NeuralSession:
    """State of one Hebrew/bilingual read (a speak() or seek). Each session has its own cancel
    event and MCI aliases so a stopping session can never interfere with its successor."""

    _ids = itertools.count(1)

    def __init__(self, text: str, chunks: List[SpeechChunk], word_starts: List[int], word_counts: List[int]):
        self.id = next(self._ids)
        self.text = text
        self.chunks = chunks
        self.word_starts = word_starts  # absolute document word index at each chunk start
        self.word_counts = word_counts  # document words inside each chunk
        self.cancel = threading.Event()
        self.aliases = (f"read_aloud_tts_{self.id}_a", f"read_aloud_tts_{self.id}_b")
        self.current: Optional[_Clip] = None
        self.prepared: Optional[_Clip] = None
        self.played_any = False
        self.timings: Dict[str, float] = {}


class _AsyncLoopThread:
    """A persistent asyncio loop in a daemon thread, reused across reads (no per-read
    thread/loop setup, and clean shutdown of async generators)."""

    def __init__(self) -> None:
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = threading.Lock()

    def _ensure(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and not self._loop.is_closed():
                return self._loop
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def run() -> None:
                asyncio.set_event_loop(loop)
                ready.set()
                loop.run_forever()

            threading.Thread(target=run, daemon=True, name="NeuralTTSLoop").start()
            ready.wait(2.0)
            self._loop = loop
            return loop

    def submit(self, coro: Any) -> concurrent.futures.Future:
        return asyncio.run_coroutine_threadsafe(coro, self._ensure())


class SpeechEngine:
    """Bilingual Windows speech engine supporting Hebrew and English.

    Privacy / connectivity:
    - Pure-English text (any text without Hebrew letters, including numbers- or
      punctuation-only text) is spoken ONLY by the local Windows SAPI5 voice. It is never
      sent to any online service. See `uses_online_voice`.
    - Hebrew and mixed Hebrew/English text is sent, in full (English parts included), to
      Microsoft's online neural voice service via edge-tts, so it needs internet. It is spoken
      in fluent sentence/clause sized chunks with prefetch and gapless playback; English runs
      inside Hebrew text use a native English neural voice. A soft processing cue plays while
      audio is being prepared.
    - Offline / service failure: if the first chunk of a read cannot be synthesized online
      (after all retries; e.g. no internet), the whole text is spoken locally with SAPI5
      instead. SAPI5 can only pronounce Hebrew if a Hebrew SAPI5 voice is installed; the
      standard English Windows voices produce no sound for Hebrew words, so only the English
      words and numbers are heard. If a later chunk fails mid-read, that chunk is skipped.
      If the edge-tts package is not installed, all text is spoken with SAPI5.
    """

    def __init__(
        self,
        processing_cue: Optional[ProcessingCue] = None,
        synthesizer: Optional[Callable[..., Any]] = None,
        mci_send: Optional[Callable[..., int]] = None,
        chunk_ramp: Tuple[int, ...] = DEFAULT_CHUNK_RAMP,
    ):
        pythoncom.CoInitialize()
        self._voice = win32com.client.Dispatch("SAPI.SpVoice")
        self._lock = threading.Lock()
        self._is_external_speaking = False
        self._is_paused = False
        self._winmm = ctypes.windll.winmm
        self._mci_send = mci_send or self._winmm.mciSendStringW
        self._sapi_base_char_offset: int = 0
        self._last_word_index: int = 0
        self._current_text: str = ""
        self._rate_cache: int = self._voice.Rate
        self.cue = processing_cue or ProcessingCue()
        self.chunk_ramp = chunk_ramp
        # synthesizer(text, voice, rate_str) -> awaitable SynthResult (raises on failure)
        self._synthesize_once = synthesizer or self._edge_synthesize_once
        self._loop_thread = _AsyncLoopThread()
        self._request_semaphore: Optional[asyncio.Semaphore] = None
        self._cache: "OrderedDict[Tuple[str, str, str], SynthResult]" = OrderedDict()
        self._cache_lock = threading.Lock()
        self._session: Optional[_NeuralSession] = None
        self._session_lock = threading.Lock()
        self._worker: Optional[threading.Thread] = None
        self.last_session_timings: Dict[str, float] = {}

    # ------------------------------------------------------------------ text helpers
    def is_hebrew(self, text: Optional[str]) -> bool:
        """Return True if text contains any Hebrew characters (Unicode ֐-׿)."""
        if not text:
            return False
        return any("֐" <= c <= "׿" for c in text)

    def uses_online_voice(self, text: Optional[str]) -> bool:
        """True only for text that will be sent to the online neural service: text containing
        Hebrew letters, when edge-tts is installed. Pure-English text always returns False and
        is spoken locally with SAPI5."""
        return EDGE_TTS_AVAILABLE and self.is_hebrew(text)

    def segment_bilingual_text(self, text: str) -> List[Tuple[str, str]]:
        """Segments text into contiguous language runs ('he' or 'en') for native pronunciation.
        Returns a list of (lang, text) tuples covering the text in order."""
        if not text or not text.strip():
            return []
        return [(r.lang, text[r.start : r.end]) for r in split_language_runs(text)]

    def plan_chunks(self, text: str) -> List[SpeechChunk]:
        """Fluent sentence/clause sized speech chunks (see src.text_chunker)."""
        return plan_speech_chunks(text, ramp=self.chunk_ramp)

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
                    return True
            return False

    def set_rate(self, rate: int) -> None:
        """Set speech speed. Valid range is -10 to 10. Neural speech applies it from the next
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

    def _neural_rate_str(self) -> str:
        rate_val = self._rate_cache
        return f"{rate_val * 5:+d}%" if rate_val != 0 else "+0%"

    # ------------------------------------------------------------------ state
    def is_speaking(self) -> bool:
        """Return True if speech is active (SAPI, or a neural read including its preparation)."""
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

    def _neural_word_index(self, session: _NeuralSession) -> int:
        clip = session.current
        if clip is None:
            return self._last_word_index
        base = session.word_starts[clip.index]
        count = max(1, session.word_counts[clip.index])
        try:
            pos_s = int(self._mci_query(f"status {clip.alias} position")) / 1000.0
        except ValueError:
            return base
        starts = clip.result.word_starts
        if starts:
            local = max(0, bisect.bisect_right(starts, pos_s) - 1)
            # edge-tts word boundaries and document words may tokenize slightly differently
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
            idx = self._neural_word_index(session)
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

        # Hebrew / bilingual document (online neural voices)
        if self.uses_online_voice(doc.raw_text):
            self.stop()
            self._start_neural(
                doc.raw_text[char_offset:], base_word_index=clamped_idx, async_mode=True, source_text=doc.raw_text
            )
            self._last_word_index = clamped_idx
            return True

        # Pure English (local SAPI5 only)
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

    # ------------------------------------------------------------------ neural synthesis
    async def _edge_synthesize_once(self, text: str, voice: str, rate_str: str, first_byte: Optional[asyncio.Event] = None) -> SynthResult:
        """One edge-tts request with word boundaries (used for trimming and word tracking)."""
        communicate = edge_tts.Communicate(text, voice, rate=rate_str, boundary="WordBoundary")
        stream = communicate.stream()
        audio: List[bytes] = []
        starts: List[float] = []
        end: Optional[float] = None
        try:
            async for chunk in stream:
                if chunk["type"] == "audio":
                    audio.append(chunk["data"])
                    if first_byte is not None:
                        first_byte.set()
                elif chunk["type"] == "WordBoundary":
                    s = chunk["offset"] / 1e7
                    starts.append(s)
                    end = s + chunk["duration"] / 1e7
        finally:
            try:
                await stream.aclose()
            except Exception:
                pass
        return SynthResult(b"".join(audio), starts, end)

    def _cache_get(self, key: Tuple[str, str, str]) -> Optional[SynthResult]:
        with self._cache_lock:
            res = self._cache.get(key)
            if res is not None:
                self._cache.move_to_end(key)
            return res

    def _cache_put(self, key: Tuple[str, str, str], res: SynthResult) -> None:
        with self._cache_lock:
            self._cache[key] = res
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_MAX_ENTRIES:
                self._cache.popitem(last=False)

    async def _synthesize(
        self,
        text: str,
        voice: str,
        rate_str: str,
        cancel: threading.Event,
        hedge_after: float = HEDGE_AFTER_SECONDS,
    ) -> Optional[SynthResult]:
        """Cached, hedged, retried synthesis of one chunk. Returns None if cancelled."""
        key = (text, voice, rate_str)
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        if self._request_semaphore is None:
            self._request_semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

        async def attempt_once(first_byte: asyncio.Event) -> SynthResult:
            res = await asyncio.wait_for(
                self._call_synth(text, voice, rate_str, first_byte), REQUEST_TIMEOUT_SECONDS
            )
            if not res.audio:
                raise RuntimeError("no audio received")
            return res

        last_error: Optional[BaseException] = None
        for attempt in range(REQUEST_ATTEMPTS):
            if cancel.is_set():
                return None
            async with self._request_semaphore:
                fb = asyncio.Event()
                tasks = {asyncio.ensure_future(attempt_once(fb))}
                hedge_at = time.monotonic() + hedge_after
                hedged = False
                try:
                    while tasks:
                        done, _ = await asyncio.wait(tasks, timeout=0.05, return_when=asyncio.FIRST_COMPLETED)
                        if cancel.is_set():
                            return None
                        for t in done:
                            tasks.discard(t)
                            if t.exception() is None:
                                res = t.result()
                                self._cache_put(key, res)
                                return res
                            last_error = t.exception()
                        if not hedged and tasks and not fb.is_set() and time.monotonic() >= hedge_at:
                            hedged = True
                            fb2 = asyncio.Event()
                            tasks.add(asyncio.ensure_future(attempt_once(fb2)))
                            logging.info(f"Neural TTS slow (>{hedge_after}s, no audio yet); hedging request.")
                finally:
                    for t in tasks:
                        t.cancel()
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)
            logging.warning(f"Neural TTS attempt {attempt + 1} failed: {last_error!r}")
            await asyncio.sleep(0.3 * (attempt + 1))
        raise RuntimeError(f"neural synthesis failed after {REQUEST_ATTEMPTS} attempts: {last_error!r}")

    async def _call_synth(self, text: str, voice: str, rate_str: str, first_byte: asyncio.Event) -> SynthResult:
        if self._synthesize_once == self._edge_synthesize_once:
            return await self._edge_synthesize_once(text, voice, rate_str, first_byte)
        res = await self._synthesize_once(text, voice, rate_str)
        first_byte.set()
        return res

    # ------------------------------------------------------------------ neural session
    def _build_session(self, text: str, base_word_index: int) -> _NeuralSession:
        from src.text_model import TextDocument

        chunks = self.plan_chunks(text)
        span_starts = [s.char_start for s in TextDocument(text).spans]
        word_starts, word_counts = [], []
        for c in chunks:
            lo = bisect.bisect_left(span_starts, c.char_start)
            hi = bisect.bisect_left(span_starts, c.char_end)
            word_starts.append(base_word_index + lo)
            word_counts.append(max(1, hi - lo))
        return _NeuralSession(text, chunks, word_starts, word_counts)

    def _start_neural(
        self, text: str, base_word_index: int, async_mode: bool, source_text: Optional[str] = None
    ) -> None:
        # Hard privacy guard: a read whose source text has no Hebrew (pure English, numbers,
        # punctuation) must never reach the online service.
        if not self.uses_online_voice(source_text if source_text is not None else text):
            raise ValueError("pure-English text must be spoken locally (SAPI5), not online")
        session = self._build_session(text, base_word_index)
        with self._session_lock:
            self._session = session
        self._is_external_speaking = True
        self._is_paused = False
        if async_mode:
            self._worker = threading.Thread(
                target=self._run_session, args=(session,), daemon=True, name="HebrewTTSWorker"
            )
            self._worker.start()
        else:
            self._run_session(session)

    def _write_clip(self, session: _NeuralSession, idx: int, res: SynthResult, rate_str: str) -> Optional[_Clip]:
        chunk = session.chunks[idx]
        audio = res.audio
        is_last = idx == len(session.chunks) - 1
        if res.speech_end is not None and not is_last:
            margin = TAIL_MARGIN_SECONDS.get(chunk.break_after, TAIL_MARGIN_SECONDS[0])
            audio = trim_mp3_tail(audio, res.speech_end + margin + MP3_DECODER_DELAY_SECONDS)
        with tempfile.NamedTemporaryFile(prefix="read_aloud_tts_", suffix=".mp3", delete=False) as f:
            f.write(audio)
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
        return _Clip(idx, alias, path, length_ms, res, rate_str)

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

    def _fallback_to_sapi(self, session: _NeuralSession, from_chunk: int) -> None:
        remaining = session.text[session.chunks[from_chunk].char_start :] if session.chunks else session.text
        logging.error("Neural TTS unavailable. Falling back to SAPI.")
        with self._session_lock:
            if self._session is session:
                self._is_external_speaking = False
        with self._lock:
            self._voice.Speak(remaining, SVS_PURGE_BEFORE_SPEAK | SVS_FLAGS_ASYNC)

    def _run_session(self, session: _NeuralSession) -> None:
        """Prefetch chunks concurrently, keep the next clip opened in a second MCI alias, and
        hand off between clips without gaps. Plays the processing cue whenever nothing is
        audible because audio is still being prepared."""
        pythoncom.CoInitialize()
        cancel = session.cancel
        chunks = session.chunks
        n = len(chunks)
        futures: Dict[int, Tuple[concurrent.futures.Future, str]] = {}
        next_idx = 0  # next chunk to open (prepare)
        t0 = time.perf_counter()
        session.timings = {}
        stall_started: Optional[float] = None
        try:
            if n == 0:
                return
            self.cue.start(session)
            while not cancel.is_set():
                rate_str = self._neural_rate_str()

                # 1. Speed changed: drop prefetched audio made with the old speed.
                for idx in [i for i, (_, r) in futures.items() if r != rate_str]:
                    futures.pop(idx)[0].cancel()
                if session.prepared is not None and session.prepared.rate_str != rate_str:
                    next_idx = session.prepared.index
                    self._close_clip(session.prepared)
                    session.prepared = None

                # 2. Keep up to PREFETCH_AHEAD chunks requested beyond the playing one. Until the
                #    first chunk is ready, request only it: measured, parallel requests from a
                #    freshly started client slow each other down (4-7s instead of ~1.1s).
                ahead = PREFETCH_AHEAD if "first_ready" in session.timings else 1
                for idx in range(next_idx, min(n, next_idx + ahead)):
                    if idx not in futures:
                        lang = chunks[idx].lang
                        voice = DEFAULT_HEBREW_VOICE if lang == "he" else DEFAULT_ENGLISH_NEURAL_VOICE
                        hedge = FIRST_CHUNK_HEDGE_AFTER_SECONDS if not session.played_any else HEDGE_AFTER_SECONDS
                        futures[idx] = (
                            self._loop_thread.submit(
                                self._synthesize(chunks[idx].text, voice, rate_str, cancel, hedge)
                            ),
                            rate_str,
                        )

                # 3. Open the next clip as soon as its audio is ready.
                if session.prepared is None and next_idx < n and futures[next_idx][0].done():
                    fut, used_rate = futures.pop(next_idx)
                    try:
                        res = fut.result()
                    except Exception as e:
                        res = None
                        logging.error(f"Neural TTS chunk {next_idx} failed: {e}")
                    if cancel.is_set():
                        break
                    clip = self._write_clip(session, next_idx, res, used_rate) if res and res.audio else None
                    if clip is None:
                        if not session.played_any and session.current is None:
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
                    if mode == "paused" or (self._is_paused and mode != "playing"):
                        cancel.wait(PLAYER_POLL_SECONDS)
                        continue
                    if mode == "playing":
                        if session.prepared is None:
                            cancel.wait(PLAYER_POLL_SECONDS)
                            continue
                        try:
                            pos = int(self._mci_query(f"status {cur.alias} position"))
                        except ValueError:
                            pos = 0
                        if cur.length_ms - pos > HANDOFF_REMAINING_MS:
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
                    if next_idx >= n:
                        break  # all chunks played
                    # Nothing audible and the next chunk is not ready yet: stall.
                    if session.played_any and stall_started is None:
                        stall_started = time.perf_counter()
                        session.timings["stall_count"] = session.timings.get("stall_count", 0) + 1
                    self.cue.start(session)
                cancel.wait(PLAYER_POLL_SECONDS)

            session.timings["total"] = time.perf_counter() - t0
        except Exception as e:
            logging.error(f"Pipelined neural TTS failed: {e}")
            if not session.played_any and not cancel.is_set():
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
    def speak(self, text: str, async_mode: bool = True) -> bool:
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

        # Hebrew or mixed Hebrew/English: online neural voices (the whole text is sent)
        if self.uses_online_voice(clean_text):
            self._start_neural(clean_text, base_word_index=0, async_mode=async_mode)
            return True

        # Pure English (or edge-tts not installed): local SAPI5 only, nothing leaves the computer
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
        """Block until the current neural worker thread finishes (used by tests/benchmarks)."""
        worker = self._worker
        if worker is None:
            return True
        worker.join(timeout)
        return not worker.is_alive()

    def cleanup(self) -> None:
        """Clean up audio devices and temporary files."""
        self.stop()
        self.wait_until_done(2.0)
