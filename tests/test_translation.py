"""Ctrl+Alt+T building blocks: keyboard layout detection (mocked Win32), source-language
detection, the read-as-is vs translate decision, the in-memory cache and lazy load/unload."""

import ctypes
import unittest

from src.translation import (
    LANG_EN,
    LANG_HE,
    TranslationNotInstalled,
    TranslationService,
    Translator,
    detect_text_language,
    keyboard_language,
    language_from_layout,
    normalize_for_cache,
    plan_translation,
    split_sentences,
)


class FakeUser32:
    """Simulates GetForegroundWindow / GetWindowThreadProcessId / GetGUIThreadInfo /
    GetKeyboardLayout. `layouts` maps thread id -> HKL."""

    def __init__(self, layouts, fg_hwnd=100, fg_tid=1, focus_hwnd=200, focus_tid=2, gui_info_ok=True, raise_on=None):
        self.layouts = layouts
        self.fg_hwnd, self.fg_tid = fg_hwnd, fg_tid
        self.focus_hwnd, self.focus_tid = focus_hwnd, focus_tid
        self.gui_info_ok = gui_info_ok
        self.raise_on = raise_on
        self.layout_queries = []

    def GetForegroundWindow(self):
        if self.raise_on == "fg":
            raise OSError("boom")
        return self.fg_hwnd

    def GetWindowThreadProcessId(self, hwnd, _pid):
        return {self.fg_hwnd: self.fg_tid, self.focus_hwnd: self.focus_tid}.get(hwnd, 0)

    def GetGUIThreadInfo(self, tid, info_ref):
        if not self.gui_info_ok:
            return 0
        info = info_ref._obj  # the _GUITHREADINFO passed by ctypes.byref()
        assert info.cbSize == ctypes.sizeof(info)
        info.hwndFocus = self.focus_hwnd
        return 1

    def GetKeyboardLayout(self, tid):
        self.layout_queries.append(tid)
        return self.layouts.get(tid, 0x04090409)


HE_HKL = 0x040D040D
US_HKL = 0x04090409
RU_HKL = 0x04190419


class TestKeyboardLanguage(unittest.TestCase):
    def test_layout_language_mapping(self):
        self.assertEqual(language_from_layout(HE_HKL), LANG_HE)
        self.assertEqual(language_from_layout(0xF03D040D), LANG_HE)  # Hebrew with a custom layout id
        self.assertEqual(language_from_layout(US_HKL), LANG_EN)
        self.assertEqual(language_from_layout(RU_HKL), LANG_EN)  # anything else is English
        self.assertEqual(language_from_layout(0), LANG_EN)

    def test_uses_focus_thread_not_host_window_thread(self):
        # e.g. Windows Terminal: the host window thread reports English, the focused input
        # thread reports Hebrew -> Hebrew.
        user32 = FakeUser32({1: US_HKL, 2: HE_HKL})
        self.assertEqual(keyboard_language(user32), LANG_HE)
        self.assertEqual(user32.layout_queries, [2])

    def test_falls_back_to_foreground_thread_when_no_focus_info(self):
        user32 = FakeUser32({1: HE_HKL, 2: US_HKL}, gui_info_ok=False)
        self.assertEqual(keyboard_language(user32), LANG_HE)
        self.assertEqual(user32.layout_queries, [1])

    def test_english_layout(self):
        self.assertEqual(keyboard_language(FakeUser32({1: US_HKL, 2: US_HKL})), LANG_EN)

    def test_failures_default_to_english(self):
        self.assertEqual(keyboard_language(FakeUser32({}, raise_on="fg")), LANG_EN)
        self.assertEqual(keyboard_language(FakeUser32({}, fg_hwnd=0)), LANG_EN)


class TestSourceLanguage(unittest.TestCase):
    def test_detection(self):
        self.assertEqual(detect_text_language("שלום עולם"), LANG_HE)
        self.assertEqual(detect_text_language("Hello world"), LANG_EN)
        # Hebrew sprinkled with English terms is Hebrew
        self.assertEqual(
            detect_text_language("כדי להריץ את הכלי צריך להתקין Python ואז להריץ את install.ps1 מתוך PowerShell"),
            LANG_HE,
        )
        # English with a single Hebrew word is English
        self.assertEqual(detect_text_language("The word שלום means peace and hello in Hebrew."), LANG_EN)
        self.assertIsNone(detect_text_language("12345 !?"))
        self.assertIsNone(detect_text_language(""))


class TestPlan(unittest.TestCase):
    def test_text_in_keyboard_language_is_read_as_is(self):
        p = plan_translation("שלום לכולם", LANG_HE)
        self.assertFalse(p.translate)
        p = plan_translation("Hello everyone", LANG_EN)
        self.assertFalse(p.translate)

    def test_other_language_is_translated_into_keyboard_language(self):
        p = plan_translation("Hello everyone", LANG_HE)
        self.assertTrue(p.translate)
        self.assertEqual((p.source, p.target, p.direction), (LANG_EN, LANG_HE, "en->he"))
        p = plan_translation("שלום לכולם", LANG_EN)
        self.assertTrue(p.translate)
        self.assertEqual(p.direction, "he->en")

    def test_text_without_letters_is_read_as_is(self):
        self.assertFalse(plan_translation("3.14 + 2 = 5.14", LANG_HE).translate)


class TestSentences(unittest.TestCase):
    def test_split(self):
        self.assertEqual(split_sentences("One. Two! Three?"), ["One.", "Two!", "Three?"])
        self.assertEqual(split_sentences("Version 3.11 is out. Next"), ["Version 3.11 is out.", "Next"])
        self.assertEqual(split_sentences("שורה ראשונה\nשורה שנייה"), ["שורה ראשונה", "שורה שנייה"])
        self.assertEqual(split_sentences('He said "stop." Then left.'), ['He said "stop."', "Then left."])
        self.assertEqual(split_sentences("   "), [])

    def test_normalize(self):
        self.assertEqual(normalize_for_cache("  a \n b\tc "), "a b c")


class CountingTranslator(Translator):
    model_id = "fake-1"
    instances = 0

    def __init__(self):
        CountingTranslator.instances += 1
        self.batches = []
        self.closed = False

    def directions(self):
        return ["he->en", "en->he"]

    def translate_batch(self, sentences, source, target):
        self.batches.append(list(sentences))
        return [f"[{source}->{target}] {s}" for s in sentences]

    def close(self):
        self.closed = True


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class TestTranslationService(unittest.TestCase):
    def make(self, factories=None, idle=600.0, cache_size=256):
        self.clock = Clock()
        self.created = []

        def factory(models):
            t = CountingTranslator()
            self.created.append(t)
            return t

        return TranslationService(
            models=None,
            factories=factories if factories is not None else {"fake": factory},
            idle_unload_seconds=idle,
            cache_size=cache_size,
            clock=self.clock,
            start_idle_watcher=False,
        )

    def test_lazy_load_on_first_use_only(self):
        svc = self.make()
        self.assertFalse(svc.is_loaded())
        self.assertEqual(self.created, [])
        svc.translate_sentences(["Hello."], "en", "he")
        self.assertTrue(svc.is_loaded())
        svc.translate_sentences(["World."], "en", "he")
        self.assertEqual(len(self.created), 1)
        self.assertEqual(svc.load_count, 1)

    def test_unloads_after_idle_and_reloads_on_demand(self):
        svc = self.make(idle=600.0)
        svc.translate_sentences(["Hello."], "en", "he")
        self.clock.t += 599
        self.assertFalse(svc.maybe_unload_idle())
        self.assertTrue(svc.is_loaded())
        self.clock.t += 2
        self.assertTrue(svc.maybe_unload_idle())
        self.assertFalse(svc.is_loaded())
        self.assertTrue(self.created[0].closed)
        svc.translate_sentences(["Again."], "en", "he")
        self.assertEqual(len(self.created), 2)

    def test_use_resets_idle_timer(self):
        svc = self.make(idle=600.0)
        svc.translate_sentences(["One."], "en", "he")
        self.clock.t += 500
        svc.translate_sentences(["Two."], "en", "he")
        self.clock.t += 500
        self.assertFalse(svc.maybe_unload_idle())

    def test_cache_hits_skip_the_model_and_key_includes_model_and_direction(self):
        svc = self.make()
        a = svc.translate_sentences(["Hello  world."], "en", "he")
        b = svc.translate_sentences(["Hello world."], "en", "he")  # whitespace-normalized hit
        self.assertEqual(a, b)
        self.assertEqual(self.created[0].batches, [["Hello  world."]])
        svc.translate_sentences(["Hello world."], "he", "en")  # other direction: miss
        self.assertEqual(len(self.created[0].batches), 2)
        self.assertEqual(svc.cache_key("m", "en", "he", " x  y "), "m|en->he|x y")

    def test_cache_is_lru_bounded_and_in_memory(self):
        svc = self.make(cache_size=3)
        for w in ("a.", "b.", "c."):
            svc.translate_sentences([w], "en", "he")
        svc.translate_sentences(["a."], "en", "he")  # touch a -> b is now oldest
        svc.translate_sentences(["d."], "en", "he")
        self.assertEqual(svc.cache_len(), 3)
        before = len(self.created[0].batches)
        svc.translate_sentences(["a."], "en", "he")
        self.assertEqual(len(self.created[0].batches), before)  # still cached
        svc.translate_sentences(["b."], "en", "he")
        self.assertEqual(len(self.created[0].batches), before + 1)  # evicted
        self.assertFalse(hasattr(svc, "_db"))

    def test_cache_survives_unload(self):
        svc = self.make()
        svc.translate_sentences(["Hello."], "en", "he")
        svc.unload()
        svc.translate_sentences(["Hello."], "en", "he")
        self.assertEqual(len(self.created), 2)  # reloaded (first sentence cache needs the model id)
        self.assertEqual(self.created[1].batches, [])  # ...but the translation came from cache

    def test_partial_cache_only_translates_missing_sentences(self):
        svc = self.make()
        svc.translate_sentences(["One."], "en", "he")
        svc.translate_sentences(["One.", "Two."], "en", "he")
        self.assertEqual(self.created[0].batches, [["One."], ["Two."]])

    def test_stream_translates_first_sentence_alone(self):
        svc = self.make()
        text = "First. Second. Third. Fourth. Fifth. Sixth."
        pieces = list(svc.translate_stream(text, "en", "he", batch_size=4))
        self.assertEqual(self.created[0].batches, [["First."], ["Second.", "Third.", "Fourth.", "Fifth."], ["Sixth."]])
        self.assertEqual(len(pieces), 3)
        self.assertTrue(pieces[0].startswith("[en->he] First."))

    def test_stream_stops_when_cancelled(self):
        svc = self.make()
        pieces = []
        for p in svc.translate_stream("A. B. C. D. E. F.", "en", "he", batch_size=1, cancelled=lambda: len(pieces) >= 2):
            pieces.append(p)
        self.assertEqual(len(pieces), 2)

    def test_not_installed(self):
        svc = self.make(factories={"none": lambda models: None})
        with self.assertRaises(TranslationNotInstalled):
            svc.translate_sentences(["Hello."], "en", "he")

    def test_broken_translator_falls_through_to_next_factory(self):
        def broken(models):
            raise RuntimeError("corrupt model")

        svc = self.make(factories={"big": broken, "small": lambda m: CountingTranslator()})
        self.assertEqual(svc.translate_sentences(["Hi."], "en", "he"), ["[en->he] Hi."])


if __name__ == "__main__":
    unittest.main()
