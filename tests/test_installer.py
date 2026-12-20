"""Installer / uninstaller script tests.

Every installer run uses -SandboxRoot, so tests never deploy over the real installation, never
touch the real Startup folder or registry Run key, and never stop the user's running app.
Optional components are never downloaded by these tests (-Components none / NonInteractive).
"""

import os
import shutil
import subprocess
import tempfile
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL_SCRIPT = os.path.join(BASE_DIR, "install.ps1")
UNINSTALL_SCRIPT = os.path.join(BASE_DIR, "uninstall.ps1")


def parse_errors(path):
    cmd = [
        "powershell",
        "-NoProfile",
        "-Command",
        f"& {{ $errs = @(); [System.Management.Automation.Language.Parser]::ParseFile('{path}', [ref]$null, [ref]$errs) | Out-Null; if ($errs.Count -gt 0) {{ $errs | ForEach-Object {{ Write-Error $_ }}; exit 1 }} else {{ Write-Output 'OK' }} }}",
    ]
    return subprocess.run(cmd, capture_output=True, text=True)


class TestInstaller(unittest.TestCase):
    def setUp(self):
        self.sandbox = tempfile.mkdtemp(prefix="tts_install_sandbox_")
        self.addCleanup(shutil.rmtree, self.sandbox, True)

    def run_installer(self, *args, stdin=None):
        cmd = [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", INSTALL_SCRIPT,
            "-SandboxRoot", self.sandbox, *args,
        ]
        if stdin is None:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        else:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, input=stdin)
        return proc, proc.stdout + proc.stderr

    def test_diagram_reading_component_prompt_and_never_unattended(self):
        proc, out = self.run_installer("-TestOnly", "-NonInteractive")
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("[Optional] Diagram reading (offline) - about 3.5 GB download", out)
        self.assertIn("Nothing is sent over the internet", out)
        self.assertIn("Memory while in use: about 4 GB", out)
        self.assertIn("Speed: about 8-20 seconds per diagram and 50-80 seconds per picture full of text on the processor", out)
        self.assertIn("Image label reading (offline, Tesseract OCR: Hebrew and English)", out)
        # The NVIDIA add-on is either not offered (no suitable GPU) or needs diagram-reading first.
        cuda = out.split("NVIDIA acceleration for diagram reading")[1].split("[OK]")[0]
        self.assertTrue("Not offered:" in cuda or "requires the 'diagram-reading' component" in cuda, cuda)
        self.assertFalse(os.path.exists(os.path.join(self.sandbox, "TextToSpeech", "models", "qwen3.5-4b-q4km-e87f1764")))
        self.assertNotIn("Install diagram reading?", out)  # unattended: never asked, never installed

    def test_diagram_reading_is_asked_with_default_no(self):
        # Answer "n" to every question: nothing may be downloaded by this test.
        proc, out = self.run_installer("-TestOnly", stdin="n\n" * 12)
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("Install diagram reading? [y/N]", out)
        self.assertNotIn("Also install NVIDIA acceleration", out)  # only after a yes to diagram reading
        self.assertIn("No optional components selected", out)

    def test_installer_script_exists(self):
        self.assertTrue(os.path.exists(INSTALL_SCRIPT))

    def test_installer_syntax_valid(self):
        proc = parse_errors(INSTALL_SCRIPT)
        self.assertEqual(proc.returncode, 0, f"PowerShell syntax error: {proc.stderr}")
        self.assertIn("OK", proc.stdout)

    def test_uninstaller_syntax_valid_and_removes_models(self):
        proc = parse_errors(UNINSTALL_SCRIPT)
        self.assertEqual(proc.returncode, 0, f"PowerShell syntax error: {proc.stderr}")
        with open(UNINSTALL_SCRIPT, encoding="utf-8") as f:
            content = f.read()
        self.assertIn('"TextToSpeech"', content)
        self.assertTrue(content.isascii(), "PowerShell 5.1 reads BOM-less scripts as ANSI; keep it ASCII")

    def test_installer_test_only_mode(self):
        proc, out = self.run_installer("-TestOnly", "-NonInteractive")
        self.assertEqual(proc.returncode, 0, f"Install test-only failed:\n{out}")
        self.assertIn("Python interpreter found", out)
        self.assertIn("Dependencies verified", out)
        self.assertIn("Startup shortcut created", out)
        # Sandboxed: deployed and shortcut inside the sandbox, nothing global touched.
        self.assertTrue(os.path.exists(os.path.join(self.sandbox, "ReadAloudTTS", "main.pyw")))
        self.assertTrue(os.path.exists(os.path.join(self.sandbox, "ReadAloudTTS", "src", "speech_engine.py")))
        self.assertTrue(os.path.exists(os.path.join(self.sandbox, "Startup", "ReadAloudTTS.lnk")))
        self.assertIn("registry autostart key not modified", out)
        self.assertNotIn("Registry autostart key configured", out)  # one autostart entry only
        self.assertIn("running instances are left alone", out)
        # No online TTS dependency any more.
        self.assertNotIn("Package 'edge-tts'", out)  # never a dependency any more
        self.assertNotIn("Installing 'edge-tts'", out)

    def test_optional_components_are_listed_with_sizes_but_never_auto_downloaded(self):
        proc, out = self.run_installer("-TestOnly", "-NonInteractive")
        self.assertEqual(proc.returncode, 0, out)
        for title in ("Natural Hebrew voice", "Offline translation"):
            self.assertIn(title, out)
        self.assertRegex(out, r"Download: \d+ MB\s+Disk: \d+ MB")
        self.assertIn("never downloaded without your choice", out)
        self.assertIn("No optional components selected", out)
        self.assertFalse(os.path.exists(os.path.join(self.sandbox, "TextToSpeech", "models", ".staging")))

    def test_translategemma_prompt_warns_and_needs_opus(self):
        proc, out = self.run_installer("-TestOnly", "-NonInteractive", "-Components", "translation-gemma")
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("TranslateGemma-4B", out)
        self.assertIn("4.6 GB of RAM", out)
        self.assertIn("3-4 s", out)
        self.assertRegex(out, r"Download: 25\d\d MB")
        self.assertIn("requires the 'translation' component", out)  # not installed in the sandbox
        self.assertIn("No optional components selected", out)

    def test_components_none_and_unknown(self):
        proc, out = self.run_installer("-TestOnly", "-NonInteractive", "-Components", "none,bogus")
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("Unknown optional component 'bogus'", out)
        self.assertIn("No optional components selected", out)

    def test_installer_safeguards_are_in_place(self):
        with open(INSTALL_SCRIPT, encoding="utf-8") as f:
            script = f.read()
        # Legacy online voice package is removed on upgrade (never in sandbox/test runs).
        self.assertIn("-m pip uninstall -y edge-tts", script)
        self.assertLess(script.index("if ($SandboxRoot)", script.index("find_spec('edge_tts')")),
                        script.index("-m pip uninstall -y edge-tts"))
        # Exactly one autostart entry: the legacy HKCU Run value is removed, never written.
        self.assertIn('Remove-ItemProperty -Path $RunKeyPath -Name "ReadAloudTTS"', script)
        self.assertNotIn('Set-ItemProperty -Path $RunKeyPath -Name "ReadAloudTTS"', script)
        # Models folder is created by PowerShell before Python writes (Store-Python redirection),
        # private copies are cleaned up, and the real location is verified afterwards.
        self.assertLess(script.index("New-Item -ItemType Directory -Path $ModelsRoot"), script.index("list --json"))
        self.assertIn("LocalCache\\Local\\TextToSpeech", script)
        self.assertIn('Test-Path (Join-Path $ModelsRoot "$_\\installed.json")', script)
        with open(UNINSTALL_SCRIPT, encoding="utf-8") as f:
            uninstall = f.read()
        self.assertIn("LocalCache\\Local\\$name", uninstall)
        self.assertIn('@("TextToSpeech", "ReadAloudTTS")', uninstall)
        # Suppress pip script-location PATH warnings, report component-specific fallback notes,
        # and skip dependent components if a prerequisite failed in the same run.
        self.assertIn("--no-warn-script-location", script)
        self.assertIn("$ComponentFallbackNotes", script)
        self.assertIn("$failedComponents", script)

    def test_installer_declines_upgrade_when_user_refuses(self):
        _, out = self.run_installer("-TestOnly", "-SimulateOldPython", "-DeclineAll")
        self.assertIn("Upgrade declined by user", out)

    def test_installer_detects_and_prompts_for_old_python(self):
        _, out = self.run_installer("-TestOnly", "-SimulateOldPython", "-NonInteractive", "-SkipActualWebInstall")
        self.assertIn("below minimum required version", out)

    def test_installer_detects_missing_python_and_prompts_permission(self):
        _, out = self.run_installer("-TestOnly", "-SimulateNoPython", "-DeclineAll")
        self.assertIn("Python installation was declined by user", out)

    def test_installer_handles_windows_store_stub_alias_cleanly(self):
        # A broken Windows Store python.exe alias is skipped without a NativeCommandError crash.
        _, out = self.run_installer("-TestOnly", "-SimulateStoreAliasStub", "-DeclineAll")
        self.assertNotIn("NativeCommandError", out)
        self.assertIn("Python installation was declined by user", out)

    def test_installer_handles_windows_store_stub_with_install_approval(self):
        _, out = self.run_installer("-TestOnly", "-SimulateStoreAliasStub", "-NonInteractive", "-SkipActualWebInstall")
        self.assertNotIn("NativeCommandError", out)
        self.assertIn("Simulated web installer execution", out)

    def test_installer_handles_no_python_with_install_approval(self):
        _, out = self.run_installer("-TestOnly", "-SimulateNoPython", "-NonInteractive", "-SkipActualWebInstall")
        self.assertNotIn("NativeCommandError", out)
        self.assertIn("Simulated web installer execution", out)


if __name__ == "__main__":
    unittest.main()
