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

UIA_IMAGE = 50006
UIA_DOCUMENT = 50030
UIA_TEXT_PATTERN = 10014
UIA_CONTROL_TYPE_PROP = 30003
OBJECT_REPLACEMENT = "￼"
PW_RENDERFULLCONTENT = 2
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
MIN_VISIBLE_FRACTION = 0.6  # an image less than 60% visible counts as off screen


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


def visible_rect(r: Rect, window: Optional[Rect], monitors: Sequence[Rect]) -> Optional[Rect]:
    """The part of an image that is really on a monitor and inside its window, or None when less
    than MIN_VISIBLE_FRACTION of it is visible (scrolled away, minimized, off all monitors)."""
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
    if best is None or area(best) < MIN_VISIBLE_FRACTION * area(r):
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

    def image_at(self, x: int, y: int) -> Optional[ScreenImage]:
        """The image element under the point: the hit element or an ancestor if it is an image,
        otherwise the smallest image of that window whose rectangle contains the point (web pages
        sometimes put a transparent overlay above pictures)."""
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
                return ScreenImage(e.CurrentName or "", self._rect(e), bool(e.CurrentIsOffscreen), self._native_root(e, uia))
            e = walker.GetParentElement(e)
        hwnd = self._native_root(hit, uia)
        if not hwnd:
            return None
        top = uia.ElementFromHandle(hwnd)
        images = top.FindAll(UIA.TreeScope_Descendants, uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, UIA_IMAGE))
        best = None
        for i in range(images.Length if images else 0):
            e = images.GetElement(i)
            r = self._rect(e)
            if contains(r, x, y) and not e.CurrentIsOffscreen and (best is None or area(r) < area(best.rect)):
                best = ScreenImage(e.CurrentName or "", r, False, hwnd)
        return best


def cursor_pos() -> Tuple[int, int]:
    import ctypes.wintypes as wt

    pt = wt.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


class ScreenImageFinder:
    """Locates and captures on-screen images. Every method is safe to call without comtypes (it
    then finds nothing) and never raises."""

    def __init__(self, backend=None, capture: Callable[[int, Rect], Optional[bytes]] = capture_rect,
                 monitors: Callable[[], List[Rect]] = monitor_rects,
                 window_rect_of: Callable[[int], Optional[Rect]] = window_rect,
                 cursor: Callable[[], Tuple[int, int]] = cursor_pos,
                 available: Callable[[], bool] = comtypes_available):
        self._backend = backend
        self._capture = capture
        self._monitors = monitors
        self._window_rect = window_rect_of
        self._cursor = cursor
        self._available = available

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

    def capture(self, img: ScreenImage) -> Optional[bytes]:
        """BMP bytes of the image as shown, or None when it is off screen, too small or blank."""
        if img.offscreen:
            return None
        try:
            with per_monitor_dpi():
                vis = visible_rect(img.rect, self._window_rect(img.hwnd) if img.hwnd else None, self._monitors())
                if vis is None or width(vis) < MIN_EDGE or height(vis) < MIN_EDGE:
                    return None
                return self._capture(img.hwnd, vis)
        except Exception as e:
            logging.info(f"Screen capture failed: {e!r}")
            return None
