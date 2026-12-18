# Read Aloud Desktop Utility - Installation Guide

A lightweight background Windows utility that reads aloud any selected text with **`Ctrl + Alt + R`**, and translates it between Hebrew and English and reads the translation with **`Ctrl + Alt + T`**. Everything runs on your computer: the app makes no network calls. Only the installer downloads anything, and only what you approve.

For the full feature list, shortcuts, privacy details and known limitations, see the [README](README.md).

---

## 1. Requirements

- Windows 10 or 11.
- Python 3.10 or newer (the installer offers to install it if it is missing).
- About 10 MB for the app itself, plus the optional components you choose (below).
- Internet access **during installation only** (for Python packages and the optional models you choose). After that the app works fully offline.

---

## 2. Install

### Option A: Double-Click (Easiest)
Double-click **`install.bat`** in the project folder. It bypasses PowerShell execution policies for this one run and walks you through everything.

### Option B: PowerShell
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

1. **Python**: finds Python 3.10+; if it is missing or older, it asks before installing Python 3.10 (via `winget`, or the official python.org installer). It never replaces your existing Python.
2. **pip and `pywin32`**: checks them and asks before installing anything missing.
3. **Windows voices**: checks that the Windows speech engine (SAPI5) has voices.
4. **Optional offline components**: for each one it shows what it does, the download size, the disk size, the extra Python packages and the license, then asks you:

   | Component | What it adds | Download | On disk | Default answer |
   |---|---|---|---|---|
   | `hebrew-voice` | Natural Hebrew voice (Piper "shaul" + renikud pronunciation model). Without it Hebrew is read by the Windows voice Asaf. | 84 MB | ~195 MB (models 81 MB + onnxruntime/numpy) | Yes |
   | `translation` | `Ctrl+Alt+T` translation Hebrew ↔ English (Opus-MT). Without it, `Ctrl+Alt+T` says "Translation is not installed." | 798 MB (converted on your computer to 331 MB) | ~390 MB (models 316 MB + ctranslate2/sentencepiece) | Yes |
   | `translation-gemma` | Higher-quality English → Hebrew translation (TranslateGemma-4B, run by a local llama.cpp helper). Needs `translation`. Uses about **4.6 GB of RAM** while translating (released after 10 idle minutes), and speech starts about **3-6 s** after `Ctrl+Alt+T` instead of about 1 s. | 2.5 GB | ~2.6 GB | **No** |

   Every file is downloaded from a pinned source (a fixed Hugging Face commit, or the llama.cpp GitHub release) and verified against a sha256 checksum before use. Models go to `%LOCALAPPDATA%\TextToSpeech\models\<name>-<version>\`. If a download fails, the app still installs and works without that component.
5. **Deploys the app** to `%LOCALAPPDATA%\ReadAloudTTS` and sets up **auto-start** with one Startup-folder shortcut, `ReadAloudTTS.lnk` (a duplicate `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` entry left by older versions is removed). If an older version installed the `edge-tts` package for its online voice, it is uninstalled.
6. **Restarts** any running instance with the new version.

### Adding or changing components later
Run `install.bat` again. Installed components are shown as "Already installed"; answer **Yes** for any you want to add.

### Unattended installs
- `.\install.ps1 -NonInteractive` approves the required steps but **never downloads optional components**.
- Choose components explicitly: `.\install.ps1 -NonInteractive -Components hebrew-voice,translation` (or `-Components none`).
- `.\install.ps1 -UpdateDependencies` offers to update already-installed Python packages.

---

## 3. Check that it works

1. Select some text in any app and press **`Ctrl + Alt + R`**.
2. Select an English sentence, switch your keyboard to Hebrew, and press **`Ctrl + Alt + T`**: you should hear it in Hebrew.
3. `read_aloud.log` in `%LOCALAPPDATA%\ReadAloudTTS` records which Hebrew voice (Piper or Asaf) and which translator were loaded.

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

Double-click **`uninstall.bat`** (or run `.\uninstall.ps1`). It stops the app, removes the auto-start shortcut (and any legacy registry Run entry), deletes `%LOCALAPPDATA%\ReadAloudTTS`, and deletes the downloaded models in `%LOCALAPPDATA%\TextToSpeech`. Python and the pip packages are left in place.

---

## 7. Troubleshooting

- **Hotkeys stopped working after hibernate**: run `stop.bat`, then `start.bat` (or reboot).
- **`Ctrl+Alt+R` / `Ctrl+Alt+T` go to the app instead of reading**: Passthrough Mode is on. Press `Ctrl + Alt + \` again (or use the tray icon's **Enable Hotkeys**).
- **`Ctrl+Alt+T` inserts ™ in Word / opens "Surround with" in JetBrains IDEs**: press `Ctrl + Alt + \` to hand the shortcut to that app, and again to take it back.
- **"Translation is not installed."**: run `install.bat` again and choose the `translation` component.

---

## ⚖️ License

The project itself is free for **non-commercial** use (see `LICENSE`). The optional models have their own licenses, listed in the README. In particular the Piper Hebrew voice is **non-commercial only, under the IPBC terms (no political or broadcast use)**, Opus-MT is CC-BY-4.0 / Apache-2.0, and TranslateGemma is under the Gemma Terms of Use.

---

## 📖 Quick Guides
- **English Guide**: [wher-and-how-to-get-it-eng.md](wher-and-how-to-get-it-eng.md)
- **מדריך בעברית**: [wher-and-how-to-get-it-heb.md](wher-and-how-to-get-it-heb.md)
