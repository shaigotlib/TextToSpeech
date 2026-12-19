"""Local voices: the Piper engine with a fake ONNX model, Asaf fallback when Piper models are
missing or fail, speed mapping, PCM trimming, and the model manager's install detection."""

import json
import os
import shutil
import struct
import tempfile
import unittest

import numpy as np

from src.local_voices import (
    BACKEND_ASAF,
    BACKEND_PIPER,
    BACKEND_SAPI,
    LocalVoices,
    estimate_word_starts,
    piper_length_scale,
    trim_pcm16,
)
from src.model_manager import INSTALLED_MARKER, ModelManager, load_manifest
from src.piper_voice import PiperVoice, phonemes_to_ids, word_weights_from_phonemes

CONFIG = {
    "audio": {"sample_rate": 16000},
    "inference": {"noise_scale": 0.667, "length_scale": 1.0, "noise_w": 0.8},
    "phoneme_id_map": {"^": [1], "$": [2], "_": [0], " ": [3], "a": [10], "b": [11], "ˈ": [12], ".": [13]},
}


class FakeInput:
    def __init__(self, name):
        self.name = name


class FakeOnnxSession:
    """Stands in for the Piper VITS model: returns 1 ms of tone per input id, scaled by
    length_scale, shaped like the real output [1, 1, 1, samples]."""

    def __init__(self, with_sid=False):
        self.calls = []
        self.with_sid = with_sid

    def get_inputs(self):
        names = ["input", "input_lengths", "scales"] + (["sid"] if self.with_sid else [])
        return [FakeInput(n) for n in names]

    def run(self, _outputs, inputs):
        self.calls.append(inputs)
        n = int(len(inputs["input"][0]) * 16 * inputs["scales"][1])
        tone = (0.5 * np.sin(np.arange(n) / 3.0)).astype(np.float32)
        silence = np.zeros(800, dtype=np.float32)
        return [np.concatenate([silence, tone, silence]).reshape(1, 1, 1, -1)]


class FakeG2P:
    def __init__(self):
        self.calls = []

    def phonemize(self, text, on_hebrew_leak="warn"):
        self.calls.append(text)
        return "ab bˈa ab."


class TestPiperEngine(unittest.TestCase):
    def test_phoneme_id_layout_matches_piper(self):
        ids = phonemes_to_ids("ab", CONFIG["phoneme_id_map"])
        self.assertEqual(ids, [1, 0, 10, 0, 11, 0, 2])  # ^ _ a _ b _ $
        self.assertEqual(phonemes_to_ids("a?", CONFIG["phoneme_id_map"]), [1, 0, 10, 0, 2])  # unknown skipped
        self.assertEqual(word_weights_from_phonemes("ab bˈa ab."), [2, 3, 3])

    def test_synthesize_with_fake_model(self):
        session, g2p = FakeOnnxSession(), FakeG2P()
        voice = PiperVoice.from_parts(CONFIG, session, g2p)
        audio = voice.synthesize("שלום עולם", length_scale=1.0)
        self.assertEqual(g2p.calls, ["שלום עולם"])
        inputs = session.calls[0]
        self.assertEqual(inputs["input"].dtype, np.int64)
        self.assertEqual(list(inputs["input_lengths"]), [inputs["input"].shape[1]])
        np.testing.assert_allclose(inputs["scales"], [0.667, 1.0, 0.8], rtol=1e-6)
        self.assertNotIn("sid", inputs)
        self.assertEqual(audio.sample_rate, 16000)
        self.assertEqual(audio.samples.ndim, 1)
        self.assertEqual(audio.word_weights, [2, 3, 3])

    def test_length_scale_controls_duration_and_sid_when_needed(self):
        session = FakeOnnxSession(with_sid=True)
        voice = PiperVoice.from_parts(CONFIG, session, FakeG2P())
        normal = voice.synthesize("x", length_scale=1.0)
        slow = voice.synthesize("x", length_scale=2.0)
        self.assertGreater(len(slow.samples), len(normal.samples))
        self.assertAlmostEqual(float(session.calls[1]["scales"][1]), 2.0)
        self.assertIn("sid", session.calls[0])

    def test_speed_maps_to_length_scale(self):
        self.assertAlmostEqual(piper_length_scale(0), 1.0)
        self.assertAlmostEqual(piper_length_scale(10), 0.5)  # 2x faster
        self.assertAlmostEqual(piper_length_scale(-10), 2.0)  # half speed
        self.assertAlmostEqual(piper_length_scale(99), 0.5)  # clamped
        self.assertLess(piper_length_scale(3), 1.0)


class TestPcmHelpers(unittest.TestCase):
    def test_trim_keeps_speech_and_small_margins(self):
        sr = 1000
        loud = struct.pack("<h", 10000) * 100
        pcm = b"\x00\x00" * 500 + loud + b"\x00\x00" * 700
        out, lead = trim_pcm16(pcm, sr)
        self.assertAlmostEqual(lead, 0.48)  # 500 samples minus 20 ms lead margin
        self.assertEqual(len(out) // 2, 20 + 100 + 30)
        self.assertEqual(trim_pcm16(b"\x00\x00" * 50, sr), (b"", 0.0))
        self.assertEqual(trim_pcm16(b"", sr), (b"", 0.0))

    def test_word_starts(self):
        self.assertEqual(estimate_word_starts([1, 1, 2], 4.0), [0.0, 1.0, 2.0])


class FakeSapiVoice:
    def __init__(self, registry):
        self.registry = registry
        self.Voice = None
        self.AudioOutputStream = None
        self.Rate = 0

    def Speak(self, text, flags):
        self.registry.spoken.append((getattr(self.Voice, "desc", "default"), text, self.Rate))
        self.AudioOutputStream.data = b"\x00\x00" * 10 + struct.pack("<h", 8000) * 400 + b"\x00\x00" * 10


class FakeStream:
    def __init__(self):
        self.Format = None
        self.data = b""

    def GetData(self):
        return self.data


class FakeToken:
    def __init__(self, desc, lang):
        self.desc, self.lang = desc, lang

    def GetAttribute(self, name):
        return self.lang if name == "Language" else ""

    def GetDescription(self):
        return self.desc


class FakeTokens:
    def __init__(self, items):
        self.items = items
        self.Count = len(items)

    def Item(self, i):
        return self.items[i]


class FakeCategory:
    def __init__(self, registry):
        self.registry = registry
        self.id = None

    def SetId(self, cid, create):
        self.id = cid

    def EnumerateTokens(self):
        return FakeTokens(self.registry.tokens.get(self.id.rsplit("\\", 2)[-2], []))


class FakeCom:
    """Minimal SAPI COM surface used by LocalVoices."""

    def __init__(self, hebrew=True):
        self.spoken = []
        self.tokens = {"Speech_OneCore": [FakeToken("Microsoft Zira", "409"), FakeToken("Microsoft Asaf", "40D")]}
        if not hebrew:
            self.tokens["Speech_OneCore"] = self.tokens["Speech_OneCore"][:1]

    def __call__(self, progid):
        return {
            "SAPI.SpVoice": lambda: FakeSapiVoice(self),
            "SAPI.SpMemoryStream": FakeStream,
            "SAPI.SpAudioFormat": lambda: type("Fmt", (), {"Type": 0})(),
            "SAPI.SpObjectTokenCategory": lambda: FakeCategory(self),
        }[progid]()


def make_installed_models(root, names):
    manifest = load_manifest()
    for name in names:
        m = manifest["models"][name]
        d = os.path.join(root, f"{name}-{m['version']}")
        os.makedirs(d, exist_ok=True)
        for rel in m["runtime_files"]:
            with open(os.path.join(d, rel), "wb") as f:
                f.write(b"x")
        with open(os.path.join(d, INSTALLED_MARKER), "w", encoding="utf-8") as f:
            json.dump({"name": name, "version": m["version"]}, f)


class TestLocalVoicesRouting(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tts_models_")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.com = FakeCom()

    def piper_factory(self, voice_dir, g2p_dir):
        self.factory_args = (voice_dir, g2p_dir)
        return PiperVoice.from_parts(CONFIG, FakeOnnxSession(), FakeG2P())

    def test_hebrew_uses_piper_when_installed(self):
        make_installed_models(self.root, ["piper-he-shaul", "renikud-g2p"])
        voices = LocalVoices(ModelManager(root=self.root), piper_factory=self.piper_factory, dispatch=self.com)
        res = voices.synthesize("he", "שלום עולם", 0)
        self.assertEqual(res.backend, BACKEND_PIPER)
        self.assertEqual(res.sample_rate, 16000)
        self.assertGreater(len(res.pcm), 0)
        self.assertEqual(len(res.word_starts), 3)
        self.assertTrue(self.factory_args[0].endswith("piper-he-shaul-" + load_manifest()["models"]["piper-he-shaul"]["version"]))
        self.assertEqual(voices.cache_tag("he"), BACKEND_PIPER)

    def test_missing_piper_models_fall_back_to_asaf_and_log(self):
        voices = LocalVoices(ModelManager(root=self.root), piper_factory=self.piper_factory, dispatch=self.com)
        with self.assertLogs(level="WARNING") as logs:
            res = voices.synthesize("he", "שלום", 3)
        self.assertEqual(res.backend, BACKEND_ASAF)
        self.assertEqual(self.com.spoken, [("Microsoft Asaf", "שלום", 3)])
        self.assertTrue(any("falls back to the Windows voice Asaf" in m for m in logs.output))
        self.assertTrue(voices.has_hebrew_voice())

    def test_piper_runtime_failure_falls_back_to_asaf(self):
        make_installed_models(self.root, ["piper-he-shaul", "renikud-g2p"])

        class Broken:
            def synthesize(self, *a, **k):
                raise RuntimeError("onnx error")

        voices = LocalVoices(ModelManager(root=self.root), piper_factory=lambda v, g: Broken(), dispatch=self.com)
        res = voices.synthesize("he", "שלום", 0)
        self.assertEqual(res.backend, BACKEND_ASAF)

    def test_piper_load_failure_falls_back_to_asaf(self):
        make_installed_models(self.root, ["piper-he-shaul", "renikud-g2p"])

        def bad_factory(v, g):
            raise RuntimeError("corrupt model file")

        voices = LocalVoices(ModelManager(root=self.root), piper_factory=bad_factory, dispatch=self.com)
        self.assertEqual(voices.synthesize("he", "שלום", 0).backend, BACKEND_ASAF)
        self.assertEqual(voices.hebrew_backend(), BACKEND_ASAF)

    def test_english_runs_use_local_sapi_voice(self):
        make_installed_models(self.root, ["piper-he-shaul", "renikud-g2p"])
        voices = LocalVoices(ModelManager(root=self.root), piper_factory=self.piper_factory, dispatch=self.com)
        res = voices.synthesize("en", "GitHub Actions", -2)
        self.assertEqual(res.backend, BACKEND_SAPI)
        self.assertEqual(self.com.spoken, [("default", "GitHub Actions", -2)])
        self.assertEqual(res.word_starts[0], 0.0)

    def test_no_hebrew_voice_at_all(self):
        com = FakeCom(hebrew=False)
        voices = LocalVoices(ModelManager(root=self.root), dispatch=com)
        self.assertFalse(voices.has_hebrew_voice())
        self.assertEqual(voices.synthesize("he", "שלום", 0).backend, BACKEND_SAPI)

    def test_warm_up_loads_piper_and_runs_a_tiny_synthesis(self):
        make_installed_models(self.root, ["piper-he-shaul", "renikud-g2p"])
        voices = LocalVoices(ModelManager(root=self.root), piper_factory=self.piper_factory, dispatch=self.com)
        voices.warm_up()
        self.assertTrue(voices.warmed_up.is_set())
        self.assertEqual(voices.hebrew_backend(), BACKEND_PIPER)
        self.assertTrue(voices.has_hebrew_voice())


class TestModelManager(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tts_models_")
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_manifest_pins_revisions_and_hashes(self):
        manifest = load_manifest()
        for name, m in manifest["models"].items():
            for f in m["files"]:
                self.assertRegex(f["sha256"], r"^[0-9a-f]{64}$", f"{name}/{f['path']}")
                self.assertGreater(f["size"], 0)
                if "url" in f and f["url"].startswith("https://raw.githubusercontent.com/"):
                    # a repository file pinned to a commit (the Tesseract language models)
                    self.assertRegex(f["url"], r"^https://raw\.githubusercontent\.com/[\w.-]+/[\w.-]+/[0-9a-f]{40}/", name)
                elif "url" in f:  # pinned release artifact (e.g. the llama.cpp runtime)
                    self.assertTrue(f["url"].startswith("https://github.com/ggml-org/llama.cpp/releases/download/"))
                else:  # Hugging Face file pinned to a commit
                    self.assertRegex(m["revision"], r"^[0-9a-f]{40}$", name)
        gemma = manifest["components"]["translation-gemma"]
        self.assertFalse(gemma["default"])  # optional, default NO
        self.assertEqual(gemma["requires"], ["translation"])
        self.assertEqual(manifest["models"]["translategemma-4b-q4km"]["direction"], "en->he")
        for cname, c in manifest["components"].items():
            for model in c["models"]:
                self.assertIn(model, manifest["models"], cname)

    def test_installed_detection(self):
        mm = ModelManager(root=self.root)
        self.assertFalse(mm.is_component_installed("translation"))
        make_installed_models(self.root, ["opus-mt-tc-big-he-en"])
        self.assertFalse(ModelManager(root=self.root).is_component_installed("translation"))
        make_installed_models(self.root, ["opus-mt-en-he"])
        self.assertTrue(ModelManager(root=self.root).is_component_installed("translation"))
        self.assertFalse(ModelManager(root=self.root).is_component_installed("no-such-component"))

    def test_incomplete_or_wrong_version_is_not_installed(self):
        make_installed_models(self.root, ["renikud-g2p"])
        mm = ModelManager(root=self.root)
        d = mm.model_dir("renikud-g2p")
        self.assertIsNotNone(d)
        with open(os.path.join(d, INSTALLED_MARKER), "w", encoding="utf-8") as f:
            json.dump({"name": "renikud-g2p", "version": "old"}, f)
        self.assertIsNone(ModelManager(root=self.root).model_dir("renikud-g2p"))
        make_installed_models(self.root, ["renikud-g2p"])
        os.remove(os.path.join(d, "model.onnx"))
        self.assertIsNone(ModelManager(root=self.root).model_dir("renikud-g2p"))

    def test_models_dir_env_override(self):
        old = os.environ.get("TEXTTOSPEECH_MODELS_DIR")
        os.environ["TEXTTOSPEECH_MODELS_DIR"] = self.root
        try:
            self.assertEqual(ModelManager().root, self.root)
        finally:
            if old is None:
                del os.environ["TEXTTOSPEECH_MODELS_DIR"]
            else:
                os.environ["TEXTTOSPEECH_MODELS_DIR"] = old


if __name__ == "__main__":
    unittest.main()
