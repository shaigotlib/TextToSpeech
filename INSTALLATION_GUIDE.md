# Read Aloud Desktop Utility — Installation Guide

Complete reference for installing, upgrading, repairing, verifying, and cleanly uninstalling the **Read Aloud Desktop Utility** on Windows.

For the full feature overview, shortcuts, privacy details, and known limitations, see **[README.md](README.md)**.

---

## 1. System Requirements

- **OS:** Windows 10 or Windows 11 (x64). Works on a brand-new PC with no Git, no Python, and no administrator account required.
- **Python 3.10+:** If missing (or if only the broken Microsoft Store `python.exe` stub exists), the installer offers to download and install **Python 3.12.10** from `python.org` **for your user only** (SHA-256 and Authenticode signature verified, no admin rights; `winget --scope user` fallback). Existing python.org or Microsoft Store Python 3.10+ installations are reused as-is.
- **User paths:** User names containing spaces, Hebrew, or other non-ASCII characters are fully supported.
- **Disk space:** ~10 MB for the app itself, plus whichever optional offline components you approve below (free space is verified before every download).
- **Network:** Required **during installation only** (for Python, pip packages, and optional models). Once installed, the app runs 100% offline.
- **ARM64 note:** On Windows 11 ARM64, x64 Python runs via Windows x64 emulation and all features work (slightly slower). On Windows 10 ARM64, x64 Python cannot run, so only an existing ARM64 Python can be used and optional compiled packages may not be available.

---

## 2. Installation Methods

### Option A: Single PowerShell Command (Recommended)

Open **PowerShell** (`Win + X` → **Terminal** or **PowerShell**) and run:

```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; $d = "$env:TEMP\ReadAloudTTS-setup"; Invoke-WebRequest https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip -OutFile "$d.zip" -UseBasicParsing; Expand-Archive "$d.zip" $d -Force; & "$d\TextToSpeech-master\install.bat"
```

### Option B: Download ZIP & Double-Click

1. Download [master.zip](https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip) and extract it.
2. Double-click **`install.bat`**. It automatically bypasses PowerShell's `Restricted` execution policy for the installation process. If Windows SmartScreen appears, click **More info → Run anyway**.

### Option C: PowerShell (From a Local Folder or Git Clone)

```powershell
git clone https://github.com/shaigotlib/TextToSpeech.git
cd TextToSpeech
.\install.ps1
```

*(If PowerShell blocks script execution: `powershell -ExecutionPolicy Bypass -File .\install.ps1`)*

---

## 3. What the Installer Does (Step by Step)

1. **Python 3.10+ check:** Detects installed Python interpreters while ignoring empty Windows Store alias stubs. If Python is missing or older than 3.10, prompts before installing Python 3.12.10 alongside it (never overwrites existing installations without consent).
2. **pip & required dependency (`pywin32`):** Verifies `pip` and `pywin32` and asks permission before installing anything missing. Pip runs with `--no-cache-dir` and `--no-warn-script-location` so no download cache or PATH warnings are left behind.
3. **Windows SAPI5 voices & Visual C++ runtime:** Checks that Windows Speech Synthesis (SAPI5) is available. If an optional component requires the Microsoft Visual C++ 2015–2022 (x64) runtime and it is missing, offers to install the Microsoft-signed redistributable (Windows prompts for administrator approval).
4. **Optional offline components:** Lists each component's purpose, download/disk size, Python packages, and license, then prompts individually:

   | Component | What it adds | Download | On disk (models + packages) | Default prompt |
   | :--- | :--- | :--- | :--- | :--- |
   | `hebrew-voice` | Natural neural Hebrew voice (Piper `"shaul"` + `renikud`). Without it, Hebrew uses the Windows voice Asaf. | 84 MB | ~195 MB (84 MB models + `numpy`, `onnxruntime`, `hebrew-num2words`) | **Yes** (`[Y/n]`) |
   | `translation` | Offline Hebrew ↔ English translation for `Ctrl + Alt + T` (Opus-MT). | 798 MB (converted locally to 331 MB) | ~390 MB (331 MB models + `ctranslate2`, `sentencepiece`) | **Yes** (`[Y/n]`) |
   | `translation-gemma` | Higher-quality English → Hebrew translation (TranslateGemma-4B via local `llama.cpp`). Requires `translation`. Uses ~4.6 GB RAM while translating; starts in ~3–6 s instead of ~1 s. | 2.5 GB | ~2.6 GB | **No** (`[y/N]`) |
   | `image-labels` | Offline Hebrew & English OCR for pictures (`tesserocr` + `tessdata_best`) and screen-image / unselectable-UI lookup via Windows UI Automation (`comtypes`, `pillow`). | ~45 MB (19 MB models + packages) | ~45 MB | **Yes** (`[Y/n]`) |
   | `diagram-reading` | Full local descriptions of diagrams, photos, and text-heavy images (Qwen3.5-4B + `llama.cpp` + Tesseract OCR) in English or Hebrew. Uses ~4 GB RAM while describing; ~8–20 s per diagram and ~50–80 s per text image on CPU. | 3.5 GB (3,460 MB) | ~3.5 GB (3,505 MB) | **No** (`[y/N]`) |
   | `diagram-reading-cuda` | NVIDIA CUDA 12.4 acceleration for diagram reading (~2–6 s per picture). Offered only after selecting `diagram-reading` on systems with an NVIDIA GPU (≥ 6 GB VRAM) and a CUDA 12.4+ driver. | 0.8 GB (787 MB) | ~1.4 GB (1,455 MB) | **Yes** (`[Y/n]`) |
   | `voice-commands` | Offline speech-to-text for `Ctrl + Alt + L` voice requests about the focused window (Whisper `large-v3-turbo` int8 via `ctranslate2`, English & Hebrew). Uses ~1.2 GB RAM while listening (unloaded when idle). | 0.8 GB (815 MB) | ~0.8 GB (815 MB) | **No** (`[y/N]`) |

   Example diagram-reading prompt:
   ```text
   [Optional] Diagram reading (offline) - about 3.5 GB download
     Describes pictures in selected text or under the mouse pointer: diagrams (blocks, arrows, flow), photos, and images that are mostly text such as HR flyers (all their text is read, Hebrew and English). Descriptions are spoken in English or Hebrew. Uses a local AI model (Qwen3.5-4B) and Tesseract OCR. Nothing is sent over the internet.
     Download: 3460 MB   Disk: 3505 MB   Python packages: pillow, comtypes, tesserocr==2.13.0
     Memory while in use: about 4 GB
     Speed: about 8-20 seconds per diagram and 50-80 seconds per picture full of text on the processor (about 2-6 seconds with a supported NVIDIA graphics card, +1.4 GB extra download)
     Install diagram reading? [y/N]:
   ```

   **Download reliability & security:**
   - Every file is fetched from a pinned Hugging Face commit or GitHub release URL, verified by exact byte size and **SHA-256 checksum**, and atomically moved into `%LOCALAPPDATA%\TextToSpeech\models\<name>-<version>\` only when complete (nothing is ever half-installed).
   - If Python's bundled OpenSSL store cannot verify a newly rolled-over root or intermediate certificate on Windows, the downloader automatically falls back to Windows' native **Schannel TLS** stack (full certificate verification + SHA-256 verification).
   - If the connection drops, re-run `install.bat`: partial downloads **resume automatically**.
   - If a component fails to install, any component that depends on it (for example `diagram-reading-cuda` when `diagram-reading` fails) is automatically skipped, and the rest of the app still installs cleanly.
5. **Diagram reading self-test** (when `diagram-reading` is installed): Runs a bundled 9-arrow test flowchart through each installed runtime (NVIDIA GPU first, then CPU) and saves the verified device choice to `%LOCALAPPDATA%\TextToSpeech\diagram\selftest.json`. If the GPU produces inaccurate arrows while the CPU passes, CPU is pinned automatically until the NVIDIA driver updates.
6. **Deploy & Auto-Start:** Copies the app to `%LOCALAPPDATA%\ReadAloudTTS`, creates one Startup-folder shortcut (`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\ReadAloudTTS.lnk`), removes any duplicate legacy `HKCU\...\Run` entry or legacy `edge-tts` package from older versions, and records everything created or added in `%LOCALAPPDATA%\TextToSpeech\install-state.json`.
7. **Restart service:** Stops any running instance cleanly and starts the updated background utility via `pythonw.exe`.

---

## 4. Upgrading, Repairing & Unattended Installs

- **Add components or upgrade later:** Re-run `install.bat`. Already-installed components are detected and skipped (declining a prompt never removes an installed component).
- **Verify & repair model files:** Run `install.bat -Repair` (or `.\install.ps1 -Repair`) to re-check every installed model file against its SHA-256 checksum and reinstall anything corrupted.
- **Unattended installation flags:**
  - `.\install.ps1 -NonInteractive` — approves required prerequisites only and **never downloads optional components**.
  - `.\install.ps1 -NonInteractive -Components hebrew-voice,translation,image-labels,diagram-reading,diagram-reading-cuda,voice-commands` — installs the specified components without prompts (`diagram-reading-cuda` is automatically skipped if no eligible NVIDIA GPU is present; use `-Components none` to install no optional components).
  - `.\install.ps1 -UpdateDependencies` — prompts to upgrade already-installed required pip packages.
  - `.\install.ps1 -NoLaunch` — deploys and configures everything without starting the background process.

---

## 5. Post-Install Verification

1. **Selected text:** Highlight text in any app and press **`Ctrl + Alt + R`**.
2. **Unselectable UI control:** With nothing selected, hover over a button or dropdown label (such as a toolbar button or file-changes pill) and press **`Ctrl + Alt + R`**.
3. **Translation:** Highlight an English sentence, switch your keyboard layout to Hebrew, and press **`Ctrl + Alt + T`** (press again to stop).
4. **Image / diagram reading:** Hover over a diagram in Chrome/Edge (or capture one with `Win + Shift + S`) with nothing selected and press **`Ctrl + Alt + R`**.
5. **Focused window overview & voice commands:** Focus Notepad, File Explorer, or Outlook and press **`Ctrl + Alt + D`** for a high-level layout description; press **`Ctrl + Alt + L`** (if `voice-commands` is installed) — you should hear *"Listening."* / *"מקשיב."* — ask *"read the first paragraph"* (or open a menu and ask *"read the submenu"*), then press **`Ctrl + Alt + L`** again or wait 30 seconds to confirm *"Stop listening."* / *"מפסיק להקשיב."*.
6. **Logs:** Inspect `%LOCALAPPDATA%\ReadAloudTTS\read_aloud.log` to confirm which Hebrew voice (`Piper` or `Asaf`), translator, and diagram device (`cuda` or `cpu`) loaded.

To verify auto-start, press `Win + R`, type `shell:startup`, and confirm **`ReadAloudTTS.lnk`** is present.

---

<a id="6-uninstall"></a>
## 6. Clean Uninstall

Double-click **`uninstall.bat`** (in `%LOCALAPPDATA%\ReadAloudTTS` or in your setup folder), or run `.\uninstall.ps1`. Using `%LOCALAPPDATA%\TextToSpeech\install-state.json`, it removes:

- Running app and any `llama-server` helper processes
- `%LOCALAPPDATA%\ReadAloudTTS` (application files and `read_aloud.log`)
- `%LOCALAPPDATA%\TextToSpeech` (all downloaded component models, diagram self-test records/logs, `settings.json`, `install-state.json`, plus any Store-Python virtualized copies)
- The Startup-folder shortcut and any legacy `HKCU\...\Run\ReadAloudTTS` entry
- Only the Python packages **added by this installer** (your pre-existing packages are never touched)
- The Microsoft Visual C++ runtime **only if installed by this installer** (asks first; pass `-KeepVCRuntime` to keep it)
- Installer/app temporary files including `%TEMP%\ReadAloudTTS-setup`

**Python itself is never removed** (uninstall it via **Settings → Apps** if you no longer need it).

### Verifying Zero Leftovers

```powershell
# Before installing:
powershell -ExecutionPolicy Bypass -File tools\verify_uninstall.ps1 -Before
# After uninstalling:
powershell -ExecutionPolicy Bypass -File tools\verify_uninstall.ps1 -After
```

The script reports any remaining files and ends with **PASS** or **FAIL**.

---

## 7. Install Troubleshooting

- **Download interrupted or TLS/network error:** Re-run `install.bat` — verified files are reused and partial downloads resume. If a corporate firewall/proxy blocks Hugging Face or GitHub Releases, check your proxy/system clock and retry.
- **Not enough free disk space:** The installer checks free space before each component and skips components that do not fit without failing the rest of the install.
- **PowerShell script execution blocked:** Use `install.bat` (which bypasses the policy for that single run) or run `powershell -ExecutionPolicy Bypass -File .\install.ps1`.
- **Runtime issues (hotkeys, passthrough, voices, GPU verification):** See the **Troubleshooting** and **Known Limitations** sections in **[README.md](README.md)**.
