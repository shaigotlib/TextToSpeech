# Read Aloud Desktop Utility - Installation Guide

A lightweight background Windows utility that reads aloud any selected text with **`Ctrl + Alt + R`**, and translates it between Hebrew and English and reads the translation with **`Ctrl + Alt + T`**. Everything runs on your computer: the app makes no network calls. Only the installer downloads anything, and only what you approve.

For the full feature list, shortcuts, privacy details and known limitations, see the [README](README.md).

---

## 1. Requirements

- Windows 10 or 11 (x64). A brand-new computer with nothing installed is fine: no administrator account, no Git, no Python needed in advance.
- Python 3.10 or newer. If there is none (or only the Microsoft Store "python" shortcut), the installer offers to install **Python 3.12.10 from python.org for your user only** (no administrator rights). An existing Store or python.org Python is used as is. Python is never removed by the uninstaller.
- User names with spaces or Hebrew/other non-ASCII letters are supported.
- About 10 MB for the app itself, plus the optional components you choose (below). The installer checks the free space before each download.
- Internet access **during installation only** (Python, Python packages and the optional models you choose). After that the app works fully offline.
- **ARM64:** on Windows 11 the x64 Python runs through Windows' x64 emulation and everything works (a little slower). Windows 10 on ARM cannot run x64 Python: only an existing ARM64 Python can be used, and the optional components may not install there.

---

## 2. Install

### Option A: One PowerShell command (nothing else needed)
Open **PowerShell** and paste:
```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; $d = "$env:TEMP\ReadAloudTTS-setup"; Invoke-WebRequest https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip -OutFile "$d.zip" -UseBasicParsing; Expand-Archive "$d.zip" $d -Force; & "$d\TextToSpeech-master\install.bat"
```

### Option B: Double-Click
Download and extract the ZIP, then double-click **`install.bat`** in the folder. It bypasses the PowerShell script policy for this one run (so it also works where scripts are "Restricted") and walks you through everything. If Windows shows "Windows protected your PC", choose **More info → Run anyway**.

### Option C: PowerShell
1. Open **PowerShell** in the project folder, for example:
   ```powershell
   cd "$HOME\TextToSpeech"
   ```
2. Run the installer:
   ```powershell
   .\install.ps1
   ```
   *(If script execution is blocked: `powershell -ExecutionPolicy Bypass -File .\install.ps1`)*

### What the installer does, step by step

1. **Python**: finds Python 3.10+; if it is missing or older, it asks before installing Python 3.12.10 from python.org (sha256- and signature-checked, per-user, no administrator rights; `winget --scope user` as a fallback). It never replaces your existing Python.
2. **pip and `pywin32`**: checks them and asks before installing anything missing (pip runs without a download cache, so nothing is left behind).
3. **Windows voices**: checks that the Windows speech engine (SAPI5) has voices. **Visual C++ runtime**: if a component you chose needs it and it is missing, it offers to install it from Microsoft (signature-checked; Windows asks for administrator approval).
4. **Optional offline components**: for each one it shows what it does, the download size, the disk size, the extra Python packages and the license, then asks you:

   | Component | What it adds | Download | On disk | Default answer |
   |---|---|---|---|---|
   | `hebrew-voice` | Natural Hebrew voice (Piper "shaul" + renikud pronunciation model). Without it Hebrew is read by the Windows voice Asaf. | 84 MB | ~195 MB (models 81 MB + onnxruntime/numpy) | Yes |
   | `translation` | `Ctrl+Alt+T` translation Hebrew ↔ English (Opus-MT). Without it, `Ctrl+Alt+T` says "Translation is not installed." | 798 MB (converted on your computer to 331 MB) | ~390 MB (models 316 MB + ctranslate2/sentencepiece) | Yes |
   | `translation-gemma` | Higher-quality English → Hebrew translation (TranslateGemma-4B, run by a local llama.cpp helper). Needs `translation`. Uses about **4.6 GB of RAM** while translating (released after 10 idle minutes), and speech starts about **3-6 s** after `Ctrl+Alt+T` instead of about 1 s. | 2.5 GB | ~2.6 GB | **No** |
   | `image-labels` | Reads the text in images and diagrams in a selection offline, in Hebrew and English ("Image with labels: ..."), with Tesseract OCR (the `tesserocr` package and the pinned `tessdata_best` Hebrew + English models), and finds pictures on screen. Without it images are announced as "Image." and the app says "Image label reading is not installed." | ~45 MB | ~45 MB | Yes |
   | `diagram-reading` | Describes pictures in a selection or under the mouse pointer, in English or Hebrew: diagrams (blocks, arrows, flow), photos, and pictures that are mostly text such as HR flyers (all their text is read) with a local AI model (Qwen3.5-4B, run by llama.cpp) and Tesseract OCR (Hebrew + English). About **4 GB of RAM** while describing; about **8-20 s per diagram** and **50-80 s per text picture** on the processor. Nothing is sent over the internet. | 3.5 GB | ~3.5 GB | **No** |
   | `diagram-reading-cuda` | NVIDIA acceleration for diagram reading: about **2-6 s per picture**. Asked only after you choose `diagram-reading`, and only if `nvidia-smi` finds an NVIDIA card with at least 6 GB of memory and a driver for CUDA 12.4 or newer (`Also install NVIDIA acceleration (+1.4 GB)? [Y/n]`). | 0.8 GB | ~1.4 GB | Yes |

   Every file is downloaded from a pinned source (a fixed Hugging Face commit, or the llama.cpp GitHub release) and verified against a sha256 checksum before use. Models go to `%LOCALAPPDATA%\TextToSpeech\models\<name>-<version>\`, and only appear there once complete and verified (nothing is ever half-installed). The free disk space is checked first. If the internet drops or a download fails, the app still installs and works without that component; **run `install.bat` again and the download resumes where it stopped**.
   The diagram reading prompt looks like this:
   ```
   [Optional] Diagram reading (offline) - about 3.5 GB download
     Describes pictures in selected text or under the mouse pointer: diagrams (blocks, arrows, flow), photos, and images that are mostly text such as HR flyers (all their text is read, Hebrew and English). Descriptions are spoken in English or Hebrew. Uses a local AI model (Qwen3.5-4B) and Tesseract OCR. Nothing is sent over the internet.
     Download: 3441 MB   Disk: 3474 MB   Python packages: pillow
     Memory while in use: about 4 GB
     Speed: about 8-20 seconds per diagram and 50-80 seconds per picture full of text on the processor (about 2-6 seconds with a supported NVIDIA graphics card, +1.4 GB extra download)
     Install diagram reading? [y/N]
   ```
5. **Diagram reading self-test** (only if you installed diagram reading): the installer describes a bundled test flowchart with each installed build (NVIDIA first, then the processor) and checks all 9 arrows. If the NVIDIA build gets it wrong and the processor gets it right, the processor is used from then on (the app repeats the NVIDIA test after a graphics driver update). The result is kept in `%LOCALAPPDATA%\TextToSpeech\diagram\selftest.json`.
6. **Deploys the app** to `%LOCALAPPDATA%\ReadAloudTTS` and sets up **auto-start** with one Startup-folder shortcut, `ReadAloudTTS.lnk` (a duplicate `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` entry left by older versions is removed). If an older version installed the `edge-tts` package for its online voice, it is uninstalled.
7. **Restarts** any running instance with the new version.

### Adding components, upgrading, repairing
Run `install.bat` again (for example from a newer download). Finished steps are skipped, installed components are shown as "Already installed" (declining a component never removes one you already have), and anything missing or broken is reinstalled. `install.bat -Repair` also re-checks every model file against its checksum.

Everything the installer creates or adds is recorded in `%LOCALAPPDATA%\TextToSpeech\install-state.json` (folders, shortcut, models, the pip packages it added, the Visual C++ runtime if it installed it). The uninstaller removes exactly that.

### Unattended installs
- `.\install.ps1 -NonInteractive` approves the required steps but **never downloads optional components**.
- Choose components explicitly: `.\install.ps1 -NonInteractive -Components hebrew-voice,translation,image-labels,diagram-reading` (or `-Components none`). `diagram-reading-cuda` is skipped on computers without a suitable NVIDIA card.
- `.\install.ps1 -UpdateDependencies` offers to update already-installed Python packages.

---

## 3. Check that it works

1. Select some text in any app and press **`Ctrl + Alt + R`**.
2. Select an English sentence, switch your keyboard to Hebrew, and press **`Ctrl + Alt + T`**: you should hear it in Hebrew. Press **`Ctrl + Alt + T`** again while it speaks: it stops (like `Ctrl + Alt + R`) and does not start a new translation.
3. Copy a diagram with `Win + Shift + S` and, with nothing selected, press **`Ctrl + Alt + R`** within a minute: you should hear its labels, or, with diagram reading installed, *"Describing image..."* (on the processor) and then *"Diagram."* with a summary and every connection. A flyer full of text is read as *"Image with text."* followed by all its text.
4. `read_aloud.log` in `%LOCALAPPDATA%\ReadAloudTTS` records which Hebrew voice (Piper or Asaf) and which translator were loaded.

If Hebrew sounds robotic, the `hebrew-voice` component isn't installed (or failed to load): Asaf is being used. If you hear "No Hebrew voice is installed.", add the Windows Hebrew voice in **Settings → Time & language → Speech → Add voices**, or install the `hebrew-voice` component.

---

## 4. Start, stop and auto-start

- **Start**: double-click `start.bat` (or run `pythonw main.pyw`).
- **Stop without uninstalling**: double-click `stop.bat` (or run `.\stop.ps1`). Auto-start stays configured.
- **Auto-start** uses a single Startup-folder shortcut (the duplicate `HKCU\...\Run` entry that older versions added is removed); a single-instance lock prevents duplicates. To see the shortcut: `Win + R` → `shell:startup`.

---

## 5. Optional settings

Advanced options live in `%LOCALAPPDATA%\TextToSpeech\settings.json` (all keys optional; restart the app after editing). For example, to keep an installed TranslateGemma unused:
```json
{"translation_gemma_enabled": false}
```
The available keys and their defaults are listed in `src/settings.py`.

---

## 6. Uninstall

Double-click **`uninstall.bat`** (in `%LOCALAPPDATA%\ReadAloudTTS` or the folder you installed from). Using the install record, it removes:
- the running app and any TranslateGemma helper process, the app folder `%LOCALAPPDATA%\ReadAloudTTS` (with its log)
- `%LOCALAPPDATA%\TextToSpeech`: the models of every installed component (including the diagram model and the llama.cpp CPU/NVIDIA builds), the diagram self-test results and logs, `settings.json` and the install record, plus any copy a Microsoft Store Python kept in its private storage
- the Startup shortcut and the legacy `HKCU\...\Run` entry of older versions
- the Python packages the installer **added** (packages that were there before are kept)
- the Microsoft Visual C++ runtime, if the installer installed it (it asks; `-KeepVCRuntime` keeps it)
- the app's temporary files and the `%TEMP%\ReadAloudTTS-setup` folder of the one-command install

**Python is never removed**, even if the installer installed it; remove it in **Settings → Apps** if nothing else needs it. The folder or ZIP you downloaded is yours to delete.

### Checking that nothing is left
```powershell
# before installing:
powershell -ExecutionPolicy Bypass -File tools\verify_uninstall.ps1 -Before
# ... install, use, uninstall ...
powershell -ExecutionPolicy Bypass -File tools\verify_uninstall.ps1 -After
```
`-After` lists every leftover with its size and ends with **PASS** (nothing from Read Aloud left) or **FAIL**. Python folders are listed as "kept by design"; other new files are listed separately, since other programs and Windows also create files.

---

## 7. Troubleshooting

- **Hotkeys stopped working after hibernate**: run `stop.bat`, then `start.bat` (or reboot).
- **`Ctrl+Alt+R` / `Ctrl+Alt+T` go to the app instead of reading**: Passthrough Mode is on. Press `Ctrl + Alt + \` again (or use the tray icon's **Enable Hotkeys**).
- **`Ctrl+Alt+T` inserts ™ in Word / opens "Surround with" in JetBrains IDEs**: press `Ctrl + Alt + \` to hand the shortcut to that app, and again to take it back.
- **"Translation is not installed."**: run `install.bat` again and choose the `translation` component.
- **"Image label reading is not installed."**: run `install.bat` again and choose `image-labels`.
- **"Diagram reading is not installed."**: run `install.bat` again and answer `y` to *Install diagram reading?*. The labels are read meanwhile.
- **"Diagram reading is off. Reading labels only."**: `settings.json` has `"image_description": {"engine": "off"}`; remove it (or set `"local"`) to use the diagram model.
- **"Image description failed."** or slow descriptions with an NVIDIA card: see `read_aloud.log` and `%LOCALAPPDATA%\TextToSpeech\diagram\llama_server_*.log` (they say whether the card was verified, or why the processor was used, for example a driver older than CUDA 12.4).
- **"Image off screen, skipped."** (web pages, Teams, PDFs): those pictures are taken from the screen, so they must be visible in the window when you press `Ctrl + Alt + R`; scroll them into view and press it again. If a picture is never found (for example in the Adobe Acrobat desktop app), use `Win + Shift + S` and then `Ctrl + Alt + R` within a minute, with nothing selected. "Image." only (no description) means the `image-labels` component (which includes the screen-reading support) is not installed.

---

## ⚖️ License

The project itself is free for **non-commercial** use (see `LICENSE`). The optional models have their own licenses, listed in the README. In particular the Piper Hebrew voice is **non-commercial only, under the IPBC terms (no political or broadcast use)**, Opus-MT is CC-BY-4.0 / Apache-2.0, and TranslateGemma is under the Gemma Terms of Use.

---

## 📖 Quick Guides
- **English Guide**: [wher-and-how-to-get-it-eng.md](wher-and-how-to-get-it-eng.md)
- **מדריך בעברית**: [wher-and-how-to-get-it-heb.md](wher-and-how-to-get-it-heb.md)
