"""Optional TranslateGemma (en->he) engine, tested with a FAKE llama-server child process
(tests/fake_llama_server.py, no model): lifecycle, loopback-only binding, hidden start, API key,
kill-on-exit, en->he routing, fallback to Opus-MT on failure/timeout, and the settings switch."""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

from src import gemma_translator as g
from src.gemma_translator import CREATE_NO_WINDOW, GemmaTranslator, LlamaServer, build_prompt, gemma_factory
from src.model_manager import ModelManager
from src.translation import Translator, TranslationService
from tests.test_local_voices import make_installed_models

FAKE_SERVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_llama_server.py")


def fake_server(**kw):
    return LlamaServer([sys.executable, FAKE_SERVER, "-m", "fake.gguf"], threads=2, **kw)


def pid_alive(pid):
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    return str(pid) in out


class FakeOpus(Translator):
    model_id = "fake-opus"
    stream_batch_size = 4

    def __init__(self):
        self.calls = []

    def directions(self):
        return ["he->en", "en->he"]

    def translate_batch(self, sentences, source, target):
        self.calls.append((list(sentences), source, target))
        return [f"[opus {source}->{target}] {s}" for s in sentences]


class TestPrompt(unittest.TestCase):
    def test_official_gemma_prompt(self):
        p = build_prompt("Hello there.", "en", "he")
        self.assertTrue(p.startswith("<start_of_turn>user\nYou are a professional English (en) to Hebrew (he) translator."))
        self.assertTrue(p.endswith("into Hebrew:\n\n\nHello there.<end_of_turn>\n<start_of_turn>model\n"))


class TestLlamaServerProcess(unittest.TestCase):
    def test_start_hidden_on_random_loopback_port_and_stop(self):
        calls = []

        def spy_popen(args, **kwargs):
            calls.append((args, kwargs))
            return subprocess.Popen(args, **kwargs)

        server = fake_server(popen=spy_popen)
        self.addCleanup(server.stop)
        server.start()
        args, kwargs = calls[0]
        self.assertEqual(args[args.index("--host") + 1], "127.0.0.1")
        self.assertIn("--offline", args)
        self.assertEqual(int(args[args.index("--port") + 1]), server.port)
        self.assertTrue(kwargs["creationflags"] & CREATE_NO_WINDOW)  # no console window
        self.assertIn(server.port, g.LOOPBACK_PORTS)
        self.assertTrue(server.wait_ready(10))
        self.assertEqual(server.complete(build_prompt("Hi.", "en", "he"), timeout=5).strip(), "[he] עברית Hi.")
        pid = server.proc.pid
        server.stop()
        self.assertNotIn(server.port, g.LOOPBACK_PORTS)
        self.assertFalse(server.is_running())
        time.sleep(0.3)
        self.assertFalse(pid_alive(pid))

    def test_random_port_differs_between_launches(self):
        ports = set()
        for _ in range(2):
            s = fake_server()
            s.start()
            ports.add(s.port)
            s.stop()
        self.assertEqual(len(ports), 2)

    def test_api_key_is_required(self):
        server = fake_server()
        self.addCleanup(server.stop)
        server.start()
        self.assertTrue(server.wait_ready(10))
        server.api_key = "wrong"
        with self.assertRaises(RuntimeError):
            server.complete("x", timeout=5)

    def test_helper_dies_when_the_app_is_killed(self):
        """Job object: even a force-killed app (no atexit) takes the helper down with it."""
        script = textwrap.dedent(f"""
            import sys, time
            sys.path.insert(0, {os.path.dirname(os.path.dirname(FAKE_SERVER))!r})
            from src.gemma_translator import LlamaServer
            s = LlamaServer([sys.executable, {FAKE_SERVER!r}], threads=1)
            s.start()
            print(s.proc.pid, flush=True)
            time.sleep(60)
        """)
        app = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
        child_pid = int(app.stdout.readline())
        self.assertTrue(pid_alive(child_pid))
        app.kill()  # TerminateProcess: no cleanup code runs in the app
        app.wait(5)
        deadline = time.time() + 5
        while time.time() < deadline and pid_alive(child_pid):
            time.sleep(0.1)
        self.assertFalse(pid_alive(child_pid))


class TestRoutingAndFallback(unittest.TestCase):
    def make_service(self, gemma):
        self.opus = FakeOpus()
        return TranslationService(
            factories={"translategemma": (lambda m: gemma, ("en->he",)), "opus-mt": (lambda m: self.opus, None)},
            idle_unload_seconds=600,
            start_idle_watcher=False,
        )

    def gemma(self, start_timeout=10, sentence_timeout=5):
        t = GemmaTranslator(fake_server(), "fake-gemma", start_timeout=start_timeout, sentence_timeout=sentence_timeout)
        self.addCleanup(t.close)
        return t

    def test_en_to_he_uses_gemma_sentence_by_sentence_and_he_to_en_uses_opus(self):
        svc = self.make_service(self.gemma())
        pieces = list(svc.translate_stream("One. Two. Three.", "en", "he"))
        self.assertEqual(pieces, ["[he] עברית One.", "[he] עברית Two.", "[he] עברית Three."])  # one sentence per piece
        self.assertEqual(self.opus.calls, [])
        self.assertEqual(svc.translate_sentences(["שלום."], "he", "en"), ["[opus he->en] שלום."])
        self.assertEqual(svc.fallback_count, 0)

    def test_gemma_rejects_other_directions(self):
        with self.assertRaises(ValueError):
            self.gemma().translate_batch(["x"], "he", "en")

    def test_failure_falls_back_to_opus_and_is_logged(self):
        svc = self.make_service(self.gemma())
        with mock.patch.dict(os.environ, {"FAKE_LLAMA_FAIL": "1"}), self.assertLogs(level="WARNING") as logs:
            pieces = list(svc.translate_stream("One. Two.", "en", "he"))
        self.assertEqual(pieces, ["[opus en->he] One.", "[opus en->he] Two."])
        self.assertEqual(svc.fallback_count, 1)  # not retried for the second sentence of the same read
        self.assertIn("trying the next engine", "\n".join(logs.output))

    def test_slow_start_times_out_and_falls_back(self):
        svc = self.make_service(self.gemma(start_timeout=0.5))
        with mock.patch.dict(os.environ, {"FAKE_LLAMA_START_DELAY": "30"}):
            t0 = time.perf_counter()
            out = svc.translate_sentences(["Hello."], "en", "he")
        self.assertEqual(out, ["[opus en->he] Hello."])
        self.assertLess(time.perf_counter() - t0, 5)

    def test_slow_sentence_times_out_and_falls_back(self):
        svc = self.make_service(self.gemma(sentence_timeout=0.5))
        with mock.patch.dict(os.environ, {"FAKE_LLAMA_DELAY": "5"}):
            out = svc.translate_sentences(["Hello."], "en", "he")
        self.assertEqual(out, ["[opus en->he] Hello."])

    def test_cancelled_read_aborts_the_running_request_without_fallback(self):
        from src.translation import TranslationCancelled

        svc = self.make_service(self.gemma(sentence_timeout=30))
        svc.translate_sentences(["Warm."], "en", "he")  # helper started
        flag = {"cancel": False}
        threading.Timer(0.3, lambda: flag.update(cancel=True)).start()
        t0 = time.perf_counter()
        with self.assertRaises(TranslationCancelled):
            list(svc.translate_stream("[slow] sentence.", "en", "he", cancelled=lambda: flag["cancel"]))
        self.assertLess(time.perf_counter() - t0, 3.0)
        self.assertEqual(svc.fallback_count, 0)
        self.assertEqual(self.opus.calls, [])

    def test_results_are_cached_under_the_gemma_model_id(self):
        svc = self.make_service(self.gemma())
        svc.translate_sentences(["Hello."], "en", "he")
        self.assertIn(svc.cache_key("fake-gemma", "en", "he", "Hello."), svc._cache)

    def test_idle_unload_stops_the_helper(self):
        clock = [0.0]
        gemma = self.gemma()
        svc = TranslationService(
            factories={"translategemma": (lambda m: gemma, ("en->he",))},
            idle_unload_seconds=600, clock=lambda: clock[0], start_idle_watcher=False,
        )
        svc.translate_sentences(["Hello."], "en", "he")
        self.assertTrue(gemma.server.is_running())
        clock[0] += 601
        self.assertTrue(svc.maybe_unload_idle())
        self.assertFalse(gemma.server.is_running())


class TestFactory(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tts_models_")

    def test_not_installed_returns_none(self):
        self.assertIsNone(gemma_factory(ModelManager(root=self.root), settings={"translation_gemma_enabled": True}))

    def test_installed_builds_translator_without_starting_the_helper(self):
        make_installed_models(self.root, ["translategemma-4b-q4km", "llama-cpp-b13171-cpu"])
        t = gemma_factory(ModelManager(root=self.root), settings={"translation_gemma_enabled": True})
        self.assertIsInstance(t, GemmaTranslator)
        self.assertFalse(t.server.is_running())  # lazy: started on first en->he request
        self.assertTrue(t.server.command[0].endswith("llama-server.exe"))
        self.assertTrue(t.model_id.startswith("translategemma-4b-q4km|"))

    def test_settings_can_disable_it(self):
        make_installed_models(self.root, ["translategemma-4b-q4km", "llama-cpp-b13171-cpu"])
        self.assertIsNone(gemma_factory(ModelManager(root=self.root), settings={"translation_gemma_enabled": False}))

    def test_settings_file(self):
        from src.settings import DEFAULTS, load_settings

        path = os.path.join(self.root, "settings.json")
        self.assertEqual(load_settings(path), DEFAULTS)  # missing file: defaults
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"translation_gemma_enabled": False, "future_component_option": 3}, f)
        s = load_settings(path)
        self.assertFalse(s["translation_gemma_enabled"])
        self.assertEqual(s["future_component_option"], 3)
        self.assertEqual(s["translation_idle_unload_minutes"], 10)
        with open(path, "w", encoding="utf-8") as f:
            f.write("{broken")
        self.assertEqual(load_settings(path), DEFAULTS)


if __name__ == "__main__":
    unittest.main()
