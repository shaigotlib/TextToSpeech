"""Optional higher-quality English -> Hebrew translator: TranslateGemma-4B (GGUF) run by a
llama.cpp `llama-server` child process. Installed only if the user chose the optional
"translation-gemma" component; Hebrew -> English always stays on Opus-MT.

The llama-server helper process (loopback only, see src/llama_server.py) is shared with the
local diagram reader.

Lifecycle: started lazily on the first English -> Hebrew Ctrl+Alt+T, hidden (no console window),
placed in a Windows Job Object so it dies with the app even if the app is killed, stopped after
the translation service's idle timeout, and on app exit.
"""

import atexit
import logging
import os
from typing import Callable, Dict, List, Optional, Sequence

from src.llama_server import (  # noqa: F401  (re-exported for older imports and tests)
    CREATE_NO_WINDOW,
    LOOPBACK_HOST,
    LOOPBACK_PORTS,
    LlamaServer,
    find_free_loopback_port,
)
from src.translation import TranslationCancelled, Translator  # noqa: F401

LANG_NAMES = {"en": "English", "he": "Hebrew"}


def build_prompt(text: str, source: str, target: str) -> str:
    """TranslateGemma's official prompt in the Gemma chat template."""
    s, t = LANG_NAMES[source], LANG_NAMES[target]
    instruction = (
        f"You are a professional {s} ({source}) to {t} ({target}) translator. Your goal is to accurately convey "
        f"the meaning and nuances of the original {s} text while adhering to {t} grammar, vocabulary, and cultural "
        f"sensitivities. Produce only the {t} translation, without any additional explanations or commentary. "
        f"Please translate the following {s} text into {t}:\n\n\n{text}"
    )
    return f"<start_of_turn>user\n{instruction}<end_of_turn>\n<start_of_turn>model\n"


class GemmaTranslator(Translator):
    """English -> Hebrew only. One request per sentence (so speech can start after the first)."""

    stream_batch_size = 1
    supports_cancel = True

    def __init__(self, server: LlamaServer, model_id: str, start_timeout: float = 15.0, sentence_timeout: float = 12.0):
        self.server = server
        self.model_id = model_id
        self.start_timeout = start_timeout
        self.sentence_timeout = sentence_timeout
        atexit.register(self.close)

    def directions(self) -> Sequence[str]:
        return ["en->he"]

    def translate_batch(self, sentences: Sequence[str], source: str, target: str,
                        cancelled: Callable[[], bool] = lambda: False) -> List[str]:
        if f"{source}->{target}" not in self.directions():
            raise ValueError(f"TranslateGemma is only used for en->he, not {source}->{target}")
        self.server.start()
        if not self.server.wait_ready(self.start_timeout, cancelled):
            running = self.server.is_running()
            if not running:
                self.server.stop()
            raise TimeoutError("TranslateGemma helper did not become ready" + ("" if running else " (it exited)"))
        out = []
        for s in sentences:
            out.append(self.server.complete(build_prompt(s, source, target), timeout=self.sentence_timeout,
                                            cancelled=cancelled).strip())
        return out

    def close(self) -> None:
        self.server.stop()
        try:
            atexit.unregister(self.close)  # re-created after each idle unload: don't accumulate
        except Exception:
            pass


def gemma_factory(models, settings: Optional[Dict] = None) -> Optional[Translator]:
    """Build the translator if the optional component is installed (and not disabled)."""
    from src.settings import load_settings

    settings = settings if settings is not None else load_settings()
    if not settings.get("translation_gemma_enabled", True):
        return None
    model_dir = models.model_dir("translategemma-4b-q4km")
    runtime_dir = models.model_dir("llama-cpp-b13171-cpu")
    if not model_dir or not runtime_dir:
        return None
    spec = models.model_spec("translategemma-4b-q4km")
    gguf = os.path.join(model_dir, spec.runtime_files[0])
    threads = int(settings.get("translation_gemma_threads") or max(1, min(8, (os.cpu_count() or 8) // 2)))
    server = LlamaServer([os.path.join(runtime_dir, "llama-server.exe"), "-m", gguf], threads=threads)
    return GemmaTranslator(
        server,
        model_id=f"translategemma-4b-q4km|{spec.version}",
        start_timeout=float(settings.get("translation_gemma_start_timeout_seconds", 15.0)),
        sentence_timeout=float(settings.get("translation_gemma_sentence_timeout_seconds", 12.0)),
    )
