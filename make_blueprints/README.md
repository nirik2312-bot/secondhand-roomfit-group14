# תיקיית `make_blueprints/` – קבצי Blueprint מיוצאים מ-Make (תהליך 1)

> מכילה את שני קבצי ה-JSON הרשמיים שיוצאו מ-Make.com על ידי דניאל שלם עבור תהליך 1 (ייצוא הגדרת הצינור לנספח א').
> **אבטחת מידע:** מפתחות ה-API (`x-goog-api-key`) והסוד המשותף (`X-Webhook-Secret`) הוסתרו בקבצים (`REDACTED`) מטעמי אבטחה.

---

## מבנה התיקייה

```text
make_blueprints/
├── scenario1_webhook_blueprint.json      # תרחיש 1: סריקה מיידית לבקשה מהאתר (Webhook)
├── scenario2_daily_2000_blueprint.json   # תרחיש 2: סריקה יומית אוטומטית ב-20:00
└── README.md                             # מסמך זה
```

---

## פירוט התרחישים
- **`scenario1_webhook_blueprint.json`** – מופעל מיידית בהגשת חיפוש באתר (`gateway:CustomWebHook`), מוריד תמונת השראה אופציונלית, שולף את דפי החיפוש מ"אגורה" ומ"למסירה", מפעיל את `gemini-3.5-flash-lite` עם סכמת JSON קשיחה, מעביר בשער סינון דטרמיניסטי (`agora.co.il` / `lemesira.co.il` בלבד) ושולח את המודעות (או רשימה ריקה) אל `POST /api/webhook/raw-matches`.
- **`scenario2_daily_2000_blueprint.json`** – מופעל אוטומטית מדי ערב ב-`20:00` (שעון ישראל), שולף את כל הבקשות הפעילות מ-`GET /api/active-requests`, עובר עליהן ב-Iterator ומריץ את אותו צינור אימות ושליחה עם `trigger_source: "daily_schedule"`.
