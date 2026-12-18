"""Local clip pipeline (Hebrew/bilingual/translated) tests with a fake synthesizer and a
simulated MCI device: no models, no network and no audio output."""

import threading
import time
import unittest

import wave

from src.processing_cue import ProcessingCue
from src.speech_engine import SpeechEngine, SynthResult
from src.text_model import TextDocument

FAKE_RATE = 1000  # "sample rate" of the fake PCM (the payload is the chunk text itself)


def read_clip_text(path):
    """The fake synthesizer stores the chunk text as PCM; the engine appends silence."""
    with wave.open(path, "rb") as w:
        data = w.readframes(w.getnframes())
    try:
        return data.rstrip(b"\x00").decode("utf-8")
    except UnicodeDecodeError:  # real audio (tests that run the real local voices)
        return f"<audio {len(data)} bytes>"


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

    def __init__(self, clip_ms=80, wav_lengths=False):
        self.clip_ms = clip_ms
        self.wav_lengths = wav_lengths  # take each clip's length from its WAV file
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
                length = self.clip_ms
                if self.wav_lengths:
                    with wave.open(path, "rb") as w:
                        length = int(w.getnframes() * 1000 / w.getframerate())
                self.aliases[parts[-1]] = {"path": path, "state": "stopped", "t": 0.0, "pos": 0.0, "len": length}
                return 0
            alias = parts[1]
            a = self.aliases.get(alias)
            if verb == "close":
                self.aliases.pop(alias, None)
                return 0
            if a is None:
                return 263  # MCIERR_INVALID_DEVICE_NAME
            if verb == "play":
                self.played.append(read_clip_text(a["path"]))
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
                    buf.value = str(a["len"])
                elif what == "position":
                    buf.value = str(int(min(a["len"], self._elapsed(a))))
                elif what == "mode":
                    if a["state"] == "playing" and self._elapsed(a) >= a["len"]:
                        a["state"], a["pos"] = "stopped", a["len"]
                    buf.value = a["state"]
            return 0


class FakeSynth:
    """synthesizer(lang, text, rate) -> SynthResult, called on the engine's synthesis worker."""

    def __init__(self, delay=0.0, fail_texts=(), fail_all=False):
        self.delay = delay  # float or callable(text, call_no) -> float
        self.fail_texts = set(fail_texts)
        self.fail_all = fail_all
        self.calls = []  # (lang, text, rate)
        self.lock = threading.Lock()

    def __call__(self, lang, text, rate):
        with self.lock:
            self.calls.append((lang, text, rate))
            n = len(self.calls)
        d = self.delay(text, n) if callable(self.delay) else self.delay
        time.sleep(d)
        if self.fail_all or text in self.fail_texts:
            raise RuntimeError("synthesis failed")
        pcm = text.encode("utf-8")
        if len(pcm) % 2:
            pcm += b"\x00"
        return SynthResult(pcm, FAKE_RATE, [0.0])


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
        engine.speak("שלום לכולם, זו בדיקה.", async_mode=True)
        self.assertTrue(engine.wait_until_done(3))
        self.assertEqual(fallback, [0])
        self.assertFalse(self.player.playing)
        self.assertFalse(engine.is_speaking())

    def test_mid_read_failure_skips_chunk_and_continues(self):
        synth = FakeSynth(delay=0.01, fail_texts={"Ctrl + Alt + R"})
        engine = self.make_engine(synth)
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
        langs = {text: lang for lang, text, _ in synth.calls}
        self.assertEqual(langs["Ctrl + Alt + R"], "en")
        self.assertEqual(langs["Python."], "en")
        self.assertEqual(langs["הקראה מידית: מסמנים טקסט ולוחצים"], "he")
        # One synthesis worker: chunks are synthesized in text order.
        self.assertEqual([t for _, t, _ in synth.calls], self.mci.played)

    def test_prefetch_gives_gapless_handoff(self):
        # Synthesis (40ms) is faster than playback (150ms): after the first clip there must
        # be no stalls, because the next clip is already prepared when the current one ends.
        engine = self.make_engine(FakeSynth(delay=0.04), clip_ms=150, ramp=(2, 2, 2))
        engine.speak("אחת שתיים שלוש ארבע חמש שש שבע שמונה", async_mode=True)
        self.assertTrue(engine.wait_until_done(5))
        self.assertEqual(len(self.mci.played), 4)
        self.assertEqual(engine.last_session_timings.get("stall_count", 0), 0)
        self.assertEqual(self.player.plays, 1)  # cue only before the first chunk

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
        rates = {text: rate for _, text, rate in synth.calls}  # last request per text wins
        self.assertEqual(rates["שבע שמונה"], 4)
        self.assertEqual(rates["חמש שש"], 4)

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


class TestStreamedSession(unittest.TestCase):
    """Open-ended reads used by Ctrl+Alt+T: text is appended while earlier text plays."""

    make_engine = TestNeuralPipeline.make_engine
    wait_for = TestNeuralPipeline.wait_for

    def test_cue_plays_until_text_arrives_then_text_is_read_in_order(self):
        engine = self.make_engine(FakeSynth(delay=0.01), clip_ms=60)
        stream = engine.start_stream()
        self.assertTrue(engine.is_speaking())
        self.assertTrue(self.wait_for(lambda: self.player.playing, 0.5))  # waiting for translation
        self.assertTrue(stream.append("Hello there."))
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        self.assertTrue(stream.append("Second sentence, with more words in it."))
        stream.finish()
        self.assertTrue(engine.wait_until_done(3))
        self.assertEqual(self.mci.played, ["Hello there.", "Second sentence, with more words in it."])
        self.assertFalse(self.player.playing)
        self.assertFalse(engine.is_speaking())
        self.assertIn("first_audio", engine.last_session_timings)

    def test_stream_does_not_end_before_finish(self):
        engine = self.make_engine(FakeSynth(delay=0.0), clip_ms=30)
        stream = engine.start_stream()
        stream.append("שלום.")
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        time.sleep(0.2)
        self.assertTrue(engine.is_speaking())  # still waiting for the rest of the translation
        stream.append("עוד משפט.")
        stream.finish()
        self.assertTrue(engine.wait_until_done(3))
        self.assertEqual(self.mci.played, ["שלום.", "עוד משפט."])

    def test_stop_cancels_stream_and_rejects_more_text(self):
        engine = self.make_engine(FakeSynth(delay=0.01), clip_ms=2000)
        stream = engine.start_stream()
        stream.append("First part.")
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        engine.stop()
        self.assertTrue(stream.cancelled)
        self.assertFalse(stream.append("Too late."))
        self.assertTrue(engine.wait_until_done(2))
        self.assertEqual(self.mci.played, ["First part."])
        self.assertEqual(self.mci.aliases, {})

    def test_pause_and_resume_work_on_streamed_speech(self):
        engine = self.make_engine(FakeSynth(delay=0.0), clip_ms=400)
        stream = engine.start_stream()
        stream.append("One two three.")
        stream.finish()
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        alias = engine._active_alias()
        self.assertTrue(engine.pause())
        self.assertEqual(self.mci.aliases[alias]["state"], "paused")
        self.assertTrue(engine.resume())
        self.assertTrue(engine.wait_until_done(3))

    def _seek_mid_stream(self, first, second, seek_word):
        engine = self.make_engine(FakeSynth(delay=0.0), clip_ms=300)
        stream = engine.start_stream()
        stream.append(first)
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        # Ctrl+Alt+Right/Left while the rest is still being translated:
        self.assertTrue(engine.seek_and_play(TextDocument(stream.text), seek_word))
        self.assertFalse(stream.cancelled)  # the stream continues in the new read
        self.assertTrue(stream.append(second))  # a later translated piece still lands
        stream.finish()
        self.assertTrue(engine.wait_until_done(5))
        return engine, stream

    def test_seek_during_a_streamed_translation_keeps_the_rest(self):
        engine, stream = self._seek_mid_stream("אחת שתיים שלוש ארבע חמש.", "שש שבע שמונה.", 2)
        self.assertEqual(self.mci.played, ["אחת שתיים שלוש ארבע חמש.", "שלוש ארבע חמש.", "שש שבע שמונה."])
        self.assertEqual(stream.text, "אחת שתיים שלוש ארבע חמש. שש שבע שמונה.")
        doc = TextDocument(stream.text)
        self.assertEqual(doc.spans[engine.get_last_word_index()].text, "שש")  # absolute word index

    def test_seek_during_a_streamed_english_translation_keeps_the_rest(self):
        # Translated English is pure English: it must stay in the stream, not switch to SAPI.
        engine, stream = self._seek_mid_stream("One two three four five.", "Six seven eight.", 3)
        self.assertEqual(self.mci.played, ["One two three four five.", "four five.", "Six seven eight."])
        self.assertEqual(TextDocument(stream.text).spans[engine.get_last_word_index()].text, "Six")

    def test_seek_after_the_stream_finished_is_a_normal_seek(self):
        engine = self.make_engine(FakeSynth(delay=0.0), clip_ms=30)
        stream = engine.start_stream()
        stream.append("שלום עולם.")
        stream.finish()
        self.assertTrue(engine.wait_until_done(3))
        self.assertTrue(engine.seek_and_play(TextDocument(stream.text), 1))
        self.assertTrue(engine.wait_until_done(3))
        self.assertEqual(self.mci.played[-1], "עולם.")

    def test_stream_word_indexes_are_absolute(self):
        engine = self.make_engine(FakeSynth(delay=0.0), clip_ms=20)
        stream = engine.start_stream()
        stream.append("Alpha beta gamma.")
        stream.append("Delta epsilon.")
        stream.finish()
        self.assertTrue(engine.wait_until_done(3))
        self.assertEqual(stream.text, "Alpha beta gamma. Delta epsilon.")
        self.assertEqual(TextDocument(stream.text).total_words, 5)
        self.assertEqual(engine.get_last_word_index(), 3)  # last chunk starts at "Delta"


if __name__ == "__main__":
    unittest.main()


class TestTranslateThenNavigate(unittest.TestCase):
    """Ctrl+Alt+T, then Ctrl+Alt+Right while later sentences are still being translated: the
    translation must keep going and its later sentences must still be spoken."""

    make_engine = TestNeuralPipeline.make_engine
    wait_for = TestNeuralPipeline.wait_for

    def test_navigation_mid_translation_does_not_drop_later_sentences(self):
        from unittest import mock

        from src.read_aloud_service import ReadAloudService

        engine = self.make_engine(FakeSynth(delay=0.0), clip_ms=400)
        gate = threading.Event()

        class SlowTranslator:
            def is_installed(self):
                return True

            def translate_stream(self, text, source, target, cancelled=lambda: False):
                yield "אחת שתיים שלוש ארבע."
                gate.wait(5)  # the second sentence is still being translated
                if not cancelled():
                    yield "חמש שש שבע."

        capturer = mock.MagicMock()
        capturer.get_selected_text.return_value = "One two three four. Five six seven."
        capturer.has_speakable_content.return_value = True
        service = ReadAloudService(engine=engine, capturer=capturer, hotkey_mgr=mock.MagicMock(),
                                   feedback_beeps=False, translator=SlowTranslator(),
                                   keyboard_language_fn=lambda: "he", debounce_delay=0.01)
        worker = threading.Thread(target=service.on_translate_pressed, daemon=True)
        worker.start()
        self.assertTrue(self.wait_for(lambda: len(self.mci.played) == 1))
        service._apply_word_navigation(+1)  # Ctrl+Alt+Right, while sentence 2 is pending
        gate.set()
        worker.join(5)
        self.assertTrue(engine.wait_until_done(5))
        self.assertIn("חמש שש שבע.", self.mci.played)
        self.assertEqual(service.get_current_doc().raw_text, "אחת שתיים שלוש ארבע. חמש שש שבע.")
