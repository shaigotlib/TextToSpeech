import unittest

from src.mp3_utils import mp3_duration, parse_frames, trim_mp3_tail

# MPEG-2 Layer III, 48 kbps, 24 kHz, mono, no padding: the edge-tts output format.
# 72 * 48000 / 24000 = 144 bytes per frame, 576 samples = 24 ms per frame.
FRAME_HEADER = bytes([0xFF, 0xF3, 0x64, 0xC4])
FRAME = FRAME_HEADER + b"\x00" * 140


def make_mp3(n_frames: int) -> bytes:
    return FRAME * n_frames


class TestMp3Utils(unittest.TestCase):
    def test_parse_frames(self):
        frames = parse_frames(make_mp3(10))
        self.assertEqual(len(frames), 10)
        self.assertEqual(frames[1][0], 144)
        self.assertAlmostEqual(frames[0][2], 0.024)
        self.assertAlmostEqual(mp3_duration(make_mp3(50)), 1.2)

    def test_trim_tail_keeps_whole_frames(self):
        data = make_mp3(80)  # 1.92s, like an edge-tts single-word clip
        trimmed = trim_mp3_tail(data, 1.0)
        self.assertEqual(len(trimmed) % 144, 0)
        self.assertAlmostEqual(mp3_duration(trimmed), 1.008, places=3)  # 42 frames
        self.assertTrue(data.startswith(trimmed))

    def test_trim_noop_cases(self):
        data = make_mp3(10)
        self.assertEqual(trim_mp3_tail(data, 5.0), data)
        self.assertEqual(trim_mp3_tail(data, 0), data)

    def test_unparseable_data_is_left_untouched(self):
        garbage = b"not an mp3 at all" * 20
        self.assertIsNone(parse_frames(garbage))
        self.assertEqual(trim_mp3_tail(garbage, 0.1), garbage)
        broken = make_mp3(5) + b"\x00\x01\x02\x03" * 40
        self.assertEqual(trim_mp3_tail(broken, 0.05), broken)

    def test_id3_header_skipped(self):
        id3 = b"ID3\x04\x00\x00\x00\x00\x00\x0a" + b"\x00" * 10
        frames = parse_frames(id3 + make_mp3(3))
        self.assertEqual(len(frames), 3)
        self.assertEqual(frames[0][0], 20)


if __name__ == "__main__":
    unittest.main()
