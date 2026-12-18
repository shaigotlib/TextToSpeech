import time
import re
import ctypes
import logging
import threading
from typing import Dict, Any, List, Optional, Tuple
import win32clipboard
import win32con
import win32gui

# Unique sentinel string used to detect fresh clipboard copy events
CLIPBOARD_SENTINEL = "__READ_ALOUD_CLIPBOARD_SENTINEL_TOKEN_V2__"

# Clipboard formats whose data is NOT a plain memory block (GDI/metafile handles, owner-drawn
# or private formats). They cannot be duplicated byte-for-byte, so they are skipped (logged).
# Windows re-synthesizes CF_BITMAP from CF_DIB/CF_DIBV5 and CF_METAFILEPICT from
# CF_ENHMETAFILE on demand, so images survive through their DIB/PNG forms.
CF_BITMAP = 2
CF_METAFILEPICT = 3
CF_PALETTE = 9
CF_ENHMETAFILE = 14
CF_OWNERDISPLAY = 0x0080
CF_DSPBITMAP = 0x0082
CF_DSPMETAFILEPICT = 0x0083
CF_DSPENHMETAFILE = 0x008E
CF_PRIVATEFIRST, CF_PRIVATELAST = 0x0200, 0x02FF
CF_GDIOBJFIRST, CF_GDIOBJLAST = 0x0300, 0x03FF
NON_MEMORY_FORMATS = {
    CF_BITMAP, CF_METAFILEPICT, CF_PALETTE, CF_ENHMETAFILE,
    CF_OWNERDISPLAY, CF_DSPBITMAP, CF_DSPMETAFILEPICT, CF_DSPENHMETAFILE,
}
# Safety cap for a single clipboard backup (e.g. a huge screenshot in several formats).
CLIPBOARD_BACKUP_MAX_BYTES = 256 * 1024 * 1024


def is_copyable_format(fmt: int) -> bool:
    """True for clipboard formats whose data is an HGLOBAL memory block we can duplicate."""
    if fmt in NON_MEMORY_FORMATS:
        return False
    if CF_PRIVATEFIRST <= fmt <= CF_PRIVATELAST or CF_GDIOBJFIRST <= fmt <= CF_GDIOBJLAST:
        return False
    return True


class Win32ClipboardAPI:
    """Raw clipboard access: enumerates formats and copies each HGLOBAL's exact bytes."""

    def __init__(self):
        self._k32 = ctypes.windll.kernel32
        self._k32.GlobalSize.restype = ctypes.c_size_t
        self._k32.GlobalSize.argtypes = [ctypes.c_void_p]
        self._k32.GlobalLock.restype = ctypes.c_void_p
        self._k32.GlobalLock.argtypes = [ctypes.c_void_p]
        self._k32.GlobalUnlock.argtypes = [ctypes.c_void_p]

    def open(self) -> None:
        win32clipboard.OpenClipboard()

    def close(self) -> None:
        win32clipboard.CloseClipboard()

    def formats(self) -> List[int]:
        out, fmt = [], 0
        while True:
            fmt = win32clipboard.EnumClipboardFormats(fmt)
            if not fmt:
                return out
            out.append(fmt)

    def format_name(self, fmt: int) -> str:
        try:
            return win32clipboard.GetClipboardFormatName(fmt)
        except Exception:
            return str(fmt)

    def get_bytes(self, fmt: int) -> Optional[bytes]:
        """Exact bytes of the format's memory block, or None if the data cannot be obtained
        (for example a delayed-rendering owner that failed to render it)."""
        handle = win32clipboard.GetClipboardDataHandle(fmt)
        if not handle:
            return None
        size = self._k32.GlobalSize(handle)
        ptr = self._k32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.string_at(ptr, size)
        finally:
            self._k32.GlobalUnlock(handle)

    def empty(self) -> None:
        win32clipboard.EmptyClipboard()

    def set_bytes(self, fmt: int, data: bytes) -> None:
        # Raw bytes are copied into a new HGLOBAL by pywin32 for every format.
        win32clipboard.SetClipboardData(fmt, data)


# One capture at a time per process. Hotkey callbacks run on their own threads, and the Windows
# clipboard is opened per task (not per thread): if two captures overlapped (for example
# Ctrl+Alt+T and Ctrl+Alt+R pressed together), one thread's CloseClipboard would end the other's
# session in the middle of its restore and the user's clipboard could be partly lost.
_CAPTURE_LOCK = threading.Lock()

# Known console and terminal window class names
TERMINAL_WINDOW_CLASSES = {
    "cascadia_hosting_window_class",  # Windows Terminal
    "consolewindowclass",             # Legacy cmd / powershell console
    "pseudoconsolewindow",            # ConPTY pseudoconsole
}


class TextCapturer:
    """Safely captures highlighted text across standard GUI apps and terminal windows
    while preserving and restoring the user's prior clipboard content.
    """

    def __init__(self, clipboard_api: Any = None):
        self._user32 = ctypes.windll.user32
        self._clipboard = clipboard_api if clipboard_api is not None else Win32ClipboardAPI()

    def is_terminal_class(self, class_name: str) -> bool:
        """Check if window class belongs to a Windows Terminal or Console host."""
        if not class_name:
            return False
        return class_name.lower().strip() in TERMINAL_WINDOW_CLASSES

    def get_foreground_window_info(self) -> Tuple[int, str, str]:
        """Return (hwnd, class_name, title) of currently focused foreground window."""
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            return 0, "", ""
        try:
            class_name = win32gui.GetClassName(hwnd)
            title = win32gui.GetWindowText(hwnd)
            return hwnd, class_name, title
        except Exception:
            return hwnd, "", ""

    def get_clipboard_text(self, retries: int = 5, delay: float = 0.02) -> Optional[str]:
        """Read current unicode text from the Windows clipboard safely."""
        cb = self._clipboard
        for _ in range(retries):
            try:
                cb.open()
            except Exception:
                time.sleep(delay)
                continue
            try:
                if win32con.CF_UNICODETEXT not in cb.formats():
                    return None
                data = cb.get_bytes(win32con.CF_UNICODETEXT)
                return self._text_from_items([(win32con.CF_UNICODETEXT, data)]) if data is not None else None
            except Exception:
                return None
            finally:
                try:
                    cb.close()
                except Exception:
                    pass
        return None

    def set_clipboard_text(self, text: Optional[str], retries: int = 5, delay: float = 0.02) -> bool:
        """Set unicode text into the Windows clipboard safely (None empties it)."""
        cb = self._clipboard
        for _ in range(retries):
            try:
                cb.open()
            except Exception:
                time.sleep(delay)
                continue
            try:
                cb.empty()
                if text is not None:
                    cb.set_bytes(win32con.CF_UNICODETEXT, (text + "\x00").encode("utf-16-le"))
                return True
            except Exception:
                return False
            finally:
                try:
                    cb.close()
                except Exception:
                    pass
        return False

    def backup_clipboard(self, retries: int = 5, delay: float = 0.02) -> Dict[str, Any]:
        """Save every clipboard format that can be duplicated (text, images as DIB/DIBV5/PNG,
        HTML Format, Rich Text Format, file lists, ...), not only text. Formats that are GDI
        handles, owner-drawn, private, or that fail to render are skipped and logged."""
        cb = self._clipboard
        for _ in range(retries):
            try:
                cb.open()
            except Exception:
                time.sleep(delay)
                continue
            try:
                items: List[Tuple[int, bytes]] = []
                skipped: List[str] = []
                total = 0
                for fmt in cb.formats():
                    if not is_copyable_format(fmt):
                        skipped.append(f"{cb.format_name(fmt)} (handle-based)")
                        continue
                    try:
                        data = cb.get_bytes(fmt)
                    except Exception as e:
                        data = None
                        logging.debug(f"Clipboard format {fmt} could not be read: {e!r}")
                    if data is None:
                        skipped.append(f"{cb.format_name(fmt)} (not renderable)")
                        continue
                    if total + len(data) > CLIPBOARD_BACKUP_MAX_BYTES:
                        skipped.append(f"{cb.format_name(fmt)} (too large: {len(data)} bytes)")
                        continue
                    total += len(data)
                    items.append((fmt, data))
            finally:
                try:
                    cb.close()
                except Exception:
                    pass
            if skipped:
                logging.info(f"Clipboard backup skipped format(s) that cannot be duplicated: {', '.join(skipped)}")
            return {"text": self._text_from_items(items), "formats": items, "complete": True}
        logging.warning("Clipboard could not be opened for backup; only text will be restored.")
        return {"text": self.get_clipboard_text(), "formats": None, "complete": False}

    @staticmethod
    def _text_from_items(items: List[Tuple[int, bytes]]) -> Optional[str]:
        for fmt, data in items:
            if fmt == win32con.CF_UNICODETEXT:
                text = data.decode("utf-16-le", errors="replace")
                return text.split("\x00", 1)[0]
        return None

    def restore_clipboard(self, backup: Dict[str, Any], retries: int = 5, delay: float = 0.02) -> bool:
        """Restore everything saved by backup_clipboard (an empty backup empties the clipboard)."""
        items = backup.get("formats")
        if items is None:  # partial (text-only) backup
            return self.set_clipboard_text(backup.get("text"))
        # The whole restore (open, empty, set every format, close) is one transaction: if any
        # format fails (e.g. error 1418 "Thread does not have a clipboard open" because another
        # program took the clipboard mid-restore) the transaction is retried from the start, so
        # the user never ends up with a partial clipboard.
        cb = self._clipboard
        failed: List[str] = []
        for _ in range(retries):
            try:
                cb.open()
            except Exception:
                time.sleep(delay)
                continue
            failed = []
            try:
                cb.empty()
                for fmt, data in items:
                    try:
                        cb.set_bytes(fmt, data)
                    except Exception as e:
                        failed.append(f"{fmt} ({e!r})")
            except Exception as e:
                failed.append(f"empty ({e!r})")
            finally:
                try:
                    cb.close()
                except Exception:
                    pass
            if not failed:
                return True
            logging.debug(f"Clipboard restore incomplete, retrying: {failed}")
            time.sleep(delay)
        if failed:
            logging.warning(f"Clipboard format(s) could not be restored: {', '.join(failed)}")
        return False

    def clean_text(self, text: Optional[str]) -> str:
        """Strip trailing/leading whitespace and non-printable control characters."""
        if not text:
            return ""
        # Remove non-printable control characters except newline and tab
        cleaned = "".join(ch for ch in text if ch >= " " or ch in "\t\n\r")
        return cleaned.strip()

    def normalize_terminal_text(self, text: str, is_terminal: bool) -> str:
        """Restores proper Hebrew logical order if copied from terminal visual buffer.
        Never alters text from GUI applications (Chrome, Notepad, Teams, Word, etc.).
        """
        if not is_terminal or not text:
            return text

        # Check if text contains any Hebrew characters
        if not any("֐" <= c <= "׿" for c in text):
            return text

        lines = text.split("\n")
        normalized_lines = []

        for line in lines:
            if not any("֐" <= c <= "׿" for c in line):
                normalized_lines.append(line)
                continue

            # In visual terminal order, the line was rendered left-to-right.
            # Hebrew words were rendered LTR (letters backwards), and words were placed LTR.
            # Non-Hebrew chunks (English words, numbers, symbols) retain their internal LTR order.
            pattern = re.compile(r"([֐-׿]+|[^֐-׿]+)")
            chunks = pattern.findall(line)

            reordered = []
            for c in chunks:
                if any("֐" <= ch <= "׿" for ch in c):
                    reordered.append(c[::-1])
                else:
                    reordered.append(c)

            normalized_lines.append("".join(reordered[::-1]))

        return "\n".join(normalized_lines)

    def has_speakable_content(self, text: Optional[str]) -> bool:
        """Check if text contains actual pronounceable words or numbers."""
        if not text:
            return False
        return any(c.isalnum() for c in text)

    def simulate_copy(self, is_terminal: bool = False) -> None:
        """Release physically held hotkeys and trigger application copy sequence via native Win32 input."""
        KEYEVENTF_KEYUP = 0x0002
        VK_R = 0x52
        VK_MENU = 0x12     # Alt
        VK_SHIFT = 0x10
        VK_CONTROL = 0x11
        VK_C = 0x43

        try:
            # Release all physical modifier keys involved in Ctrl+Alt+R
            for vk in (VK_R, VK_MENU, VK_SHIFT, VK_CONTROL):
                self._user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
            time.sleep(0.02)

            if is_terminal:
                # In Windows Terminal, Ctrl+Shift+C copies selection without aborting
                self._user32.keybd_event(VK_CONTROL, 0, 0, 0)
                self._user32.keybd_event(VK_SHIFT, 0, 0, 0)
                self._user32.keybd_event(VK_C, 0, 0, 0)
                time.sleep(0.02)
                self._user32.keybd_event(VK_C, 0, KEYEVENTF_KEYUP, 0)
                self._user32.keybd_event(VK_SHIFT, 0, KEYEVENTF_KEYUP, 0)
                self._user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
                time.sleep(0.02)
                # Fallback standard Ctrl+C
                self._user32.keybd_event(VK_CONTROL, 0, 0, 0)
                self._user32.keybd_event(VK_C, 0, 0, 0)
                time.sleep(0.02)
                self._user32.keybd_event(VK_C, 0, KEYEVENTF_KEYUP, 0)
                self._user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
            else:
                # Standard Windows copy shortcut across Notepad, Chrome, Word, Outlook, etc.
                self._user32.keybd_event(VK_CONTROL, 0, 0, 0)
                self._user32.keybd_event(VK_C, 0, 0, 0)
                time.sleep(0.02)
                self._user32.keybd_event(VK_C, 0, KEYEVENTF_KEYUP, 0)
                self._user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
        except Exception:
            pass

    def get_selected_text(self, timeout_ms: int = 400) -> str:
        """Capture highlighted text across the active application window:
        1. Backs up current clipboard.
        2. Detects active window type (Terminal vs GUI app).
        3. Sets a sentinel marker in the clipboard.
        4. Triggers copy sequence.
        5. Polls clipboard for newly copied content.
        6. Restores original clipboard.
        7. Returns the captured text.
        Captures are serialized process-wide (see _CAPTURE_LOCK).
        """
        with _CAPTURE_LOCK:
            return self._capture_selected_text(timeout_ms)

    def _capture_selected_text(self, timeout_ms: int) -> str:
        backup = self.backup_clipboard()
        hwnd, class_name, _ = self.get_foreground_window_info()
        is_terminal = self.is_terminal_class(class_name)

        # Set sentinel marker so we can distinguish freshly copied text from pre-existing
        self.set_clipboard_text(CLIPBOARD_SENTINEL)
        time.sleep(0.02)

        # Trigger application copy
        self.simulate_copy(is_terminal=is_terminal)

        # Poll for new content arriving in clipboard
        start = time.time()
        timeout_sec = timeout_ms / 1000.0
        selected = ""

        while (time.time() - start) < timeout_sec:
            time.sleep(0.03)
            copied = self.get_clipboard_text()
            if copied and copied != CLIPBOARD_SENTINEL:
                selected = copied
                break

        # Always restore the original clipboard
        self.restore_clipboard(backup)

        # Fallback for Windows Terminal with "Copy on select":
        if not selected and is_terminal and backup.get("text"):
            prev = backup["text"]
            if prev and prev != CLIPBOARD_SENTINEL and self.has_speakable_content(prev):
                selected = prev

        cleaned = self.clean_text(selected)
        if not self.has_speakable_content(cleaned):
            return ""

        # Normalize terminal visual Hebrew order if copied from console/terminal
        normalized = self.normalize_terminal_text(cleaned, is_terminal=is_terminal)
        return normalized
