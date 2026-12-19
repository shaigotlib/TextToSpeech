"""Diagnostic log lines for every image that could not be read (e-mail, web pages, PDF viewers).

One INFO line per image, e.g.::

    Unreadable image: process=chrome.exe class=Chrome_WidgetWin_1 path=clipboard+screen reason=not_found_in_uia

PRIVACY: only the process name, the window class, the capture path tried and a fixed reason code
are logged - never the selected text, alt text, file names, URLs, window titles (which hold e-mail
subjects) or image data.

Reasons
- blocked_or_not_displayed: a remote picture (http/https) the copy didn't carry and the screen
  didn't show (Outlook's "download pictures" blocking, lazy-loaded web images);
- not_found_in_uia: the window's accessibility tree has no image element for it;
- offscreen: the image is scrolled out of view or covered;
- capture_failed: located, but the screen capture was empty, blank or under 64 px visible;
- too_small: under 64 x 64 (icons, spacers, tracking pixels);
- missing_file / unsupported_format: a local file that isn't there / a format we can't read;
- over_limit: more images than the per-read limit;
- timeout: the description wasn't ready within the time cap.
"""

import logging
import threading
from typing import Iterable, List, Tuple

REASON_BLOCKED = "blocked_or_not_displayed"
REASON_NOT_IN_UIA = "not_found_in_uia"
REASON_OFFSCREEN = "offscreen"
REASON_CAPTURE_FAILED = "capture_failed"
REASON_TOO_SMALL = "too_small"
REASON_MISSING = "missing_file"
REASON_UNSUPPORTED = "unsupported_format"
REASON_OVER_LIMIT = "over_limit"
REASON_TIMEOUT = "timeout"

# ImagePart.reason / detail -> reason code
_PART_REASONS = {
    "remote": REASON_BLOCKED,
    "missing": REASON_MISSING,
    "unsupported": REASON_UNSUPPORTED,
    "cap": REASON_OVER_LIMIT,
    "offscreen": REASON_OFFSCREEN,
}

_pending = threading.local()


def _safe(value: str) -> str:
    """Process names and window classes only; anything odd is cut to a short token."""
    value = "".join(ch for ch in (value or "") if ch.isalnum() or ch in "._-+")
    return value[:60] or "-"


def log_unreadable(process: str, window_class: str, path: str, reason: str) -> None:
    logging.info(f"Unreadable image: process={_safe(process)} class={_safe(window_class)} "
                 f"path={_safe(path)} reason={_safe(reason)}")


def note(reason: str) -> None:
    """Record an image dropped deep in the capture code (no window context there); logged with
    the context by flush()."""
    items = getattr(_pending, "items", None)
    if items is None:
        items = _pending.items = []
    items.append(reason)


def take_notes() -> List[str]:
    items = getattr(_pending, "items", None) or []
    _pending.items = []
    return items


def part_reason(part) -> str:
    detail = getattr(part, "detail", "") or ""
    return detail or _PART_REASONS.get(getattr(part, "reason", ""), getattr(part, "reason", "") or "unknown")


def report(process: str, window_class: str, path: str, parts: Iterable = ()) -> List[Tuple[str, str]]:
    """Log every image of ``parts`` without bytes and every noted drop; returns (path, reason)."""
    from src.clipboard_images import ImagePart

    out = []
    for reason in take_notes():
        out.append((path, reason))
    for p in parts or ():
        if isinstance(p, ImagePart) and p.image is None:
            out.append((path, part_reason(p)))
    for pth, reason in out:
        log_unreadable(process, window_class, pth, reason)
    return out
