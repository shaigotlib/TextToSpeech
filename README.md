# Read Aloud Desktop Utility

A lightweight background Windows utility that reads aloud any selected text across your applications whenever you press **`Ctrl + Alt + R`**, and translates it between Hebrew and English (then reads the translation) with **`Ctrl + Alt + T`**. Everything runs on your computer: the app makes **no network calls**.

---

## 🚀 Key Features

- **Global Shortcuts (Consistent `Ctrl + Alt` Family):**
  - **`Ctrl + Alt + R`**: Read selected text aloud / Stop speech.
  - **`Ctrl + Alt + T`**: Translate the selected text into your **current keyboard language** and read the translation (see [Translate and Read](#translate-and-read-ctrl--alt--t)).
  - **`Ctrl + Alt + Space`**: Pause / Resume ongoing speech.
  - **`Ctrl + Alt + Up`**: Increase speech speed (+1).
  - **`Ctrl + Alt + Down`**: Decrease speech speed (-1).
  - **`Ctrl + Alt + Right`**: Skip one word forward (active while reading; accumulates multi-clicks).
  - **`Ctrl + Alt + Left`**: Move back one word and re-read it (active while reading; accumulates multi-clicks).
  - **`Ctrl + Alt + \`**: **Toggle Shortcut Passthrough Mode** — When toggled, all tool shortcuts (such as `Ctrl+Alt+R`, `Ctrl+Alt+T`, `Ctrl+Alt+Space`, etc.) are released and passed directly to your focused application so they can be handled by it. Pressing `Ctrl + Alt + \` again restores capturing so `Ctrl+Alt+R` reads text aloud again.
  - **Zero App Interference:** Arrow navigation shortcuts (`Ctrl+Alt+Left/Right`) are dynamically hooked **only while reading text** and automatically released back to VS Code and other applications when reading is not active, or via "Release Navigation Keys" in the tray menu.
- **Laptop Lid / Sleep & Wake Robustness:** Uses the native Windows kernel `RegisterHotKey` subsystem together with automatic `WM_POWERBROADCAST` (sleep/wake/resume) and `WM_WTSSESSION_CHANGE` (screen lock/unlock/logon) listeners. Closing your laptop lid, sleeping, or locking will never break the hotkeys — they are verified and re-registered upon opening and unlocking.
- **Bilingual Hebrew & English Support with Native Pronunciation (fully local):**
  - **Automatic Language Detection:** Seamlessly handles pure Hebrew, pure English, and mixed Hebrew/English sentences.
  - **Natural local Hebrew voice:** Hebrew is spoken by the neural **Piper "shaul"** voice with the **renikud** pronunciation model (an optional installer component, ~84 MB). It predicts the vowels of unvocalized Hebrew and also reads numbers. Without that component, or if it fails to load, Hebrew is read by the Windows voice **Asaf** (the standard Windows Hebrew speech component; more robotic, instant) and the fallback is logged.
  - **Fluent speech (sentence-sized chunks, no gaps):** Hebrew and mixed text is spoken in natural sentence/clause sized chunks. The first chunk is short so speech starts in about 0.2-0.3 seconds; the next chunks are synthesized in the background while the current one plays and are handed off seamlessly. Text you re-read is served from a small in-memory cache. Stop (`Ctrl+Alt+R`), Pause (`Ctrl+Alt+Space`), Speed (`Ctrl+Alt+Up/Down`, applied from the next chunk) and Word Navigation (`Ctrl+Alt+Left/Right`) stay responsive at all times.
  - **Native English pronunciation inside Hebrew text:** Mixed text is split into language runs: English runs (technical words, product names, shortcuts like `Ctrl + Alt + R`) are spoken by the local Windows English voice and Hebrew runs by the Hebrew voice, in the original reading order. Symbols and numbers stay with the words around them (so `Ctrl + Alt + R` is read as one English phrase).
  - **Soft "working" sound:** While speech or a translation is being prepared and nothing is playing yet, a quiet, gentle tick repeats about once a second so you know the tool is busy. It stops the moment speech starts, and immediately on Stop, Pause, or any error.
  - **Spoken notices instead of silence:** If you use a feature whose optional component isn't installed, the app says so (for example *"Translation is not installed."* or *"No Hebrew voice is installed."*).
  - **PowerShell / Terminal Visual Reversal Correction:** Windows PowerShell and console windows store Hebrew text in visual left-to-right buffer order. The tool detects when text is captured from terminal/console windows and restores the true right-to-left logical reading order while keeping standard GUI apps (Notepad, Chrome, Teams, Outlook, Word) 100% untouched.
- **Universal Application Support:**
  - **PowerShell / Windows Terminal / CMD**, including terminal programs such as **Claude Code**: in terminals the tool copies with `Ctrl + Insert`, never `Ctrl + C` (which would interrupt the running program)
  - **VS Code** (editor and integrated terminal), **JetBrains IDEs**, the **Claude desktop app**
  - **Notepad & Notepad++**
  - **Microsoft Outlook** (both Classic and New Outlook emails)
  - **Web Browsers:** Google Chrome, Microsoft Edge
  - **Microsoft Office:** Word, Excel, PowerPoint
  - **Collaboration:** Microsoft Teams, Slack
  - Any standard Windows window or text field.
- **Toggle to Stop:** Pressing **`Ctrl + Alt + R`** again while speech is playing immediately cancels and stops speech.
- **Audible Feedback:**
  - If you press read without any text selected, a subtle chime sounds.
  - Pressing Speed Up/Down gives an immediate confirmation click/tone.
  - Toggling passthrough mode with `Ctrl + Alt + \` gives an audible confirmation tone (descending = passthrough on, ascending = passthrough off).
- **Clipboard Safe:** Captures highlighted text without losing your previous clipboard contents: text, images (for example a `Win + Shift + S` screenshot or "Copy image"), HTML, rich text and copied files are all put back. Only formats Windows itself regenerates (or that cannot be copied, such as owner-drawn data) are skipped, and that is logged.
- **Zero-Distraction Background Execution:** Runs silently via `pythonw.exe` without an open terminal window.
- **Automatic Startup:** Starts automatically every time your laptop restarts or you log in.

---

## 🔒 Privacy & Internet Use

- **The app never uses the internet.** Reading (Hebrew, English and mixed) and translating all run on your computer, with local models and the built-in Windows voices. No text you select ever leaves the computer, and nothing works differently offline.
- **Downloads happen only in the installer, only after you agree.** The installer lists each optional component with its download size, disk size and license, and asks before downloading it. Every file comes from a pinned source (a fixed Hugging Face commit or GitHub release) and is checked against a sha256 checksum before it is used. The running app never downloads anything; if a component is missing it tells you so.
- **Belt and braces:** model libraries are started in offline mode with explicit local paths, and an automated test blocks all network connections while the speech and translation paths run.
- **One local helper process (only with the optional TranslateGemma component):** that larger translator runs as a separate local program (llama.cpp's `llama-server`). The app talks to it over the computer's internal **loopback** address `127.0.0.1` on a random port, with a random per-launch key; it is started with llama.cpp's `--offline` flag, is not reachable from other computers, and is stopped when idle or when the app exits.
- **Nothing is stored:** translations are cached in memory only (about 256 sentences) and are forgotten when the app exits. The log file (`read_aloud.log`) records events and the first characters of each selection, as before.

---

## 🛠️ Quick Installation (1-Click)

### ⚡ Super Fast (Single PowerShell Command)
Copy and paste this into **PowerShell** (no Git or anything else needed; works on a brand-new Windows 10/11 and with the default "Restricted" script policy):
```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; $d = "$env:TEMP\ReadAloudTTS-setup"; Invoke-WebRequest https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip -OutFile "$d.zip" -UseBasicParsing; Expand-Archive "$d.zip" $d -Force; & "$d\TextToSpeech-master\install.bat"
```

### Option A: Download ZIP & Double-Click
1. Download the ZIP (GitHub: **Code → Download ZIP**, or `https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip`), right-click it → **Extract All**. (With Git: `git clone https://github.com/shaigotlib/TextToSpeech.git`.)
2. Double-click **`install.bat`** in the extracted folder. It checks prerequisites, asks permission for any needed installs, and configures everything. If Windows shows "Windows protected your PC", choose **More info → Run anyway** (the file came from the internet).

### Option B: PowerShell
1. In PowerShell, navigate to the folder:
   ```powershell
   cd TextToSpeech
   ```
2. Run:
   ```powershell
   .\install.ps1
   ```
   *(If prompted about execution policies: `powershell -ExecutionPolicy Bypass -File .\install.ps1`)*

The script will:
- **Empty Computer Support (Zero-Dependency Initial Setup)**: If Python is not installed at all (or only the Microsoft Store "python" shortcut that opens the Store is present), the installer asks your permission, then downloads the official **Python 3.12.10** from python.org, checks its sha256 and its Python Software Foundation signature, and installs it **for your user only, without administrator rights** (falling back to `winget --scope user`). If declined, it exits cleanly without making any changes. A Microsoft Store Python or a python.org Python that is already there is used as is.
- **Older Python Detection & Upgrade Prompt**: If an older Python version (such as Python 3.8 or 3.9) is installed, the installer detects that it is below the minimum required version (3.10) and asks your permission before installing a newer Python alongside it. It will never upgrade or replace your Python environment without explicit user approval.
- **Dependency Verification & Permission**: Checks for the required Python package (`pywin32`). If it is missing, it asks permission before installing it via pip.
- **Optional offline components (you choose)**: For each component it shows what it does, its download and disk size and its license, and asks whether to install it. Each component's Python packages are installed only if you choose it.

  | Component | What it adds | Download | On disk (models + packages) | Asked with default |
  |---|---|---|---|---|
  | `hebrew-voice` | Natural Hebrew voice (Piper "shaul" + renikud) | 84 MB | ~195 MB | Yes |
  | `translation` | `Ctrl+Alt+T` translation, Hebrew ↔ English (Opus-MT) | 798 MB (converted locally to 331 MB) | ~390 MB | Yes |
  | `translation-gemma` | Higher-quality English → Hebrew (TranslateGemma-4B). Needs `translation`. Uses ~4.6 GB RAM while translating; speech starts ~3-6 s after `Ctrl+Alt+T` instead of ~1 s | 2.5 GB | ~2.6 GB | **No** |

  Models are stored in `%LOCALAPPDATA%\TextToSpeech\models\`. Run the installer again at any time to add a component. Non-interactive installs (`-NonInteractive`) never download optional components; choose them explicitly with `-Components hebrew-voice,translation` (or `-Components none`).
- **Microsoft Visual C++ runtime**: the speech and translation libraries need it. If it is missing (possible on a brand-new Windows), the installer offers to install it from Microsoft (signature-checked; Windows asks for administrator approval). If you decline, the app still works with the Windows voices.
- **Disk space and interrupted downloads**: free space is checked before each component (the needed download + installed size is shown); downloads are verified by sha256 and only renamed into place when complete, so nothing is ever half-installed. If the internet drops, run `install.bat` again: downloads **resume where they stopped**.
- **Re-running the installer** upgrades/repairs: finished steps are skipped, missing or broken models are reinstalled (`install.bat -Repair` also re-checks every model file), and declining a component never removes one you already have.
- **Windows Speech Engine Check**: Verifies that Windows Speech Synthesis (SAPI5) voices are available.
- **Auto-Start**: Adds one Startup-folder shortcut (`shell:startup`) and removes the duplicate `HKCU\...\Run` entry older versions added.
- **Legacy online voice removed**: if an older version installed the `edge-tts` package (Microsoft's online voices), the installer uninstalls it.
- **Running Instance Management**: Terminates any previous instances cleanly before starting the updated service.
- **Optional Updates**: Supports `.\install.ps1 -UpdateDependencies` to check and prompt for updating existing packages.

> **Supported Windows:** Windows 10 and 11, x64. User names with spaces or Hebrew/other non-ASCII letters, and non-administrator accounts are supported. **ARM64:** on Windows 11 the x64 Python runs through Windows' x64 emulation, so everything works (a little slower); Windows 10 on ARM cannot run x64 Python, so only an existing ARM64 Python can be used and the optional components may not install there.

> **Windows Hebrew voice (Asaf):** if the natural Hebrew voice isn't installed, Hebrew is read by Asaf. Most Windows installations with Hebrew support already have it; otherwise add it in **Settings → Time & language → Speech → Add voices → Hebrew**.

---

## 🏃 Manual Launch & Management Scripts

- **Start Utility (One-Click Launch)**:
  - Double-click **`start.bat`** (or run `pythonw main.pyw` in PowerShell).
  - Starts the background service immediately without an open console window.
- **Stop Specific Running Instance (Without Uninstalling)**:
  - Double-click **`stop.bat`** (or run `.\stop.ps1` in PowerShell).
  - Stops any currently active Read Aloud processes immediately.
  - Leaves auto-start and shortcuts intact so it still runs automatically after reboot.
- **Uninstall / Clean Removal**:
  - Double-click **`uninstall.bat`** in `%LOCALAPPDATA%\ReadAloudTTS` or in the downloaded folder (see [How to Uninstall](#how-to-uninstall)).

---

## 🔄 How Automatic Launch on Laptop Restart Works

When you install, the utility adds exactly one autostart entry, a **Startup Folder Shortcut** `ReadAloudTTS.lnk` in:
```
%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\ReadAloudTTS.lnk
```
(Older versions also added a `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` entry, which started the app a second time at every logon; the installer removes it.)

Every time you log into Windows or reboot your laptop, Windows automatically starts the utility silently using `pythonw.exe` without popping up any black console windows. A single-instance mutex prevents duplicate background instances from running simultaneously. At startup the Hebrew voice is loaded in the background (1-3 seconds), so the first read is fast.

To verify or view your Startup folder at any time:
1. Press `Win + R` on your keyboard.
2. Type `shell:startup` and press Enter.
3. You will see `ReadAloudTTS.lnk` present and enabled.

---

## 🎧 How to Use

1. **Highlight / Select Text** in any application:
   - In **PowerShell / Terminal**: Select text with your mouse.
   - In **Outlook**: Highlight text in any received email or draft.
   - In **Notepad / Notepad++**: Select lines or words.
   - In **Chrome / Edge / Teams / Slack**: Highlight any chat message or webpage text.
2. **Press `Ctrl + Alt + R`**: The computer reads the selected text aloud immediately.
3. **Pause / Resume**: Press **`Ctrl + Alt + Space`** to pause speech at any moment, and press it again to resume right where it left off.
4. **Adjust Speed**:
   - Press **`Ctrl + Alt + Up`** to speed up speech on the fly.
   - Press **`Ctrl + Alt + Down`** to slow down speech on the fly.
5. **Navigate Words (Forward & Backward)**:
   - Press **`Ctrl + Alt + Right`** to skip one word forward.
   - Press **`Ctrl + Alt + Left`** to move back one word and re-read it.
   - **Sequence of Clicks**: Rapid successive clicks accumulate automatically (e.g. 3 rapid clicks = jump 3 words forward or backward) without stuttering or restarting audio repeatedly.
   - **Persistent Re-reading**: Even after speech completes or is stopped, you can press **`Ctrl + Alt + Left`** to move back word-by-word into the previously read text up until a new text selection is captured.
   - **Bilingual Parity**: Word navigation works identically in Hebrew and English (and on translated speech).
6. **Stop Speech**: If you want to interrupt or stop speech completely, press **`Ctrl + Alt + R`** again.
7. **Toggle Passthrough to Focused Application (`Ctrl + Alt + \`)**:
   - If your active application (IDE, terminal, text editor) uses `Ctrl + Alt + R`, `Ctrl + Alt + T` or any other tool shortcut, press **`Ctrl + Alt + \`**.
   - A descending dual-tone chime confirms that **Passthrough Mode is ON**. All shortcuts (except `Ctrl + Alt + \`) are released immediately and handled directly by your focused application.
   - Press **`Ctrl + Alt + \`** again whenever you want to return to text-to-speech reading mode. An ascending dual-tone chime confirms that capturing is active again.

<a id="translate-and-read-ctrl--alt--t"></a>
### 🌐 Translate and Read (`Ctrl + Alt + T`)

1. Select text and press **`Ctrl + Alt + T`**.
2. The tool looks at your **current keyboard language** (the layout of the window you are typing in, at the moment you press the keys):
   - Hebrew keyboard → the result is Hebrew. Any other keyboard layout → the result is English.
3. If the selected text is **already in that language**, it is simply **read as-is** (like `Ctrl + Alt + R`). Otherwise it is **translated into the keyboard language and the translation is read**. Hebrew with some English terms counts as Hebrew.
4. The first sentence is translated and spoken first, and the rest is translated while it plays, so speech starts in about **1 second** (about 0.1 s when you repeat a text; the soft "working" sound plays while you wait). Pause, speed and word navigation work on the translated speech, and pressing `Ctrl + Alt + T` while speaking stops and starts again with the current selection.
5. Translation uses the local **Opus-MT** models (`translation` component). If the optional **TranslateGemma** component is installed, English → Hebrew uses it for more fluent Hebrew (first audio after about 3 s, or about 6 s the first time after it has been idle); if it fails or is too slow, Opus-MT is used automatically. Hebrew → English always uses Opus-MT.
6. Translation is audio only: the translated text is not shown.

> `Ctrl + Alt + T` is also used by Microsoft Word (™ symbol) and JetBrains IDEs ("Surround with"). In those apps, press `Ctrl + Alt + \` (passthrough) first to give them the shortcut.

---

## ⚙️ System Tray Controls

Look at your Windows taskbar system tray (bottom-right corner, near the clock):
- You will see the **Read Aloud** tray icon.
- **Right-click** the icon to open the menu:
  - **Disable / Enable Hotkeys (Passthrough Mode)**: Toggle between passing hotkeys to applications vs reading aloud (equivalent to `Ctrl + Alt + \`).
  - **Test Speech**: Plays a quick test greeting.
  - **Speech Speed**: Switch between Slower (-3), Normal (0), and Faster (+3).
  - **Release Navigation Keys**: Instantly unhooks the arrow keys and clears reading state, giving full control back to VS Code.
  - **Exit**: Cleanly shuts down the utility.

### Optional settings file

Advanced options can be set in `%LOCALAPPDATA%\TextToSpeech\settings.json` (create it if needed; all keys are optional, restart the app after editing). For example:
```json
{"translation_idle_unload_minutes": 10, "translation_gemma_enabled": false}
```
`translation_gemma_enabled: false` keeps an installed TranslateGemma unused (Opus-MT for both directions). Other keys: `translation_gemma_threads`, `translation_gemma_start_timeout_seconds`, `translation_gemma_sentence_timeout_seconds` (defaults in `src/settings.py`).

<a id="known-limitations"></a>
## ⚠️ Known Limitations

- **Voice quality:** nothing local matches Microsoft's online neural voices. The Piper Hebrew voice is neural and clear but a single male voice, flatter than an online voice; the Windows fallback voice Asaf is older and robotic. There is no good small local female Hebrew voice yet. English runs inside Hebrew text use a different (English) voice.
- **Hebrew pronunciation:** Hebrew is normally written without vowels, so the pronunciation model guesses them. It gets most words right but occasionally misreads a word (especially words that are spelled the same but read differently).
- **Translation quality:** Hebrew → English is good. English → Hebrew with Opus-MT is understandable but sometimes awkward and can mistranslate technical terms; the optional TranslateGemma is clearly better but slower and needs ~4.6 GB of RAM while in use.
- **Keyboard language:** only Hebrew layouts produce Hebrew; every other layout counts as English. Some special windows (for example elevated/administrator windows) may not report their layout; then English is assumed.
- **First use after startup:** a read in the first 1-3 seconds after the app starts (while the Hebrew voice is still loading) takes about that long to begin. The first `Ctrl+Alt+T` loads the translation models (about 1 second; TranslateGemma about 3-6 seconds); after 10 idle minutes they are unloaded to free memory and load again on the next use.
- **Word navigation in Hebrew and translated speech** uses estimated word timings, so a skip can occasionally land one word early or late.
- **Speed range:** Hebrew speech goes from half speed to double speed; English uses the Windows voice's own speed scale. A speed change is heard within about half a second (Hebrew, mixed and translated speech switch at the next word boundary; slowing pure English down takes up to about a second to settle).
- **Terminals (Windows Terminal, PowerShell/CMD console, VS Code terminal, Claude Code):** select the text with the terminal's own selection. If a terminal program handles the mouse itself (so dragging doesn't highlight text), hold **Shift** while dragging. The tool copies with `Ctrl + Insert` (VS Code: `Ctrl + Insert`, then `Ctrl + Shift + C`), so it never interrupts the program; with Windows Terminal's `copyOnSelect` the existing selection is used. If nothing can be copied, it says *"Couldn't read the selection in this window."* Other terminal emulators are recognized by name (mintty/Git Bash, ConEmu, WezTerm, Alacritty, Tabby, Hyper); an unrecognized terminal would get the normal `Ctrl + C` copy.
- **Licensing of the Hebrew voice:** non-commercial only (see below).

---

## 🔧 Troubleshooting

If the utility ever stops responding (for example, after your laptop resumes from prolonged deep sleep or **Hibernate** mode):
1. **Quick Restart**:
   - Double-click **`stop.bat`** (or run `.\stop.ps1` in PowerShell).
   - Then double-click **`start.bat`** (or run `pythonw main.pyw`).
   - The tool will immediately reload and re-register all hotkeys.
2. **Reboot**:
   - If a background process or audio device was locked by Windows during hibernation, simply rebooting your computer will cleanly launch the tool fresh on startup.
3. **Check Passthrough Mode**:
   - If `Ctrl + Alt + R` is passing keystrokes directly to your application without reading, you may have accidentally toggled Passthrough Mode on. Press **`Ctrl + Alt + \`** to switch capturing back on (or right-click the system tray icon and click **Enable Hotkeys**).
4. **"Translation is not installed" / robotic Hebrew voice**: the optional component isn't installed. Run `install.bat` again and choose it. `read_aloud.log` in the installation folder says which voice and translator were loaded.

---

<a id="how-to-uninstall"></a>
## 🗑️ How to Uninstall

Double-click **`uninstall.bat`** (in `%LOCALAPPDATA%\ReadAloudTTS`, or in the folder you installed from). The installer records everything it creates in `%LOCALAPPDATA%\TextToSpeech\install-state.json`, and the uninstaller removes exactly that:
- the app (`%LOCALAPPDATA%\ReadAloudTTS`, including its log) and the running app / TranslateGemma helper
- all downloaded models of every optional component, `settings.json` and the install record (`%LOCALAPPDATA%\TextToSpeech`), including any copy a Microsoft Store Python kept in its private storage
- the Startup shortcut (and the legacy `HKCU\...\Run` entry of older versions)
- the Python packages the installer **added** (packages you already had are kept)
- the Microsoft Visual C++ runtime, only if the installer installed it (it asks first)
- temporary files, including the `%TEMP%\ReadAloudTTS-setup` folder of the one-line install

**Python itself is never removed**, even if the installer installed it (remove it in **Settings → Apps** if nothing else needs it). To check that nothing is left, run `tools\verify_uninstall.ps1 -Before` before installing and `tools\verify_uninstall.ps1 -After` after uninstalling (see [INSTALLATION_GUIDE.md](INSTALLATION_GUIDE.md)).

---

## ⚖️ License & Disclaimer

This project is licensed under a strict **Free Non-Commercial License** (see `LICENSE` for the complete legal text):
- **Free for Use**: You are free to use, modify, and share this tool for personal and educational non-commercial purposes.
- **Strictly Non-Commercial**: Charging money, selling, or commercializing this software or its derivative works is strictly prohibited.
- **No Liability / As-Is**: The software is provided **"AS IS" WITHOUT WARRANTY OF ANY KIND**. The author assumes **no responsibility or liability** for any issues, malfunctions, or results arising from the use of this software. Each user uses it entirely at their own risk.

### Third-party models and code

The optional models are downloaded from their original publishers during installation; they are not part of this repository. Their own licenses apply:

| Component | License |
|---|---|
| Piper Hebrew voice "shaul" (Phonikud TTS checkpoints, trained on the **SASPEECH** dataset) | **Non-commercial use only**, subject to the **IPBC (Israeli Public Broadcasting Corporation) terms: no political use and no broadcast use** |
| renikud Hebrew pronunciation model | CC-BY-4.0 |
| Opus-MT tc-big Hebrew → English (Helsinki-NLP) | CC-BY-4.0 |
| Opus-MT English → Hebrew (Helsinki-NLP) | Apache-2.0 |
| TranslateGemma-4B (optional; Google, GGUF conversion by mradermacher) | Gemma Terms of Use |
| llama.cpp runtime (optional, with TranslateGemma) | MIT |
| Vendored code: renikud-plus G2P (`src/vendor/renikud_onnx.py`) and the Piper inference adapted from piper-onnx (`src/piper_voice.py`) | MIT (see `src/vendor/licenses/`) |
| `hebrew-num2words` (pip) | Apache-2.0 |

---

## 📖 Installation Guides (Hebrew & English)
- **English Guide**: [wher-and-how-to-get-it-eng.md](wher-and-how-to-get-it-eng.md)
- **מדריך התקנה בעברית**: [wher-and-how-to-get-it-heb.md](wher-and-how-to-get-it-heb.md)
- **Detailed installation guide**: [INSTALLATION_GUIDE.md](INSTALLATION_GUIDE.md)
