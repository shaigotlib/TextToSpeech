"""Privacy guarantee: pure-English text is spoken only by the local Windows SAPI5 voice and
never reaches the online neural service (edge-tts).

A fake remote synthesizer records every request; the SAPI voice is replaced by a mock so no
audio is played. Hebrew / mixed text is allowed to use the online service (see README).
"""

import time
import unittest
from unittest import mock

import src.speech_engine as se
from src.processing_cue import ProcessingCue
from src.speech_engine import SpeechEngine
from src.text_model import TextDocument
from tests.test_neural_pipeline import FakeMCI, FakePlayer, FakeSynth

PURE_ENGLISH_TEXTS = [
    "Hello world, this is a plain English sentence.",
    "Press Ctrl + Alt + R to read the selected text aloud.",
    "1234567890",
    "3.14 + 2.71 = 5.85",
    "!!! ??? ... --- ***",
    "(555) 123-4567, #42, $19.99, 50%",
    "Café, naïve, résumé, Zoë.",
    "def main():\n    return 0\n\nprint('done')",
    "Line one.\nLine two.\n\nLine three.",
    "Emoji and symbols: ✓ → © €",
    "   padded English text   ",
]


class TestPureEnglishStaysLocal(unittest.TestCase):
    def make_engine(self, synth=None):
        self.synth = synth if synth is not None else FakeSynth(delay=0.0)
        self.mci = FakeMCI(clip_ms=50)
        engine = SpeechEngine(
            processing_cue=ProcessingCue(player=FakePlayer(), grace_seconds=0.01),
            synthesizer=self.synth,
            mci_send=self.mci,
        )
        engine._voice = mock.MagicMock(name="SAPI.SpVoice")  # local voice, silent in tests
        self.addCleanup(engine.cleanup)
        return engine

    def sapi_spoken(self, engine):
        return [c.args[0] for c in engine._voice.Speak.call_args_list if c.args and c.args[0]]

    def assert_never_remote(self, engine):
        engine.wait_until_done(2)
        time.sleep(0.05)  # give any (wrongly) started worker a chance to issue a request
        self.assertEqual(self.synth.calls, [], "pure-English text reached the online synthesizer")
        self.assertIsNone(engine._session)
        self.assertIsNone(engine._worker)
        self.assertEqual(self.mci.played, [])

    def test_speak_pure_english_never_calls_remote(self):
        for text in PURE_ENGLISH_TEXTS:
            for async_mode in (True, False):
                with self.subTest(text=text, async_mode=async_mode):
                    engine = self.make_engine()
                    self.assertFalse(engine.uses_online_voice(text))
                    self.assertTrue(engine.speak(text, async_mode=async_mode))
                    self.assertIn(text.strip(), self.sapi_spoken(engine))
                    self.assert_never_remote(engine)

    def test_seek_in_pure_english_document_never_calls_remote(self):
        engine = self.make_engine()
        doc = TextDocument("First second third fourth fifth sixth 7 8 9.")
        engine.speak(doc.raw_text)
        for idx in (0, 2, 5, 8, 100, -3):
            self.assertTrue(engine.seek_and_play(doc, idx))
        self.assertIn("third fourth fifth sixth 7 8 9.", self.sapi_spoken(engine))
        self.assert_never_remote(engine)

    def test_english_after_hebrew_read_and_warm_cache_stays_local(self):
        engine = self.make_engine()
        engine.speak("שלום לכולם, זו בדיקה.", async_mode=True)  # Hebrew may go online
        self.assertTrue(engine.wait_until_done(3))
        remote_before = list(self.synth.calls)
        self.assertTrue(remote_before)
        for text in PURE_ENGLISH_TEXTS:
            engine.speak(text, async_mode=True)
        engine.wait_until_done(2)
        self.assertEqual(self.synth.calls, remote_before)
        for text in PURE_ENGLISH_TEXTS:
            self.assertIn(text.strip(), self.sapi_spoken(engine))

    def test_retries_and_hedging_do_not_apply_to_pure_english(self):
        # Aggressive hedging and retries against a failing service must not matter: English
        # never enters the online pipeline, so no request is ever made, not even a retry.
        engine = self.make_engine(FakeSynth(delay=0.5, fail_all=True))
        with mock.patch.object(se, "REQUEST_ATTEMPTS", 5), mock.patch.object(
            se, "FIRST_CHUNK_HEDGE_AFTER_SECONDS", 0.01
        ), mock.patch.object(se, "HEDGE_AFTER_SECONDS", 0.01):
            for text in PURE_ENGLISH_TEXTS:
                engine.speak(text, async_mode=True)
            time.sleep(0.2)
        self.assert_never_remote(engine)

    def test_guard_refuses_to_start_online_read_for_pure_english(self):
        engine = self.make_engine()
        for text in PURE_ENGLISH_TEXTS:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    engine._start_neural(text, base_word_index=0, async_mode=True)
        self.assert_never_remote(engine)

    def test_default_edge_tts_client_is_never_constructed_for_english(self):
        if not se.EDGE_TTS_AVAILABLE:
            self.skipTest("edge-tts not installed")
        engine = SpeechEngine(
            processing_cue=ProcessingCue(player=FakePlayer(), grace_seconds=0.01),
            mci_send=FakeMCI(),
        )  # default (real) remote synthesizer
        engine._voice = mock.MagicMock(name="SAPI.SpVoice")
        self.addCleanup(engine.cleanup)
        with mock.patch.object(se.edge_tts, "Communicate", side_effect=AssertionError("network")) as comm:
            for text in PURE_ENGLISH_TEXTS:
                engine.speak(text, async_mode=True)
            engine.seek_and_play(TextDocument("one two three"), 1)
            time.sleep(0.1)
        comm.assert_not_called()

    def test_without_edge_tts_everything_is_local(self):
        engine = self.make_engine()
        with mock.patch.object(se, "EDGE_TTS_AVAILABLE", False):
            self.assertFalse(engine.uses_online_voice("שלום עולם"))
            engine.speak("שלום עולם and English", async_mode=True)
        self.assert_never_remote(engine)

    def test_hebrew_and_mixed_text_use_online_voice(self):
        engine = self.make_engine()
        if not se.EDGE_TTS_AVAILABLE:
            self.skipTest("edge-tts not installed")
        self.assertTrue(engine.uses_online_voice("שלום"))
        self.assertTrue(engine.uses_online_voice("Mostly English text with one Hebrew letter א"))


if __name__ == "__main__":
    unittest.main()
