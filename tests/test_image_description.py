"""Image description: engine selection (local / off, legacy "online" migration), the in-memory
cache, the OCR fallback, cancellation and ordering, settings, and the reading flows including the
waiting experience (Ctrl+Alt+R with images, or with nothing selected): "Describing image...", the distinct
waiting sound, "Still working on the image." and the 45 s cap."""

import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from src import read_aloud_service as ras
from src.clipboard_images import ImagePart, TextPart
from src.description_engines import DescriptionEngine, EngineDescription, EngineError
from src.image_description import (
    STATUS_NOT_SET_UP,
    STATUS_OFF,
    STATUS_READY,
    DescriptionFuture,
    DescriptionResult,
    ImageDescriber,
)
from src.image_ocr import label_readout, labels_from_lines
from src.image_utils import make_image
from src.processing_cue import STYLE_SOFT, STYLE_WAITING
from src.settings import image_description_settings, load_settings, save_settings, set_image_description_engine
from tests.image_fixtures import png_bytes


class FakeOcr:
    def __init__(self, lines=("Start", "Process", "End"), available=True):
        self._lines = list(lines)
        self._available = available
        self.calls = 0

    def available(self):
        return self._available

    def lines(self, data):
        self.calls += 1
        return list(self._lines)


class FakeEngine(DescriptionEngine):
    name = "local"

    def __init__(self, available=True, result=None, error=None, delay=0.0, gate=None):
        self.available, self.result, self.error, self.delay, self.gate = available, result, error, delay, gate
        self.calls = []
        self.cancel_seen = threading.Event()

    def is_available(self):
        return self.available

    def unavailable_reason(self):
        return "Diagram reading is not installed."

    def describe(self, image, ocr_labels, cancelled=lambda: False):
        self.calls.append(image.sha256)
        deadline = time.monotonic() + self.delay
        while time.monotonic() < deadline or (self.gate is not None and not self.gate.is_set()):
            if cancelled():
                self.cancel_seen.set()
                raise EngineError("cancelled")
            time.sleep(0.01)
        if self.error:
            raise self.error
        return self.result or EngineDescription("diagram", "Two blocks.", "Connections: A leads to B.")


def img(seed=0, w=400, h=200):
    return make_image(png_bytes(w, h, seed), "data-uri")


def describer(engine_name="local", engine=None, ocr=None):
    settings = {"engine": engine_name}
    engines = {"local": engine if engine is not None else FakeEngine(available=False)}
    return ImageDescriber(settings_loader=lambda: settings, ocr=ocr or FakeOcr(["A", "B"]), engines=engines)


# ------------------------------------------------------------------------------ describer
class TestImageDescriber(unittest.TestCase):
    def test_status_and_reasons(self):
        self.assertEqual(describer("off").status(), STATUS_OFF)
        self.assertEqual(describer("off").unavailable_reason(), "")
        not_installed = describer("local")
        self.assertEqual(not_installed.status(), STATUS_NOT_SET_UP)
        self.assertEqual(not_installed.unavailable_reason(), "Diagram reading is not installed.")
        self.assertEqual(describer("local", FakeEngine()).status(), STATUS_READY)

    def test_legacy_online_setting_migrates(self):
        self.assertEqual(describer("online", FakeEngine()).engine_name(), "local")  # model installed
        self.assertEqual(describer("online").engine_name(), "off")  # not installed: off (no notice)
        self.assertEqual(describer("online").status(), STATUS_OFF)

    def test_off_reads_labels(self):
        eng = FakeEngine()
        d = describer("off", eng)
        self.assertEqual(d.describe(img()).text, "Image with labels: A, B.")
        self.assertEqual(eng.calls, [])

    def test_local_description_and_cache(self):
        eng = FakeEngine(result=EngineDescription("diagram", "A pipeline.", "Connections: Mic leads to ADC."))
        d = describer("local", eng)
        a = d.describe(img(1))
        b = d.describe(make_image(png_bytes(400, 200, 1), "html-file"))  # same bytes, other source
        d.describe(img(2))
        self.assertEqual(a.text, "Diagram. A pipeline. Connections: Mic leads to ADC.")
        self.assertEqual(a.engine, "local")
        self.assertEqual(b.text, a.text)
        self.assertEqual(len(eng.calls), 2)  # cache hit for the identical image

    def test_engine_failure_falls_back_to_labels(self):
        d = describer("local", FakeEngine(error=EngineError("RuntimeError", "did not start")))
        res = d.describe(img())
        self.assertEqual(res.text, "Image with labels: A, B.")
        self.assertTrue(res.engine_failed)

    def test_missing_ocr_component(self):
        res = describer("off", ocr=FakeOcr(["x"], available=False)).describe(img())
        self.assertEqual(res.text, "Image.")
        self.assertTrue(res.labels_unavailable)
        self.assertEqual(describer("off", ocr=FakeOcr([])).describe(img()).text, "Image.")

    def test_descriptions_run_in_order_one_at_a_time(self):
        order = []
        running = []

        class Recording(FakeEngine):
            def describe(self, image, labels, cancelled=lambda: False):
                running.append(1)
                self.max_parallel = max(getattr(self, "max_parallel", 0), len(running))
                order.append(image.sha256)
                time.sleep(0.05)
                running.pop()
                return super().describe(image, labels, cancelled)

        eng = Recording()
        d = describer("local", eng)
        images = [img(i) for i in range(4)]
        futures = [d.submit(i) for i in images]
        for f in futures:
            f.result(5)
        self.assertEqual(order, [i.sha256 for i in images])
        self.assertEqual(eng.max_parallel, 1)
        d.close()

    def test_cancel_stops_a_running_description(self):
        gate = threading.Event()
        eng = FakeEngine(gate=gate)
        d = describer("local", eng)
        fut = d.submit(img())
        self.assertIsInstance(fut, DescriptionFuture)
        time.sleep(0.1)  # running now
        fut.cancel()
        self.assertTrue(eng.cancel_seen.wait(2))
        gate.set()
        queued = d.submit(img(5))
        self.assertTrue(queued.result(5).text.startswith("Diagram."))  # the model is free again
        d.close()


class TestOcrReadout(unittest.TestCase):
    def test_label_readout(self):
        self.assertEqual(label_readout([]), "Image.")
        self.assertEqual(label_readout(["  ", "---"]), "Image.")
        self.assertEqual(label_readout(["Start", "start", "End."]), "Image with labels: Start, End.")
        self.assertEqual(label_readout(["Login", "Valid?"]), "Image with labels: Login, Valid?")
        self.assertEqual(len(labels_from_lines([f"L{i}" for i in range(40)])), 12)


class TestSettings(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="tts_settings_")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "settings.json")

    def test_default_local_and_legacy_values(self):
        self.assertEqual(image_description_settings({}), {"engine": "local"})
        old = {"image_description": {"enabled": True, "provider": "anthropic", "model": "claude-haiku-5-5",
                                     "consent_version": 1, "consented_at": "x"}}
        self.assertEqual(image_description_settings(old), {"engine": "online"})  # migrated by the describer
        self.assertEqual(image_description_settings({"image_description": {"enabled": False}}), {"engine": "off"})
        self.assertEqual(image_description_settings({"image_description": {"engine": "cloud"}}), {"engine": "local"})

    def test_set_engine_keeps_other_keys_and_drops_online_leftovers(self):
        save_settings({"translation_idle_unload_minutes": 3,
                       "image_description": {"engine": "online", "consent_version": 1}}, self.path)
        set_image_description_engine("off", self.path)
        loaded = load_settings(self.path)
        self.assertEqual(loaded["translation_idle_unload_minutes"], 3)
        self.assertEqual(loaded["image_description"], {"engine": "off"})
        with self.assertRaises(ValueError):
            set_image_description_engine("online", self.path)


# ------------------------------------------------------------------------------ reading flows
class FakeStream:
    """Stand-in for StreamHandle: is_drained becomes True `drain_after` seconds after each append
    (as if that text had been spoken)."""

    def __init__(self, drain_after=0.0):
        self.pieces = []
        self.times = []
        self.cancelled = False
        self.finished = False
        self.drain_after = drain_after
        self._last = time.monotonic()

    @property
    def text(self):
        return " ".join(self.pieces)

    @property
    def is_drained(self):
        return time.monotonic() - self._last >= self.drain_after

    def append(self, text):
        if self.cancelled:
            return False
        self.pieces.append(text)
        self.times.append(time.monotonic())
        self._last = time.monotonic()
        return True

    def finish(self):
        self.finished = True


class FakeDescriber:
    def __init__(self, results, status=STATUS_READY, delay=0.0, reason="Diagram reading is not installed."):
        self.results = results  # sha -> DescriptionResult
        self._status = status
        self.delay = delay
        self.reason = reason
        self.submitted = []
        self.modes = []  # (language, translate_text) of every request
        self.futures = []

    def status(self):
        return self._status

    def unavailable_reason(self):
        return "" if self._status in (STATUS_OFF, STATUS_READY) else self.reason

    def submit(self, image, allow_engine=True, language="en", translate_text=False):
        self.submitted.append((image, allow_engine))
        self.modes.append((language, translate_text))
        fut = DescriptionFuture()
        self.futures.append(fut)

        def run():
            deadline = time.monotonic() + self.delay
            while time.monotonic() < deadline:
                if fut.cancel_event.is_set():
                    return
                time.sleep(0.005)
            if fut.set_running_or_notify_cancel():
                fut.set_result(self.results.get(image.sha256) or DescriptionResult("Image with labels: X."))

        threading.Thread(target=run, daemon=True).start()
        return fut

    def close(self):
        pass


class TestReadingFlows(unittest.TestCase):
    def service(self, describer, parts=None, clipboard_image=None, stream=None, text="Before After", kb="en",
                fresh_clipboard=False, hebrew_voice=True):
        engine = mock.MagicMock()
        engine.has_hebrew_voice.return_value = hebrew_voice
        engine.is_speaking.return_value = False
        engine.is_hebrew.return_value = False
        self.stream = stream or FakeStream()
        engine.start_stream.return_value = self.stream
        self.styles = []
        engine.cue.set_style.side_effect = self.styles.append
        capturer = mock.MagicMock()
        capturer.get_selected_text.return_value = text
        capturer.has_speakable_content.side_effect = lambda t: bool(t and t.strip())
        capturer.last_image_parts = parts
        capturer.last_capture_issue = None
        capturer.get_clipboard_image.return_value = clipboard_image
        watcher = mock.MagicMock()
        watcher.has_fresh_image.return_value = fresh_clipboard
        watcher.fresh_image_age.return_value = 3.0
        svc = ras.ReadAloudService(engine=engine, capturer=capturer, hotkey_mgr=mock.MagicMock(),
                                   feedback_beeps=False, image_describer=describer, keyboard_language_fn=lambda: kb,
                                   clipboard_watcher=watcher)
        return svc, engine, capturer

    def test_ready_descriptions_are_read_in_place_without_announcement(self):
        a, b = img(1), img(2)
        d = FakeDescriber({a.sha256: DescriptionResult("Diagram. Two boxes.", engine="local"),
                           b.sha256: DescriptionResult("Image. A cat.", engine="local")})
        parts = [TextPart("Before"), ImagePart(a), TextPart("Middle"), ImagePart(None, "Logo", "remote"),
                 ImagePart(b), TextPart("After")]
        svc, engine, _ = self.service(d, parts)
        svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces,
                         ["Before", "Diagram. Two boxes.", "Middle", "Image: Logo.", "Image. A cat.", "After"])
        self.assertNotIn(ras.NOTICE_DESCRIBING, self.stream.pieces)
        self.assertEqual(self.styles, [])  # no waiting sound needed
        self.assertTrue(self.stream.finished)
        engine.speak.assert_not_called()
        self.assertEqual(svc.get_current_doc().raw_text, self.stream.text)

    def test_requests_start_before_reading(self):
        a, b = img(1), img(2)
        d = FakeDescriber({})
        svc, engine, _ = self.service(d, [TextPart("x"), ImagePart(a), ImagePart(b)])
        order = []
        engine.start_stream.side_effect = lambda: order.append(len(d.submitted)) or self.stream
        svc.on_hotkey_pressed()
        self.assertEqual(order, [2])

    def test_waits_silently_while_earlier_text_is_read(self):
        a = img(1)
        d = FakeDescriber({a.sha256: DescriptionResult("Diagram. Ready in time.", engine="local")}, delay=0.3)
        svc, _, _ = self.service(d, [TextPart("A long paragraph."), ImagePart(a)], stream=FakeStream(drain_after=0.6))
        svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces, ["A long paragraph.", "Diagram. Ready in time."])
        self.assertEqual(self.styles, [])

    def test_slow_description_announces_plays_waiting_sound_and_reports_progress(self):
        a = img(1)
        d = FakeDescriber({a.sha256: DescriptionResult("Diagram. Finally.", engine="local")}, delay=1.0)
        svc, _, _ = self.service(d, [TextPart("x"), ImagePart(a), TextPart("y")])
        with mock.patch.object(ras, "STILL_WORKING_EVERY_SECONDS", 0.3), mock.patch.object(ras, "ANNOUNCE_GRACE_SECONDS", 0.05):
            svc.on_hotkey_pressed()
        pieces = self.stream.pieces
        self.assertEqual(pieces[:2], ["x", ras.NOTICE_DESCRIBING])
        self.assertGreaterEqual(pieces.count(ras.NOTICE_STILL_WORKING), 2)
        self.assertEqual(pieces[-2:], ["Diagram. Finally.", "y"])
        self.assertEqual(self.styles, [STYLE_WAITING, STYLE_SOFT])  # waiting sound on, then back
        idx = [i for i, p in enumerate(pieces) if p == ras.NOTICE_STILL_WORKING]
        gaps = [self.stream.times[j] - self.stream.times[i] for i, j in zip([1] + idx, idx)]
        self.assertTrue(all(0.25 <= g <= 0.5 for g in gaps), gaps)

    def test_cap_skips_and_cancels_the_running_description(self):
        a = img(1)
        d = FakeDescriber({}, delay=10.0)
        svc, _, _ = self.service(d, [TextPart("x"), ImagePart(a), TextPart("y")])
        with mock.patch.object(ras, "IMAGE_WAIT_SECONDS", 0.4), mock.patch.object(ras, "ANNOUNCE_GRACE_SECONDS", 0.05):
            t0 = time.monotonic()
            svc.on_hotkey_pressed()
            elapsed = time.monotonic() - t0
        self.assertEqual(self.stream.pieces, ["x", ras.NOTICE_DESCRIBING, ras.NOTICE_IMAGE_SKIPPED, "y"])
        self.assertLess(elapsed, 2.0)  # never stalls the read
        self.assertTrue(d.futures[0].cancel_event.is_set())
        self.assertEqual(self.styles, [STYLE_WAITING, STYLE_SOFT])

    def test_stopping_the_read_stops_waiting_and_the_sound(self):
        a = img(1)
        d = FakeDescriber({}, delay=10.0)
        svc, _, _ = self.service(d, [TextPart("x"), ImagePart(a), TextPart("y")])

        def stop_soon():
            time.sleep(0.4)
            self.stream.cancelled = True

        threading.Thread(target=stop_soon, daemon=True).start()
        with mock.patch.object(ras, "ANNOUNCE_GRACE_SECONDS", 0.05):
            t0 = time.monotonic()
            svc.on_hotkey_pressed()
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual(self.stream.pieces, ["x", ras.NOTICE_DESCRIBING])
        self.assertEqual(self.styles[-1], STYLE_SOFT)
        self.assertTrue(d.futures[0].cancel_event.is_set())

    def test_not_installed_says_so_once_then_reads_labels(self):
        a, b = img(1), img(2)
        d = FakeDescriber({a.sha256: DescriptionResult("Image with labels: A."),
                           b.sha256: DescriptionResult("Image with labels: B.")}, status=STATUS_NOT_SET_UP)
        svc, _, _ = self.service(d, [TextPart("x"), ImagePart(a), ImagePart(b)])
        svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces, ["x", "Diagram reading is not installed. Image with labels: A.",
                                              "Image with labels: B."])

    def test_off_reads_labels_without_notice(self):
        a = img(1)
        d = FakeDescriber({a.sha256: DescriptionResult("Image with labels: A.")}, status=STATUS_OFF)
        svc, _, _ = self.service(d, [TextPart("x"), ImagePart(a)])
        svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces, ["x", "Image with labels: A."])

    def test_engine_failure_notice_once_per_read(self):
        a, b = img(1), img(2)
        fail = dict(engine_failed=True, reason="RuntimeError")
        d = FakeDescriber({a.sha256: DescriptionResult("Image with labels: A.", **fail),
                           b.sha256: DescriptionResult("Image with labels: B.", **fail)})
        svc, _, _ = self.service(d, [TextPart("x"), ImagePart(a), ImagePart(b)])
        svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces, ["x", "Image description failed. Image with labels: A.",
                                              "Image with labels: B."])

    def test_no_selection_slow_model_gets_the_waiting_experience(self):
        """Ctrl+Alt+R with nothing selected and a fresh Win+Shift+S picture on the clipboard."""
        image = img(3)
        d = FakeDescriber({image.sha256: DescriptionResult("Diagram. A loop.", engine="local")}, delay=0.5)
        svc, _, capturer = self.service(d, clipboard_image=image, text="", fresh_clipboard=True)
        with mock.patch.object(ras, "ANNOUNCE_GRACE_SECONDS", 0.05):
            svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces, [ras.NOTICE_DESCRIBING, "Diagram. A loop."])
        self.assertEqual(self.styles, [STYLE_WAITING, STYLE_SOFT])
        capturer.set_clipboard_text.assert_not_called()

    def test_no_selection_off_and_not_installed(self):
        image = img(4)
        for status, notice in ((STATUS_OFF, ras.NOTICE_IMAGES_OFF), (STATUS_NOT_SET_UP, "Diagram reading is not installed.")):
            with self.subTest(status=status):
                d = FakeDescriber({image.sha256: DescriptionResult("Image with labels: Sensor, Plant.")}, status=status)
                svc, _, _ = self.service(d, clipboard_image=image, text="", fresh_clipboard=True)
                svc.on_hotkey_pressed()
                self.assertEqual(self.stream.pieces, [notice, "Image with labels: Sensor, Plant."])
                self.assertFalse(d.submitted[0][1])  # labels only

    def test_no_selection_and_no_fresh_image_does_not_describe(self):
        d = FakeDescriber({})
        svc, engine, _ = self.service(d, clipboard_image=img(5), text="", fresh_clipboard=False)
        svc.on_hotkey_pressed()
        self.assertEqual(d.submitted, [])
        engine.start_stream.assert_not_called()

    def test_ctrl_alt_i_is_removed(self):
        self.assertFalse(hasattr(ras, "HOTKEY_ID_DESCRIBE_IMAGE"))
        self.assertFalse(hasattr(ras, "NOTICE_NO_CLIPBOARD_IMAGE"))
        hotkeys = mock.MagicMock()
        svc = ras.ReadAloudService(engine=mock.MagicMock(), capturer=mock.MagicMock(), hotkey_mgr=hotkeys,
                                   feedback_beeps=False, image_describer=FakeDescriber({}))
        svc.start()
        self.addCleanup(svc.stop)
        self.assertNotIn(ord("I"), [c.kwargs.get("vk_code") for c in hotkeys.add_hotkey.call_args_list])
        self.assertFalse(hasattr(svc, "on_describe_clipboard_image_pressed"))

    def test_selection_without_images_keeps_the_plain_path(self):
        svc, engine, _ = self.service(FakeDescriber({}), parts=None)
        svc.on_hotkey_pressed()
        engine.speak.assert_called_once_with("Before After", async_mode=True)
        engine.start_stream.assert_not_called()


if __name__ == "__main__":
    unittest.main()
