# Read Aloud Desktop Utility — Quick-Start Guide (English)

A lightweight Windows background utility that reads aloud selected text (and inline images) with **`Ctrl + Alt + R`**, translates Hebrew ↔ English and reads the translation with **`Ctrl + Alt + T`**, describes the focused window with **`Ctrl + Alt + D`**, listens for offline voice requests about the focused window with **`Ctrl + Alt + L`**, and reads **unselectable UI elements** or **pictures** directly under your mouse pointer. Everything runs **100% locally** with no network calls at runtime.

- **Full documentation & troubleshooting:** [README.md](README.md)
- **Detailed installation, repair & uninstall guide:** [INSTALLATION_GUIDE.md](INSTALLATION_GUIDE.md)
- **Repository:** [https://github.com/shaigotlib/TextToSpeech](https://github.com/shaigotlib/TextToSpeech)
- **Direct ZIP download:** [https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip](https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip)

---

## ⚡ 1-Line PowerShell Install (No Git or Python Needed)

Open **PowerShell** (`Win + X` → **Terminal** or **PowerShell**) and paste:

```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; $d = "$env:TEMP\ReadAloudTTS-setup"; Invoke-WebRequest https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip -OutFile "$d.zip" -UseBasicParsing; Expand-Archive "$d.zip" $d -Force; & "$d\TextToSpeech-master\install.bat"
```

### Manual Install Options

- **ZIP (no Git):** Download and extract [master.zip](https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip), then double-click **`install.bat`**.
- **Git:**
  ```powershell
  git clone https://github.com/shaigotlib/TextToSpeech.git
  cd TextToSpeech
  .\install.ps1
  ```

### What the Installer Offers

After verifying Python 3.10+ (installing Python 3.12.10 per-user without admin rights if needed) and `pywin32`, the installer asks before downloading any optional offline component:

1. **Natural Hebrew voice (`hebrew-voice`)** — Piper `"shaul"` + `renikud` (84 MB download; default **Yes**). Without it, Hebrew uses Windows Asaf.
2. **Offline translation (`translation`)** — Opus-MT Hebrew ↔ English for `Ctrl + Alt + T` (798 MB download, 331 MB on disk; default **Yes**).
3. **Higher-quality English → Hebrew (`translation-gemma`)** — TranslateGemma-4B (2.5 GB download, ~4.6 GB RAM while translating, ~3–6 s start; default **No**).
4. **Image label reading & screen lookup (`image-labels`)** — Offline Hebrew & English Tesseract OCR + UI Automation screen capture (~45 MB; default **Yes**).
5. **Diagram & image reading (`diagram-reading`)** — Local Qwen3.5-4B AI model describing diagrams, photos, and text-heavy flyers/screenshots in English or Hebrew (3.5 GB download, ~4 GB RAM while describing; default **No**).
6. **NVIDIA GPU acceleration (`diagram-reading-cuda`)** — Cuts diagram time from ~8–80 s (CPU) to ~2–6 s (0.8 GB download / 1.4 GB on disk; offered only after choosing `diagram-reading` on eligible NVIDIA GPUs with ≥ 6 GB VRAM and CUDA 12.4+).
7. **Offline voice commands (`voice-commands`)** — Whisper `large-v3-turbo` int8 for `Ctrl + Alt + L` verbal requests about the focused window in English and Hebrew (0.8 GB download, ~1.2 GB RAM while listening; default **No**).

It then deploys to `%LOCALAPPDATA%\ReadAloudTTS`, configures auto-start on login (one Startup shortcut), and starts silently in the system tray. Re-run `install.bat` anytime to add components or resume interrupted downloads.

---

## 🎧 Shortcuts Cheat Sheet

| Shortcut | Action |
| :--- | :--- |
| **`Ctrl + Alt + R`** | **Read aloud** selected text (and inline images) / **Stop** ongoing speech. With nothing selected: reads a **picture** or **unselectable UI element** (button, dropdown, tab, label) under the mouse pointer, or a `Win + Shift + S` screenshot from the last minute. |
| **`Ctrl + Alt + T`** | **Translate and read** selected text (or an unselectable UI element / picture under the pointer) into your **current keyboard language** / **Stop** ongoing speech. |
| **`Ctrl + Alt + D`** | **Describe focused window** at a high level in your keyboard language with clear area names (list of emails/files/folders, navigation pane, tabs, menus, form fields, clickable buttons/links, paragraphs, images) ready for `Ctrl + Alt + L` follow-ups. |
| **`Ctrl + Alt + L`** | **Listen for verbal reading requests** about the focused window (read-only; says *"Listening."* / *"מקשיב."* on start). Drill into any area described by `Ctrl + Alt + D` (e.g., *"read the second email"*, *"read the second sentence"*, *"read the form"*, *"which folder is selected?"*, *"read the submenu"*, *"describe the image"*); in a browser, say **"back"** / **"forward"** (**"אחורה"** / **"קדימה"**) to navigate history; pressing again or 30 s silence says *"Stop listening."* / *"מפסיק להקשיב."*. |
| **`Ctrl + Alt + N`** | **Walk & click browser links** (focused web browser only, requires `voice-commands`): walks **only the URI links inside selected text**, **the single link under the mouse pointer** when hovering over a link, or all visible URI links on the page otherwise; asks *"Do you want me to click it?"* / *"אתה רוצה שאקליק על הקישור?"* and listens 1 s — press **`y` / `Y` / `כ`** (recommended, instant) or say **"yes"** / **"כן"** to click the last read link; **`Ctrl + Alt + Left` / `Right`** jumps to the previous / next link. Press again to stop. |
| **`Ctrl + Alt + Space`** | **Pause / Resume** speech. |
| **`Ctrl + Alt + Up` / `Down`** | **Speed up / Slow down** speech rate (`+1` / `-1`). |
| **`Ctrl + Alt + Right` / `Left`** | **While reading:** skip forward / move back one word (rapid clicks accumulate). **In `Ctrl + Alt + N`:** next / previous link. **In a focused browser with nothing selected:** Go Forward / Go Back. |
| **`Ctrl + Alt + \`** | **Toggle Passthrough Mode** — releases shortcuts to the focused app (useful for `Ctrl + Alt + T` in Word or JetBrains IDEs). |

---

## 🏃 Quick Tips & Management

- **Translate (`Ctrl + Alt + T`):** Switch your keyboard to the language you want to **hear** (Hebrew layout → Hebrew; any other layout → English). Text already in that language is read as-is; press `Ctrl + Alt + T` again to stop.
- **Unselectable UI elements:** Hover over buttons, dropdowns, tabs, or `user-select: none` badges with nothing selected and press `Ctrl + Alt + R` (read) or `Ctrl + Alt + T` (translate).
- **Images & diagrams:** Works inline in Word, Outlook, Chrome, Edge, Teams, and PDFs; point at any visible image (including tall diagrams or standalone `.png` tabs), or use `Win + Shift + S` and press `Ctrl + Alt + R` / `Ctrl + Alt + T` within 60 seconds.
- **Focused window & verbal drill-down (`Ctrl + Alt + D`, `Ctrl + Alt + L`):** Press `Ctrl + Alt + D` for a high-level layout overview naming each area clearly (e.g., *list of emails*, *list of files*, *list of folders*, *navigation pane*, *reading pane*, *form fields & clickable buttons/links*). Then press `Ctrl + Alt + L` (*"Listening."* / *"מקשיב."*) to read details from any described area — read-only — such as *"read the second email"*, *"list the first 5 files"*, *"read the second sentence"*, *"read the form"*, *"which folder is selected?"*, *"read the open submenu"*, or *"describe the image on the right"* (and in a browser, say **"back"** / **"forward"** to navigate pages); press again or stay silent 30 s to stop (*"Stop listening."* / *"מפסיק להקשיב."*).
- **Browser links & history (`Ctrl + Alt + N`, `Ctrl + Alt + Left/Right`):** Hover a link or select text in Chrome/Edge/Firefox and press `Ctrl + Alt + N` to walk URI links and click on **`y` / `Y` / `כ`** (recommended — single spoken *"yes"* / *"כן"* can occasionally need repeating) or voice confirmation. With nothing selected in a browser (and not reading), `Ctrl + Alt + Left` goes **Back** and `Ctrl + Alt + Right` goes **Forward**.
- **Start / Stop / Uninstall:** Use **`start.bat`**, **`stop.bat`**, or **`uninstall.bat`** in `%LOCALAPPDATA%\ReadAloudTTS`. Uninstall cleanly removes everything the installer added (models, settings, autostart shortcut, added pip packages) and never removes Python.

---

## 🔒 Privacy & License

- **100% local & private:** No text or image ever leaves your computer. Only the installer downloads approved, SHA-256-verified files. Optional local AI helpers (`llama-server`) bind strictly to `127.0.0.1` with `--offline`.
- **Non-commercial license:** Free for personal and educational non-commercial use only, provided **"AS IS" without warranty** (see [LICENSE](LICENSE)). Optional models carry their own licenses — notably Piper Hebrew `"shaul"` is **non-commercial only under IPBC terms (no political or broadcast use)**; Opus-MT, Qwen3.5-4B, Whisper `large-v3-turbo` (MIT), Tesseract OCR, renikud, llama.cpp, TranslateGemma (Gemma Terms of Use), and NVIDIA CUDA runtime (CUDA Toolkit EULA) are detailed in [README.md](README.md).
