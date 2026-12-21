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
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

from src.image_language import LANG_EN, LANG_HE, Translate, norm_lang, translate_sentences
from src.image_utils import make_image, prepare_for_upload
from src.window_actions import ActionPlan, WindowActionExecutor, is_risky_action
from src.window_inspector import WindowControl, WindowImage, WindowRegion, WindowSnapshot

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
NOTICE_CLARIFY_REQUEST = {
    LANG_EN: "I did not understand your request. Please clarify what you would like me to read, click, select, or write in this window.",
    LANG_HE: "לא הבנתי את הבקשה. אפשר להבהיר מה תרצה שאקרא, אלחץ, אבחר או אכתוב בחלון הזה?",
}
NOTICE_ACTION_CANCELLED = {
    LANG_EN: "Cancelled.",
    LANG_HE: "בוטל.",
}

WINDOW_OVERVIEW_PROMPT = (
    "Describe this focused application window at a high level for a blind listener in 2 to 6 concise "
    "English sentences. Start by naming the application (for example: 'The focused window is Outlook...'). "
    "Describe its main spatial areas using clear, repeatable keywords that the user can ask about later "
    "(such as: on the left, at the top, below it, in the center, on the right, at the bottom, text menu, "
    "icon toolbar, folder list, email list, tabs, paragraphs of text, reading pane, form, image). "
    "If the window contains a form, dialog, or interactive controls, explicitly describe the form fields "
    "and list the clickable buttons and clickable links that exist so the user knows what they can fill in or click. "
    "Use the verified UI Automation facts below for exact counts, selected items, buttons, and titles; never invent "
    "elements that are not shown.\n\n"
    "Verified UI Automation facts for this focused window:\n{context}"
)

WINDOW_QA_PROMPT = (
    "You are answering a user's spoken request about ONLY the currently focused window shown in the image "
    "and described in the verified UI Automation data below.\n"
    "STRICT RULES:\n"
    "1. Answer ONLY using text, UI controls, images, and visual content present inside this focused window.\n"
    "2. Never use outside knowledge, never guess, and never refer to anything outside this window.\n"
    "3. If the user asks to perform an action (click, press, open, select, write/type, replace, or clear) "
    "on one of the numbered Actionable controls listed below, reply ONLY with one command line and nothing else:\n"
    "   ACTION: CLICK #<id>\n"
    "   ACTION: SELECT #<id>\n"
    "   ACTION: WRITE #<id> | <exact text to type>\n"
    "   ACTION: REPLACE #<id> | <exact text to type>\n"
    "   ACTION: CLEAR #<id>\n"
    "   Never claim you cannot click or type when a matching #<id> control is listed.\n"
    "4. If the requested information is not present in this focused window, reply ONLY with: "
    "'That information is not in the focused window.'\n"
    "5. When reading or describing a form or dialog, always mention its fields and the clickable buttons that exist.\n"
    "6. If the user's request is unclear or ambiguous, briefly ask for clarification.\n"
    "7. Keep spoken answers clear and concise (no markdown bullets, asterisks, or headings).\n\n"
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
_FORM_RE = re.compile(r"\b(?:form|dialog|fields?|inputs?|text\s*box(?:es)?)\b|טופס|שדות|תיבות\s+טקסט", re.I)
_BUTTONS_Q_RE = re.compile(r"\bbuttons?\b|כפתור(?:ים)?", re.I)
_LINKS_Q_RE = re.compile(r"\blinks?\b|קישור(?:ים)?", re.I)
_DESCRIBE_RE = re.compile(r"\b(?:describe|explain|summarize|what\s+is\s+in\s+this)\b|תתאר|תאר|הסבר", re.I)

# Confirmation & clarification patterns (English & Hebrew)
_YES_RE = re.compile(r"^\s*(?:yes|yeah|yep|yup|confirm|confirmed|go\s+ahead|do\s+it|ok|okay|sure|proceed|please\s+do)\b|^\s*(?:כן|תאשר|אשר|בצע|תבצע|בסדר|קדימה)\b", re.I)
_NO_RE = re.compile(r"^\s*(?:no|nope|nah|cancel|never\s*mind|abort|don'?t(?:\s+do\s+it)?)\b|^\s*(?:לא|בטל|ביטול|עזוב|אל\s+תבצע)\b", re.I)
_FACTUAL_Q_RE = re.compile(r"\b(?:what|who|where|when|why|how|which|is\s+there|are\s+there|does|do\s+you)\b|מה|מי|איפה|מתי|למה|איך|האם|כמה", re.I)

# Action command patterns (leading verb required so read/describe queries are never hijacked)
_EN_REPLACE_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?replace\s+(?:all\s+)?(?:the\s+)?(?:text\s+)?(?:in\s+(?:the\s+)?(.+?)\s+)?with\s+(.+?)\s*\.?$",
    re.I,
)
_HE_REPLACE_RE = re.compile(
    r"^\s*(?:בבקשה\s+|אפשר\s+)?(?:ת?חליף|החלף|להחליף)\s+(?:בבקשה\s+)?(?:את\s+)?(?:הטקסט\s+)?(?:ב(.+?)\s+)?(?:ב|ל)(.+?)\s*[.?]?$",
    re.I,
)
_EN_CLEAR_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:clear|empty|erase|delete\s+(?:all\s+)?(?:the\s+)?text\s+(?:in|from))\s+(?:the\s+)?(.+?)\s*[.?]?$",
    re.I,
)
_HE_CLEAR_RE = re.compile(
    r"^\s*(?:בבקשה\s+|אפשר\s+)?(?:ת?נקה|נקה|לנקות|ת?מחק\s+את\s+(?:כל\s+)?הטקסט\s+ב)\s*(?:בבקשה\s+)?(?:את\s+)?(.+?)\s*[.?]?$",
    re.I,
)
_EN_WRITE_INTO_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:write|type|enter|insert|put)\s+(.+?)\s+(?:in(?:to)?|inside)\s+(?:the\s+)?(.+?)\s*[.?]?$",
    re.I,
)
_EN_INTO_WRITE_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:in(?:to)?|inside)\s+(?:the\s+)?(.+?),?\s+(?:please\s+)?(?:write|type|enter|insert)\s+(.+?)\s*[.?]?$",
    re.I,
)
_EN_WRITE_MISSING_TEXT_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:write|type|enter|insert)\s+(?:in(?:to)?|inside)\s+(?:the\s+)?(.+?)\s*[.?]?$",
    re.I,
)
_EN_WRITE_HERE_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:write|type|enter|insert)\s+(.+?)\s*[.?]?$",
    re.I,
)
# Hebrew target-first write: "תכתוב בשורה של החיפוש את המילה לומדים ונהנים"
_HE_WRITE_TARGET_FIRST_RE = re.compile(
    r"^\s*(?:בבקשה\s+)?(?:ת?כתוב|לכתוב|הקלד|ת?קליד|להקליד|הכנס|תכניס|להכניס)\s+(?:בבקשה\s+)?"
    r"(?:בתוך\s+|ב)(.+?)\s+(?:את\s+(?:המילה|המילים|הטקסט|המשפט)\s+|את\s+)(.+?)\s*[.?]?$",
    re.I,
)
_HE_WRITE_INTO_RE = re.compile(
    r"^\s*(?:בבקשה\s+)?(?:ת?כתוב|לכתוב|הקלד|ת?קליד|להקליד|הכנס|תכניס|להכניס)\s+(?:בבקשה\s+)?"
    r"(?:את\s+(?:המילה|המילים|הטקסט)\s+)?(.+?)\s+(?:בתוך\s+|ב)(.+?)\s*[.?]?$",
    re.I,
)
_HE_WRITE_MISSING_TEXT_RE = re.compile(
    r"^\s*(?:בבקשה\s+)?(?:ת?כתוב|לכתוב|הקלד|ת?קליד|להקליד)\s+(?:בבקשה\s+)?(?:בתוך\s+|ב)(.+?)\s*[.?]?$",
    re.I,
)
_HE_WRITE_HERE_RE = re.compile(
    r"^\s*(?:בבקשה\s+)?(?:ת?כתוב|לכתוב|הקלד|ת?קליד|להקליד)\s+(?:בבקשה\s+)?(?:את\s+(?:המילה|המילים|הטקסט)\s+)?(.+?)\s*[.?]?$",
    re.I,
)
_EN_OPEN_WITH_FILE_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?open\s+(.+?)\s+(?:with|using)\s+(.+?)\s*[.?]?$",
    re.I,
)
_EN_OPEN_WITH_SELECTED_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?open\s+(?:with|using)\s+(.+?)\s*[.?]?$",
    re.I,
)
_HE_OPEN_WITH_FILE_RE = re.compile(
    r"^\s*(?:בבקשה\s+)?(?:ת?פתח|פתח|לפתוח)\s+(?:בבקשה\s+)?(?:את\s+)?(.+?)\s+(?:עם|באמצעות)\s+(.+?)\s*[.?]?$",
    re.I,
)
_HE_OPEN_WITH_SELECTED_RE = re.compile(
    r"^\s*(?:בבקשה\s+)?(?:ת?פתח|פתח|לפתוח)\s+(?:בבקשה\s+)?(?:עם|באמצעות)\s+(.+?)\s*[.?]?$",
    re.I,
)
_SELECTED_FILE_REF_RE = re.compile(
    r"^\s*(?:this(?:\s+file|\s+item)?|it|the\s+file|the\s+selected(?:\s+file|\s+item)?|selected\s+file|file|"
    r"הקובץ(?:\s+הזה|\s+הנבחר)?|אותו|הפריט(?:\s+הנבחר)?)\s*$",
    re.I,
)
_EN_CLICK_SELECT_RE = re.compile(
    r"^\s*(?:please\s+)?"
    r"(click(?:\s+please)?(?:\s+on)?|press|tap|push|activate|follow|open|select|choose|pick|check|uncheck|toggle)\s+(.+?)\s*[.?]?$",
    re.I,
)
_HE_CLICK_SELECT_RE = re.compile(
    r"^\s*(?:בבקשה\s+)?"
    r"((?:ת?לחץ|לחץ|ללחוץ)(?:\s+בבקשה)?\s+על|(?:ת?פתח|פתח|לפתוח)(?:\s+בבקשה)?|"
    r"(?:ת?בחר|בחר|לבחור)(?:\s+בבקשה)?\s+(?:ב|את\s+)?|(?:ת?סמן|סמן|לסמן)(?:\s+בבקשה)?\s+(?:את\s+)?)\s*(.+?)\s*[.?]?$",
    re.I,
)

# Conversational lead-ins stripped before checking action patterns (English & Hebrew)
_CONVERSATIONAL_LEADIN_RE = re.compile(
    r"^(?:"
    r"(?:so|now|then|please|ok|okay|hey|just|go\s+ahead\s+and)\s+|"
    r"(?:i\s+(?:want|would\s+like)\s+you\s+to|can\s+you|could\s+you|would\s+you|will\s+you)\s+|"
    r"(?:אז|עכשיו|בבקשה|שמע|תראה)\s+|"
    r"(?:אני\s+(?:רוצה|רוצים)\s+ש(?:אתה\s+)?)|"
    r"(?:האם\s+)?(?:אתה\s+יכול|את\s+יכולה|תוכל|תוכלי|אפשר)\s+|"
    r"(?:תיקח|קח)\s+את\s+(?:הפוינטר|העכבר)\s+ו"
    r")+",
    re.I,
)
_MID_ACTION_CLAUSE_RE = re.compile(
    r"(?:^|[\s,])("
    r"(?:ת?לחץ|ללחוץ)(?:\s+בבקשה)?\s+על\s+.+|"
    r"(?:ת?כתוב|לכתוב|הקלד|ת?קליד|להקליד)(?:\s+בבקשה)?\s+(?:ב|בתוך\s+|את\s+).+|"
    r"(?:ת?בחר|לבחור)(?:\s+בבקשה)?\s+(?:ב|את\s+).+|"
    r"(?:ת?פתח|לפתוח)(?:\s+בבקשה)?\s+(?:את\s+).+|"
    r"(?:click(?:\s+please)?(?:\s+on)?|select|type|write)\s+.+"
    r")$",
    re.I,
)
_LLM_ACTION_RE = re.compile(
    r"^\s*ACTION\s*:\s*(CLICK|SELECT|WRITE|REPLACE|CLEAR)\s+#?(\d{1,3})(?:\s*\|\s*(.+))?$",
    re.I,
)
_HEBREW_UI_SYNONYMS = {
    "חיפוש": ("search", "address and search bar", "find"),
    "החיפוש": ("search", "address and search bar", "find"),
    "תרגום": ("translate", "google translate"),
    "התרגום": ("translate", "google translate"),
    "קובץ": ("file",),
    "עריכה": ("edit",),
    "תצוגה": ("view",),
    "עזרה": ("help",),
    "הגדרות": ("settings",),
    "שמירה": ("save",),
    "שמור": ("save",),
    "שמירה בשם": ("save as",),
    "שלח": ("send", "submit"),
    "ביטול": ("cancel",),
    "בטל": ("cancel",),
    "סגור": ("close",),
    "מחק": ("delete",),
    "הורדות": ("downloads",),
    "מסמכים": ("documents",),
    "שולחן עבודה": ("desktop",),
    "בית": ("home",),
    "רענן": ("reload", "refresh"),
    "חזור": ("back",),
    "קדימה": ("forward",),
    "קורסים": ("courses",),
}

_CONTROL_KIND_HINTS: List[Tuple[str, str]] = [
    ("button", r"\bbuttons?\b|כפתור(?:ים)?"),
    ("link", r"\blinks?\b|קישור(?:ים)?|לינק(?:ים)?"),
    ("menu_item", r"\b(?:sub\s*-?\s*menus?|menus?|menu\s+items?|drop\s*-?\s*downs?)\b|תפריט|תת\s*-?\s*תפריט"),
    ("tree_item", r"\b(?:nav(?:igation)?(?:\s+(?:bar|pane|panel|tree))?|left\s+(?:bar|pane)|folders?|tree)\b|סרגל\s+ניווט|חלונית\s+ניווט|ניווט|תיקיי?ה"),
    ("list_item", r"\b(?:list|files?|emails?|messages?)\b|רשימ(?:ה|ת)|קובץ|מייל|הודעה"),
    ("tab", r"\btabs?\b|לשונית|ה?טאב|כרטיסיי?ה"),
    ("checkbox", r"\bcheck\s*box(?:es)?\b|תיבת\s+סימון"),
    ("radio", r"\bradio(?:\s+button)?s?\b|אפשרות"),
    ("combobox", r"\b(?:combo\s*box|drop\s*-?\s*down\s+box|select\s+box)\b|תיבה\s+נפתחת"),
    ("input", r"\b(?:text\s*box|input(?:\s+box|\s+field)?|field|box|search\s+bar|address\s+bar)\b|תיבת\s+טקסט|שורה\s+של\s+החיפוש|תיבת\s+ה?חיפוש|שדה|תיבה"),
    ("editor", r"\b(?:editor|document|notepad|text\s+area|body)\b|עורך|מסמך"),
]
_STRIP_TARGET_NOISE_RE = re.compile(
    r"\b(?:the|a|an|on|in|into|from|to|item|option|control|button|link|tab|menu|submenu|dropdown|box|field|input|bar|pane|panel|editor|document|please|for\s+me)\b|"
    r"שכתוב\s+שם|שנקרא|שורה\s+של|"
    r"(?:^|\s)(?:את|ה|של|בבקשה|ה?כפתור|ה?קישור|ה?לינק|ה?תפריט|ה?טאב|ה?לשונית|ה?כרטיסיי?ה|ה?שדה|תיבת|תיבה|פריט|ה?עורך|ה?מסמך)(?=\s|$)",
    re.I,
)


@dataclass
class ClarificationState:
    """Tracks a follow-up clarification question inside an active Ctrl+Alt+L session."""

    kind: str  # "disambiguate" or "need_text"
    action_kind: str  # "click", "select", "write", "replace", "clear"
    candidates: List[WindowControl] = field(default_factory=list)
    target_control: Optional[WindowControl] = None
    text: str = ""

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
    """High-level window describer (Ctrl+Alt+D) and strictly grounded reading/action/Q&A handler (Ctrl+Alt+L)."""

    def __init__(
        self,
        local_model_getter: Optional[Callable[[], Optional[object]]] = None,
        translate: Optional[Translate] = None,
        image_describer=None,
        screen_capture: Optional[Callable[[object], Optional[bytes]]] = None,
        action_executor: Optional[WindowActionExecutor] = None,
        popup_inspector: Optional[Callable[[int], List[WindowRegion]]] = None,
    ):
        self._local_model_getter = local_model_getter
        self.translate = translate
        self._image_describer = image_describer
        self._screen_capture = screen_capture
        self._action_executor = action_executor
        self._popup_inspector = popup_inspector
        self._pending_action: Optional[ActionPlan] = None
        self._pending_clarification: Optional[ClarificationState] = None

    @property
    def action_executor(self) -> WindowActionExecutor:
        if self._action_executor is None:
            self._action_executor = WindowActionExecutor()
        return self._action_executor

    def reset_session(self) -> None:
        """Clear any pending confirmation or clarification state when listening stops."""
        self._pending_action = None
        self._pending_clarification = None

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

        # 0a. Handle spoken confirmation for a pending risky action (Delete, Send, Submit, Clear, ...)
        if self._pending_action is not None:
            conf_ans = self._handle_pending_confirmation(snapshot, q, language)
            if conf_ans is not None:
                return conf_ans

        # 0b. Handle reply to a previous clarification question (disambiguate candidate or supply text)
        if self._pending_clarification is not None:
            clar_ans = self._handle_pending_clarification(snapshot, q, language)
            if clar_ans is not None:
                return clar_ans

        # 0c. Spoken UI action request (click/select menu item, link, button; write/replace/clear text)
        act_ans = self._handle_action_request(snapshot, q, language)
        if act_ans is not None:
            return act_ans

        # 1. Image / picture / diagram description request inside the focused window
        if _IMAGE_RE.search(q) and not _COUNT_RE.search(q):
            img_ans = self._handle_image_request(snapshot, q, language, cancelled)
            if img_ans:
                return img_ans

        # 1b. Form, clickable button, and clickable link reading requests
        if (_READ_RE.search(q) or _DESCRIBE_RE.search(q) or _FACTUAL_Q_RE.search(q)) and not _COUNT_RE.search(q):
            if _FORM_RE.search(q) or _BUTTONS_Q_RE.search(q) or _LINKS_Q_RE.search(q):
                form_ans = self._handle_form_or_controls_request(snapshot, q, language)
                if form_ans is not None:
                    return form_ans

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

        # 5. Grounded Q&A (and conversational ACTION fallback) via local Qwen3.5-4B
        model = self._vision_model()
        if model is not None and snapshot.screenshot:
            try:
                img = make_image(snapshot.screenshot, "window")
                if img is not None:
                    gpu = getattr(model, "device", "cpu") == "cuda"
                    edge = 1024 if gpu else 768
                    prep = prepare_for_upload(img, max_edge=edge, upscale_below=0)
                    if prep is not None:
                        action_controls = self._all_controls(snapshot)[:60]
                        ctx = self._qa_context(snapshot, action_controls)
                        prompt = WINDOW_QA_PROMPT.format(context=ctx, question=q)
                        raw = model.describe_raw(prep[0], prep[1], cancelled=cancelled, prompt=prompt, max_tokens=500)
                        ans = _clean_model_text(raw)
                        if ans:
                            llm_act = self._try_execute_llm_action(snapshot, ans, action_controls, language)
                            if llm_act is not None:
                                return llm_act
                            return _localize_english(ans, language, self.translate)
            except Exception as e:
                logging.warning(f"Vision window Q&A failed; falling back to UIA lookup: {e!r}")

        # 6. Pure UIA grounded fallback (counts, region lookup, or request clarification)
        return self._uia_fallback_answer(snapshot, q, language)

    def _qa_context(self, snapshot: WindowSnapshot, action_controls: Optional[List[WindowControl]] = None) -> str:
        base = snapshot.summary_context(4000)
        parts = [base]
        if action_controls:
            ctrl_lines = ["Actionable controls (use ID in ACTION commands):"]
            for i, c in enumerate(action_controls, 1):
                cont = f" in {c.container}" if c.container else ""
                ctrl_lines.append(f"  #{i} [{c.kind}{cont}] {c.name}")
            parts.append("\n".join(ctrl_lines))
        joined = "\n\n".join(parts)
        if snapshot.paragraphs and len(joined) < 7000:
            full = "\n".join(f"[{i}] {p}" for i, p in enumerate(snapshot.paragraphs, 1))
            extra = full[: 7500 - len(joined)]
            joined = f"{joined}\n\nFull text in focused window:\n{extra}"
        return joined

    def _try_execute_llm_action(
        self,
        snapshot: WindowSnapshot,
        ans: str,
        action_controls: List[WindowControl],
        language: str,
    ) -> Optional[str]:
        m = _LLM_ACTION_RE.match(ans.strip())
        if not m:
            return None
        verb = m.group(1).lower()
        idx = int(m.group(2))
        text = (m.group(3) or "").strip()
        if idx < 1 or idx > len(action_controls):
            return None
        ctrl = action_controls[idx - 1]
        plan = ActionPlan(kind=verb, control=ctrl, target_label=ctrl.name, text=text)
        logging.info(f"LLM structured action resolved: {verb} #{idx} ({ctrl.kind} {ctrl.name!r})")
        return self._execute_or_confirm(snapshot, plan, language)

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
        if _FACTUAL_Q_RE.search(q):
            return NOTICE_NOT_IN_WINDOW[language]
        return NOTICE_CLARIFY_REQUEST[language]

    # ------------------------------------------------------------------ form & clickable controls reading
    def _handle_form_or_controls_request(self, snapshot: WindowSnapshot, q: str, language: str) -> Optional[str]:
        """Read form fields AND clickable buttons (or list buttons/links specifically)."""
        wants_form = bool(_FORM_RE.search(q))
        wants_buttons = bool(_BUTTONS_Q_RE.search(q))
        wants_links = bool(_LINKS_Q_RE.search(q))

        fields = snapshot.form_fields()
        buttons = snapshot.clickable_buttons()
        links = snapshot.clickable_links()

        if wants_form:
            parts: List[str] = []
            if fields:
                field_descs = []
                for f in fields[:20]:
                    desc = f"{f.name or f.kind} ({f.kind})"
                    if f.checked is not None:
                        desc += " checked" if f.checked else " unchecked"
                    elif f.value:
                        desc += f", value {f.value}"
                    field_descs.append(desc)
                parts.append(f"Form fields: {', '.join(field_descs)}.")
            if buttons:
                btn_descs = [f"{b.name}" + (" (disabled)" if not b.enabled else "") for b in buttons[:15]]
                parts.append(f"Clickable buttons: {', '.join(btn_descs)}.")
            if links:
                link_descs = [l.name for l in links[:10]]
                parts.append(f"Clickable links: {', '.join(link_descs)}.")
            if parts:
                return _localize_english(" ".join(parts), language, self.translate)
            return None  # let vision model describe visually if UIA exposed no form controls

        if wants_buttons and not wants_links:
            if buttons:
                btn_descs = [f"{b.name}" + (" (disabled)" if not b.enabled else "") for b in buttons[:20]]
                return _localize_english(f"Clickable buttons: {', '.join(btn_descs)}.", language, self.translate)
            return None

        if wants_links and not wants_buttons:
            if links:
                link_descs = [l.name for l in links[:20]]
                return _localize_english(f"Clickable links: {', '.join(link_descs)}.", language, self.translate)
            return None

        return None

    # ------------------------------------------------------------------ interactive actions (click / select / write / edit)
    @staticmethod
    def _all_controls(snapshot: WindowSnapshot) -> List[WindowControl]:
        """Return ``snapshot.controls``, synthesizing entries from ``snapshot.regions`` if needed."""
        controls = list(snapshot.controls)
        if controls:
            return controls
        synthesized: List[WindowControl] = []
        kind_map = {
            "popup_menu": "menu_item",
            "menu": "menu_item",
            "toolbar": "button",
            "tabs": "tab",
            "list": "list_item",
            "tree": "tree_item",
        }
        for r in snapshot.regions:
            ck = kind_map.get(r.kind)
            if ck and r.items:
                cont = "Open Menu" if r.kind == "popup_menu" else (r.name or r.label())
                for i, lbl in enumerate(r.items):
                    ir = r.item_rects[i] if i < len(r.item_rects) else r.rect
                    synthesized.append(WindowControl(kind=ck, name=lbl, position=r.position, rect=ir, container=cont))
            elif r.kind in ("editor", "document"):
                synthesized.append(WindowControl(kind="editor", name=r.name or "Editor", position=r.position, rect=r.rect))
        return synthesized

    @staticmethod
    def _detect_kind_hint(text: str) -> str:
        for kind, pat in _CONTROL_KIND_HINTS:
            if re.search(pat, text, re.I):
                return kind
        return ""

    @staticmethod
    def _clean_target_label(raw: str) -> str:
        s = re.sub(
            r"\b(?:in|from|of)\s+(?:the\s+)?(?:file|edit|view|search|format|tools|help|window|insert|open|main)\s+menu\b",
            " ",
            raw or "",
            flags=re.I,
        )
        cleaned = _STRIP_TARGET_NOISE_RE.sub(" ", s)
        cleaned = re.sub(r"[?!.,'\"]+", " ", cleaned)
        return " ".join(cleaned.split()).strip()

    @staticmethod
    def _base_control_name(name: str) -> str:
        """Strip trailing shortcut hints like '(Ctrl+S)' or 'Ctrl+S' for fairer exact matching."""
        s = re.sub(r"\s*\((?:Ctrl|Alt|Shift|F\d+)[^)]*\)\s*$", "", name or "", flags=re.I)
        s = re.sub(r"\s+(?:Ctrl|Alt|Shift)\+\S+\s*$", "", s, flags=re.I)
        return s.strip().lower()

    def _resolve_control(
        self,
        snapshot: WindowSnapshot,
        raw_target: str,
        preferred_kinds: Tuple[str, ...] = (),
        kind_hint: str = "",
    ) -> Tuple[Optional[WindowControl], List[WindowControl]]:
        """Resolve ``raw_target`` to ``(control, ambiguous_candidates)`` within ``snapshot``."""
        controls = self._all_controls(snapshot)
        if not controls:
            return None, []
        hint = kind_hint or self._detect_kind_hint(raw_target)
        positions = _matched_positions(raw_target)
        wants_open_menu = bool(_OPEN_MENU_RE.search(raw_target))
        wants_main_menu = bool(_MAIN_MENU_RE.search(raw_target))

        pool = controls
        if preferred_kinds:
            narrowed = [c for c in controls if c.kind in preferred_kinds]
            if narrowed:
                pool = narrowed

        # Ordinal-only target (e.g. "the third item in the navigation bar", "the second link", "first button")
        idx = _parse_index(raw_target)
        label = self._clean_target_label(raw_target)
        # Strip ordinal words from label to check if the request is purely positional/ordinal
        ordinal_stripped = re.sub(
            r"\b(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|"
            r"last|final|\d+(?:st|nd|rd|th)?|one|two|three|four|five|six|seven|eight|nine|ten)\b|"
            r"ראשון|ראשונה|שני|שנייה|שניה|שלישי|שלישית|רביעי|רביעית|חמישי|חמישית|אחרון|אחרונה",
            " ",
            label,
            flags=re.I,
        )
        ordinal_stripped = re.sub(
            r"\b(?:navigation|nav|left|right|top|bottom|center|middle|open|main|files?|emails?|messages?|rows?|entries)\b|"
            r"ניווט|שמאל|ימין|ה?קובץ|ה?קבצים|מייל|הודעה",
            " ",
            ordinal_stripped,
            flags=re.I,
        )
        ordinal_stripped = " ".join(ordinal_stripped.split()).strip()

        if idx is not None and not ordinal_stripped:
            filtered = pool
            if hint:
                by_kind = [c for c in filtered if c.kind == hint]
                if by_kind:
                    filtered = by_kind
            if wants_open_menu:
                by_open = [c for c in filtered if c.container == "Open Menu"]
                if by_open:
                    filtered = by_open
            elif wants_main_menu:
                by_main = [c for c in filtered if c.kind == "menu_item" and c.container != "Open Menu"]
                if by_main:
                    filtered = by_main
            if positions:
                by_pos = [c for c in filtered if any(p in c.position for p in positions)]
                if by_pos:
                    filtered = by_pos
            if filtered:
                if idx == -1:
                    return filtered[-1], []
                if 1 <= idx <= len(filtered):
                    return filtered[idx - 1], []
            return None, filtered[:5]

        # Editor shortcut ("in the editor", "in the document")
        if hint == "editor" and not ordinal_stripped:
            editors = [c for c in pool if c.kind == "editor"]
            if editors:
                return editors[0], []

        # Generic kind with no specific name (e.g. "click the button" when multiple buttons exist)
        if not label and hint:
            by_kind = [c for c in pool if c.kind == hint]
            if len(by_kind) == 1:
                return by_kind[0], []
            if len(by_kind) > 1:
                return None, by_kind[:5]

        if not label:
            return None, []

        target_low = label.lower()
        target_tokens = set(re.findall(r"[\w\u0590-\u05ff]+", target_low))
        target_variants: List[str] = [target_low]
        for he_key, en_syns in _HEBREW_UI_SYNONYMS.items():
            if target_low == he_key or he_key in target_tokens:
                for syn in en_syns:
                    if syn not in target_variants:
                        target_variants.append(syn)

        def _score_variant(variant: str, cname: str, base_name: str, ctoks: set) -> int:
            if variant == cname or variant == base_name:
                return 100
            if cname.startswith(variant) or base_name.startswith(variant):
                return 72
            if re.search(rf"(?:^|\W){re.escape(variant)}(?:$|\W)", cname):
                return 64
            if variant in cname or (len(base_name) >= 3 and base_name in variant):
                return 50
            vtoks = [t for t in re.findall(r"[\w\u0590-\u05ff]+", variant) if len(t) >= 2]
            if vtoks and ctoks:
                matched = 0
                for vt in vtoks:
                    if vt in ctoks or (len(vt) >= 4 and any(ct.startswith(vt[:5]) or vt.startswith(ct[:5]) for ct in ctoks if len(ct) >= 4)):
                        matched += 1
                coverage = matched / len(vtoks)
                if coverage >= 0.75:
                    return int(45 + 25 * coverage)
                jaccard = matched / max(len(vtoks), len(ctoks))
                if jaccard >= 0.5:
                    return int(35 + 30 * jaccard)
            return 0

        scored: List[Tuple[int, WindowControl]] = []
        for c in pool:
            cname = (c.name or "").strip().lower()
            base_name = self._base_control_name(c.name)
            if not cname:
                continue
            ctoks = set(re.findall(r"[\w\u0590-\u05ff]+", base_name or cname))
            score = max(_score_variant(v, cname, base_name, ctoks) for v in target_variants)
            if score == 0:
                continue
            if hint and c.kind == hint:
                score += 25
            if positions and any(p in c.position for p in positions):
                score += 15
            if c.container == "Open Menu" and not wants_main_menu:
                score += 12 if (wants_open_menu or hint == "menu_item") else 5
            elif wants_main_menu and c.kind == "menu_item" and c.container != "Open Menu":
                score += 15
            if c.enabled:
                score += 2
            scored.append((score, c))

        if not scored:
            # Return up to 5 available controls of the hinted kind to help clarify
            fallback_cands = [c for c in pool if (not hint or c.kind == hint) and c.name]
            return None, fallback_cands[:5]

        scored.sort(key=lambda pair: pair[0], reverse=True)
        best_score, best_ctrl = scored[0]
        if best_score < 45:
            return None, [c for _, c in scored[:4]]

        # Check for genuine ambiguity between different-named top matches
        close = [c for sc, c in scored[1:5] if sc >= best_score - 12 and c.name.lower() != best_ctrl.name.lower()]
        if close and best_score < 110:
            return None, [best_ctrl] + close[:3]
        return best_ctrl, []

    def _format_confirmation_prompt(self, plan: ActionPlan, language: str) -> str:
        name = (plan.control.name if plan.control else plan.target_label) or "this control"
        if language == LANG_HE:
            verb = {"click": "ללחוץ על", "select": "לבחור ב", "clear": "לנקות את", "replace": "להחליף את הטקסט ב"}.get(
                plan.kind, "לבצע פעולה על"
            )
            return f"האם {verb} {name}? אמור כן לאישור או לא לביטול."
        verb = {"click": "click", "select": "select", "clear": "clear", "replace": "replace the text in"}.get(
            plan.kind, "activate"
        )
        return f"Do you want me to {verb} {name}? Say yes to confirm or no to cancel."

    def _format_action_done(self, plan: ActionPlan, language: str) -> str:
        name = (plan.control.name if plan.control else plan.target_label) or "the editor"
        if language == LANG_HE:
            if plan.kind == "click":
                return f"לחצתי על {name}."
            if plan.kind == "select":
                return f"בחרתי ב{name}."
            if plan.kind == "write":
                return f"כתבתי {plan.text} ב{name}."
            if plan.kind == "replace":
                return f"החלפתי את הטקסט ב{name}."
            if plan.kind == "clear":
                return f"ניקיתי את {name}."
        if plan.kind == "click":
            return f"Clicked {name}."
        if plan.kind == "select":
            return f"Selected {name}."
        if plan.kind == "write":
            return f"Wrote {plan.text} in {name}."
        if plan.kind == "replace":
            return f"Replaced the text in {name}."
        if plan.kind == "clear":
            return f"Cleared {name}."
        return "Done."

    def _execute_or_confirm(self, snapshot: WindowSnapshot, plan: ActionPlan, language: str) -> str:
        plan.risky = is_risky_action(plan.kind, plan.control, plan.target_label)
        if plan.risky:
            self._pending_action = plan
            return self._format_confirmation_prompt(plan, language)
        res = self.action_executor.execute(snapshot, plan)
        if not res.ok:
            if language == LANG_HE:
                return f"לא הצלחתי לבצע את הפעולה: {res.error}"
            return f"Could not perform the action: {res.error}"
        return self._format_action_done(plan, language)

    def _handle_pending_confirmation(self, snapshot: WindowSnapshot, q: str, language: str) -> Optional[str]:
        plan = self._pending_action
        if plan is None:
            return None
        if _YES_RE.search(q):
            self._pending_action = None
            res = self.action_executor.execute(snapshot, plan)
            if not res.ok:
                return f"לא הצלחתי לבצע את הפעולה: {res.error}" if language == LANG_HE else f"Could not perform the action: {res.error}"
            return self._format_action_done(plan, language)
        if _NO_RE.search(q):
            self._pending_action = None
            return NOTICE_ACTION_CANCELLED[language]
        # User moved on to a brand new request: drop the pending confirmation and process q normally
        self._pending_action = None
        return None

    def _handle_pending_clarification(self, snapshot: WindowSnapshot, q: str, language: str) -> Optional[str]:
        clar = self._pending_clarification
        if clar is None:
            return None
        if _NO_RE.search(q):
            self._pending_clarification = None
            return NOTICE_ACTION_CANCELLED[language]

        if clar.kind == "need_text":
            self._pending_clarification = None
            plan = ActionPlan(
                kind=clar.action_kind,
                control=clar.target_control,
                target_label=(clar.target_control.name if clar.target_control else "editor"),
                text=q,
            )
            return self._execute_or_confirm(snapshot, plan, language)

        if clar.kind == "disambiguate" and clar.candidates:
            # Check ordinal ("the first one", "2") or candidate name match
            idx = _parse_index(q)
            chosen: Optional[WindowControl] = None
            if idx == -1:
                chosen = clar.candidates[-1]
            elif idx is not None and 1 <= idx <= len(clar.candidates):
                chosen = clar.candidates[idx - 1]
            else:
                q_low = self._clean_target_label(q).lower() or q.lower()
                for c in clar.candidates:
                    if q_low and (q_low in c.name.lower() or self._base_control_name(c.name) in q_low):
                        chosen = c
                        break
            if chosen is not None:
                self._pending_clarification = None
                if clar.action_kind == "open_with":
                    return self._execute_open_with(snapshot, chosen, clar.text, language)
                plan = ActionPlan(
                    kind=clar.action_kind,
                    control=chosen,
                    target_label=chosen.name,
                    text=clar.text,
                )
                return self._execute_or_confirm(snapshot, plan, language)
            # Not a match to the candidates: clear clarification and let normal routing handle a new request
            self._pending_clarification = None
            return None

        self._pending_clarification = None
        return None

    def _ask_disambiguation(
        self,
        action_kind: str,
        raw_target: str,
        candidates: List[WindowControl],
        language: str,
        text: str = "",
    ) -> str:
        # Deduplicate candidate names while preserving order
        uniq: List[WindowControl] = []
        seen = set()
        for c in candidates:
            key = (c.name.lower(), c.container.lower())
            if c.name and key not in seen:
                seen.add(key)
                uniq.append(c)
        if uniq:
            self._pending_clarification = ClarificationState(
                kind="disambiguate", action_kind=action_kind, candidates=uniq[:5], text=text
            )
            names = ", ".join(c.name for c in uniq[:4])
            if language == LANG_HE:
                return f"לא בטוח למה התכוונת ב-{raw_target}. האפשרויות הן: {names}. איזו מהן לבחור?"
            return f"Could you clarify which one you meant for {raw_target}: {names}?"
        if language == LANG_HE:
            return f"לא מצאתי את {raw_target} בחלון הפעיל. אפשר להבהיר על מה ללחוץ או באיזה שדה?"
        return f"I could not find {raw_target} in the focused window. Could you clarify which button, link, menu item, or field you meant?"

    def _resolve_editable_target(
        self, snapshot: WindowSnapshot, raw_target: str
    ) -> Tuple[Optional[WindowControl], List[WindowControl]]:
        editable_kinds = ("input", "editor", "combobox")
        if not raw_target:
            controls = self._all_controls(snapshot)
            editors = [c for c in controls if c.kind == "editor"]
            if editors:
                return editors[0], []
            inputs = [c for c in controls if c.kind == "input"]
            if len(inputs) == 1:
                return inputs[0], []
            if len(inputs) > 1:
                return None, inputs[:5]
            # Even if UIA exposed no explicit edit control, we can type into the currently focused cursor
            return None, []
        return self._resolve_control(snapshot, raw_target, preferred_kinds=editable_kinds)

    def _resolve_file_target(
        self, snapshot: WindowSnapshot, raw_file: str
    ) -> Tuple[Optional[WindowControl], List[WindowControl]]:
        """Resolve a spoken file target (named, ordinal, or currently selected) in the focused window."""
        controls = self._all_controls(snapshot)
        list_items = [c for c in controls if c.kind == "list_item"]

        if not raw_file or _SELECTED_FILE_REF_RE.match(raw_file):
            # Look for the currently selected item in any list region (e.g. File Explorer Items View)
            for reg in snapshot.regions:
                if reg.kind == "list" and reg.selected:
                    for c in list_items:
                        if c.name == reg.selected:
                            return c, []
                    for i, lbl in enumerate(reg.items):
                        if lbl == reg.selected:
                            ir = reg.item_rects[i] if i < len(reg.item_rects) else reg.rect
                            return WindowControl("list_item", lbl, reg.position, ir, container=reg.name or "list"), []
            if len(list_items) == 1:
                return list_items[0], []
            return None, list_items[:5]

        return self._resolve_control(snapshot, raw_file, preferred_kinds=("list_item",), kind_hint="list_item")

    def _get_popup_inspector(self) -> Callable[[int], List[WindowRegion]]:
        if self._popup_inspector is not None:
            return self._popup_inspector
        from src.window_inspector import WindowInspector

        return WindowInspector().inspect_open_popups

    def _execute_open_with(
        self, snapshot: WindowSnapshot, file_ctrl: WindowControl, requested_app: str, language: str
    ) -> str:
        app_clean = re.sub(r"^(?:the\s+)?(?:app\s+|application\s+|program\s+)?", "", (requested_app or "").strip(), flags=re.I)
        app_clean = re.sub(r"\s+(?:app|application|program)$", "", app_clean, flags=re.I).strip() or requested_app.strip()
        res = self.action_executor.open_with(
            snapshot, file_ctrl, app_clean, inspect_popups_fn=self._get_popup_inspector()
        )
        if res.ok:
            if language == LANG_HE:
                return f"פותח את {file_ctrl.name} עם {res.matched_app}."
            return f"Opening {file_ctrl.name} with {res.matched_app}."
        if res.error == "app_not_found":
            if language == LANG_HE:
                return f"אני לא יודע לפתוח עם {app_clean}."
            return f"I do not know to open with {app_clean}."
        if res.error == "no_open_with_menu":
            if language == LANG_HE:
                return f"אפשרות פתח באמצעות אינה זמינה עבור {file_ctrl.name}."
            return f"Open with is not available for {file_ctrl.name}."
        if language == LANG_HE:
            return f"לא הצלחתי לפתוח עם {app_clean}: {res.error}"
        return f"Could not open with {app_clean}: {res.error}"

    def _handle_action_request(self, snapshot: WindowSnapshot, q: str, language: str) -> Optional[str]:
        # Never hijack explicit read/describe/list questions (e.g. "What is in the menu that I open?")
        if re.match(r"^\s*(?:what|which|how|read|list|describe|tell|show|is\s+there|are\s+there)\b|^\s*(?:מה|איזה|אילו|כמה|תקריא?|הקרא|קרא|תתאר|תאר)", q, re.I):
            return None

        # Strip conversational lead-ins ("I want you to...", "אני רוצה ש...", "תוכל...", "אז...")
        q_act = _CONVERSATIONAL_LEADIN_RE.sub("", q).strip() or q
        if not (
            _EN_OPEN_WITH_SELECTED_RE.match(q_act)
            or _HE_OPEN_WITH_SELECTED_RE.match(q_act)
            or _EN_OPEN_WITH_FILE_RE.match(q_act)
            or _HE_OPEN_WITH_FILE_RE.match(q_act)
            or _EN_REPLACE_RE.match(q_act)
            or _HE_REPLACE_RE.match(q_act)
            or _EN_CLEAR_RE.match(q_act)
            or _HE_CLEAR_RE.match(q_act)
            or _HE_WRITE_TARGET_FIRST_RE.match(q_act)
            or _EN_WRITE_MISSING_TEXT_RE.match(q_act)
            or _HE_WRITE_MISSING_TEXT_RE.match(q_act)
            or _EN_WRITE_INTO_RE.match(q_act)
            or _HE_WRITE_INTO_RE.match(q_act)
            or _EN_INTO_WRITE_RE.match(q_act)
            or _EN_WRITE_HERE_RE.match(q_act)
            or _HE_WRITE_HERE_RE.match(q_act)
            or _EN_CLICK_SELECT_RE.match(q_act)
            or _HE_CLICK_SELECT_RE.match(q_act)
        ):
            m_mid = _MID_ACTION_CLAUSE_RE.search(q_act)
            if m_mid:
                q_act = m_mid.group(1).strip()

        # 0. Open file with <app> (mimics right-click -> Open with -> <app>)
        m_ow_sel = _EN_OPEN_WITH_SELECTED_RE.match(q_act) or _HE_OPEN_WITH_SELECTED_RE.match(q_act)
        m_ow_file = None if m_ow_sel else (_EN_OPEN_WITH_FILE_RE.match(q_act) or _HE_OPEN_WITH_FILE_RE.match(q_act))
        if m_ow_sel or m_ow_file:
            raw_file = "" if m_ow_sel else (m_ow_file.group(1) or "").strip()
            raw_app = (m_ow_sel.group(1) if m_ow_sel else m_ow_file.group(2) or "").strip()
            file_ctrl, cands = self._resolve_file_target(snapshot, raw_file)
            if file_ctrl is None:
                return self._ask_disambiguation("open_with", raw_file or "the file", cands, language, text=raw_app)
            return self._execute_open_with(snapshot, file_ctrl, raw_app, language)

        # 1. Replace text
        m = _EN_REPLACE_RE.match(q_act) or _HE_REPLACE_RE.match(q_act)
        if m:
            raw_target = (m.group(1) or "").strip()
            new_text = (m.group(2) or "").strip()
            ctrl, cands = self._resolve_editable_target(snapshot, raw_target)
            if raw_target and ctrl is None:
                return self._ask_disambiguation("replace", raw_target, cands, language, text=new_text)
            if not raw_target and ctrl is None and cands:
                return self._ask_disambiguation("replace", "the text box", cands, language, text=new_text)
            plan = ActionPlan(kind="replace", control=ctrl, target_label=(ctrl.name if ctrl else "the editor"), text=new_text)
            return self._execute_or_confirm(snapshot, plan, language)

        # 2. Clear text
        m = _EN_CLEAR_RE.match(q_act) or _HE_CLEAR_RE.match(q_act)
        if m:
            raw_target = (m.group(1) or "").strip()
            ctrl, cands = self._resolve_editable_target(snapshot, raw_target)
            if ctrl is None and cands:
                return self._ask_disambiguation("clear", raw_target, cands, language)
            if raw_target and ctrl is None and not re.search(r"\b(?:editor|document|text)\b|עורך|מסמך|טקסט", raw_target, re.I):
                return self._ask_disambiguation("clear", raw_target, cands, language)
            plan = ActionPlan(kind="clear", control=ctrl, target_label=(ctrl.name if ctrl else "the editor"))
            return self._execute_or_confirm(snapshot, plan, language)

        # 3. Write / Type text into a specific box or editor
        m_he_tf = _HE_WRITE_TARGET_FIRST_RE.match(q_act)
        if m_he_tf:
            raw_target = (m_he_tf.group(1) or "").strip()
            text_to_write = (m_he_tf.group(2) or "").strip().strip("'\"")
            ctrl, cands = self._resolve_editable_target(snapshot, raw_target)
            if ctrl is None and cands:
                return self._ask_disambiguation("write", raw_target, cands, language, text=text_to_write)
            if ctrl is None and not re.search(r"עורך|מסמך|כאן", raw_target, re.I):
                return self._ask_disambiguation("write", raw_target, cands, language, text=text_to_write)
            plan = ActionPlan(kind="write", control=ctrl, target_label=(ctrl.name if ctrl else "the editor"), text=text_to_write)
            return self._execute_or_confirm(snapshot, plan, language)

        m_missing = _EN_WRITE_MISSING_TEXT_RE.match(q_act) or _HE_WRITE_MISSING_TEXT_RE.match(q_act)
        if m_missing:
            raw_target = (m_missing.group(1) or "").strip()
            ctrl, cands = self._resolve_editable_target(snapshot, raw_target)
            if ctrl is None and cands:
                return self._ask_disambiguation("write", raw_target, cands, language)
            target_name = ctrl.name if ctrl else raw_target
            self._pending_clarification = ClarificationState(
                kind="need_text", action_kind="write", target_control=ctrl
            )
            if language == LANG_HE:
                return f"איזה טקסט תרצה שאכתוב ב{target_name}?"
            return f"What text would you like me to write in {target_name}?"

        m_into = _EN_WRITE_INTO_RE.match(q_act) or _HE_WRITE_INTO_RE.match(q_act)
        if m_into:
            text_to_write = (m_into.group(1) or "").strip().strip("'\"")
            raw_target = (m_into.group(2) or "").strip()
            ctrl, cands = self._resolve_editable_target(snapshot, raw_target)
            if ctrl is None and cands:
                return self._ask_disambiguation("write", raw_target, cands, language, text=text_to_write)
            if ctrl is None and not re.search(r"\b(?:editor|document|here|cursor)\b|עורך|מסמך|כאן", raw_target, re.I):
                return self._ask_disambiguation("write", raw_target, cands, language, text=text_to_write)
            plan = ActionPlan(kind="write", control=ctrl, target_label=(ctrl.name if ctrl else "the editor"), text=text_to_write)
            return self._execute_or_confirm(snapshot, plan, language)

        m_rev = _EN_INTO_WRITE_RE.match(q_act)
        if m_rev:
            raw_target = (m_rev.group(1) or "").strip()
            text_to_write = (m_rev.group(2) or "").strip().strip("'\"")
            ctrl, cands = self._resolve_editable_target(snapshot, raw_target)
            if ctrl is None and cands:
                return self._ask_disambiguation("write", raw_target, cands, language, text=text_to_write)
            if ctrl is None and not re.search(r"\b(?:editor|document)\b", raw_target, re.I):
                return self._ask_disambiguation("write", raw_target, cands, language, text=text_to_write)
            plan = ActionPlan(kind="write", control=ctrl, target_label=(ctrl.name if ctrl else "the editor"), text=text_to_write)
            return self._execute_or_confirm(snapshot, plan, language)

        m_here = _EN_WRITE_HERE_RE.match(q_act) or _HE_WRITE_HERE_RE.match(q_act)
        if m_here:
            text_to_write = (m_here.group(1) or "").strip().strip("'\"")
            ctrl, cands = self._resolve_editable_target(snapshot, "")
            if ctrl is None and cands:
                return self._ask_disambiguation("write", "which text box", cands, language, text=text_to_write)
            plan = ActionPlan(kind="write", control=ctrl, target_label=(ctrl.name if ctrl else "the editor"), text=text_to_write)
            return self._execute_or_confirm(snapshot, plan, language)

        # 4. Click / Open / Select menu item, button, link, tab, checkbox, radio, list/tree item
        m_act = _EN_CLICK_SELECT_RE.match(q_act) or _HE_CLICK_SELECT_RE.match(q_act)
        if m_act:
            verb = (m_act.group(1) or "").strip().lower()
            raw_target = (m_act.group(2) or "").strip()
            action_kind = "select" if any(v in verb for v in ("select", "choose", "pick", "בחר")) else "click"
            ctrl, cands = self._resolve_control(snapshot, raw_target)
            if ctrl is None:
                return self._ask_disambiguation(action_kind, raw_target, cands, language)
            plan = ActionPlan(kind=action_kind, control=ctrl, target_label=ctrl.name)
            return self._execute_or_confirm(snapshot, plan, language)

        return None
