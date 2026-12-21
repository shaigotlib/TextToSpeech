"""Offline, focused-window-only UI action executor for Ctrl+Alt+L voice commands.

Executes spoken user requests strictly inside the currently focused window (and its open popup
menus) using Windows UI Automation + Win32 ``SendInput`` (zero network calls):
- Clicking buttons, links, menu/submenu items, checkboxes, radio buttons, tabs, and dropdowns;
- Selecting items in navigation panes, trees, lists, and menus;
- Writing, replacing, or clearing text in a named text box or the focused editor (supports both
  English and Hebrew Unicode text via ``KEYEVENTF_UNICODE`` regardless of active keyboard layout).
"""

import ctypes
import ctypes.wintypes as wt
import logging
import re
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from src.screen_images import Rect, height, per_monitor_dpi, width
from src.window_inspector import WindowControl, WindowRegion, WindowSnapshot

# Win32 SendInput constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_CONTROL = 0x11
VK_ESCAPE = 0x1B

_OPEN_WITH_MENU_RE = re.compile(r"^\s*(?:open\s+with|פתח\s+באמצעות)\b", re.I)
_SHOW_MORE_OPTIONS_RE = re.compile(r"^\s*(?:show\s+more\s+options|הצג\s+אפשרויות\s+נוספות)\b", re.I)
_NON_APP_OPEN_WITH_RE = re.compile(
    r"\b(?:choose\s+another\s+app|more\s+apps|search\s+the\s+microsoft\s+store|look\s+for\s+an\s+app)\b|"
    r"בחר\s+אפליקציה\s+אחרת|חפש\s+ב",
    re.I,
)
_APP_ALIASES = {
    "notepad": ("notepad",),
    "פנקס רשימות": ("notepad", "פנקס רשימות"),
    "notepad++": ("notepad++",),
    "notepad plus plus": ("notepad++",),
    "notepad plus": ("notepad++",),
    "vs code": ("visual studio code", "vs code", "code"),
    "vscode": ("visual studio code", "vs code", "code"),
    "visual studio code": ("visual studio code", "vs code"),
    "chrome": ("google chrome", "chrome"),
    "google chrome": ("google chrome", "chrome"),
    "edge": ("microsoft edge", "edge"),
    "microsoft edge": ("microsoft edge", "edge"),
    "firefox": ("firefox", "mozilla firefox"),
    "word": ("word", "microsoft word"),
    "microsoft word": ("word", "microsoft word"),
    "excel": ("excel", "microsoft excel"),
    "microsoft excel": ("excel", "microsoft excel"),
    "powerpoint": ("powerpoint", "microsoft powerpoint"),
    "microsoft powerpoint": ("powerpoint", "microsoft powerpoint"),
    "paint": ("paint", "צייר"),
    "צייר": ("paint", "צייר"),
    "photos": ("photos", "תמונות"),
    "תמונות": ("photos", "תמונות"),
    "wordpad": ("wordpad",),
    "acrobat": ("adobe acrobat", "acrobat"),
    "adobe": ("adobe acrobat", "adobe reader"),
    "adobe acrobat": ("adobe acrobat", "acrobat"),
    "vlc": ("vlc media player", "vlc"),
}

# Risky / destructive / submit control names (English & Hebrew) that require spoken confirmation
_RISKY_LABEL_RE = re.compile(
    r"\b(?:delete|remove|erase|destroy|purge|send|submit|close|exit|quit|pay|payment|purchase|buy|"
    r"checkout|place\s+order|confirm\s+order|reset|format|uninstall|discard|sign\s+out|log\s+out|"
    r"logout|shut\s+down|shutdown|restart|reboot|clear\s+all|unsubscribe|revoke|publish)\b|"
    r"מחק|מחיקה|הסר|הסרה|שלח|שליחה|סגור|סגירה|צא|יציאה|שלם|תשלום|רכוש|רכישה|אפס|איפוס|התנתק|בטל\s+שינויים|פרסם",
    re.I,
)


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wt.DWORD),
        ("wParamL", wt.WORD),
        ("wParamH", wt.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wt.DWORD),
        ("u", _INPUT_UNION),
    ]


@dataclass
class ActionPlan:
    """Resolved, executable action strictly scoped to ``snapshot``."""

    kind: str  # "click", "select", "write", "replace", "clear"
    control: Optional[WindowControl] = None
    target_label: str = ""
    text: str = ""
    risky: bool = False


@dataclass
class ActionResult:
    ok: bool
    error: str = ""
    matched_app: str = ""


def _norm_app_name(name: str) -> str:
    s = (name or "").strip().lower()
    s = re.sub(r"\s*\([^)]*\)\s*$", "", s)
    s = re.sub(r"\b(?:app|application|program|editor)\b", " ", s)
    s = re.sub(r"\s*plus\s+plus\b", "++", s)
    s = re.sub(r"\s*\+\+", "++", s)
    return " ".join(s.split()).strip()


def match_open_with_app(requested_app: str, menu_items: List[str]) -> Optional[int]:
    """Match ``requested_app`` strictly against real app entries in an 'Open with' menu.
    Returns the 0-based index in ``menu_items``, or None if the app is not available there."""
    req = _norm_app_name(requested_app)
    if not req:
        return None
    alias_targets = _APP_ALIASES.get(req, (req,))
    best_idx: Optional[int] = None
    best_score = 0

    for i, raw_item in enumerate(menu_items):
        if not raw_item or _NON_APP_OPEN_WITH_RE.search(raw_item):
            continue
        item = _norm_app_name(raw_item)
        if not item:
            continue
        score = 0
        for alias in alias_targets:
            # Keep "notepad" distinct from "notepad++" unless the user explicitly asked for ++
            if alias == "notepad" and "++" in item:
                continue
            if alias == "notepad++" and "++" not in item:
                continue
            if item == alias:
                score = max(score, 100)
            elif item.startswith(alias + " ") or item.endswith(" " + alias):
                score = max(score, 85)
            elif re.search(rf"(?:^|\W){re.escape(alias)}(?:$|\W)", item):
                score = max(score, 75)
        if score > best_score:
            best_score = score
            best_idx = i

    return best_idx if best_score >= 75 else None


def is_risky_action(kind: str, control: Optional[WindowControl] = None, target_label: str = "") -> bool:
    """Return True if executing this action could be destructive or submit/send data and should
    ask the user for spoken confirmation first."""
    label = (control.name if control is not None and control.name else target_label) or ""
    if kind in ("clear", "replace"):
        if control is None or control.kind == "editor" or bool(control.value):
            return True
    if kind in ("click", "select"):
        if _RISKY_LABEL_RE.search(label):
            return True
    return False


def _rect_center(r: Rect) -> Optional[tuple]:
    if width(r) <= 0 or height(r) <= 0:
        return None
    return (r[0] + r[2]) // 2, (r[1] + r[3]) // 2


def _send_inputs(inputs) -> None:
    arr = (_INPUT * len(inputs))(*inputs)
    ctypes.windll.user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))


def win32_left_click(x: int, y: int) -> None:
    """Move cursor to physical screen pixel ``(x, y)`` and perform a clean left mouse click."""
    with per_monitor_dpi():
        ctypes.windll.user32.SetCursorPos(int(x), int(y))
        time.sleep(0.03)
        down = _INPUT(type=INPUT_MOUSE, u=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN)))
        up = _INPUT(type=INPUT_MOUSE, u=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP)))
        _send_inputs([down])
        time.sleep(0.025)
        _send_inputs([up])


def win32_right_click(x: int, y: int) -> None:
    """Move cursor to physical screen pixel ``(x, y)`` and perform a clean right mouse click."""
    with per_monitor_dpi():
        ctypes.windll.user32.SetCursorPos(int(x), int(y))
        time.sleep(0.03)
        down = _INPUT(type=INPUT_MOUSE, u=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=MOUSEEVENTF_RIGHTDOWN)))
        up = _INPUT(type=INPUT_MOUSE, u=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=MOUSEEVENTF_RIGHTUP)))
        _send_inputs([down])
        time.sleep(0.025)
        _send_inputs([up])


def win32_hover(x: int, y: int) -> None:
    """Move cursor to physical screen pixel ``(x, y)`` without clicking (expands submenus)."""
    with per_monitor_dpi():
        ctypes.windll.user32.SetCursorPos(int(x), int(y))


def win32_press_escape() -> None:
    """Press Escape to dismiss an open context menu or submenu cleanly."""
    win32_send_vk(VK_ESCAPE, ctrl=False)


def win32_send_vk(vk: int, ctrl: bool = False) -> None:
    """Send a virtual key press (optionally with Ctrl held)."""
    events = []
    if ctrl:
        events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_CONTROL))))
    events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk))))
    events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, dwFlags=KEYEVENTF_KEYUP))))
    if ctrl:
        events.append(_INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(wVk=VK_CONTROL, dwFlags=KEYEVENTF_KEYUP))))
    _send_inputs(events)


def win32_clear_focused_field() -> None:
    """Select all (Ctrl+A) and delete the contents of the currently focused input/editor."""
    win32_send_vk(ord("A"), ctrl=True)
    time.sleep(0.03)
    win32_send_vk(VK_BACK, ctrl=False)
    time.sleep(0.02)


def win32_type_unicode(text: str) -> None:
    """Type arbitrary English or Hebrew UTF-16 text at the cursor via ``KEYEVENTF_UNICODE``."""
    if not text:
        return
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    batch = []

    def flush() -> None:
        if batch:
            _send_inputs(batch)
            batch.clear()
            time.sleep(0.01)

    for ch in normalized:
        if ch == "\n":
            flush()
            win32_send_vk(VK_RETURN)
            time.sleep(0.01)
            continue
        if ch == "\t":
            flush()
            win32_send_vk(VK_TAB)
            time.sleep(0.01)
            continue
        # Encode as UTF-16LE code units so surrogate pairs work too
        raw = ch.encode("utf-16-le")
        for i in range(0, len(raw), 2):
            code_unit = raw[i] | (raw[i + 1] << 8)
            batch.append(
                _INPUT(type=INPUT_KEYBOARD, u=_INPUT_UNION(ki=_KEYBDINPUT(wScan=code_unit, dwFlags=KEYEVENTF_UNICODE)))
            )
            batch.append(
                _INPUT(
                    type=INPUT_KEYBOARD,
                    u=_INPUT_UNION(ki=_KEYBDINPUT(wScan=code_unit, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)),
                )
            )
            if len(batch) >= 32:
                flush()
    flush()


def _win32_focused_in_rect(r: Rect) -> bool:
    """Return True if the current UIA focused element already lies inside ``r``."""
    if width(r) <= 0 or height(r) <= 0:
        return False
    try:
        from src.screen_images import UiaBackend

        backend = UiaBackend()
        uia, _ = backend._client()
        el = uia.GetFocusedElement()
        if not el:
            return False
        fr = backend._rect(el)
        if width(fr) <= 0 or height(fr) <= 0:
            return False
        cx = (fr[0] + fr[2]) // 2
        cy = (fr[1] + fr[3]) // 2
        return r[0] <= cx <= r[2] and r[1] <= cy <= r[3]
    except Exception:
        return False


def _win32_ensure_foreground(hwnd: int) -> None:
    """Bring ``hwnd`` back to foreground only if it is no longer active."""
    if not hwnd:
        return
    try:
        import win32gui

        if win32gui.GetForegroundWindow() != hwnd:
            win32gui.SetForegroundWindow(hwnd)
            time.sleep(0.04)
    except Exception:
        pass


class WindowActionExecutor:
    """Executes ``ActionPlan`` actions strictly within the focused window."""

    def __init__(
        self,
        click_fn: Callable[[int, int], None] = win32_left_click,
        right_click_fn: Callable[[int, int], None] = win32_right_click,
        hover_fn: Callable[[int, int], None] = win32_hover,
        escape_fn: Callable[[], None] = win32_press_escape,
        type_fn: Callable[[str], None] = win32_type_unicode,
        clear_fn: Callable[[], None] = win32_clear_focused_field,
        focus_check_fn: Callable[[Rect], bool] = _win32_focused_in_rect,
        foreground_fn: Callable[[int], None] = _win32_ensure_foreground,
        sleep_fn: Callable[[float], None] = time.sleep,
        menu_wait_s: float = 0.35,
    ):
        self._click = click_fn
        self._right_click = right_click_fn
        self._hover = hover_fn
        self._escape = escape_fn
        self._type = type_fn
        self._clear = clear_fn
        self._focus_check = focus_check_fn
        self._foreground = foreground_fn
        self._sleep = sleep_fn
        self._menu_wait_s = menu_wait_s

    @staticmethod
    def _find_menu_item(popups: List[WindowRegion], pattern: re.Pattern) -> Optional[Tuple[WindowRegion, int]]:
        for reg in popups:
            for idx, lbl in enumerate(reg.items):
                if pattern.search(lbl or ""):
                    return reg, idx
        return None

    def _dismiss_menus(self) -> None:
        try:
            self._escape()
            self._sleep(0.05)
            self._escape()
        except Exception:
            pass

    def open_with(
        self,
        snapshot: WindowSnapshot,
        file_control: WindowControl,
        requested_app: str,
        inspect_popups_fn: Callable[[int], List[WindowRegion]],
    ) -> ActionResult:
        """Mimic right-clicking ``file_control`` -> 'Open with' -> ``requested_app``.
        If ``requested_app`` is not among the available 'Open with' menu items, dismisses the
        context menu and returns ``ActionResult(False, error='app_not_found')``."""
        if snapshot is None or file_control is None:
            return ActionResult(False, "No target file resolved.")
        center = _rect_center(file_control.rect)
        if center is None:
            return ActionResult(False, f"Could not determine screen position of {file_control.name}.")
        try:
            self._foreground(snapshot.hwnd)
            logging.info(f"WindowAction open_with: right-clicking {file_control.name!r} at {center} for app {requested_app!r}")
            self._right_click(center[0], center[1])
            self._sleep(self._menu_wait_s)

            popups = inspect_popups_fn(snapshot.hwnd) or []
            found = self._find_menu_item(popups, _OPEN_WITH_MENU_RE)
            # On some Windows 11 layouts, 'Open with' may sit under 'Show more options'
            if found is None:
                more = self._find_menu_item(popups, _SHOW_MORE_OPTIONS_RE)
                if more is not None:
                    more_reg, more_idx = more
                    more_rect = more_reg.item_rects[more_idx] if more_idx < len(more_reg.item_rects) else (0, 0, 0, 0)
                    more_pt = _rect_center(more_rect)
                    if more_pt is not None:
                        self._click(more_pt[0], more_pt[1])
                        self._sleep(self._menu_wait_s)
                        popups = inspect_popups_fn(snapshot.hwnd) or []
                        found = self._find_menu_item(popups, _OPEN_WITH_MENU_RE)

            if found is None:
                self._dismiss_menus()
                return ActionResult(False, "no_open_with_menu")

            ow_reg, ow_idx = found
            ow_rect = ow_reg.item_rects[ow_idx] if ow_idx < len(ow_reg.item_rects) else (0, 0, 0, 0)
            ow_pt = _rect_center(ow_rect)
            if ow_pt is None:
                self._dismiss_menus()
                return ActionResult(False, "no_open_with_menu")

            parent_items = tuple(ow_reg.items)
            # Hover 'Open with' to expand its submenu; fall back to clicking if hover didn't open it
            self._hover(ow_pt[0], ow_pt[1])
            self._sleep(self._menu_wait_s)
            sub_popups = inspect_popups_fn(snapshot.hwnd) or []
            submenu = next(
                (p for p in sub_popups if tuple(p.items) != parent_items and not self._find_menu_item([p], _OPEN_WITH_MENU_RE)),
                None,
            )
            if submenu is None:
                self._click(ow_pt[0], ow_pt[1])
                self._sleep(self._menu_wait_s)
                sub_popups = inspect_popups_fn(snapshot.hwnd) or []
                submenu = next(
                    (p for p in sub_popups if tuple(p.items) != parent_items and not self._find_menu_item([p], _OPEN_WITH_MENU_RE)),
                    None,
                )

            if submenu is None or not submenu.items:
                self._dismiss_menus()
                return ActionResult(False, "app_not_found")

            logging.info(f"Open with submenu items: {submenu.items}")
            app_idx = match_open_with_app(requested_app, submenu.items)
            if app_idx is None:
                self._dismiss_menus()
                return ActionResult(False, "app_not_found")

            app_name = submenu.items[app_idx]
            app_rect = submenu.item_rects[app_idx] if app_idx < len(submenu.item_rects) else (0, 0, 0, 0)
            app_pt = _rect_center(app_rect)
            if app_pt is None:
                self._dismiss_menus()
                return ActionResult(False, f"Could not determine screen position of {app_name}.")
            logging.info(f"WindowAction open_with: clicking {app_name!r} at {app_pt}")
            self._click(app_pt[0], app_pt[1])
            return ActionResult(True, matched_app=app_name)
        except Exception as e:
            self._dismiss_menus()
            logging.error(f"WindowAction open_with failed: {e!r}")
            return ActionResult(False, str(e))

    def execute(self, snapshot: WindowSnapshot, plan: ActionPlan) -> ActionResult:
        if snapshot is None:
            return ActionResult(False, "No focused window.")
        ctrl = plan.control
        if plan.kind in ("click", "select"):
            if ctrl is None:
                return ActionResult(False, "No target control resolved.")
            if not ctrl.enabled:
                return ActionResult(False, f"{ctrl.name} is disabled.")
            center = _rect_center(ctrl.rect)
            if center is None:
                return ActionResult(False, f"Could not determine screen position of {ctrl.name}.")
            try:
                self._foreground(snapshot.hwnd)
                logging.info(f"WindowAction {plan.kind}: {ctrl.kind} {ctrl.name!r} at {center}")
                self._click(center[0], center[1])
                return ActionResult(True)
            except Exception as e:
                logging.error(f"WindowAction {plan.kind} failed on {ctrl.name!r}: {e!r}")
                return ActionResult(False, str(e))

        if plan.kind in ("write", "replace", "clear"):
            try:
                self._foreground(snapshot.hwnd)
                if ctrl is not None:
                    if not ctrl.enabled:
                        return ActionResult(False, f"{ctrl.name} is disabled.")
                    center = _rect_center(ctrl.rect)
                    if center is not None:
                        # For an editor, keep the user's current caret position if already focused
                        if ctrl.kind != "editor" or not self._focus_check(ctrl.rect):
                            self._click(center[0], center[1])
                            time.sleep(0.05)
                if plan.kind in ("replace", "clear"):
                    self._clear()
                if plan.kind in ("write", "replace") and plan.text:
                    self._type(plan.text)
                logging.info(
                    f"WindowAction {plan.kind}: target={(ctrl.name if ctrl else 'focused')!r} "
                    f"({len(plan.text)} chars)"
                )
                return ActionResult(True)
            except Exception as e:
                logging.error(f"WindowAction {plan.kind} failed: {e!r}")
                return ActionResult(False, str(e))

        return ActionResult(False, f"Unsupported action kind: {plan.kind}")
