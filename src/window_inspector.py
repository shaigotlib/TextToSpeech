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
    cursor_pos,
    height,
    monitor_rects,
    per_monitor_dpi,
    visible_rect,
    width,
    window_rect,
)

UIA_CHECKBOX = 50002
UIA_COMBO_BOX = 50003
UIA_HYPERLINK = 50005
UIA_LIST = 50008
UIA_MENU = 50009
UIA_MENU_BAR = 50010
UIA_RADIO_BUTTON = 50013
UIA_TAB = 50018
UIA_TOOLBAR = 50021
UIA_TREE = 50023
UIA_DATA_GRID = 50028
UIA_DATA_ITEM = 50029
UIA_SPLIT_BUTTON = 50031
UIA_TABLE = 50036
UIA_INVOKE_PATTERN = 10000
UIA_VALUE_PATTERN = 10002
UIA_TOGGLE_PATTERN = 10015
UIA_LEGACY_IACCESSIBLE_PATTERN = 10018
UIA_CONTROL_TYPE_PROP = 30003
UIA_TREE_SCOPE_SUBTREE = 4

# MSAA / LegacyIAccessible state flags used by browsers to mark visually hidden elements
STATE_SYSTEM_UNAVAILABLE = 0x00000001
STATE_SYSTEM_INVISIBLE = 0x00008000
STATE_SYSTEM_OFFSCREEN = 0x00010000

_VALID_URI_RE = re.compile(r"^(?:https?://\S+|mailto:\S+|tel:\S+|file://\S+|ftp://\S+)$", re.I)
_SKIP_LINK_LABEL_RE = re.compile(
    r"^(?:top\s*bar|side\s*bar|main\s*content|skip\s+to\s+.+|skip\s+navigation|jump\s+to\s+.+)$",
    re.I,
)


def is_valid_link_uri(uri: str) -> bool:
    """True when ``uri`` is a real navigable URI (http/https/mailto/tel/file/ftp),
    rejecting empty strings, bare '#' fragments, and 'javascript:' pseudo-URLs."""
    u = (uri or "").strip()
    if not u or u.startswith("#") or u.lower().startswith("javascript:"):
        return False
    return bool(_VALID_URI_RE.match(u))


def _is_skip_navigation_link(name: str, uri: str, page_url: str = "") -> bool:
    """True for hidden accessibility skip-to-landmark links (e.g. Confluence's 'Top Bar',
    'Sidebar', 'Main Content') that jump within the same page rather than presented content."""
    clean_name = " ".join((name or "").strip().split())
    if not _SKIP_LINK_LABEL_RE.match(clean_name):
        return False
    u = (uri or "").strip()
    if "#" in u:
        return True
    if page_url:
        base_u = u.split("#", 1)[0].rstrip("/").lower()
        base_p = page_url.split("#", 1)[0].rstrip("/").lower()
        if base_u == base_p:
            return True
    return False

MAX_WALK_NODES = 650
MAX_WALK_DEPTH = 14
MAX_REGION_ITEMS = 60
MAX_DOC_CHARS = 40_000
MAX_PARAGRAPHS = 150
MAX_WINDOW_IMAGES = 12
MAX_WINDOW_CONTROLS = 200
_WINDOW_CHROME_BUTTONS = frozenset({"minimize", "maximize", "restore", "restore down"})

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
    "brave": "Brave",
    "opera": "Opera",
    "vivaldi": "Vivaldi",
    "arc": "Arc",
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

BROWSER_PROCESSES = frozenset({
    "chrome",
    "msedge",
    "firefox",
    "brave",
    "opera",
    "vivaldi",
    "arc",
    "waterfox",
    "floorp",
    "zen",
    "iexplore",
})


def is_browser_process(process_name: str) -> bool:
    """True when ``process_name`` belongs to a desktop web browser."""
    stem = (process_name or "").strip().lower()
    if stem.endswith(".exe"):
        stem = stem[:-4]
    return stem in BROWSER_PROCESSES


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
    kind: str  # menu, popup_menu, toolbar, tabs, list, tree, editor, document, status
    position: str  # top, left, center, right, bottom, ...
    name: str = ""
    items: List[str] = field(default_factory=list)
    selected: str = ""
    rect: Rect = (0, 0, 0, 0)
    item_rects: List[Rect] = field(default_factory=list)

    def label(self) -> str:
        if self.name:
            return f"{self.name} ({self.kind})"
        return {
            "menu": "main menu",
            "popup_menu": "open menu",
            "toolbar": "icon toolbar",
            "tabs": "tab bar",
            "list": "list",
            "tree": "navigation tree",
            "editor": "text editor",
            "document": "document area",
            "status": "status bar",
        }.get(self.kind, self.kind)

    def spoken_label(self, app_name: str = "") -> str:
        """Clean, natural spoken area name shared between Ctrl+Alt+D overview and Ctrl+Alt+L drill-down."""
        app = (app_name or "").lower()
        name_low = (self.name or "").lower()
        if self.kind == "popup_menu":
            return "open submenu"
        if self.kind == "menu":
            return "main menu"
        if self.kind == "toolbar":
            return f"{self.name} toolbar" if self.name and "toolbar" not in name_low and "ribbon" not in name_low else (self.name or "icon toolbar")
        if self.kind == "tabs":
            return "browser tabs" if any(b in app for b in ("chrome", "edge", "firefox")) else "tab bar"
        if self.kind == "list":
            if "breadcrumb" in name_low or "address" in name_low:
                return self.name or "breadcrumbs"
            if "email" in name_low or "message" in name_low or (
                ("outlook" in app or "mail" in app) and "folder" not in name_low
            ):
                return "list of emails"
            if "items view" in name_low or "file" in name_low or ("explorer" in app and self.position != "top"):
                return "list of files"
            return f"{self.name} list" if self.name and "list" not in name_low else (self.name or "list")
        if self.kind == "tree":
            if "outlook" in app or "mail" in app or "folder" in name_low:
                return "list of folders"
            if "explorer" in app or "navigation" in name_low:
                return "navigation pane"
            return f"{self.name} tree" if self.name and "tree" not in name_low else (self.name or "navigation tree")
        if self.kind == "document":
            if "outlook" in app or "reading" in name_low:
                return "reading pane"
            return self.name or "document area"
        if self.kind == "editor":
            return self.name or "text editor"
        if self.kind == "status":
            return "status bar"
        return self.label()


@dataclass
class WindowControl:
    """An interactive / clickable / editable UI control inside the focused window."""

    kind: str  # button, link, menu_item, input, editor, checkbox, radio, combobox, tab, list_item, tree_item
    name: str
    position: str = "center"
    rect: Rect = (0, 0, 0, 0)
    value: str = ""
    enabled: bool = True
    checked: Optional[bool] = None
    container: str = ""  # e.g. "Open Menu", "Main Menu", "Navigation Pane", "Form"


@dataclass
class WindowImage:
    index: int  # 1-based within the focused window
    name: str
    position: str
    rect: Rect
    screen_image: ScreenImage


@dataclass
class BrowserLinksResult:
    """Result of inspecting the focused window for clickable browser links (Ctrl+Alt+N)."""

    hwnd: int
    process_name: str
    app_name: str
    is_browser: bool
    links: List[WindowControl] = field(default_factory=list)
    from_selection: bool = False
    from_pointer: bool = False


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
    controls: List[WindowControl] = field(default_factory=list)

    @property
    def full_text(self) -> str:
        return "\n\n".join(self.paragraphs)

    def has_content(self) -> bool:
        return bool(self.title or self.regions or self.paragraphs or self.images or self.controls or self.screenshot)

    def clickable_buttons(self) -> List[WindowControl]:
        return [
            c for c in self.controls
            if c.kind == "button" and c.name and c.name.strip().lower() not in _WINDOW_CHROME_BUTTONS
        ]

    def clickable_links(self) -> List[WindowControl]:
        return [c for c in self.controls if c.kind == "link" and c.name]

    def form_fields(self) -> List[WindowControl]:
        return [c for c in self.controls if c.kind in ("input", "checkbox", "radio", "combobox")]

    def summary_context(self, max_chars: int = 6000) -> str:
        """Structured, strictly focused-window facts for LLM prompts (Ctrl+Alt+D and Ctrl+Alt+L)."""
        lines = [
            f"Application: {self.app_name} ({self.process_name or 'unknown'})",
            f"Window title: {self.title or '(untitled)'}",
        ]
        if self.regions:
            lines.append("Named areas in this focused window:")
            for r in self.regions[:16]:
                spoken = r.spoken_label(self.app_name)
                raw = f" [{r.name}]" if r.name and r.name.lower() not in spoken.lower() else ""
                bits = [f"- [{r.position}] {spoken}{raw}"]
                if r.selected:
                    bits.append(f"selected='{r.selected}'")
                if r.items:
                    shown = ", ".join(f"{i}. {it}" for i, it in enumerate(r.items[:25], 1))
                    extra = f" (+{len(r.items) - 25} more)" if len(r.items) > 25 else ""
                    bits.append(f"items ({len(r.items)}): {shown}{extra}")
                lines.append("  " + "; ".join(bits))
        fields = self.form_fields()
        if fields:
            lines.append(f"Form fields ({len(fields)} total):")
            for idx, f in enumerate(fields[:20], 1):
                state = ""
                if f.checked is not None:
                    state = " [checked]" if f.checked else " [unchecked]"
                elif f.value:
                    val = f.value if len(f.value) <= 60 else f.value[:57] + "..."
                    state = f" = '{val}'"
                lines.append(f"  {idx}. [{f.position}] {f.name or f.kind} ({f.kind}){state}")
        buttons = self.clickable_buttons()
        if buttons:
            shown_btns = ", ".join(
                f"{b.name} [{b.position}]" + (" (disabled)" if not b.enabled else "")
                for b in buttons[:20]
            )
            lines.append(f"Clickable buttons ({len(buttons)} total): {shown_btns}")
        links = self.clickable_links()
        if links:
            shown_links = ", ".join(f"{i}. {l.name}" for i, l in enumerate(links[:20], 1))
            lines.append(f"Clickable links ({len(links)} total): {shown_links}")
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
        not installed). Includes clear region keywords, form fields, links, and clickable buttons
        usable for follow-up Ctrl+Alt+L requests."""
        parts: List[str] = []
        title_note = f", titled {self.title}" if self.title and self.app_name.lower() not in self.title.lower() else ""
        if self.paragraphs and not [r for r in self.regions if r.kind in ("list", "tree", "menu", "popup_menu", "toolbar")]:
            n = len(self.paragraphs)
            noun = "paragraph" if n == 1 else "paragraphs"
            parts.append(f"The focused window is {self.app_name}{title_note}, containing {n} {noun} of text.")
        else:
            parts.append(f"The focused window is {self.app_name}{title_note}.")
            for r in self.regions[:8]:
                desc = f"On the {r.position}" if r.position in ("left", "right") else f"At the {r.position}"
                if r.position == "center":
                    desc = "In the center"
                phrase = f"{desc} there is a {r.spoken_label(self.app_name)}"
                if r.items:
                    phrase += f" with {len(r.items)} item{'s' if len(r.items) != 1 else ''}"
                if r.selected:
                    phrase += f", and {r.selected} is selected"
                parts.append(phrase + ".")
            if self.paragraphs:
                n = len(self.paragraphs)
                parts.append(f"The window contains {n} paragraph{'s' if n != 1 else ''} of text.")
        fields = self.form_fields()
        if fields:
            field_names = ", ".join(f.name or f.kind for f in fields[:8])
            parts.append(f"There {'is' if len(fields) == 1 else 'are'} {len(fields)} form field{'s' if len(fields) != 1 else ''}: {field_names}.")
        buttons = [b for b in self.clickable_buttons() if b.enabled]
        if buttons:
            btn_names = ", ".join(b.name for b in buttons[:10])
            parts.append(f"Clickable buttons: {btn_names}.")
        links = self.clickable_links()
        if links:
            link_names = ", ".join(l.name for l in links[:6])
            parts.append(f"Clickable links: {link_names}.")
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
        cursor_pos_fn: Optional[Callable[[], Tuple[int, int]]] = None,
    ):
        self._backend = backend
        self._foreground_info = foreground_info
        self._capture = capture
        self._window_rect = window_rect_of
        self._monitors = monitors
        self._available = available
        self._cursor_pos_fn = cursor_pos_fn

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

    def inspect_open_popups(self, hwnd: int) -> List[WindowRegion]:
        """Lightweight lookup of currently open popup/context menus for ``hwnd`` (topmost first).
        Used by multi-step voice actions such as right-click -> Open with -> <app>."""
        if not hwnd or not self.available():
            return []
        try:
            with per_monitor_dpi():
                win_r = self._window_rect(hwnd) or (0, 0, 0, 0)
                uia, UIA = self.backend._client()
                top = uia.ElementFromHandle(hwnd)
                walker = uia.RawViewWalker
                if not hasattr(walker, "GetFirstChildElement") or not hasattr(walker, "GetNextSiblingElement"):
                    return []
                return self._collect_open_popup_menus(hwnd, top, win_r, uia, walker, UIA)
        except Exception as e:
            logging.debug(f"Open popup menu inspection failed: {e!r}")
            return []

    def inspect_window(self, hwnd: int, title: str = "", process_name: str = "",
                       include_screenshot: bool = True) -> WindowSnapshot:
        app_name = friendly_app_name(process_name, title)
        win_r: Rect = (0, 0, 0, 0)
        screenshot: Optional[bytes] = None
        regions: List[WindowRegion] = []
        paragraphs: List[str] = []
        images: List[WindowImage] = []
        controls: List[WindowControl] = []

        try:
            with per_monitor_dpi():
                win_r = self._window_rect(hwnd) or (0, 0, 0, 0)
                if self.available():
                    regions, paragraphs, images, controls = self._inspect_uia(hwnd, win_r)
                if include_screenshot and width(win_r) >= MIN_EDGE and height(win_r) >= MIN_EDGE:
                    vis = visible_rect(win_r, None, self._monitors(), min_fraction=0.1) or win_r
                    has_popup = any(r.kind == "popup_menu" for r in regions)
                    try:
                        # PrintWindow(hwnd) omits floating popup windows (#32768, WinUI3
                        # PopupWindowSiteBridge); when a popup menu is open, capture the composited
                        # screen pixels of the focused window rect (hwnd=0) so the menu is visible.
                        if has_popup:
                            screenshot = self._capture(0, vis) or self._capture(hwnd, vis)
                        else:
                            screenshot = self._capture(hwnd, vis)
                    except Exception as e:
                        logging.info(f"Window screenshot capture failed: {e!r}")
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
            controls=controls,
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

    @staticmethod
    def _is_enabled(el) -> bool:
        try:
            val = getattr(el, "CurrentIsEnabled", True)
            return bool(val) if val is not None else True
        except Exception:
            return True

    @staticmethod
    def _toggle_state(el, UIA) -> Optional[bool]:
        try:
            p = el.GetCurrentPattern(UIA_TOGGLE_PATTERN)
            if not p:
                return None
            iface = getattr(UIA, "IUIAutomationTogglePattern", None)
            tp = p.QueryInterface(iface) if iface is not None and hasattr(p, "QueryInterface") else p
            st = getattr(tp, "CurrentToggleState", None)
            return None if st is None else bool(int(st) == 1)
        except Exception:
            return None

    def _collect_container_items(
        self,
        root,
        walker,
        UIA,
        item_types: Tuple[int, ...],
        recurse_items: bool = False,
        max_depth: Optional[int] = None,
    ) -> Tuple[List[str], str, List[Rect]]:
        if not hasattr(walker, "GetFirstChildElement") or not hasattr(walker, "GetNextSiblingElement"):
            return [], "", []
        items: List[str] = []
        rects: List[Rect] = []
        selected = ""
        visited = 0
        depth_limit = max_depth if max_depth is not None else (10 if recurse_items else 4)
        max_visit = 500 if (recurse_items or depth_limit >= 10) else 250

        def walk(node, depth: int):
            nonlocal selected, visited
            if depth > depth_limit or visited >= max_visit or len(items) >= MAX_REGION_ITEMS:
                return
            try:
                child = walker.GetFirstChildElement(node)
            except Exception:
                return
            while child and visited < max_visit and len(items) < MAX_REGION_ITEMS:
                visited += 1
                try:
                    offscreen = bool(child.CurrentIsOffscreen)
                    ctype = child.CurrentControlType
                    name = self._clean(getattr(child, "CurrentName", ""))
                except Exception:
                    offscreen, ctype, name = False, 0, ""
                if ctype in item_types:
                    if not offscreen:
                        label = name or self._first_child_label(child, walker)
                        if label:
                            try:
                                r = self.backend._rect(child)
                            except Exception:
                                r = (0, 0, 0, 0)
                            items.append(label)
                            rects.append(r)
                            if not selected and self._is_selected(child, UIA):
                                selected = label
                    if recurse_items:
                        # TreeItems (e.g. File Explorer Navigation Pane) nest visible child
                        # TreeItems inside parent TreeItems (even if a parent scrolled off-screen).
                        walk(child, depth + 1)
                elif not offscreen or recurse_items:
                    walk(child, depth + 1)
                try:
                    child = walker.GetNextSiblingElement(child)
                except Exception:
                    break

        walk(root, 1)
        return items, selected, rects

    @staticmethod
    def _clean_menu_label(raw: str) -> str:
        """Strip Win32 '&' hotkey markers and make tab-separated shortcut labels speakable."""
        if not raw:
            return ""
        # Preserve literal '&&' while removing single '&' mnemonic markers
        s = raw.replace("&&", "\x00").replace("&", "").replace("\x00", "&")
        if "\t" in s:
            left, right = s.split("\t", 1)
            s = left.strip() if not right.strip() else f"{left.strip()} ({right.strip()})"
        return " ".join(s.split()).strip()

    def _read_win32_popup_menu_items(self, popup_hwnd: int) -> List[str]:
        """Fallback Win32 HMENU reader for classic '#32768' popup menus (e.g. Notepad++)."""
        try:
            import ctypes
            import ctypes.wintypes as wt

            user32 = ctypes.windll.user32
            send_timeout = user32.SendMessageTimeoutW
            send_timeout.argtypes = [
                wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_void_p,
                wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_size_t),
            ]
            send_timeout.restype = wt.LPARAM
            MN_GETHMENU = 0x01E1
            SMTO_ABORTIFHUNG = 0x0002
            result = ctypes.c_size_t(0)
            ok = send_timeout(
                wt.HWND(popup_hwnd),
                wt.UINT(MN_GETHMENU),
                0,
                None,
                wt.UINT(SMTO_ABORTIFHUNG),
                wt.UINT(200),
                ctypes.byref(result),
            )
            hmenu = result.value
            if not ok or not hmenu:
                return []
            count = int(user32.GetMenuItemCount(wt.HMENU(hmenu)))
            if count <= 0:
                return []
            MF_BYPOSITION = 0x00000400
            items: List[str] = []
            buf = ctypes.create_unicode_buffer(256)
            for i in range(min(count, MAX_REGION_ITEMS)):
                n = user32.GetMenuStringW(wt.HMENU(hmenu), i, buf, len(buf), MF_BYPOSITION)
                if n > 0:
                    lbl = self._clean_menu_label(buf.value)
                    if lbl:
                        items.append(lbl)
            return items
        except Exception:
            return []

    def _collect_menu_items_deep(self, root, uia, walker, UIA) -> Tuple[List[str], str, List[Rect]]:
        """Collect all visible menu items (with bounding rects) inside a popup menu or WinUI3
        PopupWindowSiteBridge regardless of nesting depth (FindAll subtree first, deep walker fallback)."""
        items: List[str] = []
        rects: List[Rect] = []
        selected = ""
        if hasattr(uia, "CreatePropertyCondition") and hasattr(root, "FindAll"):
            try:
                cond = uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, UIA_MENU_ITEM)
                found = root.FindAll(UIA_TREE_SCOPE_SUBTREE, cond)
                count = int(getattr(found, "Length", 0) or 0)
                for i in range(min(count, MAX_REGION_ITEMS * 2)):
                    el = found.GetElement(i)
                    try:
                        if bool(el.CurrentIsOffscreen):
                            continue
                        raw_name = getattr(el, "CurrentName", "") or ""
                        lbl = self._clean_menu_label(raw_name) or self._clean_menu_label(
                            self._first_child_label(el, walker)
                        )
                        r = self.backend._rect(el)
                    except Exception:
                        lbl, r = "", (0, 0, 0, 0)
                    if lbl:
                        items.append(lbl)
                        rects.append(r)
                        if not selected and self._is_selected(el, UIA):
                            selected = lbl
                        if len(items) >= MAX_REGION_ITEMS:
                            break
            except Exception:
                items, rects = [], []
        if not items:
            raw_items, raw_sel, raw_rects = self._collect_container_items(
                root,
                walker,
                UIA,
                (UIA_MENU_ITEM, UIA_BUTTON, UIA_LIST_ITEM),
                max_depth=12,
            )
            for it, rc in zip(raw_items, raw_rects):
                cl = self._clean_menu_label(it)
                if cl:
                    items.append(cl)
                    rects.append(rc)
            selected = self._clean_menu_label(raw_sel) if raw_sel else ""
        return items, selected, rects

    def _collect_open_popup_menus(self, hwnd: int, top, win_r: Rect, uia, walker, UIA) -> List[WindowRegion]:
        """Detect currently open popup / dropdown / submenu overlays belonging to the focused
        window's process across Win32 ('#32768'), WinUI 3 ('PopupWindowSiteBridge' / MenuFlyout),
        XAML/WPF, and Chromium/Electron apps."""
        if self._foreground_info is not None:
            # Unit tests inject fake foreground_info / FakeUia and should never touch real Win32 windows
            return []

        popups: List[WindowRegion] = []
        seen_keys = set()

        def add_popup(items: List[str], item_rects: List[Rect], name: str, sel: str, rect: Rect, source: str) -> None:
            clean: List[str] = []
            clean_rects: List[Rect] = []
            for idx_it, it in enumerate(items):
                cl = self._clean_menu_label(it)
                if cl:
                    clean.append(cl)
                    clean_rects.append(item_rects[idx_it] if idx_it < len(item_rects) else (0, 0, 0, 0))
            if not clean:
                return
            key = tuple(clean)
            if key in seen_keys:
                return
            seen_keys.add(key)
            pos = spatial_position(rect, win_r) if width(rect) > 0 and height(rect) > 0 else "top"
            popups.append(
                WindowRegion(
                    kind="popup_menu",
                    position=pos,
                    name=name or "Open Menu",
                    items=clean,
                    selected=self._clean_menu_label(sel) if sel else "",
                    rect=rect,
                    item_rects=clean_rects,
                )
            )
            logging.info(f"Detected open popup menu ({len(clean)} items via {source}): {clean[:6]}")

        target_pid = 0
        try:
            import ctypes
            import win32con
            import win32gui
            import win32process

            _, target_pid = win32process.GetWindowThreadProcessId(hwnd)
            candidates: List[Tuple[int, str]] = []
            if target_pid:
                def cb(h, _):
                    if h == hwnd or not win32gui.IsWindowVisible(h):
                        return True
                    try:
                        _, pid = win32process.GetWindowThreadProcessId(h)
                    except Exception:
                        return True
                    if pid != target_pid:
                        return True
                    try:
                        cls = win32gui.GetClassName(h) or ""
                    except Exception:
                        cls = ""
                    cls_low = cls.lower()
                    owner = win32gui.GetWindow(h, win32con.GW_OWNER)
                    owner_root = ctypes.windll.user32.GetAncestor(owner, 2) if owner else 0
                    is_win32_menu = cls == "#32768"
                    is_popup_class = any(
                        k in cls_low for k in ("popup", "menu", "dropdown", "flyout", "net ui tool window")
                    )
                    is_owned_by_focused = owner == hwnd or owner_root == hwnd
                    if is_win32_menu or is_popup_class or is_owned_by_focused:
                        candidates.append((h, cls))
                    return True

                win32gui.EnumWindows(cb, None)

            # 1) Visible floating popup windows of the focused process (Z-order: topmost first)
            for ph, cls in candidates[:6]:
                items: List[str] = []
                item_rects: List[Rect] = []
                sel = ""
                name = ""
                r: Rect = (0, 0, 0, 0)
                try:
                    pel = uia.ElementFromHandle(ph)
                    if pel:
                        name = self._clean(getattr(pel, "CurrentName", ""))
                        r = self.backend._rect(pel)
                        items, sel, item_rects = self._collect_menu_items_deep(pel, uia, walker, UIA)
                except Exception:
                    pass
                if not items and cls == "#32768":
                    items = self._read_win32_popup_menu_items(ph)
                    item_rects = [(0, 0, 0, 0)] * len(items)
                if items:
                    if width(r) == 0 or height(r) == 0:
                        try:
                            r = self._window_rect(ph) or (0, 0, 0, 0)
                        except Exception:
                            pass
                    add_popup(items, item_rects, name if name and name != "Pop-upHost" else "Open Menu", sel, r, f"window:{cls}")
        except Exception:
            pass

        # 2) Any visible UIA_MENU (50009) anywhere inside the focused window subtree (catches
        #    MenuFlyout / dropdown menus nested inside MenuBarItem or XAML/Electron containers)
        if top is not None and hasattr(uia, "CreatePropertyCondition") and hasattr(top, "FindAll"):
            try:
                menu_cond = uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, UIA_MENU)
                menus = top.FindAll(UIA_TREE_SCOPE_SUBTREE, menu_cond)
                mcount = int(getattr(menus, "Length", 0) or 0)
                for i in range(min(mcount, 4)):
                    mel = menus.GetElement(i)
                    try:
                        if bool(mel.CurrentIsOffscreen):
                            continue
                        mname = self._clean(getattr(mel, "CurrentName", ""))
                        mr = self.backend._rect(mel)
                    except Exception:
                        mname, mr = "", (0, 0, 0, 0)
                    mitems, msel, mrects = self._collect_menu_items_deep(mel, uia, walker, UIA)
                    if mitems:
                        add_popup(mitems, mrects, mname or "Open Menu", msel, mr, "subtree:UIA_MENU")
            except Exception:
                pass

        # 3) Currently focused UIA element inside a UIA_MENU (or MenuItem inside a non-MenuBar popup)
        if hasattr(uia, "GetFocusedElement") and hasattr(walker, "GetParentElement"):
            try:
                cur = uia.GetFocusedElement()
                started_on_menu_item = False
                try:
                    started_on_menu_item = cur is not None and cur.CurrentControlType == UIA_MENU_ITEM
                except Exception:
                    started_on_menu_item = False
                menu_item_parent = None
                for hop in range(7):
                    if not cur:
                        break
                    try:
                        ctype = cur.CurrentControlType
                        cpid = int(getattr(cur, "CurrentProcessId", 0) or 0)
                        off = bool(cur.CurrentIsOffscreen)
                    except Exception:
                        break
                    if ctype == UIA_MENU_BAR:
                        break  # focused on top menu bar, not an open dropdown submenu
                    if ctype == UIA_MENU and not off and (not target_pid or cpid == target_pid):
                        mname = self._clean(getattr(cur, "CurrentName", ""))
                        mr = self.backend._rect(cur)
                        mitems, msel, mrects = self._collect_menu_items_deep(cur, uia, walker, UIA)
                        if mitems:
                            add_popup(mitems, mrects, mname or "Open Menu", msel, mr, "focused:UIA_MENU")
                        menu_item_parent = None
                        break
                    if started_on_menu_item and hop == 1 and not off and (not target_pid or cpid == target_pid):
                        menu_item_parent = cur
                    cur = walker.GetParentElement(cur)
                if menu_item_parent is not None and not popups:
                    mitems, msel, mrects = self._collect_menu_items_deep(menu_item_parent, uia, walker, UIA)
                    if len(mitems) >= 2:
                        mname = self._clean(getattr(menu_item_parent, "CurrentName", ""))
                        mr = self.backend._rect(menu_item_parent)
                        add_popup(mitems, mrects, mname or "Open Menu", msel, mr, "focused:menu_parent")
            except Exception:
                pass

        return popups

    def _extract_win32_editor_text(self, hwnd: int) -> Tuple[str, Rect]:
        """Fallback for Win32 custom editors (e.g. Notepad++ Scintilla) that do not expose
        UIA TextPattern/ValuePattern, using cross-process SendMessageTimeoutW(WM_GETTEXT)."""
        if self._foreground_info is not None:
            return "", (0, 0, 0, 0)
        try:
            import ctypes
            import ctypes.wintypes as wt
            import win32con
            import win32gui

            editors: List[int] = []

            def cb(h, _):
                try:
                    if win32gui.IsWindowVisible(h):
                        cls = win32gui.GetClassName(h) or ""
                        if cls in ("Scintilla", "Edit", "RICHEDIT50W", "RichEdit20W"):
                            editors.append(h)
                except Exception:
                    pass
                return True

            win32gui.EnumChildWindows(hwnd, cb, None)
            user32 = ctypes.windll.user32
            send_timeout = user32.SendMessageTimeoutW
            send_timeout.argtypes = [
                wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_void_p,
                wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_size_t),
            ]
            send_timeout.restype = wt.LPARAM
            SMTO_ABORTIFHUNG = 0x0002
            best = ""
            best_rect: Rect = (0, 0, 0, 0)
            for eh in editors[:6]:
                try:
                    er = tuple(win32gui.GetWindowRect(eh))
                except Exception:
                    er = (0, 0, 0, 0)
                if width(best_rect) == 0 and width(er) > 0:
                    best_rect = er
                length = ctypes.c_size_t(0)
                ok = send_timeout(
                    wt.HWND(eh),
                    wt.UINT(win32con.WM_GETTEXTLENGTH),
                    0,
                    None,
                    wt.UINT(SMTO_ABORTIFHUNG),
                    wt.UINT(200),
                    ctypes.byref(length),
                )
                n = int(length.value)
                if not ok or n <= 0:
                    continue
                cap = min(n + 2, MAX_DOC_CHARS + 2)
                buf = ctypes.create_unicode_buffer(cap)
                got = ctypes.c_size_t(0)
                ok2 = send_timeout(
                    wt.HWND(eh),
                    wt.UINT(win32con.WM_GETTEXT),
                    cap,
                    ctypes.cast(buf, ctypes.c_void_p),
                    wt.UINT(SMTO_ABORTIFHUNG),
                    wt.UINT(250),
                    ctypes.byref(got),
                )
                if ok2 and len(buf.value.strip()) > len(best):
                    best = buf.value
                    if width(er) > 0:
                        best_rect = er
            return best, best_rect
        except Exception:
            return "", (0, 0, 0, 0)

    def _inspect_uia(
        self, hwnd: int, win_r: Rect
    ) -> Tuple[List[WindowRegion], List[str], List[WindowImage], List[WindowControl]]:
        uia, UIA = self.backend._client()
        top = uia.ElementFromHandle(hwnd)
        if not top:
            return [], [], [], []
        if width(win_r) == 0 or height(win_r) == 0:
            try:
                win_r = self.backend._rect(top)
            except Exception:
                pass
        walker = uia.RawViewWalker
        if not hasattr(walker, "GetFirstChildElement") or not hasattr(walker, "GetNextSiblingElement"):
            return [], [], [], []

        regions: List[WindowRegion] = self._collect_open_popup_menus(hwnd, top, win_r, uia, walker, UIA)
        seen_popup_keys = {tuple(r.items) for r in regions if r.kind == "popup_menu" and r.items}
        doc_texts: List[str] = []
        loose_texts: List[str] = []
        images: List[WindowImage] = []
        controls: List[WindowControl] = []
        visited = 0

        def add_control(ctrl: WindowControl) -> None:
            if len(controls) < MAX_WINDOW_CONTROLS:
                controls.append(ctrl)

        def add_region_controls(reg: WindowRegion) -> None:
            item_kind = {
                "popup_menu": "menu_item",
                "menu": "menu_item",
                "toolbar": "button",
                "tabs": "tab",
                "list": "list_item",
                "tree": "tree_item",
            }.get(reg.kind)
            if not item_kind:
                return
            container = "Open Menu" if reg.kind == "popup_menu" else (reg.name or reg.label())
            for idx_it, label in enumerate(reg.items):
                ir = reg.item_rects[idx_it] if idx_it < len(reg.item_rects) else reg.rect
                pos_it = spatial_position(ir, win_r) if width(ir) > 0 and height(ir) > 0 else reg.position
                add_control(WindowControl(kind=item_kind, name=label, position=pos_it, rect=ir, container=container))

        for pr in regions:
            add_region_controls(pr)

        CONTAINER_KINDS = {
            UIA_MENU_BAR: ("menu", (UIA_MENU_ITEM, UIA_BUTTON), False),
            UIA_MENU: ("popup_menu", (UIA_MENU_ITEM,), False),
            UIA_TOOLBAR: ("toolbar", (UIA_BUTTON, UIA_MENU_ITEM), False),
            UIA_TAB: ("tabs", (UIA_TAB_ITEM,), False),
            UIA_LIST: ("list", (UIA_LIST_ITEM, UIA_DATA_ITEM), False),
            UIA_DATA_GRID: ("list", (UIA_DATA_ITEM, UIA_LIST_ITEM), False),
            UIA_TABLE: ("list", (UIA_DATA_ITEM, UIA_LIST_ITEM), False),
            UIA_TREE: ("tree", (UIA_TREE_ITEM,), True),
            UIA_STATUS_BAR: ("status", (UIA_TEXT, UIA_BUTTON), False),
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
                        kind, item_types, recurse_items = CONTAINER_KINDS[ctype]
                        items, sel, item_rects = self._collect_container_items(
                            child, walker, UIA, item_types, recurse_items=recurse_items
                        )
                        if kind == "menu" and name.lower() == "system" and items == ["System"]:
                            pass  # ignore the trivial Win32 top-left window icon menu
                        elif items or name:
                            if kind == "popup_menu":
                                clean_items: List[str] = []
                                clean_rects: List[Rect] = []
                                for it, rc in zip(items, item_rects):
                                    cl = self._clean_menu_label(it)
                                    if cl:
                                        clean_items.append(cl)
                                        clean_rects.append(rc)
                                sel = self._clean_menu_label(sel) if sel else ""
                                if clean_items and tuple(clean_items) not in seen_popup_keys:
                                    seen_popup_keys.add(tuple(clean_items))
                                    reg = WindowRegion(
                                        kind=kind, position=pos, name=name or "Open Menu",
                                        items=clean_items, selected=sel, rect=r, item_rects=clean_rects,
                                    )
                                    regions.insert(0, reg)
                                    add_region_controls(reg)
                            else:
                                reg = WindowRegion(
                                    kind=kind, position=pos, name=name, items=items,
                                    selected=sel, rect=r, item_rects=item_rects,
                                )
                                regions.append(reg)
                                add_region_controls(reg)
                    elif ctype in (UIA_DOCUMENT, UIA_EDIT):
                        txt = self._extract_text_of(child, UIA)
                        if txt:
                            doc_texts.append(txt)
                        regions.append(WindowRegion(
                            kind="editor" if ctype == UIA_EDIT else "document",
                            position=pos, name=name, rect=r,
                        ))
                        # Classify small/single-line Edit controls as form inputs and large editors as editors
                        is_multiline_editor = ctype == UIA_DOCUMENT or (height(r) >= 140 and width(r) >= 260)
                        add_control(
                            WindowControl(
                                kind="editor" if is_multiline_editor else "input",
                                name=name or ("Editor" if is_multiline_editor else "Text box"),
                                position=pos,
                                rect=r,
                                value=(txt[:120] if (txt and not is_multiline_editor) else ""),
                                enabled=self._is_enabled(child),
                            )
                        )
                        if ctype == UIA_DOCUMENT:
                            walk(child, depth + 1)  # inspect images, buttons, links, and form fields inside web/doc views
                    elif ctype in (UIA_BUTTON, UIA_SPLIT_BUTTON):
                        lbl = name or self._first_child_label(child, walker)
                        if lbl:
                            add_control(
                                WindowControl(
                                    kind="button", name=lbl, position=pos, rect=r, enabled=self._is_enabled(child)
                                )
                            )
                    elif ctype == UIA_HYPERLINK:
                        lbl = name or self._first_child_label(child, walker)
                        if lbl:
                            add_control(
                                WindowControl(
                                    kind="link", name=lbl, position=pos, rect=r, enabled=self._is_enabled(child)
                                )
                            )
                    elif ctype == UIA_CHECKBOX:
                        lbl = name or self._first_child_label(child, walker)
                        add_control(
                            WindowControl(
                                kind="checkbox",
                                name=lbl or "Checkbox",
                                position=pos,
                                rect=r,
                                enabled=self._is_enabled(child),
                                checked=self._toggle_state(child, UIA),
                            )
                        )
                    elif ctype == UIA_RADIO_BUTTON:
                        lbl = name or self._first_child_label(child, walker)
                        add_control(
                            WindowControl(
                                kind="radio",
                                name=lbl or "Option",
                                position=pos,
                                rect=r,
                                enabled=self._is_enabled(child),
                                checked=self._is_selected(child, UIA),
                            )
                        )
                    elif ctype == UIA_COMBO_BOX:
                        lbl = name or self._first_child_label(child, walker)
                        val = self._clean(self._extract_text_of(child, UIA))
                        add_control(
                            WindowControl(
                                kind="combobox",
                                name=lbl or "Dropdown",
                                position=pos,
                                rect=r,
                                value=val[:120],
                                enabled=self._is_enabled(child),
                            )
                        )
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
        self._supplement_controls_via_findall(top, win_r, uia, walker, UIA, controls)

        if not doc_texts:
            win32_txt, win32_rect = self._extract_win32_editor_text(hwnd)
            if win32_txt:
                doc_texts.append(win32_txt)
            if width(win32_rect) > 0 and not any(c.kind == "editor" for c in controls):
                add_control(
                    WindowControl(
                        kind="editor",
                        name="Editor",
                        position=spatial_position(win32_rect, win_r),
                        rect=win32_rect,
                    )
                )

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

        return regions, paragraphs, images, controls

    def browser_navigation_context(self) -> Tuple[int, bool, bool]:
        """Return ``(hwnd, is_browser, has_selection)`` for the currently focused window so
        Ctrl+Alt+Left/Right can trigger browser Back/Forward only when a browser is focused
        and nothing is selected."""
        try:
            hwnd, _cls, _title, proc = self._get_foreground()
        except Exception:
            return 0, False, False
        if not hwnd or not is_browser_process(proc):
            return hwnd or 0, False, False
        if not self.available():
            return hwnd, True, False
        with per_monitor_dpi():
            try:
                uia, UIA = self.backend._client()
                top = uia.ElementFromHandle(hwnd)
                if not top:
                    return hwnd, True, False
                _doc, _tp, sel = self._selected_document_range(top, uia, UIA, hwnd)
                return hwnd, True, (sel is not None)
            except Exception:
                return hwnd, True, False

    def inspect_browser_links(self, retry_seconds: float = 1.2) -> Optional[BrowserLinksResult]:
        """Inspect the currently focused window for all visible clickable links (Ctrl+Alt+N).
        Returns a ``BrowserLinksResult`` (with ``is_browser=False`` if the foreground window is
        not a web browser), or ``None`` if no foreground window exists."""
        hwnd, _cls, title, proc = self._get_foreground()
        if not hwnd:
            return None
        app_name = friendly_app_name(proc, title)
        if not is_browser_process(proc):
            return BrowserLinksResult(hwnd=hwnd, process_name=proc, app_name=app_name, is_browser=False, links=[])
        if not self.available():
            return BrowserLinksResult(hwnd=hwnd, process_name=proc, app_name=app_name, is_browser=True, links=[])

        with per_monitor_dpi():
            win_r = self._window_rect(hwnd) or (0, 0, 0, 0)
            links, from_selection, from_pointer = self._collect_browser_links_uia(hwnd, win_r)
            # Chrome/Edge build their accessibility tree lazily on first UIA query; retry briefly if empty.
            if not links and not from_selection and self._foreground_info is None and retry_seconds > 0:
                deadline = time.monotonic() + retry_seconds
                while not links and not from_selection and time.monotonic() < deadline:
                    time.sleep(0.2)
                    links, from_selection, from_pointer = self._collect_browser_links_uia(hwnd, win_r)
        return BrowserLinksResult(
            hwnd=hwnd,
            process_name=proc,
            app_name=app_name,
            is_browser=True,
            links=links,
            from_selection=from_selection,
            from_pointer=from_pointer,
        )

    def invoke_browser_link(self, hwnd: int, ctrl: WindowControl) -> bool:
        """Activate a browser link directly via UIA InvokePattern (DPI-independent and exact on
        wrapped/wide links). Returns True if Invoke succeeded, False to fall back to mouse click."""
        if not hwnd or not self.available():
            return False

        target_name = (ctrl.name or "").strip().lower()
        target_uri = (ctrl.value or "").strip().lower()
        target_rect = ctrl.rect
        with per_monitor_dpi():
            try:
                uia, UIA = self.backend._client()
                top = uia.ElementFromHandle(hwnd)
                if not top or not hasattr(uia, "CreatePropertyCondition") or not hasattr(top, "FindAll"):
                    return False
                scope_root, _ = self._find_browser_document(top, uia, UIA)
                walker = uia.RawViewWalker
                cond = uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, UIA_HYPERLINK)
                found = scope_root.FindAll(UIA_TREE_SCOPE_SUBTREE, cond)
                count = int(getattr(found, "Length", 0) or 0)
                best_el = None
                best_score = -1
                for i in range(min(count, 2000)):
                    try:
                        el = found.GetElement(i)
                        if bool(el.CurrentIsOffscreen) or self._is_legacy_hidden(el, UIA):
                            continue
                        name = (
                            self._clean(getattr(el, "CurrentName", "")) or self._first_child_label(el, walker)
                        ).strip().lower()
                        if name != target_name:
                            continue
                        uri = self._extract_link_uri(el, UIA).strip().lower()
                        if target_uri and uri and uri != target_uri:
                            continue
                        r = self.backend._rect(el)
                        score = 1 + (2 if (target_uri and uri == target_uri) else 0) + (2 if r == target_rect else 0)
                        if score > best_score:
                            best_score = score
                            best_el = el
                            if score >= 5:
                                break
                    except Exception:
                        continue
                if best_el is None:
                    return False
                try:
                    pat = best_el.GetCurrentPattern(UIA_INVOKE_PATTERN)
                    if pat:
                        inv = pat.QueryInterface(UIA.IUIAutomationInvokePattern)
                        inv.Invoke()
                        logging.info(f"Ctrl+Alt+N: invoked link {ctrl.name!r} directly via UIA InvokePattern.")
                        return True
                except Exception as e:
                    logging.debug(f"UIA InvokePattern failed for {ctrl.name!r}: {e!r}")
                # Try UIA GetClickablePoint for a guaranteed physical hit-point if Invoke wasn't supported
                try:
                    pt_res = best_el.GetClickablePoint()
                    if isinstance(pt_res, tuple) and len(pt_res) == 2 and pt_res[1]:
                        pt = pt_res[0]
                        px, py = int(getattr(pt, "x", 0)), int(getattr(pt, "y", 0))
                        if px > 0 or py > 0:
                            ctrl.rect = (px - 2, py - 2, px + 2, py + 2)
                except Exception:
                    pass
                return False
            except Exception as e:
                logging.debug(f"invoke_browser_link lookup failed: {e!r}")
                return False

    def _extract_link_uri(self, el, UIA) -> str:
        """Read a browser hyperlink's target URI from UIA ValuePattern or LegacyIAccessiblePattern."""
        try:
            pat = el.GetCurrentPattern(UIA_VALUE_PATTERN)
            if pat:
                if hasattr(pat, "CurrentValue"):
                    val = pat.CurrentValue
                else:
                    val = pat.QueryInterface(UIA.IUIAutomationValuePattern).CurrentValue
                if val and str(val).strip():
                    return str(val).strip()
        except Exception:
            pass
        try:
            pat = el.GetCurrentPattern(UIA_LEGACY_IACCESSIBLE_PATTERN)
            if pat:
                if hasattr(pat, "CurrentValue"):
                    val = pat.CurrentValue
                else:
                    val = pat.QueryInterface(UIA.IUIAutomationLegacyIAccessiblePattern).CurrentValue
                if val and str(val).strip():
                    return str(val).strip()
        except Exception:
            pass
        return ""

    def _is_legacy_hidden(self, el, UIA) -> bool:
        """True if MSAA/LegacyIAccessible marks the element invisible, offscreen, or unavailable."""
        try:
            pat = el.GetCurrentPattern(UIA_LEGACY_IACCESSIBLE_PATTERN)
            if pat:
                if hasattr(pat, "CurrentState"):
                    state = int(pat.CurrentState or 0)
                else:
                    state = int(pat.QueryInterface(UIA.IUIAutomationLegacyIAccessiblePattern).CurrentState or 0)
                if state & (STATE_SYSTEM_INVISIBLE | STATE_SYSTEM_OFFSCREEN | STATE_SYSTEM_UNAVAILABLE):
                    return True
        except Exception:
            pass
        return False

    def _find_browser_document(self, top, uia, UIA) -> Tuple[object, str]:
        """Locate the active web page UIA_DOCUMENT element (and its URL) inside a browser window
        so link scanning stays strictly within presented page content, excluding browser chrome."""
        try:
            if hasattr(uia, "CreatePropertyCondition") and hasattr(top, "FindAll"):
                cond = uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, UIA_DOCUMENT)
                found = top.FindAll(UIA_TREE_SCOPE_SUBTREE, cond)
                count = int(getattr(found, "Length", 0) or 0)
                best_doc = None
                best_area = -1
                for i in range(min(count, 10)):
                    try:
                        d = found.GetElement(i)
                        if bool(d.CurrentIsOffscreen):
                            continue
                        r = self.backend._rect(d)
                        area = width(r) * height(r)
                        if area > best_area:
                            best_area = area
                            best_doc = d
                    except Exception:
                        continue
                if best_doc is not None:
                    return best_doc, self._extract_link_uri(best_doc, UIA)
        except Exception:
            pass
        return top, ""

    def _selected_document_range(self, top, uia, UIA, hwnd: int):
        """Return ``(doc, text_pattern, selection_range)`` when non-empty web-page text is currently
        selected inside browser window ``hwnd`` (ignoring single-line address-bar Edit selections),
        else ``(None, None, None)``."""
        try:
            doc, tp = self.backend._document_with_selection(uia, UIA, hwnd)
            if doc is not None and tp is not None:
                ctype = getattr(doc, "CurrentControlType", 0)
                if ctype != UIA_EDIT:
                    sels = tp.GetSelection()
                    if sels and getattr(sels, "Length", 0) > 0:
                        sel = sels.GetElement(0)
                        if (sel.GetText(64) or "").strip():
                            return doc, tp, sel
        except Exception as e:
            logging.debug(f"Browser selection lookup failed: {e!r}")
        return None, None, None

    @staticmethod
    def _selection_rects(sel) -> List[Rect]:
        try:
            vals = list(sel.GetBoundingRectangles() or [])
        except Exception:
            return []
        rects: List[Rect] = []
        for i in range(0, len(vals) - 3, 4):
            left, top, w, h = (int(round(v)) for v in vals[i : i + 4])
            if w > 0 and h > 0:
                rects.append((left, top, left + w, top + h))
        return rects

    @staticmethod
    def _rects_overlap(a: Rect, b: Rect) -> bool:
        return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]

    def _current_cursor_pos(self) -> Optional[Tuple[int, int]]:
        if self._cursor_pos_fn is not None:
            try:
                return self._cursor_pos_fn()
            except Exception:
                return None
        if self._foreground_info is not None:
            return None  # mocked unit tests without an explicit cursor never read the real mouse
        try:
            return cursor_pos()
        except Exception:
            return None

    def _collect_browser_links_uia(self, hwnd: int, win_r: Rect) -> Tuple[List[WindowControl], bool, bool]:
        try:
            uia, UIA = self.backend._client()
            top = uia.ElementFromHandle(hwnd)
            if not top:
                return [], False, False
            if width(win_r) == 0 or height(win_r) == 0:
                try:
                    win_r = self.backend._rect(top)
                except Exception:
                    pass
            walker = uia.RawViewWalker
        except Exception as e:
            logging.debug(f"Browser link UIA init failed: {e!r}")
            return [], False, False

        sel_doc, sel_tp, sel_range = self._selected_document_range(top, uia, UIA, hwnd)
        if sel_doc is not None:
            scope_root = sel_doc
            page_url = self._extract_link_uri(sel_doc, UIA)
        else:
            scope_root, page_url = self._find_browser_document(top, uia, UIA)
        doc_r = win_r
        if scope_root is not top:
            try:
                dr = self.backend._rect(scope_root)
                if width(dr) > 50 and height(dr) > 50:
                    doc_r = dr
            except Exception:
                pass

        links: List[WindowControl] = []
        seen = set()

        def accept_element(el) -> None:
            try:
                if bool(el.CurrentIsOffscreen):
                    return
                if not self._is_enabled(el):
                    return
                if self._is_legacy_hidden(el, UIA):
                    return
                r = self.backend._rect(el)
                if width(r) <= 2 or height(r) <= 2:
                    return
                # Keep only links whose center lies within the visible web document viewport
                if width(doc_r) > 0 and height(doc_r) > 0:
                    cx = (r[0] + r[2]) // 2
                    cy = (r[1] + r[3]) // 2
                    if not (doc_r[0] <= cx <= doc_r[2] and doc_r[1] <= cy <= doc_r[3]):
                        return
                uri = self._extract_link_uri(el, UIA)
                if not is_valid_link_uri(uri):
                    return
                name = self._clean(getattr(el, "CurrentName", "")) or self._first_child_label(el, walker)
                if not name or not any(ch.isalnum() for ch in name):
                    return
                if _is_skip_navigation_link(name, uri, page_url):
                    return
                # Skip exact self-links that only reload the current page URL without navigating
                if page_url and "#" not in uri and uri.rstrip("/").lower() == page_url.rstrip("/").lower():
                    return
                key = (name.lower(), uri.lower(), r)
                if key in seen:
                    return
                seen.add(key)
                links.append(
                    WindowControl(
                        kind="link",
                        name=name,
                        position=spatial_position(r, win_r),
                        rect=r,
                        value=uri,
                        enabled=True,
                    )
                )
            except Exception:
                return

        # When text is selected in the browser, return ONLY links overlapping the selected text.
        if sel_range is not None and sel_tp is not None:
            # 1) Check if the selection lies inside a single hyperlink element (enclosing element / ancestor)
            try:
                enc = sel_range.GetEnclosingElement()
                cur = enc
                for _ in range(4):
                    if not cur:
                        break
                    if getattr(cur, "CurrentControlType", 0) == UIA_HYPERLINK:
                        accept_element(cur)
                        break
                    cur = walker.GetParentElement(cur) if hasattr(walker, "GetParentElement") else None
            except Exception:
                pass

            # 2) Direct children of the selected text range
            try:
                kids = sel_range.GetChildren()
                for i in range(int(getattr(kids, "Length", 0) or 0)):
                    ke = kids.GetElement(i)
                    if getattr(ke, "CurrentControlType", 0) == UIA_HYPERLINK:
                        accept_element(ke)
            except Exception:
                pass

            # 3) All document hyperlinks whose text range overlaps the selection (handles nested
            #    links inside paragraphs/lists and partial selections across a link's text)
            sel_rects = self._selection_rects(sel_range)
            if hasattr(uia, "CreatePropertyCondition") and hasattr(scope_root, "FindAll"):
                try:
                    cond = uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, UIA_HYPERLINK)
                    found = scope_root.FindAll(UIA_TREE_SCOPE_SUBTREE, cond)
                    count = int(getattr(found, "Length", 0) or 0)
                    for i in range(min(count, 2000)):
                        el = found.GetElement(i)
                        matched = False
                        try:
                            el_rng = sel_tp.RangeFromChild(el)
                            if el_rng is not None:
                                # Ranges overlap iff sel.Start < el.End and sel.End > el.Start
                                if sel_range.CompareEndpoints(0, el_rng, 1) < 0 and sel_range.CompareEndpoints(1, el_rng, 0) > 0:
                                    matched = True
                        except Exception:
                            if sel_rects:
                                try:
                                    er = self.backend._rect(el)
                                    matched = any(self._rects_overlap(er, sr) for sr in sel_rects)
                                except Exception:
                                    matched = False
                        if matched:
                            accept_element(el)
                except Exception as e:
                    logging.debug(f"Selected-text link FindAll failed: {e!r}")

            return links, True, False

        # Priority 2: nothing selected, but mouse pointer is directly over a clickable URI link
        # in the focused browser document -> suggest ONLY that pointed link!
        pt = self._current_cursor_pos()
        if pt is not None:
            px, py = pt
            in_doc = (
                width(doc_r) <= 0
                or height(doc_r) <= 0
                or (doc_r[0] <= px <= doc_r[2] and doc_r[1] <= py <= doc_r[3])
            )
            if in_doc and hasattr(uia, "ElementFromPoint"):
                try:
                    hit = uia.ElementFromPoint(UIA.tagPOINT(px, py))
                    cur = hit
                    for _ in range(6):
                        if not cur:
                            break
                        if getattr(cur, "CurrentControlType", 0) == UIA_HYPERLINK:
                            accept_element(cur)
                            if links:
                                return links[:1], False, True
                            break
                        cur = walker.GetParentElement(cur) if hasattr(walker, "GetParentElement") else None
                except Exception as e:
                    logging.debug(f"Pointer link lookup failed: {e!r}")

        used_findall = False
        if hasattr(uia, "CreatePropertyCondition") and hasattr(scope_root, "FindAll"):
            try:
                cond = uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, UIA_HYPERLINK)
                found = scope_root.FindAll(UIA_TREE_SCOPE_SUBTREE, cond)
                count = int(getattr(found, "Length", 0) or 0)
                used_findall = True
                for i in range(min(count, 2000)):
                    accept_element(found.GetElement(i))
            except Exception as e:
                logging.debug(f"Browser link FindAll failed; falling back to tree walk: {e!r}")

        if not used_findall and hasattr(walker, "GetFirstChildElement") and hasattr(walker, "GetNextSiblingElement"):
            visited = 0

            def walk(node, depth: int) -> None:
                nonlocal visited
                if depth > MAX_WALK_DEPTH or visited >= MAX_WALK_NODES * 2:
                    return
                try:
                    child = walker.GetFirstChildElement(node)
                except Exception:
                    return
                while child and visited < MAX_WALK_NODES * 2:
                    visited += 1
                    try:
                        offscreen = bool(child.CurrentIsOffscreen)
                        ctype = child.CurrentControlType
                    except Exception:
                        offscreen, ctype = False, 0
                    if not offscreen:
                        if ctype == UIA_HYPERLINK:
                            accept_element(child)
                        else:
                            walk(child, depth + 1)
                    try:
                        child = walker.GetNextSiblingElement(child)
                    except Exception:
                        break

            walk(scope_root, 1)

        # Fallback pointer hit check (e.g. CSS overlay over a link where ElementFromPoint hit a wrapper):
        # if the pointer lies directly inside a visible URI link's bounding box, target ONLY that link.
        if pt is not None and links:
            px, py = pt
            hits = [
                lk for lk in links
                if lk.rect[0] <= px <= lk.rect[2] and lk.rect[1] <= py <= lk.rect[3]
            ]
            if hits:
                smallest = min(hits, key=lambda lk: width(lk.rect) * height(lk.rect))
                return [smallest], False, True

        return links, False, False

    def _supplement_controls_via_findall(
        self, top, win_r: Rect, uia, walker, UIA, controls: List[WindowControl]
    ) -> None:
        """Supplement depth-limited tree walk with direct UIA FindAll subtree queries so deeply
        nested browser/Electron controls (e.g. Chrome's Address and search bar, web form inputs,
        links, checkboxes, and page buttons) are never missed."""
        if self._foreground_info is not None:
            return
        if not hasattr(uia, "CreatePropertyCondition") or not hasattr(top, "FindAll"):
            return
        seen = {(c.kind, c.name.strip().lower(), c.rect) for c in controls}
        queries = (
            (UIA_EDIT, "input", 20),
            (UIA_COMBO_BOX, "combobox", 15),
            (UIA_HYPERLINK, "link", 40),
            (UIA_CHECKBOX, "checkbox", 20),
            (UIA_RADIO_BUTTON, "radio", 15),
            (UIA_TAB_ITEM, "tab", 25),
            (UIA_BUTTON, "button", 40),
        )
        for ctype, kind, limit in queries:
            if len(controls) >= MAX_WINDOW_CONTROLS:
                break
            try:
                cond = uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROP, ctype)
                found = top.FindAll(UIA_TREE_SCOPE_SUBTREE, cond)
                count = int(getattr(found, "Length", 0) or 0)
            except Exception:
                continue
            added = 0
            for i in range(min(count, limit * 2)):
                if len(controls) >= MAX_WINDOW_CONTROLS or added >= limit:
                    break
                try:
                    el = found.GetElement(i)
                    if bool(el.CurrentIsOffscreen):
                        continue
                    r = self.backend._rect(el)
                    if width(r) <= 0 or height(r) <= 0:
                        continue
                    name = self._clean(getattr(el, "CurrentName", "")) or self._first_child_label(el, walker)
                    if not name:
                        continue
                    actual_kind = kind
                    val = ""
                    checked = None
                    if ctype == UIA_EDIT:
                        if height(r) >= 140 and width(r) >= 260:
                            actual_kind = "editor"
                        else:
                            val = self._clean(self._extract_text_of(el, UIA))[:120]
                    elif ctype == UIA_COMBO_BOX:
                        val = self._clean(self._extract_text_of(el, UIA))[:120]
                    elif ctype == UIA_CHECKBOX:
                        checked = self._toggle_state(el, UIA)
                    elif ctype == UIA_RADIO_BUTTON:
                        checked = self._is_selected(el, UIA)
                    key = (actual_kind, name.lower(), r)
                    if key in seen:
                        continue
                    seen.add(key)
                    controls.append(
                        WindowControl(
                            kind=actual_kind,
                            name=name,
                            position=spatial_position(r, win_r),
                            rect=r,
                            value=val,
                            enabled=self._is_enabled(el),
                            checked=checked,
                        )
                    )
                    added += 1
                except Exception:
                    continue
