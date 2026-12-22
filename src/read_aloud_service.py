import concurrent.futures
import inspect
import logging
import re
import threading
import time
import winsound
from typing import Callable, List, Optional
from src.clipboard_images import ImagePart, TextPart
from src.image_language import LANG_EN, LANG_HE, image_languages, norm_lang, words
from src.speech_engine import SpeechEngine
from src.translation import (
    TranslationCancelled,
    TranslationNotInstalled,
    TranslationService,
    keyboard_language,
    plan_translation,
)
from src.text_capturer import CAPTURE_ISSUE_NOTHING_COPIED, TextCapturer
from src.text_model import TextDocument
from src.navigation_debouncer import NavigationDebouncer
from src.hotkey_manager import (
    HotkeyManager,
    MOD_CONTROL,
    MOD_ALT,
    MOD_SHIFT,
    VK_SPACE,
    VK_UP,
    VK_DOWN,
    VK_LEFT,
    VK_RIGHT,
    VK_OEM_5,
    VK_OEM_102,
)

HOTKEY_ID_READ = 1001
HOTKEY_ID_PAUSE = 1002
HOTKEY_ID_SPEED_UP = 1003
HOTKEY_ID_SPEED_DOWN = 1004
HOTKEY_ID_SKIP_FORWARD = 1005
HOTKEY_ID_SKIP_BACKWARD = 1006
HOTKEY_ID_TOGGLE_PASSTHROUGH_1 = 1007
HOTKEY_ID_TOGGLE_PASSTHROUGH_2 = 1008
HOTKEY_ID_TOGGLE_PASSTHROUGH = 1007  # Backward compatibility alias
HOTKEY_ID_TRANSLATE = 1009
HOTKEY_ID_DESCRIBE_WINDOW = 1011
HOTKEY_ID_VOICE_LISTEN = 1012
HOTKEY_ID_NAVIGATE_LINKS = 1013
HOTKEY_ID_LINK_YES_LOWER = 1014
HOTKEY_ID_LINK_YES_UPPER = 1015
HOTKEY_ID_LINK_YES_HE = 1016

# Waiting at an image whose description is not ready yet (describing takes ~8-20 s on a CPU):
# - while earlier text is still being read, wait silently (descriptions start at capture time);
# - when reading reaches the image, say NOTICE_DESCRIBING and play the distinct "waiting" cue;
# - every STILL_WORKING_EVERY_SECONDS say NOTICE_STILL_WORKING;
# - after IMAGE_WAIT_SECONDS at the image, say NOTICE_IMAGE_SKIPPED and continue.
IMAGE_WAIT_SECONDS = 45.0
# Text images (flyers, screenshots) are transcribed in a second, longer pass (CPU: 24-39 s
# measured for the whole description): once the engine reports that stage, allow this long.
TEXT_IMAGE_WAIT_SECONDS = 75.0
# ... or longer when the engine's own estimate (from its measured first pass) says so, up to this.
TEXT_IMAGE_MAX_WAIT_SECONDS = 150.0
STILL_WORKING_EVERY_SECONDS = 10.0
# A description finishing within this time after reading reaches the image is read without the
# "Describing image..." announcement (cached results and OCR labels take milliseconds).
ANNOUNCE_GRACE_SECONDS = 0.4

NOTICE_TRANSLATION_NOT_INSTALLED = "Translation is not installed."
NOTICE_TRANSLATION_FAILED = "Translation failed."
NOTICE_NO_HEBREW_VOICE = "No Hebrew voice is installed."
NOTICE_CANT_READ_SELECTION = "Couldn't read the selection in this window."
# Said while the image's type is not known yet, so they are neutral; the description itself then
# starts with the type ("Diagram." / "Image with text." / "Image.").
NOTICE_DESCRIBING = "Describing image..."
NOTICE_STILL_WORKING = "Still working on the image."
NOTICE_IMAGE_SKIPPED = "Image skipped."
NOTICE_IMAGE_UNAVAILABLE = "Image description failed."
NOTICE_IMAGES_OFF = "Diagram reading is off. Reading labels only."
NOTICE_IMAGE_LABELS_NOT_INSTALLED = "Image label reading is not installed."
NOTICE_OFFSCREEN = "Image off screen, skipped."
NOTICE_SEVERAL_OFFSCREEN = "Some images are off screen and are skipped."
# A Chrome/Edge page builds its accessibility tree on the first request: wait this long for it.
SCREEN_LOOKUP_RETRY_SECONDS = 1.5
LINK_CONFIRM_LISTEN_SECONDS = 1.0

PROMPT_CLICK_LINK = {
    LANG_EN: "Do you want me to click it?",
    LANG_HE: "אתה רוצה שאקליק על הקישור?",
}
NOTICE_NOT_A_BROWSER = {
    LANG_EN: "The focused window is not a browser.",
    LANG_HE: "החלון הפעיל אינו דפדפן.",
}
NOTICE_NO_BROWSER_LINKS = {
    LANG_EN: "There are no clickable links in this browser window.",
    LANG_HE: "אין קישורים לחיצים בחלון הדפדפן הזה.",
}
NOTICE_NO_SELECTION_LINKS = {
    LANG_EN: "There are no clickable links in the selected text.",
    LANG_HE: "אין קישורים לחיצים בטקסט המסומן.",
}
NOTICE_NO_MORE_LINKS = {
    LANG_EN: "No more clickable links.",
    LANG_HE: "אין עוד קישורים לחיצים.",
}
NOTICE_BROWSER_BACK = {
    LANG_EN: "Going back.",
    LANG_HE: "חוזר אחורה.",
}
NOTICE_BROWSER_FORWARD = {
    LANG_EN: "Going forward.",
    LANG_HE: "מתקדם קדימה.",
}

_SPOKEN_BROWSER_BACK_RE = re.compile(
    r"^(?:please\s+)?(?:(?:click|go(?:\s+to)?)\s+)?(?:back(?:\s+page)?|previous\s+page|go\s+back|achora|akhora|ahora)(?:\s+please)?$|"
    r"^(?:בבקשה\s+)?(?:(?:לחץ|תלחץ)\s+)?(?:(?:חזור|תחזור|לחזור)(?:\s+אחורה)?|(?:לך|תלך|עבור|תעבור)\s+אחורה|ל?אחורה|אחורנית|ל?ה?(?:עמוד|דף)\s+ה?קודם)(?:\s+בבקשה)?$",
    re.I,
)
_SPOKEN_BROWSER_FORWARD_RE = re.compile(
    r"^(?:please\s+)?(?:(?:click|go(?:\s+to)?)\s+)?(?:forward(?:\s+page)?|next\s+page|go\s+forward|kadima|qadima)(?:\s+please)?$|"
    r"^(?:בבקשה\s+)?(?:(?:לחץ|תלחץ)\s+)?(?:(?:המשך|תמשיך|להמשיך|התקדם|תתקדם|להתקדם|לך|תלך|עבור|תעבור)\s+קדימה|התקדם|תתקדם|ל?קדימה|ל?ה?(?:עמוד|דף)\s+ה?בא)(?:\s+בבקשה)?$",
    re.I,
)


def match_spoken_browser_nav(text: str) -> Optional[str]:
    """Return ``'back'`` or ``'forward'`` if ``text`` is a spoken browser navigation command
    in English or Hebrew (e.g. 'back', 'forward', 'אחורה', 'קדימה'), else ``None``."""
    if not text:
        return None
    # Strip Hebrew nikkud, directional marks, and punctuation before matching.
    cleaned = re.sub(r"[\u0591-\u05c7\u200e\u200f\u202a-\u202e\ufeff]", "", text)
    cleaned = re.sub(r"[.,!?;:\"'״׳…\-]+", " ", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return None
    if _SPOKEN_BROWSER_BACK_RE.match(cleaned):
        return "back"
    if _SPOKEN_BROWSER_FORWARD_RE.match(cleaned):
        return "forward"
    return None


def _default_browser_navigate(hwnd: int, direction: str) -> bool:
    """Trigger Go Back / Go Forward in browser window ``hwnd`` using Win32 WM_APPCOMMAND
    (works across Chrome, Edge, Firefox, Brave, Opera, Vivaldi regardless of UI language or held
    Ctrl/Alt modifiers), with VK_BROWSER_BACK / VK_BROWSER_FORWARD fallback."""
    import ctypes
    import ctypes.wintypes as wt

    WM_APPCOMMAND = 0x0319
    APPCOMMAND_BROWSER_BACKWARD = 1
    APPCOMMAND_BROWSER_FORWARD = 2
    SMTO_ABORTIFHUNG = 0x0002
    VK_BROWSER_BACK = 0xA6
    VK_BROWSER_FORWARD = 0xA7
    KEYEVENTF_KEYUP = 0x0002

    is_back = direction == "back"
    cmd = APPCOMMAND_BROWSER_BACKWARD if is_back else APPCOMMAND_BROWSER_FORWARD
    vk = VK_BROWSER_BACK if is_back else VK_BROWSER_FORWARD
    try:
        user32 = ctypes.windll.user32
        if hwnd:
            result = ctypes.c_size_t(0)
            ok = user32.SendMessageTimeoutW(
                wt.HWND(hwnd),
                wt.UINT(WM_APPCOMMAND),
                wt.WPARAM(hwnd),
                wt.LPARAM(cmd << 16),
                wt.UINT(SMTO_ABORTIFHUNG),
                wt.UINT(300),
                ctypes.byref(result),
            )
            if ok and result.value:
                logging.info(f"Browser navigation ({direction}) executed via WM_APPCOMMAND on hwnd={hwnd}.")
                return True
        # Fallback: hardware browser Back / Forward virtual key (does not depend on Ctrl/Alt state)
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.02)
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        logging.info(f"Browser navigation ({direction}) executed via VK_BROWSER_{'BACK' if is_back else 'FORWARD'}.")
        return True
    except Exception as e:
        logging.error(f"Browser navigation ({direction}) failed: {e!r}")
        return False

_YES_WORDS_EN = frozenset({"yes", "yeah", "yep", "yup", "ya", "yah", "sure", "click"})
_YES_WORDS_HE = frozenset({"כן", "בטח", "קליק", "לחץ", "תלחץ"})
_NO_WORDS_ALL = frozenset({"no", "not", "dont", "skip", "next", "cancel", "stop", "לא", "הבא", "דלג", "בטל", "עצור"})


def is_click_yes(text: str, language: str) -> bool:
    """True when ``text`` is an affirmative 'yes' (English) or 'כן' (Hebrew) for ``language``
    — including repeated confirmations like 'Yes, yes.' or 'כן, כן.'."""
    cleaned = re.sub(r"[^\w\s\u0590-\u05ff]", " ", (text or "").strip().lower())
    tokens = [t for t in cleaned.split() if t]
    if not tokens:
        return False
    if any(t in _NO_WORDS_ALL for t in tokens):
        return False
    if norm_lang(language) == LANG_HE:
        return any(t in _YES_WORDS_HE for t in tokens)
    return any(t in _YES_WORDS_EN for t in tokens)


def _default_click_window_control(hwnd: int, ctrl) -> bool:
    """Left-click the center of ``ctrl.rect`` inside browser window ``hwnd`` using per-monitor-v2
    DPI-aware physical coordinates (matching UIA ``CurrentBoundingRectangle`` on scaled displays)."""
    import ctypes
    from src.screen_images import per_monitor_dpi

    rect = getattr(ctrl, "rect", None)
    if not rect or len(rect) != 4:
        return False
    left, top, right, bottom = rect
    if right <= left or bottom <= top:
        return False
    cx = (left + right) // 2
    cy = (top + bottom) // 2
    try:
        with per_monitor_dpi():
            user32 = ctypes.windll.user32
            if hwnd:
                try:
                    if user32.GetForegroundWindow() != hwnd:
                        user32.SetForegroundWindow(hwnd)
                        time.sleep(0.05)
                except Exception:
                    pass
            user32.SetCursorPos(int(cx), int(cy))
            time.sleep(0.03)
            user32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
            time.sleep(0.03)
            user32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP
            logging.info(f"Ctrl+Alt+N: physical mouse click sent at ({cx}, {cy}).")
        return True
    except Exception as e:
        logging.error(f"Ctrl+Alt+N: failed to click link at ({cx}, {cy}): {e!r}")
        return False

_SPOKEN_STOP_LISTENING_RE = re.compile(
    r"^(?:please\s+)?(?:stop|quit|exit|end)\s+listening[\s.!?]*$|"
    r"^(?:בבקשה\s+)?(?:תפסיק|הפסק|עצור|מפסיק)\s+להקשיב[\s.!?]*$",
    re.I,
)
_SPOKEN_STOP_SPEECH_RE = re.compile(
    r"^(?:please\s+)?(?:stop(?:\s+(?:reading|talking|speaking))?|be\s+quiet|quiet|silence|shut\s+up)[\s.!?]*$|"
    r"^(?:בבקשה\s+)?(?:עצור|תעצור|תפסיק(?:\s+להקריא)?|הפסק(?:\s+להקריא)?|שקט)[\s.!?]*$",
    re.I,
)



class ReadAloudService:
    r"""Coordinates hotkey triggering, text capture, and speech synthesis.
    Shortcuts:
    - Ctrl + Alt + R     : Read highlighted text aloud / Stop speech
    - Ctrl + Alt + T     : Translate highlighted text into the keyboard language and read it
                           (text already in the keyboard language is read as-is)
    - Ctrl + Alt + Space : Pause / Resume ongoing speech
    - Ctrl + Alt + Up    : Increase speech speed (+1, max 10)
    - Ctrl + Alt + Down  : Decrease speech speed (-1, min -10)
    - Ctrl + Alt + Right : Skip one word forward (accumulates on sequence of clicks)
    - Ctrl + Alt + Left  : Move back one word and re-read it (accumulates on sequence of clicks)
    - Ctrl + Alt + D     : Describe the currently focused window at a high level (keyboard language)
    - Ctrl + Alt + L     : Toggle listening for verbal requests about the focused window (30 s silence timeout)
    - Ctrl + Alt + \     : Toggle shortcut passthrough mode (release all hotkeys to focused app)

    Images inside a selection are described in place, on this computer (src/image_language.py
    has the language rule). With nothing selected, Ctrl+Alt+R / Ctrl+Alt+T describe the image
    under the mouse pointer, read an unselectable UI element under the pointer (buttons, dropdowns,
    tabs, labels, user-select:none areas) as if it were selected text, or describe a picture
    copied to the clipboard in the last minute.
    """

    def __init__(
        self,
        engine: Optional[SpeechEngine] = None,
        capturer: Optional[TextCapturer] = None,
        hotkey_mgr: Optional[HotkeyManager] = None,
        feedback_beeps: bool = True,
        debounce_delay: float = 0.22,
        translator: Optional[TranslationService] = None,
        keyboard_language_fn: Callable[[], str] = keyboard_language,
        image_describer=None,
        screen_finder=None,
        clipboard_watcher=None,
        window_inspector=None,
        window_assistant=None,
        voice_listener=None,
        silence_timeout_s: Optional[float] = None,
        click_link_fn: Optional[Callable[[int, object], bool]] = None,
        link_confirm_timeout_s: float = LINK_CONFIRM_LISTEN_SECONDS,
        doc_clear_delay: float = 1.0,
        browser_nav_fn: Optional[Callable[[int, str], bool]] = None,
    ):
        self.engine = engine or SpeechEngine()
        self.capturer = capturer or TextCapturer()
        self.hotkey_mgr = hotkey_mgr or HotkeyManager()
        self._translator = translator
        self._image_describer = image_describer
        # On-screen images (UI Automation) and clipboard freshness: only real by default with the
        # real TextCapturer (unit tests with mocked capturers never touch the real screen).
        self._screen_finder = screen_finder
        self._clipboard_watcher = clipboard_watcher
        self._window_inspector = window_inspector
        self._window_assistant = window_assistant
        self._voice_listener = voice_listener
        self._silence_timeout_s = silence_timeout_s
        self._last_window_snapshot = None
        self._listening = False
        self._listen_lock = threading.Lock()
        self._listen_stop: Optional[threading.Event] = None
        self._listen_thread: Optional[threading.Thread] = None
        self._voice_answer_cancel: Optional[threading.Event] = None
        self._click_link_fn = click_link_fn or _default_click_window_control
        self._browser_nav_fn = browser_nav_fn or _default_browser_navigate
        self._link_confirm_timeout_s = link_confirm_timeout_s
        self._doc_clear_delay = doc_clear_delay
        self._doc_lock = threading.Lock()
        self._doc_gen = 0
        self._browser_nav_hooked = False
        self._focus_watcher_stop: Optional[threading.Event] = None
        self._focus_watcher_thread: Optional[threading.Thread] = None
        self._navigating_links = False
        self._link_nav_lock = threading.Lock()
        self._link_nav_stop: Optional[threading.Event] = None
        self._link_step_stop: Optional[threading.Event] = None
        self._link_pending_cmd: Optional[str] = None
        self._link_yes_hooked = False
        self._link_yes_he_hooked = False
        self._link_nav_thread: Optional[threading.Thread] = None
        if self._clipboard_watcher is None and isinstance(self.capturer, TextCapturer):
            from src.clipboard_watch import ClipboardImageWatcher

            self._clipboard_watcher = ClipboardImageWatcher()
        if self._clipboard_watcher is not None and hasattr(self.capturer, "clipboard_watcher"):
            self.capturer.clipboard_watcher = self._clipboard_watcher
        self._keyboard_language = keyboard_language_fn
        self.feedback_beeps = feedback_beeps
        self._active = False
        self._passthrough_active = False
        self._current_doc: Optional[TextDocument] = None
        self._nav_hooked: bool = False
        self._debouncer = NavigationDebouncer(
            on_flush=self._apply_word_navigation,
            debounce_delay=debounce_delay,
        )

    def is_navigation_hooked(self) -> bool:
        """Return True if word navigation arrow hotkeys are currently hooked."""
        return self._nav_hooked

    def is_passthrough_active(self) -> bool:
        """Return True if shortcuts are currently passed through to the focused application."""
        return self._passthrough_active

    def on_toggle_passthrough_pressed(self) -> None:
        """Toggle passthrough mode: releases or restores all tool hotkeys beside Ctrl+Alt+\\."""
        logging.info("Hotkey Ctrl+Alt+\\ triggered (Toggle Passthrough).")
        if not self._passthrough_active:
            # Activate passthrough: release all shortcuts to the focused application
            self._passthrough_active = True
            self._browser_nav_hooked = False
            self._stop_listening()
            self._stop_link_navigation()
            self.stop_speech()
            self._disable_navigation_hotkeys()
            self._unregister_functional_hotkeys()
            logging.info(
                "Passthrough mode ACTIVATED (Ctrl+Alt+\\): All tool shortcuts released to focused application."
            )
            if self.feedback_beeps:
                try:
                    winsound.Beep(500, 100)
                    time.sleep(0.04)
                    winsound.Beep(400, 100)
                except Exception:
                    try:
                        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
                    except Exception:
                        pass
        else:
            # Deactivate passthrough: restore all tool hotkeys
            self._passthrough_active = False
            self._register_base_hotkeys()
            logging.info(
                "Passthrough mode DEACTIVATED (Ctrl+Alt+\\): Tool shortcuts restored and active."
            )
            if self.feedback_beeps:
                try:
                    winsound.Beep(600, 100)
                    time.sleep(0.04)
                    winsound.Beep(900, 100)
                except Exception:
                    try:
                        winsound.MessageBeep(winsound.MB_OK)
                    except Exception:
                        pass

    def _register_base_hotkeys(self) -> None:
        """Register the functional read aloud shortcuts."""
        # 1. Ctrl + Alt + R : Read / Stop
        self.hotkey_mgr.add_hotkey(
            hotkey_id=HOTKEY_ID_READ,
            modifiers=MOD_CONTROL | MOD_ALT,
            vk_code=ord("R"),
            callback=self.on_hotkey_pressed,
        )

        # 2. Ctrl + Alt + Space : Pause / Resume
        self.hotkey_mgr.add_hotkey(
            hotkey_id=HOTKEY_ID_PAUSE,
            modifiers=MOD_CONTROL | MOD_ALT,
            vk_code=VK_SPACE,
            callback=self.on_pause_pressed,
        )

        # 3. Ctrl + Alt + Up : Speed Up
        self.hotkey_mgr.add_hotkey(
            hotkey_id=HOTKEY_ID_SPEED_UP,
            modifiers=MOD_CONTROL | MOD_ALT,
            vk_code=VK_UP,
            callback=self.on_speed_up_pressed,
        )

        # 4. Ctrl + Alt + Down : Speed Down
        self.hotkey_mgr.add_hotkey(
            hotkey_id=HOTKEY_ID_SPEED_DOWN,
            modifiers=MOD_CONTROL | MOD_ALT,
            vk_code=VK_DOWN,
            callback=self.on_speed_down_pressed,
        )

        # 5. Ctrl + Alt + T : Translate and read (conflicts with Word's TM symbol and JetBrains
        #    "Surround with", so it is released by passthrough mode like the others)
        self.hotkey_mgr.add_hotkey(
            hotkey_id=HOTKEY_ID_TRANSLATE,
            modifiers=MOD_CONTROL | MOD_ALT,
            vk_code=ord("T"),
            callback=self.on_translate_pressed,
        )

        # 6. Ctrl + Alt + D : High-level description of the focused window
        self.hotkey_mgr.add_hotkey(
            hotkey_id=HOTKEY_ID_DESCRIBE_WINDOW,
            modifiers=MOD_CONTROL | MOD_ALT,
            vk_code=ord("D"),
            callback=self.on_describe_window_pressed,
        )

        # 7. Ctrl + Alt + L : Listen for verbal requests about the focused window
        self.hotkey_mgr.add_hotkey(
            hotkey_id=HOTKEY_ID_VOICE_LISTEN,
            modifiers=MOD_CONTROL | MOD_ALT,
            vk_code=ord("L"),
            callback=self.on_voice_listen_pressed,
        )

        # 8. Ctrl + Alt + N : Walk clickable links in focused browser window & click on yes/כן
        self.hotkey_mgr.add_hotkey(
            hotkey_id=HOTKEY_ID_NAVIGATE_LINKS,
            modifiers=MOD_CONTROL | MOD_ALT,
            vk_code=ord("N"),
            callback=self.on_navigate_links_pressed,
        )

    def _unregister_functional_hotkeys(self) -> None:
        """Unregister functional shortcuts so the active app receives them."""
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_READ)
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_PAUSE)
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_SPEED_UP)
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_SPEED_DOWN)
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_TRANSLATE)
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_DESCRIBE_WINDOW)
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_VOICE_LISTEN)
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_NAVIGATE_LINKS)

    def _enable_navigation_hotkeys(self) -> None:
        """Dynamically register Ctrl+Alt+Left and Ctrl+Alt+Right arrow hotkeys while reading."""
        if self._nav_hooked:
            return
        self.hotkey_mgr.add_hotkey(
            hotkey_id=HOTKEY_ID_SKIP_FORWARD,
            modifiers=MOD_CONTROL | MOD_ALT,
            vk_code=VK_RIGHT,
            callback=self.on_skip_forward_pressed,
        )
        self.hotkey_mgr.add_hotkey(
            hotkey_id=HOTKEY_ID_SKIP_BACKWARD,
            modifiers=MOD_CONTROL | MOD_ALT,
            vk_code=VK_LEFT,
            callback=self.on_skip_backward_pressed,
        )
        self._nav_hooked = True
        logging.info("Word navigation hotkeys (Ctrl+Alt+Left/Right) activated.")

    def _disable_navigation_hotkeys(self) -> None:
        """Release Ctrl+Alt+Left and Ctrl+Alt+Right arrow hotkeys back to VS Code and other apps."""
        if not self._nav_hooked:
            return
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_SKIP_FORWARD)
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_SKIP_BACKWARD)
        self._nav_hooked = False
        logging.info("Word navigation hotkeys (Ctrl+Alt+Left/Right) released to applications.")

    def release_navigation(self) -> None:
        """Explicitly release navigation arrow shortcuts and clear active document."""
        self._debouncer.cancel()
        self._disable_navigation_hotkeys()
        with self._doc_lock:
            self._doc_gen += 1
            self._current_doc = None
        logging.info("Navigation released and document cleared by user.")

    def _set_current_doc(self, doc: Optional[TextDocument], arm_cleanup: bool = True) -> None:
        """Store the active read document and schedule automatic cache cleanup 1 second after
        speech completes so the utility is cleanly ready for new instructions."""
        with self._doc_lock:
            self._doc_gen += 1
            gen = self._doc_gen
            self._current_doc = doc
        if doc is not None and arm_cleanup and self._doc_clear_delay > 0:
            threading.Thread(
                target=self._watch_doc_cleanup,
                args=(gen, doc),
                daemon=True,
                name="DocCacheCleanup",
            ).start()

    def _watch_doc_cleanup(self, gen: int, doc: TextDocument) -> None:
        # Give async SAPI5 / ClipPlayer a brief beat to flip is_speaking() to True on real engine
        if isinstance(self.engine, SpeechEngine):
            deadline = time.monotonic() + 0.25
            while time.monotonic() < deadline:
                with self._doc_lock:
                    if self._doc_gen != gen:
                        return
                if self.engine.is_speaking():
                    break
                time.sleep(0.02)

        idle_since: Optional[float] = None
        while True:
            with self._doc_lock:
                if self._doc_gen != gen or self._current_doc is not doc:
                    return
            try:
                busy = bool(self.engine.is_speaking() or self.engine.is_paused() or self._navigating_links)
            except Exception:
                busy = False
            if busy:
                idle_since = None
            else:
                now = time.monotonic()
                if idle_since is None:
                    idle_since = now
                elif now - idle_since >= self._doc_clear_delay:
                    with self._doc_lock:
                        if self._doc_gen != gen or self._current_doc is not doc:
                            return
                        self._current_doc = None
                    if not self._navigating_links and not self._browser_nav_hooked:
                        self._disable_navigation_hotkeys()
                    logging.info(f"Read finished; cleared cached document after {self._doc_clear_delay:.1f}s idle.")
                    return
            time.sleep(0.05)

    def get_current_doc(self) -> Optional[TextDocument]:
        """Return the currently captured TextDocument if any."""
        return self._current_doc

    def on_hotkey_pressed(self) -> None:
        """Triggered whenever the user presses Ctrl+Alt+R globally."""
        logging.info("Hotkey Ctrl+Alt+R triggered.")
        self._cancel_pending_voice_answer()
        self._stop_link_navigation()

        # 1. If actively speaking, pressing hotkey toggles and cancels speech immediately
        if self.engine.is_speaking():
            logging.info("Currently speaking - stopping speech.")
            self.engine.stop()
            return

        # 2. Capture highlighted text (and any images in it) across active window
        text = self.capturer.get_selected_text()
        image_parts = self._add_screen_images(text, self._captured_image_parts())
        if image_parts:
            # Each image in the language of the text around it (src/image_language.py).
            self._read_with_images(image_parts, languages=image_languages(image_parts))
        elif text and self.capturer.has_speakable_content(text):
            self._read_text(text)
        else:
            logging.info(f"No valid speakable text captured (raw: {text!r}).")
            kb_lang = self._keyboard_language()
            if self._describe_image_under_cursor(language=kb_lang):
                return
            pointer_text = self._unselectable_text_under_cursor()
            if pointer_text:
                logging.info(f"Ctrl+Alt+R without a selection: reading unselectable element under the pointer ({len(pointer_text)} chars).")
                self._read_text(pointer_text)
                return
            if self._announce_capture_failure():
                return
            if self._describe_clipboard_image(language=kb_lang):
                return
            if self._current_doc and self._current_doc.total_words > 0:
                logging.info("Re-reading existing captured document from current position.")
                self._enable_navigation_hotkeys()
                current_idx = self.engine.get_current_word_index(self._current_doc)
                self.engine.seek_and_play(self._current_doc, current_idx)
                self._set_current_doc(self._current_doc)
            elif self.feedback_beeps:
                try:
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
                except Exception:
                    pass

    def _announce_capture_failure(self) -> bool:
        """In terminals / IDEs the copy may fail (e.g. a terminal program that handles the mouse
        itself, so nothing is selected): say so instead of failing silently."""
        if getattr(self.capturer, "last_capture_issue", None) == CAPTURE_ISSUE_NOTHING_COPIED:
            self.engine.say_notice(NOTICE_CANT_READ_SELECTION)
            return True
        return False

    def _read_text(self, text: str, play_cue: bool = True, cache_doc: bool = True) -> None:
        if self.engine.is_hebrew(text) and not self.engine.has_hebrew_voice():
            logging.warning("Hebrew text selected but no Hebrew voice is available.")
            self.engine.say_notice(NOTICE_NO_HEBREW_VOICE)
            return
        logging.info(f"Speaking captured text ({len(text)} chars): {text[:60]!r}")
        if cache_doc:
            self._set_current_doc(TextDocument(text))
            self._enable_navigation_hotkeys()
        if not play_cue and isinstance(self.engine, SpeechEngine):
            self.engine.speak(text, async_mode=True, play_cue=False)
        else:
            self.engine.speak(text, async_mode=True)

    # ------------------------------------------------------------------ images
    @property
    def image_describer(self):
        if self._image_describer is None:
            from src.image_description import ImageDescriber

            self._image_describer = ImageDescriber()
        if getattr(self._image_describer, "translate", False) is None:
            self._image_describer.translate = self._translate_for_images
        return self._image_describer

    def _translate_for_images(self, text: str, source: str, target: str) -> Optional[str]:
        """Translator for image descriptions (Hebrew wording, Ctrl+Alt+T text images); None when
        the optional translation component is not installed."""
        try:
            if not self.translator.is_installed():
                return None
            return " ".join(piece.strip() for piece in self.translator.translate_stream(text, source, target))
        except Exception as e:
            logging.warning(f"Translating an image description failed: {e!r}")
            return None

    def _image_language(self, language: Optional[str]) -> str:
        """Hebrew descriptions need a Hebrew voice; without one they are spoken in English."""
        language = norm_lang(language)
        if language == LANG_HE and not self.engine.has_hebrew_voice():
            return LANG_EN
        return language

    def _captured_image_parts(self) -> Optional[List]:
        """Image parts of the copy just made by get_selected_text(), if the capturer provides them."""
        parts = getattr(self.capturer, "last_image_parts", None)
        if isinstance(parts, list) and any(isinstance(p, ImagePart) for p in parts):
            return parts
        return None

    @staticmethod
    def _stream_drained(stream) -> bool:
        """True when everything appended to the stream so far has been spoken."""
        return bool(getattr(stream, "is_drained", True))

    def _cue_style(self, style: str) -> None:
        set_style = getattr(getattr(self.engine, "cue", None), "set_style", None)
        if callable(set_style):
            try:
                set_style(style)
            except Exception as e:
                logging.debug(f"Cue style could not be changed: {e!r}")

    def _wait_for_description(self, future: concurrent.futures.Future, stream,
                              language: str = LANG_EN) -> Optional[object]:
        """Wait for an image description at the point where it is read.

        1. While earlier text is still being spoken, wait silently.
        2. When reading reaches the image and the description isn't ready (after a short grace),
           say "Describing image..." and switch to the distinct waiting sound; say "Still
           working on the image." every STILL_WORKING_EVERY_SECONDS.
        3. Give up after IMAGE_WAIT_SECONDS at the image (TEXT_IMAGE_WAIT_SECONDS once the engine
           reports it is transcribing a text image); the running description is cancelled.
        Returns the result, or None when skipped or when the read was cancelled."""

        def poll(timeout: float):
            try:
                return True, future.result(timeout=timeout)
            except concurrent.futures.TimeoutError:
                return False, None
            except concurrent.futures.CancelledError:
                return True, None

        while not stream.cancelled:
            done, res = poll(0.05)
            if done:
                return res
            if self._stream_drained(stream):
                break
        if stream.cancelled:
            return None
        done, res = poll(ANNOUNCE_GRACE_SECONDS)
        if done:
            return res
        from src.processing_cue import STYLE_SOFT, STYLE_WAITING

        w = words(language)
        stream.append(w["describing"])
        self._cue_style(STYLE_WAITING)
        reached = time.monotonic()
        next_note = reached + STILL_WORKING_EVERY_SECONDS
        try:
            while not stream.cancelled:
                done, res = poll(0.05)
                if done:
                    return res
                now = time.monotonic()
                cap = IMAGE_WAIT_SECONDS
                if getattr(future, "stage", "") == "text":
                    expected = float(getattr(future, "stage_expected_until", 0.0) or 0.0) - reached
                    cap = min(max(TEXT_IMAGE_WAIT_SECONDS, expected), TEXT_IMAGE_MAX_WAIT_SECONDS)
                if now - reached >= cap:
                    logging.warning(f"Image description not ready after {cap:.0f} s at the image; skipped.")
                    from src.image_diagnostics import REASON_TIMEOUT, log_unreadable

                    log_unreadable(*self._diagnostics_context(), "describe", REASON_TIMEOUT)
                    future.cancel()
                    return None
                if now >= next_note:
                    stream.append(w["still_working"])
                    next_note += STILL_WORKING_EVERY_SECONDS
            return None
        finally:
            self._cue_style(STYLE_SOFT)

    # ------------------------------------------------------------------ images on screen
    @property
    def screen_finder(self):
        if self._screen_finder is None:
            from src.screen_images import ScreenImageFinder

            if isinstance(self.capturer, TextCapturer):
                self._screen_finder = ScreenImageFinder()
            else:  # mocked capturer: never look at the real screen
                self._screen_finder = ScreenImageFinder(available=lambda: False)
        return self._screen_finder

    def _diagnostics_context(self):
        """(process, window class) of the last capture, for the no-content diagnostic log."""
        process = getattr(self.capturer, "last_process", "")
        window_class = getattr(self.capturer, "last_class", "")
        return (process if isinstance(process, str) else "", window_class if isinstance(window_class, str) else "")

    def _add_screen_images(self, text: str, parts: Optional[List]) -> Optional[List]:
        """Images of the selection, completed from the screen where needed; every image that
        still can't be read is logged (process, window class, path, reason - no content)."""
        from src import image_diagnostics

        self._capture_path = "clipboard"
        merged = self._merge_screen_images(text, parts)
        process, window_class = self._diagnostics_context()
        image_diagnostics.report(process, window_class, self._capture_path, merged or [])
        return merged

    def _merge_screen_images(self, text: str, parts: Optional[List]) -> Optional[List]:
        """Fill in images of the selection whose bytes the copy didn't carry (web pages, Teams,
        PDF viewers) by capturing them from the screen. Images are located with UI Automation and
        captured at once, before anything can scroll."""
        from src.screen_parts import has_unresolved, is_image_host, merge_screen_images

        hwnd = getattr(self.capturer, "last_hwnd", 0)
        process = getattr(self.capturer, "last_process", "")
        if not isinstance(hwnd, int) or not isinstance(process, str):
            return parts
        if getattr(self.capturer, "last_host", "gui") != "gui":
            return parts  # terminals / IDEs: no images to look for
        unresolved = has_unresolved(parts)
        if not unresolved and not (parts is None and text and is_image_host(process)):
            return parts
        finder = self.screen_finder
        if not finder.available():
            if unresolved:
                self._capture_path = "clipboard+screen_unavailable"
            return parts
        self._capture_path = "clipboard+screen"
        t0 = time.monotonic()
        found = finder.selection_images(hwnd)
        # The first request to a browser page builds its accessibility tree: give it a moment.
        while not found.images and not found.text and (unresolved or is_image_host(process)) \
                and time.monotonic() - t0 < SCREEN_LOOKUP_RETRY_SECONDS:
            time.sleep(0.25)
            found = finder.selection_images(hwnd)
        def between(before: str, after: str):
            return finder.image_between(hwnd, before, after)

        from src.screen_images import TINTING_WINDOW_CLASSES

        capturing = None
        if getattr(self.capturer, "last_class", "") in TINTING_WINDOW_CLASSES and hasattr(finder, "capturing"):
            def capturing():
                return finder.capturing(hwnd)

        if not found.images:
            if unresolved and found.text:
                logging.info("Images of the selection are not in the accessibility tree; looking between the text.")
                return merge_screen_images(text, parts, found, finder.capture, between, capturing)
            if unresolved and not (text or "").strip():
                # Image-only selection (e.g. Ctrl+A or dragging over a single image / standalone .png tab
                # in Chrome, where UIA exposes no TextPattern selection): fall back to the image under the
                # pointer, or the single prominent image in the window.
                target = finder.image_under_cursor()
                if target is None and sum(1 for p in (parts or []) if isinstance(p, ImagePart) and p.image is None) == 1:
                    single = getattr(finder, "single_window_image", None)
                    if callable(single):
                        target = single(hwnd)
                if target is not None:
                    from src.screen_images import SelectionImages

                    logging.info("Image-only selection had no UIA TextPattern; capturing the on-screen image directly.")
                    merged = merge_screen_images(text, parts, SelectionImages([target], ""), finder.capture, between, capturing)
                    return merged if merged is not None else parts
            return parts
        merged = merge_screen_images(text, parts, found, finder.capture, between, capturing)
        logging.info(f"Screen images: {len(found.images)} found in the selection, merged in {time.monotonic() - t0:.2f}s.")
        return merged if merged is not None else parts

    def _unselectable_text_under_cursor(self) -> str:
        """Text of an unselectable UI element under the mouse pointer (e.g. a dropdown button,
        tab, menu item, dialog label or user-select:none area), or '' when none is found."""
        finder = self.screen_finder
        lookup = getattr(finder, "unselectable_text_under_cursor", None)
        if not callable(lookup) or not finder.available():
            return ""
        text = lookup() or ""
        if text and self.capturer.has_speakable_content(text):
            return text
        return ""

    def _describe_image_under_cursor(self, language: str = LANG_EN, translate_text: bool = False) -> bool:
        """Describe the image directly under the mouse pointer, if any. True if one is being read."""
        hotkey = "Ctrl+Alt+T" if translate_text else "Ctrl+Alt+R"
        from src.image_utils import make_image

        finder = self.screen_finder
        if finder.available():
            target = finder.image_under_cursor()
            if target is not None:
                from src import image_diagnostics as diag

                data = finder.capture(target)
                img = make_image(data, "screen", target.name) if data else None
                if img is None or img.too_small:
                    reason = (diag.REASON_TOO_SMALL if img is not None else
                              diag.REASON_OFFSCREEN if target.offscreen else diag.REASON_CAPTURE_FAILED)
                    diag.log_unreadable(*self._diagnostics_context(), "under_pointer", reason)
                if img is not None:
                    if not img.too_small:
                        logging.info(f"{hotkey} without a selection: describing the image under the pointer "
                                     f"({img.width}x{img.height}, {language}; process={self._diagnostics_context()[0] or '-'} "
                                     f"class={self._diagnostics_context()[1] or '-'}).")
                        self._describe_single_image(img, language, translate_text)
                        return True
        return False

    def _describe_clipboard_image(self, language: str = LANG_EN, translate_text: bool = False) -> bool:
        """Describe an image that arrived on the clipboard in the last minute (Win+Shift+S)."""
        hotkey = "Ctrl+Alt+T" if translate_text else "Ctrl+Alt+R"
        watcher = self._clipboard_watcher
        if watcher is not None and watcher.has_fresh_image():
            img = self.capturer.get_clipboard_image()
            if img is not None and hasattr(img, "data"):
                logging.info(f"{hotkey} without a selection: describing the clipboard image from "
                             f"{watcher.fresh_image_age():.0f}s ago ({language}).")
                self._describe_single_image(img, language, translate_text)
                return True
        return False

    def _describe_without_selection(self, language: str = LANG_EN, translate_text: bool = False) -> bool:
        """Ctrl+Alt+R / Ctrl+Alt+T with nothing selected: the image under the mouse pointer, else an
        image that arrived on the clipboard in the last minute (Win+Shift+S), described in the
        keyboard language (``language``). True if one is being read."""
        if self._describe_image_under_cursor(language=language, translate_text=translate_text):
            return True
        return self._describe_clipboard_image(language=language, translate_text=translate_text)

    @staticmethod
    def _announce_without_bytes(part: ImagePart, language: str = LANG_EN) -> str:
        w = words(language)
        if part.reason == "offscreen":
            return w["offscreen"]
        return f"{w['image'].rstrip('.')}: {part.alt}." if part.alt else w["image"]

    @staticmethod
    def _result_piece(res, notices: dict, language: str = LANG_EN) -> str:
        """Spoken text for a description result, with the once-per-read notices in front."""
        w = words(language)
        if res is None or not res.text:
            return w["skipped"]
        piece = res.text
        if res.engine_failed and not notices.get("failed"):
            piece = f"{w['failed']} {piece}"
            notices["failed"] = True
        if getattr(res, "labels_unavailable", False) and not notices.get("labels"):
            piece = f"{w['labels_not_installed']} {piece}"
            notices["labels"] = True
        return piece

    def _setup_notice(self, describer, language: str) -> str:
        """'Diagram reading is not installed.' (or another reason) in ``language``."""
        reason = describer.unavailable_reason()
        if language != LANG_EN and reason == words(LANG_EN)["not_installed"]:
            return words(language)["not_installed"]
        return reason

    def _text_pieces(self, text: str, translate_to: Optional[str], stream):
        """The pieces of a text part as spoken: as-is, or translated into ``translate_to``
        (Ctrl+Alt+T) sentence by sentence; on a failure the original text is read."""
        if not translate_to:
            yield text
            return
        plan = plan_translation(text, translate_to)
        if not plan.translate:
            yield text
            return
        produced = False
        try:
            for piece in self.translator.translate_stream(text, plan.source, plan.target,
                                                          cancelled=lambda: stream.cancelled):
                produced = True
                yield piece
        except TranslationCancelled:
            return
        except Exception as e:
            logging.error(f"Ctrl+Alt+T: translating a text part failed: {e!r}")
            if not produced and not stream.cancelled:
                yield text

    def _read_with_images(self, parts: List, languages: Optional[List[str]] = None,
                          translate_to: Optional[str] = None) -> None:
        """Read text and images in document order. Descriptions start at once, in the background
        and in order; see _wait_for_description for what happens at an image that isn't ready.
        ``languages``: the description language of every part (default English);
        ``translate_to``: Ctrl+Alt+T - text parts are translated into this language and text
        images are translated too."""
        full_text = " ".join(p.text for p in parts if isinstance(p, TextPart))
        spoken_text = full_text if not translate_to else ""
        if (self.engine.is_hebrew(spoken_text) or translate_to == LANG_HE) and not self.engine.has_hebrew_voice():
            self.engine.say_notice(NOTICE_NO_HEBREW_VOICE)
            return
        langs = [self._image_language(l) for l in (languages or [LANG_EN] * len(parts))]
        describer = self.image_describer
        jobs = {}
        for i, p in enumerate(parts):
            if isinstance(p, ImagePart) and p.image is not None:
                jobs[i] = describer.submit(p.image, language=langs[i], translate_text=bool(translate_to))
        status = describer.status()
        logging.info(
            f"Reading a selection with {sum(isinstance(p, ImagePart) for p in parts)} image(s) "
            f"({len(jobs)} to describe, diagram reading: {status}, languages: "
            f"{sorted({langs[i] for i in jobs}) or '-'}{', translating' if translate_to else ''})."
        )
        from src.image_description import STATUS_NOT_SET_UP

        # Diagram reading is selected but not installed: say so once, then read the labels.
        first_image = min(jobs) if jobs else 0
        setup_notice = self._setup_notice(describer, langs[first_image]) if (status == STATUS_NOT_SET_UP and jobs) else ""
        stream = self.engine.start_stream()
        self._current_doc = None
        self._enable_navigation_hotkeys()
        notices: dict = {}
        offscreen = sum(1 for p in parts if isinstance(p, ImagePart) and p.image is None and p.reason == "offscreen")
        try:
            for i, p in enumerate(parts):
                if stream.cancelled:
                    break
                if isinstance(p, ImagePart) and p.image is None and p.reason == "offscreen" and offscreen > 2:
                    if notices.get("offscreen"):
                        continue  # several: said once per read
                    notices["offscreen"] = True
                    piece = words(langs[i])["several_offscreen"]
                elif isinstance(p, TextPart):
                    piece = None
                    for text_piece in self._text_pieces(p.text, translate_to, stream):
                        if not stream.append(text_piece):
                            break
                    if stream.cancelled:
                        break
                elif i in jobs:
                    res = self._wait_for_description(jobs[i], stream, langs[i])
                    if stream.cancelled:
                        break
                    piece = self._result_piece(res, notices, langs[i])
                    if setup_notice:
                        piece = f"{setup_notice} {piece}"
                        setup_notice = ""
                else:
                    piece = self._announce_without_bytes(p, langs[i])
                if piece is not None and not stream.append(piece):
                    break
                if not stream.cancelled:
                    self._current_doc = TextDocument(stream.text)
        finally:
            stream.finish()
            if self._current_doc is not None and not stream.cancelled:
                self._set_current_doc(self._current_doc)
            for fut in jobs.values():
                fut.cancel()  # also stops a description that is still running

    def _describe_single_image(self, img, language: str = LANG_EN, translate_text: bool = False) -> None:
        """Read one image (Ctrl+Alt+R / Ctrl+Alt+T without a selection) with the same waiting
        experience, cache and fallbacks as images inside a selection."""
        from src.image_description import STATUS_OFF, STATUS_READY

        if self.engine.is_speaking():
            self.stop_speech()
        language = self._image_language(language)
        describer = self.image_describer
        status = describer.status()
        stream = self.engine.start_stream()
        self._current_doc = None
        self._enable_navigation_hotkeys()
        future = None
        try:
            if status != STATUS_READY:
                stream.append(words(language)["off"] if status == STATUS_OFF else self._setup_notice(describer, language))
            future = describer.submit(img, allow_engine=status == STATUS_READY, language=language,
                                      translate_text=translate_text)
            res = self._wait_for_description(future, stream, language)
            if stream.cancelled:
                return
            if stream.append(self._result_piece(res, {}, language)) and not stream.cancelled:
                self._current_doc = TextDocument(stream.text)
        finally:
            stream.finish()
            if self._current_doc is not None and not stream.cancelled:
                self._set_current_doc(self._current_doc)
            if future is not None:
                future.cancel()

    @property
    def translator(self) -> TranslationService:
        if self._translator is None:
            self._translator = TranslationService()
        return self._translator

    # ------------------------------------------------------------------ focused window (Ctrl+Alt+D / Ctrl+Alt+L)
    def is_listening(self) -> bool:
        return self._listening

    @property
    def window_inspector(self):
        if self._window_inspector is None:
            from src.window_inspector import WindowInspector

            if isinstance(self.capturer, TextCapturer):
                self._window_inspector = WindowInspector()
            else:
                self._window_inspector = WindowInspector(available=lambda: False)
        return self._window_inspector

    def _local_vision_model(self):
        """Return the loaded/ready local DiagramModel when diagram-reading is installed, else None."""
        try:
            describer = self.image_describer
            from src.description_engines import ENGINE_LOCAL

            eng = getattr(describer, "engines", {}).get(ENGINE_LOCAL)
            if eng is not None and eng.is_available() and hasattr(eng, "_get_model"):
                model = eng._get_model()
                ensure = getattr(model, "ensure_server", None)
                if callable(ensure):
                    ensure()
                return model
        except Exception as e:
            logging.debug(f"Local vision model not available for window assistant: {e!r}")
        return None

    @property
    def window_assistant(self):
        if self._window_assistant is None:
            from src.window_assistant import WindowAssistant

            self._window_assistant = WindowAssistant(
                local_model_getter=self._local_vision_model,
                translate=self._translate_for_images,
                image_describer=self.image_describer,
                screen_capture=self.screen_finder.capture,
            )
        return self._window_assistant

    @property
    def voice_listener(self):
        if self._voice_listener is None:
            from src.settings import load_settings
            from src.voice_listener import DEFAULT_SILENCE_TIMEOUT_S, VoiceListener, WhisperTranscriber

            s = load_settings()
            transcriber = WhisperTranscriber(
                device_pref=str(s.get("voice_device", "cpu")),
                idle_seconds=60.0 * float(s.get("voice_idle_unload_minutes", 5)),
            )
            timeout = self._silence_timeout_s
            if timeout is None:
                timeout = float(s.get("voice_silence_timeout_seconds", DEFAULT_SILENCE_TIMEOUT_S))
            self._voice_listener = VoiceListener(transcriber=transcriber, silence_timeout_s=timeout)
        return self._voice_listener

    def on_describe_window_pressed(self) -> None:
        """Triggered by Ctrl+Alt+D: describe the currently focused window at a high level in the
        keyboard language, providing spatial keywords usable in follow-up Ctrl+Alt+L requests."""
        kb_lang = norm_lang(self._keyboard_language())
        logging.info(f"Hotkey Ctrl+Alt+D triggered (keyboard language: {kb_lang}).")
        if self.engine.is_speaking():
            logging.info("Currently speaking - stopping speech.")
            self.engine.stop()
            return
        if self._listening:
            self._stop_listening()
        if self._navigating_links:
            self._stop_link_navigation()
        if kb_lang == LANG_HE and not self.engine.has_hebrew_voice():
            self.engine.say_notice(NOTICE_NO_HEBREW_VOICE)
            return

        from src.window_assistant import NOTICE_NO_FOCUSED_WINDOW

        snapshot = self.window_inspector.inspect_focused(include_screenshot=True)
        if snapshot is None or not snapshot.has_content():
            self.engine.say_notice(NOTICE_NO_FOCUSED_WINDOW[kb_lang])
            return
        self._last_window_snapshot = snapshot
        if self._window_assistant is not None and hasattr(self._window_assistant, "reset_session"):
            self._window_assistant.reset_session()
        stream = self.engine.start_stream()
        self._current_doc = None
        self._enable_navigation_hotkeys()
        try:
            description = self.window_assistant.describe_window(
                snapshot, language=kb_lang, cancelled=lambda: stream.cancelled
            )
            if description and not stream.cancelled and stream.append(description):
                self._current_doc = TextDocument(stream.text)
        except Exception as e:
            logging.error(f"Ctrl+Alt+D: window description failed: {e!r}")
        finally:
            stream.finish()
            if self._current_doc is not None and not stream.cancelled:
                self._set_current_doc(self._current_doc)

    def _notice_lang(self, lang: str) -> str:
        """Return 'he' only if Hebrew voice is available; otherwise 'en'."""
        lang = norm_lang(lang)
        if lang == LANG_HE and not self.engine.has_hebrew_voice():
            return LANG_EN
        return lang

    def _cancel_pending_voice_answer(self) -> None:
        """Cancel any in-flight Ctrl+Alt+L answer generation so it cannot overwrite a newer user command."""
        with self._listen_lock:
            ev = self._voice_answer_cancel
        if ev is not None:
            ev.set()

    def _stop_listening(self) -> None:
        with self._listen_lock:
            ev = self._listen_stop
            ans_ev = self._voice_answer_cancel
            was_listening = self._listening
            self._listening = False
            self._listen_stop = None
            self._voice_answer_cancel = None
        if ans_ev is not None:
            ans_ev.set()
        if ev is not None:
            ev.set()
        if was_listening:
            self.engine.stop()
            if self._window_assistant is not None and hasattr(self._window_assistant, "reset_session"):
                self._window_assistant.reset_session()
            logging.info("Ctrl+Alt+L: voice listening stopped.")

    def on_voice_listen_pressed(self) -> None:
        """Triggered by Ctrl+Alt+L: toggle continuous listening for spoken requests about the
        focused window (stops on second Ctrl+Alt+L press or after 30 s of silence)."""
        kb_lang = norm_lang(self._keyboard_language())
        notice_lang = self._notice_lang(kb_lang)
        logging.info(f"Hotkey Ctrl+Alt+L triggered (listening={self._listening}, keyboard={kb_lang}).")
        from src.window_assistant import (
            NOTICE_LISTENING,
            NOTICE_NO_FOCUSED_WINDOW,
            NOTICE_STOP_LISTENING,
            NOTICE_VOICE_NOT_INSTALLED,
        )

        if self._listening:
            self._stop_listening()
            self.engine.say_notice(NOTICE_STOP_LISTENING[notice_lang])
            return
        if self._navigating_links:
            self._stop_link_navigation()

        if not self.voice_listener.is_available():
            logging.warning("Ctrl+Alt+L: voice-commands component is not installed.")
            self.engine.say_notice(NOTICE_VOICE_NOT_INSTALLED[notice_lang])
            return

        if self.engine.is_speaking():
            self.engine.stop()

        snapshot = self.window_inspector.inspect_focused(include_screenshot=True)
        if snapshot is None or not snapshot.has_content():
            snapshot = self._last_window_snapshot
        if snapshot is None or not snapshot.has_content():
            self.engine.say_notice(NOTICE_NO_FOCUSED_WINDOW[notice_lang])
            return
        self._last_window_snapshot = snapshot
        if self._window_assistant is not None and hasattr(self._window_assistant, "reset_session"):
            self._window_assistant.reset_session()

        stop_event = threading.Event()
        with self._listen_lock:
            self._listening = True
            self._listen_stop = stop_event
        self.engine.say_notice(NOTICE_LISTENING[notice_lang])
        worker = threading.Thread(
            target=self._voice_listen_loop,
            args=(snapshot, kb_lang, stop_event),
            daemon=True,
            name="VoiceListenLoop",
        )
        self._listen_thread = worker
        worker.start()

    def _wait_speech_finish(self, stop_event: threading.Event, max_wait: float = 120.0, tail_s: float = 0.18) -> None:
        """Wait until ongoing speech finishes (or listening is stopped) before opening the mic."""
        saw_speaking = False
        # For the real SpeechEngine, SAPI5 async Speak() may take a few milliseconds to flip
        # RunningState to speaking; give it a brief window so we never open the mic over it.
        if isinstance(self.engine, SpeechEngine) and not self.engine.is_speaking():
            start_deadline = time.monotonic() + 0.2
            while not stop_event.is_set() and time.monotonic() < start_deadline:
                if self.engine.is_speaking():
                    saw_speaking = True
                    break
                time.sleep(0.02)

        deadline = time.monotonic() + max_wait
        while not stop_event.is_set() and time.monotonic() < deadline:
            if not self.engine.is_speaking():
                break
            saw_speaking = True
            time.sleep(0.05)

        if saw_speaking and tail_s > 0 and not stop_event.is_set():
            # Brief acoustic tail so speaker decay does not immediately trip the microphone VAD.
            stop_event.wait(tail_s)

    def _listen_once_with_hooks(self, stop_event: threading.Event, hint_language: str,
                                timeout_s: Optional[float], on_speech_end, on_transcribe_empty,
                                is_tts_speaking, on_barge_in):
        fn = self.voice_listener.listen_once
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        kwargs = {
            "hint_language": hint_language,
            "silence_timeout_s": timeout_s,
        }
        if "on_speech_end" in params:
            kwargs["on_speech_end"] = on_speech_end
        if "on_transcribe_empty" in params:
            kwargs["on_transcribe_empty"] = on_transcribe_empty
        if "is_tts_speaking" in params:
            kwargs["is_tts_speaking"] = is_tts_speaking
        if "on_barge_in" in params:
            kwargs["on_barge_in"] = on_barge_in
        supports_barge_in = "is_tts_speaking" in params
        return fn(stop_event, **kwargs), supports_barge_in

    def _voice_listen_loop(self, snapshot, initial_lang: str, stop_event: threading.Event) -> None:
        from src.window_assistant import NOTICE_STOP_LISTENING

        timeout_s = self._silence_timeout_s
        cue = getattr(self.engine, "cue", None)
        snapshot_box = [snapshot]
        refreshed_for_utterance = [False]

        def cue_start() -> None:
            fn = getattr(cue, "start", None)
            if callable(fn):
                try:
                    fn(stop_event)
                except Exception:
                    pass

        def cue_stop() -> None:
            fn = getattr(cue, "stop", None)
            if callable(fn):
                try:
                    fn(stop_event)
                except Exception:
                    pass

        def is_tts_speaking() -> bool:
            try:
                return bool(self.engine.is_speaking() and not self.engine.is_paused())
            except Exception:
                return False

        def on_barge_in() -> None:
            logging.info("Ctrl+Alt+L: voice barge-in detected; interrupting current speech.")
            self._cancel_pending_voice_answer()
            cue_stop()
            self.engine.stop()

        def on_speech_end() -> None:
            # Play the soft "thinking" beep only while transcribing and computing the answer.
            cue_start()
            try:
                # Capture the live focused window (including any currently open popup menu) at
                # the moment the user finishes speaking, before Whisper transcription takes ~5 s.
                fresh = self.window_inspector.inspect_focused(include_screenshot=True)
                if fresh is not None and fresh.has_content():
                    snapshot_box[0] = fresh
                    self._last_window_snapshot = fresh
                    refreshed_for_utterance[0] = True
            except Exception as e:
                logging.debug(f"Ctrl+Alt+L: snapshot refresh on speech end failed: {e!r}")

        def on_transcribe_empty() -> None:
            refreshed_for_utterance[0] = False
            cue_stop()

        try:
            # Wait for the initial "Listening." / "מקשיב." announcement before opening the mic.
            self._wait_speech_finish(stop_event)
            while not stop_event.is_set():
                lang = norm_lang(self._keyboard_language()) or initial_lang
                refreshed_for_utterance[0] = False
                res, supports_barge_in = self._listen_once_with_hooks(
                    stop_event, lang, timeout_s,
                    on_speech_end, on_transcribe_empty,
                    is_tts_speaking, on_barge_in,
                )
                if stop_event.is_set() or res.status == "stopped":
                    cue_stop()
                    break
                if res.status == "timeout":
                    cue_stop()
                    timeout_lang = self._notice_lang(norm_lang(self._keyboard_language()) or lang)
                    logging.info(f"Ctrl+Alt+L: silence timeout reached; saying '{NOTICE_STOP_LISTENING[timeout_lang]}'.")
                    self.engine.say_notice(NOTICE_STOP_LISTENING[timeout_lang])
                    break
                if res.status == "error":
                    cue_stop()
                    logging.error(f"Ctrl+Alt+L: listening error: {res.error}")
                    break
                if res.status == "speech" and res.text:
                    spoken_q = res.text.strip()
                    if _SPOKEN_STOP_LISTENING_RE.match(spoken_q):
                        cue_stop()
                        stop_lang = self._notice_lang(norm_lang(self._keyboard_language()) or res.language or lang)
                        logging.info(f"Ctrl+Alt+L: spoken stop-listening command ({spoken_q!r}).")
                        self.engine.stop()
                        self.engine.say_notice(NOTICE_STOP_LISTENING[stop_lang])
                        break
                    if _SPOKEN_STOP_SPEECH_RE.match(spoken_q):
                        cue_stop()
                        logging.info(f"Ctrl+Alt+L: spoken stop-speech interrupt ({spoken_q!r}).")
                        self.engine.stop()
                        continue

                    from src.window_inspector import is_browser_process

                    browser_dir = match_spoken_browser_nav(spoken_q)
                    if browser_dir is not None:
                        if not refreshed_for_utterance[0]:
                            try:
                                fresh = self.window_inspector.inspect_focused(include_screenshot=True)
                                if fresh is not None and fresh.has_content():
                                    snapshot_box[0] = fresh
                                    self._last_window_snapshot = fresh
                            except Exception:
                                pass
                        snap_now = snapshot_box[0]
                        if snap_now is not None and is_browser_process(getattr(snap_now, "process_name", "")):
                            cue_stop()
                            spoken_is_he = any("\u0590" <= ch <= "\u05ff" for ch in spoken_q)
                            kb_now = norm_lang(self._keyboard_language())
                            nav_lang = self._notice_lang(
                                LANG_HE if (kb_now == LANG_HE or spoken_is_he) else (res.language or lang)
                            )
                            logging.info(f"Ctrl+Alt+L: browser voice command ({spoken_q!r}) -> go {browser_dir}.")
                            self._browser_nav_fn(snap_now.hwnd, browser_dir)
                            if self._window_assistant is not None and hasattr(self._window_assistant, "reset_session"):
                                self._window_assistant.reset_session()
                            notice = NOTICE_BROWSER_BACK[nav_lang] if browser_dir == "back" else NOTICE_BROWSER_FORWARD[nav_lang]
                            self.engine.say_notice(notice)
                            if supports_barge_in:
                                if isinstance(self.engine, SpeechEngine):
                                    stop_event.wait(0.25)
                            else:
                                self._wait_speech_finish(stop_event)
                            continue

                    reply_lang = norm_lang(self._keyboard_language()) or res.language or lang
                    logging.info(f"Ctrl+Alt+L request ({res.language} -> {reply_lang}): {spoken_q[:80]!r}")
                    ans_cancel = threading.Event()
                    with self._listen_lock:
                        self._voice_answer_cancel = ans_cancel
                    cue_start()
                    try:
                        if not refreshed_for_utterance[0]:
                            fresh = self.window_inspector.inspect_focused(include_screenshot=True)
                            if fresh is not None and fresh.has_content():
                                snapshot_box[0] = fresh
                                self._last_window_snapshot = fresh
                        answer = self.window_assistant.answer_request(
                            snapshot_box[0],
                            spoken_q,
                            language=reply_lang,
                            cancelled=lambda: stop_event.is_set() or ans_cancel.is_set(),
                        )
                    finally:
                        cue_stop()
                        with self._listen_lock:
                            if self._voice_answer_cancel is ans_cancel:
                                self._voice_answer_cancel = None
                    if answer and not stop_event.is_set() and not ans_cancel.is_set():
                        # Keep the thinking cue during Hebrew audio prep if needed, stopping once
                        # speech begins; keep mic listening for voice barge-in and hotkeys active.
                        self._read_text(answer, play_cue=True)
                        if supports_barge_in:
                            if isinstance(self.engine, SpeechEngine):
                                stop_event.wait(0.25)
                        else:
                            self._wait_speech_finish(stop_event)
        except Exception as e:
            logging.error(f"Ctrl+Alt+L listen loop failed: {e!r}")
        finally:
            cue_stop()
            if self._window_assistant is not None and hasattr(self._window_assistant, "reset_session"):
                self._window_assistant.reset_session()
            with self._listen_lock:
                if self._listen_stop is stop_event:
                    self._listening = False
                    self._listen_stop = None
                    self._voice_answer_cancel = None

    # ------------------------------------------------------------------ browser link navigator (Ctrl+Alt+N)
    def is_navigating_links(self) -> bool:
        return self._navigating_links

    def _enable_link_confirm_hotkeys(self, include_hebrew_key: bool = False) -> None:
        """Temporarily bind 'y', 'Y' (Shift+Y), and Hebrew 'כ' (physical 'F' key) while Ctrl+Alt+N
        is walking browser links so pressing any of them immediately clicks the current link."""
        if not self._link_yes_hooked:
            self.hotkey_mgr.add_hotkey(
                hotkey_id=HOTKEY_ID_LINK_YES_LOWER,
                modifiers=0,
                vk_code=ord("Y"),
                callback=self.on_link_confirm_yes_pressed,
            )
            self.hotkey_mgr.add_hotkey(
                hotkey_id=HOTKEY_ID_LINK_YES_UPPER,
                modifiers=MOD_SHIFT,
                vk_code=ord("Y"),
                callback=self.on_link_confirm_yes_pressed,
            )
            self._link_yes_hooked = True
        if include_hebrew_key and not self._link_yes_he_hooked:
            # On the standard Israeli Hebrew keyboard layout, 'כ' is on physical key 'F' (0x46).
            self.hotkey_mgr.add_hotkey(
                hotkey_id=HOTKEY_ID_LINK_YES_HE,
                modifiers=0,
                vk_code=ord("F"),
                callback=self.on_link_confirm_he_key_pressed,
            )
            self._link_yes_he_hooked = True
        elif not include_hebrew_key and self._link_yes_he_hooked:
            self.hotkey_mgr.remove_hotkey(HOTKEY_ID_LINK_YES_HE)
            self._link_yes_he_hooked = False

    def _disable_link_confirm_hotkeys(self) -> None:
        if self._link_yes_hooked:
            self.hotkey_mgr.remove_hotkey(HOTKEY_ID_LINK_YES_LOWER)
            self.hotkey_mgr.remove_hotkey(HOTKEY_ID_LINK_YES_UPPER)
            self._link_yes_hooked = False
        if self._link_yes_he_hooked:
            self.hotkey_mgr.remove_hotkey(HOTKEY_ID_LINK_YES_HE)
            self._link_yes_he_hooked = False

    def _trigger_link_nav_cmd(self, cmd: str) -> bool:
        """Deliver 'confirm', 'prev', or 'next' immediately to an active Ctrl+Alt+N session."""
        with self._link_nav_lock:
            if not self._navigating_links:
                return False
            self._link_pending_cmd = cmd
            step_ev = self._link_step_stop
        if step_ev is not None:
            step_ev.set()
        self.engine.stop()
        return True

    def on_link_confirm_yes_pressed(self) -> None:
        """Pressed 'y' or 'Y' while walking browser links -> immediately click current link."""
        if self._trigger_link_nav_cmd("confirm"):
            logging.info("Ctrl+Alt+N: keyboard confirmation ('y'/'Y') pressed.")

    def on_link_confirm_he_key_pressed(self) -> None:
        """Pressed 'כ' (physical F on Hebrew layout) while walking browser links -> click link."""
        if norm_lang(self._keyboard_language()) == LANG_HE and self._trigger_link_nav_cmd("confirm"):
            logging.info("Ctrl+Alt+N: keyboard confirmation ('כ') pressed.")

    def _stop_link_navigation(self) -> None:
        with self._link_nav_lock:
            ev = self._link_nav_stop
            step_ev = self._link_step_stop
            was_active = self._navigating_links
            self._navigating_links = False
            self._link_nav_stop = None
            self._link_step_stop = None
            self._link_pending_cmd = None
        if step_ev is not None:
            step_ev.set()
        if ev is not None:
            ev.set()
        self._disable_link_confirm_hotkeys()
        if was_active:
            cue = getattr(self.engine, "cue", None)
            stop_cue = getattr(cue, "stop", None)
            if callable(stop_cue):
                try:
                    stop_cue(ev)
                except Exception:
                    pass
            self.engine.stop()
            if self._current_doc is None and not self._browser_nav_hooked:
                self._disable_navigation_hotkeys()
            logging.info("Ctrl+Alt+N: browser link navigation stopped.")

    def _listen_for_link_confirm(
        self,
        stop_event: threading.Event,
        language: str,
        on_speech_end: Callable[[], None],
        on_transcribe_empty: Callable[[], None],
        mic=None,
    ):
        fn = self.voice_listener.listen_once
        target = getattr(fn, "side_effect", None)
        inspect_fn = target if callable(target) else fn
        try:
            params = inspect.signature(inspect_fn).parameters
        except (TypeError, ValueError):
            params = {}
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs = {
            "hint_language": language,
            "silence_timeout_s": self._link_confirm_timeout_s,
        }
        if has_varkw or "on_speech_end" in params:
            kwargs["on_speech_end"] = on_speech_end
        if has_varkw or "on_transcribe_empty" in params:
            kwargs["on_transcribe_empty"] = on_transcribe_empty
        if has_varkw or "force_language" in params:
            kwargs["force_language"] = True
        if has_varkw or "min_speech_s" in params:
            kwargs["min_speech_s"] = 0.10
        if has_varkw or "end_silence_s" in params:
            kwargs["end_silence_s"] = 0.40
        if (has_varkw or "min_rms" in params) and mic is not None:
            kwargs["min_rms"] = 0.004
        if (has_varkw or "mic" in params) and mic is not None:
            kwargs["mic"] = mic
        return fn(stop_event, **kwargs)

    def _activate_browser_link(self, hwnd: int, link) -> None:
        """Emulate clicking ``link`` in browser ``hwnd`` (UIA InvokePattern first, DPI-aware mouse fallback)."""
        invoked = False
        if self._click_link_fn is _default_click_window_control:
            inv_fn = getattr(self.window_inspector, "invoke_browser_link", None)
            if callable(inv_fn):
                try:
                    invoked = bool(inv_fn(hwnd, link))
                except Exception as e:
                    logging.debug(f"Ctrl+Alt+N: UIA invoke raised {e!r}; falling back to mouse click.")
        if not invoked:
            self._click_link_fn(hwnd, link)

    def _drain_mic_while_speaking(self, mic, step_stop: threading.Event, tail_s: float = 0.04) -> None:
        """Keep draining frames from an already-open mic while TTS speaks so zero stale audio sits
        in the Win32 waveIn buffers and single-word 'yes'/'כן' is captured with zero open delay."""
        if mic is None:
            self._wait_speech_finish(step_stop, tail_s=tail_s)
            return
        saw_speaking = False
        if isinstance(self.engine, SpeechEngine) and not self.engine.is_speaking():
            start_deadline = time.monotonic() + 0.2
            while not step_stop.is_set() and time.monotonic() < start_deadline:
                if self.engine.is_speaking():
                    saw_speaking = True
                    break
                time.sleep(0.02)
        deadline = time.monotonic() + 120.0
        while not step_stop.is_set() and time.monotonic() < deadline:
            if not self.engine.is_speaking():
                break
            saw_speaking = True
            try:
                mic.read_chunk(step_stop)
            except Exception:
                time.sleep(0.05)
        if saw_speaking and tail_s > 0 and not step_stop.is_set():
            step_stop.wait(tail_s)

    def on_navigate_links_pressed(self) -> None:
        """Triggered by Ctrl+Alt+N: walk clickable URI links in the focused browser window one by one,
        supporting voice ('yes'/'כן'), keyboard ('y'/'Y'/'כ'), and Ctrl+Alt+Left/Right link navigation."""
        kb_lang = norm_lang(self._keyboard_language())
        notice_lang = self._notice_lang(kb_lang)
        logging.info(f"Hotkey Ctrl+Alt+N triggered (navigating={self._navigating_links}, keyboard={kb_lang}).")
        from src.window_assistant import NOTICE_VOICE_NOT_INSTALLED

        if self._navigating_links:
            self._stop_link_navigation()
            return

        if self._listening:
            self._stop_listening()

        if not self.voice_listener.is_available():
            logging.warning("Ctrl+Alt+N: voice-commands component is not installed.")
            self.engine.say_notice(NOTICE_VOICE_NOT_INSTALLED[notice_lang])
            return

        if self.engine.is_speaking():
            self.engine.stop()

        inspect_token = object()
        cue = getattr(self.engine, "cue", None)
        start_cue = getattr(cue, "start", None)
        stop_cue = getattr(cue, "stop", None)
        if callable(start_cue):
            try:
                start_cue(inspect_token)
            except Exception:
                pass
        try:
            res = self.window_inspector.inspect_browser_links()
        finally:
            if callable(stop_cue):
                try:
                    stop_cue(inspect_token)
                except Exception:
                    pass

        if res is None or not res.is_browser:
            logging.info("Ctrl+Alt+N: focused window is not a browser.")
            self.engine.say_notice(NOTICE_NOT_A_BROWSER[notice_lang])
            return

        if not res.links:
            if getattr(res, "from_selection", False):
                logging.info(f"Ctrl+Alt+N: no clickable links found in selected text ({res.app_name}).")
                self.engine.say_notice(NOTICE_NO_SELECTION_LINKS[notice_lang])
            else:
                logging.info(f"Ctrl+Alt+N: no clickable links found in {res.app_name}.")
                self.engine.say_notice(NOTICE_NO_BROWSER_LINKS[notice_lang])
            return

        if getattr(res, "from_selection", False):
            scope_note = "selected text"
        elif getattr(res, "from_pointer", False):
            scope_note = "pointer link"
        else:
            scope_note = res.app_name
        logging.info(f"Ctrl+Alt+N: found {len(res.links)} clickable link(s) in {scope_note}; starting link walk.")
        stop_event = threading.Event()
        with self._link_nav_lock:
            self._navigating_links = True
            self._link_nav_stop = stop_event
            self._link_step_stop = None
            self._link_pending_cmd = None
        self._enable_navigation_hotkeys()
        self._enable_link_confirm_hotkeys(include_hebrew_key=(kb_lang == LANG_HE))
        worker = threading.Thread(
            target=self._navigate_links_loop,
            args=(res.hwnd, list(res.links), kb_lang, stop_event),
            daemon=True,
            name="LinkNavigatorLoop",
        )
        self._link_nav_thread = worker
        worker.start()

    def _navigate_links_loop(self, hwnd: int, links: List, initial_lang: str, stop_event: threading.Event) -> None:
        cue = getattr(self.engine, "cue", None)

        def cue_start() -> None:
            fn = getattr(cue, "start", None)
            if callable(fn):
                try:
                    fn(stop_event)
                except Exception:
                    pass

        def cue_stop() -> None:
            fn = getattr(cue, "stop", None)
            if callable(fn):
                try:
                    fn(stop_event)
                except Exception:
                    pass

        def consume_cmd() -> Optional[str]:
            with self._link_nav_lock:
                cmd = self._link_pending_cmd
                self._link_pending_cmd = None
                return cmd

        # Keep one mic stream open across all links (when real VoiceListener) so there is zero
        # waveInOpen latency right after "Do you want me to click it?" finishes.
        mic_ctx = None
        mic = None
        open_mic_fn = getattr(self.voice_listener, "open_mic", None)
        if callable(open_mic_fn) and not getattr(self.voice_listener.listen_once, "side_effect", None):
            try:
                mic_ctx = open_mic_fn()
                mic = mic_ctx.__enter__()
            except Exception as e:
                logging.debug(f"Ctrl+Alt+N: persistent mic open failed; using per-link mic: {e!r}")
                mic_ctx = None
                mic = None

        clicked = False
        idx = 0
        try:
            while 0 <= idx < len(links) and not stop_event.is_set():
                link = links[idx]
                step_stop = threading.Event()
                with self._link_nav_lock:
                    if stop_event.is_set():
                        break
                    self._link_step_stop = step_stop
                    self._link_pending_cmd = None

                kb_lang = norm_lang(self._keyboard_language()) or initial_lang
                prompt_lang = self._notice_lang(kb_lang)
                self._enable_link_confirm_hotkeys(include_hebrew_key=(kb_lang == LANG_HE))
                prompt = PROMPT_CLICK_LINK[prompt_lang]
                utterance = f"{link.name}. {prompt}"
                logging.info(f"Ctrl+Alt+N: link {idx + 1}/{len(links)} ({prompt_lang}): {link.name!r}")
                self._read_text(utterance, play_cue=False, cache_doc=False)
                self._drain_mic_while_speaking(mic, step_stop, tail_s=0.04)

                cmd = consume_cmd()
                if stop_event.is_set():
                    break
                if cmd == "confirm":
                    logging.info(f"Ctrl+Alt+N: key confirmed -> clicking link {link.name!r} at {link.rect}.")
                    clicked = True
                    self._activate_browser_link(hwnd, link)
                    break
                if cmd == "prev":
                    idx = max(0, idx - 1)
                    continue
                if cmd == "next":
                    idx += 1
                    continue

                res = self._listen_for_link_confirm(
                    step_stop, prompt_lang, on_speech_end=cue_start, on_transcribe_empty=cue_stop, mic=mic
                )
                cue_stop()

                cmd = consume_cmd()
                if stop_event.is_set():
                    break
                if cmd == "confirm":
                    logging.info(f"Ctrl+Alt+N: key confirmed -> clicking link {link.name!r} at {link.rect}.")
                    clicked = True
                    self._activate_browser_link(hwnd, link)
                    break
                if cmd == "prev":
                    idx = max(0, idx - 1)
                    continue
                if cmd == "next":
                    idx += 1
                    continue
                if res.status == "stopped":
                    break
                if res.status == "error":
                    logging.error(f"Ctrl+Alt+N: listening error: {res.error}")
                    break
                if res.status == "speech" and is_click_yes(res.text, prompt_lang):
                    logging.info(f"Ctrl+Alt+N: voice confirmed ({res.text!r}) -> clicking link {link.name!r} at {link.rect}.")
                    clicked = True
                    self._activate_browser_link(hwnd, link)
                    break
                idx += 1

            if not clicked and not stop_event.is_set():
                end_lang = self._notice_lang(norm_lang(self._keyboard_language()) or initial_lang)
                self.engine.say_notice(NOTICE_NO_MORE_LINKS[end_lang])
        except Exception as e:
            logging.error(f"Ctrl+Alt+N link navigator loop failed: {e!r}")
        finally:
            cue_stop()
            if mic_ctx is not None:
                try:
                    mic_ctx.__exit__(None, None, None)
                except Exception:
                    pass
            self._disable_link_confirm_hotkeys()
            with self._link_nav_lock:
                if self._link_nav_stop is stop_event:
                    self._navigating_links = False
                    self._link_nav_stop = None
                    self._link_step_stop = None
                    self._link_pending_cmd = None
            if self._current_doc is None and not self._browser_nav_hooked:
                self._disable_navigation_hotkeys()

    def on_translate_pressed(self) -> None:
        """Triggered by Ctrl+Alt+T: translate the selection into the current keyboard language
        and read it. Text already in that language is read as-is. Like Ctrl+Alt+R it toggles:
        pressing it while anything is speaking or being prepared (a translation, a picture
        description or its waiting cue, a Ctrl+Alt+R read) only stops it."""
        # Read the layout at key-press time, before the copy changes focus/input state.
        kb_lang = self._keyboard_language()
        logging.info(f"Hotkey Ctrl+Alt+T triggered (keyboard language: {kb_lang}).")
        self._cancel_pending_voice_answer()
        self._stop_link_navigation()
        if self.engine.is_speaking():
            # Same as Ctrl+Alt+R: stopping cancels the stream, so a running translation or
            # description and the waiting cue end at once and nothing is spoken later.
            logging.info("Currently speaking - stopping speech.")
            self.engine.stop()
            return

        text = self.capturer.get_selected_text()
        image_parts = self._add_screen_images(text, self._captured_image_parts())
        if image_parts:
            self._translate_with_images(image_parts, kb_lang)
            return
        if not text or not self.capturer.has_speakable_content(text):
            logging.info(f"Ctrl+Alt+T: no valid text captured (raw: {text!r}).")
            if self._describe_image_under_cursor(language=kb_lang, translate_text=True):
                return
            pointer_text = self._unselectable_text_under_cursor()
            if pointer_text:
                logging.info(f"Ctrl+Alt+T without a selection: using unselectable element under the pointer ({len(pointer_text)} chars).")
                text = pointer_text
            else:
                if self._announce_capture_failure():
                    return
                if self._describe_clipboard_image(language=kb_lang, translate_text=True):
                    return
                if self.feedback_beeps:
                    try:
                        winsound.MessageBeep(winsound.MB_ICONASTERISK)
                    except Exception:
                        pass
                return

        plan = plan_translation(text, kb_lang)
        if not plan.translate:
            logging.info(f"Ctrl+Alt+T: text is already in the keyboard language ({kb_lang}); reading as-is.")
            self._read_text(text)
            return
        if plan.target == "he" and not self.engine.has_hebrew_voice():
            self.engine.say_notice(NOTICE_NO_HEBREW_VOICE)
            return
        if not self.translator.is_installed():
            logging.warning("Ctrl+Alt+T: the optional translation component is not installed.")
            self.engine.say_notice(NOTICE_TRANSLATION_NOT_INSTALLED)
            return
        self._translate_and_read(text, plan.source, plan.target)

    def _translate_with_images(self, parts: List, kb_lang: str) -> None:
        """Ctrl+Alt+T on a selection with images: the text is translated as usual and every image
        is described in the keyboard language (text images translated, numbers kept exact)."""
        target = norm_lang(kb_lang)
        full_text = " ".join(p.text for p in parts if isinstance(p, TextPart))
        needs_translation = any(plan_translation(p.text, target).translate
                                for p in parts if isinstance(p, TextPart) and p.text.strip())
        if needs_translation and not self.translator.is_installed():
            logging.warning("Ctrl+Alt+T: the optional translation component is not installed.")
            self.engine.say_notice(NOTICE_TRANSLATION_NOT_INSTALLED)
            return
        logging.info(f"Ctrl+Alt+T: selection with images ({len(full_text)} chars of text) -> {target}.")
        self._read_with_images(parts, languages=[target] * len(parts), translate_to=target)

    def _translate_and_read(self, text: str, source: str, target: str) -> None:
        """Translate sentence by sentence into an open-ended read. No lock is held: pressing
        Ctrl+Alt+T (or Ctrl+Alt+R) again cancels this stream, after which this loop stops at once
        (a running TranslateGemma request is aborted) and can no longer touch the new read."""
        logging.info(f"Ctrl+Alt+T: translating {len(text)} chars {source}->{target}.")
        stream = self.engine.start_stream()  # processing cue plays while we translate
        self._current_doc = None
        self._enable_navigation_hotkeys()
        t0 = time.perf_counter()
        appended = 0
        try:
            for piece in self.translator.translate_stream(text, source, target, cancelled=lambda: stream.cancelled):
                if appended == 0:
                    logging.info(f"Ctrl+Alt+T: first sentence translated in {time.perf_counter() - t0:.2f}s.")
                if not stream.append(piece):
                    break  # cancelled
                appended += 1
                doc = TextDocument(stream.text)
                if not stream.cancelled:
                    self._current_doc = doc
        except TranslationCancelled:
            logging.info("Ctrl+Alt+T: translation cancelled.")
            return
        except TranslationNotInstalled:
            if not stream.cancelled:
                self.engine.say_notice(NOTICE_TRANSLATION_NOT_INSTALLED)
            return
        except Exception as e:
            logging.error(f"Ctrl+Alt+T: translation failed: {e!r}")
            if appended == 0 and not stream.cancelled:
                self.engine.say_notice(NOTICE_TRANSLATION_FAILED)
            return
        finally:
            stream.finish()
            if self._current_doc is not None and not stream.cancelled:
                self._set_current_doc(self._current_doc)
        logging.info(
            f"Ctrl+Alt+T: translation complete in {time.perf_counter() - t0:.2f}s "
            f"({appended} piece(s), {len(stream.text)} chars)."
        )

    def on_pause_pressed(self) -> None:
        """Triggered whenever user presses Ctrl+Alt+Space (pause / resume)."""
        logging.info("Hotkey Ctrl+Alt+Space triggered (Pause/Resume).")
        if self.engine.is_paused():
            logging.info("Resuming paused speech.")
            self.engine.resume()
        elif self.engine.is_speaking():
            logging.info("Pausing ongoing speech.")
            self.engine.pause()
        else:
            logging.info("No active speech to pause or resume.")

    def on_speed_up_pressed(self) -> None:
        """Triggered whenever user presses Ctrl+Alt+Up (increase speech speed)."""
        current_rate = self.engine.get_rate()
        new_rate = min(10, current_rate + 1)
        self.engine.set_rate(new_rate)
        logging.info(f"Speech speed increased: {current_rate} -> {new_rate}")
        if self.feedback_beeps:
            try:
                winsound.Beep(1200, 70)
            except Exception:
                pass

    def on_speed_down_pressed(self) -> None:
        """Triggered whenever user presses Ctrl+Alt+Down (decrease speech speed)."""
        current_rate = self.engine.get_rate()
        new_rate = max(-10, current_rate - 1)
        self.engine.set_rate(new_rate)
        logging.info(f"Speech speed decreased: {current_rate} -> {new_rate}")
        if self.feedback_beeps:
            try:
                winsound.Beep(700, 70)
            except Exception:
                pass

    def _try_browser_history_nav(self, direction: str) -> bool:
        """When a browser window is focused and nothing is selected, navigate browser history
        (Go Back / Go Forward) via Ctrl+Alt+Left / Ctrl+Alt+Right."""
        inspector = self._window_inspector
        if inspector is None and isinstance(self.capturer, TextCapturer):
            inspector = self.window_inspector
        if inspector is None:
            return False
        ctx_fn = getattr(inspector, "browser_navigation_context", None)
        if not callable(ctx_fn):
            return False
        try:
            hwnd, is_browser, has_selection = ctx_fn()
        except Exception as e:
            logging.debug(f"Browser navigation context check failed: {e!r}")
            return False
        if not is_browser or has_selection:
            return False
        logging.info(f"Hotkey Ctrl+Alt+{'Left' if direction == 'back' else 'Right'} -> browser go {direction}.")
        return bool(self._browser_nav_fn(hwnd, direction))

    def on_skip_forward_pressed(self) -> None:
        """Triggered whenever user presses Ctrl+Alt+Right: next link in Ctrl+Alt+N, else skip
        forward 1 word while reading, else browser Go Forward when focused on a browser with
        nothing selected."""
        if self._trigger_link_nav_cmd("next"):
            logging.info("Hotkey Ctrl+Alt+Right triggered (Next Browser Link).")
            return
        if not self._current_doc or self._current_doc.total_words == 0:
            if self._try_browser_history_nav("forward"):
                return
            logging.info("Ctrl+Alt+Right pressed but no active document to navigate.")
            if self.feedback_beeps:
                try:
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
                except Exception:
                    pass
            return

        logging.info("Hotkey Ctrl+Alt+Right triggered (Skip Forward).")
        self._debouncer.add_step(1, on_first_click=self.engine.pause)

    def on_skip_backward_pressed(self) -> None:
        """Triggered whenever user presses Ctrl+Alt+Left: previous link in Ctrl+Alt+N, else move
        back 1 word while reading, else browser Go Back when focused on a browser with nothing
        selected."""
        if self._trigger_link_nav_cmd("prev"):
            logging.info("Hotkey Ctrl+Alt+Left triggered (Previous Browser Link).")
            return
        if not self._current_doc or self._current_doc.total_words == 0:
            if self._try_browser_history_nav("back"):
                return
            logging.info("Ctrl+Alt+Left pressed but no active document to navigate.")
            if self.feedback_beeps:
                try:
                    winsound.MessageBeep(winsound.MB_ICONASTERISK)
                except Exception:
                    pass
            return

        logging.info("Hotkey Ctrl+Alt+Left triggered (Skip Backward).")
        self._debouncer.add_step(-1, on_first_click=self.engine.pause)

    def _apply_word_navigation(self, delta: int) -> None:
        """Callback invoked after a sequence of navigation clicks settles."""
        if not self._current_doc or self._current_doc.total_words == 0:
            return

        current_idx = self.engine.get_current_word_index(self._current_doc)
        target_idx = self._current_doc.clamp_word_index(current_idx + delta)
        logging.info(
            f"Word navigation applied: delta={delta:+d}, from word {current_idx} -> {target_idx} ('{self._current_doc.spans[target_idx].text}')"
        )

        if self.feedback_beeps:
            try:
                freq = 1100 if delta > 0 else 850
                winsound.Beep(freq, 60)
            except Exception:
                pass

        self.engine.seek_and_play(self._current_doc, target_idx)
        self._set_current_doc(self._current_doc)

    def stop_speech(self) -> None:
        """Immediately stop ongoing speech."""
        self._debouncer.cancel()
        self.engine.stop()

    def start(self) -> None:
        """Register all Ctrl+Alt global hotkeys and start listening."""
        if self._active:
            return

        # Register functional shortcuts (Read, Translate, Pause, SpeedUp, SpeedDown)
        self._register_base_hotkeys()

        # 5. Ctrl + Alt + \ : Toggle Passthrough (Register both US ANSI VK_OEM_5 and ISO VK_OEM_102)
        self.hotkey_mgr.add_hotkey(
            hotkey_id=HOTKEY_ID_TOGGLE_PASSTHROUGH_1,
            modifiers=MOD_CONTROL | MOD_ALT,
            vk_code=VK_OEM_5,
            callback=self.on_toggle_passthrough_pressed,
        )
        self.hotkey_mgr.add_hotkey(
            hotkey_id=HOTKEY_ID_TOGGLE_PASSTHROUGH_2,
            modifiers=MOD_CONTROL | MOD_ALT,
            vk_code=VK_OEM_102,
            callback=self.on_toggle_passthrough_pressed,
        )

        self.hotkey_mgr.start()
        if self._clipboard_watcher is not None:
            try:
                self._clipboard_watcher.start()
            except Exception as e:
                logging.error(f"Clipboard watcher could not start: {e!r}")
        # Load the local Hebrew voice in the background so the first read starts quickly.
        warm_up = getattr(self.engine, "warm_up_async", None)
        if callable(warm_up):
            try:
                warm_up()
            except Exception as e:
                logging.error(f"Voice warm-up could not be started: {e!r}")
        self._active = True
        self._passthrough_active = False
        if isinstance(self.capturer, TextCapturer):
            self._focus_watcher_stop = threading.Event()
            self._focus_watcher_thread = threading.Thread(
                target=self._browser_focus_watcher_loop,
                args=(self._focus_watcher_stop,),
                daemon=True,
                name="BrowserFocusWatcher",
            )
            self._focus_watcher_thread.start()
        logging.info(
            "ReadAloudService started with hotkeys: Ctrl+Alt+R, Ctrl+Alt+T, Ctrl+Alt+D, Ctrl+Alt+L, Ctrl+Alt+N, "
            "Ctrl+Alt+Space, Ctrl+Alt+Up, Ctrl+Alt+Down, and Ctrl+Alt+\\ (Passthrough Toggle)."
        )

    def _browser_focus_watcher_loop(self, stop_event: threading.Event) -> None:
        """Dynamically hook Ctrl+Alt+Left/Right while a web browser window is focused (for browser
        Go Back / Go Forward when nothing is selected) and release them when focus moves to IDEs or
        other apps while not reading."""
        from src.window_inspector import is_browser_process

        while not stop_event.is_set() and self._active:
            try:
                if self._passthrough_active:
                    self._browser_nav_hooked = False
                else:
                    hwnd, _, _ = self.capturer.get_foreground_window_info()
                    proc = self.capturer.get_foreground_process_name(hwnd) if hwnd else ""
                    if is_browser_process(proc):
                        if not self._browser_nav_hooked:
                            self._browser_nav_hooked = True
                            self._enable_navigation_hotkeys()
                    else:
                        if self._browser_nav_hooked:
                            self._browser_nav_hooked = False
                            if self._current_doc is None and not self._navigating_links:
                                self._disable_navigation_hotkeys()
            except Exception:
                pass
            stop_event.wait(0.25)

    def stop(self) -> None:
        """Stop listening and cleanly shutdown."""
        if not self._active:
            return
        self._active = False
        self._passthrough_active = False
        self._browser_nav_hooked = False
        if self._focus_watcher_stop is not None:
            self._focus_watcher_stop.set()
            self._focus_watcher_stop = None
        self._stop_listening()
        self._stop_link_navigation()
        self._debouncer.cancel()
        self._disable_navigation_hotkeys()
        self.hotkey_mgr.stop()
        self.engine.stop()
        if self._voice_listener is not None:
            try:
                self._voice_listener.transcriber.unload()
            except Exception as e:
                logging.error(f"Voice transcriber unload failed: {e!r}")
        if self._translator is not None:
            # Release translation models and stop the optional TranslateGemma helper process.
            try:
                self._translator.unload()
            except Exception as e:
                logging.error(f"Translator unload failed: {e!r}")
        if self._image_describer is not None:
            try:
                self._image_describer.close()
            except Exception as e:
                logging.error(f"Image describer shutdown failed: {e!r}")
        if self._clipboard_watcher is not None:
            self._clipboard_watcher.stop()
        logging.info("ReadAloudService stopped.")

    def is_active(self) -> bool:
        return self._active
