# תיקיית `app/` – קוד השרת (Backend)

> כאן יושבת כל הלוגיקה של **SecondHand RoomFit** בפייתון (`FastAPI`): נתיבי ה-API, הסריקה, האימות והניקוד, מנוע ההדמיה החזותית, מסד הנתונים והגיבוי לענן.

---

## מבנה התיקייה

```text
app/
├── prompts/                   # תבנית ההנחיה (Prompt) להדמיה ב-FLUX.2
├── main.py                    # שרת FastAPI וכל נתיבי ה-API
├── config.py                  # הגדרות, 22 קטגוריות וניהול מודלי Gemini
├── agora_lamesira_scanner.py  # תהליך 1 – סורק HTTP מקומי (למסירה / אגורה)
├── process2_enricher.py       # תהליך 2 – העשרה, OCR, שערים ו-Quarantine
├── process3_stager.py         # תהליך 3 – הדמיה בחדר (FLUX.2 + QA + Cache)
├── cities.py                  # 171 יישובים, מרחק Haversine וציון התאמה
├── db.py                      # מסד נתונים SQLite, לוגים ומעקב Neurons
├── cloud_persistence.py       # גיבוי וסנכרון ל-Supabase Storage
├── mailer.py                  # שליחת התראות מייל (SMTP)
└── __init__.py                # הגדרת חבילת Python
```

---

## פירוט הקבצים לפי תפקיד

### ליבת השרת והתצורה
- **`main.py`** – נקודת הכניסה הראשית (`FastAPI`). מרכז את כל נתיבי ה-API (`/api/searches`, `/api/catalog`, `/api/stage-item`, `/api/webhook/raw-matches`, `/api/active-requests`, `/api/health`, `/api/quota-status`, `/api/logs`, `/api/quarantine` וייצוא CSV), משגר את ה-Webhook ל-Make של דניאל במקביל לסריקה המקומית ומגיש את האתר ואת `/admin`.
- **`config.py`** – טוען משתני סביבה (`.env` / Render), מגדיר את `22` קטגוריות הרהיטים ואת רשימת הדומיינים המאושרים, ומנהל מעבר אוטומטי (`Circuit Breaker`) בין מודלי `Gemini Vision` במקרה של עומס.
- **`__init__.py`** – מסמן את התיקייה כחבילת פייתון תקנית.

### שלושת תהליכי הצינור
- **`agora_lamesira_scanner.py`** *(תהליך 1)* – סורק במקביל את קטגוריות "למסירה" (וגיבוי "אגורה"), מסנן רעשים ומעביר מודעות מועמדות להעשרה.
- **`process2_enricher.py`** *(תהליך 2)* – שולף את דף המודעה וכל תמונות הגלריה, גוזר אוטומטית תמונות `cdn.agora.co.il` למודעות מ-Make, מריץ `Gemini Vision` ל-OCR ולבחירת התמונה המחמיאה, מאמת מידות וקטגוריה (`Pydantic` + `SHA-256` + סינון "נמסר"), מפנה חריגים ל-`Quarantine` ושומר פריטים תקינים בקטלוג.
- **`process3_stager.py`** *(תהליך 3)* – מייצר את ההדמיה בחדר המשתמש: בודק `Cache` קשיח, מונע לחיצות כפולות (`Single-Flight`), שומר על הטלוויזיה והחדר שלך, מסנן חפצי מוכר, מריץ `Cloudflare FLUX.2 Klein 4B` (עם `3` ניסיונות וגיבוי `9B`), מאמת ב-`Pillow` וב-`Gemini QA` ועוקב אחר מכסת `10,000` Neurons ליום.

### נתונים, חישובים ותשתיות
- **`cities.py`** – חישובים דטרמיניסטיים בלבד (`0` AI): טבלת `171` ערים ויישובים בישראל, נרמול שמות, מרחק אווירי (`Haversine`), הערכת עלות הובלה וציון התאמה (`0–100`).
- **`db.py`** – מנהל את `SQLite` (`WAL`), יוצר את הטבלאות, מסנן סודות מלוגים, סופר שימוש יומי ב-Neurons ומסנכרן מיצוי מכסה אמיתי (`HTTP 429`) מול Cloudflare.
- **`cloud_persistence.py`** – מגבה ומשחזר אוטומטית את מסד הנתונים והתמונות ב-`Supabase Storage` כדי לשרוד אתחולים ב-Render Free.
- **`mailer.py`** – שולח מיילי התראה יומיים על מודעות חדשות (ב-`20:00`) והתראת מכסה למפעיל כשנותרות `5` הדמיות.

### תתי-תיקיות
- **`prompts/`** – תבנית ההנחיה החיצונית (`room_staging_prompt.txt`) המשמשת את `process3_stager.py`.
