"""Locates locally installed model components. Runtime code: it never downloads anything.

Models are installed by the installer (tools/install_models.py), after the user agreed, into
    %LOCALAPPDATA%\\TextToSpeech\\models\\<name>-<version>\\
with an `installed.json` describing the pinned source (repo, revision, sha256 of every file).
At runtime a model counts as installed only if that directory, its installed.json (for the
same version as src/models_manifest.json) and all of its runtime files are present.
"""

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional

MANIFEST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models_manifest.json")
MODELS_DIR_ENV = "TEXTTOSPEECH_MODELS_DIR"  # override (tests, portable installs)
INSTALLED_MARKER = "installed.json"

COMPONENT_HEBREW_VOICE = "hebrew-voice"
COMPONENT_TRANSLATION = "translation"


def enforce_offline_environment() -> None:
    """Belt and braces: make sure no library we load ever tries to reach a model hub."""
    for var in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_DATASETS_OFFLINE"):
        os.environ[var] = "1"
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")


def default_models_root() -> str:
    override = os.environ.get(MODELS_DIR_ENV)
    if override:
        return override
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "TextToSpeech", "models")


def default_data_root() -> str:
    r"""%LOCALAPPDATA%\TextToSpeech: models, settings.json and per-component runtime data (for
    example diagram/ for the diagram self-test result). The uninstaller removes all of it."""
    return os.path.dirname(os.path.abspath(default_models_root()))


def load_manifest(path: str = MANIFEST_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _importable(module: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


@dataclass
class ModelSpec:
    name: str
    version: str
    kind: str
    runtime_files: List[str]
    info: dict = field(default_factory=dict)

    @property
    def dir_name(self) -> str:
        return f"{self.name}-{self.version}"


class ModelManager:
    def __init__(self, root: Optional[str] = None, manifest: Optional[dict] = None):
        self.root = root or default_models_root()
        self.manifest = manifest if manifest is not None else load_manifest()
        self._logged_missing: set = set()

    # ------------------------------------------------------------------ manifest
    def model_spec(self, name: str) -> ModelSpec:
        m = self.manifest["models"][name]
        return ModelSpec(name, m["version"], m.get("kind", ""), list(m.get("runtime_files", [])), m)

    def component_models(self, component: str) -> List[str]:
        return list(self.manifest["components"][component]["models"])

    def components(self) -> Dict[str, dict]:
        return dict(self.manifest.get("components", {}))

    # ------------------------------------------------------------------ install state
    def model_dir(self, name: str) -> Optional[str]:
        """Directory of an installed, complete model, or None (never raises)."""
        try:
            spec = self.model_spec(name)
        except KeyError:
            return None
        path = os.path.join(self.root, spec.dir_name)
        marker = os.path.join(path, INSTALLED_MARKER)
        try:
            with open(marker, encoding="utf-8") as f:
                meta = json.load(f)
            if meta.get("name") != name or meta.get("version") != spec.version:
                raise ValueError("installed.json does not match the manifest")
            for rel in spec.runtime_files:
                fp = os.path.join(path, rel)
                if not os.path.isfile(fp) or os.path.getsize(fp) == 0:
                    raise FileNotFoundError(rel)
        except Exception as e:
            if name not in self._logged_missing:
                self._logged_missing.add(name)
                logging.info(f"Model '{name}' is not installed (looked in {path}): {e!r}")
            return None
        return path

    def is_component_installed(self, component: str) -> bool:
        try:
            models = self.component_models(component)
        except KeyError:
            return False
        imports = self.manifest["components"][component].get("verify_imports", [])
        if not models:
            # pip-only component: installed when its modules can be imported.
            return bool(imports) and all(_importable(m) for m in imports)
        # Models AND their Python packages (for example Tesseract's models need tesserocr).
        return all(self.model_dir(m) is not None for m in models) and all(_importable(m) for m in imports)
