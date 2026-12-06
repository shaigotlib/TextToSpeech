# Read Aloud Desktop Utility

A lightweight background Windows utility that reads aloud any selected text across your applications whenever you press **`Ctrl + Alt + R`**.

---

## 🚀 Key Features

- **Global Shortcuts (Consistent `Ctrl + Alt` Family):**
  - **`Ctrl + Alt + R`**: Read selected text aloud / Stop speech.
  - **`Ctrl + Alt + Space`**: Pause / Resume ongoing speech.
  - **`Ctrl + Alt + Up`**: Increase speech speed (+1).
  - **`Ctrl + Alt + Down`**: Decrease speech speed (-1).
  - **`Ctrl + Alt + Right`**: Skip one word forward (active while reading; accumulates multi-clicks).
  - **`Ctrl + Alt + Left`**: Move back one word and re-read it (active while reading; accumulates multi-clicks).
  - **`Ctrl + Alt + \`**: **Toggle Shortcut Passthrough Mode** — When toggled, all tool shortcuts (such as `Ctrl+Alt+R`, `Ctrl+Alt+Space`, etc.) are released and passed directly to your focused application so they can be handled by it. Pressing `Ctrl + Alt + \` again restores capturing so `Ctrl+Alt+R` reads text aloud again.
  - **Zero App Interference:** Arrow navigation shortcuts (`Ctrl+Alt+Left/Right`) are dynamically hooked **only while reading text** and automatically released back to VS Code and other applications when reading is not active, or via "Release Navigation Keys" in the tray menu.
- **Laptop Lid / Sleep & Wake Robustness:** Uses the native Windows kernel `RegisterHotKey` subsystem together with automatic `WM_POWERBROADCAST` (sleep/wake/resume) and `WM_WTSSESSION_CHANGE` (screen lock/unlock/logon) listeners. Closing your laptop lid, sleeping, or locking will never break the hotkeys — they are verified and re-registered upon opening and unlocking.
- **Bilingual Hebrew & English Support with Native Pronunciation:**
  - **Automatic Language Detection:** Seamlessly handles pure Hebrew, pure English, and mixed Hebrew/English sentences.
  - **Fluent Hebrew Speech (sentence-sized chunks, no gaps):** When Hebrew text is included, the engine reads it with Microsoft's online neural voices (needs internet; see **Privacy & Internet Use** below) in natural sentence/clause sized chunks with continuous prosody. The first chunk is kept short so speech starts in about 1-1.5 seconds; the next chunks are synthesized in the background while the current one plays and are handed off seamlessly (the silence that neural clips carry at their end is trimmed). Slow or failed network requests are automatically retried and duplicated, and text you re-read is served from a small in-memory cache. Stop (`Ctrl+Alt+R`), Pause (`Ctrl+Alt+Space`), Speed (`Ctrl+Alt+Up/Down`, applied from the next chunk) and Word Navigation (`Ctrl+Alt+Left/Right`) stay responsive at all times.
  - **Soft "working" sound:** While Hebrew speech is being prepared and nothing is playing yet (or if the network stalls between chunks), a quiet, gentle tick repeats about once a second so you know the tool is busy. It stops the moment speech starts, and immediately on Stop, Pause, or any error.
  - **Native English Pronunciation inside Hebrew text:** Mixed text is split into language runs: English runs (technical words, product names, shortcuts like `Ctrl + Alt + R`) are spoken by a native English online neural voice (`Jenny`) and Hebrew runs by the natural Hebrew neural voice (`Hila`), in the original reading order. Symbols and numbers stay with the words around them (so `Ctrl + Alt + R` is read as one English phrase), and language switches inside a sentence are joined with only a very short pause.
  - **PowerShell / Terminal Visual Reversal Correction:** Windows PowerShell and console windows store Hebrew text in visual left-to-right buffer order. The tool detects when text is captured from terminal/console windows and restores the true right-to-left logical reading order while keeping standard GUI apps (Notepad, Chrome, Teams, Outlook, Word) 100% untouched.
- **Universal Application Support:**
  - **PowerShell / Windows Terminal / CMD**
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
- **Clipboard Safe:** Captures highlighted text without overwriting or losing your previous clipboard contents.
- **Privacy & Internet Use (what stays on your computer):**
  - **Pure English text is 100% local and offline:** It is spoken by the built-in Windows speech synthesis (SAPI5) and is never sent anywhere. No cloud keys, no fees, no internet needed. The same applies to text with only numbers, punctuation or symbols (no Hebrew letters).
  - **Hebrew and mixed Hebrew/English text is sent online:** Whenever the selected text contains a Hebrew letter, the whole selection, including its English words, numbers and symbols, is sent to Microsoft's online neural voice service (through the `edge-tts` library) to be spoken by the natural `Hila` / `Jenny` voices. This needs an internet connection, and that text leaves your computer. Don't read Hebrew text aloud with this tool if you're not comfortable sending it to Microsoft.
  - **Without internet:** If the online voice service can't be reached when a Hebrew/mixed read starts, the tool retries (the soft "working" sound plays meanwhile; usually a couple of seconds, up to about a minute if the network hangs instead of failing) and then reads the text with the local Windows SAPI5 voice instead. The standard Windows voices are English-only and make no sound for Hebrew words, so you'll hear only the English words and numbers unless a Hebrew SAPI5 voice is installed. If the connection drops in the middle of a read, the parts that can't be fetched are skipped silently, with no notice. See [Known Limitations](#known-limitations). If the `edge-tts` package isn't installed, all text, Hebrew included, is read by the local SAPI5 voice.
- **Zero-Distraction Background Execution:** Runs silently via `pythonw.exe` without an open terminal window.
- **Automatic Startup:** Starts automatically every time your laptop restarts or you log in.

---

## 🛠️ Quick Installation (1-Click)

### ⚡ Super Fast (Single PowerShell Command)
Copy and paste this into **PowerShell** to clone and install in one step:
```powershell
git clone https://github.com/shaigotlib/TextToSpeech.git "$HOME\TextToSpeech"; & "$HOME\TextToSpeech\install.bat"
```

### Option A: Clone & Double-Click
1. Clone the repository:
   ```bash
   git clone https://github.com/shaigotlib/TextToSpeech.git
   ```
2. Double-click **`install.bat`** in the downloaded folder. It automatically checks prerequisites, asks permission for any needed installs, and configures everything.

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
- **Empty Computer Support (Zero-Dependency Initial Setup)**: If Python is not installed at all, the installer detects this, clearly explains that Python 3.10+ is required, and asks your permission: `"Would you like to install Python 3.10 now? [Y/n]"`. Upon approval, it installs Python automatically via `winget` or downloads the official installer directly from python.org. If declined, it exits cleanly without making any system changes.
- **Older Python Detection & Upgrade Prompt**: If an older Python version (such as Python 3.8 or 3.9) is installed, the installer detects that it is below the minimum required version (3.10), explains why (for async neural speech and typing support), and asks your permission: `"Would you like to install/upgrade to Python 3.10+ alongside your existing Python? [Y/n]"`. It will never upgrade or replace your Python environment without explicit user approval.
- **Dependency Verification & Permission**: Checks for required Python packages (`pywin32`, `edge-tts`). If any are missing, it asks permission before installing them via pip.
- **Windows Speech Engine Check**: Verifies that Windows Speech Synthesis (SAPI5) voices are available.
- **Dual-Layer Auto-Start**: Configures auto-start via both the Windows Startup folder (`shell:startup`) and User Registry Run key (`HKCU\...\Run`).
- **Running Instance Management**: Terminates any previous instances cleanly before starting the updated service.
- **Optional Updates**: Supports `.\install.ps1 -UpdateDependencies` to check and prompt for updating existing packages.

---

## 🏃 Manual Launch & Management Scripts

- **Start Utility (One-Click Launch)**:
  - Double-click **`start.bat`** (or run `pythonw main.pyw` in PowerShell).
  - Starts the background service immediately without an open console window.
- **Stop Specific Running Instance (Without Uninstalling)**:
  - Double-click **`stop.bat`** (or run `.\stop.ps1` in PowerShell).
  - Stops any currently active Read Aloud processes immediately.
  - Leaves auto-start and shortcuts intact so it still runs automatically after reboot.
- **Uninstall / Clean Removal (Stop & Remove from Startup)**:
  - Double-click **`uninstall.bat`** (or run `.\uninstall.ps1` in PowerShell).
  - Terminates all running instances, removes the Startup folder shortcut (`ReadAloudTTS.lnk`), and deletes the `HKCU\...\Run` registry key so it will no longer launch automatically on reboot.

---

## 🔄 How Automatic Launch on Laptop Restart Works

When you install, the utility configures dual-layer startup protection:
1. **Startup Folder Shortcut**: `ReadAloudTTS.lnk` in:
   ```
   %APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\ReadAloudTTS.lnk
   ```
2. **Registry Autostart Key**:
   ```
   HKCU\Software\Microsoft\Windows\CurrentVersion\Run -> ReadAloudTTS
   ```

Every time you log into Windows or reboot your laptop, Windows automatically starts the utility silently using `pythonw.exe` without popping up any black console windows. A single-instance mutex prevents duplicate background instances from running simultaneously.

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
   - **Bilingual Parity**: Word navigation works identically in Hebrew and English.
6. **Stop Speech**: If you want to interrupt or stop speech completely, press **`Ctrl + Alt + R`** again.
7. **Toggle Passthrough to Focused Application (`Ctrl + Alt + \`)**:
   - If your active application (IDE, terminal, text editor) uses `Ctrl + Alt + R` or any other tool shortcut, press **`Ctrl + Alt + \`**.
   - A descending dual-tone chime confirms that **Passthrough Mode is ON**. All shortcuts (except `Ctrl + Alt + \`) are released immediately and handled directly by your focused application.
   - Press **`Ctrl + Alt + \`** again whenever you want to return to text-to-speech reading mode. An ascending dual-tone chime confirms that capturing is active again.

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

<a id="known-limitations"></a>
## ⚠️ Known Limitations

- **Offline Hebrew is silent:** When Microsoft's online voice service can't be reached, Hebrew and mixed Hebrew/English text falls back to the local Windows SAPI5 voice. The standard Windows voices are English-only, so the Hebrew words are silent; only the English words and numbers are heard unless a Hebrew SAPI5 voice is installed.
- **Offline fallback delay:** Before falling back to SAPI5, the tool retries the online service. This usually takes a couple of seconds, but can take up to about a minute if the network hangs instead of failing.
- **Mid-read connection loss is silent:** If the connection drops during a Hebrew/mixed read, the chunks that can't be fetched are skipped silently, with no audible or visual notice.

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

---

## 🗑️ How to Uninstall

To remove the utility from auto-startup, stop any running instances, and clean the application directory:
- Double-click **`uninstall.bat`**, or run:
```powershell
.\uninstall.ps1
```

---

## ⚖️ License & Disclaimer

This project is licensed under a strict **Free Non-Commercial License** (see `LICENSE` for the complete legal text):
- **Free for Use**: You are free to use, modify, and share this tool for personal and educational non-commercial purposes.
- **Strictly Non-Commercial**: Charging money, selling, or commercializing this software or its derivative works is strictly prohibited.
- **No Liability / As-Is**: The software is provided **"AS IS" WITHOUT WARRANTY OF ANY KIND**. The author assumes **no responsibility or liability** for any issues, malfunctions, or results arising from the use of this software. Each user uses it entirely at their own risk.

---

## 📖 Installation Guides (Hebrew & English)
- **English Guide**: [wher-and-how-to-get-it-eng.md](wher-and-how-to-get-it-eng.md)
- **מדריך התקנה בעברית**: [wher-and-how-to-get-it-heb.md](wher-and-how-to-get-it-heb.md)
