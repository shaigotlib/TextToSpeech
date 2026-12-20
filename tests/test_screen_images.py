"""Images captured from the SCREEN for Ctrl+Alt+R (web pages, Teams, PDF viewers): geometry and DPI
math, capture checks, a mocked UI Automation tree (image inside / outside the selection, off screen,
several images in order, the image under the pointer), merging into the reading order, the
clipboard-freshness watcher, the no-selection paths and the no-network guarantee.
No real UI Automation, screen or clipboard is touched."""

import struct
import threading
import time
import unittest
from unittest import mock

from src import read_aloud_service as ras
from src.clipboard_images import ImagePart, TextPart
from src.clipboard_watch import ClipboardImageWatcher
from src.image_utils import image_size, make_image
from src.screen_images import (
    OBJECT_REPLACEMENT,
    ScreenImage,
    ScreenImageFinder,
    SelectionImages,
    UiaBackend,
    bmp_file,
    intersect,
    mostly_blank,
    scale_rect,
    visible_rect,
)
from src.screen_parts import has_unresolved, is_image_host, merge_screen_images, split_at_markers

MONITORS = [(0, 0, 1920, 1080)]


def fake_bmp(w=200, h=120):
    pixels = bytes((x * 7 + y) % 256 for y in range(h) for x in range(w * 4))
    return bmp_file(w, h, pixels)


# ---------------------------------------------------------------------------------- geometry
class TestGeometry(unittest.TestCase):
    def test_intersect_and_visible_rect(self):
        self.assertEqual(intersect((0, 0, 10, 10), (5, 5, 20, 20)), (5, 5, 10, 10))
        self.assertIsNone(intersect((0, 0, 10, 10), (10, 0, 20, 10)))
        img = (100, 100, 400, 300)
        self.assertEqual(visible_rect(img, (0, 0, 1000, 800), MONITORS), img)
        # scrolled out of its window (only 25% inside): off screen
        self.assertIsNone(visible_rect((100, 700, 400, 900), (0, 0, 1000, 760), MONITORS))
        # 80% visible: clipped to the visible part
        self.assertEqual(visible_rect((100, 0, 400, 200), (0, 40, 1000, 800), MONITORS), (100, 40, 400, 200))
        # minimized window far off screen
        self.assertIsNone(visible_rect((-32000, -32000, -31700, -31800), None, MONITORS))

    def test_multi_monitor_and_negative_coordinates(self):
        monitors = [(-2560, 0, 0, 1440), (0, 0, 1920, 1080)]
        left = (-1200, 300, -800, 600)
        self.assertEqual(visible_rect(left, None, monitors), left)
        spanning = (-100, 100, 900, 400)  # 90% on the right monitor
        self.assertEqual(visible_rect(spanning, None, monitors), (0, 100, 900, 400))

    def test_dpi_scaling_math(self):
        self.assertEqual(scale_rect((100, 200, 300, 400), 1.25), (125, 250, 375, 500))
        self.assertEqual(scale_rect((100, 200, 301, 401), 1.5), (150, 300, 452, 602))
        self.assertEqual(scale_rect((0, 0, 1536, 864), 1.25), (0, 0, 1920, 1080))  # 125% laptop panel

    def test_bmp_file_and_blank_detection(self):
        data = fake_bmp(200, 120)
        img = make_image(data, "screen")
        self.assertEqual((img.fmt, img.width, img.height), ("bmp", 200, 120))
        self.assertFalse(mostly_blank(data[54:]))
        self.assertTrue(mostly_blank(b"\x00\x00\x00\x00" * 5000))
        from src.image_utils import bmp_to_png
        self.assertEqual(image_size(bmp_to_png(data)), (200, 120))  # top-down 32-bit BMP converts


class TestFinderCapture(unittest.TestCase):
    def finder(self, captured, window=(0, 0, 1000, 800)):
        return ScreenImageFinder(backend=mock.MagicMock(), capture=lambda hwnd, r: captured.append((hwnd, r)) or b"BM",
                                 monitors=lambda: MONITORS, window_rect_of=lambda h: window)

    def test_capture_visible_part(self):
        captured = []
        f = self.finder(captured, window=(0, 50, 1000, 800))
        self.assertEqual(f.capture(ScreenImage("x", (10, 0, 410, 300), hwnd=7)), b"BM")
        self.assertEqual(captured, [(7, (10, 50, 410, 300))])

    def test_offscreen_small_or_scrolled_away_is_not_captured(self):
        captured = []
        f = self.finder(captured)
        self.assertIsNone(f.capture(ScreenImage("x", (0, 0, 300, 300), offscreen=True, hwnd=1)))
        self.assertIsNone(f.capture(ScreenImage("x", (0, 0, 40, 300), hwnd=1)))  # under 64 px
        self.assertIsNone(f.capture(ScreenImage("x", (0, 790, 300, 1100), hwnd=1)))
        self.assertEqual(captured, [])

    def test_pointer_targeted_tall_or_chrome_offscreen_image_captures_visible_part(self):
        captured = []
        f = self.finder(captured, window=(0, 0, 1000, 800))
        # Chrome often sets CurrentIsOffscreen=True on partially scrolled tall diagrams (e.g. diagrams.mingrammer.com)
        tall = ScreenImage("arch", (100, 200, 900, 1700), offscreen=True, hwnd=7, from_pointer=True)
        self.assertEqual(f.capture(tall), b"BM")
        self.assertEqual(captured, [(7, (100, 200, 900, 800))])

    def test_without_comtypes_nothing_is_looked_up(self):
        f = ScreenImageFinder(available=lambda: False)
        self.assertEqual(f.selection_images(1).images, [])
        self.assertIsNone(f.image_under_cursor())


# ---------------------------------------------------------------------------------- mocked UIA tree
class FakeArray:
    def __init__(self, items):
        self.items = list(items)
        self.Length = len(self.items)

    def GetElement(self, i):
        return self.items[i]


class Rect:
    def __init__(self, l, t, r, b):
        self.left, self.top, self.right, self.bottom = l, t, r, b


class El:
    def __init__(self, ctype, name="", rect=(0, 0, 0, 0), offscreen=False, parent=None, hwnd=0, pattern=None,
                 start=0, end=0, patterns=None):
        self.CurrentControlType = ctype
        self.CurrentName = name
        self.CurrentBoundingRectangle = Rect(*rect)
        self.CurrentIsOffscreen = offscreen
        self.CurrentNativeWindowHandle = hwnd
        self.parent = parent
        self.pattern = pattern
        self.patterns = dict(patterns or {})
        self.start, self.end = start, end  # position in the document text (for ranges)
        self.children = []

    def GetCurrentPattern(self, pid):
        if pid in self.patterns:
            return self.patterns[pid]
        return self.pattern if pid == 10014 else None

    def FindAll(self, scope, cond):
        out, stack = [], list(self.children)
        while stack:
            e = stack.pop(0)
            if e.CurrentControlType == cond:
                out.append(e)
            stack[:0] = e.children
        return FakeArray(out)


class FakeRange:
    def __init__(self, start, end, doc):
        self.start, self.end, self.doc = start, end, doc

    def GetText(self, n):
        return self.doc.text[self.start:self.end]

    def GetChildren(self):
        return FakeArray([i for i in self.doc.images if self.start <= i.start and i.end <= self.end] if self.doc.list_children else [])

    def CompareEndpoints(self, mine, other, theirs):
        a = self.start if mine == 0 else self.end
        b = other.start if theirs == 0 else other.end
        return (a > b) - (a < b)


class FakeTextPattern:
    def __init__(self, doc):
        self.doc = doc

    def QueryInterface(self, iface):
        return self

    def GetSelection(self):
        return FakeArray([FakeRange(self.doc.sel[0], self.doc.sel[1], self.doc)] if self.doc.sel else [])

    def RangeFromChild(self, e):
        return FakeRange(e.start, e.end, self.doc)


class FakeDoc(El):
    """A page: text with U+FFFC where each image is."""

    def __init__(self, text, images, sel, list_children=True, hwnd=0, parent=None):
        super().__init__(50030, "page", (0, 0, 1000, 800), parent=parent, hwnd=hwnd)
        self.text, self.images, self.sel, self.list_children = text, images, sel, list_children
        self.pattern = FakeTextPattern(self)
        self.children = images
        for im in images:
            im.parent = self


class FakeWalker:
    def GetParentElement(self, e):
        return e.parent

    def GetFirstChildElement(self, e):
        return e.children[0] if e.children else None

    def GetNextSiblingElement(self, e):
        if not e.parent:
            return None
        sibs = e.parent.children
        idx = sibs.index(e)
        return sibs[idx + 1] if idx + 1 < len(sibs) else None


class FakeUia:
    def __init__(self, focused, window, hit=None):
        self.focused, self.window, self.hit = focused, window, hit
        self.RawViewWalker = FakeWalker()

    def GetFocusedElement(self):
        return self.focused

    def ElementFromHandle(self, h):
        return self.window

    def ElementFromPoint(self, pt):
        return self.hit

    def CreatePropertyCondition(self, prop, value):
        return value


class FakeUiaModule:
    TreeScope_Descendants = 4

    class IUIAutomationTextPattern:
        pass

    class IUIAutomationValuePattern:
        pass

    @staticmethod
    def tagPOINT(x, y):
        return (x, y)


def page(list_children=True, sel_whole=True):
    """'Intro [IMG pipeline] Middle [IMG flowchart] End. Far below [IMG offscreen]'"""
    window = El(50032, "Test page - Browser", hwnd=4242)
    t = f"Intro text. {OBJECT_REPLACEMENT} Middle text. {OBJECT_REPLACEMENT} End text. Far below {OBJECT_REPLACEMENT}"
    marks = [i for i, c in enumerate(t) if c == OBJECT_REPLACEMENT]
    imgs = [El(50006, "Audio pipeline", (100, 100, 660, 268), start=marks[0], end=marks[0] + 1),
            El(50006, "Login flowchart", (100, 300, 400, 645), start=marks[1], end=marks[1] + 1),
            El(50006, "Offscreen pipeline", (100, 2300, 500, 2420), offscreen=True, start=marks[2], end=marks[2] + 1)]
    sel = (0, len(t)) if sel_whole else (t.index("Middle"), t.index("End text.") + 9)
    doc = FakeDoc(t, imgs, sel, list_children=list_children, parent=window)
    window.children = [doc]
    return window, doc, imgs


class TestUiaBackendWithMockedTree(unittest.TestCase):
    def backend(self, focused, window, hit=None):
        return UiaBackend(client=FakeUia(focused, window, hit), module=FakeUiaModule)

    def test_images_inside_the_selection_in_order(self):
        window, doc, imgs = page()
        found = self.backend(imgs[0], window).selection_images(4242)
        self.assertEqual([i.name for i in found.images], ["Audio pipeline", "Login flowchart", "Offscreen pipeline"])
        self.assertEqual([i.position for i in found.images], [0, 1, 2])
        self.assertTrue(found.images[2].offscreen)
        self.assertEqual(found.images[0].rect, (100, 100, 660, 268))
        self.assertEqual(found.text.count(OBJECT_REPLACEMENT), 3)

    def test_partial_selection_without_children_uses_range_from_child(self):
        window, doc, imgs = page(list_children=False, sel_whole=False)
        found = self.backend(doc, window).selection_images(4242)
        self.assertEqual([i.name for i in found.images], ["Login flowchart"])

    def test_focus_in_another_window_falls_back_to_the_foreground_window(self):
        window, doc, imgs = page()
        other_window = El(50032, "Other", hwnd=99)
        other = FakeDoc("x", [], None, parent=other_window)
        with mock.patch("src.screen_images.root_window", side_effect=lambda h: h):
            found = self.backend(other, window).selection_images(4242)
        self.assertEqual(len(found.images), 3)

    def test_no_selection(self):
        window, doc, imgs = page()
        doc.sel = None
        found = self.backend(doc, window).selection_images(4242)
        self.assertEqual((found.images, found.text), ([], ""))

    def test_image_under_the_pointer(self):
        window, doc, imgs = page()
        b = self.backend(doc, window, hit=imgs[1])
        self.assertEqual(b.image_at(250, 400).name, "Login flowchart")
        overlay = El(50033, "overlay", parent=doc)  # transparent element above the picture
        b = self.backend(doc, window, hit=overlay)
        with mock.patch("src.screen_images.root_window", side_effect=lambda h: h):
            window.CurrentNativeWindowHandle = 4242
            self.assertEqual(b.image_at(250, 400).name, "Login flowchart")
            self.assertIsNone(b.image_at(900, 50))  # not over any image


    def test_windows_photos_picture_without_image_element(self):
        """Photos shows the picture as a Custom element (599x665 for a 900x1000 file) inside
        'MediaViewerPage', with no Image element at all: the element under the pointer is used."""
        window = El(50032, "hebrew_flowchart.png", hwnd=5151)
        viewer = El(50026, "MediaViewerPage", (4, 82, 1916, 799), parent=window)
        picture = El(50025, "", (660, 108, 1259, 773), parent=viewer)
        window.children = [viewer]
        viewer.children = [picture]
        b = self.backend(None, window, hit=picture)
        with mock.patch("src.screen_images.root_window", side_effect=lambda h: h):
            window.CurrentNativeWindowHandle = 5151
            found = b.image_at(950, 400)
            self.assertEqual(found.rect, (660, 108, 1259, 773))
            self.assertEqual(found.hwnd, 5151)
            b = self.backend(None, window, hit=viewer)  # pointer on the dark background
            self.assertIsNone(b.image_at(100, 400))

    def test_small_viewer_elements_are_not_pictures(self):
        window = El(50032, "x.png", hwnd=5151)
        viewer = El(50026, "MediaViewerPage", (0, 0, 1900, 800), parent=window)
        button = El(50000, "Zoom", (10, 10, 42, 42), parent=viewer)
        window.children = [viewer]
        with mock.patch("src.screen_images.root_window", side_effect=lambda h: h):
            window.CurrentNativeWindowHandle = 5151
            self.assertIsNone(self.backend(None, window, hit=button).image_at(20, 20))

    def test_textless_graphic_container_for_empty_alt_web_image(self):
        """Chrome omits <img alt=''> (e.g. Figma hero diagrams) from UIA: ElementFromPoint lands
        on its textless Group wrapper, which is captured when sized like a picture."""
        window = El(50032, "Context diagram - Chrome", (0, 0, 1600, 1000), hwnd=77)
        doc = El(50030, "page", (0, 80, 1600, 1000), parent=window)
        box = El(50026, "", (200, 150, 1200, 650), parent=doc)  # 1000x500 graphic wrapper
        doc.children = [box]
        window.children = [doc]
        with mock.patch("src.screen_images.root_window", side_effect=lambda h: h):
            found = self.backend(None, window, hit=box).image_at(500, 300)
            self.assertIsNotNone(found)
            self.assertEqual(found.rect, (200, 150, 1200, 650))
            self.assertTrue(found.from_pointer)

    def test_single_window_image_for_standalone_image_tab(self):
        window = El(50032, "Circle-spoke-diagram.png - Chrome", (0, 0, 1600, 1000), hwnd=88)
        doc = El(50030, "", (0, 80, 1600, 1000), parent=window)
        pic = El(50006, "", (400, 150, 1013, 787), parent=doc)
        doc.children = [pic]
        window.children = [doc]
        found = self.backend(None, window).single_window_image(88)
        self.assertIsNotNone(found)
        self.assertEqual(found.rect, (400, 150, 1013, 787))


class FakeValuePattern:
    def __init__(self, value):
        self.CurrentValue = value

    def QueryInterface(self, iface):
        return self


class TestUnselectablePointerText(unittest.TestCase):
    def backend(self, window, hit):
        return UiaBackend(client=FakeUia(None, window, hit), module=FakeUiaModule)

    def test_dropdown_button_reads_whole_label_when_pointing_at_inner_span_or_icon(self):
        window, doc, _ = page()
        btn = El(50000, "4 files changed +253 -24", (10, 10, 230, 38), parent=doc, patterns={10005: object()})
        icon = El(50006, "", (14, 16, 30, 32), parent=btn)
        t1 = El(50020, "4 files changed", (34, 14, 150, 34), parent=btn)
        t2 = El(50020, "+253", (155, 14, 190, 34), parent=btn)
        t3 = El(50020, "-24", (195, 14, 225, 34), parent=btn)
        btn.children = [icon, t1, t2, t3]
        doc.children.append(btn)
        for hit in (btn, t1, t2, t3, icon):
            with self.subTest(hit=hit.CurrentName or hit.CurrentControlType):
                self.assertEqual(self.backend(window, hit).unselectable_text_at(160, 20, cursor_is_ibeam=False),
                                 "4 files changed +253 -24")

    def test_clickable_react_div_with_invoke_or_expand_pattern_reads_children(self):
        window, doc, _ = page()
        pill = El(50026, "", (10, 10, 220, 36), parent=doc, patterns={10000: object()})
        s1 = El(50020, "4 files changed", (14, 14, 130, 32), parent=pill)
        s2 = El(50020, "+253-24", (136, 14, 210, 32), parent=pill)
        pill.children = [s1, s2]
        doc.children.append(pill)
        self.assertEqual(self.backend(window, s2).unselectable_text_at(150, 20, cursor_is_ibeam=False),
                         "4 files changed +253-24")

    def test_css_user_select_none_compact_pill_reads_full_pill_when_cursor_not_ibeam(self):
        window, doc, _ = page()
        pill = El(50026, "", (10, 10, 220, 34), parent=doc)  # no role, no InvokePattern
        s1 = El(50020, "4 files changed", (14, 14, 130, 30), parent=pill)
        s2 = El(50020, "+253", (134, 14, 175, 30), parent=pill)
        s3 = El(50020, "-24", (178, 14, 212, 30), parent=pill)
        pill.children = [s1, s2, s3]
        doc.children.append(pill)
        self.assertEqual(self.backend(window, s2).unselectable_text_at(150, 20, cursor_is_ibeam=False),
                         "4 files changed +253 -24")
        # Same text when selectable (I-beam cursor): must NOT be treated as unselectable.
        self.assertIsNone(self.backend(window, s2).unselectable_text_at(150, 20, cursor_is_ibeam=True))

    def test_native_dialog_static_text_without_text_pattern_is_read(self):
        dialog = El(50032, "Confirm", (0, 0, 400, 200), hwnd=10)
        label = El(50020, "Are you sure you want to continue?", (20, 40, 360, 70), parent=dialog)
        dialog.children = [label]
        self.assertEqual(self.backend(dialog, label).unselectable_text_at(50, 50, cursor_is_ibeam=False),
                         "Are you sure you want to continue?")

    def test_combobox_combines_name_and_value_without_duplication(self):
        dialog = El(50032, "Settings", (0, 0, 500, 400), hwnd=10)
        combo = El(50003, "Model", (20, 20, 220, 50), parent=dialog, patterns={10002: FakeValuePattern("Gemini")})
        same = El(50003, "Gemini", (20, 60, 220, 90), parent=dialog, patterns={10002: FakeValuePattern("Gemini")})
        dialog.children = [combo, same]
        self.assertEqual(self.backend(dialog, combo).unselectable_text_at(40, 30), "Model Gemini")
        self.assertEqual(self.backend(dialog, same).unselectable_text_at(40, 70), "Gemini")

    def test_expanded_tree_item_does_not_read_nested_child_items(self):
        window = El(50032, "Explorer", (0, 0, 500, 500), hwnd=10)
        folder = El(50024, "src", (0, 0, 200, 120), parent=window)
        folder_lbl = El(50020, "src", (10, 2, 60, 22), parent=folder)
        child_file = El(50024, "main.py", (20, 24, 200, 44), parent=folder)
        child_lbl = El(50020, "main.py", (24, 24, 120, 44), parent=child_file)
        child_file.children = [child_lbl]
        folder.children = [folder_lbl, child_file]
        window.children = [folder]
        self.assertEqual(self.backend(window, folder_lbl).unselectable_text_at(20, 10), "src")
        self.assertEqual(self.backend(window, child_lbl).unselectable_text_at(40, 30), "main.py")

    def test_selectable_document_text_edit_box_and_blank_background_return_none(self):
        window, doc, _ = page()
        para = El(50020, "Selectable paragraph text", (10, 10, 500, 40), parent=doc)
        edit = El(50004, "Input", (10, 60, 300, 90), parent=doc)
        edit_txt = El(50020, "typed", (12, 62, 100, 88), parent=edit)
        edit.children = [edit_txt]
        doc.children.extend([para, edit])
        self.assertIsNone(self.backend(window, para).unselectable_text_at(50, 20, cursor_is_ibeam=True))
        self.assertIsNone(self.backend(window, edit).unselectable_text_at(50, 70, cursor_is_ibeam=False))
        self.assertIsNone(self.backend(window, edit_txt).unselectable_text_at(50, 70, cursor_is_ibeam=False))
        self.assertIsNone(self.backend(window, doc).unselectable_text_at(500, 500, cursor_is_ibeam=False))
        self.assertIsNone(self.backend(window, window).unselectable_text_at(5, 5, cursor_is_ibeam=False))

    def test_finder_wrapper_respects_available_and_is_ibeam(self):
        self.assertIsNone(ScreenImageFinder(available=lambda: False).unselectable_text_under_cursor())
        backend = mock.MagicMock()
        backend.unselectable_text_at.return_value = "4 files changed +253-24"
        f = ScreenImageFinder(backend=backend, cursor=lambda: (100, 200), is_ibeam=lambda: False)
        self.assertEqual(f.unselectable_text_under_cursor(), "4 files changed +253-24")
        backend.unselectable_text_at.assert_called_once_with(100, 200, cursor_is_ibeam=False)


# ---------------------------------------------------------------------------------- merging
def screen_found(names, text=""):
    return SelectionImages([ScreenImage(n, (0, 0, 300, 200), hwnd=1, position=i) for i, n in enumerate(names)], text)


class TestMerge(unittest.TestCase):
    def test_web_page_remote_images_are_captured_in_place(self):
        parts = [TextPart("Before"), ImagePart(None, "Login flowchart", "remote"), TextPart("Middle"),
                 ImagePart(None, "Audio pipeline", "remote"), TextPart("After")]
        captured = []
        merged = merge_screen_images("Before Middle After", parts, screen_found(["Audio pipeline", "Login flowchart", "Logo"]),
                                     lambda s: captured.append(s.name) or fake_bmp())
        self.assertEqual([type(p).__name__ for p in merged], ["TextPart", "ImagePart", "TextPart", "ImagePart", "TextPart"])
        self.assertEqual(captured, ["Login flowchart", "Audio pipeline"])  # matched by alt text, in reading order
        self.assertEqual(merged[1].image.source, "screen")

    def test_positional_pairing_and_no_duplicates_with_bytes(self):
        word_img = make_image(fake_bmp(300, 200), "html-file")
        parts = [TextPart("A"), ImagePart(word_img, ""), TextPart("B"), ImagePart(None, "", "remote")]
        captured = []
        merged = merge_screen_images("A B", parts, screen_found(["Picture 1", "Picture 2"]),
                                     lambda s: captured.append(s.name) or fake_bmp())
        self.assertIs(merged[1].image, word_img)  # bytes kept, not captured again
        self.assertEqual(captured, ["Picture 2"])

    def test_off_screen_or_unlocated(self):
        parts = [TextPart("A"), ImagePart(None, "x", "remote"), ImagePart(None, "y", "remote")]
        merged = merge_screen_images("A", parts, screen_found(["x"]), lambda s: None)
        self.assertEqual([p.reason for p in merged if isinstance(p, ImagePart)], ["offscreen", "offscreen"])

    def test_pdf_without_image_data_uses_markers_for_order(self):
        text = "First paragraph before the pipeline diagram.\r\nSecond paragraph between the two diagrams.\r\nLast paragraph."
        uia = (f"First paragraph before the pipeline diagram.\n{OBJECT_REPLACEMENT}\nSecond paragraph between the two "
               f"diagrams.\n{OBJECT_REPLACEMENT}\nLast paragraph.")
        merged = merge_screen_images(text, None, screen_found(["g1", "g2"], uia), lambda s: fake_bmp())
        self.assertEqual([p.text if isinstance(p, TextPart) else "IMG" for p in merged],
                         ["First paragraph before the pipeline diagram.", "IMG",
                          "Second paragraph between the two diagrams.", "IMG", "Last paragraph."])

    def test_markers_that_cannot_be_placed_go_after_the_text(self):
        self.assertEqual(split_at_markers("Some text", "No markers here", 2), ["Some text", "", ""])
        pieces = split_at_markers("alpha beta gamma", f"zzz {OBJECT_REPLACEMENT} beta gamma", 1)
        self.assertEqual("".join(pieces), "alpha beta gamma")  # anchor not found: nothing lost

    def test_icons_only_means_plain_text(self):
        self.assertIsNone(merge_screen_images("t", None, screen_found(["icon"], f"t {OBJECT_REPLACEMENT}"),
                                              lambda s: fake_bmp(32, 32)))

    def test_helpers(self):
        self.assertTrue(is_image_host("chrome.exe") and is_image_host("MSEDGE") and is_image_host("ms-teams.exe"))
        self.assertFalse(is_image_host("notepad.exe"))
        self.assertTrue(has_unresolved([ImagePart(None, "", "remote")]))
        self.assertFalse(has_unresolved([ImagePart(None, "", "cap")]))


# ---------------------------------------------------------------------------------- clipboard watcher
class TestClipboardWatcher(unittest.TestCase):
    def setUp(self):
        self.seq, self.image, self.now = [1], [False], [1000.0]
        self.w = ClipboardImageWatcher(sequence=lambda: self.seq[0], has_image=lambda: self.image[0],
                                       clock=lambda: self.now[0])
        self.w.poll()  # what was there at start is not fresh

    def change(self, image):
        self.seq[0] += 1
        self.image[0] = image

    def test_fresh_image_within_60_seconds(self):
        self.assertFalse(self.w.has_fresh_image())
        self.change(True)
        self.w.poll()
        self.now[0] += 59
        self.assertTrue(self.w.has_fresh_image())
        self.now[0] += 2
        self.assertFalse(self.w.has_fresh_image())

    def test_text_replaces_the_image(self):
        self.change(True); self.w.poll()
        self.change(False); self.w.poll()
        self.assertFalse(self.w.has_fresh_image())

    def test_own_round_trip_is_ignored_but_a_capture_just_before_counts(self):
        self.change(True)  # Win+Shift+S, not yet polled
        self.w.pause()  # Ctrl+Alt+R: the capture is recorded first
        self.change(False)  # our sentinel
        self.change(True)  # our restore
        self.w.resume()
        self.now[0] += 5
        self.assertTrue(self.w.has_fresh_image())
        age_before = self.w.fresh_image_age()
        self.w.poll()
        self.assertEqual(self.w.fresh_image_age(), age_before)  # the restore didn't refresh it


# ---------------------------------------------------------------------------------- service flows
class FakeFinder:
    def __init__(self, found=None, under_cursor=None, capture_ok=True, available=True, pointer_text=None):
        self.found = found or SelectionImages()
        self.under_cursor = under_cursor
        self.capture_ok = capture_ok
        self._available = available
        self.pointer_text = pointer_text
        self.lookups = 0

    def available(self):
        return self._available

    def selection_images(self, hwnd=0):
        self.lookups += 1
        return self.found

    def image_under_cursor(self):
        return self.under_cursor

    def unselectable_text_under_cursor(self):
        return self.pointer_text

    def image_between(self, hwnd, before, after):
        self.between_calls = getattr(self, "between_calls", []) + [(before, after)]
        return getattr(self, "between_result", None)

    def capture(self, img):
        return fake_bmp(300, 200) if self.capture_ok and not img.offscreen else None


class TestServiceFlows(unittest.TestCase):
    def service(self, finder, text="", parts=None, process="chrome.exe", watcher=None, clipboard_image=None, kb="en"):
        from tests.test_image_description import FakeDescriber, FakeStream

        engine = mock.MagicMock()
        engine.is_speaking.return_value = False
        engine.is_hebrew.return_value = False
        self.stream = FakeStream()
        engine.start_stream.return_value = self.stream
        capturer = mock.MagicMock()
        capturer.get_selected_text.return_value = text
        capturer.has_speakable_content.side_effect = lambda t: bool(t and t.strip())
        capturer.last_image_parts = parts
        capturer.last_hwnd, capturer.last_process, capturer.last_host = 4242, process, "gui"
        capturer.last_capture_issue = None
        capturer.get_clipboard_image.return_value = clipboard_image
        self.describer = FakeDescriber({})
        svc = ras.ReadAloudService(engine=engine, capturer=capturer, hotkey_mgr=mock.MagicMock(), feedback_beeps=False,
                                   image_describer=self.describer, screen_finder=finder, clipboard_watcher=watcher,
                                   keyboard_language_fn=lambda: kb)
        return svc, engine

    def test_pdf_selection_images_are_read_in_place(self):
        uia = f"Intro.\n{OBJECT_REPLACEMENT}\nOutro."
        finder = FakeFinder(screen_found(["Unlabeled graphic"], uia))
        svc, engine = self.service(finder, text="Intro.\r\nOutro.", process="msedge.exe")
        svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces, ["Intro.", "Image with labels: X.", "Outro."])
        self.assertEqual(self.describer.submitted[0][0].source, "screen")

    def test_web_image_off_screen_is_announced(self):
        parts = [TextPart("A"), ImagePart(None, "Chart", "remote"), TextPart("B")]
        finder = FakeFinder(SelectionImages([ScreenImage("Chart", (0, 0, 300, 200), offscreen=True)], "A x B"))
        svc, _ = self.service(finder, text="A B", parts=parts)
        svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces, ["A", ras.NOTICE_OFFSCREEN, "B"])

    def test_several_off_screen_images_one_notice(self):
        parts = [TextPart("A")] + [ImagePart(None, f"i{k}", "remote") for k in range(4)] + [TextPart("B")]
        finder = FakeFinder(SelectionImages([], "A B"))  # located nothing although the page answered
        svc, _ = self.service(finder, text="A B", parts=parts)
        svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces, ["A", ras.NOTICE_SEVERAL_OFFSCREEN, "B"])

    def test_plain_text_app_never_looks_at_the_screen(self):
        finder = FakeFinder()
        svc, engine = self.service(finder, text="Just text", process="notepad.exe")
        svc.on_hotkey_pressed()
        self.assertEqual(finder.lookups, 0)
        engine.speak.assert_called_once()

    def test_browser_text_without_images_reads_normally(self):
        finder = FakeFinder(SelectionImages([], "Just text"))
        svc, engine = self.service(finder, text="Just text", process="chrome.exe")
        svc.on_hotkey_pressed()
        self.assertEqual(finder.lookups, 1)  # the page answered: no retry
        engine.speak.assert_called_once()

    def test_no_selection_describes_the_image_under_the_pointer(self):
        finder = FakeFinder(under_cursor=ScreenImage("Photo", (0, 0, 300, 200), hwnd=1))
        svc, engine = self.service(finder, text="")
        svc.on_hotkey_pressed()
        self.assertEqual(len(self.describer.submitted), 1)
        self.assertEqual(self.describer.submitted[0][0].source, "screen")
        self.assertEqual(self.stream.pieces, ["Image with labels: X."])

    def test_no_selection_fresh_clipboard_image(self):
        clip = make_image(fake_bmp(300, 200), "clipboard")
        watcher = mock.MagicMock()
        watcher.has_fresh_image.return_value = True
        watcher.fresh_image_age.return_value = 5.0
        svc, _ = self.service(FakeFinder(), text="", watcher=watcher, clipboard_image=clip)
        svc.on_hotkey_pressed()
        self.assertIs(self.describer.submitted[0][0], clip)

    def test_no_selection_nothing_fresh_keeps_old_behaviour(self):
        watcher = mock.MagicMock()
        watcher.has_fresh_image.return_value = False
        svc, engine = self.service(FakeFinder(), text="", watcher=watcher)
        svc.on_hotkey_pressed()
        self.assertEqual(self.describer.submitted, [])
        engine.start_stream.assert_not_called()

    def test_mocked_capturer_never_uses_the_real_screen(self):
        engine = mock.MagicMock()
        svc = ras.ReadAloudService(engine=engine, capturer=mock.MagicMock(), hotkey_mgr=mock.MagicMock(), feedback_beeps=False)
        self.assertFalse(svc.screen_finder.available())
        self.assertIsNone(svc._clipboard_watcher)

    def test_no_selection_reads_unselectable_element_under_pointer_as_selected_text(self):
        finder = FakeFinder(pointer_text="4 files changed +253 -24")
        svc, engine = self.service(finder, text="")
        svc.on_hotkey_pressed()
        engine.speak.assert_called_once_with("4 files changed +253 -24", async_mode=True)
        self.assertEqual(svc.get_current_doc().raw_text, "4 files changed +253 -24")
        self.assertTrue(svc.is_navigation_hooked())

    def test_no_selection_translates_unselectable_element_under_pointer(self):
        from tests.test_service_integration import FakeTranslationService

        finder = FakeFinder(pointer_text="4 files changed +253 -24")
        svc, engine = self.service(finder, text="", kb="he")
        engine.has_hebrew_voice.return_value = True
        svc._translator = FakeTranslationService()
        svc.on_translate_pressed()
        self.assertEqual(svc._translator.requests, [("4 files changed +253 -24", "en", "he")])
        self.assertEqual(self.stream.pieces, ["first(en->he)", "rest"])

    def test_tiny_icon_inside_button_falls_through_to_reading_button_text(self):
        finder = FakeFinder(under_cursor=ScreenImage("chevron", (0, 0, 20, 20), hwnd=1),
                            pointer_text="4 files changed +253 -24")
        finder.capture = lambda img: fake_bmp(20, 20)
        svc, engine = self.service(finder, text="")
        svc.on_hotkey_pressed()
        self.assertEqual(self.describer.submitted, [])
        engine.speak.assert_called_once_with("4 files changed +253 -24", async_mode=True)

    def test_unselectable_element_in_ide_reads_instead_of_capture_failure_notice(self):
        from src.text_capturer import CAPTURE_ISSUE_NOTHING_COPIED

        finder = FakeFinder(pointer_text="4 files changed +253 -24")
        svc, engine = self.service(finder, text="", process="Code.exe")
        svc.capturer.last_capture_issue = CAPTURE_ISSUE_NOTHING_COPIED
        svc.on_hotkey_pressed()
        engine.say_notice.assert_not_called()
        engine.speak.assert_called_once_with("4 files changed +253 -24", async_mode=True)

    def test_image_only_selection_falls_back_to_single_window_image(self):
        """Selecting a standalone .png tab (Ctrl+A) produces an unresolved ImagePart with no text
        and 0 TextPattern images: falls back to the single prominent image in the window."""
        parts = [ImagePart(None, "", "remote")]
        finder = FakeFinder(SelectionImages([], ""))
        finder.single_window_image = lambda hwnd: ScreenImage("", (100, 100, 700, 700), hwnd=hwnd, from_pointer=True)
        svc, _ = self.service(finder, text="", parts=parts)
        svc.on_hotkey_pressed()
        self.assertEqual(len(self.describer.submitted), 1)
        self.assertEqual(self.stream.pieces, ["Image with labels: X."])


class TestUnreadableImageDiagnostics(unittest.TestCase):
    """Every image that can't be read gets one log line: process, window class, capture path and a
    reason code - never text, alt text, URLs, titles or image data (e-mail is private)."""

    SECRET = "Quarterly salary review for Dana"

    def run_read(self, finder, parts, text, process="chrome.exe", window_class="Chrome_WidgetWin_1"):
        svc, _ = TestServiceFlows.service(self, finder, text=text, parts=parts, process=process)
        svc.capturer.last_class = window_class
        with self.assertLogs(level="INFO") as logs:
            svc.on_hotkey_pressed()
        return [l for l in logs.output if "Unreadable image" in l], logs.output

    def test_remote_picture_not_on_screen_is_logged_without_content(self):
        parts = [TextPart(self.SECRET), ImagePart(None, "Logo of " + self.SECRET, "remote"), TextPart("Regards")]
        finder = FakeFinder(SelectionImages([], f"{self.SECRET} Regards"))  # the page answered, no image element
        lines, everything = self.run_read(finder, parts, f"{self.SECRET} Regards")
        self.assertEqual(len(lines), 1)
        self.assertIn("process=chrome.exe class=Chrome_WidgetWin_1 path=clipboard+screen reason=not_found_in_uia",
                      lines[0])
        self.assertFalse(any(self.SECRET in l or "Logo" in l for l in everything))

    def test_offscreen_and_capture_failures_are_told_apart(self):
        parts = [TextPart("A"), ImagePart(None, "x", "remote"), ImagePart(None, "y", "remote"), TextPart("B")]
        found = SelectionImages([ScreenImage("x", (0, 0, 300, 200), hwnd=1, offscreen=True, position=0),
                                 ScreenImage("y", (0, 0, 300, 200), hwnd=1, position=1)], "A x y B")
        finder = FakeFinder(found)
        finder.capture_ok = False
        lines, _ = self.run_read(finder, parts, "A B")
        reasons = sorted(l.rsplit("reason=", 1)[1] for l in lines)
        self.assertEqual(reasons, ["capture_failed", "offscreen"])

    def test_tiny_images_are_logged_as_too_small(self):
        from src import image_diagnostics as diag
        from src.clipboard_images import apply_caps

        diag.take_notes()
        tiny = make_image(fake_bmp(20, 20), "test")
        apply_caps([TextPart("t"), ImagePart(tiny), ImagePart(make_image(fake_bmp(300, 200), "test"))])
        with self.assertLogs(level="INFO") as logs:
            out = diag.report("OUTLOOK.EXE", "rctrl_renwnd32", "clipboard", [])
        self.assertEqual(out, [("clipboard", "too_small")])
        self.assertIn("process=OUTLOOK.EXE class=rctrl_renwnd32 path=clipboard reason=too_small", logs.output[0])

    def test_window_class_and_process_are_sanitised(self):
        from src.image_diagnostics import log_unreadable

        with self.assertLogs(level="INFO") as logs:
            log_unreadable("olk.exe", "Window title: Re: " + self.SECRET, "screen", "timeout")
        self.assertNotIn(" ", logs.output[0].split("class=", 1)[1].split(" path=")[0])

    def test_timeout_is_logged(self):
        a = make_image(fake_bmp(300, 200), "screen")
        from tests.test_image_description import FakeDescriber

        svc, _ = TestServiceFlows.service(self, FakeFinder(), text="x", parts=[TextPart("Hi"), ImagePart(a)],
                                          process="msedge.exe")
        svc._image_describer = FakeDescriber({}, delay=5)
        svc.capturer.last_class = "Chrome_WidgetWin_1"
        with mock.patch.multiple(ras, ANNOUNCE_GRACE_SECONDS=0.01, IMAGE_WAIT_SECONDS=0.2),                 self.assertLogs(level="INFO") as logs:
            svc.on_hotkey_pressed()
        self.assertTrue(any("process=msedge.exe class=Chrome_WidgetWin_1 path=describe reason=timeout" in l
                            for l in logs.output))

    def test_pointer_image_too_small_is_logged(self):
        finder = FakeFinder(under_cursor=ScreenImage("icon", (0, 0, 300, 200), hwnd=1))
        finder.capture = lambda img: fake_bmp(30, 30)
        svc, _ = TestServiceFlows.service(self, finder, text="")
        svc.capturer.last_class = "Chrome_WidgetWin_1"
        with self.assertLogs(level="INFO") as logs:
            svc.on_hotkey_pressed()
        self.assertTrue(any("path=under_pointer reason=too_small" in l for l in logs.output))


def band_bmp(w, h, box=None, scrollbar=False, color=(200, 40, 40)):
    """A white page band with a coloured picture at ``box`` (and a grey scroll bar)."""
    from PIL import Image, ImageDraw
    import io

    im = Image.new("RGB", (w, h), (255, 255, 255))
    d = ImageDraw.Draw(im)
    if box:
        d.rectangle(box, fill=color)
    if scrollbar:
        d.rectangle((w - 15, 0, w - 1, h - 1), fill=(140, 140, 140))
    out = io.BytesIO()
    im.save(out, "BMP")
    return out.getvalue()


class TestPicturesWithoutAccessibilityElement(unittest.TestCase):
    """Web pages and e-mail drop pictures with an empty alt text from the accessibility tree: they
    are located between the text before and after them and captured as a trimmed band."""

    def test_trim_crops_to_the_picture_ignoring_the_scroll_bar(self):
        from src.screen_images import trim_background

        out = trim_background(band_bmp(900, 300, (40, 30, 339, 249), scrollbar=True))
        self.assertEqual(image_size(out), (304, 224))  # the picture + 2 px margin

    def test_trim_rejects_a_partly_visible_picture(self):
        from src.screen_images import trim_background

        self.assertIsNone(trim_background(band_bmp(900, 300, (40, 0, 339, 249))))  # continues above
        self.assertIsNone(trim_background(band_bmp(900, 300, (40, 30, 339, 299))))  # cut at the bottom

    def test_merge_uses_the_between_lookup_only_between_two_texts(self):
        parts = [TextPart("Please see the details below."), ImagePart(None, "", "remote"),
                 TextPart("The new process"), ImagePart(None, "", "remote"), ImagePart(None, "", "remote")]
        calls = []

        def between(before, after):
            calls.append((before, after))
            return ScreenImage("", (0, 0, 300, 200), hwnd=1, trim=True)

        out = merge_screen_images("x", parts, SelectionImages([], "x"), lambda img: fake_bmp(300, 200), between)
        self.assertEqual(calls, [("Please see the details below.", "The new process")])
        images = [p for p in out if isinstance(p, ImagePart)]
        self.assertIsNotNone(images[0].image)
        self.assertEqual([p.detail for p in images[1:]], ["not_found_in_uia", "not_found_in_uia"])

    def test_all_captures_happen_inside_the_capturing_context(self):
        events = []

        class Ctx:
            def __enter__(self):
                events.append("hide")

            def __exit__(self, *a):
                events.append("restore")

        parts = [TextPart("A"), ImagePart(None, "x", "remote"), TextPart("B"), ImagePart(None, "y", "remote")]
        found = SelectionImages([ScreenImage("x", (0, 0, 300, 200), hwnd=1), ScreenImage("y", (0, 0, 300, 200), hwnd=1)])
        merge_screen_images("A B", parts, found, lambda img: events.append("capture") or fake_bmp(300, 200),
                            capturing=Ctx)
        self.assertEqual(events, ["hide", "capture", "capture", "restore"])

    def test_no_capturing_context_when_nothing_is_captured(self):
        ctx = mock.MagicMock()
        parts = [TextPart("A"), ImagePart(make_image(fake_bmp(300, 200), "test")), TextPart("B")]
        merge_screen_images("A B", parts, SelectionImages(), lambda img: None, capturing=ctx)
        ctx.assert_not_called()

    def service_with(self, window_class):
        finder = FakeFinder(SelectionImages([ScreenImage("x", (0, 0, 300, 200), hwnd=1)], "A x B"))
        finder.capturing = mock.MagicMock()
        svc, _ = TestServiceFlows.service(self, finder, text="A B",
                                          parts=[TextPart("A"), ImagePart(None, "x", "remote"), TextPart("B")])
        svc.capturer.last_class = window_class
        svc.on_hotkey_pressed()
        return finder

    def test_selection_is_hidden_only_in_browser_windows(self):
        self.assertTrue(self.service_with("Chrome_WidgetWin_1").capturing.called)
        self.assertFalse(self.service_with("OpusApp").capturing.called)  # Word: no selection tint


class HideRange:
    def __init__(self, name, log, compare=0):
        self.name, self.log, self.compare = name, log, compare

    def Clone(self):
        return HideRange(self.name + "'", self.log, self.compare)

    def MoveEndpointByRange(self, *a):
        self.name += "(collapsed)"

    def Select(self):
        self.log.append("select " + self.name)

    def CompareEndpoints(self, *a):
        return self.compare


class HideRanges:
    def __init__(self, items):
        self.items = items
        self.Length = len(items)

    def GetElement(self, i):
        return self.items[i]


class TestSelectionHidden(unittest.TestCase):
    def backend(self, end_on_screen):
        log = []
        sel = HideRange("selection", log, compare=0 if end_on_screen else 1)
        tp = mock.MagicMock()
        tp.GetSelection.return_value = HideRanges([sel])
        tp.GetVisibleRanges.return_value = HideRanges([HideRange("visible", log)])
        b = UiaBackend(client=mock.MagicMock(), module=mock.MagicMock())
        b._document_with_selection = lambda uia, UIA, hwnd: (mock.MagicMock(), tp)
        return b, log

    def test_collapses_on_screen_then_restores_the_same_selection(self):
        b, log = self.backend(end_on_screen=True)
        with mock.patch("src.screen_images.HIDE_SELECTION_REPAINT_SECONDS", 0):
            with b.selection_hidden(1):
                log.append("capture")
        self.assertEqual(log, ["select visible'(collapsed)", "capture", "select selection'"])

    def test_selection_ending_off_screen_is_left_alone(self):
        b, log = self.backend(end_on_screen=False)  # restoring it would scroll the page
        with b.selection_hidden(1):
            log.append("capture")
        self.assertEqual(log, ["capture"])

    def test_restores_even_when_the_capture_fails(self):
        b, log = self.backend(end_on_screen=True)
        with mock.patch("src.screen_images.HIDE_SELECTION_REPAINT_SECONDS", 0):
            with self.assertRaises(RuntimeError):
                with b.selection_hidden(1):
                    raise RuntimeError("boom")
        self.assertEqual(log[-1], "select selection'")


class TestScreenPathNoNetwork(unittest.TestCase):
    def test_screen_images_make_no_network_calls(self):
        from tests.test_offline_guarantee import SocketBlocker

        uia = f"Intro.\n{OBJECT_REPLACEMENT}\nOutro."
        with SocketBlocker() as blocker:
            svc, _ = TestServiceFlows.service(self, FakeFinder(screen_found(["graphic"], uia)), text="Intro. Outro.",
                                              process="msedge.exe")
            svc.on_hotkey_pressed()
        self.assertEqual(blocker.attempts, [])
        self.assertEqual(blocker.loopback, [])


if __name__ == "__main__":
    unittest.main()
