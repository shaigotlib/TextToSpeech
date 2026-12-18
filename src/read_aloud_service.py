import concurrent.futures
import logging
import time
import winsound
from typing import Callable, List, Optional
from src.clipboard_images import ImagePart, TextPart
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
HOTKEY_ID_DESCRIBE_IMAGE = 1010

# Waiting at an image whose description is not ready yet (describing takes ~8-20 s on a CPU):
# - while earlier text is still being read, wait silently (descriptions start at capture time);
# - when reading reaches the image, say NOTICE_DESCRIBING and play the distinct "waiting" cue;
# - every STILL_WORKING_EVERY_SECONDS say NOTICE_STILL_WORKING;
# - after IMAGE_WAIT_SECONDS at the image, say NOTICE_IMAGE_SKIPPED and continue.
IMAGE_WAIT_SECONDS = 45.0
STILL_WORKING_EVERY_SECONDS = 10.0
# A description finishing within this time after reading reaches the image is read without the
# "Describing diagram..." announcement (cached results and OCR labels take milliseconds).
ANNOUNCE_GRACE_SECONDS = 0.4

NOTICE_TRANSLATION_NOT_INSTALLED = "Translation is not installed."
NOTICE_TRANSLATION_FAILED = "Translation failed."
NOTICE_NO_HEBREW_VOICE = "No Hebrew voice is installed."
NOTICE_CANT_READ_SELECTION = "Couldn't read the selection in this window."
NOTICE_DESCRIBING = "Describing diagram..."
NOTICE_STILL_WORKING = "Still working on the diagram."
NOTICE_IMAGE_SKIPPED = "Diagram skipped."
NOTICE_IMAGE_UNAVAILABLE = "Diagram description failed."
NOTICE_IMAGES_OFF = "Diagram reading is off. Reading labels only."
NOTICE_NO_CLIPBOARD_IMAGE = "There is no image on the clipboard."
NOTICE_IMAGE_LABELS_NOT_INSTALLED = "Image label reading is not installed."
NOTICE_OFFSCREEN = "Image off screen, skipped."
NOTICE_SEVERAL_OFFSCREEN = "Some images are off screen and are skipped."
# A Chrome/Edge page builds its accessibility tree on the first request: wait this long for it.
SCREEN_LOOKUP_RETRY_SECONDS = 1.5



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
    - Ctrl + Alt + I     : Describe the image on the clipboard (e.g. after Win+Shift+S)
    - Ctrl + Alt + \     : Toggle shortcut passthrough mode (release all hotkeys to focused app)

    Images inside a selection read with Ctrl+Alt+R are described in place (online only if the
    user opted in; otherwise their labels are read with the offline Windows OCR).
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

        # 6. Ctrl + Alt + I : Describe the image on the clipboard (released by passthrough too)
        self.hotkey_mgr.add_hotkey(
            hotkey_id=HOTKEY_ID_DESCRIBE_IMAGE,
            modifiers=MOD_CONTROL | MOD_ALT,
            vk_code=ord("I"),
            callback=self.on_describe_clipboard_image_pressed,
        )

    def _unregister_functional_hotkeys(self) -> None:
        """Unregister functional shortcuts so the active app receives them."""
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_READ)
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_PAUSE)
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_SPEED_UP)
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_SPEED_DOWN)
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_TRANSLATE)
        self.hotkey_mgr.remove_hotkey(HOTKEY_ID_DESCRIBE_IMAGE)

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
        self._current_doc = None
        logging.info("Navigation released and document cleared by user.")

    def get_current_doc(self) -> Optional[TextDocument]:
        """Return the currently captured TextDocument if any."""
        return self._current_doc

    def on_hotkey_pressed(self) -> None:
        """Triggered whenever the user presses Ctrl+Alt+R globally."""
        logging.info("Hotkey Ctrl+Alt+R triggered.")

        # 1. If actively speaking, pressing hotkey toggles and cancels speech immediately
        if self.engine.is_speaking():
            logging.info("Currently speaking - stopping speech.")
            self.engine.stop()
            return

        # 2. Capture highlighted text (and any images in it) across active window
        text = self.capturer.get_selected_text()
        image_parts = self._add_screen_images(text, self._captured_image_parts())
        if image_parts:
            self._read_with_images(image_parts)
        elif text and self.capturer.has_speakable_content(text):
            self._read_text(text)
        else:
            logging.info(f"No valid speakable text captured (raw: {text!r}).")
            if self._announce_capture_failure():
                return
            if self._describe_without_selection():
                return
            if self._current_doc and self._current_doc.total_words > 0:
                logging.info("Re-reading existing captured document from current position.")
                self._enable_navigation_hotkeys()
                current_idx = self.engine.get_current_word_index(self._current_doc)
                self.engine.seek_and_play(self._current_doc, current_idx)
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

    def _read_text(self, text: str) -> None:
        if self.engine.is_hebrew(text) and not self.engine.has_hebrew_voice():
            logging.warning("Hebrew text selected but no Hebrew voice is available.")
            self.engine.say_notice(NOTICE_NO_HEBREW_VOICE)
            return
        logging.info(f"Speaking captured text ({len(text)} chars): {text[:60]!r}")
        self._current_doc = TextDocument(text)
        self._enable_navigation_hotkeys()
        self.engine.speak(text, async_mode=True)

    # ------------------------------------------------------------------ images
    @property
    def image_describer(self):
        if self._image_describer is None:
            from src.image_description import ImageDescriber

            self._image_describer = ImageDescriber()
        return self._image_describer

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

    def _wait_for_description(self, future: concurrent.futures.Future, stream) -> Optional[object]:
        """Wait for an image description at the point where it is read.

        1. While earlier text is still being spoken, wait silently.
        2. When reading reaches the image and the description isn't ready (after a short grace),
           say "Describing diagram..." and switch to the distinct waiting sound; say "Still
           working on the diagram." every STILL_WORKING_EVERY_SECONDS.
        3. Give up after IMAGE_WAIT_SECONDS at the image (the running description is cancelled).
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

        stream.append(NOTICE_DESCRIBING)
        self._cue_style(STYLE_WAITING)
        reached = time.monotonic()
        next_note = reached + STILL_WORKING_EVERY_SECONDS
        try:
            while not stream.cancelled:
                done, res = poll(0.05)
                if done:
                    return res
                now = time.monotonic()
                if now - reached >= IMAGE_WAIT_SECONDS:
                    logging.warning(f"Image description not ready after {IMAGE_WAIT_SECONDS:.0f} s at the image; skipped.")
                    future.cancel()
                    return None
                if now >= next_note:
                    stream.append(NOTICE_STILL_WORKING)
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

    def _add_screen_images(self, text: str, parts: Optional[List]) -> Optional[List]:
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
            return parts
        t0 = time.monotonic()
        found = finder.selection_images(hwnd)
        # The first request to a browser page builds its accessibility tree: give it a moment.
        while not found.images and not found.text and (unresolved or is_image_host(process)) \
                and time.monotonic() - t0 < SCREEN_LOOKUP_RETRY_SECONDS:
            time.sleep(0.25)
            found = finder.selection_images(hwnd)
        if not found.images:
            if unresolved and found.text:
                logging.info("Images of the selection could not be located on screen.")
                return merge_screen_images(text, parts, found, finder.capture)  # -> off screen
            return parts
        merged = merge_screen_images(text, parts, found, finder.capture)
        logging.info(f"Screen images: {len(found.images)} found in the selection, merged in {time.monotonic() - t0:.2f}s.")
        return merged if merged is not None else parts

    def _describe_without_selection(self) -> bool:
        """Ctrl+Alt+R with nothing selected: the image under the mouse pointer, else an image that
        arrived on the clipboard in the last minute (Win+Shift+S). True if one is being read."""
        from src.image_utils import make_image

        finder = self.screen_finder
        if finder.available():
            target = finder.image_under_cursor()
            if target is not None:
                data = finder.capture(target)
                if data:
                    img = make_image(data, "screen", target.name)
                    if not img.too_small:
                        logging.info(f"Ctrl+Alt+R without a selection: describing the image under the pointer ({img.width}x{img.height}).")
                        self._describe_single_image(img)
                        return True
        watcher = self._clipboard_watcher
        if watcher is not None and watcher.has_fresh_image():
            img = self.capturer.get_clipboard_image()
            if img is not None and hasattr(img, "data"):
                logging.info(f"Ctrl+Alt+R without a selection: describing the clipboard image from {watcher.fresh_image_age():.0f}s ago.")
                self._describe_single_image(img)
                return True
        return False

    @staticmethod
    def _announce_without_bytes(part: ImagePart) -> str:
        if part.reason == "offscreen":
            return NOTICE_OFFSCREEN
        return f"Image: {part.alt}." if part.alt else "Image."

    @staticmethod
    def _result_piece(res, notices: dict) -> str:
        """Spoken text for a description result, with the once-per-read notices in front."""
        if res is None or not res.text:
            return NOTICE_IMAGE_SKIPPED
        piece = res.text
        if res.engine_failed and not notices.get("failed"):
            piece = f"{NOTICE_IMAGE_UNAVAILABLE} {piece}"
            notices["failed"] = True
        if getattr(res, "labels_unavailable", False) and not notices.get("labels"):
            piece = f"{NOTICE_IMAGE_LABELS_NOT_INSTALLED} {piece}"
            notices["labels"] = True
        return piece

    def _read_with_images(self, parts: List) -> None:
        """Read text and images in document order. Descriptions start at once, in the background
        and in order; see _wait_for_description for what happens at an image that isn't ready."""
        full_text = " ".join(p.text for p in parts if isinstance(p, TextPart))
        if self.engine.is_hebrew(full_text) and not self.engine.has_hebrew_voice():
            self.engine.say_notice(NOTICE_NO_HEBREW_VOICE)
            return
        describer = self.image_describer
        jobs = {}
        for i, p in enumerate(parts):
            if isinstance(p, ImagePart) and p.image is not None:
                jobs[i] = describer.submit(p.image)
        status = describer.status()
        logging.info(
            f"Reading a selection with {sum(isinstance(p, ImagePart) for p in parts)} image(s) "
            f"({len(jobs)} to describe, diagram reading: {status})."
        )
        from src.image_description import STATUS_NOT_SET_UP

        # Diagram reading is selected but not installed: say so once, then read the labels.
        setup_notice = describer.unavailable_reason() if (status == STATUS_NOT_SET_UP and jobs) else ""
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
                    piece = NOTICE_SEVERAL_OFFSCREEN
                elif isinstance(p, TextPart):
                    piece = p.text
                elif i in jobs:
                    res = self._wait_for_description(jobs[i], stream)
                    if stream.cancelled:
                        break
                    piece = self._result_piece(res, notices)
                    if setup_notice:
                        piece = f"{setup_notice} {piece}"
                        setup_notice = ""
                else:
                    piece = self._announce_without_bytes(p)
                if not stream.append(piece):
                    break
                if not stream.cancelled:
                    self._current_doc = TextDocument(stream.text)
        finally:
            stream.finish()
            for fut in jobs.values():
                fut.cancel()  # also stops a description that is still running

    def on_describe_clipboard_image_pressed(self) -> None:
        """Ctrl+Alt+I: describe the image currently on the clipboard (Win+Shift+S workflow).
        The clipboard is only read, never written."""
        logging.info("Hotkey Ctrl+Alt+I triggered (describe clipboard image).")
        img = self.capturer.get_clipboard_image()  # read BEFORE anything else touches the clipboard
        if self.engine.is_speaking():
            self.stop_speech()
        if img is None or not hasattr(img, "data"):
            self.engine.say_notice(NOTICE_NO_CLIPBOARD_IMAGE)
            return
        self._describe_single_image(img)

    def _describe_single_image(self, img) -> None:
        """Read one image (Ctrl+Alt+I, or Ctrl+Alt+R without a selection) with the same waiting
        experience, cache and fallbacks as images inside a selection."""
        from src.image_description import STATUS_OFF, STATUS_READY

        if self.engine.is_speaking():
            self.stop_speech()
        describer = self.image_describer
        status = describer.status()
        stream = self.engine.start_stream()
        self._current_doc = None
        self._enable_navigation_hotkeys()
        future = None
        try:
            if status != STATUS_READY:
                stream.append(NOTICE_IMAGES_OFF if status == STATUS_OFF else describer.unavailable_reason())
            future = describer.submit(img, allow_engine=status == STATUS_READY)
            res = self._wait_for_description(future, stream)
            if stream.cancelled:
                return
            if stream.append(self._result_piece(res, {})) and not stream.cancelled:
                self._current_doc = TextDocument(stream.text)
        finally:
            stream.finish()
            if future is not None:
                future.cancel()

    @property
    def translator(self) -> TranslationService:
        if self._translator is None:
            self._translator = TranslationService()
        return self._translator

    def on_translate_pressed(self) -> None:
        """Triggered by Ctrl+Alt+T: translate the selection into the current keyboard language
        and read it. Text already in that language is read as-is. Pressing it while speaking
        stops the current speech and starts again with the current selection."""
        # Read the layout at key-press time, before the copy changes focus/input state.
        kb_lang = self._keyboard_language()
        logging.info(f"Hotkey Ctrl+Alt+T triggered (keyboard language: {kb_lang}).")
        if self.engine.is_speaking():
            self.stop_speech()

        text = self.capturer.get_selected_text()
        if not text or not self.capturer.has_speakable_content(text):
            logging.info(f"Ctrl+Alt+T: no valid text captured (raw: {text!r}).")
            if self._announce_capture_failure():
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

    def _translate_and_read(self, text: str, source: str, target: str) -> None:
        """Translate sentence by sentence into an open-ended read. No lock is held: a new
        Ctrl+Alt+T (or Ctrl+Alt+R) cancels this stream, after which this loop stops at once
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

    def on_skip_forward_pressed(self) -> None:
        """Triggered whenever user presses Ctrl+Alt+Right (skip forward 1 word)."""
        if not self._current_doc or self._current_doc.total_words == 0:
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
        """Triggered whenever user presses Ctrl+Alt+Left (move back 1 word and re-read)."""
        if not self._current_doc or self._current_doc.total_words == 0:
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
        logging.info(
            "ReadAloudService started with hotkeys: Ctrl+Alt+R, Ctrl+Alt+T, Ctrl+Alt+I, Ctrl+Alt+Space, Ctrl+Alt+Up, Ctrl+Alt+Down, and Ctrl+Alt+\\ (Passthrough Toggle)."
        )

    def stop(self) -> None:
        """Stop listening and cleanly shutdown."""
        if not self._active:
            return
        self._active = False
        self._passthrough_active = False
        self._debouncer.cancel()
        self._disable_navigation_hotkeys()
        self.hotkey_mgr.stop()
        self.engine.stop()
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
