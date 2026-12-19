"""Which language an image description is spoken in, and how it is worded.

Language rule
- Ctrl+Alt+R on a selection: the language of the text around each image - the nearest text before
  it (it usually introduces the image), else the nearest text after it; when neither has words,
  the dominant language of the whole selection; else English.
- Ctrl+Alt+R / Ctrl+Alt+T with nothing selected, and Ctrl+Alt+T on a selection: the KEYBOARD
  language (the same detection as Ctrl+Alt+T for text).
- Labels and names inside a diagram stay in their original language; the existing mixed-text
  speech pipeline speaks English labels with the English voice inside Hebrew sentences.

How (measured, see the project report): the model writes its summary in English; for Hebrew the
summary is translated with the local translator (Opus-MT, or TranslateGemma when installed) with
every label, quoted text and Hebrew run protected by placeholders. Asking the 4B model to write
Hebrew directly was ignored in 6 of 8 cases. Text images are spoken as written (Ctrl+Alt+R) or
translated into the keyboard language (Ctrl+Alt+T) with numbers, dates, times, phone numbers,
e-mail addresses and links protected, so they always stay exact.
"""

import re
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

from src.translation import detect_text_language

LANG_EN = "en"
LANG_HE = "he"

# translate(text, source, target) -> translated text, or None when no translator is installed
Translate = Callable[[str, str, str], Optional[str]]

WORDS = {
    LANG_EN: {
        "diagram": "Diagram.", "image": "Image.", "text": "Image with text.", "small_image": "Small image.",
        "connections": "Connections:", "leads_to": "{src} leads to {dst}", "labeled": ", labeled {label}",
        "labels": "Image with labels: {labels}", "no_labels": "Image.",
        # Said while the type is not known yet: neutral (the result then starts with its type).
        "describing": "Describing image...", "still_working": "Still working on the image.",
        "skipped": "Image skipped.", "offscreen": "Image off screen, skipped.",
        "several_offscreen": "Some images are off screen and are skipped.",
        "failed": "Image description failed.", "not_installed": "Diagram reading is not installed.",
        "off": "Diagram reading is off. Reading labels only.",
        "labels_not_installed": "Image label reading is not installed.",
        "cant_describe": "Couldn't describe this image.",
    },
    LANG_HE: {
        "diagram": "תרשים.", "image": "תמונה.", "text": "תמונה עם טקסט.", "small_image": "תמונה קטנה.",
        "connections": "חיבורים:", "leads_to": "{src} מוביל אל {dst}", "labeled": ", בתווית {label}",
        "labels": "תמונה עם התוויות: {labels}", "no_labels": "תמונה.",
        "describing": "מתאר תמונה...", "still_working": "עדיין עובד על התמונה.",
        "skipped": "דילגתי על התמונה.", "offscreen": "תמונה מחוץ למסך, דילגתי.",
        "several_offscreen": "כמה תמונות נמצאות מחוץ למסך ולא יוקראו.",
        "failed": "תיאור התמונה נכשל.", "not_installed": "קריאת תרשימים אינה מותקנת.",
        "off": "קריאת תרשימים כבויה. מקריא רק את התוויות.",
        "labels_not_installed": "קריאת תוויות בתמונות אינה מותקנת.",
        "cant_describe": "לא הצלחתי לתאר את התמונה.",
    },
}


def words(language: str) -> dict:
    return WORDS.get(language, WORDS[LANG_EN])


def norm_lang(language: Optional[str]) -> str:
    return LANG_HE if language == LANG_HE else LANG_EN


def dominant_language(text: str, default: str = LANG_EN) -> str:
    return detect_text_language(text or "") or default


def image_languages(parts: Sequence, default: str = LANG_EN) -> List[str]:
    """Description language for every part (only image parts matter): the language of the nearest
    text before the image, else after it, else of the whole selection, else ``default``."""
    from src.clipboard_images import ImagePart, TextPart

    texts = [p.text if isinstance(p, TextPart) else None for p in parts]
    whole = dominant_language(" ".join(t for t in texts if t), default)
    out = []
    for i, p in enumerate(parts):
        if not isinstance(p, ImagePart):
            out.append(whole)
            continue
        before = next((lang for j in range(i - 1, -1, -1) if texts[j] and (lang := detect_text_language(texts[j]))), None)
        after = next((lang for j in range(i + 1, len(texts)) if texts[j] and (lang := detect_text_language(texts[j]))), None)
        out.append(before or after or whole)
    return out


# ---------------------------------------------------------------------- protection
HEB_RUN = re.compile(r"[֐-׿][֐-׿\s'\"?!.,:-]*[֐-׿?]|[֐-׿]")
QUOTED = re.compile(r"\"([^\"]{1,80})\"")
# Things a translation must never change: links, e-mails, phone numbers, dates, times, numbers.
EXACT = re.compile(
    r"https?://\S+|www\.\S+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
    r"|\+?\d[\d\s-]{6,}\d"  # phone numbers
    r"|\d{1,4}[./-]\d{1,2}(?:[./-]\d{2,4})?"  # dates 24.12.2026, 1/1, 2027-01-12
    r"|\d{1,2}:\d{2}(?:\s?[AaPp][Mm])?(?:\s?-\s?\d{1,2}:\d{2}(?:\s?[AaPp][Mm])?)?"  # times and ranges
    r"|\d+(?:[.,]\d+)?"
)
PLACEHOLDER = "X{}X"
PLACEHOLDER_RE = re.compile(r"X\d+X")


def protect(text: str, labels: Iterable[str] = (), protect_hebrew: bool = True,
            protect_exact: bool = True) -> Tuple[str, dict]:
    """Replace labels, quoted text, Hebrew runs and exact tokens by placeholders X1X, X2X ...
    (whole words only), so a translator cannot change them."""
    mapping: dict = {}

    def key_for(value: str) -> str:
        for k, v in mapping.items():
            if v == value:
                return k
        k = PLACEHOLDER.format(len(mapping) + 1)
        mapping[k] = value
        return k

    def outside_placeholders(pattern, fn, s: str) -> str:
        """Substitute only outside placeholders made earlier (the "1" of X1X is not a number)."""
        pieces = PLACEHOLDER_RE.split(s)
        keys = PLACEHOLDER_RE.findall(s)
        out = [pattern.sub(fn, pieces[0])]
        for key, piece in zip(keys, pieces[1:]):
            out += [key, pattern.sub(fn, piece)]
        return "".join(out)

    text = QUOTED.sub(lambda m: key_for(m.group(1).strip()), text or "")
    if protect_exact:
        text = outside_placeholders(EXACT, lambda m: key_for(m.group(0)), text)
    if protect_hebrew:
        text = outside_placeholders(HEB_RUN, lambda m: key_for(m.group(0).strip()), text)
    for lab in sorted({l for l in labels if l and len(l) > 1}, key=len, reverse=True):
        if re.search(r"[֐-׿]", lab) and protect_hebrew:
            continue  # already protected as a Hebrew run
        text = outside_placeholders(re.compile(r"(?<![\w])" + re.escape(lab) + r"(?![\w])"),
                                    lambda m, lab=lab: key_for(lab), text)
    return text, mapping


def restore(text: str, mapping: dict) -> str:
    for key, value in sorted(mapping.items(), key=lambda kv: -len(kv[0])):
        text = re.sub(re.escape(key), lambda m: value, text, flags=re.I)
    return text


def exact_tokens(text: str) -> List[str]:
    return [m.group(0) for m in EXACT.finditer(text or "")]


def tokens_preserved(source: str, translated: str) -> bool:
    """Every number, date, time, phone number, e-mail and link of ``source`` is in ``translated``."""
    return all(tok in (translated or "") for tok in exact_tokens(source))


def translate_protected(text: str, source: str, target: str, translate: Optional[Translate],
                        labels: Iterable[str] = (), protect_hebrew: bool = True) -> str:
    """``text`` in ``target`` (unchanged when no translator or same language). Protected tokens
    come back exactly; if anything exact is lost anyway, the original text is kept."""
    if not text or source == target or translate is None:
        return text
    masked, mapping = protect(text, labels, protect_hebrew=protect_hebrew)
    try:
        out = translate(masked, source, target)
    except Exception:
        out = None
    if not out:
        return text
    out = restore(out, mapping)
    if re.search(r"X\d+X", out) or not tokens_preserved(text, out):
        return text
    return out


# ---------------------------------------------------------------------- wording
MAX_DIAGRAM_SUMMARY_SENTENCES = 2  # the connections that follow carry the structure
SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"'(\u0590-\u05FF])")
# '"התחלה" (Start)': an English gloss after a Hebrew label, redundant in a Hebrew description
HEBREW_GLOSS = re.compile(r"((?:\"[^\"]*[\u0590-\u05FF][^\"]*\")|[\u0590-\u05FF][\u0590-\u05FF ?!]*)\s*\([A-Za-z][A-Za-z ,'-]*\??\)")


def sentences(text: str) -> List[str]:
    return [x for x in SENTENCE_SPLIT.split((text or "").strip()) if x.strip()]


def translate_sentences(text: str, source: str, target: str, translate: Optional[Translate],
                        labels: Iterable[str] = ()) -> str:
    """Sentence by sentence, so one sentence the translator mangles stays in the source language
    instead of the whole summary."""
    if not text or source == target or translate is None:
        return text
    labels = list(labels)
    return " ".join(translate_protected(x, source, target, translate, labels=labels) for x in sentences(text))


def _sentence(text: str) -> str:
    text = (text or "").strip()
    return text if not text or text[-1] in ".!?:" else text + "."


def connections_text(connections: List[Tuple[str, str, str]], language: str) -> str:
    w = words(language)
    out = []
    for src, dst, label in connections:
        phrase = w["leads_to"].format(src=src, dst=dst)
        if label:
            phrase += w["labeled"].format(label=label)
        out.append(_sentence(phrase))
    return " ".join(out)


def localize(desc, language: str, translate: Optional[Translate] = None, translate_text: bool = False) -> str:
    """Spoken text for an EngineDescription in ``language``.

    - diagram: "Diagram." + summary (translated, labels protected) + the connections in a
      sentence template of that language, labels as written;
    - image (photo): "Image." + summary (translated);
    - text: "Image with text." + the transcription AS WRITTEN (Ctrl+Alt+R) or translated into
      ``language`` when ``translate_text`` (Ctrl+Alt+T), numbers/dates/links exact; plus the
      optional one-sentence note about a picture."""
    language = norm_lang(language)
    w = words(language)
    if desc.kind == "text":
        lines = [l for l in desc.text_lines if l.strip()]
        if translate_text and lines:  # line by line: keeps the flyer's structure
            src = dominant_language("\n".join(lines))
            lines = [translate_protected(l, dominant_language(l, src), language, translate, protect_hebrew=False)
                     for l in lines]
        body = "\n".join(lines)
        visual = translate_sentences(desc.visual, LANG_EN, language, translate) if desc.visual else ""
        return "\n".join(x for x in (w["text"], body, _sentence(visual) if visual else "") if x)
    labels = [x for c in desc.connections for x in c]
    summary = desc.summary
    if desc.connections:
        summary = " ".join(sentences(summary)[:MAX_DIAGRAM_SUMMARY_SENTENCES])
    if language == LANG_HE:
        summary = HEBREW_GLOSS.sub(lambda m: m.group(1), summary)
    summary = translate_sentences(summary, LANG_EN, language, translate, labels=labels)
    head = w["diagram"] if desc.kind == "diagram" else (
        w["small_image"] if getattr(desc, "small", False) else w["image"])  # a thumbnail: said so
    parts = [head, _sentence(summary) if summary else ""]
    if desc.connections:
        parts.append(w["connections"] + " " + connections_text(desc.connections, language))
    elif desc.details:
        parts.append(_sentence(translate_sentences(desc.details, LANG_EN, language, translate, labels=labels)))
    return " ".join(p for p in parts if p)


def labels_readout(labels: List[str], language: str) -> str:
    w = words(language)
    if not labels:
        return w["no_labels"]
    body = ", ".join(labels)
    body = re.sub(r"[.!]+$", "", body)
    return w["labels"].format(labels=body) + ("" if body.endswith("?") else ".")
