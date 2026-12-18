import unittest

from src.text_chunker import (
    BREAK_CLAUSE,
    BREAK_NONE,
    BREAK_SENTENCE,
    DEFAULT_CHUNK_RAMP,
    plan_speech_chunks,
    split_language_runs,
)
from src.text_capturer import TextCapturer


def runs_of(text):
    return [(r.lang, text[r.start : r.end]) for r in split_language_runs(text)]


class TestLanguageRuns(unittest.TestCase):
    def test_runs_cover_text_contiguously_in_order(self):
        text = "  שלום לכולם, welcome to our test! הנה עוד משפט.  "
        runs = split_language_runs(text)
        self.assertEqual(runs[0].start, 0)
        self.assertEqual(runs[-1].end, len(text))
        for a, b in zip(runs, runs[1:]):
            self.assertEqual(a.end, b.start)
        self.assertEqual("".join(t for _, t in runs_of(text)), text)

    def test_basic_hebrew_english_hebrew(self):
        self.assertEqual(
            runs_of("שלום לכולם, welcome to our test! הנה עוד משפט."),
            [("he", "שלום לכולם, "), ("en", "welcome to our test! "), ("he", "הנה עוד משפט.")],
        )

    def test_symbols_between_english_words_stay_english(self):
        runs = runs_of("ולוחצים Ctrl + Alt + R כדי לשמוע")
        self.assertEqual(runs[1], ("en", "Ctrl + Alt + R "))
        self.assertEqual([lang for lang, _ in runs], ["he", "en", "he"])

    def test_numbers_and_punctuation_attach_to_preceding_run(self):
        runs = runs_of("גרסה 3.11 של Python 3.12, עובדת.")
        self.assertEqual(runs[0], ("he", "גרסה 3.11 של "))
        self.assertEqual(runs[1], ("en", "Python 3.12, "))
        self.assertEqual(runs[2], ("he", "עובדת."))

    def test_hebrew_prefix_glued_to_english_word_is_split(self):
        # "ב-Python": the Hebrew prefix is spoken by the Hebrew voice, "Python" by the English voice.
        self.assertEqual(runs_of("כתוב ב-Python"), [("he", "כתוב ב-"), ("en", "Python")])

    def test_leading_neutral_tokens_attach_to_first_run(self):
        self.assertEqual(runs_of("1. שלום"), [("he", "1. שלום")])
        self.assertEqual(runs_of('"Hello" שלום'), [("en", '"Hello" '), ("he", "שלום")])

    def test_neutral_only_text_uses_default_language(self):
        self.assertEqual(runs_of("123 456"), [("he", "123 456")])
        self.assertEqual(split_language_runs(""), [])

    def test_order_preserved_after_terminal_visual_normalization(self):
        # Text copied from a terminal is normalized to logical order first (commit 0e09421);
        # the run splitter must then keep that logical order.
        capturer = TextCapturer()
        logical = "לחץ Ctrl+Alt+R כדי להקריא"
        visual = "אירקהל ידכ Ctrl+Alt+R ץחל"
        normalized = capturer.normalize_terminal_text(visual, is_terminal=True)
        self.assertEqual(normalized, logical)
        self.assertEqual(
            runs_of(normalized), [("he", "לחץ "), ("en", "Ctrl+Alt+R "), ("he", "כדי להקריא")]
        )


class TestChunkPlanning(unittest.TestCase):
    LONG_HE = (
        "פיתחתי כלי רקע קל למחשב שמקריא בקול כל טקסט שמסמנים עם העכבר בכל תוכנה, וורד, אאוטלוק, "
        "כרום, סלאק, טימס, טרמינל ועוד. הקראה מידית: מסמנים טקסט ולוחצים על המקשים כדי לשמוע "
        "אותו מיד. זה עובד בכל מקום. וגם עכשיו זה נשמע הרבה יותר טבעי וברור מקודם."
    )

    def test_empty(self):
        self.assertEqual(plan_speech_chunks(""), [])
        self.assertEqual(plan_speech_chunks("   \n "), [])

    def test_chunks_are_ordered_and_match_source_offsets(self):
        text = "  " + self.LONG_HE + " Ctrl + Alt + R הנה."
        chunks = plan_speech_chunks(text)
        prev_end = 0
        for c in chunks:
            self.assertEqual(text[c.char_start : c.char_end], c.text)
            self.assertGreaterEqual(c.char_start, prev_end)
            prev_end = c.char_end
        # Every word of the text is spoken exactly once, in order.
        self.assertEqual(" ".join(c.text for c in chunks).split(), text.split())

    def test_ramp_small_first_chunk_then_larger(self):
        chunks = plan_speech_chunks(self.LONG_HE)
        sizes = [len(c.text.split()) for c in chunks]
        self.assertLessEqual(sizes[0], DEFAULT_CHUNK_RAMP[0])
        self.assertLessEqual(sizes[1], DEFAULT_CHUNK_RAMP[1])
        for s in sizes[2:]:
            self.assertLessEqual(s, DEFAULT_CHUNK_RAMP[-1])
        # Fluent: far fewer chunks than words (the old pipeline used one clip per word).
        self.assertLessEqual(len(chunks), 5)
        self.assertGreater(max(sizes), 10)

    def test_cuts_prefer_sentence_then_clause_boundaries(self):
        chunks = plan_speech_chunks(self.LONG_HE, ramp=(6, 20, 20))
        # First chunk must cut inside the first long clause; the 6-word limit has no
        # punctuation before it, so it is a hard cut (BREAK_NONE)...
        self.assertEqual(chunks[0].break_after, BREAK_NONE)
        # ...later chunks end on sentence ends.
        for c in chunks[1:]:
            self.assertEqual(c.break_after, BREAK_SENTENCE, c.text)
            self.assertTrue(c.text.endswith("."), c.text)

        clause = plan_speech_chunks("אחת שתיים שלוש, ארבע חמש שש שבע שמונה", ramp=(5, 30))
        self.assertEqual(clause[0].text, "אחת שתיים שלוש,")
        self.assertEqual(clause[0].break_after, BREAK_CLAUSE)

    def test_short_sentences_are_merged(self):
        chunks = plan_speech_chunks("שלום. מה שלומך? הכל טוב.", ramp=(10, 20))
        self.assertEqual(len(chunks), 1)

    def test_chunks_never_cross_languages(self):
        text = "הקראה מידית: מסמנים טקסט ולוחצים Ctrl + Alt + R כדי לשמוע אותו מיד. הכלי כתוב ב-Python."
        chunks = plan_speech_chunks(text)
        self.assertEqual(
            [(c.lang, c.text) for c in chunks],
            [
                ("he", "הקראה מידית: מסמנים טקסט ולוחצים"),
                ("en", "Ctrl + Alt + R"),
                ("he", "כדי לשמוע אותו מיד. הכלי כתוב ב-"),
                ("en", "Python."),
            ],
        )
        # Mid-clause language switches are joined tightly; the text end is a sentence end.
        self.assertEqual(chunks[0].break_after, BREAK_NONE)
        self.assertEqual(chunks[1].break_after, BREAK_NONE)
        self.assertEqual(chunks[-1].break_after, BREAK_SENTENCE)

    def test_newline_is_a_sentence_break(self):
        chunks = plan_speech_chunks("שורה ראשונה כאן\nשורה שנייה כאן", ramp=(3, 30))
        self.assertEqual(chunks[0].text, "שורה ראשונה כאן")
        self.assertEqual(chunks[0].break_after, BREAK_SENTENCE)

    def test_decimal_numbers_are_not_sentence_breaks(self):
        chunks = plan_speech_chunks("גרסה 3.11 יצאה היום והיא מהירה", ramp=(3, 30))
        self.assertNotEqual(chunks[0].text, "גרסה 3.11")
        self.assertEqual(" ".join(c.text for c in chunks), "גרסה 3.11 יצאה היום והיא מהירה")

    def test_pure_punctuation_fragment_not_spoken(self):
        chunks = plan_speech_chunks("שלום !!! ...")
        self.assertTrue(all(any(ch.isalnum() for ch in c.text) for c in chunks))


if __name__ == "__main__":
    unittest.main()
