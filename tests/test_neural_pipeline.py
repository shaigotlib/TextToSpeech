"""Neural (Hebrew/bilingual) pipeline tests with a fake synthesizer and a simulated MCI device:
no network and no audio output."""

import asyncio
import threading
import time
import unittest
from unittest import mock

import src.speech_engine as se
from src.processing_cue import ProcessingCue
from src.speech_engine import (
    DEFAULT_ENGLISH_NEURAL_VOICE,
    DEFAULT_HEBREW_VOICE,
    SpeechEngine,
    SynthResult,
)
from src.text_model import TextDocument


class FakePlayer:
    def __init__(self):
        self.playing = False
        self.plays = 0

    def play_loop(self):
        self.playing = True
        self.plays += 1

    def stop(self):
        self.playing = False


class FakeMCI:
    """Simulates the subset of MCI string commands the engine uses."""

    def __init__(self, clip_ms=80):
        self.clip_ms = clip_ms
        self.aliases = {}
        self.played = []  # chunk texts in play order
        self.on_play = None
        self.lock = threading.Lock()

    def _elapsed(self, a):
        if a["state"] == "playing":
            return a["pos"] + (time.perf_counter() - a["t"]) * 1000
        return a["pos"]

    def __call__(self, cmd, buf, size, cb):
        with self.lock:
            parts = cmd.split()
            verb = parts[0]
            if verb == "open":
                path = cmd.split('"')[1]
                self.aliases[parts[-1]] = {"path": path, "state": "stopped", "t": 0.0, "pos": 0.0}
                return 0
            alias = parts[1]
            a = self.aliases.get(alias)
            if verb == "close":
                self.aliases.pop(alias, None)
                return 0
            if a is None:
                return 263  # MCIERR_INVALID_DEVICE_NAME
            if verb == "play":
                with open(a["path"], "rb") as f:
                    self.played.append(f.read().decode("utf-8"))
                a["state"], a["t"], a["pos"] = "playing", time.perf_counter(), 0.0
                if self.on_play:
                    self.on_play(alias)
            elif verb == "pause" and a["state"] == "playing":
                a["pos"], a["state"] = self._elapsed(a), "paused"
            elif verb == "resume" and a["state"] == "paused":
                a["state"], a["t"] = "playing", time.perf_counter()
            elif verb == "stop":
                a["state"] = "stopped"
            elif verb == "status":
                what = parts[2]
                if what == "length":
                    buf.value = str(self.clip_ms)
                elif what == "position":
                    buf.value = str(int(min(self.clip_ms, self._elapsed(a))))
                elif what == "mode":
                    if a["state"] == "playing" and self._elapsed(a) >= self.clip_ms:
                        a["state"], a["pos"] = "stopped", self.clip_ms
                    buf.value = a["state"]
            return 0


class FakeSynth:
    def __init__(self, delay=0.0, fail_texts=(), fail_all=False):
        self.delay = delay  # float or callable(text, call_no) -> float
        self.fail_texts = set(fail_texts)
        self.fail_all = fail_all
        self.calls = []  # (text, voice, rate)
        self.lock = threading.Lock()

    async def __call__(self, text, voice, rate):
        with self.lock:
            self.calls.append((text, voice, rate))
            n = len(self.calls)
        d = self.delay(text, n) if callable(self.delay) else self.delay
        await asyncio.sleep(d)
        if self.fail_all or text in self.fail_texts:
            raise RuntimeError("NoAudioReceived")
        return SynthResult(text.encode("utf-8"), [0.0], None)


MIXED = "הקראה מידית: מסמנים טקסט ולוחצים Ctrl + Alt + R כדי לשמוע אותו מיד. הכלי כתוב ב-Python."


class TestNeuralPipeline(unittest.TestCase):
    def make_engine(self, synth, clip_ms=80, grace=0.02, ramp=(10, 20, 35)):
        self.player = FakePlayer()
        self.mci = FakeMCI(clip_ms=clip_ms)
        engine = SpeechEngine(
            processing_cue=ProcessingCue(player=self.player, grace_seconds=grace),
            synthesizer=synth,
            mci_send=self.mci,
            chunk_ramp=ramp,
        )
        self.addCleanup(engine.cleanup)
        return engine

    def wait_for(self, pred, timeout=3.0):
        end = time.time() + timeout
        while time.time() < end:
            if pred():
                return True
            time.sleep(0.01)
        return pred()

    def test_cue_plays_while_preparing_and_stops_when_speech_starts(self):
        engine = self.make_engine(FakeSynth(delay=0.3))
        cue_state_at_play = []
        self.mci.on_play = lambda alias: cue_state_at_play.append(self.player.playing)
        engine.speak("שלום לכולם, זו בדיקה.", async_mode=True)
        self.assertTrue(engine.is_speaking())  # busy while preparing
        self.assertTrue(self.wait_for(lambda: self.player.playing, 0.25))
        self.assertTrue(engine.wait_until_done(3))
        self.assertEqual(cue_state_at_play, [False])  # silenced before the first audio
        self.assertFalse(self.player.playing)
        self.assertFalse(engine.is_speaking())
        self.assertIn("first_audio", engine.last_session_timings)

    def test_cancel_while_preparing_stops_cue(self):
        engine = self.make_engine(FakeSynth(delay=2.0))
        engine.speak("שלום לכולם, זו בדיקה.", async_mode=True)
        self.assertTrue(self.wait_for(lambda: self.player.playing, 0.5))
        engine.stop()
        self.assertFalse(self.player.playing)
        self.assertFalse(engine.is_speaking())
        self.assertTrue(engine.wait_until_done(1.5))
        self.assertFalse(self.player.playing)
        self.assertEqual(self.mci.played, [])

    def test_cancel_during_playback(self):
        engine = self.make_engine(FakeSynth(delay=0.01), clip_ms=2000)
        engine.speak(MIXED, async_mode=True)
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        engine.stop()
        self.assertTrue(engine.wait_until_done(1.5))
        self.assertEqual(len(self.mci.played), 1)
        self.assertFalse(self.player.playing)
        self.assertEqual(self.mci.aliases, {})  # devices closed

    def test_total_failure_stops_cue_and_falls_back_to_sapi(self):
        engine = self.make_engine(FakeSynth(delay=0.05, fail_all=True))
        fallback = []
        engine._fallback_to_sapi = lambda session, idx: fallback.append(idx)
        with mock.patch.object(se, "REQUEST_ATTEMPTS", 1):
            engine.speak("שלום לכולם, זו בדיקה.", async_mode=True)
            self.assertTrue(engine.wait_until_done(3))
        self.assertEqual(fallback, [0])
        self.assertFalse(self.player.playing)
        self.assertFalse(engine.is_speaking())

    def test_mid_read_failure_skips_chunk_and_continues(self):
        synth = FakeSynth(delay=0.01, fail_texts={"Ctrl + Alt + R"})
        engine = self.make_engine(synth)
        with mock.patch.object(se, "REQUEST_ATTEMPTS", 1):
            engine.speak(MIXED, async_mode=True)
            self.assertTrue(engine.wait_until_done(3))
        self.assertNotIn("Ctrl + Alt + R", self.mci.played)
        self.assertEqual(self.mci.played[-1], "Python.")
        self.assertFalse(self.player.playing)

    def test_skipped_chunk_does_not_cut_off_playing_clip(self):
        # Chunk 1 fails; chunk 2 must not be opened into the alias chunk 0 is still playing on.
        synth = FakeSynth(delay=0.01, fail_texts={"שלוש ארבע"})
        engine = self.make_engine(synth, clip_ms=1500, ramp=(2, 2, 2))  # skip happens mid-clip
        closed_while_playing = []
        orig = self.mci.__call__

        def spy(cmd, buf, size, cb):
            parts = cmd.split()
            if parts[0] == "close":
                a = self.mci.aliases.get(parts[1])
                if a and a["state"] == "playing" and self.mci._elapsed(a) < self.mci.clip_ms - 30:
                    closed_while_playing.append(parts[1])
            return orig(cmd, buf, size, cb)

        engine._mci_send = spy
        with mock.patch.object(se, "REQUEST_ATTEMPTS", 1):
            engine.speak("אחת שתיים שלוש ארבע חמש שש", async_mode=True)
            self.assertTrue(engine.wait_until_done(5))
        self.assertEqual(self.mci.played, ["אחת שתיים", "חמש שש"])
        self.assertEqual(closed_while_playing, [])

    def test_language_runs_use_native_voices_in_order(self):
        synth = FakeSynth(delay=0.01)
        engine = self.make_engine(synth)
        engine.speak(MIXED, async_mode=True)
        self.assertTrue(engine.wait_until_done(3))
        self.assertEqual(
            self.mci.played,
            [
                "הקראה מידית: מסמנים טקסט ולוחצים",
                "Ctrl + Alt + R",
                "כדי לשמוע אותו מיד. הכלי כתוב ב-",
                "Python.",
            ],
        )
        voices = {text: voice for text, voice, _ in synth.calls}
        self.assertEqual(voices["Ctrl + Alt + R"], DEFAULT_ENGLISH_NEURAL_VOICE)
        self.assertEqual(voices["Python."], DEFAULT_ENGLISH_NEURAL_VOICE)
        self.assertEqual(voices["הקראה מידית: מסמנים טקסט ולוחצים"], DEFAULT_HEBREW_VOICE)

    def test_prefetch_gives_gapless_handoff(self):
        # Synthesis (40ms) is faster than playback (150ms): after the first clip there must
        # be no stalls, because the next clip is already prepared when the current one ends.
        engine = self.make_engine(FakeSynth(delay=0.04), clip_ms=150, ramp=(2, 2, 2))
        engine.speak("אחת שתיים שלוש ארבע חמש שש שבע שמונה", async_mode=True)
        self.assertTrue(engine.wait_until_done(5))
        self.assertEqual(len(self.mci.played), 4)
        self.assertEqual(engine.last_session_timings.get("stall_count", 0), 0)
        self.assertEqual(self.player.plays, 1)  # cue only before the first chunk

    def test_first_chunk_is_requested_alone(self):
        # Parallel requests from a fresh client slow each other down, so nothing else is
        # requested until the first chunk's audio is ready; then prefetch proceeds.
        starts = {}

        def delay(text, n):
            starts[text] = time.perf_counter()
            return 0.2 if n == 1 else 0.01

        engine = self.make_engine(FakeSynth(delay=delay), clip_ms=100, ramp=(2, 2, 2))
        t0 = time.perf_counter()
        engine.speak("אחת שתיים שלוש ארבע חמש שש", async_mode=True)
        self.assertTrue(engine.wait_until_done(5))
        self.assertGreaterEqual(starts["שלוש ארבע"] - t0, 0.18)
        self.assertEqual(len(self.mci.played), 3)

    def test_stall_between_chunks_restarts_cue(self):
        def delay(text, n):
            if text == "אחת שתיים":
                return 0.15  # cue plays before the first audio
            return 0.6 if text == "חמש שש" else 0.01

        engine = self.make_engine(FakeSynth(delay=delay), clip_ms=60, ramp=(2, 2, 2))
        cue_at_play = []
        self.mci.on_play = lambda alias: cue_at_play.append(self.player.playing)
        engine.speak("אחת שתיים שלוש ארבע חמש שש", async_mode=True)
        self.assertTrue(engine.wait_until_done(5))
        self.assertGreaterEqual(engine.last_session_timings.get("stall_count", 0), 1)
        self.assertGreaterEqual(self.player.plays, 2)  # before first audio, and again during the stall
        self.assertTrue(all(state is False for state in cue_at_play))
        self.assertFalse(self.player.playing)

    def test_pause_silences_cue(self):
        engine = self.make_engine(FakeSynth(delay=1.0))
        engine.speak("שלום לכולם", async_mode=True)
        self.assertTrue(self.wait_for(lambda: self.player.playing, 0.5))
        self.assertTrue(engine.pause())
        self.assertFalse(self.player.playing)
        time.sleep(0.1)
        self.assertFalse(self.player.playing)  # stays quiet while paused
        engine.resume()
        self.assertTrue(self.wait_for(lambda: self.player.playing, 0.5))
        engine.stop()
        self.assertFalse(self.player.playing)

    def test_new_read_keeps_its_cue_when_old_read_cleans_up(self):
        engine = self.make_engine(FakeSynth(delay=0.8))
        engine.speak("קריאה ראשונה", async_mode=True)
        first_worker = engine._worker
        time.sleep(0.1)
        engine.speak("קריאה שנייה", async_mode=True)
        first_worker.join(2)
        self.assertFalse(first_worker.is_alive())
        self.assertTrue(self.wait_for(lambda: self.player.playing, 0.3))
        self.assertTrue(engine.wait_until_done(3))
        self.assertEqual(self.mci.played, ["קריאה שנייה"])
        self.assertFalse(self.player.playing)

    def test_cache_reuses_audio_on_reread(self):
        synth = FakeSynth(delay=0.01)
        engine = self.make_engine(synth)
        engine.speak("שלום לכולם, זו בדיקה.", async_mode=True)
        self.assertTrue(engine.wait_until_done(3))
        calls = len(synth.calls)
        engine.speak("שלום לכולם, זו בדיקה.", async_mode=True)
        self.assertTrue(engine.wait_until_done(3))
        self.assertEqual(len(synth.calls), calls)
        self.assertEqual(len(self.mci.played), 2)

    def test_slow_request_is_hedged(self):
        def delay(text, n):
            return 3.0 if n == 1 else 0.01  # first request hangs, duplicate is fast

        engine = self.make_engine(FakeSynth(delay=delay))
        with mock.patch.object(se, "FIRST_CHUNK_HEDGE_AFTER_SECONDS", 0.1):
            t0 = time.perf_counter()
            engine.speak("שלום לכולם", async_mode=True)
            self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1, 2.0))
            self.assertLess(time.perf_counter() - t0, 1.0)

    def test_speed_change_resynthesizes_prefetched_chunks(self):
        synth = FakeSynth(delay=0.02)
        engine = self.make_engine(synth, clip_ms=250, ramp=(2, 2, 2))
        engine.set_rate(0)
        self.addCleanup(engine.set_rate, 0)
        engine.speak("אחת שתיים שלוש ארבע חמש שש שבע שמונה", async_mode=True)
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        engine.set_rate(4)
        self.assertTrue(engine.wait_until_done(5))
        self.assertEqual(len(self.mci.played), 4)
        rates = {text: rate for text, _, rate in synth.calls}  # last request per text wins
        self.assertEqual(rates["שבע שמונה"], "+20%")
        self.assertEqual(rates["חמש שש"], "+20%")

    def test_seek_keeps_absolute_word_index(self):
        engine = self.make_engine(FakeSynth(delay=0.01), clip_ms=3000)
        doc = TextDocument("אחת שתיים שלוש ארבע חמש שש שבע")
        engine.seek_and_play(doc, 3)
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        self.assertEqual(self.mci.played[0], "ארבע חמש שש שבע")
        idx = engine.get_current_word_index(doc)
        self.assertGreaterEqual(idx, 3)
        self.assertLess(idx, doc.total_words)
        engine.stop()
        self.assertGreaterEqual(engine.get_last_word_index(), 3)


if __name__ == "__main__":
    unittest.main()
