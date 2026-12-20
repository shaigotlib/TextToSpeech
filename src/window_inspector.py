"""Inspects the currently focused Windows application window (100% local, zero network).

Builds a ``WindowSnapshot`` scoped strictly to the foreground window (``hwnd``):
- application name, window title, and physical bounding rectangle;
- spatial UI Automation regions (menus, toolbars, tabs, navigation/lists/trees with selected
  items, documents/editors, status bar) labeled by relative position (left, top, center, right,
  bottom) so both ``Ctrl+Alt+D`` and ``Ctrl+Alt+L`` share clear, grounded keywords;
- paragraphs / text content extracted from the focused window's Document / Edit / Text controls;
- visible images (``>= 64x64`` px) inside the focused window with their positions and alt text;
- an in-memory BMP screenshot of the focused window for the optional local vision model.
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

from src.image_utils import MIN_EDGE
from src.screen_images import (
    OBJECT_REPLACEMENT,
    Rect,
    ScreenImage,
    UIA_BUTTON,
    UIA_DOCUMENT,
    UIA_EDIT,
    UIA_IMAGE,
    UIA_LIST_ITEM,
    UIA_MENU_ITEM,
    UIA_SELECTION_ITEM_PATTERN,
    UIA_STATUS_BAR,
    UIA_TAB_ITEM,
    UIA_TEXT,
    UIA_TEXT_PATTERN,
    UIA_TREE_ITEM,
    UIA_VALUE_PATTERN,
    UiaBackend,
    capture_rect,
    comtypes_available,
    height,
    monitor_rects,
    per_monitor_dpi,
    visible_rect,
    width,
    window_rect,
)

UIA_LIST = 50008
UIA_MENU = 50009
UIA_MENU_BAR = 50010
UIA_TAB = 50018
UIA_TOOLBAR = 50021
UIA_TREE = 50023
UIA_DATA_GRID = 50028
UIA_DATA_ITEM = 50029
UIA_TABLE = 50036

MAX_WALK_NODES = 650
MAX_WALK_DEPTH = 14
MAX_REGION_ITEMS = 60
MAX_DOC_CHARS = 40_000
MAX_PARAGRAPHS = 150
MAX_WINDOW_IMAGES = 12

FRIENDLY_APPS = {
    "notepad": "Notepad",
    "notepad++": "Notepad++",
    "outlook": "Microsoft Outlook",
    "olk": "Microsoft Outlook",
    "winword": "Microsoft Word",
    "excel": "Microsoft Excel",
    "powerpnt": "Microsoft PowerPoint",
    "chrome": "Google Chrome",
    "msedge": "Microsoft Edge",
    "firefox": "Firefox",
    "ms-teams": "Microsoft Teams",
    "teams": "Microsoft Teams",
    "slack": "Slack",
    "code": "VS Code",
    "cursor": "Cursor",
    "explorer": "File Explorer",
    "windowsterminal": "Windows Terminal",
    "cmd": "Command Prompt",
    "powershell": "PowerShell",
    "pwsh": "PowerShell",
    "claude": "Claude",
    "antigravity": "Antigravity",
}


def friendly_app_name(process_name: str, title: str = "") -> str:
    stem = (process_name or "").strip().lower()
    if stem.endswith(".exe"):
        stem = stem[:-4]
    if stem in FRIENDLY_APPS:
        return FRIENDLY_APPS[stem]
    if stem:
        return stem.replace("-", " ").replace("_", " ").title()
    return (title or "Application").strip()


def spatial_position(item_rect: Rect, win_rect: Rect) -> str:
    """Human-readable spatial zone of ``item_rect`` inside ``win_rect`` (e.g. 'top', 'left',
    'center', 'right', 'bottom', 'top-left', 'center-right')."""
    ww, wh = width(win_rect), height(win_rect)
    if ww <= 0 or wh <= 0 or width(item_rect) <= 0 or height(item_rect) <= 0:
        return "center"
    cx = ((item_rect[0] + item_rect[2]) / 2.0 - win_rect[0]) / ww
    cy = ((item_rect[1] + item_rect[3]) / 2.0 - win_rect[1]) / wh
    w_frac = width(item_rect) / ww
    h_frac = height(item_rect) / wh

    if w_frac >= 0.55 and cy < 0.22:
        return "top"
    if w_frac >= 0.55 and cy > 0.85:
        return "bottom"
    if h_frac >= 0.45 and cx < 0.22:
        return "left"
    if h_frac >= 0.45 and cx > 0.78:
        return "right"

    horiz = "left" if cx < 0.30 else ("right" if cx > 0.70 else "center")
    vert = "top" if cy < 0.24 else ("bottom" if cy > 0.80 else "middle")
    if vert == "middle":
        return horiz
    if horiz == "center":
        return vert
    return f"{vert}-{horiz}"


def split_paragraphs(text: str, max_paragraphs: int = MAX_PARAGRAPHS) -> List[str]:
    """Split extracted document/editor text into clean, speakable paragraphs."""
    if not text:
        return []
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").replace(OBJECT_REPLACEMENT, " ")
    raw_blocks = re.split(r"\n\s*\n+", cleaned)
    if len(raw_blocks) == 1 and "\n" in cleaned:
        lines = [" ".join(l.split()) for l in cleaned.splitlines() if l.strip()]
        if len(lines) > 1:
            raw_blocks = lines
    out: List[str] = []
    for blk in raw_blocks:
        p = " ".join(blk.split()).strip()
        if p and any(ch.isalnum() for ch in p):
            out.append(p)
            if len(out) >= max_paragraphs:
                break
    return out


@dataclass
class WindowRegion:
    kind: str  # menu, toolbar, tabs, list, tree, editor, document, status
    position: str  # top, left, center, right, bottom, ...
    name: str = ""
    items: List[str] = field(default_factory=list)
    selected: str = ""
    rect: Rect = (0, 0, 0, 0)

    def label(self) -> str:
        if self.name:
            return f"{self.name} ({self.kind})"
        return {
            "menu": "text menu",
            "toolbar": "icon toolbar",
            "tabs": "tab bar",
            "list": "list",
            "tree": "navigation tree",
            "editor": "text editor",
            "document": "document area",
            "status": "status bar",
        }.get(self.kind, self.kind)


@dataclass
class WindowImage:
    index: int  # 1-based within the focused window
    name: str
    position: str
    rect: Rect
    screen_image: ScreenImage


@dataclass
class WindowSnapshot:
    """Everything known locally about one focused window."""

    hwnd: int
    process_name: str
    app_name: str
    title: str
    rect: Rect = (0, 0, 0, 0)
    regions: List[WindowRegion] = field(default_factory=list)
    paragraphs: List[str] = field(default_factory=list)
    images: List[WindowImage] = field(default_factory=list)
    screenshot: Optional[bytes] = None

    @property
    def full_text(self) -> str:
        return "\n\n".join(self.paragraphs)

    def has_content(self) -> bool:
        return bool(self.title or self.regions or self.paragraphs or self.images or self.screenshot)

    def summary_context(self, max_chars: int = 6000) -> str:
        """Structured, strictly focused-window facts for LLM prompts (Ctrl+Alt+D and Ctrl+Alt+L)."""
        lines = [
            f"Application: {self.app_name} ({self.process_name or 'unknown'})",
            f"Window title: {self.title or '(untitled)'}",
        ]
        if self.regions:
            lines.append("Layout regions:")
            for r in self.regions[:16]:
                bits = [f"- [{r.position}] {r.label()}"]
                if r.selected:
                    bits.append(f"selected='{r.selected}'")
                if r.items:
                    shown = ", ".join(r.items[:10])
                    extra = f" (+{len(r.items) - 10} more)" if len(r.items) > 10 else ""
                    bits.append(f"items ({len(r.items)}): {shown}{extra}")
                lines.append("  " + "; ".join(bits))
        if self.paragraphs:
            lines.append(f"Text paragraphs ({len(self.paragraphs)} total):")
            for idx, p in enumerate(self.paragraphs[:20], 1):
                snippet = p if len(p) <= 240 else p[:237] + "..."
                lines.append(f"  Paragraph {idx}: {snippet}")
            if len(self.paragraphs) > 20:
                lines.append(f"  ... ({len(self.paragraphs) - 20} more paragraphs)")
        if self.images:
            lines.append(f"Visible images ({len(self.images)} total):")
            for im in self.images:
                alt = f" '{im.name}'" if im.name else ""
                lines.append(f"  Image {im.index} [{im.position}]{alt} ({width(im.rect)}x{height(im.rect)} px)")
        text = "\n".join(lines)
        return text[:max_chars]

    def fallback_overview(self) -> str:
        """High-level spoken description in English built purely from UIA (when Qwen3.5-4B is
        not installed). Includes clear region keywords for follow-up Ctrl+Alt+L requests."""
        parts: List[str] = []
        title_note = f", titled {self.title}" if self.title and self.app_name.lower() not in self.title.lower() else ""
        if self.paragraphs and not [r for r in self.regions if r.kind in ("list", "tree", "menu", "toolbar")]:
            n = len(self.paragraphs)
            noun = "paragraph" if n == 1 else "paragraphs"
            parts.append(f"The focused window is {self.app_name}{title_note}, containing {n} {noun} of text.")
        else:
            parts.append(f"The focused window is {self.app_name}{title_note}.")
            for r in self.regions[:8]:
                desc = f"On the {r.position}" if r.position in ("left", "right") else f"At the {r.position}"
                if r.position == "center":
                    desc = "In the center"
                phrase = f"{desc} there is a {r.label()}"
                if r.items:
                    phrase += f" with {len(r.items)} item{'s' if len(r.items) != 1 else ''}"
                if r.selected:
                    phrase += f", and {r.selected} is selected"
                parts.append(phrase + ".")
            if self.paragraphs:
                n = len(self.paragraphs)
                parts.append(f"The window contains {n} paragraph{'s' if n != 1 else ''} of text.")
        if self.images:
            n = len(self.images)
            locs = ", ".join(f"image {im.index} at the {im.position}" for im in self.images[:3])
            parts.append(f"There {'is' if n == 1 else 'are'} {n} visible image{'s' if n != 1 else ''} ({locs}).")
        return " ".join(parts)


class WindowInspector:
    """Captures a ``WindowSnapshot`` of the currently focused window via Win32 + UI Automation."""

    def __init__(
        self,
        backend: Optional[UiaBackend] = None,
        foreground_info: Optional[Callable[[], Tuple[int, str, str, str]]] = None,
        capture: Callable[[int, Rect], Optional[bytes]] = capture_rect,
        window_rect_of: Callable[[int], Optional[Rect]] = window_rect,
        monitors: Callable[[], List[Rect]] = monitor_rects,
        available: Callable[[], bool] = comtypes_available,
    ):
        self._backend = backend
        self._foreground_info = foreground_info
        self._capture = capture
        self._window_rect = window_rect_of
        self._monitors = monitors
        self._available = available

    @property
    def backend(self) -> UiaBackend:
        if self._backend is None:
            self._backend = UiaBackend()
        return self._backend

    def available(self) -> bool:
        return self._backend is not None or self._available()

    def _get_foreground(self) -> Tuple[int, str, str, str]:
        if self._foreground_info is not None:
            return self._foreground_info()
        from src.text_capturer import TextCapturer

        cap = TextCapturer()
        hwnd, cls, title = cap.get_foreground_window_info()
        proc = cap.get_foreground_process_name(hwnd) if hwnd else ""
        return hwnd or 0, cls or "", title or "", proc or ""

    def inspect_focused(self, include_screenshot: bool = True) -> Optional[WindowSnapshot]:
        """Inspect only the currently focused foreground window. Never raises."""
        try:
            hwnd, _, title, proc = self._get_foreground()
        except Exception as e:
            logging.warning(f"Focused window lookup failed: {e!r}")
            return None
        if not hwnd:
            return None
        return self.inspect_window(hwnd, title=title, process_name=proc, include_screenshot=include_screenshot)

    def inspect_window(self, hwnd: int, title: str = "", process_name: str = "",
                       include_screenshot: bool = True) -> WindowSnapshot:
        app_name = friendly_app_name(process_name, title)
        win_r: Rect = (0, 0, 0, 0)
        screenshot: Optional[bytes] = None
        regions: List[WindowRegion] = []
        paragraphs: List[str] = []
        images: List[WindowImage] = []

        try:
            with per_monitor_dpi():
                win_r = self._window_rect(hwnd) or (0, 0, 0, 0)
                if include_screenshot and width(win_r) >= MIN_EDGE and height(win_r) >= MIN_EDGE:
                    vis = visible_rect(win_r, None, self._monitors(), min_fraction=0.1) or win_r
                    try:
                        screenshot = self._capture(hwnd, vis)
                    except Exception as e:
                        logging.info(f"Window screenshot capture failed: {e!r}")
                if self.available():
                    regions, paragraphs, images = self._inspect_uia(hwnd, win_r)
        except Exception as e:
            logging.info(f"Window inspection failed: {e!r}")

        return WindowSnapshot(
            hwnd=hwnd,
            process_name=process_name,
            app_name=app_name,
            title=title,
            rect=win_r,
            regions=regions,
            paragraphs=paragraphs,
            images=images,
            screenshot=screenshot,
        )

    # ------------------------------------------------------------------ UIA walk
    @staticmethod
    def _clean(s: Optional[str]) -> str:
        return " ".join((s or "").replace(OBJECT_REPLACEMENT, " ").split()).strip()

    @staticmethod
    def _is_selected(el, UIA) -> bool:
        try:
            p = el.GetCurrentPattern(UIA_SELECTION_ITEM_PATTERN)
            if not p:
                return False
            iface = getattr(UIA, "IUIAutomationSelectionItemPattern", None)
            sp = p.QueryInterface(iface) if iface is not None and hasattr(p, "QueryInterface") else p
            return bool(getattr(sp, "CurrentIsSelected", False))
        except Exception:
            return False

    def _extract_text_of(self, el, UIA) -> str:
        try:
            p = el.GetCurrentPattern(UIA_TEXT_PATTERN)
            if p:
                iface = getattr(UIA, "IUIAutomationTextPattern", None)
                tp = p.QueryInterface(iface) if iface is not None and hasattr(p, "QueryInterface") else p
                rng = getattr(tp, "DocumentRange", None)
                if rng is not None:
                    txt = rng.GetText(MAX_DOC_CHARS) or ""
                    if txt.strip():
                        return txt
        except Exception:
            pass
        try:
            p = el.GetCurrentPattern(UIA_VALUE_PATTERN)
            if p:
                iface = getattr(UIA, "IUIAutomationValuePattern", None)
                vp = p.QueryInterface(iface) if iface is not None and hasattr(p, "QueryInterface") else p
                txt = getattr(vp, "CurrentValue", "") or ""
                if txt.strip():
                    return txt
        except Exception:
            pass
        return ""

    def _first_child_label(self, node, walker) -> str:
        """Fallback label for a DataItem/ListItem whose own Name is empty (e.g. first cell)."""
        try:
            sub = walker.GetFirstChildElement(node)
        except Exception:
            return ""
        checked = 0
        while sub and checked < 6:
            checked += 1
            try:
                lbl = self._clean(getattr(sub, "CurrentName", ""))
            except Exception:
                lbl = ""
            if lbl:
                return lbl
            try:
                sub = walker.GetNextSiblingElement(sub)
            except Exception:
                break
        return ""

    def _collect_container_items(self, root, walker, UIA, item_types: Tuple[int, ...]) -> Tuple[List[str], str]:
        if not hasattr(walker, "GetFirstChildElement") or not hasattr(walker, "GetNextSiblingElement"):
            return [], ""
        items: List[str] = []
        selected = ""
        visited = 0

        def walk(node, depth: int):
            nonlocal selected, visited
            if depth > 4 or visited >= 250 or len(items) >= MAX_REGION_ITEMS:
                return
            try:
                child = walker.GetFirstChildElement(node)
            except Exception:
                return
            while child and visited < 250 and len(items) < MAX_REGION_ITEMS:
                visited += 1
                try:
                    offscreen = bool(child.CurrentIsOffscreen)
                    ctype = child.CurrentControlType
                    name = self._clean(getattr(child, "CurrentName", ""))
                except Exception:
                    offscreen, ctype, name = False, 0, ""
                if not offscreen:
                    if ctype in item_types:
                        label = name or self._first_child_label(child, walker)
                        if label:
                            items.append(label)
                            if not selected and self._is_selected(child, UIA):
                                selected = label
                    else:
                        walk(child, depth + 1)
                try:
                    child = walker.GetNextSiblingElement(child)
                except Exception:
                    break

        walk(root, 1)
        return items, selected

    def _inspect_uia(self, hwnd: int, win_r: Rect) -> Tuple[List[WindowRegion], List[str], List[WindowImage]]:
        uia, UIA = self.backend._client()
        top = uia.ElementFromHandle(hwnd)
        if not top:
            return [], [], []
        if width(win_r) == 0 or height(win_r) == 0:
            try:
                win_r = self.backend._rect(top)
            except Exception:
                pass
        walker = uia.RawViewWalker
        if not hasattr(walker, "GetFirstChildElement") or not hasattr(walker, "GetNextSiblingElement"):
            return [], [], []

        regions: List[WindowRegion] = []
        doc_texts: List[str] = []
        loose_texts: List[str] = []
        images: List[WindowImage] = []
        visited = 0

        CONTAINER_KINDS = {
            UIA_MENU_BAR: ("menu", (UIA_MENU_ITEM, UIA_BUTTON)),
            UIA_MENU: ("menu", (UIA_MENU_ITEM,)),
            UIA_TOOLBAR: ("toolbar", (UIA_BUTTON, UIA_MENU_ITEM)),
            UIA_TAB: ("tabs", (UIA_TAB_ITEM,)),
            UIA_LIST: ("list", (UIA_LIST_ITEM, UIA_DATA_ITEM)),
            UIA_DATA_GRID: ("list", (UIA_DATA_ITEM, UIA_LIST_ITEM)),
            UIA_TABLE: ("list", (UIA_DATA_ITEM, UIA_LIST_ITEM)),
            UIA_TREE: ("tree", (UIA_TREE_ITEM,)),
            UIA_STATUS_BAR: ("status", (UIA_TEXT, UIA_BUTTON)),
        }

        def walk(node, depth: int):
            nonlocal visited
            if depth > MAX_WALK_DEPTH or visited >= MAX_WALK_NODES:
                return
            try:
                child = walker.GetFirstChildElement(node)
            except Exception:
                return
            while child and visited < MAX_WALK_NODES:
                visited += 1
                try:
                    offscreen = bool(child.CurrentIsOffscreen)
                    ctype = child.CurrentControlType
                    r = self.backend._rect(child)
                    name = self._clean(getattr(child, "CurrentName", ""))
                except Exception:
                    offscreen, ctype, r, name = False, 0, (0, 0, 0, 0), ""

                if not offscreen:
                    pos = spatial_position(r, win_r)
                    if ctype in CONTAINER_KINDS:
                        kind, item_types = CONTAINER_KINDS[ctype]
                        items, sel = self._collect_container_items(child, walker, UIA, item_types)
                        if items or name:
                            regions.append(WindowRegion(kind=kind, position=pos, name=name, items=items, selected=sel, rect=r))
                    elif ctype in (UIA_DOCUMENT, UIA_EDIT):
                        txt = self._extract_text_of(child, UIA)
                        if txt:
                            doc_texts.append(txt)
                        regions.append(WindowRegion(
                            kind="editor" if ctype == UIA_EDIT else "document",
                            position=pos, name=name, rect=r,
                        ))
                        if ctype == UIA_DOCUMENT:
                            walk(child, depth + 1)  # inspect images and sub-regions inside web/doc views
                    elif ctype == UIA_IMAGE and len(images) < MAX_WINDOW_IMAGES:
                        if width(r) >= MIN_EDGE and height(r) >= MIN_EDGE:
                            simg = ScreenImage(name=name, rect=r, offscreen=False, hwnd=hwnd,
                                               position=len(images), from_pointer=True)
                            images.append(WindowImage(index=len(images) + 1, name=name, position=pos, rect=r, screen_image=simg))
                    elif ctype == UIA_TEXT and name:
                        loose_texts.append(name)
                    else:
                        walk(child, depth + 1)

                try:
                    child = walker.GetNextSiblingElement(child)
                except Exception:
                    break

        walk(top, 1)

        paragraphs: List[str] = []
        if doc_texts:
            # Prefer the richest document/editor text (deduplicated)
            for dt in sorted(doc_texts, key=len, reverse=True):
                for p in split_paragraphs(dt):
                    if p not in paragraphs:
                        paragraphs.append(p)
                        if len(paragraphs) >= MAX_PARAGRAPHS:
                            break
        elif loose_texts:
            seen = set()
            for t in loose_texts:
                if t not in seen and any(ch.isalnum() for ch in t):
                    seen.add(t)
                    paragraphs.append(t)
                    if len(paragraphs) >= MAX_PARAGRAPHS:
                        break

        return regions, paragraphs, images
