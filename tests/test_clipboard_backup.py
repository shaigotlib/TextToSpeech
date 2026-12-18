"""Clipboard preservation with a mocked clipboard: Ctrl+Alt+R / Ctrl+Alt+T must not wipe an image
(Win+Shift+S, "Copy image"), HTML, RTF or file list that the user had on the clipboard."""

import time
import unittest
from unittest import mock

import win32con

from src.text_capturer import (
    CF_BITMAP,
    CF_ENHMETAFILE,
    CF_METAFILEPICT,
    CLIPBOARD_SENTINEL,
    TextCapturer,
    is_copyable_format,
)

CF_UNICODETEXT = win32con.CF_UNICODETEXT  # 13
CF_TEXT = 1
CF_LOCALE = 16
CF_DIB = 8
CF_DIBV5 = 17
CF_HDROP = 15
CF_PNG = 0xC0F1  # registered formats get ids >= 0xC000
CF_HTML = 0xC0F2
CF_RTF = 0xC0F3
CF_PRIVATE = 0x0200

NAMES = {CF_PNG: "PNG", CF_HTML: "HTML Format", CF_RTF: "Rich Text Format", CF_BITMAP: "CF_BITMAP"}


def utf16z(text):
    return (text + "\x00").encode("utf-16-le")


class FakeClipboard:
    """In-memory clipboard. `data[fmt]` is bytes, or None for a delayed-rendering format whose
    owner fails to render it."""

    def __init__(self, data=None, open_failures=0):
        self.data = dict(data or {})
        self.is_open = False
        self.open_failures = open_failures
        self.read_formats = []
        self.on_copy = None  # simulates the app answering Ctrl+C

    def open(self):
        if self.open_failures > 0:
            self.open_failures -= 1
            raise OSError("clipboard busy")
        assert not self.is_open, "clipboard opened twice"
        self.is_open = True

    def close(self):
        assert self.is_open
        self.is_open = False

    def formats(self):
        assert self.is_open
        return list(self.data)

    def format_name(self, fmt):
        return NAMES.get(fmt, str(fmt))

    def get_bytes(self, fmt):
        assert self.is_open
        self.read_formats.append(fmt)
        if fmt in (CF_BITMAP, CF_ENHMETAFILE, CF_METAFILEPICT):
            raise AssertionError("handle-based formats must never be read as memory")
        return self.data.get(fmt)

    def empty(self):
        assert self.is_open
        self.data = {}

    def set_bytes(self, fmt, data):
        assert self.is_open
        assert isinstance(data, bytes)
        self.data[fmt] = data


SCREENSHOT = {
    CF_DIB: b"BM-dib-" + bytes(range(256)) * 40,
    CF_DIBV5: b"dibv5-" + bytes(range(256)) * 41,
    CF_PNG: b"\x89PNG\r\n\x1a\n" + b"\x00\x01\x02" * 500,
    CF_BITMAP: None,  # an HBITMAP: not a memory block
}
RICH = {
    CF_UNICODETEXT: utf16z("Hello, שלום"),
    CF_TEXT: b"Hello, ?\x00",
    CF_LOCALE: b"\x09\x04\x00\x00",
    CF_HTML: b"Version:0.9\r\nStartHTML:0000000097\r\n<html><b>Hello</b></html>",
    CF_RTF: b"{\\rtf1\\ansi Hello}",
    CF_HDROP: b"\x14\x00\x00\x00C:\\file.txt\x00\x00",
}


class TestClipboardBackup(unittest.TestCase):
    def capturer(self, cb):
        return TextCapturer(clipboard_api=cb)

    def test_screenshot_survives_backup_overwrite_restore(self):
        cb = FakeClipboard(SCREENSHOT)
        cap = self.capturer(cb)
        backup = cap.backup_clipboard()
        cap.set_clipboard_text(CLIPBOARD_SENTINEL)
        cb.data = {CF_UNICODETEXT: utf16z("selected text")}  # the app's Ctrl+C
        self.assertTrue(cap.restore_clipboard(backup))
        expected = {k: v for k, v in SCREENSHOT.items() if k != CF_BITMAP}
        self.assertEqual(cb.data, expected)  # byte-for-byte; CF_BITMAP is re-synthesized by Windows
        self.assertNotIn(CF_BITMAP, cb.read_formats)

    def test_text_html_rtf_and_files_survive(self):
        cb = FakeClipboard(RICH)
        cap = self.capturer(cb)
        backup = cap.backup_clipboard()
        self.assertEqual(backup["text"], "Hello, שלום")
        cap.set_clipboard_text("something else")
        self.assertTrue(cap.restore_clipboard(backup))
        self.assertEqual(cb.data, RICH)
        self.assertEqual(list(cb.data), list(RICH))  # original format order kept

    def test_handle_and_private_formats_are_skipped_and_logged(self):
        cb = FakeClipboard({CF_UNICODETEXT: utf16z("x"), CF_BITMAP: None, CF_ENHMETAFILE: None, CF_PRIVATE: b"p"})
        with self.assertLogs(level="INFO") as logs:
            backup = self.capturer(cb).backup_clipboard()
        self.assertEqual([f for f, _ in backup["formats"]], [CF_UNICODETEXT])
        joined = "\n".join(logs.output)
        self.assertIn("CF_BITMAP (handle-based)", joined)
        self.assertIn("cannot be duplicated", joined)

    def test_delayed_rendering_failure_is_skipped_and_logged(self):
        cb = FakeClipboard({CF_UNICODETEXT: utf16z("x"), CF_HTML: None})
        with self.assertLogs(level="INFO") as logs:
            backup = self.capturer(cb).backup_clipboard()
        self.assertEqual([f for f, _ in backup["formats"]], [CF_UNICODETEXT])
        self.assertIn("HTML Format (not renderable)", "\n".join(logs.output))

    def test_format_classification(self):
        for fmt in (CF_UNICODETEXT, CF_DIB, CF_DIBV5, CF_HDROP, CF_PNG, CF_HTML, CF_RTF):
            self.assertTrue(is_copyable_format(fmt), fmt)
        for fmt in (CF_BITMAP, CF_ENHMETAFILE, CF_METAFILEPICT, 9, 0x80, 0x82, CF_PRIVATE, 0x300, 0x3FF):
            self.assertFalse(is_copyable_format(fmt), fmt)

    def test_empty_clipboard_is_restored_as_empty(self):
        cb = FakeClipboard({})
        cap = self.capturer(cb)
        backup = cap.backup_clipboard()
        self.assertIsNone(backup["text"])
        cap.set_clipboard_text(CLIPBOARD_SENTINEL)
        self.assertTrue(cap.restore_clipboard(backup))
        self.assertEqual(cb.data, {})

    def test_busy_clipboard_is_retried(self):
        cb = FakeClipboard(SCREENSHOT, open_failures=2)
        backup = self.capturer(cb).backup_clipboard(delay=0)
        self.assertEqual(len(backup["formats"]), 3)

    def test_unopenable_clipboard_falls_back_to_text_only(self):
        cb = FakeClipboard(RICH, open_failures=100)
        cap = self.capturer(cb)
        backup = cap.backup_clipboard(retries=2, delay=0)
        self.assertIsNone(backup["formats"])
        self.assertFalse(backup["complete"])

    def test_size_cap(self):
        cb = FakeClipboard({CF_UNICODETEXT: utf16z("x"), CF_DIB: b"x" * 2000})
        with mock.patch("src.text_capturer.CLIPBOARD_BACKUP_MAX_BYTES", 1000), self.assertLogs(level="INFO") as logs:
            backup = self.capturer(cb).backup_clipboard()
        self.assertEqual([f for f, _ in backup["formats"]], [CF_UNICODETEXT])
        self.assertIn("too large", "\n".join(logs.output))

    def test_full_capture_flow_keeps_the_image(self):
        """get_selected_text(): sentinel -> Ctrl+C -> read -> restore, with an image on the
        clipboard before the hotkey."""
        cb = FakeClipboard(SCREENSHOT)
        cap = self.capturer(cb)

        def fake_copy(combo=None):
            cb.data = {CF_UNICODETEXT: utf16z("Text the user selected")}

        with mock.patch.object(cap, "send_copy_keys", side_effect=fake_copy), mock.patch.object(cap, "release_hotkey_keys"), mock.patch.object(
            cap, "get_foreground_window_info", return_value=(1, "Notepad", "")
        ):
            text = cap.get_selected_text(timeout_ms=300)
        self.assertEqual(text, "Text the user selected")
        self.assertEqual(cb.data, {k: v for k, v in SCREENSHOT.items() if k != CF_BITMAP})

    def test_restore_retries_the_whole_transaction_after_a_lost_clipboard(self):
        """Regression (seen live): SetClipboardData failing with error 1418 'Thread does not have
        a clipboard open' must not leave a partial clipboard: the restore starts over."""

        class LosesClipboardOnce(FakeClipboard):
            failures = 1

            def set_bytes(self, fmt, data):
                if self.failures and fmt == CF_PNG:
                    self.failures -= 1
                    raise OSError(1418, "SetClipboardData", "Thread does not have a clipboard open.")
                super().set_bytes(fmt, data)

        cb = LosesClipboardOnce(SCREENSHOT)
        cap = self.capturer(cb)
        backup = cap.backup_clipboard()
        cap.set_clipboard_text("selection")
        with self.assertNoLogs(level="WARNING"):
            self.assertTrue(cap.restore_clipboard(backup, delay=0))
        self.assertEqual(cb.data, {k: v for k, v in SCREENSHOT.items() if k != CF_BITMAP})

    def test_restore_reports_a_format_that_keeps_failing(self):
        class AlwaysFails(FakeClipboard):
            def set_bytes(self, fmt, data):
                if fmt == CF_HTML:
                    raise OSError(1418, "SetClipboardData", "Thread does not have a clipboard open.")
                super().set_bytes(fmt, data)

        cb = AlwaysFails(RICH)
        cap = self.capturer(cb)
        backup = cap.backup_clipboard()
        with self.assertLogs(level="WARNING") as logs:
            self.assertFalse(cap.restore_clipboard(backup, retries=3, delay=0))
        self.assertIn(str(CF_HTML), "\n".join(logs.output))
        self.assertEqual(cb.data[CF_UNICODETEXT], RICH[CF_UNICODETEXT])  # everything else is back

    def test_concurrent_captures_are_serialized(self):
        """Two hotkeys pressed together (e.g. Ctrl+Alt+T then Ctrl+Alt+R) run their captures on
        two threads of the same process. The Windows clipboard is opened per task, so one
        thread's CloseClipboard would end the other's session mid-restore: captures must not
        overlap, and the user's original clipboard must come back intact."""
        import threading

        class OverlapClipboard(FakeClipboard):
            def __init__(self, data):
                super().__init__(data)
                self.sessions = 0  # capture sessions in progress (backup ... restore)
                self.overlaps = 0

        cb = OverlapClipboard(SCREENSHOT)
        caps = [self.capturer(cb), self.capturer(cb)]
        in_capture = threading.Lock()

        def fake_copy(combo=None):
            if not in_capture.acquire(blocking=False):
                cb.overlaps += 1
                return
            try:
                cb.data = {CF_UNICODETEXT: utf16z("selection")}
                time.sleep(0.05)
            finally:
                in_capture.release()

        results = []

        def run(cap):
            with mock.patch.object(cap, "send_copy_keys", side_effect=fake_copy), mock.patch.object(cap, "release_hotkey_keys"), mock.patch.object(
                cap, "get_foreground_window_info", return_value=(1, "Notepad", "")
            ):
                results.append(cap.get_selected_text(timeout_ms=500))

        threads = [threading.Thread(target=run, args=(c,)) for c in caps]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(cb.overlaps, 0)
        self.assertEqual(results, ["selection", "selection"])
        self.assertEqual(cb.data, {k: v for k, v in SCREENSHOT.items() if k != CF_BITMAP})

    def test_text_helpers_round_trip(self):
        cb = FakeClipboard({})
        cap = self.capturer(cb)
        self.assertTrue(cap.set_clipboard_text("שלום world"))
        self.assertEqual(cb.data, {CF_UNICODETEXT: utf16z("שלום world")})
        self.assertEqual(cap.get_clipboard_text(), "שלום world")
        self.assertTrue(cap.set_clipboard_text(None))
        self.assertIsNone(cap.get_clipboard_text())


if __name__ == "__main__":
    unittest.main()
