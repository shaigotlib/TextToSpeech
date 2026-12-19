import time
import re
import ctypes
import logging
import threading
from typing import Dict, Any, List, Optional, Tuple
import win32clipboard
import win32con
import win32gui

from src.clipboard_images import build_parts, parts_from_clipboard_formats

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
CF_DIB = 8
CF_DIBV5 = 17
FMT_HTML = "HTML Format"
FMT_RTF = "Rich Text Format"
FMT_PNG = "PNG"
REGISTERED_FORMAT_FIRST = 0xC000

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

# Known console and terminal window class names (their copied text may need the Hebrew
# visual-order fix in normalize_terminal_text)
TERMINAL_WINDOW_CLASSES = {
    "cascadia_hosting_window_class",  # Windows Terminal
    "consolewindowclass",             # Legacy cmd / powershell console
    "pseudoconsolewindow",            # ConPTY pseudoconsole
}

# ---------------------------------------------------------------------- copy strategy per host
# In a terminal, Ctrl+C is NOT copy: it sends SIGINT / '\x03' to the running program, which makes
# terminal programs such as Claude Code interrupt the current turn or exit. So the app never
# sends a bare Ctrl+C to a terminal-like window. Ctrl+Insert copies the selection in Windows
# Terminal, the classic console, VS Code's editor and Chromium/Electron apps; with no selection a
# terminal passes it to the program as a harmless escape sequence (never an interrupt).
COPY_CTRL_C = "ctrl+c"
COPY_CTRL_INSERT = "ctrl+insert"
COPY_CTRL_SHIFT_C = "ctrl+shift+c"

HOST_GUI = "gui"
HOST_TERMINAL = "terminal"
HOST_VSCODE = "vscode"
HOST_IDE = "ide"
HOST_AGENT_APP = "agent-app"

# Extra terminal emulators recognized by window class (lower-case).
OTHER_TERMINAL_CLASSES = {
    "mintty",                         # Git Bash / Cygwin / MSYS2
    "virtualconsoleclass",            # ConEmu / Cmder
    "org.wezfurlong.wezterm",         # WezTerm
    "puttyconfigbox", "putty", "kitty",
}
# ...and by process name (lower-case, without .exe).
TERMINAL_PROCESSES = {
    "windowsterminal", "openconsole", "conhost", "mintty", "conemu", "conemu64", "wezterm-gui",
    "alacritty", "tabby", "hyper", "putty", "kitty", "rio", "warp",
}
VSCODE_PROCESSES = {"code", "code - insiders", "codium", "vscodium", "cursor", "windsurf", "positron"}
IDE_PROCESSES = {  # JetBrains IDEs: Ctrl+Shift+C is "Copy Path", so only Ctrl+Insert
    "idea64", "idea", "pycharm64", "pycharm", "webstorm64", "clion64", "goland64", "rider64",
    "phpstorm64", "rubymine64", "datagrip64", "studio64", "fleet",
}
AGENT_APP_PROCESSES = {"claude"}  # Claude desktop (Electron); Ctrl+Insert copies there too

COPY_STRATEGIES = {
    HOST_GUI: (COPY_CTRL_C,),
    HOST_TERMINAL: (COPY_CTRL_INSERT,),
    # One window, editor or integrated terminal: Ctrl+Insert copies in the editor; if nothing
    # was copied the focus is probably the terminal, whose copy key is Ctrl+Shift+C.
    HOST_VSCODE: (COPY_CTRL_INSERT, COPY_CTRL_SHIFT_C),
    HOST_IDE: (COPY_CTRL_INSERT,),
    HOST_AGENT_APP: (COPY_CTRL_INSERT,),
}

CAPTURE_ISSUE_NOTHING_COPIED = "nothing-copied-in-terminal"


def classify_host(class_name: str, process_name: str) -> str:
    cls = (class_name or "").lower().strip()
    proc = (process_name or "").lower().strip()
    if proc.endswith(".exe"):
        proc = proc[:-4]
    if cls in TERMINAL_WINDOW_CLASSES or cls in OTHER_TERMINAL_CLASSES or proc in TERMINAL_PROCESSES:
        return HOST_TERMINAL
    if proc in VSCODE_PROCESSES:
        return HOST_VSCODE
    if proc in IDE_PROCESSES:
        return HOST_IDE
    if proc in AGENT_APP_PROCESSES:
        return HOST_AGENT_APP
    return HOST_GUI


def windows_terminal_copy_on_select(settings_paths: Optional[List[str]] = None) -> bool:
    """True if Windows Terminal is configured with "copyOnSelect": true (then a selection is
    already on the clipboard and the previous clipboard text IS the selection)."""
    import json as _json
    import os as _os

    local = _os.environ.get("LOCALAPPDATA", "")
    paths = settings_paths or [
        _os.path.join(local, "Packages", "Microsoft.WindowsTerminal_8wekyb3d8bbwe", "LocalState", "settings.json"),
        _os.path.join(local, "Packages", "Microsoft.WindowsTerminalPreview_8wekyb3d8bbwe", "LocalState", "settings.json"),
        _os.path.join(local, "Microsoft", "Windows Terminal", "settings.json"),
    ]
    for path in paths:
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        text = re.sub(r"(?m)^\s*//.*$", "", text)  # settings.json allows comments
        try:
            return bool(_json.loads(text).get("copyOnSelect", False))
        except ValueError:
            return bool(re.search(r'"copyOnSelect"\s*:\s*true', text))
    return False


class TextCapturer:
    """Safely captures highlighted text across standard GUI apps and terminal windows
    while preserving and restoring the user's prior clipboard content.
    """

    def __init__(self, clipboard_api: Any = None, capture_images: bool = True):
        self._user32 = ctypes.windll.user32
        self._clipboard = clipboard_api if clipboard_api is not None else Win32ClipboardAPI()
        self.last_capture_issue: Optional[str] = None
        self.last_host: str = HOST_GUI
        # Images of the most recent get_selected_text() copy (src.clipboard_images parts), or
        # None when that selection contained no image. Kept in memory only.
        self.capture_images = capture_images
        self.last_image_parts: Optional[list] = None
        # Window and process of the most recent capture (used to find images on screen).
        self.last_hwnd: int = 0
        self.last_process: str = ""
        # Optional src.clipboard_watch.ClipboardImageWatcher: told to ignore our own round-trip.
        self.clipboard_watcher = None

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

    def get_foreground_process_name(self, hwnd: int) -> str:
        """Executable name (e.g. 'WindowsTerminal.exe') of the process owning hwnd, or ''."""
        try:
            pid = ctypes.c_ulong()
            self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = ctypes.c_ulong(1024)
                if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    return buf.value.replace("/", "\\").rsplit("\\", 1)[-1]
            finally:
                k32.CloseHandle(h)
        except Exception:
            pass
        return ""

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

    def _registered_formats(self, fmts: List[int]) -> Dict[str, int]:
        cb = self._clipboard
        names = {}
        for fmt in fmts:
            if fmt >= REGISTERED_FORMAT_FIRST:
                try:
                    names[cb.format_name(fmt)] = fmt
                except Exception:
                    pass
        return names

    def _read_optional(self, fmt: Optional[int]) -> Optional[bytes]:
        if fmt is None:
            return None
        try:
            return self._clipboard.get_bytes(fmt)
        except Exception as e:
            logging.debug(f"Clipboard format {fmt} could not be read: {e!r}")
            return None

    def _snapshot_copy(self) -> Optional[Dict[str, Any]]:
        """What the application's copy put on the clipboard, or None while the sentinel is still
        there (or the clipboard is busy/empty). Reads text, and the HTML/RTF/image formats that can
        hold images, in one clipboard session."""
        cb = self._clipboard
        try:
            cb.open()
        except Exception:
            return None
        try:
            fmts = cb.formats()
            if not fmts:
                return None
            text = None
            if win32con.CF_UNICODETEXT in fmts:
                data = cb.get_bytes(win32con.CF_UNICODETEXT)
                text = self._text_from_items([(win32con.CF_UNICODETEXT, data)]) if data is not None else None
                if text == CLIPBOARD_SENTINEL:
                    return None
            snap: Dict[str, Any] = {"text": text, "html": None, "rtf": None, "png": None, "dib": None}
            if self.capture_images:
                names = self._registered_formats(fmts)
                snap["html"] = self._read_optional(names.get(FMT_HTML))
                snap["rtf"] = self._read_optional(names.get(FMT_RTF))
                snap["png"] = self._read_optional(names.get(FMT_PNG))
                dib_fmt = CF_DIBV5 if CF_DIBV5 in fmts else CF_DIB if CF_DIB in fmts else None
                snap["dib"] = self._read_optional(dib_fmt)
            if not text and not any(snap[k] for k in ("html", "rtf", "png", "dib")):
                return None
            return snap
        except Exception as e:
            logging.debug(f"Clipboard snapshot failed: {e!r}")
            return None
        finally:
            try:
                cb.close()
            except Exception:
                pass

    def _image_parts_from_snapshot(self, snap: Dict[str, Any], text: str) -> Optional[list]:
        try:
            parts = build_parts(text or "", snap.get("html"), snap.get("rtf"))
            if parts is None and not (text or "").strip():
                # An image copied on its own (no text, no HTML image): the bitmap itself.
                from src.clipboard_images import ImagePart, apply_caps

                img = parts_from_clipboard_formats(snap.get("png"), snap.get("dib"), None)
                parts = apply_caps([ImagePart(img)]) if img is not None else None
            return parts
        except Exception as e:
            logging.warning(f"Images in the selection could not be extracted: {e!r}")
            return None

    def get_clipboard_image(self, retries: int = 5, delay: float = 0.02):
        """The image currently on the clipboard (Ctrl+Alt+R/T with nothing selected, after Win+Shift+S), as
        src.image_utils.ImageData, or None. Read-only: never writes to the clipboard."""
        cb = self._clipboard
        for _ in range(retries):
            try:
                cb.open()
            except Exception:
                time.sleep(delay)
                continue
            try:
                fmts = cb.formats()
                names = self._registered_formats(fmts)
                png = self._read_optional(names.get(FMT_PNG))
                dib_fmt = CF_DIBV5 if CF_DIBV5 in fmts else CF_DIB if CF_DIB in fmts else None
                dib = self._read_optional(dib_fmt)
                html = self._read_optional(names.get(FMT_HTML))
            finally:
                try:
                    cb.close()
                except Exception:
                    pass
            try:
                return parts_from_clipboard_formats(png, dib, html)
            except Exception as e:
                logging.warning(f"Clipboard image could not be read: {e!r}")
                return None
        return None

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

    def release_hotkey_keys(self) -> None:
        """Release the physically held hotkey keys (Ctrl, Alt, Shift, R, T) before sending our
        own keys, so the target app sees a clean copy shortcut."""
        KEYEVENTF_KEYUP = 0x0002
        for vk in (0x52, 0x54, 0x12, 0x10, 0x11):  # R, T, Alt, Shift, Ctrl
            self._user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.02)

    def send_copy_keys(self, combo: str) -> None:
        """Send one copy shortcut. Never called with Ctrl+C for terminal-like hosts."""
        KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP = 0x0001, 0x0002
        VK_CONTROL, VK_SHIFT, VK_C, VK_INSERT = 0x11, 0x10, 0x43, 0x2D
        keys = {
            COPY_CTRL_C: [(VK_CONTROL, 0), (VK_C, 0)],
            COPY_CTRL_INSERT: [(VK_CONTROL, 0), (VK_INSERT, KEYEVENTF_EXTENDEDKEY)],
            COPY_CTRL_SHIFT_C: [(VK_CONTROL, 0), (VK_SHIFT, 0), (VK_C, 0)],
        }[combo]
        try:
            for vk, flags in keys:
                self._user32.keybd_event(vk, 0, flags, 0)
            time.sleep(0.02)
            for vk, flags in reversed(keys):
                self._user32.keybd_event(vk, 0, flags | KEYEVENTF_KEYUP, 0)
        except Exception:
            pass

    def simulate_copy(self, is_terminal: bool = False, combo: Optional[str] = None) -> None:
        """Release the hotkey keys and send a copy shortcut (Ctrl+Insert for terminals)."""
        self.release_hotkey_keys()
        self.send_copy_keys(combo or (COPY_CTRL_INSERT if is_terminal else COPY_CTRL_C))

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
            watcher = self.clipboard_watcher
            if watcher is not None:
                watcher.pause()
            try:
                return self._capture_selected_text(timeout_ms)
            finally:
                if watcher is not None:
                    watcher.resume()

    def _capture_selected_text(self, timeout_ms: int) -> str:
        self.last_capture_issue = None
        self.last_image_parts = None
        backup = self.backup_clipboard()
        hwnd, class_name, _ = self.get_foreground_window_info()
        process_name = self.get_foreground_process_name(hwnd) if hwnd else ""
        host = classify_host(class_name, process_name)
        self.last_host = host
        self.last_hwnd = hwnd or 0
        self.last_process = process_name or ""
        self.last_class = class_name or ""  # for diagnostics only (never the title)
        is_terminal = self.is_terminal_class(class_name)  # Hebrew visual-order fix applies
        combos = COPY_STRATEGIES[host]
        logging.debug(f"Capture: window class={class_name!r} process={process_name!r} host={host} keys={combos}")

        # Set sentinel marker so we can distinguish freshly copied text from pre-existing
        self.set_clipboard_text(CLIPBOARD_SENTINEL)
        time.sleep(0.02)

        selected = ""
        snap: Optional[Dict[str, Any]] = None
        self.release_hotkey_keys()
        per_try = (timeout_ms / 1000.0) / max(1, len(combos))
        for combo in combos:
            self.send_copy_keys(combo)
            start = time.time()
            while (time.time() - start) < per_try:
                time.sleep(0.03)
                snap = self._snapshot_copy()  # text, plus HTML/RTF/bitmap formats that hold images
                if snap is not None:
                    selected = snap.get("text") or ""
                    break
            if snap is not None:
                break

        # Always restore the original clipboard
        self.restore_clipboard(backup)

        # Windows Terminal with "copyOnSelect": the selection is already the clipboard text.
        if (not selected and host == HOST_TERMINAL and class_name.lower() == "cascadia_hosting_window_class"
                and windows_terminal_copy_on_select()):
            prev = backup.get("text")
            if prev and prev != CLIPBOARD_SENTINEL and self.has_speakable_content(prev):
                selected = prev

        cleaned = self.clean_text(selected)
        if snap is not None and self.capture_images and host == HOST_GUI:
            self.last_image_parts = self._image_parts_from_snapshot(snap, cleaned)
        if not self.has_speakable_content(cleaned):
            if host != HOST_GUI:
                self.last_capture_issue = CAPTURE_ISSUE_NOTHING_COPIED
                logging.info(f"Nothing could be copied from this {host} window ({process_name or class_name}).")
            return ""

        # Normalize terminal visual Hebrew order if copied from console/terminal
        normalized = self.normalize_terminal_text(cleaned, is_terminal=is_terminal)
        return normalized
