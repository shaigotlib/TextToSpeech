"""Hebrew descriptions, text images and Ctrl+Alt+T on images.

- the language rule (text around each image / whole selection / keyboard language);
- wording in English and Hebrew (labels kept as written, summary translated with protection);
- text images: classification routing (GPU two stages, CPU one hinted call), reading order kept,
  numbers / dates / times / phones / links exact through translation;
- caches keyed by engine + image, and the spoken text by language + mode;
- Ctrl+Alt+T: a selection with images, and nothing selected (image under the pointer / clipboard);
- neutral waiting announcements, the type said right before the content, and the longer time cap
  for text images.
"""

import threading
import time
import unittest
from unittest import mock

from src import read_aloud_service as ras
from src.clipboard_images import ImagePart, TextPart
from src.description_engines import DescriptionEngine, EngineDescription, LocalModelEngine
from src.diagram_model import final_answer, parse_combined
from src.image_description import (
    STATUS_READY,
    DescriptionFuture,
    DescriptionResult,
    ImageDescriber,
    spoken_cache_key,
)
from src.image_language import (
    LANG_EN,
    LANG_HE,
    WORDS,
    image_languages,
    localize,
    protect,
    restore,
    tokens_preserved,
    translate_protected,
)
from src.image_utils import image_size, make_image
from tests.image_fixtures import png_bytes
from tests.test_image_description import FakeDescriber, FakeOcr, FakeStream

HEB = "בדיקה של טקסט בעברית לפני התמונה"
ENG = "This is English text before the picture"


def img(seed=1, w=400, h=300):
    return make_image(png_bytes(w, h, seed), "test")


def fake_he(text, source, target):
    """A 'translator' that marks what it translated and keeps placeholders (like Opus-MT)."""
    return f"[{source}>{target}] {text}"


FLYER = EngineDescription("text", text_lines=["יום כיף לעובדים", "ביום חמישי 24.12.2026 בשעה 16:30",
                                              "הרשמה: 03-1234567 או hr@example.com"],
                          visual="A cartoon of balloons.")
DIAGRAM = EngineDescription("diagram", summary="A flowchart with one decision.",
                            connections=[("התחלה", "בדיקה", ""), ("בדיקה", "סוף", "כן"), ("Check", "Retry", "no")])
PHOTO = EngineDescription("image", summary="A cat sleeping on a sofa.")


# ------------------------------------------------------------------ language rule
class TestLanguageRule(unittest.TestCase):
    def test_nearest_text_around_each_image(self):
        a, b = img(1), img(2)
        parts = [TextPart(HEB), ImagePart(a), TextPart("שורה נוספת בעברית"), TextPart(ENG), ImagePart(b),
                 TextPart("And more English after it")]
        langs = image_languages(parts)
        self.assertEqual(langs[1], LANG_HE)
        self.assertEqual(langs[4], LANG_EN)

    def test_image_at_the_start_uses_the_text_after_it(self):
        parts = [ImagePart(img(1)), TextPart(HEB)]
        self.assertEqual(image_languages(parts)[0], LANG_HE)

    def test_no_text_around_falls_back_to_default(self):
        self.assertEqual(image_languages([ImagePart(img(1))], default=LANG_HE), [LANG_HE])
        self.assertEqual(image_languages([ImagePart(img(1))]), [LANG_EN])

    def test_text_before_wins_over_text_after(self):
        parts = [TextPart(HEB), ImagePart(img(1)), TextPart(ENG)]
        self.assertEqual(image_languages(parts)[1], LANG_HE)
        parts = [TextPart(ENG), ImagePart(img(1)), TextPart(HEB)]
        self.assertEqual(image_languages(parts)[1], LANG_EN)

    def test_numbers_only_neighbours_use_the_whole_selection(self):
        parts = [TextPart(HEB), TextPart("2026"), ImagePart(img(1)), TextPart("42")]
        self.assertEqual(image_languages(parts)[2], LANG_HE)


# ------------------------------------------------------------------ protection / exactness
class TestProtection(unittest.TestCase):
    def test_exact_tokens_survive_a_translator_that_would_change_them(self):
        def mangling(text, source, target):  # reverses times, drops digits - unless protected
            return text.replace("16:30", "30:16").replace("2026", "26")

        text = "Party on 24.12.2026 at 16:30, call 03-1234567 or see https://hr.example.com/fun"
        out = translate_protected(text, "en", "he", mangling)
        for tok in ("24.12.2026", "16:30", "03-1234567", "https://hr.example.com/fun"):
            self.assertIn(tok, out)
        self.assertTrue(tokens_preserved(text, out))

    def test_placeholders_are_never_nested(self):
        """Regression (real Opus-MT run): the "1" of X1X was protected as a number -> XX2XX."""
        masked, mapping = protect('It begins with "התחלה" and has 2 steps.', [])
        self.assertNotIn("XX", masked)
        self.assertEqual(restore(masked, mapping), 'It begins with התחלה and has 2 steps.')
        out = translate_protected('It begins with "התחלה" and has 2 steps.', "en", "he", fake_he)
        self.assertIn("התחלה", out)
        self.assertIn("[en>he]", out)

    def test_lost_placeholder_keeps_the_original(self):
        text = "Meeting at 10:00 in room 4"
        self.assertEqual(translate_protected(text, "en", "he", lambda t, s, g: "פגישה"), text)

    def test_no_translator_or_same_language_is_unchanged(self):
        self.assertEqual(translate_protected("Hello 1:00", "en", "he", None), "Hello 1:00")
        self.assertEqual(translate_protected("Hello", "en", "en", fake_he), "Hello")

    def test_labels_and_hebrew_runs_are_protected_whole_words_only(self):
        masked, mapping = protect('The "Start" box leads to S and to בדיקה in the system.', labels=["S", "system"])
        self.assertNotIn("Start", masked)
        self.assertNotIn("בדיקה", masked)
        self.assertNotIn("system", masked)
        self.assertEqual(restore(masked, mapping).count("בדיקה"), 1)


# ------------------------------------------------------------------ wording
class TestLocalize(unittest.TestCase):
    def test_english_diagram_unchanged_format(self):
        self.assertEqual(localize(DIAGRAM, LANG_EN),
                         "Diagram. A flowchart with one decision. Connections: התחלה leads to בדיקה. "
                         "בדיקה leads to סוף, labeled כן. Check leads to Retry, labeled no.")

    def test_hebrew_diagram_translates_summary_keeps_labels(self):
        out = localize(DIAGRAM, LANG_HE, fake_he)
        self.assertTrue(out.startswith(WORDS[LANG_HE]["diagram"]))
        self.assertIn("[en>he] A flowchart with one decision.", out)
        self.assertIn("בדיקה מוביל אל סוף, בתווית כן.", out)
        self.assertIn("Check מוביל אל Retry, בתווית no.", out)  # English labels stay English

    def test_hebrew_without_translator_keeps_english_summary(self):
        out = localize(PHOTO, LANG_HE, None)
        self.assertEqual(out, "תמונה. A cat sleeping on a sofa.")

    def test_text_image_read_as_written_in_reading_order(self):
        out = localize(FLYER, LANG_EN, fake_he, translate_text=False)
        lines = out.split("\n")
        self.assertEqual(lines[0], "Image with text.")
        self.assertEqual(lines[1:4], FLYER.text_lines)  # RTL lines kept in their reading order
        self.assertEqual(lines[4], "A cartoon of balloons.")

    def test_text_image_hebrew_header(self):
        out = localize(FLYER, LANG_HE, fake_he)
        self.assertTrue(out.startswith("תמונה עם טקסט.\nיום כיף לעובדים"))

    def test_ctrl_alt_t_translates_the_transcription_with_numbers_exact(self):
        out = localize(FLYER, LANG_EN, fake_he, translate_text=True)
        self.assertIn("[he>en]", out)
        for tok in ("24.12.2026", "16:30", "03-1234567", "hr@example.com"):
            self.assertIn(tok, out)


# ------------------------------------------------------------------ model output parsing
class TestCombinedParsing(unittest.TestCase):
    def test_types_are_routed(self):
        t = parse_combined("TYPE: TEXT\nשלום עולם\n24.12 16:30\nVISUAL: A cake.")
        self.assertEqual((t.kind, t.text_lines, t.visual), ("text", ["שלום עולם", "24.12 16:30"], "A cake."))
        d = parse_combined("TYPE: DIAGRAM\nSummary: A flow.\nConnections:\nA -> B (yes)")
        self.assertEqual((d.kind, d.parsed.connections), ("diagram", [("A", "B", "yes")]))
        p = parse_combined("**TYPE: PHOTO**\nSummary: A cat.")
        self.assertEqual((p.kind, p.parsed.summary), ("image", "A cat."))

    def test_duplicate_answer_after_think_is_read_once(self):
        raw = "TYPE: PHOTO\nSummary: A cat.\n</think>\n\nTYPE: PHOTO\nSummary: A cat."
        self.assertEqual(final_answer(raw).count("A cat."), 1)


# ------------------------------------------------------------------ engine routing
TEXT_ANSWER = "TYPE: TEXT\nיום כיף לעובדים\nביום חמישי 24.12.2026 בשעה 16:30\nVISUAL: Balloons."
DIAGRAM_ANSWER = "TYPE: DIAGRAM\nSummary: A loop.\nConnections:\nA -> B\nB -> A (again)"
OCR_TEXT = "יום כיף לעובדים\nביום חמישי 24.12.2026 בשעה 16:30\nהרשמה אצל משאבי אנוש 03-1234567"


class FakeModel:
    def __init__(self, device, answers):
        self.device = device
        self.answers = list(answers)
        self.calls = []
        self.prompts = []
        self.stops = []
        self.budgets = []

    def ensure_server(self, cancelled=None):
        return None

    def describe_raw(self, media, data, cancelled=None, prompt="", max_tokens=0, stop=None):
        self.calls.append((max(image_size(data)), "OCR program already read" in prompt))
        self.prompts.append(prompt)
        self.stops.append(stop)
        self.budgets.append(max_tokens)
        return self.answers.pop(0)


class FakeTesseract:
    def __init__(self, text):
        self.text_value = text

    def text(self, data):
        return self.text_value


class Token:
    def __init__(self):
        self.stages = []

    def __call__(self):
        return False

    def note(self, stage, expected_seconds=0.0):
        self.stages.append(stage)
        self.expected = expected_seconds


class TestEngineRouting(unittest.TestCase):
    def engine(self, model, ocr_text):
        e = LocalModelEngine(model_factory=lambda paths: model,
                             ocr_factory=lambda: FakeTesseract(ocr_text) if ocr_text is not None else None)
        e._paths = lambda: object()
        return e

    def test_gpu_text_image_two_stages_second_with_hint_at_1024(self):
        model = FakeModel("cuda", ["TYPE: TEXT\nיום כיף לעובדים\n24.12.2026 30:16", TEXT_ANSWER])
        token = Token()
        desc = self.engine(model, OCR_TEXT).describe(img(1, 2000, 1200), [], token)
        self.assertEqual(model.calls, [(1024, False), (1024, True)])
        self.assertEqual(desc.kind, "text")
        self.assertIn("ביום חמישי 24.12.2026 בשעה 16:30", desc.text_lines)
        self.assertEqual(desc.visual, "Balloons.")
        self.assertEqual(token.stages, ["text"])  # the reader may wait longer
        self.assertGreaterEqual(token.expected, 10.0)  # 1.5 x first pass + 10 s

    def test_gpu_diagram_is_one_call_without_hint(self):
        model = FakeModel("cuda", [DIAGRAM_ANSWER])
        token = Token()
        desc = self.engine(model, "A\nB").describe(img(1, 2000, 1200), [], token)
        self.assertEqual(model.calls, [(1024, False)])
        self.assertEqual((desc.kind, desc.connections), ("diagram", [("A", "B", ""), ("B", "A", "again")]))
        self.assertEqual(token.stages, [])

    def test_cpu_uses_the_same_two_stages(self):
        """A single hinted call on the CPU took a Hebrew flowchart for text (real run): classify first."""
        model = FakeModel("cpu", ["TYPE: TEXT\nיום כיף", TEXT_ANSWER])
        token = Token()
        desc = self.engine(model, OCR_TEXT).describe(img(1, 2000, 1200), [], token)
        self.assertEqual(model.calls, [(768, False), (1024, True)])
        self.assertEqual(desc.kind, "text")
        self.assertEqual(token.stages, ["text"])

    def test_cpu_diagram_with_hebrew_labels_is_not_hinted(self):
        model = FakeModel("cpu", [DIAGRAM_ANSWER])
        desc = self.engine(model, OCR_TEXT).describe(img(1, 2000, 1200), [], Token())
        self.assertEqual(model.calls, [(768, False)])
        self.assertEqual(desc.kind, "diagram")

    def test_no_stop_sequence_and_budgets(self):
        """Regression (live bug 2026-12-19): with stop=['</think>'] llama-server returned an EMPTY
        reply every time (Qwen opens its answer with the empty thinking block)."""
        from src.diagram_model import MAX_TOKENS, TEXT_MAX_TOKENS

        model = FakeModel("cuda", ["TYPE: TEXT\nx", TEXT_ANSWER])
        self.engine(model, OCR_TEXT).describe(img(1, 2000, 1200), [], Token())
        self.assertEqual(model.stops, [None, None])
        self.assertEqual(model.budgets, [MAX_TOKENS, TEXT_MAX_TOKENS])  # long budget only to transcribe

    def test_empty_answer_is_asked_again_with_the_description_prompt(self):
        """Live bug: a 257x249 picture got only 'TYPE: PHOTO' and the read stayed silent."""
        model = FakeModel("cuda", ["TYPE: PHOTO", "Summary: A small chart with two boxes."])
        desc = self.engine(model, "").describe(img(1, 257, 249), [], Token())
        self.assertEqual([c[0] for c in model.calls], [768, 1024])
        self.assertEqual((desc.kind, desc.summary), ("image", "A small chart with two boxes."))

    def test_still_empty_is_an_empty_error(self):
        from src.description_engines import EngineError

        model = FakeModel("cuda", ["TYPE: PHOTO", ""])
        with self.assertRaises(EngineError) as ctx:
            self.engine(model, "").describe(img(1, 257, 249), [], Token())
        self.assertEqual(ctx.exception.reason, "empty")

    def test_small_pictures_are_enlarged_before_describing(self):
        model = FakeModel("cuda", [DIAGRAM_ANSWER])
        self.engine(model, None).describe(img(1, 257, 249), [], Token())
        self.assertEqual(model.calls[0][0], 768)  # 257 px thumbnail sent at 768 px

    def test_thumbnails_get_the_low_res_hint_and_are_called_small(self):
        """Google Images thumbnail (257x249, the live report): enlarged, told it is a thumbnail,
        and a photo is announced as 'Small image.' / 'תמונה קטנה.'."""
        from src.diagram_model import SMALL_HINT

        model = FakeModel("cuda", ["TYPE: PHOTO\nSummary: A cat on a sofa."])
        desc = self.engine(model, "").describe(img(1, 257, 249), [], Token())
        self.assertIn(SMALL_HINT, model.prompts[0])
        self.assertTrue(desc.small)
        self.assertEqual(localize(desc, LANG_EN), "Small image. A cat on a sofa.")
        self.assertEqual(localize(desc, LANG_HE, None), "תמונה קטנה. A cat on a sofa.")

    def test_full_size_pictures_get_no_thumbnail_hint(self):
        from src.diagram_model import SMALL_HINT

        model = FakeModel("cuda", ["TYPE: PHOTO\nSummary: A cat."])
        desc = self.engine(model, "").describe(img(1, 900, 620), [], Token())
        self.assertNotIn(SMALL_HINT, model.prompts[0])
        self.assertFalse(desc.small)
        self.assertEqual(localize(desc, LANG_EN), "Image. A cat.")

    def test_small_diagrams_and_text_keep_their_type(self):
        model = FakeModel("cuda", [DIAGRAM_ANSWER])
        desc = self.engine(model, None).describe(img(1, 224, 249), [], Token())
        self.assertTrue(localize(desc, LANG_EN).startswith("Diagram."))

    def test_large_pictures_are_not_enlarged(self):
        model = FakeModel("cuda", [DIAGRAM_ANSWER])
        self.engine(model, None).describe(img(1, 600, 400), [], Token())
        self.assertEqual(model.calls[0][0], 600)

    def test_without_tesseract_the_model_reads_alone(self):
        model = FakeModel("cuda", [TEXT_ANSWER])
        desc = self.engine(model, None).describe(img(1, 2000, 1200), [], Token())
        self.assertEqual(model.calls, [(1024, False)])
        self.assertEqual(desc.kind, "text")

    def test_cpu_few_labels_do_not_extend_the_cap(self):
        model = FakeModel("cpu", [DIAGRAM_ANSWER])
        token = Token()
        self.engine(model, "A\nB").describe(img(1, 2000, 1200), [], token)
        self.assertEqual(token.stages, [])


# ------------------------------------------------------------------ describer caches
class CountingEngine(DescriptionEngine):
    name = "local"

    def __init__(self, desc):
        self.desc = desc
        self.calls = 0

    def is_available(self):
        return True

    def cache_id(self):
        return "local:test"

    def describe(self, image, ocr_labels, cancelled=lambda: False):
        self.calls += 1
        return self.desc


class TestNeverSilent(unittest.TestCase):
    """An empty description is spoken as 'Couldn't describe this image.' (Hebrew too), with any
    labels Tesseract finds, never as silence."""

    class EmptyEngine(DescriptionEngine):
        name = "local"

        def is_available(self):
            return True

        def describe(self, image, ocr_labels, cancelled=lambda: False):
            from src.description_engines import EngineError

            raise EngineError("empty")

    def describer(self, labels):
        d = ImageDescriber(settings_loader=lambda: {"engine": "local"}, ocr=FakeOcr(labels),
                           engines={"local": self.EmptyEngine()})
        self.addCleanup(d.close)
        return d

    def test_english_and_hebrew_messages(self):
        d = self.describer([])
        self.assertEqual(d.describe(img(21), language="en").text, "Couldn't describe this image.")
        self.assertEqual(d.describe(img(21), language="he").text, "לא הצלחתי לתאר את התמונה.")

    def test_labels_follow_the_message(self):
        d = self.describer(["התחלה", "סוף"])
        res = d.describe(img(22), language="he")
        self.assertEqual(res.text, "לא הצלחתי לתאר את התמונה. תמונה עם התוויות: התחלה, סוף.")
        self.assertFalse(res.engine_failed)  # not 'Image description failed.' on top
        self.assertEqual(res.reason, "empty")


class TestTesseractLabels(unittest.TestCase):
    """The labels fallback is Tesseract (Hebrew + English); Windows OCR / winrt is gone."""

    def test_lines_and_availability(self):
        from src.image_ocr import TesseractLabels

        class Fake:
            def text(self, data):
                return "התחלה\n\nStart\n"

        t = TesseractLabels(ocr_factory=Fake)
        self.assertTrue(t.available())
        self.assertEqual(t.lines(b"x"), ["התחלה", "Start"])

    def test_not_installed_is_logged_once_and_reads_nothing(self):
        from src.image_ocr import TesseractLabels

        t = TesseractLabels(ocr_factory=lambda: None)
        with self.assertLogs(level="WARNING") as logs:
            self.assertFalse(t.available())
            self.assertFalse(t.available())
            self.assertEqual(t.lines(b"x"), [])
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn("winrt", logs.output[0])

    def test_no_winrt_anywhere(self):
        import json
        import os

        import src.image_ocr as m

        code = open(m.__file__, encoding="utf-8").read()
        self.assertNotIn("import winrt", code)
        self.assertNotIn("from winrt", code)
        manifest = json.load(open(os.path.join(os.path.dirname(m.__file__), "models_manifest.json"), encoding="utf-8"))
        for name, c in manifest["components"].items():
            self.assertFalse(any("winrt" in p for p in c.get("packages", []) + c.get("verify_imports", [])), name)


class TestCacheKeys(unittest.TestCase):
    def test_spoken_key_includes_language_and_mode(self):
        keys = {spoken_cache_key("e", "sha", l, t) for l in ("en", "he") for t in (False, True)}
        self.assertEqual(len(keys), 4)
        self.assertEqual(spoken_cache_key("e", "sha", "he", True), "e:sha:he:translate")
        self.assertEqual(spoken_cache_key("e", "sha", "en", False), "e:sha:en:read")

    def test_engine_runs_once_per_image_wording_per_language_and_mode(self):
        engine = CountingEngine(FLYER)
        translations = []

        def translate(text, s, t):
            translations.append((s, t))
            return fake_he(text, s, t)

        d = ImageDescriber(settings_loader=lambda: {"engine": "local"}, ocr=FakeOcr([]), engines={"local": engine},
                           translate=translate)
        self.addCleanup(d.close)
        image = img(7)
        read_en = d.describe(image, language="en").text
        read_he = d.describe(image, language="he").text
        tr_en = d.describe(image, language="en", translate_text=True).text
        again = d.describe(image, language="he").text
        self.assertEqual(engine.calls, 1)  # what the model saw is cached once
        self.assertTrue(read_en.startswith("Image with text.\nיום כיף"))
        self.assertTrue(read_he.startswith("תמונה עם טקסט.\nיום כיף"))
        self.assertIn("[he>en]", tr_en)
        self.assertNotIn("[he>en]", read_en)  # a translated wording is never served for a plain read
        self.assertEqual(again, read_he)
        n = len(translations)
        d.describe(image, language="en", translate_text=True)
        self.assertEqual(len(translations), n)  # served from the spoken cache

    def test_fallback_labels_are_worded_in_the_language(self):
        from tests.test_image_description import FakeEngine

        d = ImageDescriber(settings_loader=lambda: {"engine": "off"}, ocr=FakeOcr(["Sensor", "Plant"]),
                           engines={"local": FakeEngine()})
        self.addCleanup(d.close)
        self.assertEqual(d.describe(img(8), language="he").text, "תמונה עם התוויות: Sensor, Plant.")
        self.assertEqual(d.describe(img(8), language="en").text, "Image with labels: Sensor, Plant.")


# ------------------------------------------------------------------ service flows
class FakeTranslator:
    def __init__(self, installed=True):
        self.installed = installed
        self.calls = []

    def is_installed(self):
        return self.installed

    def translate_stream(self, text, source, target, cancelled=None):
        self.calls.append((text, source, target))
        yield f"[{source}>{target}] {text}"


class StagedDescriber(FakeDescriber):
    """FakeDescriber whose futures report the 'text' stage (a text image being transcribed)."""

    expected_seconds = 0.0

    def submit(self, image, allow_engine=True, language="en", translate_text=False):
        fut = super().submit(image, allow_engine, language, translate_text)
        fut.stage = "text"
        if self.expected_seconds:
            fut.stage_expected_until = time.monotonic() + self.expected_seconds
        return fut


class ServiceHelper(unittest.TestCase):
    def service(self, describer, text="", parts=None, kb="en", hebrew_voice=True, translator=None,
                under_cursor=None, fresh_clipboard=None):
        from tests.test_screen_images import FakeFinder

        engine = mock.MagicMock()
        engine.is_speaking.return_value = False
        engine.is_hebrew.side_effect = lambda t: any("֐" <= ch <= "׿" for ch in t or "")
        engine.has_hebrew_voice.return_value = hebrew_voice
        self.stream = FakeStream()
        engine.start_stream.return_value = self.stream
        capturer = mock.MagicMock()
        capturer.get_selected_text.return_value = text
        capturer.has_speakable_content.side_effect = lambda t: bool(t and t.strip())
        capturer.last_image_parts = parts
        capturer.last_hwnd, capturer.last_process, capturer.last_host = 0, "WINWORD.EXE", "gui"
        capturer.last_capture_issue = None
        capturer.get_clipboard_image.return_value = fresh_clipboard
        watcher = mock.MagicMock()
        watcher.has_fresh_image.return_value = fresh_clipboard is not None
        watcher.fresh_image_age.return_value = 2.0
        self.translator = translator or FakeTranslator()
        svc = ras.ReadAloudService(engine=engine, capturer=capturer, hotkey_mgr=mock.MagicMock(), feedback_beeps=False,
                                   image_describer=describer, keyboard_language_fn=lambda: kb,
                                   translator=self.translator, screen_finder=FakeFinder(under_cursor=under_cursor),
                                   clipboard_watcher=watcher)
        return svc, engine


class TestServiceLanguages(ServiceHelper):
    def test_ctrl_alt_r_selection_uses_the_text_around_each_image(self):
        a, b = img(1), img(2)
        d = FakeDescriber({})
        parts = [TextPart(HEB), ImagePart(a), TextPart(ENG), ImagePart(b), TextPart("The end of it")]
        svc, _ = self.service(d, text=f"{HEB} {ENG}", parts=parts, kb="en")
        svc.on_hotkey_pressed()
        self.assertEqual(d.modes, [(LANG_HE, False), (LANG_EN, False)])
        self.assertEqual(self.translator.calls, [])  # Ctrl+Alt+R never translates the text

    def test_hebrew_description_needs_a_hebrew_voice(self):
        d = FakeDescriber({})
        parts = [TextPart("Some English words here"), ImagePart(img(1)), TextPart("More English words")]
        svc, _ = self.service(d, text="x", parts=parts, hebrew_voice=False)
        with mock.patch.object(ras, "image_languages", return_value=[LANG_HE] * 3):
            svc.on_hotkey_pressed()
        self.assertEqual(d.modes, [(LANG_EN, False)])

    def test_ctrl_alt_r_without_selection_uses_the_keyboard_language(self):
        from src.screen_images import ScreenImage

        d = FakeDescriber({})
        svc, _ = self.service(d, kb="he", under_cursor=ScreenImage("Photo", (0, 0, 300, 200), hwnd=1))
        svc.on_hotkey_pressed()
        self.assertEqual(d.modes, [(LANG_HE, False)])

    def test_ctrl_alt_t_selection_translates_text_and_describes_images_in_keyboard_language(self):
        a = img(3)
        d = FakeDescriber({a.sha256: DescriptionResult("תרשים. A loop.", engine="local")})
        parts = [TextPart(ENG), ImagePart(a), TextPart("The end of the paragraph")]
        svc, _ = self.service(d, text="x", parts=parts, kb="he")
        svc.on_translate_pressed()
        self.assertEqual(d.modes, [(LANG_HE, True)])
        self.assertEqual(self.stream.pieces, [f"[en>he] {ENG}", "תרשים. A loop.", "[en>he] The end of the paragraph"])

    def test_ctrl_alt_t_selection_text_already_in_keyboard_language_is_not_translated(self):
        a = img(3)
        d = FakeDescriber({})
        parts = [TextPart(HEB), ImagePart(a)]
        svc, _ = self.service(d, text="x", parts=parts, kb="he")
        svc.on_translate_pressed()
        self.assertEqual(self.translator.calls, [])
        self.assertEqual(self.stream.pieces[0], HEB)
        self.assertEqual(d.modes, [(LANG_HE, True)])

    def test_ctrl_alt_t_selection_without_translation_component(self):
        d = FakeDescriber({})
        parts = [TextPart(ENG), ImagePart(img(1))]
        svc, engine = self.service(d, text="x", parts=parts, kb="he", translator=FakeTranslator(installed=False))
        svc.on_translate_pressed()
        engine.say_notice.assert_called_once_with(ras.NOTICE_TRANSLATION_NOT_INSTALLED)
        self.assertEqual(d.submitted, [])

    def test_ctrl_alt_t_without_selection_describes_pointer_image_translated(self):
        from src.screen_images import ScreenImage

        d = FakeDescriber({})
        svc, _ = self.service(d, kb="en", under_cursor=ScreenImage("Flyer", (0, 0, 300, 200), hwnd=1))
        svc.on_translate_pressed()
        self.assertEqual(d.modes, [(LANG_EN, True)])

    def test_ctrl_alt_t_without_selection_fresh_clipboard_image(self):
        clip = img(9)
        d = FakeDescriber({})
        svc, _ = self.service(d, kb="he", fresh_clipboard=clip)
        svc.on_translate_pressed()
        self.assertIs(d.submitted[0][0], clip)
        self.assertEqual(d.modes, [(LANG_HE, True)])

    def test_ctrl_alt_t_with_nothing_at_all_still_beeps_quietly(self):
        d = FakeDescriber({})
        svc, engine = self.service(d, kb="en")
        svc.on_translate_pressed()
        self.assertEqual(d.submitted, [])
        engine.start_stream.assert_not_called()


class TestAnnouncements(ServiceHelper):
    def slow(self, result_text, language="en", delay=0.4, describer_cls=FakeDescriber):
        a = img(4)
        d = describer_cls({a.sha256: DescriptionResult(result_text, engine="local")}, delay=delay)
        text = HEB if language == LANG_HE else ENG
        svc, _ = self.service(d, text="x", parts=[TextPart(text), ImagePart(a)])
        return svc, d

    def test_waiting_announcement_is_neutral_then_the_classified_type(self):
        for result in ("Diagram. A loop.", "Image with text.\nHello", "Image. A cat."):
            with self.subTest(result=result):
                svc, _ = self.slow(result)
                with mock.patch.object(ras, "ANNOUNCE_GRACE_SECONDS", 0.05):
                    svc.on_hotkey_pressed()
                self.assertEqual(self.stream.pieces, [ENG, "Describing image...", result])
                self.assertNotIn("diagram", self.stream.pieces[1].lower())
                # the type is said exactly once, right before the content
                self.assertEqual(sum(p.split(".")[0] in ("Diagram", "Image", "Image with text")
                                     for p in self.stream.pieces), 1)

    def test_hebrew_waiting_announcement(self):
        svc, _ = self.slow("תרשים. לולאה.", language=LANG_HE)
        with mock.patch.object(ras, "ANNOUNCE_GRACE_SECONDS", 0.05):
            svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces, [HEB, "מתאר תמונה...", "תרשים. לולאה."])

    def test_cached_result_is_read_without_waiting_announcement(self):
        svc, _ = self.slow("Diagram. A loop.", delay=0.0)
        svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces, [ENG, "Diagram. A loop."])

    def test_neutral_still_working_and_skip(self):
        svc, d = self.slow("Image. Late.", delay=5)
        with mock.patch.multiple(ras, ANNOUNCE_GRACE_SECONDS=0.01, IMAGE_WAIT_SECONDS=0.5,
                                 STILL_WORKING_EVERY_SECONDS=0.2):
            svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces[1], "Describing image...")
        self.assertIn("Still working on the image.", self.stream.pieces)
        self.assertEqual(self.stream.pieces[-1], "Image skipped.")
        self.assertTrue(d.futures[0].cancel_event.is_set())

    def test_text_images_get_the_longer_cap(self):
        svc, _ = self.slow("Image with text.\nLate but read.", delay=0.8, describer_cls=StagedDescriber)
        with mock.patch.multiple(ras, ANNOUNCE_GRACE_SECONDS=0.01, IMAGE_WAIT_SECONDS=0.3,
                                 TEXT_IMAGE_WAIT_SECONDS=3.0, STILL_WORKING_EVERY_SECONDS=10):
            svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces[-1], "Image with text.\nLate but read.")

    def test_text_images_wait_for_the_engines_estimate(self):
        """CPU, real run: 34.7 s + 42.8 s = 77 s > 75 s. The engine's estimate extends the cap."""
        StagedDescriber.expected_seconds = 1.2
        self.addCleanup(setattr, StagedDescriber, "expected_seconds", 0.0)
        svc, _ = self.slow("Image with text.\nSlow CPU.", delay=0.9, describer_cls=StagedDescriber)
        with mock.patch.multiple(ras, ANNOUNCE_GRACE_SECONDS=0.01, IMAGE_WAIT_SECONDS=0.2,
                                 TEXT_IMAGE_WAIT_SECONDS=0.4, TEXT_IMAGE_MAX_WAIT_SECONDS=3.0,
                                 STILL_WORKING_EVERY_SECONDS=10):
            svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces[-1], "Image with text.\nSlow CPU.")

    def test_the_estimate_never_exceeds_the_ceiling(self):
        StagedDescriber.expected_seconds = 30.0
        self.addCleanup(setattr, StagedDescriber, "expected_seconds", 0.0)
        svc, d = self.slow("Image with text.\nToo slow.", delay=5, describer_cls=StagedDescriber)
        t0 = time.monotonic()
        with mock.patch.multiple(ras, ANNOUNCE_GRACE_SECONDS=0.01, IMAGE_WAIT_SECONDS=0.2,
                                 TEXT_IMAGE_WAIT_SECONDS=0.3, TEXT_IMAGE_MAX_WAIT_SECONDS=0.6,
                                 STILL_WORKING_EVERY_SECONDS=10):
            svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces[-1], "Image skipped.")
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertTrue(d.futures[0].cancel_event.is_set())

    def test_other_images_keep_the_normal_cap(self):
        svc, _ = self.slow("Image. Late.", delay=0.8)
        with mock.patch.multiple(ras, ANNOUNCE_GRACE_SECONDS=0.01, IMAGE_WAIT_SECONDS=0.3,
                                 TEXT_IMAGE_WAIT_SECONDS=3.0, STILL_WORKING_EVERY_SECONDS=10):
            svc.on_hotkey_pressed()
        self.assertEqual(self.stream.pieces[-1], "Image skipped.")

    def test_offscreen_notice_is_neutral(self):
        self.assertEqual(ras.NOTICE_OFFSCREEN, "Image off screen, skipped.")
        self.assertEqual(ras.NOTICE_IMAGE_SKIPPED, "Image skipped.")


class TestDescriberTextStage(unittest.TestCase):
    def test_engine_stage_reaches_the_future(self):
        class Staging(CountingEngine):
            def describe(self, image, ocr_labels, cancelled=lambda: False):
                cancelled.note("text")
                time.sleep(0.05)
                return FLYER

        d = ImageDescriber(settings_loader=lambda: {"engine": "local"}, ocr=FakeOcr([]),
                           engines={"local": Staging(FLYER)})
        self.addCleanup(d.close)
        fut = d.submit(img(11))
        self.assertIsInstance(fut, DescriptionFuture)
        fut.result(5)
        self.assertEqual(fut.stage, "text")


if __name__ == "__main__":
    unittest.main()
