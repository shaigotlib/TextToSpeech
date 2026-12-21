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
from src.read_aloud_service import ReadAloudService
from src.screen_images import ScreenImage, UiaBackend
from src.voice_listener import (
    ListenResult,
    VoiceListener,
    _bytes_to_unicode,
    decode_whisper_tokens,
    log_mel_spectrogram,
    slaney_mel_filters,
)
from src.window_actions import WindowActionExecutor, is_risky_action, match_open_with_app
from src.window_assistant import (
    NOTICE_ACTION_CANCELLED,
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
    WindowControl,
    WindowImage,
    WindowInspector,
    WindowRegion,
    WindowSnapshot,
    friendly_app_name,
    spatial_position,
    split_paragraphs,
)
from tests.image_fixtures import png_bytes
from tests.test_screen_images import El, FakeUia, FakeUiaModule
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


class TestWindowActionsAndForms(unittest.TestCase):
    def make_executor(self, focus_in_editor=False):
        events = []
        exec_ = WindowActionExecutor(
            click_fn=lambda x, y: events.append(("click", x, y)),
            right_click_fn=lambda x, y: events.append(("rclick", x, y)),
            hover_fn=lambda x, y: events.append(("hover", x, y)),
            escape_fn=lambda: events.append(("esc",)),
            type_fn=lambda t: events.append(("type", t)),
            clear_fn=lambda: events.append(("clear",)),
            focus_check_fn=lambda r: focus_in_editor,
            foreground_fn=lambda h: events.append(("fg", h)),
            sleep_fn=lambda s: None,
            menu_wait_s=0.0,
        )
        return exec_, events

    def sample_form_snapshot(self):
        return WindowSnapshot(
            hwnd=500,
            process_name="chrome.exe",
            app_name="Google Chrome",
            title="Contact Form",
            rect=(0, 0, 1200, 900),
            regions=[
                WindowRegion("menu", "top", "Main Menu", ["File", "Edit", "View"],
                             item_rects=[(10, 10, 50, 30), (60, 10, 100, 30), (110, 10, 150, 30)]),
                WindowRegion("popup_menu", "top-left", "Open Menu", ["New", "Save as (Ctrl+Shift+S)", "Exit"],
                             item_rects=[(10, 40, 180, 64), (10, 66, 180, 90), (10, 92, 180, 116)]),
                WindowRegion("tree", "left", "Navigation Pane", ["Home", "Documents", "Downloads"],
                             item_rects=[(10, 120, 200, 150), (10, 152, 200, 182), (10, 184, 200, 214)]),
            ],
            controls=[
                WindowControl("menu_item", "File", "top-left", (10, 10, 50, 30), container="Main Menu"),
                WindowControl("menu_item", "Edit", "top-left", (60, 10, 100, 30), container="Main Menu"),
                WindowControl("menu_item", "New", "top-left", (10, 40, 180, 64), container="Open Menu"),
                WindowControl("menu_item", "Save as (Ctrl+Shift+S)", "top-left", (10, 66, 180, 90), container="Open Menu"),
                WindowControl("menu_item", "Exit", "top-left", (10, 92, 180, 116), container="Open Menu"),
                WindowControl("tree_item", "Home", "left", (10, 120, 200, 150), container="Navigation Pane"),
                WindowControl("tree_item", "Documents", "left", (10, 152, 200, 182), container="Navigation Pane"),
                WindowControl("tree_item", "Downloads", "left", (10, 184, 200, 214), container="Navigation Pane"),
                WindowControl("input", "Full Name", "center", (300, 160, 700, 195), value="Shai"),
                WindowControl("input", "Search", "top", (300, 60, 700, 95), value=""),
                WindowControl("checkbox", "Subscribe", "center", (300, 220, 450, 245), checked=True),
                WindowControl("editor", "Editor", "center", (300, 280, 900, 600)),
                WindowControl("link", "Privacy Policy", "bottom", (300, 640, 440, 665)),
                WindowControl("link", "Terms of Service", "bottom", (460, 640, 620, 665)),
                WindowControl("button", "Help", "bottom-left", (300, 700, 380, 736)),
                WindowControl("button", "Save", "bottom", (400, 700, 480, 736)),
                WindowControl("button", "Submit", "bottom", (500, 700, 600, 736)),
                WindowControl("button", "Delete", "bottom-right", (620, 700, 720, 736)),
            ],
        )

    def test_form_extraction_and_description_includes_clickable_buttons_and_links(self):
        win = El(50032, "Sign Up - Chrome", (0, 0, 1200, 800), hwnd=55)
        doc = El(50030, "Sign Up Form", (0, 40, 1200, 760), parent=win)
        name_box = El(50004, "Full Name", (100, 120, 400, 150), parent=doc, patterns={10002: FakeValuePattern("Alice")})
        agree = El(50002, "Accept Terms", (100, 170, 260, 196), parent=doc, patterns={10015: FakeTogglePattern(1)})
        privacy = El(50005, "Privacy Policy", (100, 210, 240, 234), parent=doc)
        submit = El(50000, "Submit", (100, 260, 200, 296), parent=doc)
        cancel = El(50000, "Cancel", (220, 260, 320, 296), parent=doc)
        doc.children = [name_box, agree, privacy, submit, cancel]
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
        self.assertEqual([l.name for l in snap.clickable_links()], ["Privacy Policy"])
        self.assertEqual([f.name for f in snap.form_fields()], ["Full Name", "Accept Terms"])

        # Ctrl+Alt+D overview includes form fields, clickable buttons, and links
        overview = snap.fallback_overview()
        self.assertIn("Full Name", overview)
        self.assertIn("Clickable buttons: Submit, Cancel", overview)
        self.assertIn("Clickable links: Privacy Policy", overview)

        # Ctrl+Alt+L reading the form describes fields AND clickable buttons
        assistant = WindowAssistant(local_model_getter=lambda: None)
        form_read = assistant.answer_request(snap, "read the form", "en")
        self.assertIn("Full Name", form_read)
        self.assertIn("Accept Terms", form_read)
        self.assertIn("Clickable buttons: Submit, Cancel", form_read)
        btns = assistant.answer_request(snap, "what buttons are here?", "en")
        self.assertIn("Submit, Cancel", btns)
        links = assistant.answer_request(snap, "list the links", "en")
        self.assertIn("Privacy Policy", links)

    def test_click_button_link_menu_item_and_select_nav_item(self):
        exec_, events = self.make_executor()
        assistant = WindowAssistant(local_model_getter=lambda: None, action_executor=exec_)
        snap = self.sample_form_snapshot()

        # Open File menu (safe -> clicks immediately)
        ans1 = assistant.answer_request(snap, "Please open the File menu", "en")
        self.assertEqual(ans1, "Clicked File.")
        self.assertIn(("click", 30, 20), events)

        # Select Save As in the File menu (matches Open Menu item with shortcut stripped)
        events.clear()
        ans2 = assistant.answer_request(snap, "Select Save as in the File menu", "en")
        self.assertIn("Selected Save as", ans2)
        self.assertIn(("click", 95, 78), events)

        # Click the second link
        events.clear()
        ans3 = assistant.answer_request(snap, "Click the second link", "en")
        self.assertEqual(ans3, "Clicked Terms of Service.")
        self.assertIn(("click", 540, 652), events)

        # Select the third item in the navigation bar
        events.clear()
        ans4 = assistant.answer_request(snap, "Select the third item in the navigation bar", "en")
        self.assertEqual(ans4, "Selected Downloads.")
        self.assertIn(("click", 105, 199), events)

        # Click Help button
        events.clear()
        ans5 = assistant.answer_request(snap, "Click the Help button", "en")
        self.assertEqual(ans5, "Clicked Help.")
        self.assertIn(("click", 340, 718), events)

    def test_risky_action_requires_spoken_confirmation_and_supports_yes_and_no(self):
        exec_, events = self.make_executor()
        assistant = WindowAssistant(local_model_getter=lambda: None, action_executor=exec_)
        snap = self.sample_form_snapshot()

        self.assertTrue(is_risky_action("click", WindowControl("button", "Submit")))
        self.assertTrue(is_risky_action("click", WindowControl("button", "מחק")))
        self.assertFalse(is_risky_action("click", WindowControl("button", "Help")))

        # 1) Submit asks confirmation, then "yes" clicks it
        prompt = assistant.answer_request(snap, "Click Submit", "en")
        self.assertIn("Do you want me to click Submit?", prompt)
        self.assertEqual(events, [])
        done = assistant.answer_request(snap, "yes", "en")
        self.assertEqual(done, "Clicked Submit.")
        self.assertIn(("click", 550, 718), events)

        # 2) Delete asks confirmation, then "no" cancels cleanly
        events.clear()
        prompt2 = assistant.answer_request(snap, "Click Delete", "en")
        self.assertIn("Do you want me to click Delete?", prompt2)
        cancelled = assistant.answer_request(snap, "no", "en")
        self.assertEqual(cancelled, NOTICE_ACTION_CANCELLED["en"])
        self.assertEqual(events, [])

    def test_write_replace_and_clear_text_in_textbox_and_editor(self):
        # 1) Write into named text box (clicks to focus, inserts without clearing)
        exec_, events = self.make_executor(focus_in_editor=False)
        assistant = WindowAssistant(local_model_getter=lambda: None, action_executor=exec_)
        snap = self.sample_form_snapshot()

        ans = assistant.answer_request(snap, "Write quarterly budget in the Search box", "en")
        self.assertEqual(ans, "Wrote quarterly budget in Search.")
        self.assertIn(("click", 500, 77), events)
        self.assertIn(("type", "quarterly budget"), events)
        self.assertNotIn(("clear",), events)

        # 2) Write in already-focused editor preserves cursor (no click!)
        exec2, events2 = self.make_executor(focus_in_editor=True)
        assistant2 = WindowAssistant(local_model_getter=lambda: None, action_executor=exec2)
        ans2 = assistant2.answer_request(snap, "Write hello world in the editor", "en")
        self.assertEqual(ans2, "Wrote hello world in Editor.")
        self.assertNotIn("click", [e[0] for e in events2])
        self.assertIn(("type", "hello world"), events2)

        # 3) Hebrew write in editor
        events2.clear()
        ans_he = assistant2.answer_request(snap, "כתוב שלום עולם בעורך", "he")
        self.assertIn("שלום עולם", ans_he)
        self.assertIn(("type", "שלום עולם"), events2)

        # 4) Replace non-empty text box asks confirmation, then clears + writes on "yes"
        events.clear()
        p_rep = assistant.answer_request(snap, "Replace text in Full Name with Jane Doe", "en")
        self.assertIn("Do you want me to replace the text in Full Name?", p_rep)
        self.assertEqual(events, [])
        done_rep = assistant.answer_request(snap, "yes", "en")
        self.assertEqual(done_rep, "Replaced the text in Full Name.")
        self.assertIn(("clear",), events)
        self.assertIn(("type", "Jane Doe"), events)

        # 5) Clear editor asks confirmation, then clears on "yes"
        events.clear()
        p_clr = assistant.answer_request(snap, "Clear the editor", "en")
        self.assertIn("Do you want me to clear Editor?", p_clr)
        done_clr = assistant.answer_request(snap, "yes", "en")
        self.assertEqual(done_clr, "Cleared Editor.")
        self.assertIn(("clear",), events)

    def test_clarification_on_missing_text_ambiguous_target_and_unclear_request(self):
        exec_, events = self.make_executor()
        assistant = WindowAssistant(local_model_getter=lambda: None, action_executor=exec_)
        snap = self.sample_form_snapshot()

        # 1) Write command missing text -> asks what to write -> next utterance types it!
        ask = assistant.answer_request(snap, "Write in the Search box", "en")
        self.assertIn("What text would you like me to write in Search?", ask)
        done = assistant.answer_request(snap, "annual report", "en")
        self.assertEqual(done, "Wrote annual report in Search.")
        self.assertIn(("type", "annual report"), events)

        # 2) Ambiguous generic target ("Click the button") -> lists options -> follow-up picks one!
        events.clear()
        ask2 = assistant.answer_request(snap, "Click the button", "en")
        self.assertIn("clarify", ask2.lower())
        self.assertIn("Help", ask2)
        done2 = assistant.answer_request(snap, "the first one", "en")
        self.assertEqual(done2, "Clicked Help.")
        self.assertIn(("click", 340, 718), events)

        # 3) Unclear / unrecognized utterance asks for clarification instead of silent failure
        unclear = assistant.answer_request(snap, "do that thing over there", "en")
        self.assertEqual(unclear, NOTICE_CLARIFY_REQUEST["en"])
        unclear_he = assistant.answer_request(snap, "תעשה את הדבר ההוא", "he")
        self.assertEqual(unclear_he, NOTICE_CLARIFY_REQUEST["he"])

    def test_ctrl_alt_l_multiple_toggles_1_3_5_work_and_reset_session(self):
        svc_test = TestServiceWindowHotkeys()
        listener = mock.MagicMock()
        listener.is_available.return_value = True

        def wait_until_stopped(stop_event, hint_language="en", silence_timeout_s=30.0):
            stop_event.wait(timeout=3.0)
            return ListenResult("stopped")

        listener.listen_once.side_effect = wait_until_stopped
        svc, engine = svc_test.make_service(kb="en", listener=listener)

        # 1st (ON), 2nd (OFF), 3rd (ON), 4th (OFF), 5th (ON), 6th (OFF)
        for cycle in range(3):
            svc.on_voice_listen_pressed()  # odd press -> ON
            self.assertTrue(svc.is_listening(), f"cycle {cycle} odd press should enable listening")
            svc.window_assistant._pending_action = object()  # simulate stale confirmation
            svc.on_voice_listen_pressed()  # even press -> OFF
            svc._listen_thread.join(timeout=3.0)
            self.assertFalse(svc.is_listening(), f"cycle {cycle} even press should stop listening")
            self.assertIsNone(svc.window_assistant._pending_action)

    def test_open_file_with_app_mimics_right_click_open_with_submenu(self):
        self.assertEqual(match_open_with_app("Notepad", ["Notepad++", "Notepad", "Choose another app"]), 1)
        self.assertEqual(match_open_with_app("Notepad plus plus", ["Notepad", "Notepad++", "Choose another app"]), 1)
        self.assertIsNone(match_open_with_app("Choose another app", ["Notepad", "Choose another app"]))

        file_snap = WindowSnapshot(
            hwnd=600,
            process_name="explorer.exe",
            app_name="File Explorer",
            title="Documents - File Explorer",
            regions=[
                WindowRegion(
                    "list", "center", "Items View",
                    ["notes.txt", "readme.md"],
                    selected="notes.txt",
                    item_rects=[(300, 150, 700, 180), (300, 185, 700, 215)],
                )
            ],
            controls=[
                WindowControl("list_item", "notes.txt", "center", (300, 150, 700, 180), container="Items View"),
                WindowControl("list_item", "readme.md", "center", (300, 185, 700, 215), container="Items View"),
            ],
        )

        ctx_menu = WindowRegion(
            "popup_menu", "center", "Open Menu",
            ["Open", "Open with", "Copy", "Delete"],
            item_rects=[(500, 180, 680, 206), (500, 208, 680, 234), (500, 236, 680, 262), (500, 264, 680, 290)],
        )
        open_with_sub = WindowRegion(
            "popup_menu", "center", "Open Menu",
            ["Notepad", "Notepad++", "Visual Studio Code", "Choose another app"],
            item_rects=[(682, 208, 860, 234), (682, 236, 860, 262), (682, 264, 860, 290), (682, 292, 860, 318)],
        )

        # 1) "Open notes.txt with Notepad" -> right-click notes.txt, hover Open with, click Notepad
        exec_, events = self.make_executor()
        popup_seq = [[ctx_menu], [open_with_sub, ctx_menu]]
        assistant = WindowAssistant(
            local_model_getter=lambda: None,
            action_executor=exec_,
            popup_inspector=lambda h: popup_seq.pop(0),
        )
        ans = assistant.answer_request(file_snap, "Open notes.txt with Notepad", "en")
        self.assertEqual(ans, "Opening notes.txt with Notepad.")
        self.assertEqual(
            events,
            [("fg", 600), ("rclick", 500, 165), ("hover", 590, 221), ("click", 771, 221)],
        )

        # 2) "Open this file with Notepad plus plus" uses currently selected file -> clicks Notepad++
        exec2, events2 = self.make_executor()
        popup_seq2 = [[ctx_menu], [open_with_sub, ctx_menu]]
        assistant2 = WindowAssistant(
            local_model_getter=lambda: None,
            action_executor=exec2,
            popup_inspector=lambda h: popup_seq2.pop(0),
        )
        ans2 = assistant2.answer_request(file_snap, "Open this file with Notepad plus plus", "en")
        self.assertEqual(ans2, "Opening notes.txt with Notepad++.")
        self.assertIn(("click", 771, 249), events2)

        # 3) "Show more options" fallback + ordinal file ("second file" -> readme.md) + VS Code
        modern_menu = WindowRegion(
            "popup_menu", "center", "Open Menu",
            ["Open", "Show more options"],
            item_rects=[(500, 180, 680, 206), (500, 208, 680, 234)],
        )
        exec3, events3 = self.make_executor()
        popup_seq3 = [[modern_menu], [ctx_menu], [open_with_sub, ctx_menu]]
        assistant3 = WindowAssistant(
            local_model_getter=lambda: None,
            action_executor=exec3,
            popup_inspector=lambda h: popup_seq3.pop(0),
        )
        ans3 = assistant3.answer_request(file_snap, "Open the second file with VS Code", "en")
        self.assertEqual(ans3, "Opening readme.md with Visual Studio Code.")
        self.assertIn(("rclick", 500, 200), events3)
        self.assertIn(("click", 771, 277), events3)

    def test_open_file_with_unknown_app_dismisses_menu_and_speaks_exact_notice(self):
        file_snap = WindowSnapshot(
            hwnd=601,
            process_name="explorer.exe",
            app_name="File Explorer",
            title="Documents - File Explorer",
            regions=[
                WindowRegion("list", "center", "Items View", ["notes.txt"], selected="notes.txt",
                             item_rects=[(300, 150, 700, 180)])
            ],
            controls=[WindowControl("list_item", "notes.txt", "center", (300, 150, 700, 180), container="Items View")],
        )
        ctx_menu = WindowRegion(
            "popup_menu", "center", "Open Menu",
            ["Open", "Open with"],
            item_rects=[(500, 180, 680, 206), (500, 208, 680, 234)],
        )
        open_with_sub = WindowRegion(
            "popup_menu", "center", "Open Menu",
            ["Notepad", "Notepad++", "Choose another app"],
            item_rects=[(682, 208, 860, 234), (682, 236, 860, 262), (682, 264, 860, 290)],
        )

        # English: unrecognized app -> dismiss menu via Escape and say exact required phrase
        exec_, events = self.make_executor()
        popup_seq = [[ctx_menu], [open_with_sub, ctx_menu]]
        assistant = WindowAssistant(
            local_model_getter=lambda: None,
            action_executor=exec_,
            popup_inspector=lambda h: popup_seq.pop(0),
        )
        ans = assistant.answer_request(file_snap, "Open notes.txt with BananaApp", "en")
        self.assertEqual(ans, "I do not know to open with BananaApp.")
        self.assertIn(("esc",), events)
        self.assertNotIn("click", [e[0] for e in events])

        # Hebrew: unrecognized app
        exec_he, events_he = self.make_executor()
        popup_seq_he = [[ctx_menu], [open_with_sub, ctx_menu]]
        assistant_he = WindowAssistant(
            local_model_getter=lambda: None,
            action_executor=exec_he,
            popup_inspector=lambda h: popup_seq_he.pop(0),
        )
        ans_he = assistant_he.answer_request(file_snap, "פתח את notes.txt עם BananaApp", "he")
        self.assertEqual(ans_he, "אני לא יודע לפתוח עם BananaApp.")
        self.assertIn(("esc",), events_he)

    def test_conversational_hebrew_actions_and_llm_action_bridge(self):
        chrome_snap = WindowSnapshot(
            hwnd=700,
            process_name="chrome.exe",
            app_name="Google Chrome",
            title="New Tab - Google Chrome",
            rect=(0, 0, 1400, 900),
            screenshot=png_bytes(300, 200),
            controls=[
                WindowControl("tab", "Best Diagramming | Draw Diagrams Quickly and Easily", "top", (20, 4, 260, 34)),
                WindowControl("tab", "New Tab", "top", (270, 4, 420, 34)),
                WindowControl("input", "Address and search bar", "top", (200, 46, 1000, 78)),
                WindowControl("link", "Courses", "top", (300, 110, 380, 134)),
                WindowControl("link", "Google Translate", "bottom", (400, 520, 520, 560)),
                WindowControl("button", "Delete", "bottom-right", (900, 700, 980, 736)),
            ],
        )

        # 1) "אני רוצה שתכתוב בשורה של החיפוש את המילה לומדים ונהנים."
        exec_, events = self.make_executor()
        assistant = WindowAssistant(local_model_getter=lambda: None, action_executor=exec_)
        ans1 = assistant.answer_request(chrome_snap, "אני רוצה שתכתוב בשורה של החיפוש את המילה לומדים ונהנים.", "he")
        self.assertIn("לומדים ונהנים", ans1)
        self.assertIn(("click", 600, 62), events)
        self.assertIn(("type", "לומדים ונהנים"), events)

        # 2) "אני רוצה שתעשה פעולה פשוטה אני רוצים שאתה תלחץ על התפריט שכתוב שם COURSES"
        events.clear()
        ans2 = assistant.answer_request(
            chrome_snap, "אני רוצה שתעשה פעולה פשוטה אני רוצים שאתה תלחץ על התפריט שכתוב שם COURSES", "he"
        )
        self.assertIn("Courses", ans2)
        self.assertIn(("click", 340, 122), events)

        # 3) "תוכל ללחוץ על הטאב Best Diagrams?"
        events.clear()
        ans3 = assistant.answer_request(chrome_snap, "תוכל ללחוץ על הטאב Best Diagrams?", "he")
        self.assertIn("Best Diagramming", ans3)
        self.assertIn(("click", 140, 19), events)

        # 4) "אז תלחץ בבקשה על התרגום."
        events.clear()
        ans4 = assistant.answer_request(chrome_snap, "אז תלחץ בבקשה על התרגום.", "he")
        self.assertIn("Google Translate", ans4)
        self.assertIn(("click", 460, 540), events)

        # 5) Indirect request handled by local Qwen3.5-4B ACTION: bridge (still respects risky guard!)
        events.clear()
        model = mock.MagicMock()
        model.device = "cuda"
        model.describe_raw.return_value = "ACTION: CLICK #5"
        assistant_llm = WindowAssistant(local_model_getter=lambda: model, action_executor=exec_)
        ans5 = assistant_llm.answer_request(chrome_snap, "go over to the translator shortcut at the bottom", "en")
        self.assertEqual(ans5, "Clicked Google Translate.")
        self.assertIn(("click", 460, 540), events)

        # Risky LLM action (#6 Delete) asks confirmation instead of clicking immediately
        events.clear()
        model.describe_raw.return_value = "ACTION: CLICK #6"
        ans6 = assistant_llm.answer_request(chrome_snap, "get rid of this item using the red button", "en")
        self.assertIn("Do you want me to click Delete?", ans6)
        self.assertEqual(events, [])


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
