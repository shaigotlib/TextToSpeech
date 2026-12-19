# Where and How to Get and Install Read Aloud Desktop Utility

A lightweight Windows background utility that reads aloud any selected text across your applications whenever you press **`Ctrl + Alt + R`**, and translates Hebrew ↔ English and reads the translation with **`Ctrl + Alt + T`**. Everything runs on your computer; the app makes no network calls.

---

## 🔗 Repository Download Link

- **Public GitHub Repository**: [https://github.com/shaigotlib/TextToSpeech](https://github.com/shaigotlib/TextToSpeech)
- **Direct ZIP Download**: [https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip](https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip)

---

## ⚡ Super Fast Installation (1-Line PowerShell Command)

Open **PowerShell** (press `Win + X` then choose **Terminal** or **PowerShell**) and paste this single command:

```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; $d = "$env:TEMP\ReadAloudTTS-setup"; Invoke-WebRequest https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip -OutFile "$d.zip" -UseBasicParsing; Expand-Archive "$d.zip" $d -Force; & "$d\TextToSpeech-master\install.bat"
```

The script will automatically:
1. Verify whether Python 3.10+ is installed. If not, ask your permission and install Python 3.12 from python.org for your user only (no administrator rights needed; nothing else, such as Git, is required).
2. Verify the required dependency (`pywin32`) and ask your permission before downloading it.
3. Offer the **optional offline components**, each with its size, and ask before downloading any of them:
   - **Natural Hebrew voice** (84 MB download; default Yes). Without it Hebrew is read by the Windows voice Asaf.
   - **Translation for `Ctrl + Alt + T`** (Opus-MT, 798 MB download, 331 MB after local conversion; default Yes).
   - **Higher-quality English → Hebrew translation** (TranslateGemma-4B, 2.5 GB download, ~4.6 GB RAM while in use, speech starts ~3-6 s after the shortcut; **default No**).
4. Automatically deploy the tool to standard Windows application directory (`%LOCALAPPDATA%\ReadAloudTTS`).
5. Configure Windows auto-start upon reboot/login (one Startup-folder shortcut).
6. Launch the tool silently in the background (visible in your system tray).

---

## 🛠️ Step-by-Step Manual Installation

### Option A: Using Git
1. Open PowerShell and clone the project:
   ```powershell
   git clone https://github.com/shaigotlib/TextToSpeech.git
   cd TextToSpeech
   ```
2. Double-click **`install.bat`** (or run `.\install.ps1` in PowerShell).

### Option B: Download ZIP without Git
1. Go to [https://github.com/shaigotlib/TextToSpeech](https://github.com/shaigotlib/TextToSpeech).
2. Click the green **Code** button and select **Download ZIP**.
3. Extract the downloaded ZIP folder to your computer.
4. Open the extracted folder and double-click **`install.bat`**.

---

## 🎧 Shortcuts Cheat Sheet

| Shortcut | Action |
| :--- | :--- |
| **`Ctrl + Alt + R`** | **Read Aloud** selected text / **Stop** ongoing speech |
| **`Ctrl + Alt + T`** | **Translate** into your current keyboard language and read it (text already in that language is read as-is) / **Stop** ongoing speech |
| **`Ctrl + Alt + Space`** | **Pause / Resume** speech |
| **`Ctrl + Alt + Up`** | **Speed Up** speech rate (+1) |
| **`Ctrl + Alt + Down`** | **Slow Down** speech rate (-1) |
| **`Ctrl + Alt + Right`** | Skip forward one word (active while reading) |
| **`Ctrl + Alt + Left`** | Move back one word and re-read it (active while reading) |
| **`Ctrl + Alt + \`** | **Toggle Passthrough Mode** (passes shortcuts to focused app) |

---

## 🏃 Running and Stopping

- **Launch manually**: Double-click `start.bat` (or run `pythonw main.pyw`).
- **Stop running instance**: Double-click `stop.bat` (leaves auto-start intact for next reboot).
- **Clean uninstall**: Double-click `uninstall.bat`. It removes everything the installer added (the app, all downloaded models, the autostart shortcut, the Python packages it added, temporary files) and never removes Python itself. `tools\verify_uninstall.ps1 -Before` / `-After` checks that nothing is left.
- **Add a component later**: run `install.bat` again.

---

## 🌐 Translate and Read (`Ctrl + Alt + T`)

- Switch your keyboard to the language you want to **hear** (Hebrew layout → Hebrew; any other layout → English), select text, and press `Ctrl + Alt + T`.
- Text already in that language is read as-is; otherwise it is translated and the translation is read. The first sentence plays after about a second while the rest is translated.
- Press `Ctrl + Alt + T` again to **stop**, just like `Ctrl + Alt + R`: while anything is speaking or being prepared (a translation, a picture description, a normal read) it only stops, without starting a new translation.
- `Ctrl + Alt + T` also means ™ in Word and "Surround with" in JetBrains IDEs: press `Ctrl + Alt + \` there to pass the shortcut to the app.

---

## 🖼️ Images and Diagrams (`Ctrl + Alt + R`, `Ctrl + Alt + T`)

- Images inside a selection copied from **Word or Outlook** are read in place. Without the diagram model you hear their labels: "Image with labels: A, B, C." (Tesseract OCR, Hebrew and English, optional `image-labels` component), and once per read "Diagram reading is not installed.".
- **Optional diagram reading (offline, default No in the installer, about 3.5 GB):** a local AI model (Qwen3.5-4B) with Tesseract OCR recognizes each picture and reads it:
  - a picture that is **mostly text** (an HR flyer, an announcement, a screenshot): "Image with text." and **all its text** in reading order, in its own languages, with dates, times, phone numbers and links exact;
  - a **diagram**: "Diagram.", a short summary, then every connection ("Start leads to Read user input. Input valid? leads to Show error, labeled No."), labels as written;
  - a **photo**: "Image." and a short description.
- **Language:** a picture is described in the language of the text around it (a picture in a Hebrew e-mail in Hebrew); with nothing selected, and with `Ctrl + Alt + T`, in your keyboard language. `Ctrl + Alt + T` also translates the text of a picture into the keyboard language.
- About 8-20 seconds per diagram and 50-80 seconds per text picture on the processor, 2-6 seconds with the optional NVIDIA add-on. If a description isn't ready when reading reaches it, you hear "Describing image...", a two-tone waiting sound, and "Still working on the image." every 10 seconds (up to about 45 seconds; for a text picture 75 seconds or more on a slow processor, at most 150; then "Image skipped.").
- On **web pages (Chrome, Edge, including Gmail and Outlook on the web), in the new Outlook, in Teams and in PDF viewers**, pictures in your selection are taken from the screen (nothing is downloaded), so they must be visible when you press `Ctrl + Alt + R`; a picture scrolled out of view is announced as "Image off screen, skipped.". In e-mail, click "Download pictures" / "Show images" first if the program blocked them, and open attachments first.
- **Nothing selected:** point at a picture and press `Ctrl + Alt + R` (or `Ctrl + Alt + T` for the keyboard language and a translation of its text), or press `Win + Shift + S`, select an area, and press the key within a minute.

---

## 🔒 Privacy & Internet Use

- **Nothing you select leaves your computer.** Reading, translating, reading image labels and describing diagrams, in Hebrew and English, run locally with local models and the built-in Windows features. The app makes no network calls and works the same offline.
- Descriptions of images are kept in memory only; images are never written to disk or sent anywhere.
- **Only the installer downloads**, and only the components you approve (from pinned sources, verified by sha256 checksums).
- The optional TranslateGemma and diagram-reading components run a local helper program that the app talks to over the computer's internal loopback address (127.0.0.1) only.

---

## ⚖️ License & Disclaimer

This software is provided **100% free of charge for non-commercial use only**. Charging money, selling, or monetizing this code or derivative works is strictly prohibited. The software is provided **"AS IS" WITHOUT WARRANTY OF ANY KIND**; the author assumes no responsibility or liability for any consequences or results of using this software. See `LICENSE` for details.

The optional models keep their own licenses: the Piper Hebrew voice is **non-commercial only, under the IPBC terms (no political or broadcast use)**; Opus-MT is CC-BY-4.0 (Hebrew → English) and Apache-2.0 (English → Hebrew); renikud is CC-BY-4.0; TranslateGemma is under the Gemma Terms of Use. See the README for the full list.
