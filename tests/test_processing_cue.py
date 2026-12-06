import os
import tempfile
import threading
import time
import unittest
import wave

from src.processing_cue import CUE_AMPLITUDE, ProcessingCue, build_cue_wav


class FakePlayer:
    def __init__(self, fail=False):
        self.fail = fail
        self.plays = 0
        self.stops = 0
        self.playing = False
        self.lock = threading.Lock()

    def play_loop(self):
        if self.fail:
            raise RuntimeError("no audio device")
        with self.lock:
            self.plays += 1
            self.playing = True

    def stop(self):
        with self.lock:
            self.stops += 1
            self.playing = False


class TestProcessingCue(unittest.TestCase):
    def test_start_and_stop_immediate(self):
        p = FakePlayer()
        cue = ProcessingCue(player=p, grace_seconds=0)
        owner = object()
        cue.start(owner)
        self.assertTrue(p.playing)
        self.assertTrue(cue.is_playing())
        cue.stop(owner)
        self.assertFalse(p.playing)
        self.assertFalse(cue.is_playing())

    def test_start_is_idempotent_for_same_owner(self):
        p = FakePlayer()
        cue = ProcessingCue(player=p, grace_seconds=0)
        owner = object()
        cue.start(owner)
        cue.start(owner)
        self.assertEqual(p.plays, 1)
        cue.stop()

    def test_grace_period_avoids_blip_when_stopped_early(self):
        p = FakePlayer()
        cue = ProcessingCue(player=p, grace_seconds=0.15)
        owner = object()
        cue.start(owner)
        self.assertTrue(cue.is_pending_or_playing())
        cue.stop(owner)  # speech started quickly
        time.sleep(0.25)
        self.assertEqual(p.plays, 0)
        self.assertFalse(cue.is_pending_or_playing())

    def test_grace_period_then_plays(self):
        p = FakePlayer()
        cue = ProcessingCue(player=p, grace_seconds=0.05)
        owner = object()
        cue.start(owner)
        time.sleep(0.2)
        self.assertTrue(p.playing)
        cue.stop(owner)
        self.assertFalse(p.playing)

    def test_stale_owner_cannot_stop_new_owner(self):
        p = FakePlayer()
        cue = ProcessingCue(player=p, grace_seconds=0)
        old, new = object(), object()
        cue.start(old)
        cue.start(new)  # new read takes over
        cue.stop(old)  # old read's cleanup runs late
        self.assertTrue(p.playing)
        cue.stop(new)
        self.assertFalse(p.playing)

    def test_force_stop_always_stops(self):
        p = FakePlayer()
        cue = ProcessingCue(player=p, grace_seconds=0)
        cue.start(object())
        cue.stop()  # user cancel
        self.assertFalse(p.playing)
        self.assertFalse(cue.is_pending_or_playing())

    def test_pending_timer_from_stale_owner_does_not_play(self):
        p = FakePlayer()
        cue = ProcessingCue(player=p, grace_seconds=0.05)
        cue.start(object())
        cue.stop()
        time.sleep(0.15)
        self.assertEqual(p.plays, 0)

    def test_player_failure_never_raises(self):
        cue = ProcessingCue(player=FakePlayer(fail=True), grace_seconds=0)
        cue.start(object())
        self.assertFalse(cue.is_playing())
        cue.stop()

    def test_disabled(self):
        p = FakePlayer()
        cue = ProcessingCue(player=p, grace_seconds=0, enabled=False)
        cue.start(object())
        self.assertEqual(p.plays, 0)

    def test_cue_wav_is_soft_and_mostly_silent(self):
        path = os.path.join(tempfile.mkdtemp(), "cue.wav")
        build_cue_wav(path)
        with wave.open(path, "rb") as w:
            self.assertEqual(w.getnchannels(), 1)
            data = w.readframes(w.getnframes())
        samples = [int.from_bytes(data[i : i + 2], "little", signed=True) for i in range(0, len(data), 2)]
        peak = max(abs(s) for s in samples)
        self.assertLessEqual(peak, 32767 * CUE_AMPLITUDE + 1)
        self.assertGreater(peak, 0)
        silent = sum(1 for s in samples if s == 0)
        self.assertGreater(silent / len(samples), 0.85)
        self.assertEqual(samples[0], 0)  # starts at zero: no click
        os.remove(path)


if __name__ == "__main__":
    unittest.main()
