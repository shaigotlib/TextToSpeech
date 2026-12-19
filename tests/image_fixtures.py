"""Synthetic images shared by the image tests."""

import struct
import zlib


def png_bytes(width: int, height: int, seed: int = 0) -> bytes:
    """A valid RGB PNG of the given size (content varies with seed so hashes differ)."""
    row = bytes((x * 7 + seed) % 256 for x in range(width * 3))
    raw = b"".join(b"\x00" + row for _ in range(height))

    def chunk(tag, payload):
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def dib_bytes(width: int, height: int) -> bytes:
    """A bottom-up 24-bit CF_DIB block (BITMAPINFOHEADER + pixels)."""
    stride = ((width * 24 + 31) // 32) * 4
    pixels = b"".join(bytes([10, 20, 200] * width).ljust(stride, b"\x00") for _ in range(height))
    header = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(pixels), 2835, 2835, 0, 0)
    return header + pixels


def cf_html(fragment: str) -> bytes:
    body = f"<html><body><!--StartFragment-->{fragment}<!--EndFragment--></body></html>"
    return ("Version:0.9\r\nStartHTML:0000000000\r\nEndHTML:0000000000\r\n" + body).encode("utf-8")


def rtf_with_pictures(*pictures) -> bytes:
    """pictures: (kind, bytes) with kind png/jpeg/emf. Each is written as Word does, followed by a
    \\nonshppict WMF duplicate that must be ignored."""
    groups = []
    for kind, data in pictures:
        blip = {"png": "\\pngblip", "jpeg": "\\jpegblip", "emf": "\\emfblip"}[kind]
        hexdata = data.hex()
        lines = "\r\n".join(hexdata[i : i + 64] for i in range(0, len(hexdata), 64))
        groups.append(
            "{\\*\\shppict{\\pict{\\*\\picprop\\shplid1025{\\sp{\\sn shapeType}{\\sv 75}}}"
            f"\\picw100\\pich100{blip}\r\n{lines}}}}}"
            "{\\nonshppict{\\pict\\picw100\\pich100\\wmetafile8 0100090000}}"
        )
    return ("{\\rtf1\\ansi Before " + " middle ".join(groups) + " after}").encode("latin-1")
