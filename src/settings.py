"""Optional user settings: %LOCALAPPDATA%\\TextToSpeech\\settings.json (all keys optional).

Defaults live here; the file only needs the keys a user wants to change. Unknown keys are kept
(so newer components can add their own settings without touching this module), and a missing
or broken file simply means "all defaults". Example settings.json:

    {"translation_idle_unload_minutes": 5, "translation_gemma_enabled": false}

To add a setting for a new component, add its default to DEFAULTS and read it with
load_settings()["your_key"].
"""

import json
import logging
import os
import tempfile
from typing import Any, Dict

SETTINGS_ENV = "TEXTTOSPEECH_SETTINGS"

DEFAULTS: Dict[str, Any] = {
    # Ctrl+Alt+T translation models are unloaded after this many idle minutes.
    "translation_idle_unload_minutes": 10,
    # Optional TranslateGemma component (English -> Hebrew only). When installed it is used unless
    # disabled here; on failure or timeout Opus-MT is used instead.
    "translation_gemma_enabled": True,
    "translation_gemma_threads": 0,  # 0 = automatic (half the logical CPUs, at most 8)
    "translation_gemma_start_timeout_seconds": 15,
    "translation_gemma_sentence_timeout_seconds": 12,
    # Diagram reading (images in a selection or under the mouse pointer), always on this computer:
    # "local" (default): the optional local diagram model if installed, else the OCR labels;
    # "off": always just the OCR labels. Older files may say "online" (a removed option): it is
    # treated as "local" when the model is installed, else "off".
    "image_description": {
        "engine": "local",
    },
    # Local diagram model: stop its helper process after this many idle minutes.
    "diagram_idle_unload_minutes": 5,
    "diagram_threads": 0,  # 0 = automatic (half the logical CPUs, at most 8)
    # "auto": NVIDIA acceleration when installed and verified, else the CPU; "cpu": always CPU.
    "diagram_device": "auto",
    # Ctrl+Alt+L voice commands (offline Whisper via CTranslate2):
    "voice_silence_timeout_seconds": 30,
    # "cpu" (default): reliable fast int8 CPU transcription (~5 s, avoids CUDA hangs and GPU
    # contention with the local diagram model); "cuda": NVIDIA GPU.
    "voice_device": "cpu",
    "voice_idle_unload_minutes": 5,
}


def settings_path() -> str:
    override = os.environ.get(SETTINGS_ENV)
    if override:
        return override
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "TextToSpeech", "settings.json")


def load_settings(path: str = "") -> Dict[str, Any]:
    merged = dict(DEFAULTS)
    path = path or settings_path()
    try:
        with open(path, encoding="utf-8") as f:
            user = json.load(f)
        if isinstance(user, dict):
            merged.update(user)
        else:
            logging.warning(f"Ignoring {path}: expected a JSON object.")
    except FileNotFoundError:
        pass
    except Exception as e:
        logging.warning(f"Ignoring unreadable settings file {path}: {e!r}")
    return merged


IMAGE_ENGINES = ("off", "local")
LEGACY_ONLINE_ENGINE = "online"


def image_description_settings(settings: Dict[str, Any] = None) -> Dict[str, Any]:
    """The image_description block with defaults filled in. ``engine`` is "local", "off", or
    "online" for files written by a version that had the (removed) online option; callers migrate
    that value (src.image_description.ImageDescriber.engine_name)."""
    settings = settings if settings is not None else load_settings()
    merged = dict(DEFAULTS["image_description"])
    block = settings.get("image_description")
    if isinstance(block, dict):
        merged.update(block)
        if "engine" not in block and "enabled" in block:  # first-version files
            merged["engine"] = LEGACY_ONLINE_ENGINE if block.get("enabled") else "off"
    engine = str(merged.get("engine") or "local").lower()
    if engine not in IMAGE_ENGINES + (LEGACY_ONLINE_ENGINE,):
        logging.warning(f"Unknown image description engine {engine!r}; using 'local'.")
        engine = "local"
    merged["engine"] = engine
    for stale in ("enabled", "provider", "model", "consent_version", "consented_at"):
        merged.pop(stale, None)
    return merged


def save_settings(updates: Dict[str, Any], path: str = "") -> None:
    """Merge ``updates`` into settings.json (keeping every other key) with an atomic replace."""
    path = path or settings_path()
    current: Dict[str, Any] = {}
    try:
        with open(path, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            current = loaded
    except FileNotFoundError:
        pass
    except Exception as e:
        logging.warning(f"Rewriting unreadable settings file {path}: {e!r}")
    current.update(updates)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="settings_", suffix=".json", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(current, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def set_image_description_engine(engine: str, path: str = "") -> Dict[str, Any]:
    """Select "local" or "off" (stale keys of the removed online option are dropped)."""
    if engine not in IMAGE_ENGINES:
        raise ValueError(f"unknown engine {engine!r}")
    save_settings({"image_description": {"engine": engine}}, path)
    return {"engine": engine}
