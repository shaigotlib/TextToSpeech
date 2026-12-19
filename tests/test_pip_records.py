"""tools/pip_records.py: what the installer records as 'added by this app'."""

import os
import sys
import tempfile
import shutil
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import pip_records  # noqa: E402


class TestPipRecords(unittest.TestCase):
    def test_parse_successfully_installed(self):
        out = ("Collecting tesserocr==2.13.0\n"
               "Successfully installed Pillow-11.0.0 tesserocr-2.13.0 readaloud_test-added-0.1 comtypes-1.4.8\n")
        self.assertEqual(pip_records.parse_installed(out), ["pillow", "tesserocr", "readaloud-test-added", "comtypes"])

    def test_nothing_installed(self):
        self.assertEqual(pip_records.parse_installed("Requirement already satisfied: numpy in c:\\x\n"), [])

    def test_safe_to_record_keeps_what_others_need(self):
        installed = {"ctranslate2", "sentencepiece", "onnxruntime", "flatbuffers", "numpy", "userapp"}
        required_by = {"flatbuffers": {"onnxruntime"}, "numpy": {"ctranslate2", "onnxruntime", "userapp"},
                       "sentencepiece": {"userapp"}}
        cands = ["ctranslate2", "onnxruntime", "flatbuffers", "sentencepiece", "gone-package"]
        self.assertEqual(pip_records.safe_to_record(cands, installed, required_by),
                         ["ctranslate2", "flatbuffers", "onnxruntime"])  # sentencepiece: userapp needs it

    def test_legacy_records_only_from_our_backups(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        ours = os.path.join(root, "ReadAloudTTS-backup-20261218")
        other = os.path.join(root, "SomethingElse-backup")
        for d in (ours, other):
            os.makedirs(d)
            with open(os.path.join(d, "pip_packages_added.txt"), "w", encoding="utf-8") as f:
                f.write("ctranslate2\nonnxruntime\n" if d == ours else "evil\n")
        self.assertEqual(pip_records.legacy_records(root), ["ctranslate2", "onnxruntime"])


if __name__ == "__main__":
    unittest.main()
