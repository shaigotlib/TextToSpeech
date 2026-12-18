"""Install record + complete uninstall, in the installer sandbox (-SandboxRoot): nothing global is
touched (no registry, no real Startup folder, no running app, no models download).

The sandbox path contains spaces and Hebrew, like a Hebrew Windows user name. Two tiny local
wheels stand in for pip packages: one is installed BEFORE the install (must survive the
uninstall), one is added DURING the install through the sandbox-only test hook (must be
removed). Python itself must never be removed."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL = os.path.join(BASE_DIR, "install.ps1")
UNINSTALL = os.path.join(BASE_DIR, "uninstall.ps1")
VERIFY = os.path.join(BASE_DIR, "tools", "verify_uninstall.ps1")
PY = sys.executable
PRE, ADDED = "readaloud-test-pre", "readaloud-test-added"


def make_wheel(name, out_dir, version="0.1"):
    mod = name.replace("-", "_")
    path = os.path.join(out_dir, f"{mod}-{version}-py3-none-any.whl")
    di = f"{mod}-{version}.dist-info"
    files = {
        f"{mod}/__init__.py": "VALUE = 1\n",
        f"{di}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        f"{di}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    with zipfile.ZipFile(path, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
        z.writestr(f"{di}/RECORD", "".join(f"{k},,\n" for k in files) + f"{di}/RECORD,,\n")
    return path


def pip_names():
    out = subprocess.run([PY, "-m", "pip", "list", "--format=json", "--disable-pip-version-check"],
                         capture_output=True, text=True).stdout
    return {p["name"].lower().replace("_", "-") for p in json.loads(out or "[]")}


def ps(script, *args, env=None):
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script, *args]
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=600)


class SandboxCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tts_install_")
        self.sandbox = os.path.join(self.tmp, "sandbox שלום עולם")  # spaces + Hebrew
        os.makedirs(self.sandbox)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.wheels = os.path.join(self.tmp, "wheels")
        os.makedirs(self.wheels)
        self.addCleanup(lambda: subprocess.run([PY, "-m", "pip", "uninstall", "-y", "-q", PRE, ADDED], capture_output=True))

    def state(self):
        with open(os.path.join(self.sandbox, "TextToSpeech", "install-state.json"), encoding="utf-8-sig") as f:
            return json.load(f)

    def install(self, extra_wheel=None):
        env = dict(os.environ)
        if extra_wheel:
            env["READALOUD_TEST_EXTRA_WHEEL"] = extra_wheel
        r = ps(INSTALL, "-SandboxRoot", self.sandbox, "-PythonExe", PY, "-TestOnly", "-NonInteractive",
               "-Components", "none", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def uninstall(self):
        return ps(UNINSTALL, "-SandboxRoot", self.sandbox, "-NonInteractive")


class TestInstallStateAndUninstall(SandboxCase):
    def test_full_cycle(self):
        subprocess.run([PY, "-m", "pip", "install", "-q", "--no-index", "--no-deps", make_wheel(PRE, self.wheels)], check=True)
        snap = os.path.join(self.tmp, "before.json")
        verify = lambda mode: ps(VERIFY, mode, "-SnapshotPath", snap, "-ScanRoots", self.sandbox, "-PythonExes", PY)
        self.assertEqual(verify("-Before").returncode, 0)

        # 1. Install records what it created and which pip packages it ADDED.
        self.install(make_wheel(ADDED, self.wheels))
        st = self.state()
        self.assertEqual(st["pip_packages_added"], [ADDED])
        self.assertIn(PRE, st["pip_packages_preexisting"])
        self.assertNotIn(ADDED, st["pip_packages_preexisting"])
        self.assertEqual(os.path.normcase(st["python"]["exe"]), os.path.normcase(PY))
        self.assertFalse(st["python"]["installed_by_installer"])
        app_dir = os.path.join(self.sandbox, "ReadAloudTTS")
        self.assertEqual(st["app_dir"], app_dir)
        self.assertTrue(os.path.isfile(os.path.join(app_dir, "main.pyw")))
        self.assertTrue(os.path.isfile(st["startup_shortcut"]))
        for p in (app_dir, os.path.join(self.sandbox, "TextToSpeech"), st["startup_shortcut"]):
            self.assertIn(p, st["created_paths"])
        self.assertEqual(verify("-After").returncode, 1)  # installed: the checker must FAIL

        # 2. Re-running the installer (upgrade/repair) keeps the record consistent.
        first = st["first_installed"]
        self.install()
        st = self.state()
        self.assertEqual(st["first_installed"], first)
        self.assertEqual(st["pip_packages_added"], [ADDED])
        self.assertNotIn(ADDED, st["pip_packages_preexisting"])

        # 3. Any registered component's models (e.g. one added later to models_manifest.json)
        #    and backups made by our rollback tools go too; unrelated folders stay.
        comp = os.path.join(self.sandbox, "TextToSpeech", "models", "future-diagram-model-1.0")
        os.makedirs(comp)
        with open(os.path.join(comp, "weights.bin"), "wb") as f:
            f.write(b"\0" * 1_000_000)
        ours = os.path.join(self.sandbox, "ReadAloudTTS-backup-20261218")
        os.makedirs(ours)
        with open(os.path.join(ours, "state.json"), "w") as f:
            json.dump({"app_dir": "x", "run_key_value": "y"}, f)
        theirs = os.path.join(self.sandbox, "ReadAloudTTS-backup-mine")
        os.makedirs(theirs)
        with open(os.path.join(theirs, "notes.txt"), "w") as f:
            f.write("user data")

        # 4. Uninstall removes exactly what was recorded.
        r = self.uninstall()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for p in (app_dir, os.path.join(self.sandbox, "TextToSpeech"), comp, ours):
            self.assertFalse(os.path.exists(p), p)
        self.assertFalse(os.path.exists(os.path.join(self.sandbox, "Startup", "ReadAloudTTS.lnk")))
        self.assertTrue(os.path.isdir(theirs))
        names = pip_names()
        self.assertNotIn(ADDED, names)
        self.assertIn(PRE, names)  # pre-existing package kept
        self.assertTrue(os.path.isfile(PY))  # Python never removed
        self.assertIn("Python was left installed", r.stdout)
        shutil.rmtree(theirs)
        self.assertEqual(verify("-After").returncode, 0, "verify_uninstall should PASS after uninstall")

    def test_uninstall_without_install_record(self):
        """Older installs have no install-state.json: the standard locations still go."""
        for d in ("ReadAloudTTS", os.path.join("TextToSpeech", "models", "piper-he-shaul-1"), "Startup"):
            os.makedirs(os.path.join(self.sandbox, d))
        open(os.path.join(self.sandbox, "Startup", "ReadAloudTTS.lnk"), "w").close()
        before = pip_names()
        r = self.uninstall()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.sandbox, "ReadAloudTTS")))
        self.assertFalse(os.path.exists(os.path.join(self.sandbox, "TextToSpeech")))
        self.assertFalse(os.path.exists(os.path.join(self.sandbox, "Startup", "ReadAloudTTS.lnk")))
        self.assertIn("Python packages are left as they are", r.stdout)
        self.assertEqual(pip_names(), before)

    def test_in_place_folder_is_never_removed(self):
        """install.ps1 -InstallInPlace runs from the user's own folder: never delete it."""
        own = os.path.join(self.tmp, "my checkout")
        os.makedirs(own)
        open(os.path.join(own, "main.pyw"), "w").close()
        data = os.path.join(self.sandbox, "TextToSpeech")
        os.makedirs(data)
        with open(os.path.join(data, "install-state.json"), "w", encoding="utf-8") as f:
            json.dump({"app_dir": None, "in_place_dir": own, "data_root": data, "python": {"exe": PY},
                       "pip_packages_added": [], "pip_packages_preexisting": [], "created_paths": {}}, f)
        r = self.uninstall()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(os.path.isfile(os.path.join(own, "main.pyw")))
        self.assertFalse(os.path.exists(data))

    def test_protected_and_shallow_paths_are_refused(self):
        """Even a corrupted record cannot make the uninstaller delete a shallow folder."""
        drive = os.path.splitdrive(self.tmp)[0] + os.sep
        shallow = os.path.join(drive, f"tts_guard_test_{os.getpid()}")  # depth 2: must be refused
        os.makedirs(shallow, exist_ok=True)
        self.addCleanup(shutil.rmtree, shallow, True)
        data = os.path.join(self.sandbox, "TextToSpeech")
        os.makedirs(data)
        with open(os.path.join(data, "install-state.json"), "w", encoding="utf-8") as f:
            json.dump({"app_dir": shallow, "data_root": data, "python": {"exe": PY}, "pip_packages_added": [],
                       "pip_packages_preexisting": [], "created_paths": {shallow: {"why": "test"}}}, f)
        r = self.uninstall()
        self.assertTrue(os.path.isdir(shallow), r.stdout)
        self.assertIn("Refusing to remove a protected location", r.stdout + r.stderr)


class TestCleanPcEntryPoints(SandboxCase):
    def test_install_bat_works_under_restricted_execution_policy(self):
        env = dict(os.environ, PSExecutionPolicyPreference="Restricted")
        # Control: a plain script run is blocked by that policy...
        blocked = subprocess.run(["powershell", "-NoProfile", "-File", INSTALL, "-SandboxRoot", self.sandbox,
                                  "-PythonExe", PY, "-TestOnly", "-NonInteractive", "-Components", "none"],
                                 capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=300)
        self.assertNotEqual(blocked.returncode, 0)
        # ...but install.bat bypasses it for its own process, and passes its arguments through.
        r = subprocess.run(["cmd", "/c", os.path.join(BASE_DIR, "install.bat"), "-SandboxRoot", self.sandbox,
                            "-PythonExe", PY, "-TestOnly", "-NonInteractive", "-Components", "none"],
                           input="\r\n\r\n", capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=env, timeout=600)
        self.assertIn("Installation Complete", r.stdout, r.stdout[-2000:] + r.stderr)
        self.assertTrue(os.path.isfile(os.path.join(self.sandbox, "ReadAloudTTS", "main.pyw")))

    def test_readme_one_line_install_needs_no_git(self):
        with open(os.path.join(BASE_DIR, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        block = readme.split("### ⚡ Super Fast", 1)[1].split("```powershell", 1)[1].split("```", 1)[0]
        self.assertNotIn("git ", block)
        for needed in ("Tls12", "Invoke-WebRequest", "-UseBasicParsing", "archive/refs/heads/master.zip",
                       "Expand-Archive", "TextToSpeech-master\\install.bat", "ReadAloudTTS-setup"):
            self.assertIn(needed, block)
        env = dict(os.environ, ONELINER=block.strip())
        parse = subprocess.run(["powershell", "-NoProfile", "-Command",
                                "$e=@(); [System.Management.Automation.Language.Parser]::ParseInput($env:ONELINER,[ref]$null,[ref]$e) | Out-Null; $e.Count"],
                               capture_output=True, text=True, env=env)
        self.assertEqual(parse.stdout.strip(), "0")
        with open(UNINSTALL, encoding="ascii") as f:
            self.assertIn('"ReadAloudTTS-setup*"', f.read())  # its leftover folder is cleaned up


class TestUninstallerNeverRemovesPython(unittest.TestCase):
    def test_scripts_are_ascii(self):
        """Windows PowerShell 5.1 reads BOM-less scripts as ANSI: keep every script ASCII."""
        for rel in ("install.ps1", "uninstall.ps1", "stop.ps1", os.path.join("tools", "verify_uninstall.ps1"),
                    "install.bat", "uninstall.bat", "start.bat", "stop.bat"):
            with open(os.path.join(BASE_DIR, rel), "rb") as f:
                self.assertTrue(f.read().isascii(), rel)

    def test_scripts_ship_with_crlf(self):
        """GitHub ZIP downloads (the one-line install) serve files as the repo's attributes say:
        cmd.exe misparses LF-only batch files, so .bat/.ps1 must be eol=crlf."""
        if shutil.which("git") is None or not os.path.isdir(os.path.join(BASE_DIR, ".git")) and \
                not os.path.isfile(os.path.join(BASE_DIR, ".git")):
            self.skipTest("not a git checkout")
        files = ["install.bat", "uninstall.bat", "start.bat", "stop.bat", "install.ps1", "uninstall.ps1",
                 "stop.ps1", "tools/verify_uninstall.ps1"]
        out = subprocess.run(["git", "check-attr", "eol", "--", *files], cwd=BASE_DIR, capture_output=True, text=True).stdout
        for f in files:
            self.assertIn(f"{f}: eol: crlf", out)

    def test_static(self):
        with open(UNINSTALL, encoding="ascii") as f:
            src = f.read()
        self.assertIn('@("pip", "setuptools", "wheel")', src)
        lowered = src.lower()
        for forbidden in ("programs\\python", "python.exe\" -force", "remove-item -literalpath $python",
                          "/uninstall\" + \" python", "winget uninstall"):
            self.assertNotIn(forbidden, lowered)
        # The only uninstall the script runs is pip for recorded packages (and the VC++ runtime).
        self.assertIn("-m pip uninstall -y @toRemove", src)


if __name__ == "__main__":
    unittest.main()
