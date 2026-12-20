"""High-level focused-window description (Ctrl+Alt+D) and strictly grounded verbal Q&A / reading
(Ctrl+Alt+L). Everything runs 100% locally on this computer.

- ``Ctrl+Alt+D`` (``describe_window``): Hybrid description combining UI Automation layout facts
  with the optional local vision model (Qwen3.5-4B from ``diagram-reading``) when installed,
  falling back to a pure UIA overview otherwise. Outputs in the keyboard language with clear
  spatial keywords (left, top, center, right, menu, toolbar, list, paragraphs, images) that the
  user can reference in follow-up ``Ctrl+Alt+L`` requests.
- ``Ctrl+Alt+L`` (``answer_request``): Handles spoken requests strictly against the focused
  window's captured text, UI regions, and visible images — reading specific paragraphs or regions
  verbatim, describing visible images via ``ImageDescriber``, or answering questions grounded
  strictly in the focused window.
"""

import logging
import re
from typing import Callable, List, Optional, Tuple

from src.image_language import LANG_EN, LANG_HE, Translate, norm_lang, translate_sentences
from src.image_utils import make_image, prepare_for_upload
from src.window_inspector import WindowImage, WindowRegion, WindowSnapshot

NOTICE_LISTENING = {
    LANG_EN: "Listening.",
    LANG_HE: "מקשיב.",
}
NOTICE_STOP_LISTENING = {
    LANG_EN: "Stop listening.",
    LANG_HE: "מפסיק להקשיב.",
}
NOTICE_VOICE_NOT_INSTALLED = {
    LANG_EN: "Voice commands are not installed.",
    LANG_HE: "פקודות קוליות אינן מותקנות.",
}
NOTICE_NO_FOCUSED_WINDOW = {
    LANG_EN: "Could not inspect the focused window.",
    LANG_HE: "לא הצלחתי לקרוא את החלון הפעיל.",
}
NOTICE_NO_IMAGES = {
    LANG_EN: "There are no visible images in the focused window.",
    LANG_HE: "אין תמונות גלויות בחלון הפעיל.",
}
NOTICE_NOT_IN_WINDOW = {
    LANG_EN: "That information is not in the focused window.",
    LANG_HE: "המידע הזה אינו נמצא בחלון הפעיל.",
}
NOTICE_NO_OPEN_SUBMENU = {
    LANG_EN: "There is no submenu currently open in the focused window.",
    LANG_HE: "אין תפריט משנה פתוח כרגע בחלון הפעיל.",
}

WINDOW_OVERVIEW_PROMPT = (
    "Describe this focused application window at a high level for a blind listener in 2 to 5 concise "
    "English sentences. Start by naming the application (for example: 'The focused window is Outlook...'). "
    "Describe its main spatial areas using clear, repeatable keywords that the user can ask about later "
    "(such as: on the left, at the top, below it, in the center, on the right, at the bottom, text menu, "
    "icon toolbar, folder list, email list, tabs, paragraphs of text, reading pane, image). "
    "Use the verified UI Automation facts below for exact counts, selected items, and titles; never invent "
    "elements that are not shown.\n\n"
    "Verified UI Automation facts for this focused window:\n{context}"
)

WINDOW_QA_PROMPT = (
    "You are answering a user's spoken request about ONLY the currently focused window shown in the image "
    "and described in the verified UI Automation data below.\n"
    "STRICT RULES:\n"
    "1. Answer ONLY using text, UI controls, images, and visual content present inside this focused window.\n"
    "2. Never use outside knowledge, never guess, and never refer to anything outside this window.\n"
    "3. If the requested information is not present in this focused window, reply ONLY with: "
    "'That information is not in the focused window.'\n"
    "4. Keep the answer clear and concise for speech (no markdown bullets, asterisks, or headings).\n\n"
    "Focused window content:\n{context}\n\n"
    "User request: {question}"
)

# Ordinal matching (English & Hebrew)
_ORDINALS: List[Tuple[str, int]] = [
    (r"\b(?:first|1st|one)\b|ראשונה|ראשון", 1),
    (r"\b(?:second|2nd|two)\b|שנייה|שניה|שני", 2),
    (r"\b(?:third|3rd|three)\b|שלישית|שלישי", 3),
    (r"\b(?:fourth|4th|four)\b|רביעית|רביעי", 4),
    (r"\b(?:fifth|5th|five)\b|חמישית|חמישי", 5),
    (r"\b(?:sixth|6th|six)\b|שישית|שישי", 6),
    (r"\b(?:seventh|7th|seven)\b|שביעית|שביעי", 7),
    (r"\b(?:eighth|8th|eight)\b|שמינית|שמיני", 8),
    (r"\b(?:ninth|9th|nine)\b|תשיעית|תשיעי", 9),
    (r"\b(?:tenth|10th|ten)\b|עשירית|עשירי", 10),
    (r"\b(?:eleventh|11th|eleven)\b", 11),
    (r"\b(?:twelfth|12th|twelve)\b", 12),
    (r"\b(?:thirteenth|13th|thirteen)\b", 13),
    (r"\b(?:fourteenth|14th|fourteen)\b", 14),
    (r"\b(?:fifteenth|15th|fifteen)\b", 15),
    (r"\b(?:sixteenth|16th|sixteen)\b", 16),
    (r"\b(?:seventeenth|17th|seventeen)\b", 17),
    (r"\b(?:eighteenth|18th|eighteen)\b", 18),
    (r"\b(?:nineteenth|19th|nineteen)\b", 19),
    (r"\b(?:twentieth|20th|twenty)\b", 20),
]
_LAST_RE = re.compile(r"\b(?:last|final)\b|אחרונה|אחרון", re.I)
_ALL_RE = re.compile(r"\b(?:all|everything|entire|whole)\b|כל\s+הטקסט|הכל|את\s+כול", re.I)
_PARAGRAPH_RE = re.compile(r"\bparagraphs?\b|פסק(?:ה|אות|ת)", re.I)
_READ_RE = re.compile(
    r"\b(?:read|say|tell\s+me|list|what(?:'s|\s+is)(?:\s+in)?|what\s+are|which(?:\s+is)?|name|give\s+me|show)\b|"
    r"תקריא?|הקרא|קרא|מה\s+יש|מה\s+כתוב|מהו|מהי|מה\s+הוא|מה\s+היא|מהם|מהן|איזה|איזו|אילו|תן\s+לי|תגיד",
    re.I,
)
_MAIN_MENU_RE = re.compile(
    r"\b(?:main|top|application)\s+menu\b|\bmenu\s+bar\b|תפריט\s+(?:ראשי|עליון)|שורת\s+תפריטים",
    re.I,
)
_OPEN_MENU_RE = re.compile(
    r"\b(?:sub\s*-?\s*menus?|secondary\s+menus?|open(?:ed)?\s+menus?|drop\s*-?\s*down(?:\s+menu)?|"
    r"pop\s*-?\s*up(?:\s+menu)?|context\s+menu|flyout)\b|"
    r"\bmenu\s+(?:items?\s+)?that(?:'s|\s+is|\s+are|\s+i)\s+(?:open|opened|presented|shown)\b|"
    r"\b(?:of|in)\s+the\s+(?:file|edit|view|search|format|tools|help|window|insert|encoding|language|settings|macro|run|plugins)\s+menu\b|"
    r"תפריט\s+(?:משנה|פתוח|שפתחתי|הנפתח|שמוצג)|תת\s*-?\s*תפריט",
    re.I,
)
_IMAGE_RE = re.compile(r"\b(?:image|images|picture|pictures|photo|photos|diagram|diagrams|chart|graphic)\b|תמונ(?:ה|ות)|תרשים|תרשימים|צילום|גרף", re.I)
_COUNT_RE = re.compile(r"\bhow\s+many\b|כמה", re.I)

_NUMBER_WORDS = {
    "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20,
    "שני": 2, "שתי": 2, "שניים": 2, "שתיים": 2,
    "שלוש": 3, "שלושה": 3, "שלושת": 3,
    "ארבע": 4, "ארבעה": 4, "ארבעת": 4,
    "חמש": 5, "חמישה": 5, "חמשת": 5,
    "שש": 6, "שישה": 6, "ששת": 6,
    "שבע": 7, "שבעה": 7, "שבעת": 7,
    "שמונה": 8, "שמונת": 8,
    "תשע": 9, "תשעה": 9, "תשעת": 9,
    "עשר": 10, "עשרה": 10, "עשרת": 10,
}
_EN_NUM_ALT = r"\d{1,2}|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty"
_HE_NUM_ALT = (
    r"\d{1,2}|שני|שתי|שניים|שתיים|שלושת|שלושה|שלוש|ארבעת|ארבעה|ארבע|"
    r"חמשת|חמישה|חמש|ששת|שישה|שש|שבעת|שבעה|שבע|שמונת|שמונה|תשעת|תשעה|תשע|עשרת|עשרה|עשר"
)
_EN_SLICE_RE = re.compile(rf"\b(first|top|last|bottom)\s+({_EN_NUM_ALT})\b", re.I)
_HE_SLICE_FIRST_RE = re.compile(rf"(?:^|\s)({_HE_NUM_ALT})\b.{{0,24}}ה?ראשונ(?:י?ים|ות)", re.I)
_HE_SLICE_LAST_RE = re.compile(rf"(?:^|\s)({_HE_NUM_ALT})\b.{{0,24}}ה?אחרונ(?:י?ים|ות)", re.I)

_REGION_KEYWORDS = {
    "popup_menu": (
        r"\b(?:menus?|sub\s*-?\s*menus?|secondary\s+menus?|drop\s*-?\s*downs?|flyouts?)\b",
        r"תפריט", r"תת\s*-?\s*תפריט",
    ),
    "menu": (r"\bmenus?\b", r"תפריט"),
    "toolbar": (r"\b(?:toolbar|icon\s+menu|icons|buttons)\b", r"סרגל\s+כלים", r"סרגל\s+אייקונים", r"אייקונים"),
    "tabs": (r"\btabs?\b", r"לשוני(?:ת|ות)", r"טאבים"),
    "list": (
        r"\b(?:list|files?|file\s+names?|emails?|messages?|inbox|rows?|entries)\b",
        r"רשימ(?:ה|ת)", r"קבצים", r"קובץ", r"מיילים", r"אימיילים", r"הודעות",
    ),
    "tree": (
        r"\b(?:tree|folders?|groups?|side\s*bar|nav(?:igation)?(?:\s+(?:bar|pane|panel|tree))?|left\s+(?:bar|pane|panel))\b",
        r"תיקיות", r"קבוצות", r"סרגל\s+ניווט", r"חלונית\s+ניווט", r"סרגל\s+שמאלי", r"ניווט",
    ),
    "status": (r"\bstatus(?:\s+bar)?\b", r"שורת\s+מצב", r"סטטוס"),
}
_POSITION_KEYWORDS = {
    "left": (r"\bleft\b", r"שמאל"),
    "right": (r"\bright\b", r"ימין"),
    "top": (r"\btop\b", r"למעלה", r"עליון"),
    "bottom": (r"\bbottom\b", r"למטה", r"תחתון"),
    "center": (r"\b(?:center|centre|middle)\b", r"מרכז", r"אמצע"),
}


def _clean_model_text(raw: str) -> str:
    from src.diagram_model import final_answer

    text = final_answer(raw)
    text = re.sub(r"[*_#`]+", "", text)
    lines = [" ".join(l.strip().lstrip("-• ").split()) for l in text.splitlines() if l.strip()]
    return " ".join(lines).strip()


def _parse_count_token(token: str) -> Optional[int]:
    t = token.strip().lower()
    if t.isdigit():
        val = int(t)
        return val if val >= 1 else None
    return _NUMBER_WORDS.get(t)


def _parse_slice(text: str) -> Optional[Tuple[str, int]]:
    """Extract ``('first', N)`` or ``('last', N)`` from requests like 'first 5 file names',
    'top three items', or 'חמשת הקבצים הראשונים'."""
    m = _EN_SLICE_RE.search(text)
    if m:
        n = _parse_count_token(m.group(2))
        if n is not None and n >= 1:
            direction = "first" if m.group(1).lower() in ("first", "top") else "last"
            return direction, n
    m = _HE_SLICE_FIRST_RE.search(text)
    if m:
        n = _parse_count_token(m.group(1))
        if n is not None and n >= 1:
            return "first", n
    m = _HE_SLICE_LAST_RE.search(text)
    if m:
        n = _parse_count_token(m.group(1))
        if n is not None and n >= 1:
            return "last", n
    return None


def _parse_index(text: str) -> Optional[int]:
    """Extract a 1-based index (or -1 for 'last') from an English or Hebrew request."""
    if _LAST_RE.search(text):
        return -1
    m = re.search(r"\b(\d{1,3})(?:st|nd|rd|th)?\b", text, re.I)
    if m:
        val = int(m.group(1))
        if val >= 1:
            return val
    for pat, num in _ORDINALS:
        if re.search(pat, text, re.I):
            return num
    return None


def _matched_positions(text: str) -> List[str]:
    return [pos for pos, pats in _POSITION_KEYWORDS.items() if any(re.search(p, text, re.I) for p in pats)]


def _matched_kinds(text: str) -> List[str]:
    return [kind for kind, pats in _REGION_KEYWORDS.items() if any(re.search(p, text, re.I) for p in pats)]


def _localize_english(text: str, language: str, translate: Optional[Translate]) -> str:
    language = norm_lang(language)
    if language == LANG_EN or not text:
        return text
    return translate_sentences(text, LANG_EN, language, translate)


class WindowAssistant:
    """High-level window describer (Ctrl+Alt+D) and strictly grounded Q&A handler (Ctrl+Alt+L)."""

    def __init__(
        self,
        local_model_getter: Optional[Callable[[], Optional[object]]] = None,
        translate: Optional[Translate] = None,
        image_describer=None,
        screen_capture: Optional[Callable[[object], Optional[bytes]]] = None,
    ):
        self._local_model_getter = local_model_getter
        self.translate = translate
        self._image_describer = image_describer
        self._screen_capture = screen_capture

    def _vision_model(self):
        if self._local_model_getter is not None:
            try:
                return self._local_model_getter()
            except Exception as e:
                logging.debug(f"Local vision model unavailable for window assistant: {e!r}")
                return None
        return None

    # ------------------------------------------------------------------ Ctrl+Alt+D
    def describe_window(
        self,
        snapshot: WindowSnapshot,
        language: str = LANG_EN,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> str:
        """High-level description of ``snapshot`` in ``language`` ('en' or 'he') with clear
        region keywords usable for follow-up Ctrl+Alt+L requests."""
        language = norm_lang(language)
        if not snapshot or not snapshot.has_content():
            return NOTICE_NO_FOCUSED_WINDOW[language]

        english = ""
        model = self._vision_model()
        if model is not None and snapshot.screenshot:
            try:
                img = make_image(snapshot.screenshot, "window")
                if img is not None:
                    gpu = getattr(model, "device", "cpu") == "cuda"
                    edge = 1024 if gpu else 768
                    prep = prepare_for_upload(img, max_edge=edge, upscale_below=0)
                    if prep is not None:
                        prompt = WINDOW_OVERVIEW_PROMPT.format(context=snapshot.summary_context(4500))
                        raw = model.describe_raw(prep[0], prep[1], cancelled=cancelled, prompt=prompt, max_tokens=420)
                        english = _clean_model_text(raw)
            except Exception as e:
                logging.warning(f"Vision window overview failed; falling back to UIA summary: {e!r}")

        if not english:
            english = snapshot.fallback_overview()
        return _localize_english(english, language, self.translate)

    # ------------------------------------------------------------------ Ctrl+Alt+L
    def answer_request(
        self,
        snapshot: WindowSnapshot,
        instruction: str,
        language: str = LANG_EN,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> str:
        """Fulfill a spoken request strictly against ``snapshot`` (focused window only)."""
        language = norm_lang(language)
        if not snapshot or not snapshot.has_content():
            return NOTICE_NO_FOCUSED_WINDOW[language]
        q = (instruction or "").strip()
        if not q:
            return ""

        # 1. Image / picture / diagram description request inside the focused window
        if _IMAGE_RE.search(q) and not _COUNT_RE.search(q):
            img_ans = self._handle_image_request(snapshot, q, language, cancelled)
            if img_ans:
                return img_ans

        # 2. Direct verbatim paragraph reading (e.g. "read the second paragraph", "תקריא את הפסקה הראשונה")
        if _PARAGRAPH_RE.search(q) and not _COUNT_RE.search(q):
            para_ans = self._handle_paragraph_request(snapshot, q, language)
            if para_ans is not None:
                return para_ans

        # 3. Direct "read all text" request (only when not asking for a specific region like "all the menu items")
        if (
            _READ_RE.search(q)
            and _ALL_RE.search(q)
            and snapshot.paragraphs
            and not _matched_kinds(q)
            and not _OPEN_MENU_RE.search(q)
        ):
            return snapshot.full_text

        # 4. Direct region reading (open popup menu, main menu, toolbar, navigation bar, file/email list, tabs, status bar)
        if snapshot.regions and (
            _READ_RE.search(q) or _parse_slice(q) is not None or _parse_index(q) is not None or _OPEN_MENU_RE.search(q)
        ):
            reg_ans = self._handle_region_request(snapshot, q, language)
            if reg_ans is not None:
                return reg_ans

        # 5. Grounded Q&A via local Qwen3.5-4B (strictly scoped to focused window snapshot + screenshot)
        model = self._vision_model()
        if model is not None and snapshot.screenshot:
            try:
                img = make_image(snapshot.screenshot, "window")
                if img is not None:
                    gpu = getattr(model, "device", "cpu") == "cuda"
                    edge = 1024 if gpu else 768
                    prep = prepare_for_upload(img, max_edge=edge, upscale_below=0)
                    if prep is not None:
                        ctx = self._qa_context(snapshot)
                        prompt = WINDOW_QA_PROMPT.format(context=ctx, question=q)
                        raw = model.describe_raw(prep[0], prep[1], cancelled=cancelled, prompt=prompt, max_tokens=500)
                        ans = _clean_model_text(raw)
                        if ans:
                            return _localize_english(ans, language, self.translate)
            except Exception as e:
                logging.warning(f"Vision window Q&A failed; falling back to UIA lookup: {e!r}")

        # 6. Pure UIA grounded fallback (counts, overview, region lookup)
        return self._uia_fallback_answer(snapshot, q, language)

    def _qa_context(self, snapshot: WindowSnapshot) -> str:
        base = snapshot.summary_context(4500)
        if snapshot.paragraphs and len(base) < 7000:
            full = "\n".join(f"[{i}] {p}" for i, p in enumerate(snapshot.paragraphs, 1))
            extra = full[: 7500 - len(base)]
            return f"{base}\n\nFull text in focused window:\n{extra}"
        return base

    def _handle_paragraph_request(self, snapshot: WindowSnapshot, q: str, language: str) -> Optional[str]:
        if not snapshot.paragraphs:
            if snapshot.screenshot and self._vision_model() is not None:
                return None  # custom editor (e.g. non-UIA canvas): let vision model read the screenshot
            return _localize_english("There are no text paragraphs in the focused window.", language, self.translate)
        if _ALL_RE.search(q):
            return snapshot.full_text
        sl = _parse_slice(q)
        if sl is not None:
            direction, count = sl
            chosen = snapshot.paragraphs[:count] if direction == "first" else snapshot.paragraphs[-count:]
            return "\n\n".join(chosen)
        idx = _parse_index(q)
        if idx is None:
            return snapshot.paragraphs[0] if len(snapshot.paragraphs) == 1 else snapshot.full_text
        if idx == -1:
            return snapshot.paragraphs[-1]
        if 1 <= idx <= len(snapshot.paragraphs):
            return snapshot.paragraphs[idx - 1]
        msg = f"There are only {len(snapshot.paragraphs)} paragraphs in the focused window."
        return _localize_english(msg, language, self.translate)

    def _pick_region(self, snapshot: WindowSnapshot, q: str) -> Optional[WindowRegion]:
        kinds = _matched_kinds(q)
        positions = _matched_positions(q)
        q_low = q.lower()
        wants_main_menu = bool(_MAIN_MENU_RE.search(q))
        wants_open_menu = bool(_OPEN_MENU_RE.search(q))
        has_popup = any(r.kind == "popup_menu" and r.items for r in snapshot.regions)
        best: Optional[Tuple[int, int, WindowRegion]] = None
        for r in snapshot.regions:
            score = 0
            if r.kind in kinds:
                score += 3
            if any(p in r.position for p in positions):
                score += 2
            if r.name and r.name.lower() in q_low:
                score += 4
            if r.kind == "popup_menu" and ("popup_menu" in kinds or "menu" in kinds or wants_open_menu) and not wants_main_menu:
                # When a dropdown/context/submenu is open (e.g. Notepad File/Edit menu), prefer it
                # over the top menu bar unless the user explicitly asked for the main menu bar.
                score += 6
            elif r.kind == "menu" and wants_main_menu:
                score += 5
            elif r.kind == "menu" and wants_open_menu and not has_popup:
                # User asked specifically for an opened submenu, not the main bar; do not misread main bar.
                score = 0
            if score > 0:
                if r.items:
                    score += 1
                key = (score, len(r.items))
                if best is None or key > (best[0], best[1]):
                    best = (score, len(r.items), r)
        return best[2] if best is not None else None

    def _handle_region_request(self, snapshot: WindowSnapshot, q: str, language: str) -> Optional[str]:
        reg = self._pick_region(snapshot, q)
        if reg is None:
            return None
        if reg.items:
            sl = _parse_slice(q)
            if sl is not None:
                direction, count = sl
                chosen = reg.items[:count] if direction == "first" else reg.items[-count:]
                return ", ".join(chosen)
            idx = _parse_index(q)
            if idx is not None and not _ALL_RE.search(q):
                if idx == -1:
                    return reg.items[-1]
                if 1 <= idx <= len(reg.items):
                    return reg.items[idx - 1]
                msg = f"There are only {len(reg.items)} visible items in the {reg.label()}."
                return _localize_english(msg, language, self.translate)
            header = f"{reg.label()}: "
            if reg.selected:
                header += f"{reg.selected} is selected. "
            body = ", ".join(reg.items[:25])
            return _localize_english(header, language, self.translate) + " " + body if language == LANG_HE else header + body
        if reg.kind in ("editor", "document") and snapshot.paragraphs:
            return snapshot.full_text
        return None

    def _pick_image(self, snapshot: WindowSnapshot, q: str) -> Optional[WindowImage]:
        if not snapshot.images:
            return None
        idx = _parse_index(q)
        if idx == -1:
            return snapshot.images[-1]
        if idx is not None and 1 <= idx <= len(snapshot.images):
            return snapshot.images[idx - 1]
        positions = _matched_positions(q)
        if positions:
            for im in snapshot.images:
                if any(p in im.position for p in positions):
                    return im
        q_low = q.lower()
        for im in snapshot.images:
            if im.name and any(w in im.name.lower() for w in q_low.split() if len(w) > 2):
                return im
        return snapshot.images[0]

    def _handle_image_request(self, snapshot: WindowSnapshot, q: str, language: str,
                              cancelled: Callable[[], bool]) -> Optional[str]:
        target = self._pick_image(snapshot, q)
        if target is not None and self._image_describer is not None and self._screen_capture is not None:
            data = self._screen_capture(target.screen_image)
            if data:
                img = make_image(data, "window", target.name)
                if img is not None:
                    res = self._image_describer.describe(img, allow_engine=True, cancelled=cancelled, language=language)
                    if res and res.text:
                        return res.text
        # Fallback if UIA didn't expose the picture (e.g. empty alt) but we have the window screenshot + vision model
        if snapshot.screenshot and self._vision_model() is not None:
            return None  # let step 5 ask Qwen3.5-4B on the focused window screenshot
        return NOTICE_NO_IMAGES[language]

    def _uia_fallback_answer(self, snapshot: WindowSnapshot, q: str, language: str) -> str:
        if _COUNT_RE.search(q):
            if _PARAGRAPH_RE.search(q):
                return _localize_english(
                    f"There are {len(snapshot.paragraphs)} paragraphs in the focused window.", language, self.translate
                )
            if _IMAGE_RE.search(q):
                return _localize_english(
                    f"There are {len(snapshot.images)} visible images in the focused window.", language, self.translate
                )
            reg = self._pick_region(snapshot, q)
            if reg is not None and reg.items:
                return _localize_english(
                    f"There are {len(reg.items)} items in the {reg.label()}.", language, self.translate
                )
        reg_ans = self._handle_region_request(snapshot, q, language)
        if reg_ans is not None:
            return reg_ans
        if _OPEN_MENU_RE.search(q) and not any(r.kind == "popup_menu" and r.items for r in snapshot.regions):
            return NOTICE_NO_OPEN_SUBMENU[language]
        return NOTICE_NOT_IN_WINDOW[language]
