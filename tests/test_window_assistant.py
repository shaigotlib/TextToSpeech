"""Tests for focused-window high-level description (Ctrl+Alt+D) and continuous voice listening
(Ctrl+Alt+L): UIA window inspection, spatial layout, Whisper BPE/mel math, VAD & 30 s silence
timeout, strictly grounded window Q&A, verbatim reading, image descriptions, and service toggles.
No real screen, UIA, microphone, or network is touched."""

import re
import threading
import time
import unittest
from unittest import mock

import numpy as np

from src.image_description import DescriptionResult
from src.model_manager import load_manifest
from src.read_aloud_service import (
    LINK_CONFIRM_LISTEN_SECONDS,
    NOTICE_BROWSER_BACK,
    NOTICE_BROWSER_FORWARD,
    NOTICE_NO_BROWSER_LINKS,
    NOTICE_NO_MORE_LINKS,
    NOTICE_NO_SELECTION_LINKS,
    NOTICE_NOT_A_BROWSER,
    PROMPT_CLICK_LINK,
    ReadAloudService,
    is_click_yes,
)
from src.screen_images import ScreenImage, UiaBackend
from src.voice_listener import (
    ListenResult,
    VoiceListener,
    _bytes_to_unicode,
    decode_whisper_tokens,
    is_whisper_hallucination,
    log_mel_spectrogram,
    slaney_mel_filters,
)
from src.window_assistant import (
    NOTICE_CLARIFY_REQUEST,
    NOTICE_LISTENING,
    NOTICE_NO_IMAGES,
    NOTICE_NO_OPEN_SUBMENU,
    NOTICE_NOT_IN_WINDOW,
    NOTICE_STOP_LISTENING,
    NOTICE_VOICE_NOT_INSTALLED,
    WindowAssistant,
)
from src.window_inspector import (
    BrowserLinksResult,
    WindowControl,
    WindowImage,
    WindowInspector,
    WindowRegion,
    WindowSnapshot,
    friendly_app_name,
    is_browser_process,
    is_valid_link_uri,
    spatial_position,
    split_paragraphs,
)
from tests.image_fixtures import png_bytes
from tests.test_screen_images import El, FakeDoc, FakeUia, FakeUiaModule
from tests.test_service_integration import FakeStream


class FakeSelectionItemPattern:
    def __init__(self, selected):
        self.CurrentIsSelected = selected


class FakeValuePattern:
    def __init__(self, value):
        self.CurrentValue = value


class FakeTogglePattern:
    def __init__(self, state):
        self.CurrentToggleState = state


class FakeDocRange:
    def __init__(self, text):
        self._text = text

    def GetText(self, n):
        return self._text[:n] if n > 0 else self._text


class FakeWindowTextPattern:
    def __init__(self, text):
        self.DocumentRange = FakeDocRange(text)


# ------------------------------------------------------------------ WindowInspector & Snapshot
class TestWindowInspector(unittest.TestCase):
    def test_spatial_position_and_friendly_name(self):
        win = (0, 0, 1000, 800)
        self.assertEqual(spatial_position((0, 0, 1000, 40), win), "top")
        self.assertEqual(spatial_position((0, 40, 80, 760), win), "left")
        self.assertEqual(spatial_position((800, 100, 1000, 760), win), "right")
        self.assertEqual(spatial_position((0, 760, 1000, 800), win), "bottom")
        self.assertEqual(spatial_position((350, 300, 650, 500), win), "center")
        self.assertEqual(friendly_app_name("Notepad.exe"), "Notepad")
        self.assertEqual(friendly_app_name("OUTLOOK.EXE"), "Microsoft Outlook")

    def test_split_paragraphs(self):
        text = "First paragraph here.\n\nSecond paragraph here.\n\nThird paragraph."
        self.assertEqual(split_paragraphs(text), ["First paragraph here.", "Second paragraph here.", "Third paragraph."])

    def test_notepad_window_overview_counts_paragraphs(self):
        win = El(50032, "notes.txt - Notepad", (0, 0, 1000, 700), hwnd=10)
        editor = El(50004, "Text Editor", (0, 40, 1000, 680), parent=win,
                    patterns={10014: FakeWindowTextPattern("Para one.\n\nPara two.\n\nPara three.")})
        win.children = [editor]
        backend = UiaBackend(client=FakeUia(None, win), module=FakeUiaModule)
        inspector = WindowInspector(
            backend=backend,
            foreground_info=lambda: (10, "Notepad", "notes.txt - Notepad", "Notepad.exe"),
            capture=lambda hwnd, r: png_bytes(200, 120),
            window_rect_of=lambda h: (0, 0, 1000, 700),
            monitors=lambda: [(0, 0, 1920, 1080)],
        )
        snap = inspector.inspect_focused()
        self.assertEqual(snap.app_name, "Notepad")
        self.assertEqual(len(snap.paragraphs), 3)
        overview = snap.fallback_overview()
        self.assertIn("Notepad", overview)
        self.assertIn("3 paragraphs of text", overview)

    def test_outlook_window_regions_selected_item_and_images(self):
        win = El(50032, "Inbox - Outlook", (0, 0, 1600, 900), hwnd=20)
        top_menu = El(50010, "Main Menu", (0, 0, 1600, 32), parent=win)
        top_menu.children = [El(50011, n, (i * 60, 0, (i + 1) * 60, 32), parent=top_menu) for i, n in enumerate(["Home", "View", "Help"])]
        toolbar = El(50021, "Ribbon", (0, 32, 1600, 78), parent=win)
        toolbar.children = [El(50000, n, (i * 80, 32, (i + 1) * 80, 78), parent=toolbar) for i, n in enumerate(["New Mail", "Delete"])]
        left_nav = El(50021, "App Icons", (0, 80, 60, 880), parent=win)
        left_nav.children = [El(50000, n, (0, 80 + i * 50, 60, 130 + i * 50), parent=left_nav) for i, n in enumerate(["Mail", "Calendar"])]
        folders = El(50023, "Folders", (60, 80, 320, 880), parent=win)
        inbox = El(50024, "Inbox", (60, 90, 320, 120), parent=folders, patterns={10010: FakeSelectionItemPattern(True)})
        sent = El(50024, "Sent", (60, 125, 320, 155), parent=folders, patterns={10010: FakeSelectionItemPattern(False)})
        folders.children = [inbox, sent]
        emails = El(50008, "Email List", (320, 80, 820, 880), parent=win)
        emails.children = [
            El(50007, "Alice: Project update", (320, 90, 820, 150), parent=emails),
            El(50007, "Bob: Quarterly budget", (320, 155, 820, 215), parent=emails),
        ]
        reading = El(50030, "Reading Pane", (820, 80, 1600, 880), parent=win,
                     patterns={10014: FakeWindowTextPattern("Hello team.\n\nPlease see the chart below.")})
        chart = El(50006, "Budget chart", (900, 260, 1450, 660), parent=reading)
        reading.children = [chart]
        win.children = [top_menu, toolbar, left_nav, folders, emails, reading]

        backend = UiaBackend(client=FakeUia(None, win), module=FakeUiaModule)
        inspector = WindowInspector(
            backend=backend,
            foreground_info=lambda: (20, "rctrl_renwnd32", "Inbox - Outlook", "OUTLOOK.EXE"),
            capture=lambda hwnd, r: png_bytes(400, 250),
            window_rect_of=lambda h: (0, 0, 1600, 900),
            monitors=lambda: [(0, 0, 1920, 1080)],
        )
        snap = inspector.inspect_focused()
        self.assertEqual(snap.app_name, "Microsoft Outlook")
        self.assertEqual(len(snap.images), 1)
        self.assertEqual(snap.images[0].name, "Budget chart")
        tree = [r for r in snap.regions if r.kind == "tree"][0]
        self.assertEqual(tree.selected, "Inbox")
        overview = snap.fallback_overview()
        self.assertIn("Microsoft Outlook", overview)
        self.assertIn("Inbox is selected", overview)
        self.assertIn("1 visible image", overview)

    def test_file_explorer_data_grid_and_data_items_extracted(self):
        win = El(50032, "Documents - File Explorer", (0, 0, 1400, 800), hwnd=30)
        grid = El(50028, "Items View", (240, 120, 1380, 760), parent=win)
        files = ["alpha.txt", "beta.pdf", "gamma.xlsx", "delta.docx", "epsilon.png", "zeta.md"]
        grid.children = [
            El(50029, name, (250, 130 + i * 28, 1200, 156 + i * 28), parent=grid)
            for i, name in enumerate(files)
        ]
        # Also include a DataItem whose own Name is empty and filename lives in its first child cell
        cell_row = El(50029, "", (250, 310, 1200, 336), parent=grid)
        cell_row.children = [El(50004, "eta.csv", (250, 310, 500, 336), parent=cell_row)]
        grid.children.append(cell_row)
        win.children = [grid]

        backend = UiaBackend(client=FakeUia(None, win), module=FakeUiaModule)
        inspector = WindowInspector(
            backend=backend,
            foreground_info=lambda: (30, "CabinetWClass", "Documents - File Explorer", "explorer.exe"),
            capture=lambda hwnd, r: png_bytes(300, 200),
            window_rect_of=lambda h: (0, 0, 1400, 800),
            monitors=lambda: [(0, 0, 1920, 1080)],
        )
        snap = inspector.inspect_focused()
        self.assertEqual(snap.app_name, "File Explorer")
        lists = [r for r in snap.regions if r.kind == "list"]
        self.assertEqual(len(lists), 1)
        self.assertEqual(lists[0].items, files + ["eta.csv"])

    def test_nested_tree_items_and_scrolled_parent_extracted(self):
        win = El(50032, "Desktop - File Explorer", (0, 0, 1400, 800), hwnd=31)
        nav = El(50023, "Navigation Pane", (0, 100, 260, 760), parent=win)
        root_node = El(50024, "Desktop (OneDrive)", (10, 110, 220, 140), parent=nav)
        home = El(50024, "Home", (20, 142, 220, 172), parent=root_node)
        gallery = El(50024, "Gallery", (20, 174, 220, 204), parent=root_node)
        # An expanded parent scrolled off-screen whose child IS visible on-screen
        scrolled_parent = El(50024, "ScrolledFolder", (20, 60, 220, 90), parent=root_node, offscreen=True)
        visible_child = El(50024, "VisibleSubfolder", (30, 206, 220, 236), parent=scrolled_parent, offscreen=False)
        scrolled_parent.children = [visible_child]
        root_node.children = [home, gallery, scrolled_parent]
        nav.children = [root_node]
        # Also include an open UIA_MENU (50009) and trivial System menu (50010)
        sys_menu = El(50010, "System", (0, 0, 24, 24), parent=win)
        sys_menu.children = [El(50011, "System", (0, 0, 24, 24), parent=sys_menu)]
        popup = El(50009, "File", (10, 30, 220, 240), parent=win)
        popup.children = [
            El(50011, "&New\tCtrl+N", (12, 34, 218, 58), parent=popup),
            El(50011, "&Open...\tCtrl+O", (12, 60, 218, 84), parent=popup),
            El(50011, "&Save\tCtrl+S", (12, 86, 218, 110), parent=popup),
        ]
        win.children = [sys_menu, nav, popup]

        backend = UiaBackend(client=FakeUia(None, win), module=FakeUiaModule)
        inspector = WindowInspector(
            backend=backend,
            foreground_info=lambda: (31, "CabinetWClass", "Desktop - File Explorer", "explorer.exe"),
            capture=lambda hwnd, r: png_bytes(300, 200),
            window_rect_of=lambda h: (0, 0, 1400, 800),
            monitors=lambda: [(0, 0, 1920, 1080)],
        )
        snap = inspector.inspect_focused()
        trees = [r for r in snap.regions if r.kind == "tree"]
        self.assertEqual(len(trees), 1)
        self.assertEqual(trees[0].items, ["Desktop (OneDrive)", "Home", "Gallery", "VisibleSubfolder"])
        popups = [r for r in snap.regions if r.kind == "popup_menu"]
        self.assertEqual(len(popups), 1)
        self.assertEqual(popups[0].items, ["New Ctrl+N", "Open... Ctrl+O", "Save Ctrl+S"])
        self.assertEqual(WindowInspector._clean_menu_label("&Save\tCtrl+S"), "Save (Ctrl+S)")
        # Trivial System menu is filtered out
        self.assertFalse(any(r.kind == "menu" and r.name == "System" for r in snap.regions))


# ------------------------------------------------------------------ Whisper helpers & VAD
class TestVoiceListenerAndWhisperMath(unittest.TestCase):
    def test_decode_whisper_tokens_english_and_hebrew(self):
        b2u = _bytes_to_unicode()

        def encode_bpe(s: str) -> str:
            return "".join(b2u[b] for b in s.encode("utf-8"))

        vocab = [
            encode_bpe("read "),
            encode_bpe("paragraph 2"),
            encode_bpe("תקריא "),
            encode_bpe("את הפסקה"),
            "<|endoftext|>",
            "<|startoftranscript|>",
        ]
        self.assertEqual(decode_whisper_tokens([5, 0, 1, 4], vocab, eot_id=4), "read paragraph 2")
        self.assertEqual(decode_whisper_tokens([5, 2, 3, 4], vocab, eot_id=4), "תקריא את הפסקה")

    def test_mel_spectrogram_shape_and_finite(self):
        fb = slaney_mel_filters(16000, 400, 128)
        self.assertEqual(fb.shape, (128, 201))
        audio = (0.1 * np.sin(np.linspace(0, 200 * np.pi, 16000))).astype(np.float32)
        mel = log_mel_spectrogram(audio, n_mels=128, filters=fb)
        self.assertEqual(mel.shape, (128, 3000))
        self.assertEqual(mel.dtype, np.float32)
        self.assertTrue(np.all(np.isfinite(mel)))

    def test_vad_transcribes_utterance_and_times_out_after_silence(self):
        class FakeMic:
            def __init__(self, chunks, step_s=0.1, clock_box=None):
                self.chunks = list(chunks)
                self.step_s = step_s
                self.clock_box = clock_box

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read_chunk(self, stop_event):
                if stop_event.is_set() or not self.chunks:
                    return None
                if self.clock_box is not None:
                    self.clock_box[0] += self.step_s
                return self.chunks.pop(0)

        quiet = np.zeros(1600, dtype=np.float32)
        # Quiet-room normal speaking volume (~0.008 RMS) should still trigger VAD
        speech = np.full(1600, 0.008, dtype=np.float32)

        # 1) Speech followed by end silence -> fires on_speech_end and transcribes
        clock = [0.0]
        transcriber = mock.MagicMock()
        transcriber.is_available.return_value = True
        transcriber.transcribe.return_value = ("read the second paragraph", "en")
        speech_ended = []
        chunks = [quiet] * 4 + [speech] * 5 + [quiet] * 15
        listener = VoiceListener(
            transcriber=transcriber,
            mic_factory=lambda: FakeMic(chunks, step_s=0.1, clock_box=clock),
            silence_timeout_s=30.0,
            end_silence_s=1.0,
            clock=lambda: clock[0],
        )
        res = listener.listen_once(
            threading.Event(), hint_language="en", on_speech_end=lambda: speech_ended.append(True)
        )
        self.assertEqual(res.status, "speech")
        self.assertEqual(res.text, "read the second paragraph")
        self.assertEqual(speech_ended, [True])

        # 2) Pure silence exceeding 30 s -> status="timeout"
        clock2 = [0.0]
        silent_chunks = [quiet] * 320  # 32.0 s
        listener2 = VoiceListener(
            transcriber=transcriber,
            mic_factory=lambda: FakeMic(silent_chunks, step_s=0.1, clock_box=clock2),
            silence_timeout_s=30.0,
            clock=lambda: clock2[0],
        )
        res2 = listener2.listen_once(threading.Event(), hint_language="he")
        self.assertEqual(res2.status, "timeout")

    def test_brief_click_and_whisper_hallucinations_ignored_silently(self):
        self.assertTrue(is_whisper_hallucination("Thank you."))
        self.assertTrue(is_whisper_hallucination("Thanks for watching!"))
        self.assertTrue(is_whisper_hallucination("You're welcome."))
        self.assertTrue(is_whisper_hallucination("תודה רבה."))
        self.assertFalse(is_whisper_hallucination("read the second email"))
        self.assertFalse(is_whisper_hallucination("תקריא את המייל השני"))

        class FakeMic:
            def __init__(self, chunks, clock_box):
                self.chunks = list(chunks)
                self.clock_box = clock_box

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read_chunk(self, stop_event):
                if stop_event.is_set() or not self.chunks:
                    return None
                self.clock_box[0] += 0.1
                return self.chunks.pop(0)

        quiet = np.zeros(1600, dtype=np.float32)
        click = np.full(1600, 0.015, dtype=np.float32)
        speech = np.full(1600, 0.012, dtype=np.float32)

        # 1) Brief 1-frame click followed by silence is discarded WITHOUT calling Whisper
        clock = [0.0]
        transcriber = mock.MagicMock()
        transcriber.is_available.return_value = True
        listener = VoiceListener(
            transcriber=transcriber,
            mic_factory=lambda: FakeMic([quiet] * 4 + [click] * 1 + [quiet] * 20, clock),
            silence_timeout_s=2.0,
            end_silence_s=1.0,
            clock=lambda: clock[0],
        )
        res = listener.listen_once(threading.Event(), hint_language="en")
        self.assertEqual(res.status, "timeout")
        transcriber.transcribe.assert_not_called()

        # 2) Whisper returning "Thank you." is discarded as hallucination, never returned as speech
        clock2 = [0.0]
        transcriber2 = mock.MagicMock()
        transcriber2.is_available.return_value = True
        transcriber2.transcribe.return_value = ("Thank you.", "en")
        listener2 = VoiceListener(
            transcriber=transcriber2,
            mic_factory=lambda: FakeMic([quiet] * 4 + [speech] * 5 + [quiet] * 25, clock2),
            silence_timeout_s=2.5,
            end_silence_s=1.0,
            clock=lambda: clock2[0],
        )
        res2 = listener2.listen_once(threading.Event(), hint_language="en")
        self.assertEqual(res2.status, "timeout")

        # 3) WindowAssistant also ignores "Thank you." directly without calling the vision model
        model = mock.MagicMock()
        assistant = WindowAssistant(local_model_getter=lambda: model)
        snap = WindowSnapshot(1, "Notepad.exe", "Notepad", "a.txt", paragraphs=["Hello."], screenshot=png_bytes(100, 100))
        self.assertEqual(assistant.answer_request(snap, "Thank you.", "en"), "")
        self.assertEqual(assistant.answer_request(snap, "תודה רבה.", "he"), "")
        model.describe_raw.assert_not_called()

    def test_voice_barge_in_interrupts_ongoing_tts_without_timing_out(self):
        class FakeMic:
            def __init__(self, chunks, clock_box):
                self.chunks = list(chunks)
                self.clock_box = clock_box

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read_chunk(self, stop_event):
                if stop_event.is_set() or not self.chunks:
                    return None
                self.clock_box[0] += 0.1
                return self.chunks.pop(0)

        echo = np.full(1600, 0.008, dtype=np.float32)  # moderate speaker echo during TTS
        barge = np.full(1600, 0.05, dtype=np.float32)  # user speaking loudly to interrupt
        quiet = np.zeros(1600, dtype=np.float32)
        tts_state = [True]
        barged_in = []

        def on_barge_in():
            barged_in.append(True)
            tts_state[0] = False

        clock = [0.0]
        transcriber = mock.MagicMock()
        transcriber.is_available.return_value = True
        transcriber.transcribe.return_value = ("read the third email", "en")
        # 50 frames (5.0s) of TTS speaker echo > silence_timeout_s (2.0s) -> must NOT time out or false-trigger!
        # Then 5 frames of user barge-in voice -> must fire on_barge_in and transcribe the interrupting command!
        chunks = [echo] * 50 + [barge] * 5 + [quiet] * 15
        listener = VoiceListener(
            transcriber=transcriber,
            mic_factory=lambda: FakeMic(chunks, clock),
            silence_timeout_s=2.0,
            end_silence_s=1.0,
            clock=lambda: clock[0],
        )
        res = listener.listen_once(
            threading.Event(),
            hint_language="en",
            is_tts_speaking=lambda: tts_state[0],
            on_barge_in=on_barge_in,
        )
        self.assertEqual(barged_in, [True])
        self.assertEqual(res.status, "speech")
        self.assertEqual(res.text, "read the third email")


# ------------------------------------------------------------------ WindowAssistant
class TestWindowAssistant(unittest.TestCase):
    def sample_snapshot(self):
        return WindowSnapshot(
            hwnd=100,
            process_name="OUTLOOK.EXE",
            app_name="Microsoft Outlook",
            title="Inbox - Outlook",
            rect=(0, 0, 1600, 900),
            regions=[
                WindowRegion("menu", "top", "Main Menu", ["Home", "View", "Help"]),
                WindowRegion("tree", "left", "Folders", ["Inbox", "Sent", "Drafts"], selected="Inbox"),
                WindowRegion("list", "center", "Email List", ["Alice: Kickoff", "Bob: Budget"]),
            ],
            paragraphs=[
                "First paragraph about the kickoff meeting.",
                "Second paragraph with the schedule details.",
                "Third paragraph with next steps.",
            ],
            images=[
                WindowImage(1, "Architecture chart", "right", (1000, 200, 1500, 600),
                            ScreenImage("Architecture chart", (1000, 200, 1500, 600), hwnd=100, from_pointer=True)),
            ],
            screenshot=png_bytes(400, 250),
        )

    def test_describe_window_hybrid_and_hebrew_translation(self):
        model = mock.MagicMock()
        model.device = "cuda"
        model.describe_raw.return_value = "The focused window is Microsoft Outlook. At the top is a text menu."
        translated_calls = []

        def fake_translate(text, src, dst):
            translated_calls.append((text, src, dst))
            return "החלון הפעיל הוא Outlook." if "Outlook" in text else "למעלה יש תפריט טקסט."

        assistant = WindowAssistant(local_model_getter=lambda: model, translate=fake_translate)
        snap = self.sample_snapshot()
        en = assistant.describe_window(snap, language="en")
        self.assertIn("Microsoft Outlook", en)
        he = assistant.describe_window(snap, language="he")
        self.assertEqual(he, "החלון הפעיל הוא Outlook. למעלה יש תפריט טקסט.")
        self.assertEqual(len(translated_calls), 2)

    def test_describe_window_falls_back_to_uia_without_vision_model(self):
        assistant = WindowAssistant(local_model_getter=lambda: None)
        out = assistant.describe_window(self.sample_snapshot(), language="en")
        self.assertIn("Microsoft Outlook", out)
        self.assertIn("Inbox is selected", out)

    def test_answer_request_reads_verbatim_paragraphs_in_english_and_hebrew(self):
        assistant = WindowAssistant(local_model_getter=lambda: None)
        snap = self.sample_snapshot()
        self.assertEqual(assistant.answer_request(snap, "read the second paragraph", "en"),
                         "Second paragraph with the schedule details.")
        self.assertEqual(assistant.answer_request(snap, "תקריא את הפסקה השלישית", "he"),
                         "Third paragraph with next steps.")
        self.assertEqual(assistant.answer_request(snap, "read the first paragraph", "en"),
                         "First paragraph about the kickoff meeting.")

    def test_answer_request_reads_region_and_describes_focused_window_image(self):
        describer = mock.MagicMock()
        describer.describe.return_value = DescriptionResult("Diagram. Boxes connected by arrows.", engine="local")
        assistant = WindowAssistant(
            local_model_getter=lambda: None,
            image_describer=describer,
            screen_capture=lambda simg: png_bytes(300, 200),
        )
        snap = self.sample_snapshot()
        emails = assistant.answer_request(snap, "read the list of emails", "en")
        self.assertIn("Alice: Kickoff", emails)
        self.assertIn("Bob: Budget", emails)

        pic = assistant.answer_request(snap, "describe the image on the right", "en")
        self.assertEqual(pic, "Diagram. Boxes connected by arrows.")
        describer.describe.assert_called_once()

    def test_answer_request_slices_first_and_last_file_names_en_and_he(self):
        files = ["f1.txt", "f2.txt", "f3.txt", "f4.txt", "f5.txt", "f6.txt", "f7.txt"]
        snap = WindowSnapshot(
            hwnd=200,
            process_name="explorer.exe",
            app_name="File Explorer",
            title="Downloads",
            regions=[
                WindowRegion("list", "top", "Breadcrumbs", ["This PC", "Downloads"]),
                WindowRegion("list", "center", "Items View", files),
            ],
        )
        assistant = WindowAssistant(local_model_getter=lambda: None)
        self.assertEqual(
            assistant.answer_request(snap, "list the first 5 file names in the list", "en"),
            "f1.txt, f2.txt, f3.txt, f4.txt, f5.txt",
        )
        self.assertEqual(
            assistant.answer_request(snap, "List the first five file names in the list.", "en"),
            "f1.txt, f2.txt, f3.txt, f4.txt, f5.txt",
        )
        self.assertEqual(
            assistant.answer_request(snap, "what are the last two files", "en"),
            "f6.txt, f7.txt",
        )
        self.assertEqual(
            assistant.answer_request(snap, "תקריא את חמשת הקבצים הראשונים", "he"),
            "f1.txt, f2.txt, f3.txt, f4.txt, f5.txt",
        )
        self.assertEqual(
            assistant.answer_request(snap, "תקרי את חמשת הקבצים הראשוניים,", "he"),
            "f1.txt, f2.txt, f3.txt, f4.txt, f5.txt",
        )
        self.assertEqual(
            assistant.answer_request(snap, "תקריא את שני הקבצים האחרונים", "he"),
            "f6.txt, f7.txt",
        )

    def test_navigation_bar_items_and_ordinals_do_not_confuse_with_file_list(self):
        nav_items = [
            "Desktop (OneDrive)", "Home", "Gallery", "Documents", "Pictures",
            "Downloads", "Music", "Videos", "Work", "Projects", "Archive", "Tools",
        ]
        snap = WindowSnapshot(
            hwnd=201,
            process_name="explorer.exe",
            app_name="File Explorer",
            title="Desktop - File Explorer",
            regions=[
                WindowRegion("tree", "left", "Navigation Pane", nav_items),
                WindowRegion("list", "center", "Items View", ["fileA.txt", "fileB.txt", "fileC.txt"]),
            ],
        )
        assistant = WindowAssistant(local_model_getter=lambda: None)
        self.assertEqual(
            assistant.answer_request(snap, "Read for me the first five items in the left bar.", "en"),
            "Desktop (OneDrive), Home, Gallery, Documents, Pictures",
        )
        self.assertEqual(
            assistant.answer_request(snap, "What is the third item in the navigation bar?", "en"),
            "Gallery",
        )
        self.assertEqual(
            assistant.answer_request(snap, "the second item in the navigation bar", "en"),
            "Home",
        )
        self.assertEqual(
            assistant.answer_request(snap, "What is the 10th item in the navigation bar?", "en"),
            "Projects",
        )
        self.assertEqual(
            assistant.answer_request(snap, "What is the twelfth item in the navigation bar?", "en"),
            "Tools",
        )

    def test_open_popup_menu_preferred_over_main_menu_bar(self):
        snap = WindowSnapshot(
            hwnd=202,
            process_name="Notepad.exe",
            app_name="Notepad",
            title="*notes.txt - Notepad",
            regions=[
                WindowRegion("popup_menu", "top-left", "Open Menu", ["New tab", "New window", "Open", "Save", "Save as", "Exit"]),
                WindowRegion("menu", "top", "", ["File", "Edit", "View"]),
            ],
            paragraphs=["1. First requirement line.", "2. Second requirement line."],
        )
        assistant = WindowAssistant(local_model_getter=lambda: None)
        for q in (
            "What is in the file menu?",
            "What is in the menu that I open?",
            "Please read the menu that's presented now.",
            "Can you read the submenu of the file menu item?",
            "Please read the submenus",
            "Please list all the menu items that are presented in the currently",
            "Please list all the menu items of the notepad that open.",
            "Please list the menu items.",
        ):
            with self.subTest(q=q):
                ans = assistant.answer_request(snap, q, "en")
                self.assertIn("New tab, New window, Open, Save", ans)
                self.assertNotIn("First requirement line", ans)
                self.assertNotIn("File, Edit, View", ans)
        # Asking explicitly for the main menu bar still reads the top File/Edit/View bar
        main = assistant.answer_request(snap, "Read the main menu bar", "en")
        self.assertIn("File, Edit, View", main)
        # Asking for a specific item inside the open menu works too
        self.assertEqual(assistant.answer_request(snap, "What is the third item in the open menu?", "en"), "Open")
        # When NO submenu is open, asking for a submenu never falsely reads the main menu bar
        snap_closed = WindowSnapshot(
            hwnd=202,
            process_name="Notepad.exe",
            app_name="Notepad",
            title="*notes.txt - Notepad",
            regions=[WindowRegion("menu", "top", "", ["File", "Edit", "View"])],
            paragraphs=["1. First requirement line."],
        )
        self.assertEqual(
            assistant.answer_request(snap_closed, "Can you read the submenu of the file menu item?", "en"),
            NOTICE_NO_OPEN_SUBMENU["en"],
        )

    def test_deeply_nested_winui3_menu_flyout_extracted_and_uses_screen_capture(self):
        # Simulate WinUI3 Notepad PopupWindowSiteBridge -> InputSite -> Popup -> Menu -> ScrollViewer -> MenuFlyoutItem (depth 6)
        win = El(50032, "notes.txt - Notepad", (0, 0, 1200, 800), hwnd=42)
        d1 = El(50033, "", (0, 0, 300, 400), parent=win)
        d2 = El(50033, "", (0, 0, 300, 400), parent=d1)
        d3 = El(50032, "Popup", (10, 40, 260, 380), parent=d2)
        menu = El(50009, "File", (10, 40, 260, 380), parent=d3)
        scroll = El(50033, "ScrollViewer", (12, 42, 258, 378), parent=menu)
        presenter = El(50033, "ItemsPresenter", (12, 42, 258, 378), parent=scroll)
        presenter.children = [
            El(50011, "New tab", (14, 44, 250, 74), parent=presenter),
            El(50011, "New window", (14, 76, 250, 106), parent=presenter),
            El(50011, "Open", (14, 108, 250, 138), parent=presenter),
        ]
        scroll.children = [presenter]
        menu.children = [scroll]
        d3.children = [menu]
        d2.children = [d3]
        d1.children = [d2]
        win.children = [d1]

        captured_hwnds = []

        def fake_capture(hwnd, r):
            captured_hwnds.append(hwnd)
            return png_bytes(300, 200)

        backend = UiaBackend(client=FakeUia(None, win), module=FakeUiaModule)
        inspector = WindowInspector(
            backend=backend,
            foreground_info=lambda: (42, "Notepad", "notes.txt - Notepad", "Notepad.exe"),
            capture=fake_capture,
            window_rect_of=lambda h: (0, 0, 1200, 800),
            monitors=lambda: [(0, 0, 1920, 1080)],
        )
        snap = inspector.inspect_focused(include_screenshot=True)
        popups = [r for r in snap.regions if r.kind == "popup_menu"]
        self.assertEqual(len(popups), 1)
        self.assertEqual(popups[0].items, ["New tab", "New window", "Open"])
        # Because an open popup menu is present, screenshot captures composited desktop pixels (hwnd=0)
        self.assertEqual(captured_hwnds, [0])

    def test_answer_request_strictly_grounded_in_focused_window(self):
        prompts = []
        model = mock.MagicMock()
        model.device = "cpu"

        def fake_raw(media, data, cancelled=None, prompt="", max_tokens=0):
            prompts.append(prompt)
            return "That information is not in the focused window."

        model.describe_raw.side_effect = fake_raw
        assistant = WindowAssistant(local_model_getter=lambda: model)
        ans = assistant.answer_request(self.sample_snapshot(), "What is the weather in Paris?", "en")
        self.assertEqual(ans, NOTICE_NOT_IN_WINDOW["en"])
        self.assertIn("Answer ONLY using text, UI controls, images", prompts[0])
        self.assertIn("Alice: Kickoff", prompts[0])

    def test_image_request_when_no_images_in_window(self):
        snap = WindowSnapshot(1, "Notepad.exe", "Notepad", "a.txt", paragraphs=["Hello."])
        assistant = WindowAssistant(local_model_getter=lambda: None)
        self.assertEqual(assistant.answer_request(snap, "describe the picture", "en"), NOTICE_NO_IMAGES["en"])
        self.assertEqual(assistant.answer_request(snap, "תתאר את התמונה", "he"), NOTICE_NO_IMAGES["he"])


# ------------------------------------------------------------------ ReadAloudService Ctrl+Alt+D / L
class TestServiceWindowHotkeys(unittest.TestCase):
    def make_service(self, kb="en", listener=None, snapshot=None):
        engine = mock.MagicMock()
        engine.is_speaking.return_value = False
        engine.has_hebrew_voice.return_value = True
        engine.is_hebrew.side_effect = lambda t: any("\u0590" <= c <= "\u05ff" for c in (t or ""))
        self.stream = FakeStream()
        engine.start_stream.return_value = self.stream
        capturer = mock.MagicMock()
        capturer.has_speakable_content.side_effect = lambda t: bool(t) and any(c.isalnum() for c in t)
        inspector = mock.MagicMock()
        inspector.inspect_focused.return_value = snapshot or WindowSnapshot(
            1, "Notepad.exe", "Notepad", "notes.txt", paragraphs=["Para 1.", "Para 2."]
        )
        assistant = WindowAssistant(local_model_getter=lambda: None)
        svc = ReadAloudService(
            engine=engine,
            capturer=capturer,
            hotkey_mgr=mock.MagicMock(),
            feedback_beeps=False,
            keyboard_language_fn=lambda: self.kb,
            window_inspector=inspector,
            window_assistant=assistant,
            voice_listener=listener,
            silence_timeout_s=30.0,
        )
        self.kb = kb
        return svc, engine

    def test_ctrl_alt_d_describes_focused_window_and_toggles_stop(self):
        svc, engine = self.make_service(kb="en")
        svc.on_describe_window_pressed()
        self.assertTrue(self.stream.finished)
        self.assertIn("Notepad", self.stream.text)
        self.assertIn("2 paragraphs of text", self.stream.text)
        self.assertTrue(svc.is_navigation_hooked())

        engine.is_speaking.return_value = True
        svc.on_describe_window_pressed()
        engine.stop.assert_called_once()

    def test_ctrl_alt_l_not_installed_announces_in_keyboard_language(self):
        listener = mock.MagicMock()
        listener.is_available.return_value = False
        for kb in ("en", "he"):
            with self.subTest(kb=kb):
                svc, engine = self.make_service(kb=kb, listener=listener)
                svc.on_voice_listen_pressed()
                engine.say_notice.assert_called_once_with(NOTICE_VOICE_NOT_INSTALLED[kb])
                self.assertFalse(svc.is_listening())

    def test_ctrl_alt_l_silence_timeout_says_listening_and_stop_listening_en_and_he(self):
        for kb, start_msg, stop_msg in (
            ("en", "Listening.", "Stop listening."),
            ("he", "מקשיב.", "מפסיק להקשיב."),
        ):
            with self.subTest(kb=kb):
                listener = mock.MagicMock()
                listener.is_available.return_value = True
                listener.listen_once.return_value = ListenResult("timeout")
                svc, engine = self.make_service(kb=kb, listener=listener)
                svc.on_voice_listen_pressed()
                svc._listen_thread.join(timeout=3.0)
                self.assertEqual(
                    engine.say_notice.call_args_list,
                    [mock.call(start_msg), mock.call(stop_msg)],
                )
                self.assertFalse(svc.is_listening())

    def test_ctrl_alt_l_continuous_session_and_manual_stop_toggle(self):
        for kb, start_msg, stop_msg in (
            ("en", NOTICE_LISTENING["en"], NOTICE_STOP_LISTENING["en"]),
            ("he", NOTICE_LISTENING["he"], NOTICE_STOP_LISTENING["he"]),
        ):
            with self.subTest(kb=kb):
                gate = threading.Event()
                calls = [0]

                def fake_listen(stop_event, hint_language="en", silence_timeout_s=30.0):
                    calls[0] += 1
                    if calls[0] == 1:
                        return ListenResult("speech", text="read the second paragraph", language="en")
                    gate.set()
                    stop_event.wait(timeout=3.0)
                    return ListenResult("stopped")

                listener = mock.MagicMock()
                listener.is_available.return_value = True
                listener.listen_once.side_effect = fake_listen
                svc, engine = self.make_service(kb=kb, listener=listener)
                svc.on_voice_listen_pressed()
                self.assertTrue(gate.wait(timeout=3.0))  # answered first request and stayed listening!
                engine.speak.assert_called_once_with("Para 2.", async_mode=True)
                self.assertTrue(svc.is_listening())

                # Second Ctrl+Alt+L stops listening and speaks "Stop listening." / "מפסיק להקשיב."
                svc.on_voice_listen_pressed()
                svc._listen_thread.join(timeout=3.0)
                self.assertFalse(svc.is_listening())
                self.assertEqual(
                    engine.say_notice.call_args_list,
                    [mock.call(start_msg), mock.call(stop_msg)],
                )

    def test_ctrl_alt_l_refreshes_snapshot_when_popup_menu_opens_mid_session(self):
        snap_before = WindowSnapshot(
            1, "notepad++.exe", "Notepad++", "notes.txt - Notepad++",
            regions=[WindowRegion("menu", "top", "Application", ["File", "Edit", "Search"])],
        )
        snap_after = WindowSnapshot(
            1, "notepad++.exe", "Notepad++", "notes.txt - Notepad++",
            regions=[
                WindowRegion("popup_menu", "top-left", "Open Menu", ["New", "Open...", "Save", "Exit"]),
                WindowRegion("menu", "top", "Application", ["File", "Edit", "Search"]),
            ],
        )
        gate = threading.Event()
        calls = [0]

        def fake_listen(stop_event, hint_language="en", silence_timeout_s=30.0):
            calls[0] += 1
            if calls[0] == 1:
                return ListenResult("speech", text="What is in the menu that I open?", language="en")
            gate.set()
            stop_event.wait(timeout=3.0)
            return ListenResult("stopped")

        listener = mock.MagicMock()
        listener.is_available.return_value = True
        listener.listen_once.side_effect = fake_listen
        svc, engine = self.make_service(kb="en", listener=listener, snapshot=snap_before)
        # Initial Ctrl+Alt+L sees snap_before; by the time the user speaks, the File menu opened!
        svc._window_inspector.inspect_focused.side_effect = [snap_before, snap_after]

        svc.on_voice_listen_pressed()
        self.assertTrue(gate.wait(timeout=3.0))
        spoken_text = engine.speak.call_args[0][0]
        self.assertIn("New, Open..., Save, Exit", spoken_text)
        svc.on_voice_listen_pressed()
        svc._listen_thread.join(timeout=3.0)

    def test_ctrl_alt_l_thinking_cue_barge_in_spoken_stop_and_pause_hotkey(self):
        spoken = []
        cue_events = []
        cue = mock.MagicMock()
        cue.start.side_effect = lambda owner=None: cue_events.append("start")
        cue.stop.side_effect = lambda owner=None: cue_events.append("stop")
        gate = threading.Event()
        calls = [0]

        def fake_listen(stop_event, hint_language="en", silence_timeout_s=30.0,
                        on_speech_end=None, on_transcribe_empty=None,
                        is_tts_speaking=None, on_barge_in=None):
            calls[0] += 1
            if calls[0] == 1:
                if callable(on_speech_end):
                    on_speech_end()
                return ListenResult("speech", text="read the first paragraph", language="en")
            if calls[0] == 2:
                # Simulate voice barge-in interrupting the ongoing answer with "stop"
                if callable(on_barge_in):
                    on_barge_in()
                return ListenResult("speech", text="stop", language="en")
            if calls[0] == 3:
                # Simulate empty/noise transcription -> cue starts then stops without speaking
                if callable(on_speech_end):
                    on_speech_end()
                if callable(on_transcribe_empty):
                    on_transcribe_empty()
                gate.set()
                return ListenResult("speech", text="stop listening", language="en")
            return ListenResult("stopped")

        listener = mock.MagicMock()
        listener.is_available.return_value = True
        listener.listen_once.side_effect = fake_listen
        svc, engine = self.make_service(kb="en", listener=listener)
        engine.cue = cue
        engine.is_paused.return_value = False
        engine.speak.side_effect = lambda t, **kw: spoken.append(t)

        svc.on_voice_listen_pressed()
        svc._listen_thread.join(timeout=3.0)
        self.assertTrue(gate.is_set())
        self.assertFalse(svc.is_listening())
        # First answer spoken, "stop" interrupted silently without speaking an answer, "stop listening" stopped cleanly
        self.assertEqual(spoken, ["Para 1."])
        self.assertEqual(
            engine.say_notice.call_args_list,
            [mock.call(NOTICE_LISTENING["en"]), mock.call(NOTICE_STOP_LISTENING["en"])],
        )
        # Thinking cue started ONLY while processing/answering and always stopped afterwards
        self.assertIn("start", cue_events)
        self.assertEqual(cue_events[-1], "stop")


class TestWindowOverviewDrillDownAndForms(unittest.TestCase):
    def test_form_extraction_and_description_includes_clickable_buttons_and_links(self):
        win = El(50032, "Sign Up - Chrome", (0, 0, 1200, 800), hwnd=55)
        doc = El(50030, "Sign Up Form", (0, 40, 1200, 760), parent=win)
        name_box = El(50004, "Full Name", (100, 120, 400, 150), parent=doc, patterns={10002: FakeValuePattern("Alice")})
        agree = El(50002, "Accept Terms", (100, 170, 260, 196), parent=doc, patterns={10015: FakeTogglePattern(1)})
        privacy = El(50005, "Privacy Policy", (100, 210, 240, 234), parent=doc)
        terms = El(50005, "Terms of Service", (260, 210, 420, 234), parent=doc)
        submit = El(50000, "Submit", (100, 260, 200, 296), parent=doc)
        cancel = El(50000, "Cancel", (220, 260, 320, 296), parent=doc)
        doc.children = [name_box, agree, privacy, terms, submit, cancel]
        win.children = [doc]

        backend = UiaBackend(client=FakeUia(None, win), module=FakeUiaModule)
        inspector = WindowInspector(
            backend=backend,
            foreground_info=lambda: (55, "Chrome_WidgetWin_1", "Sign Up - Chrome", "chrome.exe"),
            capture=lambda hwnd, r: png_bytes(300, 200),
            window_rect_of=lambda h: (0, 0, 1200, 800),
            monitors=lambda: [(0, 0, 1920, 1080)],
        )
        snap = inspector.inspect_focused()
        self.assertEqual([b.name for b in snap.clickable_buttons()], ["Submit", "Cancel"])
        self.assertEqual([l.name for l in snap.clickable_links()], ["Privacy Policy", "Terms of Service"])
        self.assertEqual([f.name for f in snap.form_fields()], ["Full Name", "Accept Terms"])

        # Ctrl+Alt+D overview includes form fields, clickable buttons, and links
        overview = snap.fallback_overview()
        self.assertIn("Full Name", overview)
        self.assertIn("Clickable buttons: Submit, Cancel", overview)
        self.assertIn("Clickable links: Privacy Policy, Terms of Service", overview)

        # Ctrl+Alt+L reading the form describes fields AND clickable buttons, plus ordinal button/link lookup
        assistant = WindowAssistant(local_model_getter=lambda: None)
        form_read = assistant.answer_request(snap, "read the form", "en")
        self.assertIn("Full Name", form_read)
        self.assertIn("Accept Terms", form_read)
        self.assertIn("Clickable buttons: Submit, Cancel", form_read)
        self.assertIn("Submit, Cancel", assistant.answer_request(snap, "what buttons are here?", "en"))
        self.assertEqual(assistant.answer_request(snap, "what is the second button?", "en"), "Cancel")
        self.assertIn("Privacy Policy, Terms of Service", assistant.answer_request(snap, "list the links", "en"))
        self.assertEqual(assistant.answer_request(snap, "read the second link", "en"), "Terms of Service")

    def test_ctrl_alt_d_overview_to_ctrl_alt_l_email_and_folder_drilldown(self):
        snap = WindowSnapshot(
            hwnd=501,
            process_name="OUTLOOK.EXE",
            app_name="Microsoft Outlook",
            title="Inbox - Outlook",
            rect=(0, 0, 1600, 900),
            regions=[
                WindowRegion("menu", "top", "Main Menu", ["Home", "View", "Help"]),
                WindowRegion("tree", "left", "Folders", ["Inbox", "Sent", "Drafts"], selected="Inbox"),
                WindowRegion(
                    "list", "center", "Email List",
                    ["Alice: Kickoff", "Bob: Quarterly budget", "Carol: Release notes"],
                ),
                WindowRegion("document", "right", "Reading Pane", []),
            ],
            paragraphs=[
                "Hello team. Please review the budget numbers before Friday.",
                "Let me know if anything is missing.",
            ],
        )
        assistant = WindowAssistant(local_model_getter=lambda: None)
        # 1) Ctrl+Alt+D names the repeatable areas clearly
        overview = assistant.describe_window(snap, language="en")
        self.assertIn("list of emails", overview)
        self.assertIn("list of folders", overview)
        self.assertIn("Inbox is selected", overview)
        self.assertIn("reading pane", overview)

        # 2) Ctrl+Alt+L drills directly into any area described by Ctrl+Alt+D (English & Hebrew + conversational lead-ins)
        self.assertEqual(assistant.answer_request(snap, "read the second email", "en"), "Bob: Quarterly budget")
        self.assertEqual(
            assistant.answer_request(snap, "I want you to read the second email", "en"),
            "Bob: Quarterly budget",
        )
        self.assertEqual(assistant.answer_request(snap, "תקריא את המייל השני", "he"), "Bob: Quarterly budget")
        self.assertEqual(
            assistant.answer_request(snap, "אני רוצה שתקריא לי את המייל השני", "he"),
            "Bob: Quarterly budget",
        )
        self.assertEqual(
            assistant.answer_request(snap, "read the first 2 emails", "en"),
            "Alice: Kickoff, Bob: Quarterly budget",
        )
        self.assertEqual(assistant.answer_request(snap, "read the last email", "en"), "Carol: Release notes")
        self.assertIn("Inbox is selected", assistant.answer_request(snap, "which folder is selected?", "en"))
        self.assertIn("Inbox", assistant.answer_request(snap, "איזו תיקייה נבחרה?", "he"))
        reading_pane = assistant.answer_request(snap, "read the reading pane", "en")
        self.assertIn("Please review the budget numbers before Friday.", reading_pane)
        self.assertIn("Let me know if anything is missing.", reading_pane)

    def test_file_explorer_breadcrumbs_do_not_override_file_list(self):
        snap = WindowSnapshot(
            hwnd=502,
            process_name="explorer.exe",
            app_name="File Explorer",
            title="Specs - File Explorer",
            regions=[
                WindowRegion("list", "top", "Breadcrumbs", ["This PC", "Users", "Shai", "Documents", "Specs"]),
                WindowRegion("list", "center", "Items View", ["design.docx", "notes.txt"]),
            ],
        )
        assistant = WindowAssistant(local_model_getter=lambda: None)
        overview = assistant.describe_window(snap, language="en")
        self.assertIn("Breadcrumbs", overview)
        self.assertIn("list of files", overview)
        # Even though Breadcrumbs has 5 items and Items View has only 2, "second file" picks Items View!
        self.assertEqual(assistant.answer_request(snap, "read the second file", "en"), "notes.txt")
        self.assertEqual(assistant.answer_request(snap, "תקריא את הקובץ הראשון", "he"), "design.docx")

    def test_verbatim_sentence_reading_english_and_hebrew(self):
        snap = WindowSnapshot(
            hwnd=503,
            process_name="Notepad.exe",
            app_name="Notepad",
            title="draft.txt - Notepad",
            paragraphs=[
                "First sentence here. Second sentence has details! Third sentence asks a question?",
                "Fourth sentence closes the document.",
            ],
        )
        assistant = WindowAssistant(local_model_getter=lambda: None)
        self.assertEqual(
            assistant.answer_request(snap, "read the second sentence", "en"),
            "Second sentence has details!",
        )
        self.assertEqual(
            assistant.answer_request(snap, "read the first two sentences", "en"),
            "First sentence here. Second sentence has details!",
        )
        self.assertEqual(
            assistant.answer_request(snap, "תוכל להקריא את המשפט האחרון?", "he"),
            "Fourth sentence closes the document.",
        )
        self.assertEqual(
            assistant.answer_request(snap, "תקריא את המשפט השלישי", "he"),
            "Third sentence asks a question?",
        )
        self.assertIn("4 sentences", assistant.answer_request(snap, "how many sentences are there?", "en"))

    def test_last_overview_passed_to_grounded_qa_and_preserved_across_toggles(self):
        prompts = []
        model = mock.MagicMock()
        model.device = "cuda"

        def fake_raw(media, data, cancelled=None, prompt="", max_tokens=0):
            prompts.append(prompt)
            if "Describe this focused application window" in prompt:
                return "The focused window is Microsoft Outlook. In the center is a list of emails."
            return "The second email is from Bob about the quarterly budget."

        model.describe_raw.side_effect = fake_raw
        snap = WindowSnapshot(
            hwnd=504,
            process_name="OUTLOOK.EXE",
            app_name="Microsoft Outlook",
            title="Inbox - Outlook",
            regions=[WindowRegion("list", "center", "Email List", ["Alice: Kickoff", "Bob: Quarterly budget"])],
            screenshot=png_bytes(400, 250),
        )
        assistant = WindowAssistant(local_model_getter=lambda: model)
        overview = assistant.describe_window(snap, language="en")
        self.assertIn("list of emails", overview)

        # Session resets (Ctrl+Alt+L toggle ON/OFF) preserve the saved Ctrl+Alt+D overview
        assistant.reset_session()
        ans = assistant.answer_request(snap, "summarize the budget discussion mentioned in the emails", "en")
        self.assertIn("quarterly budget", ans)
        self.assertIn("Previous high-level overview given to the user (Ctrl+Alt+D):", prompts[1])
        self.assertIn("In the center is a list of emails.", prompts[1])

    def test_read_only_and_clarification_on_unclear_requests(self):
        snap = WindowSnapshot(
            hwnd=505,
            process_name="Notepad.exe",
            app_name="Notepad",
            title="notes.txt - Notepad",
            paragraphs=["Alpha line."],
        )
        assistant = WindowAssistant(local_model_getter=lambda: None)
        # Unclear requests ask for clarification in the active language
        self.assertEqual(assistant.answer_request(snap, "do that thing over there", "en"), NOTICE_CLARIFY_REQUEST["en"])
        self.assertEqual(assistant.answer_request(snap, "תעשה את הדבר ההוא", "he"), NOTICE_CLARIFY_REQUEST["he"])
        # Asking to describe this window inside Ctrl+Alt+L returns the overview
        self.assertIn("Notepad", assistant.answer_request(snap, "describe this window", "en"))

    def test_ctrl_alt_l_multiple_toggles_1_3_5_work_and_preserve_overview(self):
        svc_test = TestServiceWindowHotkeys()
        listener = mock.MagicMock()
        listener.is_available.return_value = True

        def wait_until_stopped(stop_event, hint_language="en", silence_timeout_s=30.0):
            stop_event.wait(timeout=3.0)
            return ListenResult("stopped")

        listener.listen_once.side_effect = wait_until_stopped
        svc, engine = svc_test.make_service(kb="en", listener=listener)

        # Describe window first (Ctrl+Alt+D), then toggle Ctrl+Alt+L ON/OFF 3 times (1st..6th)
        svc.on_describe_window_pressed()
        saved = svc.window_assistant._last_overview
        self.assertIsNotNone(saved)
        for cycle in range(3):
            svc.on_voice_listen_pressed()  # odd press -> ON
            self.assertTrue(svc.is_listening(), f"cycle {cycle} odd press should enable listening")
            svc.on_voice_listen_pressed()  # even press -> OFF
            svc._listen_thread.join(timeout=3.0)
            self.assertFalse(svc.is_listening(), f"cycle {cycle} even press should stop listening")
            self.assertEqual(svc.window_assistant._last_overview, saved)


class TestBrowserLinkNavigator(unittest.TestCase):
    def test_is_browser_process_and_is_click_yes(self):
        self.assertEqual(LINK_CONFIRM_LISTEN_SECONDS, 1.0)
        for proc in ("chrome.exe", "msedge.exe", "FIREFOX.EXE", "brave.exe", "opera.exe"):
            self.assertTrue(is_browser_process(proc))
        for proc in ("notepad.exe", "OUTLOOK.EXE", "explorer.exe", "code.exe", ""):
            self.assertFalse(is_browser_process(proc))

        self.assertTrue(is_valid_link_uri("https://example.com/page"))
        self.assertTrue(is_valid_link_uri("http://localhost:8080/docs"))
        self.assertTrue(is_valid_link_uri("mailto:user@example.com"))
        self.assertFalse(is_valid_link_uri(""))
        self.assertFalse(is_valid_link_uri("#top-bar"))
        self.assertFalse(is_valid_link_uri("javascript:void(0)"))

        self.assertTrue(is_click_yes("Yes.", "en"))
        self.assertTrue(is_click_yes("Yes, yes.", "en"))
        self.assertTrue(is_click_yes("Yes, yes, yes.", "en"))
        self.assertTrue(is_click_yes("Yes. Yes!", "en"))
        self.assertTrue(is_click_yes("Yeah.", "en"))
        self.assertTrue(is_click_yes("yes please", "en"))
        self.assertFalse(is_click_yes("no", "en"))
        self.assertFalse(is_click_yes("no, not yes", "en"))
        self.assertFalse(is_click_yes("next", "en"))
        self.assertFalse(is_click_yes("כן", "en"))  # English keyboard requires English yes

        self.assertTrue(is_click_yes("כן.", "he"))
        self.assertTrue(is_click_yes("כן, כן.", "he"))
        self.assertTrue(is_click_yes("כן בבקשה", "he"))
        self.assertFalse(is_click_yes("לא", "he"))
        self.assertFalse(is_click_yes("לא כן", "he"))
        self.assertFalse(is_click_yes("הבא", "he"))
        self.assertFalse(is_click_yes("yes", "he"))  # Hebrew keyboard requires Hebrew כן

    def test_inspect_browser_links_extracts_visible_enabled_links_and_rejects_non_browser(self):
        # 1) Non-browser window returns is_browser=False
        win_np = El(50032, "notes.txt - Notepad", (0, 0, 1000, 700), hwnd=80)
        inspector_np = WindowInspector(
            backend=UiaBackend(client=FakeUia(None, win_np), module=FakeUiaModule),
            foreground_info=lambda: (80, "Notepad", "notes.txt - Notepad", "notepad.exe"),
            window_rect_of=lambda h: (0, 0, 1000, 700),
            monitors=lambda: [(0, 0, 1920, 1080)],
        )
        res_np = inspector_np.inspect_browser_links()
        self.assertIsNotNone(res_np)
        self.assertFalse(res_np.is_browser)
        self.assertEqual(res_np.links, [])

        # 2) Chrome window extracts ONLY visible URI-backed links, skipping offscreen, hidden, non-URI, and skip-links
        class FakeLegacyHidden:
            def __init__(self, value, state):
                self.CurrentValue = value
                self.CurrentState = state

        win = El(50032, "Docs - Google Chrome", (0, 0, 1200, 900), hwnd=81)
        doc = El(50030, "Docs", (0, 80, 1200, 880), parent=win, patterns={10002: FakeValuePattern("https://example.com/docs")})
        l_skip1 = El(50005, "Top Bar", (60, 435, 166, 470), parent=doc, patterns={10002: FakeValuePattern("https://example.com/docs#top-bar")})
        l_skip2 = El(50005, "Sidebar", (60, 483, 166, 518), parent=doc, patterns={10002: FakeValuePattern("https://example.com/docs#sidebar")})
        l_skip3 = El(50005, "Main Content", (60, 531, 241, 566), parent=doc, patterns={10002: FakeValuePattern("https://example.com/docs#main")})
        l_no_uri = El(50005, "No URI Widget", (50, 90, 140, 114), parent=doc)
        l_js = El(50005, "JS Action", (150, 90, 240, 114), parent=doc, patterns={10002: FakeValuePattern("javascript:void(0)")})
        l_invis = El(50005, "Hidden Link", (250, 90, 340, 114), parent=doc, patterns={10018: FakeLegacyHidden("https://example.com/hidden", 0x8000)})
        l1 = El(50005, "Home", (50, 120, 140, 144), parent=doc, patterns={10002: FakeValuePattern("https://example.com/home")})
        l2 = El(50005, "Pricing", (160, 120, 260, 144), parent=doc, patterns={10002: FakeValuePattern("https://example.com/pricing")})
        l_off = El(50005, "Hidden Footer", (50, 1200, 200, 1224), parent=doc, offscreen=True, patterns={10002: FakeValuePattern("https://example.com/footer")})
        l_empty = El(50005, "", (280, 120, 320, 144), parent=doc, patterns={10002: FakeValuePattern("https://example.com/empty")})
        l3 = El(50005, "Contact Us", (340, 120, 460, 144), parent=doc, patterns={10002: FakeValuePattern("https://example.com/contact")})
        doc.children = [l_skip1, l_skip2, l_skip3, l_no_uri, l_js, l_invis, l1, l2, l_off, l_empty, l3]
        win.children = [doc]

        inspector_br = WindowInspector(
            backend=UiaBackend(client=FakeUia(None, win), module=FakeUiaModule),
            foreground_info=lambda: (81, "Chrome_WidgetWin_1", "Docs - Google Chrome", "chrome.exe"),
            window_rect_of=lambda h: (0, 0, 1200, 900),
            monitors=lambda: [(0, 0, 1920, 1080)],
        )
        res_br = inspector_br.inspect_browser_links()
        self.assertIsNotNone(res_br)
        self.assertTrue(res_br.is_browser)
        self.assertEqual([l.name for l in res_br.links], ["Home", "Pricing", "Contact Us"])
        self.assertEqual([l.value for l in res_br.links], [
            "https://example.com/home",
            "https://example.com/pricing",
            "https://example.com/contact",
        ])

    def _make_link_service(self, kb, browser_res, listen_side_effect, clicked_log):
        engine = mock.MagicMock()
        engine.is_speaking.return_value = False
        engine.is_paused.return_value = False
        engine.has_hebrew_voice.return_value = True
        engine.is_hebrew.side_effect = lambda t: any("\u0590" <= c <= "\u05ff" for c in (t or ""))
        spoken = []
        engine.speak.side_effect = lambda t, **kw: spoken.append(t)
        capturer = mock.MagicMock()
        capturer.has_speakable_content.side_effect = lambda t: bool(t) and any(c.isalnum() for c in t)
        inspector = mock.MagicMock()
        inspector.inspect_browser_links.return_value = browser_res
        listener = mock.MagicMock()
        listener.is_available.return_value = True
        listener.listen_once.side_effect = listen_side_effect
        svc = ReadAloudService(
            engine=engine,
            capturer=capturer,
            hotkey_mgr=mock.MagicMock(),
            feedback_beeps=False,
            keyboard_language_fn=lambda: kb,
            window_inspector=inspector,
            window_assistant=WindowAssistant(local_model_getter=lambda: None),
            voice_listener=listener,
            click_link_fn=lambda hwnd, link: clicked_log.append((hwnd, link.name, link.rect)) or True,
        )
        return svc, engine, spoken

    def test_ctrl_alt_n_walks_links_english_waits_2s_and_clicks_on_yes(self):
        links = [
            WindowControl("link", "About", "top", (100, 100, 200, 124)),
            WindowControl("link", "Pricing", "top", (220, 100, 320, 124)),
            WindowControl("link", "Download", "top", (340, 100, 440, 124)),
            WindowControl("link", "Support", "top", (460, 100, 560, 124)),
        ]
        res = BrowserLinksResult(hwnd=900, process_name="chrome.exe", app_name="Google Chrome", is_browser=True, links=links)
        clicked = []
        seen_kwargs = []
        replies = [
            ListenResult("timeout"),                    # link 1: silence for 2s -> continue
            ListenResult("speech", text="no", language="en"),  # link 2: something else -> continue
            ListenResult("speech", text="Yes.", language="en"),  # link 3: yes -> stop & click!
        ]

        def fake_listen(stop_event, hint_language="en", silence_timeout_s=2.0,
                        on_speech_end=None, on_transcribe_empty=None,
                        force_language=False, min_speech_s=None, end_silence_s=None):
            seen_kwargs.append((hint_language, silence_timeout_s, force_language))
            return replies.pop(0)

        svc, engine, spoken = self._make_link_service("en", res, fake_listen, clicked)
        svc.on_navigate_links_pressed()
        svc._link_nav_thread.join(timeout=3.0)

        self.assertFalse(svc.is_navigating_links())
        self.assertEqual(
            spoken,
            [
                f"About. {PROMPT_CLICK_LINK['en']}",
                f"Pricing. {PROMPT_CLICK_LINK['en']}",
                f"Download. {PROMPT_CLICK_LINK['en']}",
            ],
        )
        # Stopped after link 3 ("Support" was NOT read) and clicked link 3!
        self.assertEqual(clicked, [(900, "Download", (340, 100, 440, 124))])
        self.assertEqual(seen_kwargs, [("en", LINK_CONFIRM_LISTEN_SECONDS, True)] * 3)
        engine.say_notice.assert_not_called()

    def test_ctrl_alt_n_walks_links_hebrew_prompt_and_clicks_on_ken(self):
        links = [
            WindowControl("link", "חדשות", "top", (100, 150, 200, 174)),
            WindowControl("link", "ספורט", "top", (220, 150, 320, 174)),
        ]
        res = BrowserLinksResult(hwnd=901, process_name="msedge.exe", app_name="Microsoft Edge", is_browser=True, links=links)
        clicked = []
        seen_kwargs = []

        def fake_listen(stop_event, hint_language="he", silence_timeout_s=2.0,
                        on_speech_end=None, on_transcribe_empty=None,
                        force_language=False, min_speech_s=None, end_silence_s=None):
            seen_kwargs.append((hint_language, silence_timeout_s, force_language))
            return ListenResult("speech", text="כן.", language="he")

        svc, engine, spoken = self._make_link_service("he", res, fake_listen, clicked)
        svc.on_navigate_links_pressed()
        svc._link_nav_thread.join(timeout=3.0)

        self.assertEqual(spoken, [f"חדשות. {PROMPT_CLICK_LINK['he']}"])
        self.assertEqual(clicked, [(901, "חדשות", (100, 150, 200, 174))])
        self.assertEqual(seen_kwargs, [("he", LINK_CONFIRM_LISTEN_SECONDS, True)])

    def test_ctrl_alt_n_non_browser_empty_browser_and_end_of_list_notices(self):
        # 1) Non-browser -> announces NOTICE_NOT_A_BROWSER
        res_np = BrowserLinksResult(hwnd=902, process_name="notepad.exe", app_name="Notepad", is_browser=False, links=[])
        svc_np, engine_np, _ = self._make_link_service("en", res_np, lambda *a, **kw: ListenResult("timeout"), [])
        svc_np.on_navigate_links_pressed()
        engine_np.say_notice.assert_called_once_with(NOTICE_NOT_A_BROWSER["en"])
        self.assertFalse(svc_np.is_navigating_links())

        # 2) Browser with no links -> announces NOTICE_NO_BROWSER_LINKS
        res_empty = BrowserLinksResult(hwnd=903, process_name="chrome.exe", app_name="Google Chrome", is_browser=True, links=[])
        svc_empty, engine_empty, _ = self._make_link_service("he", res_empty, lambda *a, **kw: ListenResult("timeout"), [])
        svc_empty.on_navigate_links_pressed()
        engine_empty.say_notice.assert_called_once_with(NOTICE_NO_BROWSER_LINKS["he"])

        # 3) Reaching the end of the list without saying yes -> announces NOTICE_NO_MORE_LINKS
        links = [WindowControl("link", "Only Link", "top", (10, 10, 90, 30))]
        res_one = BrowserLinksResult(hwnd=904, process_name="chrome.exe", app_name="Google Chrome", is_browser=True, links=links)
        clicked = []
        svc_one, engine_one, spoken = self._make_link_service("en", res_one, lambda *a, **kw: ListenResult("timeout"), clicked)
        svc_one.on_navigate_links_pressed()
        svc_one._link_nav_thread.join(timeout=3.0)
        self.assertEqual(spoken, [f"Only Link. {PROMPT_CLICK_LINK['en']}"])
        self.assertEqual(clicked, [])
        engine_one.say_notice.assert_called_once_with(NOTICE_NO_MORE_LINKS["en"])

    def test_ctrl_alt_n_second_press_stops_navigation(self):
        links = [
            WindowControl("link", "First", "top", (10, 10, 90, 30)),
            WindowControl("link", "Second", "top", (100, 10, 190, 30)),
        ]
        res = BrowserLinksResult(hwnd=905, process_name="chrome.exe", app_name="Google Chrome", is_browser=True, links=links)
        entered = threading.Event()
        clicked = []

        def wait_stop(stop_event, **kw):
            entered.set()
            stop_event.wait(timeout=3.0)
            return ListenResult("stopped")

        svc, engine, spoken = self._make_link_service("en", res, wait_stop, clicked)
        svc.on_navigate_links_pressed()
        self.assertTrue(entered.wait(timeout=3.0))
        self.assertTrue(svc.is_navigating_links())
        # Second Ctrl+Alt+N stops navigation immediately
        svc.on_navigate_links_pressed()
        svc._link_nav_thread.join(timeout=3.0)
        self.assertFalse(svc.is_navigating_links())
        self.assertEqual(clicked, [])
        self.assertEqual(len(spoken), 1)

    def test_ctrl_alt_n_keyboard_confirm_y_and_hebrew_kaf(self):
        links = [
            WindowControl("link", "First Link", "top", (10, 10, 110, 34), value="https://example.com/1"),
            WindowControl("link", "Second Link", "top", (120, 10, 220, 34), value="https://example.com/2"),
        ]
        # 1) English keyboard: pressing 'y'/'Y' immediately clicks the current link
        res_en = BrowserLinksResult(hwnd=910, process_name="chrome.exe", app_name="Google Chrome", is_browser=True, links=links)
        clicked_en = []
        entered_en = threading.Event()

        def wait_key_en(stop_event, **kw):
            entered_en.set()
            stop_event.wait(timeout=3.0)
            return ListenResult("stopped")

        svc_en, _, spoken_en = self._make_link_service("en", res_en, wait_key_en, clicked_en)
        svc_en.on_navigate_links_pressed()
        self.assertTrue(entered_en.wait(timeout=3.0))
        svc_en.on_link_confirm_yes_pressed()
        svc_en._link_nav_thread.join(timeout=3.0)
        self.assertFalse(svc_en.is_navigating_links())
        self.assertEqual(clicked_en, [(910, "First Link", (10, 10, 110, 34))])
        self.assertEqual(len(spoken_en), 1)

        # 2) Hebrew keyboard: pressing 'כ' immediately clicks the current link
        res_he = BrowserLinksResult(hwnd=911, process_name="msedge.exe", app_name="Microsoft Edge", is_browser=True, links=links)
        clicked_he = []
        entered_he = threading.Event()

        def wait_key_he(stop_event, **kw):
            entered_he.set()
            stop_event.wait(timeout=3.0)
            return ListenResult("stopped")

        svc_he, _, spoken_he = self._make_link_service("he", res_he, wait_key_he, clicked_he)
        svc_he.on_navigate_links_pressed()
        self.assertTrue(entered_he.wait(timeout=3.0))
        svc_he.on_link_confirm_he_key_pressed()
        svc_he._link_nav_thread.join(timeout=3.0)
        self.assertFalse(svc_he.is_navigating_links())
        self.assertEqual(clicked_he, [(911, "First Link", (10, 10, 110, 34))])
        self.assertEqual(len(spoken_he), 1)

    def test_ctrl_alt_n_left_and_right_arrows_navigate_links_and_click_last_read(self):
        links = [
            WindowControl("link", "About", "top", (10, 10, 100, 34), value="https://example.com/about"),
            WindowControl("link", "Pricing", "top", (110, 10, 200, 34), value="https://example.com/pricing"),
            WindowControl("link", "Download", "top", (210, 10, 300, 34), value="https://example.com/download"),
        ]
        res = BrowserLinksResult(hwnd=912, process_name="chrome.exe", app_name="Google Chrome", is_browser=True, links=links)
        clicked = []
        step_gates = [threading.Event() for _ in range(4)]
        call_num = [0]

        def scripted_listen(stop_event, **kw):
            idx = call_num[0]
            call_num[0] += 1
            if idx < len(step_gates):
                step_gates[idx].set()
            if idx == 0:
                # Step 0 (About): wait for Ctrl+Alt+Right -> jumps to Pricing
                stop_event.wait(timeout=3.0)
                return ListenResult("stopped")
            if idx == 1:
                # Step 1 (Pricing): wait for Ctrl+Alt+Right -> jumps to Download
                stop_event.wait(timeout=3.0)
                return ListenResult("stopped")
            if idx == 2:
                # Step 2 (Download): wait for Ctrl+Alt+Left -> re-reads Pricing!
                stop_event.wait(timeout=3.0)
                return ListenResult("stopped")
            # Step 3 (Pricing re-read): user says "Yes." -> clicks Pricing!
            return ListenResult("speech", text="Yes.", language="en")

        svc, _, spoken = self._make_link_service("en", res, scripted_listen, clicked)
        svc.on_navigate_links_pressed()
        self.assertTrue(step_gates[0].wait(timeout=3.0))
        svc.on_skip_forward_pressed()   # About -> Pricing
        self.assertTrue(step_gates[1].wait(timeout=3.0))
        svc.on_skip_forward_pressed()   # Pricing -> Download
        self.assertTrue(step_gates[2].wait(timeout=3.0))
        svc.on_skip_backward_pressed()  # Download -> back to Pricing!
        svc._link_nav_thread.join(timeout=3.0)

        self.assertEqual(
            spoken,
            [
                f"About. {PROMPT_CLICK_LINK['en']}",
                f"Pricing. {PROMPT_CLICK_LINK['en']}",
                f"Download. {PROMPT_CLICK_LINK['en']}",
                f"Pricing. {PROMPT_CLICK_LINK['en']}",
            ],
        )
        # Clicked Pricing (the link associated with the last read sentence)!
        self.assertEqual(clicked, [(912, "Pricing", (110, 10, 200, 34))])

    def test_selected_text_cache_clears_after_idle_delay(self):
        engine = mock.MagicMock()
        engine.is_speaking.return_value = False
        engine.is_paused.return_value = False
        engine.has_hebrew_voice.return_value = True
        engine.is_hebrew.return_value = False
        capturer = mock.MagicMock()
        capturer.has_speakable_content.side_effect = lambda t: bool(t) and any(c.isalnum() for c in t)
        capturer.get_selected_text.return_value = "Comprehensive"
        svc = ReadAloudService(
            engine=engine,
            capturer=capturer,
            hotkey_mgr=mock.MagicMock(),
            feedback_beeps=False,
            doc_clear_delay=0.12,
        )
        svc.on_hotkey_pressed()
        self.assertIsNotNone(svc.get_current_doc())
        self.assertTrue(svc.is_navigation_hooked())

        # After speech finishes + doc_clear_delay, cache is cleared and navigation is released
        time.sleep(0.28)
        self.assertIsNone(svc.get_current_doc())
        self.assertFalse(svc.is_navigation_hooked())

        # Pressing Ctrl+Alt+R with nothing selected does NOT re-read stale "Comprehensive"
        capturer.get_selected_text.return_value = ""
        engine.seek_and_play.reset_mock()
        svc.on_hotkey_pressed()
        engine.seek_and_play.assert_not_called()

    def test_ctrl_alt_n_with_selected_text_lists_only_links_in_selection(self):
        page_text = "HeaderLink intro text MiddleOne and MiddleTwo trailing FooterLink"
        l_head = El(50005, "HeaderLink", (50, 90, 150, 114), start=0, end=10,
                    patterns={10002: FakeValuePattern("https://example.com/header")})
        l_mid1 = El(50005, "MiddleOne", (50, 150, 150, 174), start=22, end=31,
                    patterns={10002: FakeValuePattern("https://example.com/mid1")})
        l_mid2 = El(50005, "MiddleTwo", (170, 150, 270, 174), start=36, end=45,
                    patterns={10002: FakeValuePattern("https://example.com/mid2")})
        l_foot = El(50005, "FooterLink", (50, 220, 150, 244), start=55, end=65,
                    patterns={10002: FakeValuePattern("https://example.com/footer")})

        # 1) Text selected spanning only MiddleOne and MiddleTwo -> returns ONLY those 2 links!
        win = El(50032, "Page - Google Chrome", (0, 0, 1200, 900), hwnd=95)
        doc = FakeDoc(page_text, [l_head, l_mid1, l_mid2, l_foot], sel=(20, 48), hwnd=95, parent=win)
        doc.patterns[10002] = FakeValuePattern("https://example.com/page")
        win.children = [doc]
        inspector = WindowInspector(
            backend=UiaBackend(client=FakeUia(doc, win), module=FakeUiaModule),
            foreground_info=lambda: (95, "Chrome_WidgetWin_1", "Page - Google Chrome", "chrome.exe"),
            window_rect_of=lambda h: (0, 0, 1200, 900),
            monitors=lambda: [(0, 0, 1920, 1080)],
        )
        res = inspector.inspect_browser_links()
        self.assertTrue(res.is_browser)
        self.assertTrue(res.from_selection)
        self.assertEqual([l.name for l in res.links], ["MiddleOne", "MiddleTwo"])

        # 2) Selected plain text with NO links -> returns empty list (does NOT list whole page!)
        doc_no_links = FakeDoc(page_text, [l_head, l_mid1, l_mid2, l_foot], sel=(11, 21), hwnd=95, parent=win)
        doc_no_links.patterns[10002] = FakeValuePattern("https://example.com/page")
        win.children = [doc_no_links]
        inspector_empty = WindowInspector(
            backend=UiaBackend(client=FakeUia(doc_no_links, win), module=FakeUiaModule),
            foreground_info=lambda: (95, "Chrome_WidgetWin_1", "Page - Google Chrome", "chrome.exe"),
            window_rect_of=lambda h: (0, 0, 1200, 900),
            monitors=lambda: [(0, 0, 1920, 1080)],
        )
        res_empty = inspector_empty.inspect_browser_links()
        self.assertTrue(res_empty.from_selection)
        self.assertEqual(res_empty.links, [])

        # Service announces NOTICE_NO_SELECTION_LINKS instead of falling back to whole page
        svc, engine, _ = self._make_link_service("en", res_empty, lambda *a, **kw: ListenResult("timeout"), [])
        svc.on_navigate_links_pressed()
        engine.say_notice.assert_called_once_with(NOTICE_NO_SELECTION_LINKS["en"])
        self.assertFalse(svc.is_navigating_links())

        # 3) No selection -> returns all 4 visible URI links on the page
        doc_all = FakeDoc(page_text, [l_head, l_mid1, l_mid2, l_foot], sel=None, hwnd=95, parent=win)
        doc_all.patterns[10002] = FakeValuePattern("https://example.com/page")
        win.children = [doc_all]
        inspector_all = WindowInspector(
            backend=UiaBackend(client=FakeUia(doc_all, win), module=FakeUiaModule),
            foreground_info=lambda: (95, "Chrome_WidgetWin_1", "Page - Google Chrome", "chrome.exe"),
            window_rect_of=lambda h: (0, 0, 1200, 900),
            monitors=lambda: [(0, 0, 1920, 1080)],
        )
        res_all = inspector_all.inspect_browser_links()
        self.assertFalse(res_all.from_selection)
        self.assertEqual([l.name for l in res_all.links], ["HeaderLink", "MiddleOne", "MiddleTwo", "FooterLink"])

    def test_pointer_on_link_reads_text_only_with_ctrl_alt_r_and_targets_link_with_ctrl_alt_n(self):
        # 1) Ctrl+Alt+R hovering a link (with a ValuePattern URL) reads ONLY the visible text, never the URL
        win = El(50032, "Insert a table of contents - Google Chrome", (0, 0, 1200, 900), hwnd=96)
        doc = El(50030, "Word Training", (0, 80, 1200, 880), parent=win,
                 patterns={10002: FakeValuePattern("https://support.microsoft.com/en-us/word/training/insert-a-table-of-contents")})
        l_share = El(50005, "Share & coauthor in Word", (50, 120, 260, 144), parent=doc,
                     patterns={10002: FakeValuePattern("https://support.microsoft.com/en-us/word/share")})
        l_save = El(50005, "Save & print", (50, 420, 200, 444), parent=doc,
                    patterns={10002: FakeValuePattern("https://support.microsoft.com/en-us/word/save-and-print")})
        span_save = El(50020, "Save & print", (50, 420, 200, 444), parent=l_save)
        l_save.children = [span_save]
        doc.children = [l_share, l_save]
        win.children = [doc]

        backend_hit = UiaBackend(client=FakeUia(doc, win, hit=span_save), module=FakeUiaModule)
        # Ctrl+Alt+R unselectable_text_at -> reads ONLY "Save & print", NEVER the https:// URL!
        pointer_text = backend_hit.unselectable_text_at(100, 430, cursor_is_ibeam=False)
        self.assertEqual(pointer_text, "Save & print")
        self.assertNotIn("http", pointer_text.lower())

        # 2) Ctrl+Alt+N hovering "Save & print" (nothing selected) targets ONLY "Save & print"
        inspector_ptr = WindowInspector(
            backend=backend_hit,
            foreground_info=lambda: (96, "Chrome_WidgetWin_1", "Word Training - Google Chrome", "chrome.exe"),
            window_rect_of=lambda h: (0, 0, 1200, 900),
            monitors=lambda: [(0, 0, 1920, 1080)],
            cursor_pos_fn=lambda: (100, 430),
        )
        res_ptr = inspector_ptr.inspect_browser_links()
        self.assertTrue(res_ptr.is_browser)
        self.assertFalse(res_ptr.from_selection)
        self.assertTrue(res_ptr.from_pointer)
        self.assertEqual([l.name for l in res_ptr.links], ["Save & print"])

        # Confirming clicks "Save & print" and speaks ONLY "Save & print. Do you want me to click it?"
        clicked = []
        svc, _, spoken = self._make_link_service(
            "en", res_ptr, lambda *a, **kw: ListenResult("speech", text="Yes.", language="en"), clicked
        )
        svc.on_navigate_links_pressed()
        svc._link_nav_thread.join(timeout=3.0)
        self.assertEqual(spoken, [f"Save & print. {PROMPT_CLICK_LINK['en']}"])
        self.assertEqual(clicked, [(96, "Save & print", (50, 420, 200, 444))])

        # 3) Pointer on empty space (not over any link) falls back to listing all links on the page
        inspector_bg = WindowInspector(
            backend=UiaBackend(client=FakeUia(doc, win, hit=doc), module=FakeUiaModule),
            foreground_info=lambda: (96, "Chrome_WidgetWin_1", "Word Training - Google Chrome", "chrome.exe"),
            window_rect_of=lambda h: (0, 0, 1200, 900),
            monitors=lambda: [(0, 0, 1920, 1080)],
            cursor_pos_fn=lambda: (900, 600),
        )
        res_bg = inspector_bg.inspect_browser_links()
        self.assertFalse(res_bg.from_pointer)
        self.assertEqual([l.name for l in res_bg.links], ["Share & coauthor in Word", "Save & print"])

    def test_ctrl_alt_l_voice_back_and_forward_in_browser_only(self):
        nav_events = []
        browser_snap = WindowSnapshot(
            hwnd=970,
            process_name="chrome.exe",
            app_name="Google Chrome",
            title="Docs - Google Chrome",
            paragraphs=["Page content."],
        )
        replies = [
            ListenResult("speech", text="back", language="en"),
            ListenResult("speech", text="forward", language="en"),
            ListenResult("speech", text="אחורה", language="he"),
            ListenResult("speech", text="קדימה", language="he"),
            ListenResult("speech", text="אחורה,", language="he"),
            ListenResult("speech", text="קדימה בבקשה!", language="he"),
            ListenResult("speech", text="תחזור אחורה.", language="he"),
            ListenResult("speech", text="לעמוד הבא", language="he"),
            ListenResult("stopped"),
        ]
        listener = mock.MagicMock()
        listener.is_available.return_value = True
        listener.listen_once.side_effect = lambda stop_event, **kw: replies.pop(0) if replies else ListenResult("stopped")
        engine = mock.MagicMock()
        engine.is_speaking.return_value = False
        engine.is_paused.return_value = False
        engine.has_hebrew_voice.return_value = True
        inspector = mock.MagicMock()
        inspector.inspect_focused.return_value = browser_snap
        svc = ReadAloudService(
            engine=engine,
            capturer=mock.MagicMock(),
            hotkey_mgr=mock.MagicMock(),
            feedback_beeps=False,
            keyboard_language_fn=lambda: "en",
            window_inspector=inspector,
            window_assistant=WindowAssistant(local_model_getter=lambda: None),
            voice_listener=listener,
            browser_nav_fn=lambda hwnd, direction: nav_events.append((hwnd, direction)) or True,
        )
        svc.on_voice_listen_pressed()
        svc._listen_thread.join(timeout=3.0)
        self.assertEqual(
            nav_events,
            [
                (970, "back"),
                (970, "forward"),
                (970, "back"),
                (970, "forward"),
                (970, "back"),
                (970, "forward"),
                (970, "back"),
                (970, "forward"),
            ],
        )
        self.assertIn(mock.call(NOTICE_BROWSER_BACK["en"]), engine.say_notice.call_args_list)
        self.assertIn(mock.call(NOTICE_BROWSER_FORWARD["en"]), engine.say_notice.call_args_list)
        self.assertIn(mock.call(NOTICE_BROWSER_BACK["he"]), engine.say_notice.call_args_list)
        self.assertIn(mock.call(NOTICE_BROWSER_FORWARD["he"]), engine.say_notice.call_args_list)

        # Hebrew keyboard mode in browser: saying אחורה / קדימה triggers Back / Forward with Hebrew notices
        nav_events_he = []
        replies_he = [
            ListenResult("speech", text="אחורה.", language="he"),
            ListenResult("speech", text="קדימה.", language="he"),
            ListenResult("stopped"),
        ]
        listener_he = mock.MagicMock()
        listener_he.is_available.return_value = True
        listener_he.listen_once.side_effect = lambda stop_event, **kw: replies_he.pop(0) if replies_he else ListenResult("stopped")
        engine_he = mock.MagicMock()
        engine_he.is_speaking.return_value = False
        engine_he.is_paused.return_value = False
        engine_he.has_hebrew_voice.return_value = True
        svc_he = ReadAloudService(
            engine=engine_he,
            capturer=mock.MagicMock(),
            hotkey_mgr=mock.MagicMock(),
            feedback_beeps=False,
            keyboard_language_fn=lambda: "he",
            window_inspector=inspector,
            window_assistant=WindowAssistant(local_model_getter=lambda: None),
            voice_listener=listener_he,
            browser_nav_fn=lambda hwnd, direction: nav_events_he.append((hwnd, direction)) or True,
        )
        svc_he.on_voice_listen_pressed()
        svc_he._listen_thread.join(timeout=3.0)
        self.assertEqual(nav_events_he, [(970, "back"), (970, "forward")])
        self.assertIn(mock.call(NOTICE_BROWSER_BACK["he"]), engine_he.say_notice.call_args_list)
        self.assertIn(mock.call(NOTICE_BROWSER_FORWARD["he"]), engine_he.say_notice.call_args_list)

        # In a non-browser window (Notepad), saying "back" does NOT trigger browser_nav_fn
        nav_events_np = []
        np_snap = WindowSnapshot(hwnd=971, process_name="notepad.exe", app_name="Notepad", title="a.txt", paragraphs=["Hi."])
        replies_np = [ListenResult("speech", text="back", language="en"), ListenResult("stopped")]
        listener_np = mock.MagicMock()
        listener_np.is_available.return_value = True
        listener_np.listen_once.side_effect = lambda stop_event, **kw: replies_np.pop(0) if replies_np else ListenResult("stopped")
        inspector_np = mock.MagicMock()
        inspector_np.inspect_focused.return_value = np_snap
        svc_np = ReadAloudService(
            engine=mock.MagicMock(is_speaking=mock.MagicMock(return_value=False), is_paused=mock.MagicMock(return_value=False)),
            capturer=mock.MagicMock(),
            hotkey_mgr=mock.MagicMock(),
            feedback_beeps=False,
            keyboard_language_fn=lambda: "en",
            window_inspector=inspector_np,
            window_assistant=WindowAssistant(local_model_getter=lambda: None),
            voice_listener=listener_np,
            browser_nav_fn=lambda hwnd, direction: nav_events_np.append((hwnd, direction)) or True,
        )
        svc_np.on_voice_listen_pressed()
        svc_np._listen_thread.join(timeout=3.0)
        self.assertEqual(nav_events_np, [])

    def test_ctrl_alt_left_and_right_trigger_browser_back_forward_when_nothing_selected(self):
        # 1) WindowInspector.browser_navigation_context detects browser + selection state accurately
        win = El(50032, "Page - Google Chrome", (0, 0, 1200, 900), hwnd=980)
        doc_no_sel = FakeDoc("Some page text", [], sel=None, hwnd=980, parent=win)
        win.children = [doc_no_sel]
        insp_no_sel = WindowInspector(
            backend=UiaBackend(client=FakeUia(doc_no_sel, win), module=FakeUiaModule),
            foreground_info=lambda: (980, "Chrome_WidgetWin_1", "Page - Google Chrome", "chrome.exe"),
        )
        self.assertEqual(insp_no_sel.browser_navigation_context(), (980, True, False))

        win_sel = El(50032, "Page - Google Chrome", (0, 0, 1200, 900), hwnd=980)
        doc_with_sel = FakeDoc("Some page text", [], sel=(0, 4), hwnd=980, parent=win_sel)
        win_sel.children = [doc_with_sel]
        insp_with_sel = WindowInspector(
            backend=UiaBackend(client=FakeUia(doc_with_sel, win_sel), module=FakeUiaModule),
            foreground_info=lambda: (980, "Chrome_WidgetWin_1", "Page - Google Chrome", "chrome.exe"),
        )
        self.assertEqual(insp_with_sel.browser_navigation_context(), (980, True, True))

        insp_np = WindowInspector(
            backend=UiaBackend(client=FakeUia(doc_no_sel, win), module=FakeUiaModule),
            foreground_info=lambda: (981, "Notepad", "a.txt - Notepad", "notepad.exe"),
        )
        self.assertEqual(insp_np.browser_navigation_context(), (981, False, False))

        # 2) ReadAloudService Ctrl+Alt+Left -> Go Back, Ctrl+Alt+Right -> Go Forward when nothing selected
        nav_events = []
        svc = ReadAloudService(
            engine=mock.MagicMock(is_speaking=mock.MagicMock(return_value=False), is_paused=mock.MagicMock(return_value=False)),
            capturer=mock.MagicMock(),
            hotkey_mgr=mock.MagicMock(),
            feedback_beeps=False,
            window_inspector=insp_no_sel,
            browser_nav_fn=lambda hwnd, direction: nav_events.append((hwnd, direction)) or True,
        )
        svc.on_skip_backward_pressed()
        svc.on_skip_forward_pressed()
        self.assertEqual(nav_events, [(980, "back"), (980, "forward")])

        # 3) When text IS selected in the browser, Ctrl+Alt+Left/Right does NOT navigate browser history
        nav_events_sel = []
        svc_sel = ReadAloudService(
            engine=mock.MagicMock(is_speaking=mock.MagicMock(return_value=False), is_paused=mock.MagicMock(return_value=False)),
            capturer=mock.MagicMock(),
            hotkey_mgr=mock.MagicMock(),
            feedback_beeps=False,
            window_inspector=insp_with_sel,
            browser_nav_fn=lambda hwnd, direction: nav_events_sel.append((hwnd, direction)) or True,
        )
        svc_sel.on_skip_backward_pressed()
        svc_sel.on_skip_forward_pressed()
        self.assertEqual(nav_events_sel, [])


class TestVoiceComponentManifest(unittest.TestCase):
    def test_voice_commands_component_is_pinned(self):
        m = load_manifest()
        c = m["components"]["voice-commands"]
        self.assertFalse(c["default"])
        self.assertEqual(c["models"], ["whisper-large-v3-turbo-ct2int8"])
        model = m["models"]["whisper-large-v3-turbo-ct2int8"]
        self.assertEqual(model["repo"], "Zoont/faster-whisper-large-v3-turbo-int8-ct2")
        for f in model["files"]:
            self.assertRegex(f["sha256"], r"^[0-9a-f]{64}$")
            self.assertGreater(f["size"], 0)


if __name__ == "__main__":
    unittest.main()
