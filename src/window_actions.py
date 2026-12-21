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
from typing import Callable, Optional

from src.screen_images import Rect, height, per_monitor_dpi, width
from src.window_inspector import WindowControl, WindowSnapshot

# Win32 SendInput constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_CONTROL = 0x11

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
        type_fn: Callable[[str], None] = win32_type_unicode,
        clear_fn: Callable[[], None] = win32_clear_focused_field,
        focus_check_fn: Callable[[Rect], bool] = _win32_focused_in_rect,
        foreground_fn: Callable[[int], None] = _win32_ensure_foreground,
    ):
        self._click = click_fn
        self._type = type_fn
        self._clear = clear_fn
        self._focus_check = focus_check_fn
        self._foreground = foreground_fn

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
