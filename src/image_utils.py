"""Small, dependency-free helpers for images found in a selection or on the clipboard.

- sniff the format and read the pixel size from the file header (PNG, JPEG, GIF, BMP, WebP),
  without decoding the image;
- turn a clipboard CF_DIB / CF_DIBV5 block into a regular .bmp file;
- prepare an image for the online description (PNG/JPEG/GIF/WebP, long edge at most
  MAX_LONG_EDGE px). Pillow is used for that when it is installed (the installer adds it together
  with the optional online component); without Pillow, already-small images are sent as they are
  and a BMP is converted to PNG by a tiny pure-Python encoder.

Nothing here touches the network or the disk.
"""

import hashlib
import io
import logging
import struct
import zlib
from dataclasses import dataclass
from typing import Optional, Tuple

MAX_LONG_EDGE = 1568  # px, recommended maximum for the vision model (larger images are downscaled)
MIN_EDGE = 64  # images smaller than 64x64 (icons, bullets, spacers) are skipped

MEDIA_TYPES = {"png": "image/png", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp"}
UPLOADABLE = {"png", "jpeg", "gif", "webp"}


@dataclass
class ImageData:
    """One image of a selection, kept in memory only."""

    data: bytes
    fmt: str  # png / jpeg / gif / bmp / webp / emf / wmf / unknown
    width: int = 0
    height: int = 0
    source: str = ""  # html-file / data-uri / rtf / clipboard
    alt: str = ""

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    @property
    def too_small(self) -> bool:
        """Icons, bullets and spacers: either known edge under MIN_EDGE px."""
        return 0 < self.width < MIN_EDGE or 0 < self.height < MIN_EDGE


def sniff_format(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8"):
        return "jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data.startswith(b"BM"):
        return "bmp"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[40:44] == b" EMF":
        return "emf"
    return "unknown"


def image_size(data: bytes, fmt: str = "") -> Tuple[int, int]:
    """(width, height) from the header, or (0, 0) if unknown."""
    fmt = fmt or sniff_format(data)
    try:
        if fmt == "png" and len(data) >= 24:
            return struct.unpack(">II", data[16:24])
        if fmt == "gif" and len(data) >= 10:
            return struct.unpack("<HH", data[6:10])
        if fmt == "bmp" and len(data) >= 26:
            w, h = struct.unpack("<ii", data[18:26])
            return abs(w), abs(h)
        if fmt == "jpeg":
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                seg_len = struct.unpack(">H", data[i + 2 : i + 4])[0]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                    return w, h
                i += 2 + seg_len
        if fmt == "webp" and len(data) >= 30:
            chunk = data[12:16]
            if chunk == b"VP8X":
                w = 1 + int.from_bytes(data[24:27], "little")
                h = 1 + int.from_bytes(data[27:30], "little")
                return w, h
            if chunk == b"VP8 ":
                w, h = struct.unpack("<HH", data[26:30])
                return w & 0x3FFF, h & 0x3FFF
            if chunk == b"VP8L":
                b = int.from_bytes(data[21:25], "little")
                return (b & 0x3FFF) + 1, ((b >> 14) & 0x3FFF) + 1
    except Exception:
        pass
    return 0, 0


def make_image(data: bytes, source: str, alt: str = "") -> ImageData:
    fmt = sniff_format(data)
    w, h = image_size(data, fmt)
    return ImageData(data=data, fmt=fmt, width=w, height=h, source=source, alt=alt)


def dib_to_bmp(dib: bytes) -> Optional[bytes]:
    """A clipboard CF_DIB / CF_DIBV5 block (BITMAPINFOHEADER/V5 + optional masks/palette + pixels)
    prefixed with a BITMAPFILEHEADER, i.e. the bytes of a .bmp file."""
    if len(dib) < 40:
        return None
    header_size, _, _, _, bpp, compression = struct.unpack("<IiiHHI", dib[:20])
    if header_size < 40 or header_size > len(dib):
        return None
    clr_used = struct.unpack("<I", dib[32:36])[0]
    masks = 12 if (compression == 3 and header_size == 40) else 0  # BI_BITFIELDS with a v1 header
    palette = (clr_used or (1 << bpp if bpp <= 8 else 0)) * 4
    offset = 14 + header_size + masks + palette
    return b"BM" + struct.pack("<IHHI", 14 + len(dib), 0, 0, offset) + dib


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)


def bmp_to_png(bmp: bytes) -> Optional[bytes]:
    """Pure-Python conversion of an uncompressed 24/32-bit BMP to PNG (no scaling)."""
    try:
        offset = struct.unpack("<I", bmp[10:14])[0]
        header_size, w, h, _, bpp, compression = struct.unpack("<IiiHHI", bmp[14:34])
        if bpp not in (24, 32) or compression not in (0, 3) or w <= 0 or h == 0:
            return None
        top_down = h < 0
        h = abs(h)
        stride = ((w * bpp + 31) // 32) * 4
        step = bpp // 8
        rows = []
        for y in range(h):
            src_y = y if top_down else h - 1 - y
            row = bmp[offset + src_y * stride : offset + src_y * stride + w * step]
            rgb = bytearray(w * 3)
            rgb[0::3] = row[2::step]
            rgb[1::3] = row[1::step]
            rgb[2::3] = row[0::step]
            rows.append(b"\x00" + bytes(rgb))
        raw = zlib.compress(b"".join(rows), 6)
        ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", raw) + _png_chunk(b"IEND", b"")
    except Exception as e:
        logging.debug(f"BMP to PNG conversion failed: {e!r}")
        return None


def _scaled(w: int, h: int, max_edge: int) -> Tuple[int, int]:
    scale = max_edge / float(max(w, h))
    return max(1, round(w * scale)), max(1, round(h * scale))


def prepare_for_upload(img: ImageData, max_edge: int = MAX_LONG_EDGE,
                       upscale_below: int = 0) -> Optional[Tuple[str, bytes]]:
    """(media_type, bytes) ready for the description model, or None if the image cannot be
    converted (for example EMF vector pictures). Pictures whose long edge is under
    ``upscale_below`` are enlarged to ``max_edge``: the vision model reads a 250 px thumbnail
    far better enlarged (measured: Hebrew labels and flyer text right instead of invented)."""
    try:
        from PIL import Image  # optional; installed together with the online component
    except Exception:
        Image = None
    if Image is not None and img.fmt in UPLOADABLE | {"bmp"}:
        try:
            with Image.open(io.BytesIO(img.data)) as im:
                im.load()
                w, h = im.size
                small = 0 < max(w, h) < upscale_below
                if img.fmt in UPLOADABLE and max(w, h) <= max_edge and not small:
                    return MEDIA_TYPES[img.fmt], img.data
                if max(w, h) > max_edge or small:
                    k = max_edge / max(w, h)
                    im = im.resize((max(1, round(w * k)), max(1, round(h * k))), Image.LANCZOS)
                if im.mode not in ("RGB", "RGBA", "L", "LA"):
                    im = im.convert("RGBA" if "A" in im.mode or im.mode == "P" else "RGB")
                out = io.BytesIO()
                im.save(out, format="PNG", optimize=True)
                return "image/png", out.getvalue()
        except Exception as e:
            logging.warning(f"Image could not be prepared with Pillow: {e!r}")
    # Without Pillow: send small enough images as they are; the service downsizes larger ones.
    if img.fmt in UPLOADABLE:
        return MEDIA_TYPES[img.fmt], img.data
    if img.fmt == "bmp":
        png = bmp_to_png(img.data)
        if png:
            return "image/png", png
    return None
