"""The app makes NO network calls at runtime: it is 100% local.

1. With every Python socket entry point blocked (the ONLY exception: loopback 127.0.0.1 to the
   port of a running llama-server helper process - the optional TranslateGemma translator or the
   optional local diagram model, see src/llama_server.py), the real speech paths (Hebrew, mixed,
   pure English), the real Ctrl+Alt+T path (both directions) and the image paths run end to end:
   local voices render real audio into memory (played into a simulated MCI device, so nothing is
   audible).
   If TEXTTOSPEECH_TEST_MODELS points at an installed model directory, the real Piper voice and
   the real Opus-MT translators are used; otherwise fakes stand in for the optional models.
2. No module of the app (src/, main.pyw) imports a networking library, except the documented
   loopback client in src/llama_server.py. No online/cloud SDK exists in the app.
3. Pure-English text never enters the clip pipeline: it is spoken directly by SAPI5.
4. Images: reading a selection that contains images (Word temp files, data: URIs, https images,
   network-share paths) and the no-selection picture path make ZERO network calls, with diagram reading off, not
   installed, or running (a fake llama-server child stands in for the model: loopback only).
"""

import ast
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from unittest import mock

from src.local_voices import LocalVoices
from src.model_manager import ModelManager
from src.processing_cue import ProcessingCue
from src.read_aloud_service import ReadAloudService
from src.speech_engine import SpeechEngine
from src.text_model import TextDocument
from src.gemma_translator import GemmaTranslator
from src.llama_server import LlamaServer
from src.translation import TRANSLATOR_FACTORIES, Translator, TranslationService
from tests.test_neural_pipeline import FakeMCI, FakePlayer, FakeSynth

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEST_MODELS = os.environ.get("TEXTTOSPEECH_TEST_MODELS", "")
FAKE_LLAMA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_llama_server.py")

HEBREW = "שלום לכולם, זו בדיקה של הקול המקומי. הכל רץ על המחשב."
MIXED = "הקראה מידית: מסמנים טקסט ולוחצים Ctrl + Alt + R כדי לשמוע אותו מיד."
ENGLISH_PARAGRAPH = "Please send me the updated report. We will review it tomorrow morning."
HEBREW_PARAGRAPH = "אני אאחר קצת לפגישה היום. יש פקקים כבדים בכביש."

PURE_ENGLISH_TEXTS = [
    "Hello world, this is a plain English sentence.",
    "Press Ctrl + Alt + R to read the selected text aloud.",
    "1234567890",
    "3.14 + 2.71 = 5.85",
    "!!! ??? ... --- ***",
    "Café, naïve, résumé, Zoë.",
    "def main():\n    return 0\n\nprint('done')",
    "   padded English text   ",
]


class SocketBlocker:
    """Makes every Python-level network entry point raise, and records the attempts.

    Single, deliberate exception: a TCP connection to 127.0.0.1 on a port that belongs to a
    running llama-server helper (src.llama_server.LOOPBACK_PORTS: TranslateGemma or the local
    diagram model). Such a helper is a local child process of the app (llama.cpp needs AVX-512 as
    a Python library, so it runs as a separate process the app talks to over loopback); these
    connections never leave the computer.
    They are recorded in `loopback` so tests can see exactly what was allowed."""

    def __init__(self):
        self.attempts = []
        self.loopback = []
        self._patches = []

    @staticmethod
    def _allowed(host, port):
        from src.llama_server import LOOPBACK_PORTS

        try:
            return host == "127.0.0.1" and int(port) in LOOPBACK_PORTS
        except (TypeError, ValueError):
            return False

    def _guard(self, name, original, addr_of):
        def guarded(*args, **kwargs):
            addr = addr_of(args)
            if addr is not None and self._allowed(*addr):
                self.loopback.append((name, addr))
                return original(*args, **kwargs)
            self.attempts.append((name, addr))
            raise OSError(f"network access blocked in test: {name} {addr}")

        return guarded

    def __enter__(self):
        sock_addr = lambda a: a[1] if len(a) > 1 and isinstance(a[1], tuple) else None  # (self, address)
        func_addr = lambda a: a[0] if a and isinstance(a[0], tuple) else None  # (address, ...)
        gai_addr = lambda a: (a[0], a[1]) if len(a) >= 2 else None  # (host, port, ...)
        never = lambda a: None
        targets = [
            (socket.socket, "connect", sock_addr),
            (socket.socket, "connect_ex", sock_addr),
            (socket.socket, "sendto", never),
            (socket, "create_connection", func_addr),
            (socket, "getaddrinfo", gai_addr),
            (socket, "gethostbyname", never),
        ]
        for obj, attr, addr_of in targets:
            p = mock.patch.object(obj, attr, self._guard(attr, getattr(obj, attr), addr_of))
            p.start()
            self._patches.append(p)
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False


class FakeCapturer:
    def __init__(self, text):
        self.text = text

    def get_selected_text(self):
        return self.text

    def has_speakable_content(self, text):
        return bool(text) and any(c.isalnum() for c in text)


class FakePiper:
    def synthesize(self, text, length_scale=1.0):
        import numpy as np

        n = 2205 + 50 * len(text)
        return type("A", (), {
            "samples": (0.3 * np.sin(np.arange(n) / 8.0)).astype(np.float32),
            "sample_rate": 22050,
            "word_weights": [max(1, len(w)) for w in text.split()],
        })()


class FakeTranslator(Translator):
    model_id = "fake-mt"

    def directions(self):
        return ["he->en", "en->he"]

    def translate_batch(self, sentences, source, target):
        word = "תרגום" if target == "he" else "translated"
        return [f"{word} {i}." for i, _ in enumerate(sentences)]


def models_for_test():
    if TEST_MODELS and os.path.isdir(TEST_MODELS):
        return ModelManager(root=TEST_MODELS), True
    return ModelManager(root=tempfile.mkdtemp(prefix="tts_no_models_")), False


class TestNoNetworkAtRuntime(unittest.TestCase):
    def test_blocker_really_blocks(self):
        with SocketBlocker() as blocker:
            with self.assertRaises(OSError):
                socket.create_connection(("example.com", 443), timeout=1)
            with self.assertRaises(OSError):
                socket.getaddrinfo("example.com", 443)
        self.assertEqual(len(blocker.attempts), 2)

    def test_speech_and_translation_paths_make_no_network_calls(self):
        with SocketBlocker() as blocker:
            models, real = models_for_test()
            piper_factory = None if real and models.is_component_installed("hebrew-voice") else (lambda v, g: FakePiper())
            if piper_factory is not None:
                # Pretend the Hebrew voice component is installed so the Piper path is exercised.
                models.model_dir = lambda name, _orig=models.model_dir: _orig(name) or tempfile.gettempdir()
            voices = LocalVoices(models=models, piper_factory=piper_factory)
            mci = FakeMCI(clip_ms=20)
            engine = SpeechEngine(
                processing_cue=ProcessingCue(player=FakePlayer(), grace_seconds=0.01),
                mci_send=mci,
                voices=voices,
            )
            self.addCleanup(engine.cleanup)
            engine._voice = mock.MagicMock(name="SAPI.SpVoice")  # direct SAPI path stays silent
            engine.warm_up_async().result(timeout=60)

            for text in (HEBREW, MIXED):
                engine.speak(text, async_mode=True)
                self.assertTrue(engine.wait_until_done(60))
            engine.speak("Plain English stays on the direct SAPI voice.", async_mode=True)
            played_speech = len(mci.played)
            self.assertGreaterEqual(played_speech, 3)
            self.assertTrue(all(p.startswith("<audio") for p in mci.played))  # real rendered audio

            gemma_real = real and models.is_component_installed("translation-gemma")
            if real and models.is_component_installed("translation"):
                factories = None  # real engines (TranslateGemma for en->he too, if installed)
            else:
                factories = {"fake": lambda m: FakeTranslator()}
            if not gemma_real:
                # The optional TranslateGemma engine via a FAKE llama-server child process, so the
                # loopback path is exercised even without the 2.5 GB model.
                fake_gemma = GemmaTranslator(
                    LlamaServer([sys.executable, FAKE_LLAMA, "-m", "fake.gguf"], threads=1), "fake-gemma"
                )
                self.addCleanup(fake_gemma.close)
                factories = {"translategemma": (lambda m: fake_gemma, ("en->he",)), **(factories or TRANSLATOR_FACTORIES)}
            translator = TranslationService(models=models, factories=factories, start_idle_watcher=False)
            if factories is not None:
                translator.is_installed = lambda: True
            for text, kb in ((ENGLISH_PARAGRAPH, "he"), (HEBREW_PARAGRAPH, "en")):
                service = ReadAloudService(
                    engine=engine,
                    capturer=FakeCapturer(text),
                    hotkey_mgr=mock.MagicMock(),
                    feedback_beeps=False,
                    translator=translator,
                    keyboard_language_fn=lambda kb=kb: kb,
                )
                service.on_translate_pressed()
                self.assertTrue(engine.wait_until_done(60))
                doc = service.get_current_doc()
                self.assertIsNotNone(doc)
                self.assertGreater(doc.total_words, 0)
                if kb == "he":
                    self.assertTrue(engine.is_hebrew(doc.raw_text))
                else:
                    self.assertFalse(engine.is_hebrew(doc.raw_text))
            self.assertGreater(len(mci.played), played_speech)
            self.assertEqual(translator.fallback_count, 0)  # en->he really went through the helper
        self.assertEqual(blocker.attempts, [], f"network access attempted: {blocker.attempts}")
        self.assertTrue(blocker.loopback, "the TranslateGemma helper was not used")
        self.assertTrue(all(addr[0] == "127.0.0.1" for _, addr in blocker.loopback))

    def test_only_the_helper_port_is_reachable_while_it_runs(self):
        server = LlamaServer([sys.executable, FAKE_LLAMA], threads=1)
        self.addCleanup(server.stop)
        with SocketBlocker() as blocker:
            server.start()
            self.assertTrue(server.wait_ready(10))
            other = server.port + 1 if server.port < 65535 else server.port - 1
            for addr in (("127.0.0.1", other), ("93.184.216.34", 443), ("localhost", server.port)):
                with self.assertRaises(OSError):
                    socket.create_connection(addr, timeout=1)
            with self.assertRaises(OSError):
                socket.getaddrinfo("example.com", 443)
            server.stop()
            with self.assertRaises(OSError):  # port no longer allowed once the helper stopped
                socket.create_connection(("127.0.0.1", server.port), timeout=1)
        self.assertEqual(len(blocker.attempts), 5)


NETWORK_MODULES = {
    "socket", "ssl", "urllib", "http", "requests", "httpx", "httpx2", "aiohttp", "websockets",
    "edge_tts", "huggingface_hub", "ftplib", "smtplib", "xmlrpc", "asyncio", "anthropic",
    "google", "openai",
}


class TestNoNetworkImports(unittest.TestCase):
    def app_files(self):
        files = [os.path.join(BASE_DIR, "main.pyw")]
        for root, _, names in os.walk(os.path.join(BASE_DIR, "src")):
            files += [os.path.join(root, n) for n in names if n.endswith(".py")]
        return files

    @staticmethod
    def allowed_loopback_client(path, module):
        # src/llama_server.py talks to its own llama-server children on 127.0.0.1 only (see the
        # module docstring); it is the single place allowed to use sockets / http.client.
        return os.path.basename(path) == "llama_server.py" and module in ("socket", "http.client")

    def test_no_online_client_remains(self):
        names = {os.path.basename(p) for p in self.app_files()}
        for gone in ("anthropic_describer.py", "api_key_store.py", "image_description_ui.py"):
            self.assertNotIn(gone, names)
        for path in self.app_files():
            with open(path, encoding="utf-8") as f:
                text = f.read().lower()
            for needle in ("api.anthropic.com", "credential manager", "win32cred", "import anthropic"):
                self.assertNotIn(needle, text, f"{path} mentions {needle}")

    def test_app_code_imports_no_network_library(self):
        offenders = []
        for path in self.app_files():
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read(), path)
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    names = [node.module]
                for n in names:
                    if n.split(".")[0] in NETWORK_MODULES and not self.allowed_loopback_client(path, n):
                        offenders.append(f"{os.path.relpath(path, BASE_DIR)}: {n}")
        self.assertEqual(offenders, [])

    def test_online_tts_is_gone(self):
        for rel in ("main.pyw", "src/speech_engine.py", "src/models_manifest.json"):
            with open(os.path.join(BASE_DIR, rel), encoding="utf-8") as f:
                content = f.read().lower()
            for needle in ("edge-tts", "edge_tts", "hilaneural"):
                self.assertFalse(needle in content, f"{rel} still mentions {needle}")
        # The installer mentions edge-tts only to REMOVE the legacy package (older versions
        # installed it for the online voice): never as a dependency, never pip-installed.
        with open(os.path.join(BASE_DIR, "install.ps1"), encoding="utf-8") as f:
            lines = [l.lower() for l in f.read().splitlines() if "edge" in l.lower() and "tts" in l.lower()]
        self.assertTrue(lines)
        for line in lines:
            self.assertNotIn("pip install", line)
            self.assertNotIn('name = "edge-tts"', line)
        self.assertTrue(any("pip uninstall -y edge-tts" in l for l in lines))

    def test_offline_environment_is_enforced_at_startup(self):
        with open(os.path.join(BASE_DIR, "main.pyw"), encoding="utf-8") as f:
            self.assertIn("enforce_offline_environment()", f.read())


class TestImageNetworkGuarantee(unittest.TestCase):
    """Images in a selection and with nothing selected (clipboard picture): no network."""

    def setUp(self):
        from tests.image_fixtures import cf_html, png_bytes

        self.tmp = tempfile.mkdtemp(prefix="tts_img_offline_")
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        word_file = os.path.join(self.tmp, "clip_image001.png")
        with open(word_file, "wb") as f:
            f.write(png_bytes(500, 300, 1))
        import base64

        data_uri = "data:image/png;base64," + base64.b64encode(png_bytes(300, 200, 2)).decode()
        self.html = cf_html(
            "<p>The pipeline is shown below.</p>"
            f'<img src="file:///{word_file.replace(os.sep, "/")}" alt="Pipeline">'
            "<p>Then the results.</p>"
            f'<img src="{data_uri}">'
            '<img src="https://example.com/remote-diagram.png" alt="Remote">'
            '<img src="file://fileserver/share/diagram.png">'
            "<p>End of section.</p>"
        )
        self.clip_png = png_bytes(640, 360, 3)

    def make_service(self, describer):
        from tests.test_clipboard_backup import CF_HTML, CF_PNG, FakeClipboard, utf16z
        from src.text_capturer import TextCapturer
        import win32con

        cb = FakeClipboard({CF_PNG: self.clip_png})
        capturer = TextCapturer(clipboard_api=cb)
        copied = {win32con.CF_UNICODETEXT: utf16z("The pipeline is shown below. Then the results. End of section."),
                  CF_HTML: self.html}

        def fake_copy(combo=None):
            cb.data = dict(copied)

        capturer.send_copy_keys = fake_copy
        capturer.release_hotkey_keys = lambda *a, **k: None
        capturer.get_foreground_process_name = lambda hwnd: "WINWORD.EXE"
        capturer.get_foreground_window_info = lambda: (1, "OpusApp", "")
        self.mci = FakeMCI(clip_ms=10)
        engine = SpeechEngine(
            processing_cue=ProcessingCue(player=FakePlayer(), grace_seconds=0.01),
            synthesizer=FakeSynth(delay=0.0),
            mci_send=self.mci,
        )
        engine._voice = mock.MagicMock(name="SAPI.SpVoice")
        self.addCleanup(engine.cleanup)
        from src.screen_images import ScreenImageFinder

        finder = getattr(self, "screen_finder", None) or ScreenImageFinder(available=lambda: False)
        service = ReadAloudService(engine=engine, capturer=capturer, hotkey_mgr=mock.MagicMock(),
                                   feedback_beeps=False, image_describer=describer, screen_finder=finder)
        return service, engine, cb

    def make_describer(self, engine="local", local=None, ocr=None):
        from src.image_description import ImageDescriber

        settings = {"engine": engine}
        engines = {"local": local} if local is not None else None
        return ImageDescriber(settings_loader=lambda: settings, ocr=ocr, engines=engines)

    def assert_text_order(self, text):
        self.assertIn("The pipeline is shown below.", text)
        self.assertLess(text.index("shown below"), text.index("Then the results"))
        self.assertIn("Image: Remote.", text)  # announced, never downloaded
        self.assertTrue(text.endswith("End of section."))

    def test_off_and_not_installed_make_zero_network_calls(self):
        from tests.test_clipboard_backup import CF_PNG

        for engine_name, notice in (("off", "Diagram reading is off. Reading labels only."),
                                    ("local", "Diagram reading is not installed.")):
            with self.subTest(engine=engine_name):
                # "local" with an empty models folder = the component is not installed.
                from src.description_engines import LocalModelEngine

                describer = self.make_describer(engine_name, local=LocalModelEngine(models=ModelManager(root=self.tmp)))
                self.addCleanup(describer.close)
                with SocketBlocker() as blocker:
                    service, engine, cb = self.make_service(describer)
                    service.on_hotkey_pressed()  # Ctrl+Alt+R on a selection with 4 images
                    self.assertTrue(engine.wait_until_done(30))
                    doc = service.get_current_doc()
                    watcher = mock.MagicMock()  # a Win+Shift+S picture from a few seconds ago
                    watcher.has_fresh_image.return_value = True
                    watcher.fresh_image_age.return_value = 3.0
                    service._clipboard_watcher = watcher
                    # Ctrl+Alt+R / Ctrl+Alt+T with nothing selected
                    self.assertTrue(service._describe_without_selection(language="en"))
                    self.assertTrue(engine.wait_until_done(30))
                self.assertEqual(blocker.attempts, [], f"network access attempted: {blocker.attempts}")
                self.assertEqual(blocker.loopback, [])
                self.assert_text_order(doc.raw_text)
                self.assertIn(notice, service.get_current_doc().raw_text)
                self.assertEqual(cb.data, {CF_PNG: self.clip_png})  # describing it never wrote the clipboard

    def test_local_model_uses_only_its_loopback_helper(self):
        """The real engine stack with a FAKE llama-server child (no model): the only connections
        are to that helper's own port on 127.0.0.1."""
        from src import diagram_model as dm
        from src.description_engines import LocalModelEngine
        from tests.test_diagram_model import fake_server_factory

        paths = dm.DiagramPaths("m.gguf", "mmproj.gguf", "llama-server.exe", None)
        made = fake_server_factory()
        model = dm.DiagramModel(paths, self.tmp, server_factory=made, idle_seconds=0, selftest=None)
        self.addCleanup(model.stop)
        local = LocalModelEngine(model_factory=lambda p: model, ocr_factory=lambda: None)
        local._paths = lambda: paths
        describer = self.make_describer("local", local=local)
        self.addCleanup(describer.close)
        with SocketBlocker() as blocker:
            service, engine, _ = self.make_service(describer)
            service.on_hotkey_pressed()
            self.assertTrue(engine.wait_until_done(60))
            text = service.get_current_doc().raw_text
        self.assertEqual(blocker.attempts, [], f"network access attempted: {blocker.attempts}")
        port = made.made[0][1].port
        self.assertTrue(blocker.loopback)
        self.assertTrue(all(addr == ("127.0.0.1", port) for _, addr in blocker.loopback), blocker.loopback)
        self.assert_text_order(text)
        self.assertEqual(text.count("Diagram. A flowchart that reads user input"), 2)  # Word file + data: URI


class TestPureEnglishSpokenDirectly(unittest.TestCase):
    def make_engine(self):
        self.synth = FakeSynth(delay=0.0)
        self.mci = FakeMCI(clip_ms=50)
        engine = SpeechEngine(
            processing_cue=ProcessingCue(player=FakePlayer(), grace_seconds=0.01),
            synthesizer=self.synth,
            mci_send=self.mci,
        )
        engine._voice = mock.MagicMock(name="SAPI.SpVoice")
        self.addCleanup(engine.cleanup)
        return engine

    def sapi_spoken(self, engine):
        return [c.args[0] for c in engine._voice.Speak.call_args_list if c.args and c.args[0]]

    def test_pure_english_never_enters_clip_pipeline(self):
        for text in PURE_ENGLISH_TEXTS:
            for async_mode in (True, False):
                with self.subTest(text=text, async_mode=async_mode):
                    engine = self.make_engine()
                    self.assertFalse(engine.uses_clip_pipeline(text))
                    self.assertTrue(engine.speak(text, async_mode=async_mode))
                    self.assertIn(text.strip(), self.sapi_spoken(engine))
                    time.sleep(0.02)
                    self.assertEqual(self.synth.calls, [])
                    self.assertIsNone(engine._worker)

    def test_seek_in_pure_english_document_uses_direct_sapi(self):
        engine = self.make_engine()
        doc = TextDocument("First second third fourth fifth sixth 7 8 9.")
        engine.speak(doc.raw_text)
        for idx in (0, 2, 5, 8, 100, -3):
            self.assertTrue(engine.seek_and_play(doc, idx))
        self.assertIn("third fourth fifth sixth 7 8 9.", self.sapi_spoken(engine))
        self.assertEqual(self.synth.calls, [])

    def test_hebrew_and_mixed_text_use_clip_pipeline(self):
        engine = self.make_engine()
        self.assertTrue(engine.uses_clip_pipeline("שלום"))
        self.assertTrue(engine.uses_clip_pipeline("Mostly English text with one Hebrew letter א"))


if __name__ == "__main__":
    unittest.main()
