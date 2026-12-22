"""Offline microphone capture, Voice Activity Detection (VAD), and Whisper STT for Ctrl+Alt+L.

Everything runs 100% locally on this computer with ZERO network calls and ZERO extra audio
packages:
- Microphone capture uses Windows' built-in ``winmm.dll`` (``waveIn*``) via ``ctypes``.
- Speech-to-text runs the optional ``voice-commands`` component (Whisper large-v3-turbo int8)
  directly on ``ctranslate2`` + ``numpy`` (already installed by the app), supporting both
  English and Hebrew.
- A 30-second silence timeout ends listening cleanly so the caller can speak
  ``"Stop listening."`` / ``"מפסיק להקשיב."``.
"""

import collections
import ctypes
import ctypes.wintypes as wt
import json
import logging
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

import numpy as np

COMPONENT_VOICE = "voice-commands"
MODEL_WHISPER = "whisper-large-v3-turbo-ct2int8"

SAMPLE_RATE = 16000
N_FFT = 400
HOP_LENGTH = 160
CHUNK_SECONDS = 30
N_SAMPLES = SAMPLE_RATE * CHUNK_SECONDS  # 480,000
N_FRAMES = N_SAMPLES // HOP_LENGTH  # 3,000

FRAME_MS = 100
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 1,600 samples = 3,200 bytes
DEFAULT_SILENCE_TIMEOUT_S = 30.0
END_SILENCE_S = 1.1
MIN_SPEECH_S = 0.28
MAX_UTTERANCE_S = 20.0
MIN_SPEECH_RMS = 0.005
# Barge-in thresholds while TTS is actively speaking (higher & sustained so speaker audio does
# not self-trigger, while a user speaking to interrupt stops the answer immediately).
BARGE_IN_MIN_RMS = 0.025
BARGE_IN_CONSECUTIVE_FRAMES = 3
TTS_TAIL_SETTLE_S = 0.25
NO_SPEECH_PROB_THRESHOLD = 0.60

# Known Whisper silence/noise hallucinations and polite filler that must never trigger an answer
# (such as "Thank you." -> "You're welcome! Is there anything else...").
_WHISPER_HALLUCINATION_EXACT = frozenset({
    "thank you",
    "thank you very much",
    "thank you so much",
    "thanks",
    "thanks a lot",
    "thanks for watching",
    "thank you for watching",
    "thanks for listening",
    "thank you for listening",
    "youre welcome",
    "you are welcome",
    "bye",
    "bye bye",
    "goodbye",
    "see you",
    "see you next time",
    "okay",
    "ok",
    "uh",
    "um",
    "hmm",
    "hm",
    "music",
    "applause",
    "silence",
    "תודה",
    "תודה רבה",
    "תודה לכולם",
    "תודה על הצפייה",
    "תודה על ההקשבה",
    "תודה שצפיתם",
    "בבקשה",
    "אין בעד מה",
    "להתראות",
    "ביי",
    "אוקיי",
    "אה",
    "אמ",
})
_WHISPER_HALLUCINATION_PREFIXES = (
    "subtitles by ",
    "transcribed by ",
    "captioned by ",
    "amara.org",
    "כתוביות ",
)


def is_whisper_hallucination(text: str) -> bool:
    """True if ``text`` is a known Whisper noise/silence hallucination or empty filler."""
    if not text:
        return True
    cleaned = re.sub(r"[^\w\s\u0590-\u05ff]", "", text.lower())
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned or len(cleaned) <= 1:
        return True
    if cleaned in _WHISPER_HALLUCINATION_EXACT:
        return True
    if any(cleaned.startswith(p) for p in _WHISPER_HALLUCINATION_PREFIXES):
        return True
    return False

# Win32 waveIn constants
WAVE_MAPPER = 0xFFFFFFFF
WAVE_FORMAT_PCM = 1
CALLBACK_NULL = 0x00000000
WHDR_DONE = 0x00000001


# ------------------------------------------------------------------ GPT-2 byte-level BPE decoder
def _bytes_to_unicode() -> dict:
    bs = list(range(ord("!"), ord("~") + 1)) + list(range(ord("¡"), ord("¬") + 1)) + list(range(ord("®"), ord("ÿ") + 1))
    cs = list(bs)
    n = 0
    for b in range(256):
        if b not in bs:
            bs.append(b)
            cs.append(256 + n)
            n += 1
    return dict(zip(bs, (chr(c) for c in cs)))


_UNICODE_TO_BYTE = {ch: b for b, ch in _bytes_to_unicode().items()}


def decode_whisper_tokens(token_ids: List[int], vocabulary: List[str], eot_id: int = 50257) -> str:
    """Decode Whisper BPE token IDs into clean UTF-8 text (handles English and Hebrew)."""
    raw_bytes = bytearray()
    for tid in token_ids:
        if tid < 0 or tid >= len(vocabulary):
            continue
        if tid >= eot_id:
            continue
        tok = vocabulary[tid]
        if tok.startswith("<|") and tok.endswith("|>"):
            continue
        for ch in tok:
            b = _UNICODE_TO_BYTE.get(ch)
            if b is not None:
                raw_bytes.append(b)
            else:
                raw_bytes.extend(ch.encode("utf-8"))
    return raw_bytes.decode("utf-8", errors="replace").strip()


# ------------------------------------------------------------------ Slaney Mel filterbank + log-mel
def slaney_mel_filters(sample_rate: int = SAMPLE_RATE, n_fft: int = N_FFT, n_mels: int = 128) -> np.ndarray:
    """Exact Slaney-normalized mel filterbank matching OpenAI Whisper / librosa."""
    f_min = 0.0
    f_max = sample_rate / 2.0
    f_sp = 200.0 / 3.0
    min_log_hz = 1000.0
    min_log_mel = min_log_hz / f_sp
    logstep = math.log(6.4) / 27.0

    def hz_to_mel(hz: float) -> float:
        return min_log_mel + math.log(hz / min_log_hz) / logstep if hz >= min_log_hz else hz / f_sp

    def mel_to_hz(mel: np.ndarray) -> np.ndarray:
        hz = mel * f_sp
        mask = mel >= min_log_mel
        hz[mask] = min_log_hz * np.exp(logstep * (mel[mask] - min_log_mel))
        return hz

    mels = np.linspace(hz_to_mel(f_min), hz_to_mel(f_max), n_mels + 2)
    freqs = mel_to_hz(mels)
    fftfreqs = np.linspace(0.0, f_max, n_fft // 2 + 1)

    weights = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    fdiff = np.diff(freqs)
    ramps = freqs[:, None] - fftfreqs[None, :]
    for i in range(n_mels):
        lower = -ramps[i] / fdiff[i]
        upper = ramps[i + 2] / fdiff[i + 1]
        weights[i] = np.maximum(0.0, np.minimum(lower, upper))
    enorm = 2.0 / (freqs[2:n_mels + 2] - freqs[:n_mels])
    weights *= enorm[:, None].astype(np.float32)
    return weights


def log_mel_spectrogram(audio: np.ndarray, n_mels: int = 128, filters: Optional[np.ndarray] = None) -> np.ndarray:
    """Compute Whisper's ``(n_mels, 3000)`` float32 log-mel spectrogram from 16 kHz mono audio."""
    pcm = np.asarray(audio, dtype=np.float32).reshape(-1)
    if len(pcm) < N_SAMPLES:
        pcm = np.pad(pcm, (0, N_SAMPLES - len(pcm)))
    else:
        pcm = pcm[:N_SAMPLES]

    pad = N_FFT // 2
    padded = np.pad(pcm, (pad, pad), mode="reflect")
    num_frames = 1 + (len(padded) - N_FFT) // HOP_LENGTH
    strides = (padded.strides[0] * HOP_LENGTH, padded.strides[0])
    frames = np.lib.stride_tricks.as_strided(padded, shape=(num_frames, N_FFT), strides=strides)
    window = np.hanning(N_FFT + 1)[:-1].astype(np.float32)
    stft = np.fft.rfft(frames * window, axis=1)
    magnitudes = (stft.real ** 2 + stft.imag ** 2).T[:, :-1]  # (201, N_FRAMES)

    mel_fb = filters if filters is not None else slaney_mel_filters(SAMPLE_RATE, N_FFT, n_mels)
    mel_spec = mel_fb @ magnitudes
    log_spec = np.log10(np.maximum(mel_spec, 1e-10))
    log_spec = np.maximum(log_spec, log_spec.max() - 8.0)
    log_spec = (log_spec + 4.0) / 4.0
    if log_spec.shape[1] < N_FRAMES:
        log_spec = np.pad(log_spec, ((0, 0), (0, N_FRAMES - log_spec.shape[1])))
    return log_spec[:, :N_FRAMES].astype(np.float32)


# ------------------------------------------------------------------ Win32 waveIn mic stream
class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wt.WORD),
        ("nChannels", wt.WORD),
        ("nSamplesPerSec", wt.DWORD),
        ("nAvgBytesPerSec", wt.DWORD),
        ("nBlockAlign", wt.WORD),
        ("wBitsPerSample", wt.WORD),
        ("cbSize", wt.WORD),
    ]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_char_p),
        ("dwBufferLength", wt.DWORD),
        ("dwBytesRecorded", wt.DWORD),
        ("dwUser", ctypes.c_void_p),
        ("dwFlags", wt.DWORD),
        ("dwLoops", wt.DWORD),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_void_p),
    ]


class Win32MicStream:
    """Zero-dependency 16 kHz mono 16-bit PCM microphone stream via Windows ``winmm.dll``."""

    def __init__(self, sample_rate: int = SAMPLE_RATE, frame_samples: int = FRAME_SAMPLES, num_buffers: int = 8):
        self.sample_rate = sample_rate
        self.frame_samples = frame_samples
        self.num_buffers = num_buffers
        self._winmm = ctypes.windll.winmm
        self._hwi = wt.HANDLE(0)
        self._headers: List[_WAVEHDR] = []
        self._buffers: List[ctypes.Array] = []
        self._idx = 0
        self._open = False

    def __enter__(self) -> "Win32MicStream":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def open(self) -> None:
        if self._open:
            return
        wfx = _WAVEFORMATEX(
            wFormatTag=WAVE_FORMAT_PCM,
            nChannels=1,
            nSamplesPerSec=self.sample_rate,
            nAvgBytesPerSec=self.sample_rate * 2,
            nBlockAlign=2,
            wBitsPerSample=16,
            cbSize=0,
        )
        res = self._winmm.waveInOpen(
            ctypes.byref(self._hwi),
            wt.UINT(WAVE_MAPPER),
            ctypes.byref(wfx),
            ctypes.c_void_p(0),
            ctypes.c_void_p(0),
            wt.DWORD(CALLBACK_NULL),
        )
        if res != 0:
            raise OSError(f"Could not open Windows microphone (waveInOpen error {res}).")

        buf_bytes = self.frame_samples * 2
        self._headers = []
        self._buffers = []
        for _ in range(self.num_buffers):
            buf = ctypes.create_string_buffer(buf_bytes)
            hdr = _WAVEHDR(lpData=ctypes.cast(buf, ctypes.c_char_p), dwBufferLength=buf_bytes)
            self._winmm.waveInPrepareHeader(self._hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
            self._winmm.waveInAddBuffer(self._hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
            self._buffers.append(buf)
            self._headers.append(hdr)
        self._winmm.waveInStart(self._hwi)
        self._idx = 0
        self._open = True

    def read_chunk(self, stop_event: threading.Event, poll_s: float = 0.02) -> Optional[np.ndarray]:
        """Wait for the next 100 ms PCM chunk as float32 in [-1, 1], or None when stopped."""
        if not self._open:
            return None
        hdr = self._headers[self._idx]
        buf = self._buffers[self._idx]
        while not (hdr.dwFlags & WHDR_DONE):
            if stop_event.is_set():
                return None
            time.sleep(poll_s)
        recorded = int(hdr.dwBytesRecorded)
        raw = buf.raw[:recorded]
        hdr.dwFlags &= ~WHDR_DONE
        hdr.dwBytesRecorded = 0
        self._winmm.waveInAddBuffer(self._hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
        self._idx = (self._idx + 1) % self.num_buffers
        if recorded < 2:
            return np.zeros(0, dtype=np.float32)
        return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0

    def close(self) -> None:
        if not self._open:
            return
        self._open = False
        try:
            self._winmm.waveInReset(self._hwi)
        except Exception:
            pass
        for hdr in self._headers:
            try:
                self._winmm.waveInUnprepareHeader(self._hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
            except Exception:
                pass
        try:
            self._winmm.waveInClose(self._hwi)
        except Exception:
            pass
        self._headers = []
        self._buffers = []


# ------------------------------------------------------------------ Offline Whisper transcriber
class WhisperTranscriber:
    """Offline Hebrew + English speech recognizer backed by ``ctranslate2.models.Whisper``."""

    def __init__(self, models=None, device_pref: str = "cpu", idle_seconds: float = 300.0):
        self._models = models
        self.device_pref = device_pref
        self.idle_seconds = idle_seconds
        self._lock = threading.RLock()
        self._model = None
        self._vocab: List[str] = []
        self._config: dict = {}
        self._n_mels = 128
        self._mel_filters: Optional[np.ndarray] = None
        self._sot = 50258
        self._eot = 50257
        self._en_id = 50259
        self._he_id = 50279
        self._transcribe_id = 50360
        self._notimestamps_id = 50364
        self._idle_timer: Optional[threading.Timer] = None

    @property
    def models(self):
        if self._models is None:
            from src.model_manager import ModelManager

            self._models = ModelManager()
        return self._models

    def open_mic(self):
        """Create and return a context-managed microphone stream for reuse across short prompts."""
        return self._mic_factory()

    def is_available(self) -> bool:
        return self.models.is_component_installed(COMPONENT_VOICE)

    def _model_dir(self) -> Optional[str]:
        return self.models.model_dir(MODEL_WHISPER)

    def _ensure_loaded(self) -> None:
        if self._model is not None:
            return
        model_dir = self._model_dir()
        if not model_dir:
            raise RuntimeError("Voice commands component is not installed.")
        import ctranslate2

        with open(os.path.join(model_dir, "vocabulary.json"), encoding="utf-8") as f:
            self._vocab = json.load(f)
        with open(os.path.join(model_dir, "config.json"), encoding="utf-8") as f:
            self._config = json.load(f)
        pre_path = os.path.join(model_dir, "preprocessor_config.json")
        if os.path.isfile(pre_path):
            with open(pre_path, encoding="utf-8") as f:
                self._n_mels = int(json.load(f).get("feature_size", 128))

        def idx(tok: str, fallback: int) -> int:
            try:
                return self._vocab.index(tok)
            except ValueError:
                return fallback

        self._eot = idx("<|endoftext|>", 50257)
        self._sot = idx("<|startoftranscript|>", 50258)
        self._en_id = idx("<|en|>", 50259)
        self._he_id = idx("<|he|>", 50279)
        self._transcribe_id = idx("<|transcribe|>", 50360)
        self._notimestamps_id = idx("<|notimestamps|>", 50364)
        self._mel_filters = slaney_mel_filters(SAMPLE_RATE, N_FFT, self._n_mels)

        device = "cpu"
        if str(self.device_pref).lower() == "cuda":
            try:
                if ctranslate2.get_cuda_device_count() > 0:
                    device = "cuda"
            except Exception:
                device = "cpu"
        intra_threads = max(2, min(4, (os.cpu_count() or 8) // 2))
        try:
            if device == "cpu":
                self._model = ctranslate2.models.Whisper(
                    model_dir, device="cpu", compute_type="int8", intra_threads=intra_threads
                )
            else:
                self._model = ctranslate2.models.Whisper(model_dir, device="cuda", compute_type="int8")
        except Exception as e:
            if device != "cpu":
                logging.warning(f"Whisper CUDA load failed ({e!r}); falling back to CPU.")
                self._model = ctranslate2.models.Whisper(
                    model_dir, device="cpu", compute_type="int8", intra_threads=intra_threads
                )
            else:
                raise
        logging.info(f"Loaded offline Whisper STT ({MODEL_WHISPER}) on {self._model.device} (threads={intra_threads}).")

    def _cancel_idle(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _arm_idle(self) -> None:
        self._cancel_idle()
        if self.idle_seconds > 0:
            self._idle_timer = threading.Timer(self.idle_seconds, self.unload)
            self._idle_timer.daemon = True
            self._idle_timer.start()

    def unload(self) -> None:
        with self._lock:
            self._cancel_idle()
            if self._model is not None:
                try:
                    self._model.unload_model()
                except Exception:
                    pass
                self._model = None
                logging.info("Offline Whisper STT unloaded to free memory.")

    def transcribe(self, audio: np.ndarray, hint_language: str = "en", force_language: bool = False) -> Tuple[str, str]:
        """Transcribe 16 kHz mono float32 ``audio`` -> ``(text, detected_lang)`` ('en' or 'he').
        When ``force_language=True``, decodes directly in ``hint_language`` without auto-detection
        (faster and far more reliable for single-word confirmations like 'yes' / 'כן')."""
        with self._lock:
            self._cancel_idle()
            try:
                self._ensure_loaded()
                import ctranslate2

                t0 = time.perf_counter()
                mel = log_mel_spectrogram(audio, n_mels=self._n_mels, filters=self._mel_filters)
                features = ctranslate2.StorageView.from_array(mel[None, :, :])
                # Encode once and reuse the encoder output for both language detection and decoding.
                encoded = self._model.encode(features)

                # Restrict auto-detection to Hebrew vs English (prevents false Arabic/Russian guesses)
                lang = "he" if hint_language == "he" else "en"
                if not force_language:
                    try:
                        det = self._model.detect_language(encoded)
                        if det and det[0]:
                            probs = {tok: p for tok, p in det[0]}
                            p_he = probs.get("<|he|>", 0.0)
                            p_en = probs.get("<|en|>", 0.0)
                            if p_he > 0 or p_en > 0:
                                # Short single-word Hebrew commands (e.g. 'אחורה' / 'קדימה') can
                                # score slightly below English in Whisper's language detector; keep
                                # Hebrew when the keyboard is Hebrew and Hebrew probability is real.
                                if hint_language == "he" and p_he >= 0.12 and p_en < 0.70:
                                    lang = "he"
                                else:
                                    lang = "he" if p_he > p_en else "en"
                    except Exception as e:
                        logging.debug(f"Whisper language detection skipped: {e!r}")

                lang_id = self._he_id if lang == "he" else self._en_id
                prompt = [self._sot, lang_id, self._transcribe_id, self._notimestamps_id]
                suppress = list(self._config.get("suppress_ids", []))
                res = self._model.generate(
                    encoded,
                    [prompt],
                    beam_size=1,
                    max_length=128,
                    return_no_speech_prob=True,
                    suppress_blank=True,
                    suppress_tokens=suppress,
                    no_repeat_ngram_size=3,
                )
                no_speech_prob = float(getattr(res[0], "no_speech_prob", 0.0) or 0.0) if res else 0.0
                tokens = res[0].sequences_ids[0] if res and res[0].sequences_ids else []
                text = decode_whisper_tokens(tokens, self._vocab, eot_id=self._eot)
                elapsed = time.perf_counter() - t0
                # Short 1-word confirmations (force_language=True, e.g. 'yes' / 'כן') often get a
                # higher no_speech_prob despite an exact transcript; use a looser cutoff for them.
                nsp_cutoff = 0.85 if force_language else NO_SPEECH_PROB_THRESHOLD
                if no_speech_prob >= nsp_cutoff or is_whisper_hallucination(text):
                    logging.info(
                        f"Whisper ignored noise/hallucination ({lang}, {elapsed:.2f}s, "
                        f"no_speech={no_speech_prob:.2f}): {text!r}"
                    )
                    return "", lang
                logging.info(f"Whisper transcribed ({lang}, {elapsed:.2f}s): {text!r}")
                return text.strip(), lang
            finally:
                self._arm_idle()


# ------------------------------------------------------------------ Voice Listener with VAD + 30s timeout
@dataclass
class ListenResult:
    status: str  # "speech", "timeout", "stopped", "error"
    text: str = ""
    language: str = "en"
    error: str = ""


def chunk_rms(samples: np.ndarray) -> float:
    if samples.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(samples * samples)))


class VoiceListener:
    """Listens from the microphone for one utterance with adaptive VAD and a silence timeout."""

    def __init__(
        self,
        transcriber: Optional[WhisperTranscriber] = None,
        mic_factory: Callable[[], object] = Win32MicStream,
        silence_timeout_s: float = DEFAULT_SILENCE_TIMEOUT_S,
        end_silence_s: float = END_SILENCE_S,
        min_speech_s: float = MIN_SPEECH_S,
        max_utterance_s: float = MAX_UTTERANCE_S,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.transcriber = transcriber or WhisperTranscriber()
        self._mic_factory = mic_factory
        self.silence_timeout_s = silence_timeout_s
        self.end_silence_s = end_silence_s
        self.min_speech_s = min_speech_s
        self.max_utterance_s = max_utterance_s
        self._clock = clock

    def open_mic(self):
        """Create and return a context-managed microphone stream for reuse across short prompts."""
        return self._mic_factory()

    def is_available(self) -> bool:
        return self.transcriber.is_available()

    def listen_once(
        self,
        stop_event: threading.Event,
        hint_language: str = "en",
        silence_timeout_s: Optional[float] = None,
        on_speech_end: Optional[Callable[[], None]] = None,
        on_transcribe_empty: Optional[Callable[[], None]] = None,
        is_tts_speaking: Optional[Callable[[], bool]] = None,
        on_barge_in: Optional[Callable[[], None]] = None,
        force_language: bool = False,
        min_speech_s: Optional[float] = None,
        end_silence_s: Optional[float] = None,
        mic=None,
        min_rms: Optional[float] = None,
    ) -> ListenResult:
        """Record one spoken utterance from the mic and transcribe it.
        When ``mic`` is passed, reuses the already-open mic stream with zero startup delay.
        When ``is_tts_speaking`` is provided and returns True, listens for sustained voice barge-in
        (calling ``on_barge_in`` to interrupt ongoing speech) and pauses the silence timeout until
        TTS finishes. Returns ``status="timeout"`` if silent for ``silence_timeout_s`` (default 30 s),
        or ``status="stopped"`` if ``stop_event`` is set."""
        timeout_s = self.silence_timeout_s if silence_timeout_s is None else silence_timeout_s
        min_sp = self.min_speech_s if min_speech_s is None else min_speech_s
        end_sil = self.end_silence_s if end_silence_s is None else end_silence_s
        try:
            if mic is not None:
                return self._capture_and_transcribe(
                    mic, stop_event, hint_language, timeout_s,
                    on_speech_end=on_speech_end,
                    on_transcribe_empty=on_transcribe_empty,
                    is_tts_speaking=is_tts_speaking,
                    on_barge_in=on_barge_in,
                    force_language=force_language,
                    min_speech_s=min_sp,
                    end_silence_s=end_sil,
                    min_rms=min_rms,
                )
            with self._mic_factory() as opened_mic:
                return self._capture_and_transcribe(
                    opened_mic, stop_event, hint_language, timeout_s,
                    on_speech_end=on_speech_end,
                    on_transcribe_empty=on_transcribe_empty,
                    is_tts_speaking=is_tts_speaking,
                    on_barge_in=on_barge_in,
                    force_language=force_language,
                    min_speech_s=min_sp,
                    end_silence_s=end_sil,
                    min_rms=min_rms,
                )
        except Exception as e:
            logging.error(f"Microphone capture failed: {e!r}")
            return ListenResult("error", error=str(e))

    def _capture_and_transcribe(
        self,
        mic,
        stop_event: threading.Event,
        hint_language: str,
        timeout_s: float,
        on_speech_end: Optional[Callable[[], None]] = None,
        on_transcribe_empty: Optional[Callable[[], None]] = None,
        is_tts_speaking: Optional[Callable[[], bool]] = None,
        on_barge_in: Optional[Callable[[], None]] = None,
        force_language: bool = False,
        min_speech_s: Optional[float] = None,
        end_silence_s: Optional[float] = None,
        min_rms: Optional[float] = None,
    ) -> ListenResult:
        min_sp = self.min_speech_s if min_speech_s is None else min_speech_s
        end_sil = self.end_silence_s if end_silence_s is None else end_silence_s
        floor_rms = MIN_SPEECH_RMS if min_rms is None else min_rms
        t_start = self._clock()
        pre_roll = collections.deque(maxlen=4)  # ~400 ms pre-roll so the first syllable is kept
        noise_samples: collections.deque = collections.deque(maxlen=10)
        tts_noise_samples: collections.deque = collections.deque(maxlen=10)
        threshold = floor_rms
        speaking = False
        speech_chunks: List[np.ndarray] = []
        speech_started_at = 0.0
        last_voice_at = 0.0
        voiced_frames = 0
        barge_in_buf: List[np.ndarray] = []
        was_tts = False
        settle_until = 0.0
        frame_s = FRAME_MS / 1000.0

        while not stop_event.is_set():
            chunk = mic.read_chunk(stop_event)
            if chunk is None or stop_event.is_set():
                return ListenResult("stopped")
            now = self._clock()
            rms = chunk_rms(chunk)
            tts_active = bool(is_tts_speaking()) if callable(is_tts_speaking) else False

            if not speaking:
                if tts_active:
                    # While our own answer is being spoken: keep silence timeout reset and watch
                    # for sustained user voice clearly above the speaker floor to barge in.
                    was_tts = True
                    t_start = now
                    tts_ambient = (
                        sum(tts_noise_samples) / len(tts_noise_samples) if tts_noise_samples else 0.0
                    )
                    barge_thresh = max(BARGE_IN_MIN_RMS, min(0.18, tts_ambient * 2.2))
                    if len(tts_noise_samples) >= 3 and rms >= barge_thresh:
                        barge_in_buf.append(chunk)
                        if len(barge_in_buf) >= BARGE_IN_CONSECUTIVE_FRAMES:
                            logging.info(
                                f"Voice barge-in detected during speech (rms={rms:.4f} >= {barge_thresh:.4f}); interrupting."
                            )
                            if callable(on_barge_in):
                                try:
                                    on_barge_in()
                                except Exception:
                                    pass
                            speaking = True
                            was_tts = False
                            speech_started_at = now - len(barge_in_buf) * frame_s
                            last_voice_at = now
                            voiced_frames = len(barge_in_buf)
                            threshold = max(MIN_SPEECH_RMS, min(0.02, barge_thresh * 0.5))
                            speech_chunks = list(pre_roll) + barge_in_buf
                            pre_roll.clear()
                            barge_in_buf = []
                    else:
                        barge_in_buf = []
                        tts_noise_samples.append(rms)
                        pre_roll.append(chunk)
                    continue

                if was_tts:
                    # TTS just finished (or was paused): brief acoustic tail settle before normal VAD.
                    was_tts = False
                    barge_in_buf = []
                    tts_noise_samples.clear()
                    pre_roll.clear()
                    t_start = now
                    settle_until = now + TTS_TAIL_SETTLE_S
                    continue

                if now < settle_until:
                    noise_samples.append(rms)
                    continue

                if rms >= threshold:
                    speaking = True
                    speech_started_at = now
                    last_voice_at = now
                    voiced_frames = 1
                    speech_chunks = list(pre_roll) + [chunk]
                    pre_roll.clear()
                    logging.info(f"Voice VAD triggered (rms={rms:.4f} >= threshold={threshold:.4f}).")
                else:
                    # Only calibrate ambient noise from quiet frames so immediate speech never
                    # raises the threshold above the speaker's voice.
                    noise_samples.append(rms)
                    ambient = sum(noise_samples) / len(noise_samples)
                    threshold = max(floor_rms, min(0.04, ambient * 3.0))
                    pre_roll.append(chunk)
                    if now - t_start >= timeout_s:
                        return ListenResult("timeout")
            else:
                speech_chunks.append(chunk)
                if rms >= threshold * 0.7:
                    last_voice_at = now
                    voiced_frames += 1
                speech_dur = now - speech_started_at
                quiet_dur = now - last_voice_at
                voiced_s = voiced_frames * frame_s
                if quiet_dur >= end_sil or speech_dur >= self.max_utterance_s:
                    if voiced_s < min_sp:
                        # Too brief (e.g. a click/cough/tap): discard and keep waiting for real speech
                        logging.debug(f"Voice VAD discarded brief sound ({voiced_s:.2f}s voiced < {min_sp:.2f}s).")
                        speaking = False
                        speech_chunks = []
                        voiced_frames = 0
                        if now - t_start >= timeout_s:
                            return ListenResult("timeout")
                        continue
                    audio = np.concatenate(speech_chunks) if speech_chunks else np.zeros(0, dtype=np.float32)
                    logging.info(f"Voice utterance captured ({speech_dur:.2f}s, {voiced_s:.2f}s voiced); transcribing...")
                    if callable(on_speech_end):
                        try:
                            on_speech_end()
                        except Exception:
                            pass
                    if force_language:
                        try:
                            text, lang = self.transcriber.transcribe(
                                audio, hint_language=hint_language, force_language=True
                            )
                        except TypeError:
                            text, lang = self.transcriber.transcribe(audio, hint_language=hint_language)
                    else:
                        text, lang = self.transcriber.transcribe(audio, hint_language=hint_language)
                    if text and any(ch.isalnum() for ch in text) and not is_whisper_hallucination(text):
                        return ListenResult("speech", text=text, language=lang)
                    if callable(on_transcribe_empty):
                        try:
                            on_transcribe_empty()
                        except Exception:
                            pass
                    # Empty / noise / hallucination: keep listening within remaining silence timeout
                    speaking = False
                    speech_chunks = []
                    voiced_frames = 0
                    if now - t_start >= timeout_s:
                        return ListenResult("timeout")

        return ListenResult("stopped")
