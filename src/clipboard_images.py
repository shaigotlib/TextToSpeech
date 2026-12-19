"""Turns a copied selection into an ordered list of text parts and image parts, so each image
can be described (or labelled) at the exact place where it appears.

Where the image bytes come from (all OFFLINE; nothing is ever downloaded):
- ``HTML Format`` (Word, Outlook, browsers): ``<img src="file:///...">`` temp files that Word and
  Outlook write next to the copy (local drive paths only, never UNC/network paths), and
  ``data:`` URIs. ``http(s)`` images (web pages, Teams) are NOT fetched: they are announced as a
  plain "Image." (with the alt text if the page has one).
- ``Rich Text Format`` ``\\pict`` groups (PNG/JPEG pictures; vector EMF/WMF pictures are only
  announced): used for images whose temp file is missing, and for RTF-only apps.

Caps: at most MAX_IMAGES images per selection are described (later ones are announced only);
images smaller than 64x64 px (icons, bullets) are skipped.
"""

import base64
import binascii
import logging
import os
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import List, Optional, Tuple, Union

from src import image_diagnostics
from src.image_utils import ImageData, make_image

MAX_IMAGES = 5
MAX_IMAGE_FILE_BYTES = 30 * 1024 * 1024

SOURCE_LOCAL_FILE = "html-file"
SOURCE_DATA_URI = "data-uri"
SOURCE_RTF = "rtf"
SOURCE_CLIPBOARD = "clipboard"


@dataclass
class TextPart:
    text: str


@dataclass
class ImagePart:
    """An image at this position. ``image`` is None when its bytes are not available offline
    (remote URL, unreadable file, vector picture) or the per-selection cap was reached: such
    images are only announced ("Image.")."""

    image: Optional[ImageData]
    alt: str = ""
    reason: str = ""  # why there are no bytes: remote / missing / unsupported / cap / offscreen
    detail: str = ""  # diagnostic reason code (src/image_diagnostics.py), never spoken


Part = Union[TextPart, ImagePart]


# ---------------------------------------------------------------------------------------- HTML
def html_fragment(cf_html: bytes) -> str:
    """The copied fragment of a CF_HTML clipboard block (UTF-8 with a Version/StartHTML header)."""
    text = cf_html.decode("utf-8", errors="replace")
    s, e = text.find("<!--StartFragment-->"), text.find("<!--EndFragment-->")
    if s >= 0 and e > s:
        return text[s + len("<!--StartFragment-->") : e]
    m_s, m_e = re.search(r"StartFragment:(\d+)", text), re.search(r"EndFragment:(\d+)", text)
    if m_s and m_e:
        raw = cf_html[int(m_s.group(1)) : int(m_e.group(1))]
        return raw.decode("utf-8", errors="replace")
    return text


class _HtmlSegmenter(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol",
             "table", "blockquote", "pre", "section", "article", "header", "footer", "dt", "dd"}
    SKIP = {"style", "script", "head", "title", "xml", "template", "noscript"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: List[Tuple[str, object]] = []
        self._buf: List[str] = []
        self._skip_depth = 0

    def _flush(self):
        text = " ".join("".join(self._buf).split())
        if text:
            self.parts.append(("text", text))
        self._buf = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self.SKIP:
            self._skip_depth += 1
            return
        if tag in self.BLOCK:
            self._buf.append("\n")
        if tag == "img" and not self._skip_depth:
            a = {k.lower(): (v or "") for k, v in attrs}
            self._flush()
            self.parts.append(("image", a))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() in self.SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self.SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self.BLOCK:
            self._buf.append("\n")

    def handle_data(self, data):
        if not self._skip_depth:
            self._buf.append(data)

    def close(self):
        super().close()
        self._flush()
        return self.parts


def html_parts(cf_html: bytes) -> List[Tuple[str, object]]:
    """[('text', str) | ('image', attrs-dict)] in document order."""
    p = _HtmlSegmenter()
    try:
        p.feed(html_fragment(cf_html))
        return p.close()
    except Exception as e:
        logging.warning(f"HTML clipboard fragment could not be parsed: {e!r}")
        return []


def classify_src(src: str) -> str:
    s = src.strip().lower()
    if s.startswith("data:"):
        return "data"
    if s.startswith("file:"):
        return "file"
    if s.startswith(("http:", "https:", "//")):
        return "remote"
    return "other"


def unquote(text: str) -> str:
    """Percent-decoding (UTF-8) without importing urllib (the app imports no network library)."""
    def repl(m):
        return bytes.fromhex(m.group(0).replace("%", "")).decode("utf-8", errors="replace")
    return re.sub(r"(?:%[0-9A-Fa-f]{2})+", repl, text)


def local_path_from_file_url(src: str) -> Optional[str]:
    """Local drive path of a file:/// URL, or None for network (UNC / host) locations, which are
    never opened because reading them would be a network access."""
    m = re.match(r"(?i)^file:(//([^/]*))?(/.*)?$", src.strip())
    if not m:
        return None
    host, path = (m.group(2) or ""), unquote(m.group(3) or "")
    if host.lower() not in ("", "localhost"):
        return None
    path = path.split("?", 1)[0].split("#", 1)[0]
    if re.match(r"^/[A-Za-z]:[/\\]", path):
        path = path[1:]
    if not re.match(r"^[A-Za-z]:[/\\]", path):
        return None
    return os.path.normpath(path)


def read_local_image(src: str) -> Optional[bytes]:
    path = local_path_from_file_url(src)
    if not path:
        return None
    try:
        if os.path.getsize(path) > MAX_IMAGE_FILE_BYTES:
            return None
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def decode_data_uri(src: str) -> Optional[bytes]:
    m = re.match(r"(?is)^data:([^,]*?),(.*)$", src.strip())
    if not m or ";base64" not in m.group(1).lower():
        return None
    try:
        return base64.b64decode(re.sub(r"\s+", "", unquote(m.group(2))), validate=False)
    except (binascii.Error, ValueError):
        return None


# ----------------------------------------------------------------------------------------- RTF
def _matching_brace(rtf: str, start: int) -> int:
    """Index of the '}' closing the group opened at rtf[start] == '{' (or len(rtf))."""
    depth, i, n = 0, start, len(rtf)
    while i < n:
        c = rtf[i]
        if c == "\\":
            i += 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n


def rtf_pictures(rtf_bytes: bytes) -> List[Tuple[str, Optional[bytes]]]:
    """[(kind, bytes-or-None)] for every picture in document order. kind is png / jpeg for
    usable pictures, or emf / wmf / dib / other (bytes None) for pictures that are only announced.
    The \\nonshppict duplicates Word writes for old readers are ignored."""
    rtf = rtf_bytes.decode("latin-1", errors="replace")
    out: List[Tuple[str, Optional[bytes]]] = []
    i = 0
    while True:
        i = rtf.find("{\\", i)
        if i < 0:
            break
        word = re.match(r"\{\\(\*\\)?([a-z]+)", rtf[i:])
        name = word.group(2) if word else ""
        if name == "nonshppict":
            i = _matching_brace(rtf, i) + 1
            continue
        if name != "pict":
            i += 1
            continue
        end = _matching_brace(rtf, i)
        body = rtf[i + 1 : end]
        # Keep only the pict group's own level: drop nested groups such as {\*\picprop ...}.
        flat, j = [], 0
        while j < len(body):
            if body[j] == "{":
                j = _matching_brace(body, j) + 1
                continue
            flat.append(body[j])
            j += 1
        flat_s = "".join(flat)
        controls = set(re.findall(r"\\([a-z]+)", flat_s))
        kind = ("png" if "pngblip" in controls else "jpeg" if "jpegblip" in controls else
                "emf" if "emfblip" in controls else "wmf" if "wmetafile" in controls else
                "dib" if "dibitmap" in controls else "other")
        data = None
        if kind in ("png", "jpeg") and "bin" not in controls:
            hexdata = re.sub(r"\\[a-z]+-?\d* ?|[^0-9a-fA-F]", "", flat_s)
            try:
                data = binascii.unhexlify(hexdata[: len(hexdata) // 2 * 2])
            except (binascii.Error, ValueError):
                data = None
        out.append((kind, data))
        i = end + 1
    return out


# ------------------------------------------------------------------------------- the selection
def _image_or_none(data: Optional[bytes], source: str, alt: str) -> Optional[ImageData]:
    if not data:
        return None
    img = make_image(data, source, alt)
    return img if img.fmt in ("png", "jpeg", "gif", "bmp", "webp") else None


def _attr_too_small(attrs: dict) -> bool:
    try:
        w, h = int(attrs.get("width", "0") or 0), int(attrs.get("height", "0") or 0)
    except ValueError:
        return False
    return (0 < w < 64) or (0 < h < 64)


def build_parts(plain_text: str, html: Optional[bytes], rtf: Optional[bytes],
                max_images: int = MAX_IMAGES) -> Optional[List[Part]]:
    """Ordered text and image parts of a copied selection, or None when it contains no image
    (the caller then reads the plain text exactly as before)."""
    parts: List[Part] = []
    pictures = rtf_pictures(rtf) if rtf else []
    usable_pictures = [p for p in pictures if p[1]]
    rtf_next = 0
    if html:
        raw = html_parts(html)
        if any(kind == "image" for kind, _ in raw):
            for kind, value in raw:
                if kind == "text":
                    parts.append(TextPart(value))  # type: ignore[arg-type]
                    continue
                attrs = value  # type: ignore[assignment]
                src, alt = attrs.get("src", ""), " ".join(attrs.get("alt", "").split())
                src_kind = classify_src(src)
                if src_kind == "remote":
                    if not _attr_too_small(attrs):
                        parts.append(ImagePart(None, alt, "remote"))
                    else:
                        image_diagnostics.note(image_diagnostics.REASON_TOO_SMALL)
                    continue
                data = (read_local_image(src) if src_kind == "file" else
                        decode_data_uri(src) if src_kind == "data" else None)
                source = SOURCE_LOCAL_FILE if src_kind == "file" else SOURCE_DATA_URI
                if data is None and src_kind == "file" and rtf_next < len(usable_pictures):
                    data, source = usable_pictures[rtf_next][1], SOURCE_RTF
                    rtf_next += 1
                img = _image_or_none(data, source, alt)
                if img is None:
                    if not _attr_too_small(attrs):
                        parts.append(ImagePart(None, alt, "missing" if data is None else "unsupported"))
                    else:
                        image_diagnostics.note(image_diagnostics.REASON_TOO_SMALL)
                    continue
                parts.append(ImagePart(img, alt))
    if not parts and pictures:
        # RTF-only source: the text positions of the pictures are unknown; read them after it.
        if plain_text.strip():
            parts.append(TextPart(plain_text))
        for kind, data in pictures:
            img = _image_or_none(data, SOURCE_RTF, "")
            parts.append(ImagePart(img, "", "" if img else "unsupported"))
    if not any(isinstance(p, ImagePart) for p in parts):
        return None
    return apply_caps(parts, max_images)


def apply_caps(parts: List[Part], max_images: int = MAX_IMAGES) -> Optional[List[Part]]:
    """Drop images under 64x64; keep bytes for the first ``max_images`` images only."""
    out: List[Part] = []
    described = 0
    for p in parts:
        if isinstance(p, ImagePart) and p.image is not None:
            if p.image.too_small:
                image_diagnostics.note(image_diagnostics.REASON_TOO_SMALL)
                continue
            if described >= max_images:
                p = ImagePart(None, p.alt, "cap")
            else:
                described += 1
        out.append(p)
    if not any(isinstance(p, ImagePart) for p in out):
        return None
    return out


def parts_from_clipboard_formats(png: Optional[bytes], dib: Optional[bytes],
                                 html: Optional[bytes]) -> Optional[ImageData]:
    """The image currently on the clipboard (Ctrl+Alt+R/T with nothing selected): PNG first, then DIB/DIBV5, then the
    first local or data: image of an HTML copy (for example "Copy image" in a browser often puts
    both the bitmap and HTML)."""
    from src.image_utils import dib_to_bmp

    if png:
        img = _image_or_none(png, SOURCE_CLIPBOARD, "")
        if img:
            return img
    if dib:
        bmp = dib_to_bmp(dib)
        img = _image_or_none(bmp, SOURCE_CLIPBOARD, "") if bmp else None
        if img:
            return img
    if html:
        for kind, value in html_parts(html):
            if kind != "image":
                continue
            src = value.get("src", "")  # type: ignore[union-attr]
            k = classify_src(src)
            data = read_local_image(src) if k == "file" else decode_data_uri(src) if k == "data" else None
            img = _image_or_none(data, SOURCE_CLIPBOARD, "")
            if img:
                return img
    return None
