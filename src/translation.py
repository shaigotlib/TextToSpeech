"""Offline Hebrew <-> English translation for Ctrl+Alt+T. Everything runs on this computer.

- `keyboard_language()` reads the keyboard layout of the focused window (at key-press time).
- `detect_text_language()` decides whether selected text is Hebrew or English.
- `plan_translation()` decides: read as-is (text already in the keyboard language) or translate.
- `TranslationService` owns a pluggable `Translator` (default: Opus-MT via CTranslate2 int8),
  loads it lazily on first use, unloads it after a period of inactivity, and keeps an
  in-memory-only LRU cache of translated sentences (nothing is written to disk).

The translator is pluggable so a larger optional model (installed as its own optional installer
component) can be added later: implement `Translator`, register a factory in TRANSLATOR_FACTORIES,
and add the component to src/models_manifest.json.
"""

import ctypes
import gc
import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Sequence

from src.model_manager import COMPONENT_TRANSLATION, ModelManager
from src.text_chunker import HEBREW_RE, LATIN_RE

LANG_HE = "he"
LANG_EN = "en"
LANG_HEBREW_PRIMARY = 0x0D  # PRIMARYLANGID of 0x040D (he-IL)

CACHE_MAX_ENTRIES = 256
TRANSLATE_THREADS = 4


# ---------------------------------------------------------------------- keyboard language
class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("hwndActive", ctypes.c_void_p),
        ("hwndFocus", ctypes.c_void_p),
        ("hwndCapture", ctypes.c_void_p),
        ("hwndMenuOwner", ctypes.c_void_p),
        ("hwndMoveSize", ctypes.c_void_p),
        ("hwndCaret", ctypes.c_void_p),
        ("rcCaret", ctypes.c_long * 4),
    ]


def language_from_layout(hkl: int) -> str:
    """Low word of an HKL is the LANGID; Hebrew (primary id 0x0D) -> 'he', anything else 'en'."""
    langid = int(hkl) & 0xFFFF
    return LANG_HE if (langid & 0x3FF) == LANG_HEBREW_PRIMARY else LANG_EN


def keyboard_language(user32=None) -> str:
    """Keyboard language of the window that has keyboard focus. Uses the GUI thread's focus
    window (GetGUIThreadInfo), so consoles / Windows Terminal report the focused input thread
    rather than the host window. Any failure, or any layout other than Hebrew, gives 'en'."""
    try:
        user32 = user32 or ctypes.windll.user32
        fg = user32.GetForegroundWindow()
        if not fg:
            return LANG_EN
        tid = user32.GetWindowThreadProcessId(fg, None)
        info = _GUITHREADINFO()
        info.cbSize = ctypes.sizeof(_GUITHREADINFO)
        if tid and user32.GetGUIThreadInfo(tid, ctypes.byref(info)) and info.hwndFocus:
            focus_tid = user32.GetWindowThreadProcessId(info.hwndFocus, None)
            if focus_tid:
                tid = focus_tid
        return language_from_layout(user32.GetKeyboardLayout(tid))
    except Exception as e:
        logging.debug(f"Keyboard layout detection failed: {e!r}")
        return LANG_EN


# ---------------------------------------------------------------------- source language
def detect_text_language(text: str) -> Optional[str]:
    """'he' if the text has at least as many Hebrew letters as Latin letters (Hebrew with
    English terms counts as Hebrew), 'en' if it has Latin letters only or mostly, None if it
    has no letters at all."""
    he = len(HEBREW_RE.findall(text or ""))
    en = len(LATIN_RE.findall(text or ""))
    if he == 0 and en == 0:
        return None
    return LANG_HE if he >= en else LANG_EN


@dataclass(frozen=True)
class TranslationPlan:
    source: Optional[str]
    target: str
    translate: bool  # False: read the text as-is

    @property
    def direction(self) -> str:
        return f"{self.source}->{self.target}"


def plan_translation(text: str, keyboard_lang: str) -> TranslationPlan:
    """Text already in the keyboard language (or with no letters) is read as-is; otherwise it
    is translated into the keyboard language."""
    target = LANG_HE if keyboard_lang == LANG_HE else LANG_EN
    source = detect_text_language(text)
    return TranslationPlan(source, target, translate=source is not None and source != target)


# ---------------------------------------------------------------------- sentences
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])[\"'”’)\]]*\s+|\n+")


def split_sentences(text: str) -> List[str]:
    """Split into sentences (keeps terminal punctuation). Line breaks also end a sentence."""
    out = []
    pos = 0
    for m in _SENTENCE_SPLIT_RE.finditer(text):
        piece = text[pos : m.end()].strip()
        if piece:
            out.append(piece)
        pos = m.end()
    tail = text[pos:].strip()
    if tail:
        out.append(tail)
    return out


def normalize_for_cache(text: str) -> str:
    return " ".join((text or "").split())


# ---------------------------------------------------------------------- translators
class TranslationCancelled(Exception):
    """The read that asked for this translation was stopped (not an engine failure)."""


class Translator:
    """Interface for translation backends. Engines that can abort a running request set
    supports_cancel = True and accept translate_batch(..., cancelled=callable)."""

    model_id: str = "translator"
    supports_cancel = False

    def directions(self) -> Sequence[str]:
        raise NotImplementedError

    def translate_batch(self, sentences: Sequence[str], source: str, target: str) -> List[str]:
        raise NotImplementedError

    def close(self) -> None:
        pass


class OpusMTTranslator(Translator):
    """Opus-MT (Marian) models converted to CTranslate2 int8, one model per direction.
    Loaded from explicit local paths only."""

    def __init__(self, model_dirs: Dict[str, str], model_id: str, threads: int = TRANSLATE_THREADS):
        import ctranslate2
        import sentencepiece as spm

        self.model_id = model_id
        self._models = {}
        for direction, path in model_dirs.items():
            tr = ctranslate2.Translator(path, device="cpu", compute_type="int8", intra_threads=threads, inter_threads=1)
            src = spm.SentencePieceProcessor(model_file=f"{path}/source.spm")
            tgt = spm.SentencePieceProcessor(model_file=f"{path}/target.spm")
            self._models[direction] = (tr, src, tgt)

    def directions(self) -> Sequence[str]:
        return list(self._models)

    def translate_batch(self, sentences: Sequence[str], source: str, target: str) -> List[str]:
        tr, src, tgt = self._models[f"{source}->{target}"]
        batch = [src.encode(s, out_type=str) + ["</s>"] for s in sentences]
        results = tr.translate_batch(batch, beam_size=2, max_decoding_length=512)
        return [tgt.decode(r.hypotheses[0]) for r in results]

    def close(self) -> None:
        self._models.clear()


def opus_mt_factory(models: ModelManager) -> Optional[Translator]:
    he_en = models.model_dir("opus-mt-tc-big-he-en")
    en_he = models.model_dir("opus-mt-en-he")
    if not he_en or not en_he:
        return None
    model_id = "opus-mt|{}|{}".format(
        models.model_spec("opus-mt-tc-big-he-en").version, models.model_spec("opus-mt-en-he").version
    )
    logging.info(f"Loading Opus-MT translation models from {he_en} (he->en) and {en_he} (en->he).")
    return OpusMTTranslator({"he->en": he_en, "en->he": en_he}, model_id)


# Translation engines in order of preference. Each entry: (factory, directions or None for all).
# A factory returns a Translator if its optional component is installed, else None.
# The optional TranslateGemma component is preferred for en->he only; Opus-MT handles both
# directions and is the fallback. To add an engine (a new optional component), insert it here.
EngineFactory = Callable[[ModelManager], Optional[Translator]]


def _gemma_factory(models: ModelManager) -> Optional[Translator]:
    from src.gemma_translator import gemma_factory  # imported lazily (optional component)

    return gemma_factory(models)


TRANSLATOR_FACTORIES: Dict[str, object] = {
    "translategemma": (_gemma_factory, ("en->he",)),
    "opus-mt": (opus_mt_factory, None),
}


class TranslationNotInstalled(RuntimeError):
    pass


class _Engine:
    def __init__(self, name: str, factory: EngineFactory, directions: Optional[Sequence[str]]):
        self.name = name
        self.factory = factory
        self.directions = tuple(directions) if directions else None
        self.translator: Optional[Translator] = None
        self.unavailable = False  # factory returned None (component not installed)
        self.last_used = 0.0

    def serves(self, direction: str) -> bool:
        return self.directions is None or direction in self.directions


class TranslationService:
    """Routes each direction to the best installed engine (lazy-loaded, unloaded after idle),
    falls back to the next engine on failure or timeout, and keeps an in-memory LRU sentence
    cache (keyed by model id, direction and normalized text; nothing is written to disk)."""

    def __init__(
        self,
        models: Optional[ModelManager] = None,
        factories: Optional[Dict[str, object]] = None,
        idle_unload_seconds: Optional[float] = None,
        cache_size: int = CACHE_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
        start_idle_watcher: bool = True,
    ):
        self.models = models or ModelManager()
        if idle_unload_seconds is None:
            from src.settings import load_settings

            idle_unload_seconds = float(load_settings().get("translation_idle_unload_minutes", 10)) * 60.0
        self.idle_unload_seconds = idle_unload_seconds
        self.cache_size = cache_size
        self._clock = clock
        self._lock = threading.RLock()
        self._cache: "OrderedDict[str, str]" = OrderedDict()
        self.load_count = 0
        self.fallback_count = 0
        self._engines: List[_Engine] = []
        for name, spec in (factories if factories is not None else TRANSLATOR_FACTORIES).items():
            factory, directions = spec if isinstance(spec, tuple) else (spec, None)
            self._engines.append(_Engine(name, factory, directions))
        self._watcher: Optional[threading.Thread] = None
        if start_idle_watcher:
            self._watcher = threading.Thread(target=self._idle_watch, daemon=True, name="TranslatorIdleUnload")
            self._watcher.start()

    # ------------------------------------------------------------------ install / load state
    def is_installed(self) -> bool:
        if any(e.translator is not None for e in self._engines):
            return True
        return self.models.is_component_installed(COMPONENT_TRANSLATION)

    def is_loaded(self) -> bool:
        return any(e.translator is not None for e in self._engines)

    def loaded_engines(self) -> List[str]:
        return [e.name for e in self._engines if e.translator is not None]

    def _load(self, engine: _Engine) -> Optional[Translator]:
        with self._lock:
            if engine.translator is None and not engine.unavailable:
                t0 = time.perf_counter()
                try:
                    engine.translator = engine.factory(self.models)
                except Exception as e:
                    logging.error(f"Translator '{engine.name}' failed to load: {e!r}")
                    engine.translator = None
                if engine.translator is None:
                    engine.unavailable = True
                else:
                    self.load_count += 1
                    logging.info(
                        f"Translator '{engine.translator.model_id}' loaded in {time.perf_counter() - t0:.2f}s."
                    )
            if engine.translator is not None:
                engine.last_used = self._clock()
            return engine.translator

    def _candidates(self, direction: str, skip: Sequence[str] = ()) -> List[_Engine]:
        return [e for e in self._engines if e.serves(direction) and e.name not in skip and not e.unavailable]

    def unload(self, engine_name: Optional[str] = None) -> None:
        with self._lock:
            for e in self._engines:
                if e.translator is not None and engine_name in (None, e.name):
                    try:
                        e.translator.close()
                    except Exception:
                        pass
                    e.translator = None
                    logging.info(f"Translator '{e.name}' unloaded.")
            gc.collect()

    def maybe_unload_idle(self) -> bool:
        unloaded = False
        with self._lock:
            for e in self._engines:
                if e.translator is not None and self._clock() - e.last_used >= self.idle_unload_seconds:
                    self.unload(e.name)
                    unloaded = True
        return unloaded

    def _idle_watch(self) -> None:
        while True:
            time.sleep(min(30.0, max(1.0, self.idle_unload_seconds / 4)))
            try:
                self.maybe_unload_idle()
            except Exception:
                pass

    # ------------------------------------------------------------------ cache
    def cache_key(self, model_id: str, source: str, target: str, text: str) -> str:
        return f"{model_id}|{source}->{target}|{normalize_for_cache(text)}"

    def _cache_get(self, key: str) -> Optional[str]:
        with self._lock:
            val = self._cache.get(key)
            if val is not None:
                self._cache.move_to_end(key)
            return val

    def _cache_put(self, key: str, value: str) -> None:
        with self._lock:
            self._cache[key] = value
            self._cache.move_to_end(key)
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)

    def cache_len(self) -> int:
        return len(self._cache)

    # ------------------------------------------------------------------ translate
    def stream_batch_size(self, source: str, target: str, default: int = 4) -> int:
        for engine in self._candidates(f"{source}->{target}"):
            translator = self._load(engine)
            if translator is not None:
                return int(getattr(translator, "stream_batch_size", default) or default)
        return default

    def translate_sentences(
        self, sentences: Sequence[str], source: str, target: str, failed: Optional[set] = None,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> List[str]:
        """Translate a batch of sentences with the best engine for the direction, using/filling
        the cache per sentence. On engine failure (error or timeout) the next engine is used and
        the failed engine's name is added to `failed` (callers pass the same set for a whole read
        so a slow engine is not retried sentence after sentence)."""
        failed = failed if failed is not None else set()
        direction = f"{source}->{target}"
        last_error: Optional[BaseException] = None
        for engine in self._candidates(direction, skip=tuple(failed)):
            translator = self._load(engine)
            if translator is None:
                continue
            keys = [self.cache_key(translator.model_id, source, target, s) for s in sentences]
            out: List[Optional[str]] = [self._cache_get(k) for k in keys]
            missing = [i for i, v in enumerate(out) if v is None]
            if missing:
                batch = [sentences[i] for i in missing]
                try:
                    if getattr(translator, "supports_cancel", False):
                        results = translator.translate_batch(batch, source, target, cancelled=cancelled)
                    else:
                        results = translator.translate_batch(batch, source, target)
                except TranslationCancelled:
                    raise
                except Exception as e:
                    if cancelled():
                        raise TranslationCancelled() from e
                    last_error = e
                    failed.add(engine.name)
                    self.fallback_count += 1
                    logging.warning(f"Translator '{engine.name}' failed for {direction} ({e!r}); trying the next engine.")
                    continue
                engine.last_used = self._clock()
                for i, r in zip(missing, results):
                    out[i] = r
                    self._cache_put(keys[i], r)
            return [o or "" for o in out]
        if last_error is not None:
            raise last_error
        raise TranslationNotInstalled("translation is not installed")

    def translate_stream(
        self, text: str, source: str, target: str, batch_size: Optional[int] = None,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> Iterable[str]:
        """Yield translated text piece by piece: the first sentence alone (so speech can start
        right away), then the rest in small batches (one sentence at a time for slow engines)."""
        sentences = split_sentences(text)
        if not sentences:
            return
        if batch_size is None:
            batch_size = self.stream_batch_size(source, target)
        groups = [sentences[:1]] + [sentences[i : i + batch_size] for i in range(1, len(sentences), batch_size)]
        failed: set = set()
        for group in groups:
            if cancelled():
                return
            yield " ".join(t for t in self.translate_sentences(group, source, target, failed, cancelled) if t.strip())
