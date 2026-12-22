# Read Aloud Desktop Utility

A lightweight Windows background utility that reads aloud any selected text across your applications whenever you press **`Ctrl + Alt + R`**, translates between Hebrew and English (then reads the translation) with **`Ctrl + Alt + T`**, describes the currently focused window at a high level with **`Ctrl + Alt + D`**, and listens for spoken requests about the focused window with **`Ctrl + Alt + L`**.

With nothing selected, pointing the mouse at an **unselectable UI element** (buttons, dropdowns, tabs, menu items, dialog labels, or `user-select: none` controls) reads or translates its text as if it were selected, and pointing at a **picture or diagram** reads its labels or describes it in full (diagrams, photos, and text-heavy flyers/screenshots) in English or Hebrew.

Everything runs **100% locally on your computer**: the running app makes **no network calls**.

---

## Documentation Map

| Guide | What it covers |
| :--- | :--- |
| **This README** | Feature overview, quick install, full usage guide, privacy, settings, limitations, troubleshooting, and licenses |
| **[INSTALLATION_GUIDE.md](INSTALLATION_GUIDE.md)** | Detailed installation reference: requirements, all 7 optional components, upgrade/repair, unattended installs, verification, and clean uninstall |
| **[wher-and-how-to-get-it-eng.md](wher-and-how-to-get-it-eng.md)** | Concise 1-page English quick-start & shortcut cheat sheet |
| **[wher-and-how-to-get-it-heb.md](wher-and-how-to-get-it-heb.md)** | מדריך התחלה מהירה בעברית (Concise 1-page Hebrew quick-start & shortcut cheat sheet) |

---

## 🛠️ Quick Installation

### ⚡ Super Fast (Single PowerShell Command)

Copy and paste this into **PowerShell** (no Git or Python needed beforehand; works on a brand-new Windows 10/11 PC even under the default `Restricted` script policy):

```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; $d = "$env:TEMP\ReadAloudTTS-setup"; Invoke-WebRequest https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip -OutFile "$d.zip" -UseBasicParsing; Expand-Archive "$d.zip" $d -Force; & "$d\TextToSpeech-master\install.bat"
```

### Other Install Options

- **Download ZIP & Double-Click:** Download [master.zip](https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip), extract it, and double-click **`install.bat`** (if Windows SmartScreen prompts, choose **More info → Run anyway**).
- **From a Git Clone / PowerShell:** Run `.\install.ps1` (or `powershell -ExecutionPolicy Bypass -File .\install.ps1`).

The installer checks Python 3.10+ (offering a per-user install of Python 3.12.10 if missing, with no administrator rights needed), verifies `pywin32` and Windows SAPI5 voices, offers each optional offline component with its size and license, deploys the app to `%LOCALAPPDATA%\ReadAloudTTS`, creates a single Startup-folder shortcut (`shell:startup`), and launches the utility silently in the background.

For the full component table, unattended flags (`-NonInteractive`, `-Components`, `-Repair`, `-UpdateDependencies`), disk-space/resume details, and uninstall verification, see **[INSTALLATION_GUIDE.md](INSTALLATION_GUIDE.md)**.

---

## 🎧 Shortcuts & How to Use

| Shortcut | Action |
| :--- | :--- |
| **`Ctrl + Alt + R`** | **Read aloud** selected text (and inline images) / **Stop** ongoing speech. With nothing selected: describes the picture under the mouse pointer, reads an **unselectable UI element** under the pointer as selected text, reads a `Win + Shift + S` screenshot from the last minute, or re-reads the previous text. |
| **`Ctrl + Alt + T`** | **Translate and read** selected text (or an unselectable UI element / picture under the pointer) into your **current keyboard language**. Pressing again while speaking or preparing **stops** it. |
| **`Ctrl + Alt + D`** | **Describe focused window** at a high level in your **current keyboard language** using clear, repeatable area names (main menu, open submenu, icon toolbar, browser tabs, navigation pane, list of folders, list of emails, list of files, reading pane, form fields, clickable buttons/links, paragraphs of text, visible images) so you can immediately drill into any area with `Ctrl + Alt + L`. Press again while speaking to stop. |
| **`Ctrl + Alt + L`** | **Listen for verbal reading requests** about the focused window (read-only; says *"Listening."* / *"מקשיב."* on start). Drill into any area mentioned by `Ctrl + Alt + D` — read specific emails, files, navigation items, open submenus, verbatim sentences or paragraphs, forms & clickable buttons/links, selected items, or visible images, and asks for clarification if unclear. When a web browser is focused, saying **"back"** / **"אחורה"** or **"forward"** / **"קדימה"** clicks browser **Go Back / Go Forward**. Stays listening until you press `Ctrl + Alt + L` again or 30 seconds of silence elapse — in both cases saying *"Stop listening."* / *"מפסיק להקשיב."*. |
| **`Ctrl + Alt + N`** | **Walk & click browser links** in the focused web browser window (requires `voice-commands`). If text is selected, walks **only the clickable URI links inside the selected text**; if pointing at a link with nothing selected, suggests **that pointed link**; otherwise walks all visible URI links in the page. Reads each link followed by *"Do you want me to click it?"* (Hebrew keyboard: *"אתה רוצה שאקליק על הקישור?"*) and listens for **1 second** — press **`y` / `Y` / `כ`** (recommended, instant) or say **"yes"** (Hebrew keyboard: **"כן"**) to stop reading and click that link; use **`Ctrl + Alt + Left` / `Right`** to re-read the previous link or jump to the next link. Press `Ctrl + Alt + N` again anytime to stop. |
| **`Ctrl + Alt + Space`** | **Pause / Resume** speech right where it left off. |
| **`Ctrl + Alt + Up` / `Down`** | **Increase / Decrease** speech speed (`+1` / `-1`, range `-10` to `+10`). |
| **`Ctrl + Alt + Right` / `Left`** | **While reading:** skip forward / move back one word (rapid clicks accumulate, works in Hebrew, English, and translated speech). **During `Ctrl + Alt + N`:** jump to the next / previous link. **In a focused browser with nothing selected (not reading):** click browser **Go Forward** (`Right`) / **Go Back** (`Left`). Automatically released in IDEs and other apps when not reading. |
| **`Ctrl + Alt + \`** | **Toggle Passthrough Mode** — releases all tool shortcuts to the focused application (descending tone = passthrough ON; ascending tone = passthrough OFF). |

### Reading Selected Text (`Ctrl + Alt + R`)

1. **Highlight text** in any Windows application (browsers, Outlook, Word, Excel, PowerPoint, Teams, Slack, Notepad/Notepad++, VS Code, JetBrains IDEs, Claude desktop, Windows Terminal / PowerShell / CMD).
2. **Press `Ctrl + Alt + R`** to start reading immediately; press it again at any time to stop.
3. **Bilingual & fluent speech:** Pure English uses the native Windows SAPI5 voice directly. Hebrew and mixed Hebrew/English text is split into natural sentence/clause chunks and language runs so English terms and shortcuts (such as `Ctrl + Alt + R`) use the English voice while Hebrew uses the local neural **Piper "shaul"** voice + **renikud** pronunciation model (or Windows **Asaf** if `hebrew-voice` is not installed).
4. **Word navigation without app interference:** `Ctrl + Alt + Left/Right` are hooked only while reading (and automatically clear the cached text and release navigation keys 1 second after speech finishes so the tool is ready for new instructions, or anytime via **Release Navigation Keys** in the tray menu).
5. **Terminal & clipboard safety:** In terminals and terminal-hosting IDEs, the utility copies with `Ctrl + Insert` (and `Ctrl + Shift + C` fallback in VS Code) instead of `Ctrl + C`, so it never interrupts programs such as Claude Code; Hebrew visual-order reversal from Windows consoles is corrected automatically. Your existing clipboard (text, images, HTML, RTF, files) is backed up and restored after every capture.
6. **Sleep & wake resilience:** Hotkeys listen for Windows power (`WM_POWERBROADCAST`) and session lock/unlock (`WM_WTSSESSION_CHANGE`) events and automatically re-register after sleep, lid close, or screen unlock.

### Reading Unselectable UI Elements Under the Pointer

Many modern desktop and web apps display text inside controls that cannot be highlighted with the mouse — buttons, dropdown headers (for example `"4 files changed +253 -24"`), tabs, menu items, tree/list rows, dialog labels, or CSS `user-select: none` badges.

- Simply **hover the mouse pointer** over the unselectable control (with no text selected) and press **`Ctrl + Alt + R`** to read its text aloud, or **`Ctrl + Alt + T`** to translate and read it.
- The text is treated identically to a normal text selection (enabling word navigation, Hebrew/English voice selection, and translation).
- Selectable areas (normal paragraphs showing the I-beam cursor, text inputs, editors, and empty window space) are intentionally ignored so existing no-selection behavior is preserved.

### Focused-Window Overview & Verbal Reading (`Ctrl + Alt + D`, `Ctrl + Alt + L`)

- **High-level window overview (`Ctrl + Alt + D`):** Inspects the currently focused window via Windows UI Automation (and the local `Qwen3.5-4B` vision model when `diagram-reading` is installed; falls back cleanly to UIA-only otherwise) and describes its layout in your **current keyboard language** using clear, repeatable area names (such as *list of emails*, *list of folders*, *list of files*, *navigation pane*, *browser tabs*, *main menu*, *open submenu*, *icon toolbar*, *reading pane*, *form fields*, *clickable buttons and links*, *paragraphs of text*, *visible images*). The overview is remembered for that window so follow-up **`Ctrl + Alt + L`** requests map directly to the areas just described.
- **Strictly read-only verbal detail reading (`Ctrl + Alt + L`, requires optional `voice-commands` component):** Announces **"Listening."** (Hebrew keyboard: **"מקשיב."**) and starts a continuous, 100% offline listening session (Whisper `large-v3-turbo` int8 on CPU via `ctranslate2`, English and Hebrew) scoped **strictly to reading and describing the focused window's content** (never clicks, selects, or modifies anything):
  - **Drill into any area named by `Ctrl + Alt + D`:** If `Ctrl + Alt + D` mentions a *list of emails*, *list of files*, *list of folders*, *navigation pane*, *browser tabs*, or *reading pane*, ask for the whole area or specific items by position or range (e.g., *"read the second email"*, *"read the first 2 emails"*, *"list the first 5 file names in the list"*, *"what is the third item in the navigation bar?"*, *"which folder is selected?"*, *"read the reading pane"*, *"תקריא את המייל השני"*, *"איזו תיקייה נבחרה?"*).
  - **Verbatim text, sentences, paragraphs & forms:** Ask to read verbatim sentences, paragraphs, or forms — reading a form always describes both its fields and all clickable buttons and links (e.g., *"read the second sentence"*, *"read the second paragraph"*, *"read the form"*, *"what buttons are here?"*, *"what is the second button?"*, *"list the links"*, *"תקריא את המשפט השני"*, *"תקריא את הפסקה השנייה"*, *"תקריא את הטופס"*).
  - **Describe visible images & grounded Q&A:** Ask about pictures inside the focused window (e.g., *"describe the image on the right"*, *"תתאר את התמונה"*) or ask follow-up questions strictly grounded in what is visible in the focused window.
  - **Live window & open submenu refresh:** Every spoken request refreshes the focused window automatically, including open dropdown/submenus in Windows 11 Notepad (WinUI 3), Notepad++ (Win32), and other apps. Start `Ctrl + Alt + L` first (wait for *"Listening."*), then open **File / Edit / View** and ask *"read the submenu"*.
  - **Clarifications:** If a request is unclear or ambiguous, the utility asks a short spoken clarifying question.
  - **Browser history navigation (`back` / `forward`):** When a web browser is focused during `Ctrl + Alt + L`, saying **"back"** / **"go back"** / **"אחורה"** / **"חזור"** navigates to the previous page, and saying **"forward"** / **"go forward"** / **"קדימה"** navigates to the next page. Outside listening mode, when a web browser is focused with nothing selected (and not reading), **`Ctrl + Alt + Left`** clicks **Go Back** and **`Ctrl + Alt + Right`** clicks **Go Forward**.
  - **Keyboard controls & voice barge-in:** All playback shortcuts (`Ctrl + Alt + Space` pause/resume, `Ctrl + Alt + Up/Down` speed, `Ctrl + Alt + Left/Right` word skip, `Ctrl + Alt + R` stop) stay active while answers are spoken. You can also interrupt an ongoing answer by speaking a new command (or saying *"stop"* / *"עצור"* to stop speaking while staying in listening mode, or *"stop listening"* / *"תפסיק להקשיב"* to exit). The soft processing beep plays only while the tool is thinking (transcribing or preparing the answer).
  - **Toggle & auto-stop:** Odd presses of **`Ctrl + Alt + L`** (1st, 3rd, 5th…) turn listening ON; pressing **`Ctrl + Alt + L`** again, saying *"stop listening"* / *"תפסיק להקשיב"*, or staying silent for **30 seconds** says **"Stop listening."** (Hebrew keyboard: **"מפסיק להקשיב."**) and stops.
- **Browser link walker & clicker (`Ctrl + Alt + N`, requires optional `voice-commands` component):** When a web browser (Chrome, Edge, Firefox, Brave, Opera, Vivaldi, Arc) is focused, reads visible URI-backed clickable links one by one — **scoped only to the highlighted selection when text is selected**, to **the single link under the mouse pointer when hovering over a link with nothing selected**, or to the entire presented web page otherwise (excluding hidden skip-navigation and non-URI elements). Right after each link, asks **"Do you want me to click it?"** (Hebrew keyboard: **"אתה רוצה שאקליק על הקישור?"**) and listens for **1 second**. Pressing **`y`**, **`Y`**, or **`כ`** (Hebrew keyboard) clicks the last read link immediately, or say **"yes"** (English keyboard) / **"כן"** (Hebrew keyboard). Press **`Ctrl + Alt + Left`** to re-read the previous link, **`Ctrl + Alt + Right`** to jump to the next link, or **`Ctrl + Alt + N`** again to stop.

<a id="translate-and-read-ctrl--alt--t"></a>
### 🌐 Translate and Read (`Ctrl + Alt + T`)

1. Switch your Windows keyboard layout to the language you want to **hear** (Hebrew layout → Hebrew; any other layout → English).
2. Select text (or hover over an unselectable UI element or picture with nothing selected) and press **`Ctrl + Alt + T`**.
3. Text already in the keyboard language is read as-is; otherwise it is translated sentence by sentence so audio begins quickly (about 1 s with **Opus-MT**, or ~3–6 s with optional **TranslateGemma-4B** for more fluent English → Hebrew). Hebrew → English always uses Opus-MT.
4. Translation is audio-only and supports pause, speed, and word navigation. Pressing **`Ctrl + Alt + T`** again while anything is speaking or preparing immediately stops it without starting a new translation.
5. Pictures in the selection (or under the pointer) are described in the keyboard language, and text-heavy images are translated while keeping dates, times, numbers, phone numbers, e-mail addresses, and links exact.

> **Tip:** Microsoft Word uses `Ctrl + Alt + T` for `™` and JetBrains IDEs use it for *Surround with*. Press `Ctrl + Alt + \` (Passthrough Mode) first whenever you want those apps to receive the shortcut.

<a id="images-and-diagrams"></a>
### 🖼️ Images and Diagrams (`Ctrl + Alt + R`, `Ctrl + Alt + T`)

- **How pictures are captured:**
  - **In a selection (inline, in reading order):** Works in **Word and classic Outlook** (from the clipboard copy) and on **Chrome/Edge web pages** (including Gmail and Outlook on the web), **new Outlook**, **Teams**, and **Edge's PDF viewer** (captured from the visible window pixels via Windows UI Automation — nothing is downloaded).
  - **Single-image selection:** Selecting a standalone image tab (e.g., `Ctrl + A` on a `.png` URL in Chrome/Edge) or dragging across a single image captures and describes it even when there is no surrounding text.
  - **Nothing selected (pointer or screenshot):** Hover over a picture in Chrome, Edge, Windows Photos, PDF viewers, or Word and press `Ctrl + Alt + R` / `Ctrl + Alt + T` — including web images with empty `alt=""` attributes and tall/partially-scrolled diagrams (the visible portion is captured cleanly). Alternatively, press **`Win + Shift + S`**, snip any screen area (including File Explorer thumbnails or Adobe Acrobat), and press `Ctrl + Alt + R` / `Ctrl + Alt + T` within 60 seconds.
- **With `diagram-reading` installed (local Qwen3.5-4B + Tesseract OCR):** Every picture is classified into one of three modes:
  - **Text-heavy images** (HR flyers, announcements, posters, chat/e-mail screenshots, tables): announces *"Image with text."* and reads **all text in reading order** (RTL for Hebrew, title first, table rows line by line) in each line's own language with exact dates, times, numbers, phone numbers, e-mail addresses, and links, followed by a brief visual note if relevant. `Ctrl + Alt + T` translates the text into the keyboard language.
  - **Diagrams** (flowcharts, context diagrams, radial/spoke charts, architectures): announces *"Diagram."*, gives a 1–3 sentence summary (title, structure, main groups), and reads every connection (*"Connections: Start leads to Read user input. Input valid? leads to Show error, labeled No."*), keeping block labels as written. On NVIDIA GPUs, high-resolution diagrams (`> 768 px`) are analyzed at `1024 px` for sharper small labels.
  - **Photos & other pictures:** announces *"Image."* (or *"Small image."* for upscaled low-resolution thumbnails) and a 1–2 sentence description.
- **Description language:** For `Ctrl + Alt + R` on a selection, each picture uses the language of the text immediately around it (Hebrew descriptions use the local translator with labels/numbers protected). For `Ctrl + Alt + T` or pointer/screenshot captures with nothing selected, the keyboard language is used.
- **Without `diagram-reading` (OCR labels only):** With `image-labels` installed, Tesseract OCR reads printed Hebrew and English labels (*"Image with labels: A, B, C."*) in ~0.3–0.6 s.
- **Waiting & timeouts:** Descriptions prefetch in the background in document order. If reading reaches a picture before it is ready, you hear *"Describing image..."*, a distinct two-tone waiting pulse every 1.5 s, and *"Still working on the image."* every 10 s (up to 45 s per diagram, or 75–150 s for text-heavy images on CPU, before skipping).
- **Limits & performance:** Up to 5 pictures per selection; tiny icons (`< 64x64 px`) are skipped (hovering a tiny icon inside a button falls through to reading the button's text). Expect **2–6 s per picture** with an NVIDIA GPU (`diagram-reading-cuda`, verified automatically; Vulkan/integrated GPUs are never used), or **8–20 s per diagram / 50–80 s per text image** on CPU. The model unloads after 5 idle minutes (~4 GB RAM while active).

---

## ⚙️ System Tray, Scripts & Settings

Right-click the **Read Aloud** icon in the Windows system tray (near the clock) to:
- **Disable / Enable Hotkeys (Passthrough Mode)** (same as `Ctrl + Alt + \`)
- **Test Speech**
- **Speech Speed** (Slower `-3`, Normal `0`, Faster `+3`)
- **Release Navigation Keys** (immediately unhooks `Ctrl + Alt + Left/Right`)
- **Exit**

Manual management scripts in `%LOCALAPPDATA%\ReadAloudTTS` (or your clone folder):
- **`start.bat`** — start the background utility silently (`pythonw main.pyw`)
- **`stop.bat`** / **`stop.ps1`** — stop the running instance without removing auto-start
- **`uninstall.bat`** / **`uninstall.ps1`** — cleanly remove everything the installer added (see [INSTALLATION_GUIDE.md](INSTALLATION_GUIDE.md#6-uninstall))

### Optional Settings (`%LOCALAPPDATA%\TextToSpeech\settings.json`)

Create this JSON file to override any defaults (all keys optional; restart the app after editing; full defaults live in `src/settings.py`):

```json
{
  "translation_idle_unload_minutes": 10,
  "translation_gemma_enabled": true,
  "image_description": { "engine": "local" },
  "diagram_device": "auto",
  "diagram_idle_unload_minutes": 5
}
```

- `"image_description": {"engine": "off"}` switches to OCR labels only (`"local"` is the default).
- `"diagram_device": "cpu"` forces CPU even when CUDA is installed (`"auto"` is the default).
- `"translation_gemma_enabled": false` uses Opus-MT for both directions even if TranslateGemma is installed.
- Thread & timeout overrides: `diagram_threads`, `translation_gemma_threads`, `translation_gemma_start_timeout_seconds`, `translation_gemma_sentence_timeout_seconds`.
- Voice command overrides: `voice_silence_timeout_seconds` (`30`), `voice_device` (`"cpu"` by default, or `"cuda"`), `voice_idle_unload_minutes` (`5`).

---

<a id="privacy--internet-use"></a>
## 🔒 Privacy & Internet Use

- **Zero runtime network calls:** Reading, translating, OCR, and diagram descriptions all execute locally. Model libraries are forced offline at startup and verified by an automated network-blocking test suite.
- **Downloads happen only during installation, with your consent:** Every file comes from a pinned Hugging Face commit or GitHub release and is verified by SHA-256 before activation.
- **Loopback-only local helpers:** The optional `TranslateGemma` and `diagram-reading` components run `llama-server` bound exclusively to `127.0.0.1` on a random port with `--offline` and a random per-launch API key, and are terminated automatically on idle timeout or exit.
- **No remote image fetching or disk storage:** Screen pictures are captured strictly from already-rendered window pixels (URLs and network shares are never opened). Translation and image caches live in memory only. When a picture cannot be read, `read_aloud.log` logs only process name, window class, capture path, and reason code — never text, titles, URLs, or image bytes.

---

<a id="known-limitations"></a>
## ⚠️ Known Limitations

- **Voice quality & Hebrew vowels:** The local Piper Hebrew voice is a single male voice (flatter than cloud neural voices); without it, Windows **Asaf** is older and robotic. Because Hebrew is usually unvocalized, renikud occasionally misguesses ambiguous words.
- **Translation quality:** Hebrew → English (Opus-MT) is strong. English → Hebrew with Opus-MT can sound stiff on technical terms; optional TranslateGemma-4B is much more fluent but needs ~4.6 GB RAM and ~3–6 s to start.
- **Keyboard language:** Only Hebrew layouts produce Hebrew; all other layouts count as English. Elevated (Administrator) windows may not expose their layout, in which case English is assumed.
- **Word navigation timing:** Hebrew and translated speech use estimated word timings, so word skips can occasionally land one word early or late.
- **Terminals:** If a terminal program captures the mouse, hold **Shift** while dragging to select. Recognized terminals (`Windows Terminal`, `conhost`, `mintty`, `ConEmu`, `WezTerm`, `Alacritty`, `Tabby`, `Hyper`, etc.) copy safely with `Ctrl + Insert`; unrecognized terminal emulators receive `Ctrl + C`.
- **Screen images & e-mail:** Pictures in web/Teams/PDF selections must be visible on screen when captured (and zoom in for very small print). In Outlook/webmail, click *"Show images"* / *"Download pictures"* first and open attachments before reading. Selecting a whole long message with `Ctrl + A` may leave Chromium's blue selection tint over pictures (select only the visible portion, or point at the picture directly). For File Explorer thumbnails or Adobe Acrobat desktop, use `Win + Shift + S` followed by `Ctrl + Alt + R`. EMF/WMF vector-only drawings are announced as *"Image."*
- **Local AI diagram & OCR accuracy:** Small print, hand-drawn sketches, dense UML, long diagonal arrows, or busy backgrounds can still cause occasional misread labels or arrow directions (~3% character error on realistic flyers/screenshots; similar Hebrew letters such as `ב/כ` or `ו/י` can be confused). Always verify critical numbers or dates against the original.
- **Short verbal `"yes"` / `"כן"` confirmation in `Ctrl + Alt + N`:** During the 1-second confirmation window after *"Do you want me to click it?"*, a single brief spoken **"yes"** (or **"כן"**) may occasionally be missed by offline Whisper STT and require repeating. Pressing **`y`** / **`Y`** (English keyboard) or **`כ`** (Hebrew keyboard) works immediately and reliably every time.

---

## 🔧 Troubleshooting

- **Hotkeys stop responding (e.g., after hibernation):** Run `stop.bat`, then `start.bat` (or reboot).
- **Shortcuts pass straight to the active app:** Passthrough Mode is active — press **`Ctrl + Alt + \`** or right-click the tray icon → **Enable Hotkeys**.
- **`Ctrl + Alt + N` does not register a single spoken `"yes"` / `"כן"`:** Press **`y`** / **`Y`** (English) or **`כ`** (Hebrew) instead for instant, 100% reliable link clicking, or use **`Ctrl + Alt + Left`** to re-read the previous link if it moved on before confirming.
- **Spoken notice says a component is not installed** (*"Translation is not installed."*, *"Diagram reading is not installed."*, *"Image label reading is not installed."*, *"Voice commands are not installed."*): Re-run `install.bat` and approve that component.
- **Robotic Hebrew voice or *"No Hebrew voice is installed."*:** Install `hebrew-voice` via `install.bat`, or add the Windows Hebrew voice in **Settings → Time & language → Speech → Add voices → Hebrew**.
- ***"Image description failed."* or slow GPU descriptions:** Check `%LOCALAPPDATA%\ReadAloudTTS\read_aloud.log` and `%LOCALAPPDATA%\TextToSpeech\diagram\llama_server_*.log` for memory or NVIDIA driver details.

---

<a id="how-to-uninstall"></a>
## 🗑️ Uninstall

Double-click **`uninstall.bat`** in `%LOCALAPPDATA%\ReadAloudTTS` (or in the folder you installed from). It uses `%LOCALAPPDATA%\TextToSpeech\install-state.json` to remove the app, all downloaded models, settings, autostart shortcut, installer-added pip packages, optional VC++ runtime (asks first), and setup temp files — while **never removing Python** or your pre-existing pip packages. See [INSTALLATION_GUIDE.md](INSTALLATION_GUIDE.md#6-uninstall) for full details and verification scripts.

---

## ⚖️ License & Third-Party Models

This project is licensed under a **Free Non-Commercial License** (see [LICENSE](LICENSE)): free to use, modify, and share for personal and educational non-commercial purposes; commercial use or sale is prohibited; provided **"AS IS" WITHOUT WARRANTY OF ANY KIND**.

Optional models are downloaded from their original publishers during installation under their respective licenses:

| Component | License |
| :--- | :--- |
| Piper Hebrew voice `"shaul"` (Phonikud TTS checkpoints, trained on **SASPEECH**) | **Non-commercial use only**, subject to **IPBC terms (no political or broadcast use)** |
| `renikud` Hebrew pronunciation model | CC-BY-4.0 |
| Opus-MT `tc-big` Hebrew → English (Helsinki-NLP) | CC-BY-4.0 |
| Opus-MT English → Hebrew (Helsinki-NLP) | Apache-2.0 |
| TranslateGemma-4B (Google; GGUF by mradermacher) | Gemma Terms of Use |
| `llama.cpp` runtime (TranslateGemma & diagram reading) | MIT |
| Qwen3.5-4B (Alibaba Qwen; GGUF by Unsloth) | Apache-2.0 |
| Whisper `large-v3-turbo` (`voice-commands`; OpenAI; CTranslate2 int8 by Zoont) | MIT |
| Tesseract OCR engine & `tessdata_best` (`heb`, `eng`) via `tesserocr` | Apache-2.0 (`tesserocr` binding: MIT) |
| NVIDIA CUDA runtime (`cudart`, `cuBLAS`) | NVIDIA CUDA Toolkit EULA (redistributable components) |
| `comtypes` / Pillow / `hebrew-num2words` | MIT / MIT-CMU (HPND) / Apache-2.0 |
| Vendored G2P & Piper inference (`src/vendor/renikud_onnx.py`, `src/piper_voice.py`) | MIT (see `src/vendor/licenses/`) |
