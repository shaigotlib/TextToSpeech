"""Images that are VISIBLE ON SCREEN, located through Windows UI Automation (UIA) and captured from
the window's own pixels. Nothing is downloaded: "if you can see it, it's already on the computer".

Used by Ctrl+Alt+R when the copied selection doesn't carry an image's bytes: web pages (http(s)
<img>), Teams, PDF viewers (no image data at all). Measured on this project's test pages:
  - Chrome / Edge web pages: every <img> is a UIA Image element (Name = alt text) whose parent
    Document has a TextPattern; the selection range lists its images (GetChildren) and
    RangeFromChild + CompareEndpoints says whether an image is inside the selection. The text of the
    range marks each image with U+FFFC (object replacement character), giving the reading order.
  - Edge's PDF viewer: images are Image elements ("Unlabeled graphic"), same TextPattern behaviour.
  - Word: pictures are Image elements ("Picture 1") inside the selection (Word also puts the bytes
    on the clipboard, so this is only a fallback there).
Capture: PrintWindow(PW_RENDERFULLCONTENT) renders the window's own content, so an image partly
covered by another window is still captured cleanly (a plain screen grab would include the other
window). If that yields a blank picture, the visible screen pixels are used instead.
Coordinates: all UIA and capture calls run with per-monitor-v2 DPI awareness on the calling thread,
so rectangles are physical pixels on every monitor (no scaling guesswork); EnumDisplayMonitors gives
the monitors for clipping.

UIA needs the small pure-Python ``comtypes`` package. Without it, nothing here is used and images
without bytes are just announced (as before). No network access of any kind.
"""

import ctypes
import logging
import struct
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence, Tuple

from src.image_utils import MIN_EDGE

Rect = Tuple[int, int, int, int]  # left, top, right, bottom (physical pixels)

UIA_BUTTON = 50000
UIA_CHECKBOX = 50002
UIA_COMBOBOX = 50003
UIA_EDIT = 50004
UIA_HYPERLINK = 50005
UIA_IMAGE = 50006
UIA_LIST_ITEM = 50007
UIA_MENU_ITEM = 50011
UIA_RADIO_BUTTON = 50013
UIA_STATUS_BAR = 50017
UIA_TAB_ITEM = 50019
UIA_TEXT = 50020
UIA_TOOLTIP = 50022
UIA_TREE_ITEM = 50024
UIA_CUSTOM = 50025
UIA_GROUP = 50026
UIA_DATA_ITEM = 50029
UIA_DOCUMENT = 50030
UIA_SPLIT_BUTTON = 50031
UIA_WINDOW = 50032
UIA_PANE = 50033
UIA_HEADER_ITEM = 50035

UIA_INVOKE_PATTERN = 10000
UIA_VALUE_PATTERN = 10002
UIA_EXPAND_COLLAPSE_PATTERN = 10005
UIA_SELECTION_ITEM_PATTERN = 10010
UIA_TEXT_PATTERN = 10014
UIA_TOGGLE_PATTERN = 10015
UIA_CONTROL_TYPE_PROP = 30003
IDC_IBEAM = 32513
CURSOR_SHOWING = 1

# Controls whose text cannot be drag-selected with the mouse (buttons, dropdowns, tabs, menus, etc.).
UNSELECTABLE_CONTROL_TYPES = frozenset({
    UIA_BUTTON,
    UIA_CHECKBOX,
    UIA_COMBOBOX,
    UIA_LIST_ITEM,
    UIA_MENU_ITEM,
    UIA_RADIO_BUTTON,
    UIA_TAB_ITEM,
    UIA_TOOLTIP,
    UIA_TREE_ITEM,
    UIA_DATA_ITEM,
    UIA_SPLIT_BUTTON,
    UIA_HEADER_ITEM,
})
# Interactive non-text-selection UIA patterns (e.g. React/Electron clickable or expandable divs).
INTERACTIVE_PATTERNS = (
    UIA_EXPAND_COLLAPSE_PATTERN,
    UIA_INVOKE_PATTERN,
    UIA_TOGGLE_PATTERN,
    UIA_SELECTION_ITEM_PATTERN,
)
# Containers we never walk past or read as a single unselectable text item.
POINTER_TEXT_STOP_TYPES = frozenset({UIA_DOCUMENT, UIA_WINDOW, UIA_PANE, UIA_EDIT})
# Nested item types we don't recurse into when collecting text of an enclosing control (e.g. TreeView folders).
CHILD_TEXT_STOP_TYPES = frozenset({UIA_TREE_ITEM, UIA_LIST_ITEM, UIA_MENU_ITEM, UIA_DOCUMENT, UIA_WINDOW, UIA_EDIT})
COMPACT_GROUP_MAX_HEIGHT = 64
COMPACT_GROUP_MAX_WIDTH = 700
COMPACT_GROUP_MAX_CHARS = 250
COMPACT_GROUP_MAX_LEAVES = 12
MAX_POINTER_TEXT_CHARS = 4000
MAX_INTERACTIVE_GROUP_AREA = 300_000  # avoid reading an entire viewport div that happens to have onClick
OBJECT_REPLACEMENT = "￼"
PW_RENDERFULLCONTENT = 2
HIDE_SELECTION_REPAINT_SECONDS = 0.15
# Windows whose web content tints selected pictures (Chrome, Edge, new Outlook, Teams, Electron).
TINTING_WINDOW_CLASSES = ("Chrome_WidgetWin_1", "Chrome_WidgetWin_0")
BETWEEN_WORDS = 3
# Picture viewers whose picture is not an Image element: the element under the pointer inside
# this page IS the picture (Windows Photos: a Custom element sized exactly like the picture).
VIEWER_PAGES = ("MediaViewerPage",)
MIN_VIEWER_PICTURE = 128
SCROLLBAR_STRIP = 24  # px at the right edge of a page band ignored when trimming  # words of text before / after an image used to find it on screen
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
MIN_VISIBLE_FRACTION = 0.6  # an image in a selection less than 60% visible counts as off screen
POINTER_MIN_VISIBLE_FRACTION = 0.2  # a tall diagram the user points at directly: capture the visible part
POINTER_MIN_VISIBLE_AREA = 200 * 200  # ...or at least a 200x200 px visible region on very tall images
GRAPHIC_CONTAINER_MAX_WINDOW_FRACTION = 0.85  # never treat a whole-page background container as an image


# ---------------------------------------------------------------------------------- geometry
def width(r: Rect) -> int:
    return max(0, r[2] - r[0])


def height(r: Rect) -> int:
    return max(0, r[3] - r[1])


def area(r: Rect) -> int:
    return width(r) * height(r)


def intersect(a: Rect, b: Rect) -> Optional[Rect]:
    r = (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))
    return r if r[2] > r[0] and r[3] > r[1] else None


def contains(r: Rect, x: int, y: int) -> bool:
    return r[0] <= x < r[2] and r[1] <= y < r[3]


def scale_rect(r: Rect, scale: float) -> Rect:
    """Logical (DPI-unaware, 96 dpi) -> physical pixels for a monitor scale such as 1.25 or 1.5.
    Only needed when per-monitor DPI awareness is not available (older Windows 10)."""
    return (int(round(r[0] * scale)), int(round(r[1] * scale)), int(round(r[2] * scale)), int(round(r[3] * scale)))


def visible_rect(r: Rect, window: Optional[Rect], monitors: Sequence[Rect],
                 min_fraction: float = MIN_VISIBLE_FRACTION, min_visible_area: int = 0) -> Optional[Rect]:
    """The part of an image that is really on a monitor and inside its window, or None when less
    than ``min_fraction`` of it is visible (scrolled away, minimized, off all monitors)."""
    if area(r) == 0:
        return None
    clipped = intersect(r, window) if window else r
    if clipped is None:
        return None
    best = None
    for m in monitors:
        part = intersect(clipped, m)
        if part and (best is None or area(part) > area(best)):
            best = part
    if best is None:
        return None
    vis_area = area(best)
    if vis_area < min_fraction * area(r) and not (min_visible_area and vis_area >= min_visible_area):
        return None
    return best


@dataclass
class ScreenImage:
    """An image element found on screen. ``rect`` is in physical pixels."""

    name: str
    rect: Rect
    offscreen: bool = False
    hwnd: int = 0  # top-level window that shows it
    position: int = 0  # order inside the selection / document
    trim: bool = False  # a band located between two text lines: trim the page background around it
    from_pointer: bool = False  # explicitly targeted under the mouse pointer (relax offscreen/tall-image clipping)


@dataclass
class SelectionImages:
    images: List[ScreenImage] = field(default_factory=list)
    text: str = ""  # the selection's UIA text, with U+FFFC where each image is


# ---------------------------------------------------------------------------------- Win32 helpers
@contextmanager
def per_monitor_dpi():
    """Per-monitor-v2 DPI awareness for the current thread only (UIA rects and capture then use
    physical pixels on every monitor). Restored afterwards."""
    user32 = ctypes.windll.user32
    prev = None
    try:
        fn = user32.SetThreadDpiAwarenessContext
        fn.restype = ctypes.c_void_p
        fn.argtypes = [ctypes.c_void_p]
        prev = fn(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    except Exception:
        prev = None
    try:
        yield
    finally:
        if prev:
            try:
                user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(prev))
            except Exception:
                pass


def monitor_rects() -> List[Rect]:
    try:
        import win32api

        return [tuple(m[2]) for m in win32api.EnumDisplayMonitors()]
    except Exception:
        return []


def window_rect(hwnd: int) -> Optional[Rect]:
    try:
        import win32gui

        return tuple(win32gui.GetWindowRect(hwnd))
    except Exception:
        return None


def root_window(hwnd: int) -> int:
    try:
        return ctypes.windll.user32.GetAncestor(hwnd, 2) or hwnd  # GA_ROOT
    except Exception:
        return hwnd


def bmp_file(width_px: int, height_px: int, bgrx_top_down: bytes) -> bytes:
    """A 32-bit top-down BMP file from raw BGRX pixels (no Pillow needed)."""
    header = struct.pack("<IiiHHIIiiII", 40, width_px, -height_px, 1, 32, 0, len(bgrx_top_down), 2835, 2835, 0, 0)
    return b"BM" + struct.pack("<IHHI", 14 + 40 + len(bgrx_top_down), 0, 0, 54) + header + bgrx_top_down


def mostly_blank(bgrx: bytes, samples: int = 400) -> bool:
    """True for an all-black / single-colour capture (PrintWindow failed for this window)."""
    n = len(bgrx) // 4
    if n == 0:
        return True
    step = max(1, n // samples)
    seen = {bgrx[i * 4:i * 4 + 3] for i in range(0, n, step)}
    return len(seen) <= 2


def capture_rect(hwnd: int, rect: Rect) -> Optional[bytes]:
    """BMP bytes of ``rect`` (physical screen pixels) rendered from window ``hwnd``.
    PrintWindow first (works when the window is partly covered); the screen pixels otherwise."""
    import win32con
    import win32gui
    import win32ui

    w, h = width(rect), height(rect)
    if w <= 0 or h <= 0:
        return None
    win = window_rect(hwnd) if hwnd else None

    def grab(source_dc, src_x, src_y):
        mem = source_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(source_dc, w, h)
        mem.SelectObject(bmp)
        mem.BitBlt((0, 0), (w, h), source_dc, (src_x, src_y), win32con.SRCCOPY)
        bits = bmp.GetBitmapBits(True)
        mem.DeleteDC()
        win32gui.DeleteObject(bmp.GetHandle())
        return bits

    if hwnd and win:
        ww, wh = width(win), height(win)
        hdc = win32gui.GetWindowDC(hwnd)
        src = win32ui.CreateDCFromHandle(hdc)
        full_dc = src.CreateCompatibleDC()
        full = win32ui.CreateBitmap()
        try:
            full.CreateCompatibleBitmap(src, ww, wh)
            full_dc.SelectObject(full)
            if ctypes.windll.user32.PrintWindow(hwnd, full_dc.GetSafeHdc(), PW_RENDERFULLCONTENT):
                bits = grab(full_dc, rect[0] - win[0], rect[1] - win[1])
                if not mostly_blank(bits):
                    return bmp_file(w, h, bits)
                logging.info("PrintWindow gave a blank picture; using the screen pixels instead.")
        finally:
            full_dc.DeleteDC()
            win32gui.DeleteObject(full.GetHandle())
            src.DeleteDC()
            win32gui.ReleaseDC(hwnd, hdc)
    screen_hdc = win32gui.GetDC(0)
    screen = win32ui.CreateDCFromHandle(screen_hdc)
    try:
        bits = grab(screen, rect[0], rect[1])
    finally:
        screen.DeleteDC()
        win32gui.ReleaseDC(0, screen_hdc)
    return None if mostly_blank(bits) else bmp_file(w, h, bits)


def trim_background(bmp: bytes, tolerance: int = 12, margin: int = 2) -> Optional[bytes]:
    """Crop a captured band to its content: everything that differs from the background colour
    (the top-left pixel). None when the content touches the band's top or bottom edge: the
    picture continues beyond it (beside text in a table, or cut by the window edge) and only part
    of it would be read. Unchanged when Pillow is missing or nothing stands out."""
    try:
        import io

        from PIL import Image, ImageChops

        im = Image.open(io.BytesIO(bmp)).convert("RGB")
        bg = Image.new("RGB", im.size, im.getpixel((0, 0)))
        diff = ImageChops.difference(im, bg).convert("L").point(lambda v: 255 if v > tolerance else 0)
        if im.width > 4 * SCROLLBAR_STRIP:  # a band across the page may end in the scroll bar
            diff.paste(0, (im.width - SCROLLBAR_STRIP, 0, im.width, im.height))
        box = diff.getbbox()
        if not box:
            return bmp
        if box[1] == 0 or box[3] >= im.height:
            logging.info("Picture located between text lines is only partly visible; skipped.")
            return None
        box = (max(0, box[0] - margin), max(0, box[1] - margin), min(im.width, box[2] + margin),
               min(im.height, box[3] + margin))
        out = io.BytesIO()
        im.crop(box).save(out, "BMP")
        return out.getvalue()
    except Exception as e:
        logging.debug(f"Background trim skipped: {e!r}")
        return bmp


# ---------------------------------------------------------------------------------- UIA
class UiaUnavailable(Exception):
    pass


def comtypes_available() -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec("comtypes") is not None
    except Exception:
        return False


class UiaBackend:
    """Real UI Automation (via comtypes). One instance per thread is not required: COM is
    initialized on every call's thread."""

    def __init__(self, client=None, module=None):
        self._uia = client  # tests inject a fake IUIAutomation + UIAutomationClient module
        self._mod = module
        self._injected = client is not None
        self._lock = threading.Lock()

    def _client(self):
        if self._injected:
            return self._uia, self._mod
        import comtypes
        import comtypes.client

        try:
            comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
        except OSError:
            pass  # already initialized on this thread
        with self._lock:
            if self._uia is None:
                comtypes.client.GetModule("UIAutomationCore.dll")
                from comtypes.gen import UIAutomationClient as UIA

                self._mod = UIA
                self._uia = comtypes.client.CreateObject(UIA.CUIAutomation, interface=UIA.IUIAutomation)
        return self._uia, self._mod

    @staticmethod
    def _rect(e) -> Rect:
        r = e.CurrentBoundingRectangle
        return (r.left, r.top, r.right, r.bottom)

    def _text_pattern(self, element, UIA):
        try:
            p = element.GetCurrentPattern(UIA_TEXT_PATTERN)
            return p.QueryInterface(UIA.IUIAutomationTextPattern) if p else None
        except Exception:
            return None

    def _has_selection(self, tp) -> bool:
        try:
            sel = tp.GetSelection()
            return bool(sel.Length) and bool((sel.GetElement(0).GetText(64) or "").strip())
        except Exception:
            return False

    def _document_with_selection(self, uia, UIA, hwnd: int = 0):
        """The document holding the user's selection: the focused element's nearest ancestor with a
        TextPattern and a non-empty selection; otherwise (focus elsewhere or not reported) any
        Document of window ``hwnd`` with a non-empty selection."""
        walker = uia.RawViewWalker
        try:
            e = uia.GetFocusedElement()
        except Exception:
            e = None
        for _ in range(40):
            if not e:
                break
            tp = self._text_pattern(e, UIA)
            if tp is not None and self._has_selection(tp):
                if not hwnd or self._native_root(e, uia) == root_window(hwnd):
                    return e, tp
                break
            e = walker.GetParentElement(e)
        if hwnd:
            top = uia.ElementFromHandle(hwnd)
            docs = top.FindAll(UIA.TreeScope_Descendants, uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, UIA_DOCUMENT))
            for i in range(docs.Length if docs else 0):
                d = docs.GetElement(i)
                tp = self._text_pattern(d, UIA)
                if tp is not None and self._has_selection(tp):
                    return d, tp
        return None, None

    def _native_root(self, e, uia) -> int:
        walker = uia.RawViewWalker
        for _ in range(60):
            if not e:
                break
            try:
                h = e.CurrentNativeWindowHandle
            except Exception:
                h = 0
            if h:
                return root_window(h)
            e = walker.GetParentElement(e)
        return 0

    def selection_images(self, foreground_hwnd: int = 0) -> SelectionImages:
        uia, UIA = self._client()
        doc, tp = self._document_with_selection(uia, UIA, foreground_hwnd)
        if tp is None:
            return SelectionImages()
        sel = tp.GetSelection().GetElement(0)
        text = sel.GetText(-1) or ""
        found = []
        kids = sel.GetChildren()
        for i in range(kids.Length if kids else 0):
            e = kids.GetElement(i)
            if e.CurrentControlType == UIA_IMAGE:
                found.append(e)
        if not found:  # some providers don't list children: test every image of the document
            images = doc.FindAll(UIA.TreeScope_Descendants, uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, UIA_IMAGE))
            for i in range(images.Length if images else 0):
                e = images.GetElement(i)
                try:
                    r = tp.RangeFromChild(e)
                    if sel.CompareEndpoints(0, r, 0) <= 0 and sel.CompareEndpoints(1, r, 1) >= 0:
                        found.append(e)
                except Exception:
                    continue
        hwnd = foreground_hwnd or self._native_root(doc, uia)
        out = []
        for n, e in enumerate(found):
            out.append(ScreenImage(name=e.CurrentName or "", rect=self._rect(e), offscreen=bool(e.CurrentIsOffscreen),
                                   hwnd=hwnd, position=n))
        return SelectionImages(out, text)

    @staticmethod
    def _first_rect(rng) -> Optional[Rect]:
        """The first line rectangle of a text range ((left, top, width, height) quadruples)."""
        try:
            vals = list(rng.GetBoundingRectangles() or [])
        except Exception:
            return None
        if len(vals) < 4:
            return None
        left, top, w, h = (int(round(v)) for v in vals[:4])
        return (left, top, left + w, top + h)

    def region_between(self, foreground_hwnd: int, before: str, after: str) -> Optional[Rect]:
        """Where an image WITHOUT an accessibility element is shown (web pages and e-mail drop
        pictures with an empty alt text from the tree): the band between the line holding the
        last words before it and the line holding the first words after it, across the document.
        None when either text is not on screen."""
        uia, UIA = self._client()
        doc, tp = self._document_with_selection(uia, UIA, foreground_hwnd)
        if tp is None or not before.split() or not after.split():
            return None
        sel = tp.GetSelection().GetElement(0)
        tail = " ".join(before.split()[-BETWEEN_WORDS:])
        head = " ".join(after.split()[:BETWEEN_WORDS])
        r_before = sel.FindText(tail, 1, 1)  # backward: the occurrence nearest the end
        r_after = sel.FindText(head, 0, 1)
        if not r_before or not r_after:
            return None
        a, b = self._first_rect(r_before), self._first_rect(r_after)
        if a is None or b is None:
            return None
        doc_rect = self._rect(doc)
        top, bottom = a[3], b[1]
        if bottom - top < MIN_EDGE:
            return None
        return intersect((doc_rect[0], top, doc_rect[2], bottom), doc_rect)

    @contextmanager
    def selection_hidden(self, foreground_hwnd: int):
        """Collapse the selection while pictures are captured, then select the same range again.
        Chromium paints selected pictures with the highlight colour over them (only ~17 % of the
        picture is left visible), which ruins reading them; with the selection collapsed for a
        moment (one repaint, ~0.15 s) they are captured as shown normally."""
        saved = None
        try:
            uia, UIA = self._client()
            doc, tp = self._document_with_selection(uia, UIA, foreground_hwnd)
            if tp is not None:
                sel = tp.GetSelection().GetElement(0)
                visible = tp.GetVisibleRanges()
                n = visible.Length if visible else 0
                # Selecting again scrolls the selection's end into view: only hide a selection
                # whose end is on screen (the usual mouse selection), so nothing ever scrolls.
                end_on_screen = n > 0 and sel.CompareEndpoints(1, visible.GetElement(0), 0) >= 0                     and sel.CompareEndpoints(1, visible.GetElement(n - 1), 1) <= 0
                if not end_on_screen:
                    logging.info("The selection continues off screen: pictures are captured with the selection "
                                 "highlight over them.")
                else:
                    saved = sel.Clone()
                    caret = visible.GetElement(0).Clone()
                    caret.MoveEndpointByRange(1, caret, 0)  # End := Start: a caret on screen, no highlight
                    caret.Select()
                    time.sleep(HIDE_SELECTION_REPAINT_SECONDS)
        except Exception as e:
            logging.info(f"Could not hide the selection for the capture: {e!r}")
            saved = None
        try:
            yield
        finally:
            if saved is not None:
                try:
                    saved.Select()
                except Exception as e:
                    logging.warning(f"Could not restore the selection after the capture: {e!r}")

    def image_at(self, x: int, y: int) -> Optional[ScreenImage]:
        """The image element under the point: the hit element or an ancestor if it is an image,
        otherwise the smallest image of that window whose rectangle contains the point (web pages
        sometimes put a transparent overlay above pictures), else a viewer picture (Windows Photos)
        or a textless graphic container (web pages with <img alt=""> omitted from UIA)."""
        uia, UIA = self._client()
        hit = uia.ElementFromPoint(UIA.tagPOINT(x, y))
        if not hit:
            return None
        walker = uia.RawViewWalker
        e = hit
        for _ in range(3):
            if not e:
                break
            if e.CurrentControlType == UIA_IMAGE:
                return ScreenImage(e.CurrentName or "", self._rect(e), bool(e.CurrentIsOffscreen),
                                   self._native_root(e, uia), from_pointer=True)
            e = walker.GetParentElement(e)
        hwnd = self._native_root(hit, uia)
        if not hwnd:
            return None
        top = uia.ElementFromHandle(hwnd)
        images = top.FindAll(UIA.TreeScope_Descendants, uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, UIA_IMAGE))
        best = None
        best_offscreen = None
        for i in range(images.Length if images else 0):
            e = images.GetElement(i)
            r = self._rect(e)
            if not contains(r, x, y):
                continue
            cand = ScreenImage(e.CurrentName or "", r, bool(e.CurrentIsOffscreen), hwnd, from_pointer=True)
            if not cand.offscreen:
                if best is None or area(r) < area(best.rect):
                    best = cand
            elif best_offscreen is None or area(r) < area(best_offscreen.rect):
                best_offscreen = cand
        return (best or best_offscreen
                or self._viewer_picture(hit, walker, hwnd, x, y)
                or self._graphic_container_at(hit, walker, top, hwnd, x, y))

    def _viewer_picture(self, hit, walker, hwnd: int, x: int, y: int) -> Optional[ScreenImage]:
        """The picture shown by a viewer that doesn't expose it as an Image (Windows Photos)."""
        e = hit
        for _ in range(6):
            if not e:
                return None
            if (e.CurrentName or "") in VIEWER_PAGES:
                r = self._rect(hit)
                if contains(r, x, y) and width(r) >= MIN_VIEWER_PICTURE and height(r) >= MIN_VIEWER_PICTURE \
                        and hit is not e:
                    return ScreenImage("", r, False, hwnd, from_pointer=True)
                return None
            e = walker.GetParentElement(e)
        return None

    def _graphic_container_at(self, hit, walker, top, hwnd: int, x: int, y: int) -> Optional[ScreenImage]:
        """A textless graphic wrapper under the pointer (e.g. <div class="..."><img alt=""></div>
        or an <svg> block that Chromium omits from the UIA tree). Empty solid-colour containers are
        filtered out later by capture_rect's mostly_blank() check."""
        try:
            win_area = area(self._rect(top)) if top else 0
        except Exception:
            win_area = 0
        e = hit
        for _ in range(2):
            if not e:
                return None
            try:
                ctype = e.CurrentControlType
                r = self._rect(e)
                name = self._clean_text(getattr(e, "CurrentName", ""))
            except Exception:
                return None
            if ctype in (UIA_GROUP, UIA_CUSTOM) and not name and contains(r, x, y) \
                    and width(r) >= MIN_VIEWER_PICTURE and height(r) >= MIN_VIEWER_PICTURE \
                    and (not win_area or area(r) < GRAPHIC_CONTAINER_MAX_WINDOW_FRACTION * win_area) \
                    and not self._has_interactive_pattern(e) and not self._has_interactive_child(e, walker) \
                    and not self._collect_child_texts(e, walker, max_nodes=25, max_depth=4):
                return ScreenImage("", r, False, hwnd, from_pointer=True)
            try:
                e = walker.GetParentElement(e)
            except Exception:
                return None
        return None

    def single_window_image(self, foreground_hwnd: int) -> Optional[ScreenImage]:
        """When a window displays a single prominent visible Image (for example a standalone
        .png/.jpg tab in Chrome/Edge where Ctrl+A yields no TextPattern selection), return it."""
        if not foreground_hwnd:
            return None
        uia, UIA = self._client()
        top = uia.ElementFromHandle(foreground_hwnd)
        if not top:
            return None
        images = top.FindAll(UIA.TreeScope_Descendants, uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, UIA_IMAGE))
        prominent: List[ScreenImage] = []
        for i in range(images.Length if images else 0):
            e = images.GetElement(i)
            r = self._rect(e)
            if width(r) >= MIN_VIEWER_PICTURE and height(r) >= MIN_VIEWER_PICTURE:
                prominent.append(ScreenImage(e.CurrentName or "", r, bool(e.CurrentIsOffscreen),
                                             foreground_hwnd, from_pointer=True))
                if len(prominent) > 1:
                    return None
        return prominent[0] if len(prominent) == 1 else None

    # ------------------------------------------------------------------ unselectable text under pointer
    @staticmethod
    def _clean_text(text: Optional[str]) -> str:
        if not text:
            return ""
        cleaned = text.replace(OBJECT_REPLACEMENT, " ")
        return " ".join(cleaned.split()).strip()

    def _has_interactive_pattern(self, element) -> bool:
        for pid in INTERACTIVE_PATTERNS:
            try:
                if element.GetCurrentPattern(pid):
                    return True
            except Exception:
                continue
        return False

    def _value_of(self, element, UIA) -> str:
        try:
            p = element.GetCurrentPattern(UIA_VALUE_PATTERN)
            if not p:
                return ""
            vp = p.QueryInterface(UIA.IUIAutomationValuePattern) if hasattr(UIA, "IUIAutomationValuePattern") else p
            return self._clean_text(getattr(vp, "CurrentValue", "") or "")
        except Exception:
            return ""

    def _has_selectable_text_ancestor(self, element, walker, UIA) -> bool:
        """True if ``element`` or an ancestor is an Edit box or exposes a selectable TextPattern."""
        e = element
        for _ in range(40):
            if not e:
                return False
            try:
                ctype = e.CurrentControlType
            except Exception:
                ctype = 0
            if ctype == UIA_EDIT:
                return True
            tp = self._text_pattern(e, UIA)
            if tp is not None:
                try:
                    sel_mode = getattr(tp, "SupportedTextSelection", 1)
                    if sel_mode != 0:
                        return True
                except Exception:
                    return True
            try:
                e = walker.GetParentElement(e)
            except Exception:
                return False
        return False

    def _has_edit_ancestor(self, element, walker) -> bool:
        e = element
        for _ in range(10):
            if not e:
                return False
            try:
                if e.CurrentControlType == UIA_EDIT:
                    return True
                if e.CurrentControlType in (UIA_DOCUMENT, UIA_WINDOW):
                    return False
                e = walker.GetParentElement(e)
            except Exception:
                return False
        return False

    def _collect_child_texts(self, root, walker, max_nodes: int = 60, max_depth: int = 6) -> List[str]:
        """Visible descendant Text labels of ``root`` in reading order (never recursing into nested items)."""
        if not hasattr(walker, "GetFirstChildElement") or not hasattr(walker, "GetNextSiblingElement"):
            return []
        pieces: List[str] = []
        visited = 0

        def walk(node, depth: int):
            nonlocal visited
            if depth > max_depth or visited >= max_nodes:
                return
            try:
                child = walker.GetFirstChildElement(node)
            except Exception:
                return
            while child and visited < max_nodes:
                visited += 1
                try:
                    offscreen = bool(child.CurrentIsOffscreen)
                    ctype = child.CurrentControlType
                except Exception:
                    offscreen, ctype = False, 0
                if not offscreen and ctype not in CHILD_TEXT_STOP_TYPES:
                    if ctype == UIA_TEXT:
                        t = self._clean_text(getattr(child, "CurrentName", ""))
                        if t:
                            pieces.append(t)
                    else:
                        walk(child, depth + 1)
                try:
                    child = walker.GetNextSiblingElement(child)
                except Exception:
                    break

        walk(root, 1)
        return pieces

    def _has_interactive_child(self, element, walker) -> bool:
        """True when ``element`` directly wraps distinct interactive controls (e.g. a toolbar row)."""
        if not hasattr(walker, "GetFirstChildElement") or not hasattr(walker, "GetNextSiblingElement"):
            return False
        try:
            child = walker.GetFirstChildElement(element)
        except Exception:
            return False
        seen = 0
        while child and seen < 20:
            seen += 1
            try:
                ctype = child.CurrentControlType
                if ctype in UNSELECTABLE_CONTROL_TYPES or ctype in (UIA_HYPERLINK, UIA_EDIT):
                    return True
                if self._has_interactive_pattern(child):
                    return True
                child = walker.GetNextSiblingElement(child)
            except Exception:
                break
        return False

    def _promote_compact_group(self, element, walker) -> object:
        """For an unselectable Text span inside a compact single-line pill/badge Group (such as
        '4 files changed +253 -24' built from sibling spans), promote to that pill Group so the
        whole label is read rather than only one span."""
        target = element
        for _ in range(3):
            try:
                parent = walker.GetParentElement(target)
            except Exception:
                break
            if not parent:
                break
            try:
                ctype = parent.CurrentControlType
                r = self._rect(parent)
            except Exception:
                break
            if ctype not in (UIA_GROUP, UIA_CUSTOM):
                break
            if not (0 < height(r) <= COMPACT_GROUP_MAX_HEIGHT and 0 < width(r) <= COMPACT_GROUP_MAX_WIDTH):
                break
            if self._has_interactive_child(parent, walker):
                break
            leaves = self._collect_child_texts(parent, walker, max_nodes=30, max_depth=4)
            joined = " ".join(leaves)
            if not leaves or len(leaves) > COMPACT_GROUP_MAX_LEAVES or len(joined) > COMPACT_GROUP_MAX_CHARS:
                break
            target = parent
        return target

    def _element_text(self, element, walker, UIA) -> Optional[str]:
        """Readable text of ``element`` combining Name, child Text spans, and Value without duplication."""
        try:
            name = self._clean_text(getattr(element, "CurrentName", ""))
            ctype = element.CurrentControlType
        except Exception:
            name, ctype = "", 0
        leaves = [] if ctype == UIA_TEXT else self._collect_child_texts(element, walker)
        child_text = self._clean_text(" ".join(leaves))
        if child_text:
            if not name or name.lower() in child_text.lower():
                chosen = child_text
            elif child_text.lower() in name.lower():
                chosen = name
            else:
                chosen = child_text  # prefer the actual visible inner text over a separate aria-label
        else:
            chosen = name
        # Never append a hyperlink's target URL/URI to its visible text label when reading hovered text.
        value = self._value_of(element, UIA) if ctype not in (UIA_EDIT, UIA_HYPERLINK) else ""
        if value and chosen and value.strip().lower().startswith(
            ("http://", "https://", "mailto:", "tel:", "ftp://", "file://", "javascript:")
        ):
            value = ""
        if value and value.lower() not in chosen.lower():
            chosen = f"{chosen} {value}".strip() if chosen else value
        chosen = self._clean_text(chosen)
        if not chosen or len(chosen) > MAX_POINTER_TEXT_CHARS or not any(c.isalnum() for c in chosen):
            return None
        return chosen

    def unselectable_text_at(self, x: int, y: int, cursor_is_ibeam: bool = False) -> Optional[str]:
        """Text of an unselectable UI element at ``(x, y)`` (buttons, dropdowns, tabs, menus,
        clickable/expandable controls, static dialog labels, or CSS user-select:none elements
        where the cursor is not an I-beam), or None when the pointer is over selectable text or
        empty background."""
        uia, UIA = self._client()
        hit = uia.ElementFromPoint(UIA.tagPOINT(x, y))
        if not hit:
            return None
        try:
            hit_type = hit.CurrentControlType
            if hit_type in POINTER_TEXT_STOP_TYPES or bool(hit.CurrentIsOffscreen):
                return None
        except Exception:
            return None
        walker = uia.RawViewWalker
        if self._has_edit_ancestor(hit, walker):
            return None

        # 1. Enclosing inherently unselectable UI control (button, dropdown, menu item, tab, etc.,
        #    or a custom/group element exposing ExpandCollapse/Invoke/Toggle/SelectionItem).
        e = hit
        for _ in range(6):
            if not e:
                break
            try:
                ctype = e.CurrentControlType
            except Exception:
                break
            if ctype in POINTER_TEXT_STOP_TYPES:
                break
            if ctype in UNSELECTABLE_CONTROL_TYPES:
                return self._element_text(e, walker, UIA)
            if ctype == UIA_HYPERLINK and not cursor_is_ibeam:
                return self._element_text(e, walker, UIA)
            if ctype != UIA_HYPERLINK and self._text_pattern(e, UIA) is None and self._has_interactive_pattern(e):
                try:
                    r = self._rect(e)
                except Exception:
                    r = (0, 0, 0, 0)
                if area(r) == 0 or area(r) <= MAX_INTERACTIVE_GROUP_AREA:
                    return self._element_text(e, walker, UIA)
            try:
                e = walker.GetParentElement(e)
            except Exception:
                break

        # 2. Static/unselectable text outside any selectable TextPattern (native dialogs, labels)
        #    OR inside a Document where the mouse cursor is NOT an I-beam (CSS user-select: none).
        if hit_type == UIA_TEXT:
            selectable_doc = self._has_selectable_text_ancestor(hit, walker, UIA)
            if not selectable_doc or not cursor_is_ibeam:
                target = self._promote_compact_group(hit, walker)
                return self._element_text(target, walker, UIA)
        elif hit_type in (UIA_GROUP, UIA_CUSTOM) and not cursor_is_ibeam:
            try:
                r = self._rect(hit)
            except Exception:
                r = (0, 0, 0, 0)
            if 0 < height(r) <= COMPACT_GROUP_MAX_HEIGHT and 0 < width(r) <= COMPACT_GROUP_MAX_WIDTH \
                    and not self._has_interactive_child(hit, walker):
                return self._element_text(hit, walker, UIA)
        return None


def cursor_pos() -> Tuple[int, int]:
    import ctypes.wintypes as wt

    pt = wt.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def cursor_is_ibeam() -> bool:
    """True when Windows is currently showing the standard I-beam text-selection cursor."""
    import ctypes.wintypes as wt

    class CURSORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wt.DWORD), ("flags", wt.DWORD), ("hCursor", wt.HANDLE), ("ptScreenPos", wt.POINT)]

    try:
        u32 = ctypes.windll.user32
        ci = CURSORINFO(cbSize=ctypes.sizeof(CURSORINFO))
        if not u32.GetCursorInfo(ctypes.byref(ci)) or not (ci.flags & CURSOR_SHOWING):
            return False
        u32.LoadCursorW.restype = wt.HANDLE
        u32.LoadCursorW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
        return ci.hCursor == u32.LoadCursorW(0, IDC_IBEAM)
    except Exception:
        return False


class ScreenImageFinder:
    """Locates and captures on-screen images. Every method is safe to call without comtypes (it
    then finds nothing) and never raises."""

    def __init__(self, backend=None, capture: Callable[[int, Rect], Optional[bytes]] = capture_rect,
                 monitors: Callable[[], List[Rect]] = monitor_rects,
                 window_rect_of: Callable[[int], Optional[Rect]] = window_rect,
                 cursor: Callable[[], Tuple[int, int]] = cursor_pos,
                 available: Callable[[], bool] = comtypes_available,
                 is_ibeam: Callable[[], bool] = cursor_is_ibeam):
        self._backend = backend
        self._capture = capture
        self._monitors = monitors
        self._window_rect = window_rect_of
        self._cursor = cursor
        self._available = available
        self._is_ibeam = is_ibeam

    @property
    def backend(self):
        if self._backend is None:
            self._backend = UiaBackend()
        return self._backend

    def available(self) -> bool:
        return self._backend is not None or self._available()

    def selection_images(self, foreground_hwnd: int = 0) -> SelectionImages:
        if not self.available():
            return SelectionImages()
        try:
            with per_monitor_dpi():
                t0 = time.perf_counter()
                found = self.backend.selection_images(foreground_hwnd)
                logging.info(f"UIA: {len(found.images)} image(s) in the selection ({time.perf_counter() - t0:.2f}s).")
                return found
        except Exception as e:
            logging.info(f"UIA selection lookup failed: {e!r}")
            return SelectionImages()

    def image_between(self, foreground_hwnd: int, before: str, after: str) -> Optional[ScreenImage]:
        """An image the accessibility tree doesn't list, located between two pieces of text."""
        if not self.available():
            return None
        try:
            with per_monitor_dpi():
                rect = self.backend.region_between(foreground_hwnd, before, after)
        except Exception as e:
            logging.info(f"UIA text-range lookup failed: {e!r}")
            return None
        if rect is None:
            return None
        return ScreenImage("", rect, False, foreground_hwnd or 0, trim=True)

    @contextmanager
    def capturing(self, foreground_hwnd: int):
        """Context for capturing the selection's pictures: hides a browser's selection highlight."""
        cm = None
        if self.available():
            try:
                cm = self.backend.selection_hidden(foreground_hwnd)
                cm.__enter__()
            except Exception as e:
                logging.info(f"Selection not hidden: {e!r}")
                cm = None
        try:
            yield
        finally:
            if cm is not None:
                cm.__exit__(None, None, None)

    def image_under_cursor(self) -> Optional[ScreenImage]:
        if not self.available():
            return None
        try:
            with per_monitor_dpi():
                x, y = self._cursor()
                return self.backend.image_at(x, y)
        except Exception as e:
            logging.info(f"UIA pointer lookup failed: {e!r}")
            return None

    def unselectable_text_under_cursor(self) -> Optional[str]:
        """Text of an unselectable UI element under the mouse pointer, or None."""
        if not self.available():
            return None
        try:
            with per_monitor_dpi():
                x, y = self._cursor()
                return self.backend.unselectable_text_at(x, y, cursor_is_ibeam=self._is_ibeam())
        except Exception as e:
            logging.info(f"UIA pointer text lookup failed: {e!r}")
            return None

    def single_window_image(self, foreground_hwnd: int = 0) -> Optional[ScreenImage]:
        """A single prominent Image element shown by ``foreground_hwnd`` (e.g. a standalone image tab)."""
        if not self.available() or not foreground_hwnd:
            return None
        try:
            with per_monitor_dpi():
                return self.backend.single_window_image(foreground_hwnd)
        except Exception as e:
            logging.info(f"UIA single-window image lookup failed: {e!r}")
            return None

    def capture(self, img: ScreenImage) -> Optional[bytes]:
        """BMP bytes of the image as shown, or None when it is off screen, too small or blank."""
        if img.offscreen and not img.from_pointer:
            return None
        try:
            with per_monitor_dpi():
                win = self._window_rect(img.hwnd) if img.hwnd else None
                if img.from_pointer:
                    vis = visible_rect(img.rect, win, self._monitors(),
                                       min_fraction=POINTER_MIN_VISIBLE_FRACTION,
                                       min_visible_area=POINTER_MIN_VISIBLE_AREA)
                else:
                    vis = visible_rect(img.rect, win, self._monitors())
                if vis is None or width(vis) < MIN_EDGE or height(vis) < MIN_EDGE:
                    return None
                data = self._capture(img.hwnd, vis)
                return trim_background(data) if data and img.trim else data
        except Exception as e:
            logging.info(f"Screen capture failed: {e!r}")
            return None
