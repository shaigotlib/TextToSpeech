"""Fully local voices that render one speech chunk to PCM. Nothing here touches the network.

- Hebrew: Piper "shaul" + renikud (optional "hebrew-voice" component). If those models are not
  installed or fail to load/synthesize, Hebrew falls back to the Windows voice Asaf, used
  through SAPI5 with its OneCore token (a standard Windows Hebrew speech component).
- English (runs inside Hebrew text, and translated English): the local SAPI5 English voice.

Synthesis runs on the engine's synthesis worker thread(s). SAPI COM voices are created per
thread (thread-local) and never shared; the Piper model is loaded once and shared (onnxruntime
sessions are thread-safe).
"""

import array
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional, Tuple

from src.model_manager import ModelManager

ONECORE_VOICES = r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech_OneCore\Voices"
SAPI_VOICES = r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech\Voices"
SAFT_22KHZ_16BIT_MONO = 22
SAPI_SAMPLE_RATE = 22050
HEBREW_LANGID = "40D"

SILENCE_THRESHOLD = 0.012  # fraction of full scale
LEAD_KEEP_SECONDS = 0.02
TAIL_KEEP_SECONDS = 0.03

BACKEND_PIPER = "piper"
BACKEND_ASAF = "asaf"
BACKEND_SAPI = "sapi"  # default SAPI voice (cannot pronounce Hebrew)


@dataclass
class SynthResult:
    """One synthesized chunk: 16-bit mono PCM (silence trimmed at both ends)."""

    pcm: bytes
    sample_rate: int
    word_starts: List[float] = field(default_factory=list)  # seconds from clip start, per word
    backend: str = ""


def piper_length_scale(rate: int) -> float:
    """Map the app speed (-10..10, SAPI scale) to Piper's length_scale: rate 10 is 2x as fast,
    rate -10 half as fast (Piper stays intelligible in that range)."""
    rate = max(-10, min(10, int(rate)))
    return 1.0 / (2.0 ** (rate / 10.0))


def trim_pcm16(pcm: bytes, sample_rate: int) -> Tuple[bytes, float]:
    """Trim leading/trailing silence of 16-bit mono PCM, keeping a small margin.
    Returns (trimmed pcm, seconds removed from the start). Pure Python (no numpy needed)."""
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    n = len(samples)
    if n == 0:
        return b"", 0.0
    thr = int(32767 * SILENCE_THRESHOLD)
    first = 0
    while first < n and abs(samples[first]) <= thr:
        first += 1
    if first == n:
        return b"", 0.0
    last = n - 1
    while last > first and abs(samples[last]) <= thr:
        last -= 1
    start = max(0, first - int(LEAD_KEEP_SECONDS * sample_rate))
    end = min(n, last + 1 + int(TAIL_KEEP_SECONDS * sample_rate))
    return samples[start:end].tobytes(), start / sample_rate


def estimate_word_starts(weights: List[int], duration: float) -> List[float]:
    total = float(sum(weights)) or 1.0
    starts, acc = [], 0
    for w in weights:
        starts.append(duration * acc / total)
        acc += w
    return starts


def text_word_weights(text: str) -> List[int]:
    return [max(1, len(w)) for w in text.split()]


def _token_language(token: Any) -> str:
    try:
        return str(token.GetAttribute("Language") or "")
    except Exception:
        return ""


class LocalVoices:
    def __init__(
        self,
        models: Optional[ModelManager] = None,
        piper_factory: Optional[Callable[[str, str], Any]] = None,
        dispatch: Optional[Callable[[str], Any]] = None,
    ):
        self.models = models or ModelManager()
        self._piper_factory = piper_factory
        self._dispatch = dispatch
        self._piper: Any = None
        self._piper_failed = False
        self._tls = threading.local()  # per-thread SAPI voices
        self._asaf_available = False
        self._lock = threading.Lock()
        self.english_voice_name: Optional[str] = None  # follows SpeechEngine.set_voice_by_name
        self.warmed_up = threading.Event()

    # ------------------------------------------------------------------ per-thread SAPI state
    def _tls_get(self, name: str, default: Any = None) -> Any:
        return getattr(self._tls, name, default)

    _english = property(lambda self: self._tls_get("english"), lambda self, v: setattr(self._tls, "english", v))
    _asaf = property(lambda self: self._tls_get("asaf"), lambda self, v: setattr(self._tls, "asaf", v))
    _asaf_checked = property(lambda self: self._tls_get("asaf_checked", False),
                             lambda self, v: setattr(self._tls, "asaf_checked", v))
    _english_voice_applied = property(lambda self: self._tls_get("english_applied"),
                                      lambda self, v: setattr(self._tls, "english_applied", v))

    # ------------------------------------------------------------------ COM helpers
    def _com(self, progid: str) -> Any:
        if self._dispatch is not None:
            return self._dispatch(progid)
        import win32com.client

        return win32com.client.Dispatch(progid)

    def _tokens(self, category_id: str) -> List[Any]:
        try:
            cat = self._com("SAPI.SpObjectTokenCategory")
            cat.SetId(category_id, False)
            toks = cat.EnumerateTokens()
            return [toks.Item(i) for i in range(toks.Count)]
        except Exception:
            return []

    def _find_hebrew_token(self) -> Any:
        for cat in (SAPI_VOICES, ONECORE_VOICES):
            for tok in self._tokens(cat):
                langs = [x.strip().upper() for x in _token_language(tok).split(";")]
                if HEBREW_LANGID in langs:
                    return tok
        return None

    # ------------------------------------------------------------------ voices
    def _english_voice(self) -> Any:
        if self._english is None:
            self._english = self._com("SAPI.SpVoice")
        name = self.english_voice_name
        if name and name != self._english_voice_applied:
            try:
                voices = self._english.GetVoices()
                for i in range(voices.Count):
                    if name.lower() in voices.Item(i).GetDescription().lower():
                        self._english.Voice = voices.Item(i)
                        break
            except Exception as e:
                logging.debug(f"Could not apply English voice {name!r}: {e}")
            self._english_voice_applied = name
        return self._english

    def _asaf_voice(self) -> Any:
        if not self._asaf_checked:
            self._asaf_checked = True
            tok = self._find_hebrew_token()
            if tok is not None:
                try:
                    voice = self._com("SAPI.SpVoice")
                    voice.Voice = tok
                    self._asaf = voice
                    self._asaf_available = True
                    logging.info(f"Windows Hebrew voice available: {tok.GetDescription()}")
                except Exception as e:
                    logging.warning(f"Windows Hebrew voice could not be selected: {e}")
            else:
                logging.warning("No Windows Hebrew voice (Asaf) is installed.")
        return self._asaf

    def _piper_voice(self) -> Any:
        if self._piper is not None or self._piper_failed:
            return self._piper
        with self._lock:
            if self._piper is not None or self._piper_failed:
                return self._piper
            voice_dir = self.models.model_dir("piper-he-shaul")
            g2p_dir = self.models.model_dir("renikud-g2p")
            if not voice_dir or not g2p_dir:
                self._piper_failed = True
                logging.warning(
                    "Natural Hebrew voice (Piper) is not installed; Hebrew falls back to the Windows voice Asaf."
                )
                return None
            try:
                if self._piper_factory is not None:
                    self._piper = self._piper_factory(voice_dir, g2p_dir)
                else:
                    from src.piper_voice import PiperVoice

                    self._piper = PiperVoice(voice_dir, g2p_dir)
                logging.info(f"Natural Hebrew voice (Piper shaul + renikud) loaded from {voice_dir} and {g2p_dir}.")
            except Exception as e:
                self._piper_failed = True
                logging.error(f"Piper Hebrew voice failed to load ({e!r}); falling back to Asaf.")
        return self._piper

    def hebrew_backend(self) -> str:
        if self._piper_voice() is not None:
            return BACKEND_PIPER
        if self._asaf_voice() is not None:
            return BACKEND_ASAF
        return BACKEND_SAPI

    def has_hebrew_voice(self) -> bool:
        """True if any Hebrew voice exists. Safe from any thread (uses its own COM objects only
        before warm-up decided; afterwards answers from the warmed-up state)."""
        if self.warmed_up.is_set():
            return self._piper is not None or self._asaf_available
        if self.models.is_component_installed("hebrew-voice"):
            return True
        if self._dispatch is None:
            import pythoncom

            pythoncom.CoInitialize()
        return self._find_hebrew_token() is not None

    def cache_tag(self, lang: str) -> str:
        if lang != "he":
            return f"en:{self.english_voice_name or ''}"
        return BACKEND_PIPER if self._piper is not None else BACKEND_ASAF

    # ------------------------------------------------------------------ synthesis
    def warm_up(self) -> None:
        """Load models and run tiny syntheses so the first real read starts fast."""
        try:
            self._english_voice()
            if self._piper_voice() is not None:
                self.synthesize("he", "בדיקה.", 0)
            else:
                self._asaf_voice()
        except Exception as e:
            logging.error(f"Voice warm-up failed: {e!r}")
        finally:
            self.warmed_up.set()

    def _render_sapi(self, voice: Any, text: str, rate: int, backend: str) -> SynthResult:
        stream = self._com("SAPI.SpMemoryStream")
        fmt = self._com("SAPI.SpAudioFormat")
        fmt.Type = SAFT_22KHZ_16BIT_MONO
        stream.Format = fmt
        voice.AudioOutputStream = stream
        voice.Rate = max(-10, min(10, int(rate)))
        voice.Speak(text, 0)  # synchronous, into memory: never audible here
        pcm, lead = trim_pcm16(bytes(stream.GetData()), SAPI_SAMPLE_RATE)
        duration = len(pcm) / 2 / SAPI_SAMPLE_RATE
        starts = estimate_word_starts(text_word_weights(text), max(0.0, duration - lead))
        return SynthResult(pcm, SAPI_SAMPLE_RATE, starts, backend)

    def _render_piper(self, piper: Any, text: str, rate: int) -> SynthResult:
        import numpy as np

        audio = piper.synthesize(text, length_scale=piper_length_scale(rate))
        pcm16 = (np.clip(audio.samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()
        pcm, lead = trim_pcm16(pcm16, audio.sample_rate)
        duration = len(pcm) / 2 / audio.sample_rate
        starts = estimate_word_starts(audio.word_weights, max(0.0, duration - lead))
        return SynthResult(pcm, audio.sample_rate, starts, BACKEND_PIPER)

    def synthesize(self, lang: str, text: str, rate: int) -> SynthResult:
        if lang == "he":
            piper = self._piper_voice()
            if piper is not None:
                try:
                    return self._render_piper(piper, text, rate)
                except Exception as e:
                    logging.error(f"Piper synthesis failed ({e!r}); using Asaf for this chunk.")
            asaf = self._asaf_voice()
            if asaf is not None:
                return self._render_sapi(asaf, text, rate, BACKEND_ASAF)
            logging.warning("No Hebrew voice available; the default Windows voice cannot pronounce Hebrew.")
            return self._render_sapi(self._english_voice(), text, rate, BACKEND_SAPI)
        return self._render_sapi(self._english_voice(), text, rate, BACKEND_SAPI)

