"""Puts images captured from the SCREEN (src/screen_images.py) into a selection's reading order.

- When the copy came with HTML image parts (web pages, Teams, Outlook), parts without bytes
  (``remote`` http(s)/blob images, ``missing`` files) are matched to the on-screen image elements of
  the selection: by alt text = UIA Name first, then in order. When the counts of image parts and
  on-screen images are equal, they are simply paired by position.
- When the copy had no image data at all (PDF viewers, most apps), the UIA selection text marks every
  image with U+FFFC; the words before each marker are found in the copied text to split it there.
  If they can't be found, the image goes where the previous one went (order is always kept).
- An image that is in the selection but can't be captured (scrolled away, covered by another window
  that PrintWindow can't see through, too small) becomes ``ImagePart(None, reason="offscreen")`` and
  is announced as "Image off screen, skipped.".
"""

import re
from contextlib import nullcontext
from typing import Callable, ContextManager, List, Optional, Tuple

from src.clipboard_images import ImagePart, Part, TextPart, apply_caps
from src.image_diagnostics import REASON_BLOCKED, REASON_CAPTURE_FAILED, REASON_NOT_IN_UIA, REASON_OFFSCREEN
from src.image_utils import MIN_EDGE, make_image
from src.screen_images import OBJECT_REPLACEMENT, ScreenImage, SelectionImages

UNRESOLVED_REASONS = ("remote", "missing")
SOURCE_SCREEN = "screen"
ANCHOR_WORDS = 6

# Apps whose selections often contain images that the copy doesn't carry (looked up on screen even
# when the copy had no image parts). Elsewhere (Notepad, editors) Ctrl+Alt+R doesn't pay for a lookup.
IMAGE_HOST_PROCESSES = {
    "chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "iexplore",
    "ms-teams", "teams", "msedgewebview2",
    "acrord32", "acrobat", "sumatrapdf", "foxitpdfreader", "foxitphantompdf", "pdfxedit",
    "winword", "outlook", "olk", "powerpnt", "onenote", "excel",
}


def is_image_host(process_name: str) -> bool:
    p = (process_name or "").lower()
    if p.endswith(".exe"):
        p = p[:-4]
    return p in IMAGE_HOST_PROCESSES


def has_unresolved(parts: Optional[List[Part]]) -> bool:
    return bool(parts) and any(isinstance(p, ImagePart) and p.image is None and p.reason in UNRESOLVED_REASONS
                               for p in parts)


def _norm(s: str) -> str:
    return " ".join((s or "").split())


def _captured_part(img: ScreenImage, alt: str, capture: Callable[[ScreenImage], Optional[bytes]],
                   reason: str = "") -> ImagePart:
    data = capture(img)
    if not data:
        tiny = min(img.rect[2] - img.rect[0], img.rect[3] - img.rect[1]) < MIN_EDGE
        detail = (REASON_OFFSCREEN if img.offscreen else
                  REASON_BLOCKED if reason == "remote" and tiny else  # only its alt text box is shown
                  REASON_CAPTURE_FAILED)
        return ImagePart(None, alt or img.name, "offscreen", detail)
    return ImagePart(make_image(data, SOURCE_SCREEN, alt or img.name), alt or img.name)


def _pair(parts_imgs: List[ImagePart], screen: List[ScreenImage]) -> List[Optional[ScreenImage]]:
    """For each image part, the on-screen image that shows it (or None)."""
    if len(parts_imgs) == len(screen):
        return list(screen)
    result: List[Optional[ScreenImage]] = [None] * len(parts_imgs)
    free = list(screen)
    for i, p in enumerate(parts_imgs):  # alt text == UIA Name
        alt = _norm(p.alt).lower()
        if not alt:
            continue
        for s in free:
            if _norm(s.name).lower() == alt:
                result[i] = s
                free.remove(s)
                break
    for i, p in enumerate(parts_imgs):  # the rest, in order (only parts without bytes need one)
        if result[i] is None and p.image is None and p.reason in UNRESOLVED_REASONS and free:
            result[i] = free.pop(0)
    return result


def split_at_markers(text: str, uia_text: str, count: int) -> List[str]:
    """``count + 1`` pieces of ``text`` (normalized whitespace) split where the UIA selection text
    has its U+FFFC image markers."""
    clip = _norm(text)
    segments = uia_text.split(OBJECT_REPLACEMENT)
    if len(segments) - 1 != count:
        return [clip] + [""] * count  # can't place them: images after the text, in order
    pieces, cursor = [], 0
    low = clip.lower()
    for k in range(count):
        words = _norm(segments[k]).split()
        pos = cursor
        if words:
            for n in range(min(ANCHOR_WORDS, len(words)), 0, -1):
                anchor = " ".join(words[-n:]).lower()
                found = low.find(anchor, cursor)
                if found >= 0:
                    pos = found + len(anchor)
                    break
        pieces.append(clip[cursor:pos])
        cursor = pos
    pieces.append(clip[cursor:])
    return pieces


def _neighbour_text(parts: List[Part], i: int) -> Tuple[str, str]:
    """Text of the parts right before and right after part ``i`` ("" when that is not text)."""
    before = parts[i - 1].text if i > 0 and isinstance(parts[i - 1], TextPart) else ""
    after = parts[i + 1].text if i + 1 < len(parts) and isinstance(parts[i + 1], TextPart) else ""
    return before, after


def merge_screen_images(text: str, parts: Optional[List[Part]], found: SelectionImages,
                        capture: Callable[[ScreenImage], Optional[bytes]],
                        between: Optional[Callable[[str, str], Optional[ScreenImage]]] = None,
                        capturing: Optional[Callable[[], ContextManager]] = None) -> Optional[List[Part]]:
    """The selection's parts with on-screen images filled in, or ``parts`` unchanged when the
    screen offers nothing new. Never raises for odd inputs.

    Two phases: every image is LOCATED first (accessibility elements; ``between(before, after)``
    for images the tree doesn't list, e.g. an empty alt text, found between their neighbouring
    texts), then all are CAPTURED inside ``capturing()`` (which hides the selection highlight that
    browsers paint over selected pictures, and restores it afterwards)."""
    screen = list(found.images)
    plan: List[Tuple[str, object]] = []  # ("part", Part) | ("capture", (ScreenImage, alt)) | ("missing", alt)
    if parts:
        image_parts = [p for p in parts if isinstance(p, ImagePart)]
        pairs = _pair(image_parts, screen)
        it = iter(pairs)
        for i, p in enumerate(parts):
            if not isinstance(p, ImagePart):
                plan.append(("part", p))
                continue
            s = next(it)
            if p.image is None and p.reason in UNRESOLVED_REASONS:
                if s is None and between is not None:
                    before, after = _neighbour_text(parts, i)
                    if before.strip() and after.strip():
                        s = between(before, after)
                plan.append(("capture", (s, p.alt, p.reason)) if s is not None else ("missing", p.alt))
            else:
                plan.append(("part", p))  # bytes already there (Word, data: URIs): no capture, no duplicate
    else:
        if not screen:
            return parts
        pieces = split_at_markers(text, found.text, len(screen))
        for k, img in enumerate(screen):
            if pieces[k].strip():
                plan.append(("part", TextPart(pieces[k].strip())))
            plan.append(("capture", (img, "", "")))
        if pieces[-1].strip():
            plan.append(("part", TextPart(pieces[-1].strip())))
    out: List[Part] = []
    with (capturing() if capturing is not None and any(k == "capture" for k, _ in plan) else nullcontext()):
        for kind, value in plan:
            if kind == "part":
                out.append(value)  # type: ignore[arg-type]
            elif kind == "capture":
                img, alt, reason = value  # type: ignore[misc]
                out.append(_captured_part(img, alt, capture, reason))
            else:
                out.append(ImagePart(None, value, "offscreen", REASON_NOT_IN_UIA))  # type: ignore[arg-type]
    return apply_caps(out)  # None when only icons were found: read the plain text
