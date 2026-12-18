"""Local neural Hebrew voice: renikud G2P (text -> IPA) + a Piper VITS ONNX model (IPA -> audio).

The Piper inference here is a small re-implementation of piper-onnx's phoneme-to-id mapping and
ONNX inputs (MIT, see src/vendor/licenses/piper-onnx-MIT.txt), without its espeak-ng dependency:
phonemes come from the vendored renikud model instead. Models are loaded only from explicit
local paths; nothing is ever downloaded.
"""

import json
import os
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

BOS, EOS, PAD = "^", "$", "_"


def phonemes_to_ids(phonemes: str, id_map: Dict[str, Sequence[int]]) -> List[int]:
    """Piper's id layout: BOS, then every known phoneme followed by PAD, then EOS.
    Unknown symbols are skipped."""
    ids: List[int] = []
    for p in BOS + phonemes:
        if p in id_map:
            ids.extend(id_map[p])
            ids.extend(id_map[PAD])
    ids.extend(id_map[EOS])
    return ids


def word_weights_from_phonemes(phonemes: str) -> List[int]:
    """Relative spoken length of each word (its phoneme count), used to estimate word timing."""
    return [max(1, len(w)) for w in phonemes.split()]


@dataclass
class PiperAudio:
    samples: "object"  # numpy float32 array in [-1, 1]
    sample_rate: int
    word_weights: List[int]


class PiperVoice:
    """Thread-compatible (onnxruntime sessions may be run from any thread)."""

    def __init__(self, voice_dir: str, g2p_dir: str, threads: Optional[int] = None,
                 voice_file: str = "shaul.onnx", config_file: str = "model.config.json"):
        import onnxruntime as ort

        from src.vendor.renikud_onnx import G2P

        with open(os.path.join(voice_dir, config_file), encoding="utf-8") as f:
            config = json.load(f)
        threads = threads or max(1, min(4, (os.cpu_count() or 4) // 2))
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        opts.inter_op_num_threads = 1
        session = ort.InferenceSession(
            os.path.join(voice_dir, voice_file), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        g2p_opts = ort.SessionOptions()
        g2p_opts.intra_op_num_threads = threads
        g2p_opts.inter_op_num_threads = 1
        g2p = G2P(model_path=os.path.join(g2p_dir, "model.onnx"), session_options=g2p_opts)
        self._setup(config, session, g2p)

    @classmethod
    def from_parts(cls, config: dict, session, g2p) -> "PiperVoice":
        """Build from an already-created onnxruntime-like session and G2P (used by tests)."""
        voice = cls.__new__(cls)
        voice._setup(config, session, g2p)
        return voice

    def _setup(self, config: dict, session, g2p) -> None:
        self.config = config
        self.sample_rate = int(config["audio"]["sample_rate"])
        self.id_map = config["phoneme_id_map"]
        inf = config.get("inference", {})
        self.noise_scale = float(inf.get("noise_scale", 0.667))
        self.base_length_scale = float(inf.get("length_scale", 1.0))
        self.noise_w = float(inf.get("noise_w", 0.8))
        self._session = session
        self._input_names = {i.name for i in session.get_inputs()}
        self.g2p = g2p

    def phonemize(self, text: str) -> str:
        return self.g2p.phonemize(text, on_hebrew_leak="ignore")

    def synthesize(self, text: str, length_scale: float = 1.0) -> PiperAudio:
        import numpy as np

        phonemes = self.phonemize(text)
        ids = phonemes_to_ids(phonemes, self.id_map)
        inputs = {
            "input": np.array([ids], dtype=np.int64),
            "input_lengths": np.array([len(ids)], dtype=np.int64),
            "scales": np.array(
                [self.noise_scale, self.base_length_scale * length_scale, self.noise_w], dtype=np.float32
            ),
        }
        if "sid" in self._input_names:
            inputs["sid"] = np.array([0], dtype=np.int64)
        audio = self._session.run(None, inputs)[0]
        return PiperAudio(np.asarray(audio, dtype=np.float32).reshape(-1), self.sample_rate,
                          word_weights_from_phonemes(phonemes))
