# מדריך התחלה מהירה והתקנה — Read Aloud Desktop Utility

כלי קל ומהיר הפועל ברקע ב-Windows: מקריא בקול כל טקסט מסומן (ותמונות שבתוכו) בלחיצה על **`Ctrl + Alt + R`**, מתרגם בין עברית לאנגלית ומקריא את התרגום עם **`Ctrl + Alt + T`**, ומקריא גם **רכיבי ממשק שלא ניתן לסמן** (כפתורים, תפריטים, תוויות) או **תמונות ותרשימים** ישירות מתחת לסמן העכבר. הכל רץ **100% מקומית על המחשב** — התוכנה אינה מתחברת לאינטרנט בזמן העבודה.

- **תיעוד מלא, הגדרות ופתרון תקלות (אנגלית):** [README.md](README.md)
- **מדריך התקנה, תיקון והסרה מפורט (אנגלית):** [INSTALLATION_GUIDE.md](INSTALLATION_GUIDE.md)
- **מאגר הפרויקט ב-GitHub:** [https://github.com/shaigotlib/TextToSpeech](https://github.com/shaigotlib/TextToSpeech)
- **הורדת ZIP ישירה:** [https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip](https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip)

---

## ⚡ התקנה בשורה אחת ב-PowerShell (ללא צורך ב-Git או Python מראש)

פתחו **PowerShell** (`Win + X` ← **Terminal** או **PowerShell**) והדביקו:

```powershell
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; $d = "$env:TEMP\ReadAloudTTS-setup"; Invoke-WebRequest https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip -OutFile "$d.zip" -UseBasicParsing; Expand-Archive "$d.zip" $d -Force; & "$d\TextToSpeech-master\install.bat"
```

### אפשרויות התקנה ידניות

- **קובץ ZIP (ללא Git):** הורידו וחלצו את [master.zip](https://github.com/shaigotlib/TextToSpeech/archive/refs/heads/master.zip), ולחצו לחיצה כפולה על **`install.bat`**.
- **באמצעות Git:**
  ```powershell
  git clone https://github.com/shaigotlib/TextToSpeech.git
  cd TextToSpeech
  .\install.ps1
  ```

### מה תוכנית ההתקנה מציעה

לאחר בדיקת Python 3.10+ (והתקנת Python 3.12.10 למשתמש הנוכחי ללא הרשאות מנהל במקרה הצורך) ו-`pywin32`, ההתקנה שואלת לפני הורדת כל רכיב אופציונלי הפועל ללא אינטרנט:

1. **קול עברי טבעי (`hebrew-voice`)** — Piper `"shaul"` + `renikud` (הורדה של 84 MB; ברירת מחדל: **כן**). בלעדיו העברית מוקראת בקול Windows Asaf.
2. **תרגום אופליין (`translation`)** — Opus-MT עברית ↔ אנגלית עבור `Ctrl + Alt + T` (הורדה של 798 MB, ‏331 MB בדיסק אחרי המרה מקומית; ברירת מחדל: **כן**).
3. **תרגום איכותי יותר מאנגלית לעברית (`translation-gemma`)** — TranslateGemma-4B (הורדה של 2.5 GB, כ-4.6 GB זיכרון בזמן התרגום, תחילת הקראה אחרי 3–6 שניות; ברירת מחדל: **לא**).
4. **קריאת תוויות מתמונות ואיתור על המסך (`image-labels`)** — זיהוי טקסט Tesseract אופליין בעברית ובאנגלית + תמיכת UI Automation לתמונות ורכיבי ממשק (~45 MB; ברירת מחדל: **כן**).
5. **קריאת תרשימים ותמונות (`diagram-reading`)** — מודל AI מקומי Qwen3.5-4B המתאר תרשימים, תמונות וצילומי מסך/פלאיירים עמוסי טקסט בעברית או באנגלית (הורדה של 3.5 GB, כ-4 GB זיכרון בזמן התיאור; ברירת מחדל: **לא**).
6. **האצת כרטיס מסך NVIDIA‏ (`diagram-reading-cuda`)** — מקצרת תיאור תרשים מ-8–80 שניות (מעבד) ל-2–6 שניות (הורדה של 0.8 GB / ‏1.4 GB בדיסק; מוצעת רק אחרי בחירת `diagram-reading` במחשבים עם כרטיס NVIDIA בעל 6 GB VRAM ומעלה ודרייבר CUDA 12.4+).

בסיום הכלי נפרס ל-`%LOCALAPPDATA%\ReadAloudTTS`, מוגדר להפעלה אוטומטית בעליית המחשב (קיצור דרך יחיד בתיקיית Startup), ומופעל ברקע במגש המערכת. ניתן להריץ שוב את `install.bat` בכל עת להוספת רכיבים או להמשך הורדה שנקטעה.

---

## 🎧 קיצורי מקשים עיקריים

| קיצור מקשים | פעולה |
| :--- | :--- |
| **`Ctrl + Alt + R`** | **הקראה** של טקסט מסומן (ותמונות שבתוכו) / **עצירה מידית**. ללא טקסט מסומן: מקריא **תמונה** או **רכיב ממשק שלא ניתן לסמן** (כפתור, תיבה נפתחת, לשונית, תווית) מתחת לעכבר, או צילום מסך (`Win + Shift + S`) מהדקה האחרונה. |
| **`Ctrl + Alt + T`** | **תרגום והקראה** לשפת המקלדת הנוכחית של טקסט מסומן (או רכיב ממשק / תמונה מתחת לעכבר) / **עצירה מידית**. |
| **`Ctrl + Alt + Space`** | **השהיה (Pause) / המשך (Resume)**. |
| **`Ctrl + Alt + Up` / `Down`** | **הגברה / האטה** של מהירות הדיבור (`+1` / `-1`). |
| **`Ctrl + Alt + Right` / `Left`** | **דילוג מילה קדימה / חזרה מילה אחורה** (פעיל בזמן הקראה; לחיצות רצופות מצטברות). |
| **`Ctrl + Alt + \`** | **מצב העברת קיצורים (Passthrough)** — מעביר את כל הקיצורים לתוכנה הפעילה (שימושי עבור `Ctrl + Alt + T` ב-Word או בסביבות JetBrains). |

---

## 🏃 טיפים שימושיים וניהול

- **תרגום (`Ctrl + Alt + T`):** העבירו את המקלדת לשפה שבה תרצו **לשמוע** (מקלדת עברית ← עברית; כל מקלדת אחרת ← אנגלית). טקסט שכבר בשפה זו מוקרא כמו שהוא; לחיצה חוזרת עוצרת את ההקראה.
- **אזורים שלא ניתן לסמן:** הצביעו בעכבר על כפתור, תיבה נפתחת או תווית (ללא סימון טקסט) ולחצו `Ctrl + Alt + R` להקראה או `Ctrl + Alt + T` לתרגום.
- **תמונות ותרשימים:** עובד בתוך טקסט מסומן ב-Word, Outlook, Chrome, Edge, Teams ו-PDF; ניתן גם להצביע ישירות על תמונה על המסך (כולל תרשימים ארוכים או לשונית תמונה פתוחה), או לצלם אזור עם `Win + Shift + S` וללחוץ `Ctrl + Alt + R` / `Ctrl + Alt + T` בתוך דקה.
- **הפעלה, עצירה והסרה:** השתמשו ב-**`start.bat`**, **`stop.bat`** או **`uninstall.bat`** בתיקייה `%LOCALAPPDATA%\ReadAloudTTS`. ההסרה מוחקת בצורה נקייה את כל מה שההתקנה הוסיפה (מודלים, הגדרות, קיצור הפעלה וחבילות Python שנוספו), ולעולם אינה מסירה את Python.

---

## 🔒 פרטיות ורישיון

- **100% מקומי ופרטי:** שום טקסט או תמונה לא עוזבים את המחשב. רק תוכנית ההתקנה מורידה קבצים שאישרתם עם אימות SHA-256. תהליכי העזר המקומיים (`llama-server`) מאזינים ל-`127.0.0.1` בלבד עם `--offline`.
- **רישיון לא-מסחרי:** לשימוש אישי וחינוכי לא-מסחרי בלבד, ללא תשלום, וניתנת **"כפי שהיא" (AS IS) ללא כל אחריות** (ראו [LICENSE](LICENSE)). למודלים האופציונליים רישיונות משלהם — בפרט הקול העברי Piper `"shaul"` מיועד **לשימוש לא-מסחרי בלבד בכפוף לתנאי תאגיד השידור (IPBC: ללא שימוש פוליטי וללא שידור)**; פירוט מלא של Opus-MT, Qwen3.5-4B, Tesseract OCR, renikud, llama.cpp, TranslateGemma (תנאי Gemma) ו-NVIDIA CUDA מופיע ב-[README.md](README.md).
