"""Speed changes (Ctrl+Alt+Up/Down) must be heard within about half a second, not at the next
sentence: the playing clip is cut at a word boundary just ahead and the rest of its chunk is
re-synthesized at the new speed (Hebrew, English runs in mixed text, translated speech, while
paused, after navigation). Simulated MCI device and a fake synthesizer whose audio length
depends on the rate; no models, no audio output."""

import threading
import time
import unittest

from src.local_voices import piper_length_scale
from src.processing_cue import ProcessingCue
from src.speech_engine import SpeechEngine, SynthResult
from src.text_model import TextDocument
from tests.test_neural_pipeline import FakeMCI, FakePlayer

SR = 2000  # fake PCM: the chunk text, then silence up to the rate-dependent duration
WORD_S = 0.25  # seconds per word at rate 0

HEBREW_8 = "אחת שתיים שלוש ארבע חמש שש שבע שמונה"


class RateSynth:
    """Fake synthesizer: duration = words x 0.25 s x length_scale(rate), like Piper."""

    def __init__(self, delay=0.0):
        self.calls = []  # (lang, text, rate)
        self.delay = delay
        self.lock = threading.Lock()

    def __call__(self, lang, text, rate):
        with self.lock:
            self.calls.append((lang, text, rate))
        time.sleep(self.delay)
        words = text.split()
        per_word = WORD_S * piper_length_scale(rate)
        total = len(words) * per_word
        pcm = text.encode("utf-8")
        if len(pcm) % 2:
            pcm += b"\x00"
        pcm += b"\x00\x00" * max(0, int(total * SR) - len(pcm) // 2)
        return SynthResult(pcm, SR, [j * per_word for j in range(len(words))])


class SpeedTestBase(unittest.TestCase):
    def make_engine(self, synth, ramp=(20, 20, 20)):
        self.player = FakePlayer()
        self.mci = FakeMCI(wav_lengths=True)
        engine = SpeechEngine(
            processing_cue=ProcessingCue(player=self.player, grace_seconds=0.02),
            synthesizer=synth,
            mci_send=self.mci,
            chunk_ramp=ramp,
        )
        engine.set_rate(0)
        self.addCleanup(engine.set_rate, 0)
        self.addCleanup(engine.cleanup)
        return engine

    def wait_for(self, pred, timeout=5.0):
        end = time.time() + timeout
        while time.time() < end:
            if pred():
                return True
            time.sleep(0.005)
        return pred()


class TestSpeedChangeMidClip(SpeedTestBase):
    def test_hebrew_speed_change_is_heard_within_half_a_second(self):
        synth = RateSynth()
        engine = self.make_engine(synth)
        engine.speak(HEBREW_8, async_mode=True)  # one 8-word chunk = 2.0 s at rate 0
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        time.sleep(0.4)
        t_change = time.perf_counter()
        engine.set_rate(10)
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 2, 3.0))
        switched_after = time.perf_counter() - t_change
        self.assertTrue(engine.wait_until_done(5))
        # The rest of the chunk was re-synthesized at the new speed and played next.
        tail_lang, tail_text, tail_rate = synth.calls[-1]
        self.assertEqual(tail_rate, 10)
        self.assertTrue(HEBREW_8.endswith(tail_text))
        self.assertLess(len(tail_text.split()), 8)
        self.assertEqual(self.mci.played, [HEBREW_8, tail_text])
        # Heard within ~0.5 s, long before the 2 s clip would have ended.
        self.assertLess(switched_after, 0.8)

    def test_switch_does_not_wait_behind_an_old_speed_prefetch(self):
        """The next chunk's old-speed synthesis is still running (it cannot be interrupted):
        the re-synthesized rest of the playing clip must not queue behind it."""

        class SlowSecondChunk(RateSynth):
            def __call__(self, lang, text, rate):
                if text.startswith("תשע") and rate == 0:
                    time.sleep(3.0)  # old-speed prefetch of chunk 2
                return super().__call__(lang, text, rate)

        engine = self.make_engine(SlowSecondChunk(), ramp=(8, 8, 8))
        engine.speak(HEBREW_8 + " תשע עשר אחת-עשרה שתים-עשרה", async_mode=True)
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        time.sleep(0.4)  # chunk 2 is being prefetched at the old speed now
        t_change = time.perf_counter()
        engine.set_rate(10)
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 2, 3.0))
        self.assertLess(time.perf_counter() - t_change, 1.0)
        engine.stop()

    def test_word_tracking_continues_correctly_after_the_switch(self):
        engine = self.make_engine(RateSynth())
        doc = TextDocument(HEBREW_8)
        engine.speak(HEBREW_8, async_mode=True)
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        time.sleep(0.6)  # about word 2
        engine.set_rate(-10)
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 2, 3.0))
        session = engine._session
        tail_first_word = session.word_starts[session.current.index]
        self.assertEqual(TextDocument(HEBREW_8).spans[tail_first_word].text, self.mci.played[1].split()[0])
        idx = engine.get_current_word_index(doc)
        self.assertGreaterEqual(idx, tail_first_word)
        self.assertLess(idx, doc.total_words)
        engine.stop()

    def test_switch_without_ready_audio_stops_at_the_cut_instead_of_repeating(self):
        synth = RateSynth()
        engine = self.make_engine(synth)
        engine.speak(HEBREW_8, async_mode=True)
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        synth.delay = 1.0  # the remainder takes longer than the 0.35 s lead
        engine.set_rate(5)
        self.assertTrue(engine.wait_until_done(6))
        self.assertEqual(len(self.mci.played), 2)
        self.assertGreaterEqual(engine.last_session_timings.get("stall_count", 0), 1)

    def test_no_switch_near_the_end_of_a_clip(self):
        synth = RateSynth()
        engine = self.make_engine(synth)
        engine.speak("אחת שתיים", async_mode=True)  # 0.5 s clip
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        time.sleep(0.3)
        engine.set_rate(10)
        self.assertTrue(engine.wait_until_done(3))
        self.assertEqual(self.mci.played, ["אחת שתיים"])


class TestSpeedEverywhere(SpeedTestBase):
    def test_cache_keys_include_the_rate(self):
        synth = RateSynth()
        engine = self.make_engine(synth)
        cancel = threading.Event()
        a = engine._synthesize("he", "שלום עולם", 0, cancel)
        b = engine._synthesize("he", "שלום עולם", 7, cancel)
        c = engine._synthesize("he", "שלום עולם", 0, cancel)
        self.assertEqual([call[2] for call in synth.calls], [0, 7])  # third call was a cache hit
        self.assertGreater(len(a.pcm), len(b.pcm))
        self.assertIs(a, c)

    def test_english_runs_in_mixed_text_get_the_new_rate(self):
        synth = RateSynth()
        engine = self.make_engine(synth, ramp=(4, 4, 4))
        text = "אחת שתיים שלוש ארבע GitHub Actions build failed חמש שש"
        engine.speak(text, async_mode=True)
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        engine.set_rate(-6)
        self.assertTrue(engine.wait_until_done(10))
        english = [(t, r) for lang, t, r in synth.calls if lang == "en"]
        self.assertTrue(english)
        self.assertEqual(english[-1][1], -6)
        self.assertIn("GitHub Actions build failed", self.mci.played)

    def test_speed_change_while_paused_applies_on_resume(self):
        synth = RateSynth()
        engine = self.make_engine(synth)
        engine.speak(HEBREW_8, async_mode=True)
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        time.sleep(0.3)
        self.assertTrue(engine.pause())
        engine.set_rate(10)
        time.sleep(0.3)
        self.assertEqual(len(self.mci.played), 1)  # nothing plays while paused
        self.assertTrue(engine.resume())
        self.assertTrue(engine.wait_until_done(5))
        self.assertEqual(synth.calls[-1][2], 10)
        self.assertEqual(len(self.mci.played), 2)

    def test_speed_change_after_word_navigation(self):
        synth = RateSynth()
        engine = self.make_engine(synth)
        doc = TextDocument(HEBREW_8)
        engine.seek_and_play(doc, 2)  # like Ctrl+Alt+Right/Left: a new read from word 2
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        time.sleep(0.3)
        engine.set_rate(8)
        self.assertTrue(engine.wait_until_done(5))
        self.assertEqual(synth.calls[-1][2], 8)
        self.assertEqual(len(self.mci.played), 2)
        self.assertGreaterEqual(engine.get_last_word_index(), 2)

    def _stream(self, text_lang_pairs, synth, rate):
        engine = self.make_engine(synth)
        stream = engine.start_stream()
        for t in text_lang_pairs:
            stream.append(t)
        stream.finish()
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        time.sleep(0.4)
        engine.set_rate(rate)
        self.assertTrue(engine.wait_until_done(6))
        return engine

    def test_translated_hebrew_speech_en_to_he(self):
        synth = RateSynth()
        self._stream([HEBREW_8 + "."], synth, 10)
        self.assertEqual(synth.calls[-1][0], "he")
        self.assertEqual(synth.calls[-1][2], 10)

    def test_translated_english_speech_he_to_en(self):
        synth = RateSynth()
        self._stream(["I will be a little late for the meeting today because of heavy traffic."], synth, -10)
        self.assertEqual(synth.calls[-1][0], "en")
        self.assertEqual(synth.calls[-1][2], -10)


if __name__ == "__main__":
    unittest.main()
