# SecondHand RoomFit – פרויקט חלק ב' (קבוצה 14)

מערכת מידע משולבת לאיתור רהיטי יד שנייה מ**אגורה** ומ**למסירה**, אימות דטרמיניסטי, חישוב מרחק ועלות הובלה, והדמיה חזותית של הרהיט בתוך החלל האמיתי של המשתמש – בתוך אפליקציית Web מאוחדת אחת.

---

## מבנה 3 התהליכים במערכת
1. **תהליך 1 (מחלק א' – `Make` של דניאל + `Gemini`):** סריקת `אגורה` ו`למסירה` בטריגר `Webhook` מיידי מהאתר ובתזמון יומי ב-`20:00`, סיווג סגנון מול תמונת ההשראה, ומניעת כפילויות ראשונית.
2. **תהליך 2 (`app/process2_enricher.py`):** שליפת התמונה והתיאור המלאים מדף המודעה (`BeautifulSoup`), חילוץ שדות ב-`Gemini Flash`, שער אימות דטרמיניסטי (`Pydantic` + דומיין + `HTTP 200` לתמונה + `SHA-256` + `Quarantine`), חישוב מרחק (`Haversine`), עלות הובלה וציון התאמה (`0–100`), ומייל התראה יומי.
3. **תהליך 3 (`app/process3_stager.py`):** הדמיית הרהיט בתוך תמונת החדר בלחיצת כפתור באתר – כולל `Cache` קשיח (`staged_<item_id>_<room_hash>.png`), `3` ניסיונות חוזרים ב-`Cloudflare Workers AI (FLUX.2 Klein 4B)` (`Exponential Backoff`: `2s -> 5s`), גיבוי אוטומטי ל-`FLUX.2 Klein 9B`, שער אימות `Pillow`, והתראת מכסה אוטומטית כשנותרות `100` תמונות או פחות (חינם לחלוטין – `10,000` Neurons ליום ללא כרטיס אשראי).

---

## הפעלה מקומית (2 דקות)
```powershell
cd C:\Users\nirik\.gemini\antigravity\scratch\FurnitureHub_PartB
pip install -r requirements.txt
copy .env.example .env
uvicorn app.main:app --reload --port 8000
```
לאחר מכן פתחו בדפדפן: `http://127.0.0.1:8000`

### הרצת בדיקות אוטומטיות
```powershell
pytest -v
```

---

## חיבור לתרחיש ה-`Make` של דניאל (5 דקות)
1. **בתרחיש 1 (בקשה חדשה):**
   - החליפו את המודול הראשון (`Watch New Rows`) במודול **`Webhooks -> Custom webhook`**.
   - העתיקו את כתובת ה-Webhook לשדה `MAKE_WEBHOOK_URL` בקובץ `.env`.
   - השדות שמגיעים מהאתר: `search_id`, `furniture_type`, `city`, `inspiration_image_url`, `callback_url`, `trigger_source`.
   - בסוף התרחיש (אחרי סינון המודעות שאושרו), הוסיפו מודול **`HTTP -> Make a request`** (`POST`) לכתובת `callback_url` (כלומר `<PUBLIC_BASE_URL>/api/webhook/raw-matches`) עם Header `X-Webhook-Secret` ו-JSON:
     ```json
     {
       "search_id": "{{1.search_id}}",
       "trigger_source": "make_webhook",
       "matches": [
         {
           "source_site": "אגורה",
           "title": "...",
           "raw_city": "...",
           "style_match_level": "גבוהה",
           "listing_url": "https://www.agora.co.il/..."
         }
       ]
     }
     ```
2. **בתרחיש 2 (תזמון יומי ב-`20:00`):**
   - במקום לקרוא שורות מ-Google Sheets, הוסיפו בהתחלה מודול **`HTTP -> Make a request`** (`GET`) אל `<PUBLIC_BASE_URL>/api/active-requests` (מחזיר את כל הבקשות שבסטטוס `Active`).
   - בסוף הריצה, שלחו את המודעות החדשות ל-`POST /api/webhook/raw-matches` עם `"trigger_source": "daily_schedule"` – והאתר יעדכן את הגלריה וישלח מייל התראה אוטומטית.
