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
