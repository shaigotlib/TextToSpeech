"""Minimal MPEG audio frame utilities used to trim trailing silence from neural TTS clips.

edge-tts clips end with ~0.9-1.1s of silence after the last word. Played back to back, those
tails are what made chunked speech sound choppy. We cut whole MP3 frames after the last word
boundary (plus a small, break-dependent margin). Only the tail is cut: Layer III frames may
borrow bits from *earlier* frames (bit reservoir), never later ones, so tail cuts are safe.
"""

from typing import List, Optional, Tuple

_BITRATES = {
    # (version_is_mpeg1, layer) -> kbps table indexed by bitrate index
    (True, 3): [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
    (False, 3): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160],
}
_SAMPLE_RATES = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def _skip_id3(data: bytes) -> int:
    if len(data) >= 10 and data[:3] == b"ID3":
        size = ((data[6] & 0x7F) << 21) | ((data[7] & 0x7F) << 14) | ((data[8] & 0x7F) << 7) | (data[9] & 0x7F)
        return 10 + size
    return 0


def parse_frames(data: bytes) -> Optional[List[Tuple[int, int, float]]]:
    """Return [(offset, length, duration_seconds)] for each Layer III frame, or None if the
    data is not a clean sequence of frames (caller should then leave the data untouched)."""
    pos = _skip_id3(data)
    frames: List[Tuple[int, int, float]] = []
    n = len(data)
    while pos + 4 <= n:
        b1, b2, b3 = data[pos + 1], data[pos + 2], data[pos + 3]
        if data[pos] != 0xFF or (b1 & 0xE0) != 0xE0:
            return None
        version = (b1 >> 3) & 0x03  # 3=MPEG1, 2=MPEG2, 0=MPEG2.5
        layer_bits = (b1 >> 1) & 0x03
        if version == 1 or layer_bits != 1:  # reserved version, or not Layer III
            return None
        br_idx = (b2 >> 4) & 0x0F
        sr_idx = (b2 >> 2) & 0x03
        padding = (b2 >> 1) & 0x01
        if br_idx in (0, 15) or sr_idx == 3:
            return None
        mpeg1 = version == 3
        bitrate = _BITRATES[(mpeg1, 3)][br_idx] * 1000
        sample_rate = _SAMPLE_RATES[version][sr_idx]
        samples = 1152 if mpeg1 else 576
        length = (144 if mpeg1 else 72) * bitrate // sample_rate + padding
        if length <= 4:
            return None
        frames.append((pos, length, samples / sample_rate))
        pos += length
    if not frames:
        return None
    return frames


def mp3_duration(data: bytes) -> float:
    frames = parse_frames(data)
    if not frames:
        return 0.0
    return sum(f[2] for f in frames)


def trim_mp3_tail(data: bytes, keep_seconds: float) -> bytes:
    """Return data truncated to the frames covering the first `keep_seconds`.
    Returns the original bytes if parsing fails or nothing would be removed."""
    if keep_seconds <= 0:
        return data
    frames = parse_frames(data)
    if not frames:
        return data
    t = 0.0
    for offset, length, dur in frames:
        if t >= keep_seconds:
            return data[:offset]
        t += dur
    return data
