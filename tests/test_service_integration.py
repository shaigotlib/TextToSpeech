import unittest
import time
from unittest.mock import MagicMock, patch
from src.read_aloud_service import (
    ReadAloudService,
    HOTKEY_ID_READ,
    HOTKEY_ID_PAUSE,
    HOTKEY_ID_SPEED_UP,
    HOTKEY_ID_SPEED_DOWN,
    HOTKEY_ID_SKIP_FORWARD,
    HOTKEY_ID_SKIP_BACKWARD,
    HOTKEY_ID_TRANSLATE,
    NOTICE_NO_HEBREW_VOICE,
    NOTICE_TRANSLATION_NOT_INSTALLED,
)

class TestReadAloudServiceIntegration(unittest.TestCase):
    def setUp(self):
        self.mock_engine = MagicMock()
        self.mock_capturer = MagicMock()
        self.mock_hotkey = MagicMock()
        self.service = ReadAloudService(
            engine=self.mock_engine,
            capturer=self.mock_capturer,
            hotkey_mgr=self.mock_hotkey,
            feedback_beeps=False,
            debounce_delay=0.05,
        )

    def test_hotkey_when_idle_and_text_selected(self):
        # When engine is not speaking and text is highlighted
        self.mock_engine.is_speaking.return_value = False
        self.mock_capturer.get_selected_text.return_value = "Important text in email"

        self.service.on_hotkey_pressed()

        self.mock_engine.is_speaking.assert_called()
        self.mock_capturer.get_selected_text.assert_called_once()
        self.mock_engine.speak.assert_called_once_with("Important text in email", async_mode=True)

    def test_hotkey_when_already_speaking_stops_speech(self):
        # Pressing Ctrl+Alt+R while speech is active cancels speech
        self.mock_engine.is_speaking.return_value = True

        self.service.on_hotkey_pressed()

        self.mock_engine.stop.assert_called_once()
        self.mock_capturer.get_selected_text.assert_not_called()
        self.mock_engine.speak.assert_not_called()

    def test_hotkey_when_no_text_selected(self):
        # When nothing is highlighted, does not call speak
        self.mock_engine.is_speaking.return_value = False
        self.mock_capturer.get_selected_text.return_value = ""

        self.service.on_hotkey_pressed()

        self.mock_engine.speak.assert_not_called()

    def test_pause_and_resume_hotkey(self):
        # Case 1: Currently speaking -> should pause
        self.mock_engine.is_paused.return_value = False
        self.mock_engine.is_speaking.return_value = True
        self.service.on_pause_pressed()
        self.mock_engine.pause.assert_called_once()

        # Case 2: Currently paused -> should resume
        self.mock_engine.is_paused.return_value = True
        self.service.on_pause_pressed()
        self.mock_engine.resume.assert_called_once()

    def test_speed_up_and_down_hotkeys(self):
        self.mock_engine.get_rate.return_value = 0
        self.service.on_speed_up_pressed()
        self.mock_engine.set_rate.assert_called_with(1)

        self.mock_engine.get_rate.return_value = 2
        self.service.on_speed_down_pressed()
        self.mock_engine.set_rate.assert_called_with(1)

    def test_service_start_registers_base_four_hotkeys_and_navigation_when_reading(self):
        # On start, base hotkeys (Read, Pause, Speed Up, Speed Down, Translate, Passthrough Toggle x2 for ANSI & ISO) are registered
        self.service.start()
        self.assertTrue(self.service.is_active())
        self.assertEqual(self.mock_hotkey.add_hotkey.call_count, 7)
        # Ctrl+Alt+I (describe clipboard image) was removed: Ctrl+Alt+R/T with nothing selected do it
        self.assertNotIn(ord("I"), [c.kwargs.get("vk_code") for c in self.mock_hotkey.add_hotkey.call_args_list])
        self.assertFalse(hasattr(self.service, "on_describe_clipboard_image_pressed"))
        self.mock_engine.warm_up_async.assert_called_once()  # Piper warm-up in the background
        self.assertFalse(self.service.is_navigation_hooked())

        # When reading text, navigation hotkeys are dynamically hooked
        self.mock_engine.is_speaking.return_value = False
        self.mock_capturer.get_selected_text.return_value = "Word one word two"
        self.service.on_hotkey_pressed()
        self.assertTrue(self.service.is_navigation_hooked())
        # Total hotkey additions now 9 (7 base + 2 navigation)
        self.assertEqual(self.mock_hotkey.add_hotkey.call_count, 9)

        # When speech stops, navigation hotkeys remain hooked while document is active
        self.mock_engine.is_speaking.return_value = True
        self.service.on_hotkey_pressed()
        self.assertTrue(self.service.is_navigation_hooked())

        # When service stops, everything unhooks
        self.service.stop()
        self.assertFalse(self.service.is_active())
        self.assertFalse(self.service.is_navigation_hooked())

    def test_release_navigation_unhooks_arrows_and_clears_doc(self):
        self.service.start()
        self.mock_engine.is_speaking.return_value = False
        self.mock_capturer.get_selected_text.return_value = "Test word navigation release"
        self.service.on_hotkey_pressed()
        self.assertTrue(self.service.is_navigation_hooked())

        # Calling release_navigation unhooks the arrows and clears document
        self.service.release_navigation()
        self.assertFalse(self.service.is_navigation_hooked())
        self.assertIsNone(self.service.get_current_doc())
        self.service.stop()

    def test_skip_forward_and_backward_navigation(self):
        # First capture text
        self.mock_engine.is_speaking.return_value = False
        self.mock_capturer.get_selected_text.return_value = "One two three four five six"
        self.service.on_hotkey_pressed()

        # Simulate currently at word index 1 ("two")
        self.mock_engine.get_current_word_index.return_value = 1

        # Press skip forward (+1)
        self.service.on_skip_forward_pressed()
        time.sleep(0.08)

        # Should have sought to word index 2 ("three")
        self.mock_engine.seek_and_play.assert_called_with(self.service.get_current_doc(), 2)

        # Press skip backward (-1)
        self.mock_engine.get_current_word_index.return_value = 2
        self.service.on_skip_backward_pressed()
        time.sleep(0.08)

        # Should have sought back to word index 1 ("two")
        self.mock_engine.seek_and_play.assert_called_with(self.service.get_current_doc(), 1)

    def test_sequence_of_clicks_accumulates(self):
        self.mock_engine.is_speaking.return_value = False
        self.mock_capturer.get_selected_text.return_value = "One two three four five six"
        self.service.on_hotkey_pressed()

        # Currently at word 1
        self.mock_engine.get_current_word_index.return_value = 1

        # Rapid sequence of 3 forward clicks
        self.service.on_skip_forward_pressed()
        time.sleep(0.01)
        self.service.on_skip_forward_pressed()
        time.sleep(0.01)
        self.service.on_skip_forward_pressed()

        # Wait for debounce to flush
        time.sleep(0.08)

        # 1 + 3 = 4 ("five")
        self.mock_engine.seek_and_play.assert_called_once_with(self.service.get_current_doc(), 4)

    def test_moving_back_up_until_new_text_is_selected(self):
        # 1. Capture and read first text
        self.mock_engine.is_speaking.return_value = False
        self.mock_capturer.get_selected_text.return_value = "Alpha beta gamma delta epsilon"
        self.service.on_hotkey_pressed()
        doc1 = self.service.get_current_doc()
        self.assertIsNotNone(doc1)

        # 2. Speech finishes, engine is stopped or idle at the last word
        self.mock_engine.is_speaking.return_value = False
        self.mock_engine.get_current_word_index.return_value = 4  # "epsilon"

        # 3. User navigates back without selecting new text
        self.service.on_skip_backward_pressed()
        time.sleep(0.08)

        # It should seek backward in doc1 (4 - 1 = 3 -> "delta")
        self.mock_engine.seek_and_play.assert_called_with(doc1, 3)

        # 4. User selects NEW text
        self.mock_capturer.get_selected_text.return_value = "New text selected"
        self.service.on_hotkey_pressed()
        doc2 = self.service.get_current_doc()
        self.assertIsNotNone(doc2)
        self.assertNotEqual(doc1, doc2)
        self.assertEqual(doc2.spans[0].text, "New")

    def test_passthrough_toggle_releases_and_restores_shortcuts(self):
        # On start, 5 base shortcuts are registered (Read, Pause, SpeedUp, SpeedDown, and TogglePassthrough)
        self.service.start()
        self.assertFalse(self.service.is_passthrough_active())

        # When passthrough toggle is pressed (Ctrl+Alt+\):
        # All hotkeys except Ctrl+Alt+\ are removed from hotkey_mgr so focused app gets them
        self.service.on_toggle_passthrough_pressed()
        self.assertTrue(self.service.is_passthrough_active())

        # Verify that hotkey_mgr was instructed to remove the functional hotkeys
        self.mock_hotkey.remove_hotkey.assert_any_call(HOTKEY_ID_READ)
        self.mock_hotkey.remove_hotkey.assert_any_call(HOTKEY_ID_PAUSE)
        self.mock_hotkey.remove_hotkey.assert_any_call(HOTKEY_ID_SPEED_UP)
        self.mock_hotkey.remove_hotkey.assert_any_call(HOTKEY_ID_SPEED_DOWN)
        # Ctrl+Alt+T conflicts with Word (TM symbol) and JetBrains, so passthrough releases it too
        self.mock_hotkey.remove_hotkey.assert_any_call(HOTKEY_ID_TRANSLATE)
        registered_t = [c for c in self.mock_hotkey.add_hotkey.call_args_list if c.kwargs.get("hotkey_id") == HOTKEY_ID_TRANSLATE]
        self.assertEqual(len(registered_t), 1)
        self.assertEqual(registered_t[0].kwargs["vk_code"], ord("T"))
        # Ctrl+Alt+I no longer exists, so passthrough has nothing to release for it
        self.assertNotIn(1010, [c.args[0] if c.args else c.kwargs.get("hotkey_id")
                                for c in self.mock_hotkey.remove_hotkey.call_args_list])

        # Pressing Ctrl+Alt+\ again re-enables all hotkeys
        self.service.on_toggle_passthrough_pressed()
        self.assertFalse(self.service.is_passthrough_active())
        # The base hotkeys should have been re-added
        self.assertTrue(self.mock_hotkey.add_hotkey.call_count >= 5)
        self.service.stop()

    def test_hebrew_navigation_behavior_parity(self):
        # Hebrew text is treated identically (Right = forward, Left = backward in reading order)
        self.mock_engine.is_speaking.return_value = False
        self.mock_capturer.get_selected_text.return_value = "שלום עולם זהו מבחן"
        self.service.on_hotkey_pressed()

        self.mock_engine.get_current_word_index.return_value = 0
        self.service.on_skip_forward_pressed()
        time.sleep(0.08)

        # Word 1 ("עולם")
        self.mock_engine.seek_and_play.assert_called_with(self.service.get_current_doc(), 1)



class FakeStream:
    def __init__(self):
        self.pieces = []
        self.finished = False
        self.cancelled = False

    @property
    def text(self):
        return " ".join(self.pieces)

    def append(self, piece):
        self.pieces.append(piece)
        return True

    def finish(self):
        self.finished = True


class FakeTranslationService:
    def __init__(self, installed=True, fail=False):
        self.installed = installed
        self.fail = fail
        self.requests = []

    def is_installed(self):
        return self.installed

    def translate_stream(self, text, source, target, cancelled=lambda: False):
        self.requests.append((text, source, target))
        if self.fail:
            raise RuntimeError("model crashed")
        yield f"first({source}->{target})"
        yield "rest"


class TestTranslateHotkey(unittest.TestCase):
    def setUp(self):
        self.engine = MagicMock()
        self.engine.is_speaking.return_value = False
        self.engine.has_hebrew_voice.return_value = True
        self.engine.is_hebrew.side_effect = lambda t: any("\u0590" <= c <= "\u05ff" for c in t)
        self.stream = FakeStream()
        self.engine.start_stream.return_value = self.stream
        self.capturer = MagicMock()
        self.capturer.has_speakable_content.side_effect = lambda t: bool(t) and any(c.isalnum() for c in t)
        self.translator = FakeTranslationService()
        self.kb = "he"
        self.events = []
        self.service = ReadAloudService(
            engine=self.engine,
            capturer=self.capturer,
            hotkey_mgr=MagicMock(),
            feedback_beeps=False,
            translator=self.translator,
            keyboard_language_fn=self._kb,
        )
        self.capturer.get_selected_text.side_effect = self._capture

    def _kb(self):
        self.events.append("layout")
        return self.kb

    def _capture(self):
        self.events.append("copy")
        return self.text

    def test_layout_is_read_before_the_copy(self):
        self.text = "Hello there."
        self.service.on_translate_pressed()
        self.assertEqual(self.events[:2], ["layout", "copy"])

    def test_english_text_with_hebrew_keyboard_is_translated_and_streamed(self):
        self.text = "Hello there. How are you?"
        self.kb = "he"
        self.service.on_translate_pressed()
        self.assertEqual(self.translator.requests, [(self.text, "en", "he")])
        self.engine.start_stream.assert_called_once()
        self.assertEqual(self.stream.pieces, ["first(en->he)", "rest"])
        self.assertTrue(self.stream.finished)
        self.engine.speak.assert_not_called()
        self.assertEqual(self.service.get_current_doc().raw_text, "first(en->he) rest")
        self.assertTrue(self.service.is_navigation_hooked())  # skip works on translated speech

    def test_hebrew_text_with_english_keyboard_is_translated(self):
        self.text = "שלום, מה שלומך?"
        self.kb = "en"
        self.service.on_translate_pressed()
        self.assertEqual(self.translator.requests, [(self.text, "he", "en")])

    def test_text_already_in_keyboard_language_is_read_as_is(self):
        for text, kb in (("שלום לכולם", "he"), ("Hello everyone", "en")):
            with self.subTest(text=text):
                self.engine.reset_mock()
                self.text, self.kb = text, kb
                self.service.on_translate_pressed()
                self.engine.speak.assert_called_once_with(text, async_mode=True)
                self.engine.start_stream.assert_not_called()
        self.assertEqual(self.translator.requests, [])

    def test_missing_translation_component_is_announced(self):
        self.translator.installed = False
        self.text = "Hello there."
        self.service.on_translate_pressed()
        self.engine.say_notice.assert_called_once_with(NOTICE_TRANSLATION_NOT_INSTALLED)
        self.engine.start_stream.assert_not_called()
        self.engine.speak.assert_not_called()

    def test_missing_component_does_not_block_reading_as_is(self):
        self.translator.installed = False
        self.text, self.kb = "Hello there.", "en"
        self.service.on_translate_pressed()
        self.engine.speak.assert_called_once()
        self.engine.say_notice.assert_not_called()

    def test_no_hebrew_voice_is_announced(self):
        self.engine.has_hebrew_voice.return_value = False
        self.text, self.kb = "Hello there.", "he"
        self.service.on_translate_pressed()
        self.engine.say_notice.assert_called_once_with(NOTICE_NO_HEBREW_VOICE)

    def test_pressing_while_speaking_stops_and_restarts(self):
        self.engine.is_speaking.return_value = True
        self.text, self.kb = "Hello there.", "he"
        self.service.on_translate_pressed()
        self.engine.stop.assert_called()
        self.engine.start_stream.assert_called_once()  # ...and starts the new read

    def test_failure_before_any_audio_is_announced(self):
        self.translator.fail = True
        self.text, self.kb = "Hello there.", "he"
        self.service.on_translate_pressed()
        self.assertTrue(self.stream.finished)
        self.engine.say_notice.assert_called_once()

    def test_no_selection_does_nothing(self):
        self.text = ""
        self.service.on_translate_pressed()
        self.engine.speak.assert_not_called()
        self.engine.start_stream.assert_not_called()


class TestReadHotkeyNotices(unittest.TestCase):
    def test_hebrew_without_any_hebrew_voice_is_announced(self):
        engine = MagicMock()
        engine.is_speaking.return_value = False
        engine.is_hebrew.return_value = True
        engine.has_hebrew_voice.return_value = False
        capturer = MagicMock()
        capturer.get_selected_text.return_value = "שלום"
        service = ReadAloudService(engine=engine, capturer=capturer, hotkey_mgr=MagicMock(), feedback_beeps=False)
        service.on_hotkey_pressed()
        engine.say_notice.assert_called_once_with(NOTICE_NO_HEBREW_VOICE)
        engine.speak.assert_not_called()


if __name__ == '__main__':
    unittest.main()

