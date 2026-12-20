"""Local diagram reading (Qwen3.5-4B via llama-server): speech formatting, the engine against a
FAKE llama-server child (real loopback HTTP, no model), NVIDIA verification and CPU fallback
(mocked), the self-test and CPU pinning, idle shutdown, the waiting sound, the stream "drained"
signal, and the optional-component metadata (pins, prompt text, eligibility, registered paths)."""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import wave
from unittest import mock

from src import diagram_model as dm
from src import diagram_selftest as st
from src.description_engines import LocalModelEngine
from src.gpu import NvidiaGpu, NvidiaInfo, cuda_eligibility, query_nvidia
from src.image_utils import make_image
from src.llama_server import LOOPBACK_PORTS, LlamaServer
from src.model_manager import ModelManager, load_manifest
from tests.image_fixtures import png_bytes

FAKE_LLAMA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_llama_server.py")
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

QWEN_ANSWER = (
    "Summary: A flowchart that reads user input, validates it and saves it, with retries.\n"
    "Connections:\nStart -> Read user input\nRead user input -> Input valid?\n"
    "Input valid? -> Show error (No)\nShow error -> Read user input\nInput valid? -> Save to database (Yes)\n"
    "Save to database -> Save OK?\nSave OK? -> Retry (No)\nRetry -> Save to database\nSave OK? -> End (Yes)\n"
)
BROKEN_ANSWER = (  # what a numerically broken GPU back end produces: repeated / invented edges
    "Summary: A flowchart.\nConnections:\nStart -> Start\nStart -> Save to database\nEnd -> Show error (Yes)\n"
)


def fake_server_factory(env_by_device=None):
    """Builds LlamaServer instances that run tests/fake_llama_server.py instead of llama-server.exe."""
    made = []

    def factory(command, **kw):
        device = "cuda" if "CUDA0" in kw.get("extra_args", []) else "cpu"
        env = dict(os.environ)
        env.update((env_by_device or {}).get(device, {}))
        server = LlamaServer([sys.executable, FAKE_LLAMA] + list(command[1:]), env=env, **kw)
        made.append((device, server, command))
        return server

    factory.made = made
    return factory


class TempRoot(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tts_diagram_")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.paths = dm.DiagramPaths(os.path.join(self.root, "m.gguf"), os.path.join(self.root, "mmproj.gguf"),
                                     os.path.join(self.root, "cpu", "llama-server.exe"),
                                     os.path.join(self.root, "cuda", "llama-server.exe"))
        os.makedirs(os.path.dirname(self.paths.cuda_exe))
        open(self.paths.cuda_exe, "wb").close()

    def model(self, factory, devices="CUDA0: NVIDIA GeForce", vram=(100, 4200), driver="566.07",
              selftest=st.runtime_gpu_check, **kw):
        readings = list(vram)
        kw.setdefault("idle_seconds", 0)
        m = dm.DiagramModel(self.paths, self.root, server_factory=factory, list_devices=lambda exe: devices,
                            vram_used=lambda: readings.pop(0) if readings else None,
                            driver_version=lambda: driver, selftest=selftest, **kw)
        self.addCleanup(m.stop)
        return m


# ------------------------------------------------------------------ speech formatting
class TestSpeechFormatting(unittest.TestCase):
    def test_summary_first_then_connections(self):
        parsed = dm.parse_model_output(QWEN_ANSWER)
        self.assertEqual(parsed.kind, "diagram")
        self.assertEqual(len(parsed.connections), 9)
        self.assertIn(("Input valid?", "Show error", "No"), parsed.connections)
        summary, details = dm.spoken_description(parsed)
        self.assertEqual(summary, "A flowchart that reads user input, validates it and saves it, with retries.")
        self.assertTrue(details.startswith("Connections: Start leads to Read user input. Read user input leads to Input valid?"))
        self.assertIn("Input valid? leads to Show error, labeled No.", details)
        self.assertNotIn("->", details)

    def test_photo_think_tags_markdown_and_chains(self):
        photo = dm.parse_model_output("<think>\n</think>\n**Summary:** A close-up photo of a cat.\nIt looks at the camera.")
        self.assertEqual(photo.kind, "image")
        self.assertEqual(dm.spoken_description(photo), ("A close-up photo of a cat.", "It looks at the camera."))
        chain = dm.parse_model_output("Summary: A pipeline.\nConnections:\n- Mic -> Amp -> ADC (digital)\n- Mic -> Amp")
        self.assertEqual(chain.connections, [("Mic", "Amp", ""), ("Amp", "ADC", "digital")])  # duplicates dropped
        bare = dm.parse_model_output("A plain answer without the requested format.")
        self.assertEqual(bare.summary, "A plain answer without the requested format.")
        placeholder = dm.parse_model_output(
            "Summary: A radial chart.\nConnections:\nClients -> Center (no label)\nA -> B (arrow label)"
        )
        self.assertEqual(placeholder.connections, [("Clients", "Center", ""), ("A", "B", "")])

    def test_request_content_carries_the_image_and_prompt(self):
        content = dm.image_request_content("image/png", b"\x89PNG")
        self.assertTrue(content[0]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertIn("'Source -> Target (arrow label)'", content[1]["text"])


# ------------------------------------------------------------------ engine + fake server
class TestEngineWithFakeServer(TempRoot):
    def test_describe_over_loopback_and_idle_stop(self):
        factory = fake_server_factory()
        model = self.model(factory, devices="", idle_seconds=0.3)  # no CUDA device: CPU build
        engine = LocalModelEngine(model_factory=lambda paths: model, ocr_factory=lambda: None)
        engine._paths = lambda: self.paths
        image = make_image(png_bytes(1600, 900), "data-uri")
        desc = engine.describe(image, [])
        self.assertEqual(desc.kind, "diagram")
        self.assertTrue(desc.spoken().startswith("Diagram. A flowchart that reads user input"))
        self.assertIn("Save OK? leads to End, labeled Yes.", desc.spoken())
        self.assertEqual(model.device, "cpu")
        device, server, command = factory.made[0]
        self.assertEqual(device, "cpu")
        self.assertIn("--mmproj", server.extra_args)
        self.assertIn("--reasoning-budget", server.extra_args)
        self.assertEqual(server.extra_args[server.extra_args.index("-ngl") + 1], "0")
        self.assertTrue(server.log_name.startswith(os.path.join(self.root, "diagram")))  # registered data path
        port = server.port
        self.assertIn(port, LOOPBACK_PORTS)
        deadline = time.monotonic() + 3
        while server.is_running() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(server.is_running())  # stopped after the idle time
        self.assertNotIn(port, LOOPBACK_PORTS)

    def test_images_are_downscaled_to_768(self):
        seen = []
        model = mock.MagicMock()
        model.describe_raw.side_effect = lambda media, data, cancelled=None, **kw: seen.append(data) or QWEN_ANSWER
        engine = LocalModelEngine(model_factory=lambda paths: model, ocr_factory=lambda: None)
        engine._paths = lambda: self.paths
        engine.describe(make_image(png_bytes(2000, 1000), "x"), [])
        from src.image_utils import image_size

        self.assertEqual(max(image_size(seen[0])), 768)

    def test_not_installed(self):
        engine = LocalModelEngine(models=ModelManager(root=self.root))
        self.assertFalse(engine.is_available())
        self.assertEqual(engine.unavailable_reason(), "Diagram reading is not installed.")


# ------------------------------------------------------------------ GPU verification
class TestGpuVerification(TempRoot):
    def test_verified_cuda_is_used(self):
        factory = fake_server_factory()
        st.save_record(self.root, {"device": "cuda", "driver": "566.07", "cuda": {"ok": True}})
        model = self.model(factory)
        model.ensure_server()
        self.assertEqual(model.device, "cuda")
        device, server, _ = factory.made[0]
        self.assertIn("CUDA0", server.extra_args)
        self.assertEqual(server.extra_args[server.extra_args.index("-ngl") + 1], "99")
        self.assertNotIn("Vulkan", " ".join(server.extra_args))

    def test_missing_cuda_device_falls_back_to_cpu(self):
        factory = fake_server_factory()
        model = self.model(factory, devices="Available devices:\n  (none)")
        with self.assertLogs(level="WARNING") as logs:
            model.ensure_server()
        self.assertEqual(model.device, "cpu")
        self.assertEqual([d for d, _, _ in factory.made], ["cpu"])
        self.assertIn("CUDA0", "\n".join(logs.output))

    def test_vram_not_rising_relaunches_the_cpu_build(self):
        factory = fake_server_factory()
        model = self.model(factory, vram=(500, 520))
        with self.assertLogs(level="WARNING") as logs:
            model.ensure_server()
        self.assertEqual(model.device, "cpu")
        self.assertEqual([d for d, _, _ in factory.made], ["cuda", "cpu"])
        self.assertFalse(factory.made[0][1].is_running())  # the CUDA helper was stopped
        self.assertIn("GPU memory did not rise", "\n".join(logs.output))

    def test_device_setting_cpu_never_starts_cuda(self):
        factory = fake_server_factory()
        model = self.model(factory, device_pref="cpu")
        model.ensure_server()
        self.assertEqual([d for d, _, _ in factory.made], ["cpu"])


# ------------------------------------------------------------------ self-test
class TestSelfTest(TempRoot):
    def test_scoring(self):
        good = st.score_edges(dm.parse_model_output(QWEN_ANSWER).connections)
        self.assertTrue(good["ok"])
        self.assertEqual((good["edges_found"], good["invented"]), (9, []))
        bad = st.score_edges(dm.parse_model_output(BROKEN_ANSWER).connections)
        self.assertFalse(bad["ok"])
        self.assertTrue(bad["invented"])
        swapped = QWEN_ANSWER.replace("Show error (No)", "Show error (Yes)")
        self.assertFalse(st.score_edges(dm.parse_model_output(swapped).connections)["ok"])
        missing = "\n".join(QWEN_ANSWER.splitlines()[:-3])
        self.assertFalse(st.score_edges(dm.parse_model_output(missing).connections)["ok"])
        self.assertTrue(os.path.isfile(st.ASSET))

    def test_gpu_failing_the_runtime_self_test_pins_the_cpu(self):
        factory = fake_server_factory({"cuda": {"FAKE_DIAGRAM_ANSWER": BROKEN_ANSWER}})
        model = self.model(factory)
        model.ensure_server()
        self.assertEqual(model.device, "cpu")
        self.assertEqual([d for d, _, _ in factory.made], ["cuda", "cpu"])
        rec = st.load_record(self.root)
        self.assertEqual((rec["device"], rec["pinned"], rec["driver"]), ("cpu", True, "566.07"))
        # Pinned for this driver: the next start goes straight to the CPU.
        factory2 = fake_server_factory()
        model2 = self.model(factory2)
        model2.ensure_server()
        self.assertEqual([d for d, _, _ in factory2.made], ["cpu"])

    def test_driver_change_reruns_the_gpu_self_test(self):
        st.save_record(self.root, {"device": "cpu", "pinned": True, "driver": "560.00"})
        factory = fake_server_factory()
        model = self.model(factory, driver="566.07")
        model.ensure_server()
        self.assertEqual(model.device, "cuda")
        rec = st.load_record(self.root)
        self.assertEqual((rec["device"], rec["driver"], rec["cuda"]["ok"]), ("cuda", "566.07", True))

    def test_install_self_test_tries_gpu_then_cpu(self):
        for cuda_env, expected in (({}, ("cuda", False)), ({"FAKE_DIAGRAM_ANSWER": BROKEN_ANSWER}, ("cpu", True))):
            with self.subTest(expected=expected):
                factory = fake_server_factory({"cuda": cuda_env})
                models = mock.MagicMock()
                models.root = os.path.join(self.root, "models")
                with mock.patch("src.diagram_model.find_paths", return_value=self.paths):
                    rec = st.run_selftest(models=models, model_factory=lambda: self.model(factory, selftest=None))
                self.assertEqual((rec["device"], rec["pinned"]), expected)
                self.assertTrue(rec["cpu"]["ok"])
                self.assertEqual(st.load_record(self.root)["device"], expected[0])


# ------------------------------------------------------------------ waiting sound + drained stream
class TestWaitingSound(unittest.TestCase):
    def test_wait_cue_is_distinct_and_period_1_5_s(self):
        from src.processing_cue import CUE_AMPLITUDE, WAIT_AMPLITUDE, WAIT_PERIOD_S, build_cue_wav, build_wait_cue_wav

        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        soft, wait = os.path.join(d, "soft.wav"), os.path.join(d, "wait.wav")
        build_cue_wav(soft)
        build_wait_cue_wav(wait)
        with wave.open(wait) as w:
            self.assertAlmostEqual(w.getnframes() / w.getframerate(), WAIT_PERIOD_S, places=2)
        self.assertGreater(WAIT_AMPLITUDE, 2 * CUE_AMPLITUDE)

    def test_set_style_switches_players_and_restarts_a_playing_cue(self):
        from src.processing_cue import STYLE_SOFT, STYLE_WAITING, ProcessingCue

        soft, waiting = mock.MagicMock(), mock.MagicMock()
        cue = ProcessingCue(player=soft, waiting_player=waiting, grace_seconds=0)
        cue.set_style(STYLE_WAITING)
        cue.start("s")
        waiting.play_loop.assert_called_once()
        soft.play_loop.assert_not_called()
        cue.set_style(STYLE_SOFT)  # while playing: the waiting sound stops at once
        waiting.stop.assert_called_once()
        self.assertFalse(cue.is_playing())
        cue.start("s")  # the engine requests the cue again when nothing is audible
        soft.play_loop.assert_called_once()
        cue.stop()
        soft.stop.assert_called_once()

    def test_stream_reports_drained_after_speaking(self):
        from src.processing_cue import ProcessingCue
        from src.speech_engine import SpeechEngine
        from tests.test_neural_pipeline import FakeMCI, FakePlayer, FakeSynth

        engine = SpeechEngine(processing_cue=ProcessingCue(player=FakePlayer(), grace_seconds=0.01),
                              synthesizer=FakeSynth(delay=0.0), mci_send=FakeMCI(clip_ms=30))
        engine._voice = mock.MagicMock()
        self.addCleanup(engine.cleanup)
        stream = engine.start_stream()
        stream.append("Some text before the diagram.")
        self.assertFalse(stream.is_drained)
        deadline = time.monotonic() + 10
        while not stream.is_drained and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(stream.is_drained)
        stream.append("Describing image...")
        self.assertFalse(stream.is_drained)  # new text to speak
        stream.finish()


# ------------------------------------------------------------------ components / installer metadata
class TestComponents(unittest.TestCase):
    def setUp(self):
        self.manifest = load_manifest()
        self.comps = self.manifest["components"]

    def test_diagram_component_is_optional_default_no_with_clear_prompt(self):
        c = self.comps["diagram-reading"]
        self.assertFalse(c["default"])
        self.assertEqual(c["title"], "[Optional] Diagram reading (offline) - about 3.5 GB download")
        self.assertIn("Nothing is sent over the internet", c["description"])
        self.assertEqual(c["question"], "Install diagram reading?")
        self.assertIn("8-20 seconds per diagram", c["speed_note"])
        self.assertEqual(c["ram_mb"], 4000)
        self.assertEqual(c["image_engine"], "local")
        self.assertEqual(c["data_paths"], ["diagram"])
        self.assertIn("Apache-2.0", c["license_note"])

    def test_cuda_add_on(self):
        c = self.comps["diagram-reading-cuda"]
        self.assertEqual(c["requires"], ["diagram-reading"])
        self.assertEqual(c["condition"], "nvidia-cuda")
        self.assertEqual(c["question"], "Also install NVIDIA acceleration (+1.4 GB)?")
        self.assertTrue(c["default"])  # [Y/n], only asked after diagram-reading and on eligible GPUs
        self.assertIn("CUDA Toolkit EULA", c["license_note"])

    def test_files_are_pinned(self):
        models = self.manifest["models"]
        q = models["qwen3.5-4b-q4km"]
        self.assertEqual((q["repo"], q["revision"]), ("unsloth/Qwen3.5-4B-GGUF", "e87f176479d0855a907a41277aca2f8ee7a09523"))
        for name in ("llama-cpp-b13465-cpu", "llama-cpp-b13465-cuda124"):
            for f in models[name]["files"]:
                self.assertTrue(f["url"].startswith("https://github.com/ggml-org/llama.cpp/releases/download/b13465/"))
        for name in ("qwen3.5-4b-q4km", "llama-cpp-b13465-cpu", "llama-cpp-b13465-cuda124"):
            for f in models[name]["files"]:
                self.assertRegex(f["sha256"], r"^[0-9a-f]{64}$")
                self.assertGreater(f["size"], 0)
        self.assertNotIn("Vulkan".lower(), json.dumps(self.manifest).lower().replace("vulkan or", ""))

    def test_image_labels_needs_tesseract_and_its_models(self):
        """image-labels = Tesseract (tesserocr + the pinned heb/eng models), no Windows OCR."""
        mm = ModelManager(root=tempfile.mkdtemp(), manifest=self.manifest)
        self.addCleanup(shutil.rmtree, mm.root, True)
        self.assertEqual(self.manifest["components"]["image-labels"]["models"], ["tessdata-best-heb-eng"])
        with mock.patch("src.model_manager._importable", return_value=True):
            self.assertFalse(mm.is_component_installed("image-labels"))  # models missing
        with mock.patch("src.model_manager._importable", return_value=True), \
                mock.patch.object(mm, "model_dir", return_value=mm.root):
            self.assertTrue(mm.is_component_installed("image-labels"))
        with mock.patch("src.model_manager._importable", return_value=False), \
                mock.patch.object(mm, "model_dir", return_value=mm.root):
            self.assertFalse(mm.is_component_installed("image-labels"))  # tesserocr missing

    def test_installer_list_reports_eligibility_and_prompt_fields(self):
        sys.path.insert(0, os.path.join(BASE_DIR, "tools"))
        self.addCleanup(sys.path.remove, os.path.join(BASE_DIR, "tools"))
        import install_models
        import io
        from contextlib import redirect_stdout

        args = type("A", (), {"root": tempfile.mkdtemp(), "json": True})()
        self.addCleanup(shutil.rmtree, args.root, True)
        for info, eligible in ((None, False),
                               (NvidiaInfo([NvidiaGpu("RTX 4060", 8188, "566.07")], "12.7"), True)):
            out = io.StringIO()
            with redirect_stdout(out):
                install_models.cmd_list(args, self.manifest, nvidia_query=lambda info=info: info)
            rows = {r["name"]: r for r in json.loads(out.getvalue())}
            self.assertEqual(rows["diagram-reading-cuda"]["eligible"], eligible)
            self.assertTrue(rows["diagram-reading"]["eligible"])
            self.assertEqual(rows["diagram-reading"]["question"], "Install diagram reading?")
            self.assertEqual(rows["diagram-reading"]["data_paths"], ["diagram"])

    def test_install_script_hooks(self):
        with open(os.path.join(BASE_DIR, "install.ps1"), encoding="utf-8") as f:
            script = f.read()
        self.assertIn("$comp.question", script)
        self.assertIn("Not offered: $($comp.eligibility_note)", script)
        self.assertIn("Memory while in use", script)
        self.assertIn("Speed: $($comp.speed_note)", script)

    def test_everything_the_component_creates_is_under_the_data_root(self):
        """The uninstaller removes %LOCALAPPDATA%\\TextToSpeech; nothing may live elsewhere."""
        from src.model_manager import default_data_root, default_models_root

        self.assertEqual(os.path.dirname(os.path.abspath(default_models_root())), default_data_root())
        self.assertEqual(st.record_path(default_data_root()),
                         os.path.join(default_data_root(), "diagram", "selftest.json"))


class TestNvidiaDetection(unittest.TestCase):
    def test_eligibility(self):
        ok = NvidiaInfo([NvidiaGpu("RTX 3070 Ti", 8192, "566.07")], "12.7")
        self.assertTrue(cuda_eligibility(ok)[0])
        self.assertFalse(cuda_eligibility(None)[0])
        self.assertIn("6 GB", cuda_eligibility(NvidiaInfo([NvidiaGpu("GTX 1650", 4096, "566.07")], "12.7"))[1])
        self.assertIn("update the driver", cuda_eligibility(NvidiaInfo([NvidiaGpu("RTX 3060", 12288, "531.0")], "12.2"))[1])

    def test_query_parsing(self):
        def run(args):
            if "--query-gpu=name,memory.total,driver_version" in args:
                return "NVIDIA GeForce RTX 3070 Ti Laptop GPU, 8192, 566.07\n"
            return "| NVIDIA-SMI 566.07    Driver Version: 566.07    CUDA Version: 12.7 |"

        info = query_nvidia(run)
        self.assertEqual((info.gpus[0].vram_total_mb, info.cuda_version, info.driver_version), (8192, "12.7", "566.07"))
        self.assertIsNone(query_nvidia(lambda args: None))


if __name__ == "__main__":
    unittest.main()
