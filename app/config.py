from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DATA_DIR = BASE_DIR / "data"
UPLOADS_DIR = DATA_DIR / "uploads"
STAGED_DIR = DATA_DIR / "staged"
DB_PATH = DATA_DIR / "furniture_hub.db"
PROMPTS_DIR = BASE_DIR / "app" / "prompts"

for _d in (DATA_DIR, UPLOADS_DIR, STAGED_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def get_settings() -> dict:
    return {
        "GEMINI_API_KEY": os.getenv("GEMINI_API_KEY", "").strip(),
        "GEMINI_TEXT_MODEL": os.getenv("GEMINI_TEXT_MODEL", "gemini-3.1-flash-lite").strip(),
        "GEMINI_IMAGE_MODEL": os.getenv("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-image").strip(),
        "MONTHLY_IMAGE_LIMIT": int(os.getenv("MONTHLY_IMAGE_LIMIT", "290")),
        "IMAGE_ALERT_THRESHOLD_REMAINING": int(os.getenv("IMAGE_ALERT_THRESHOLD_REMAINING", "100")),
        "POLLINATIONS_API_KEY": os.getenv("POLLINATIONS_API_KEY", "").strip(),
        "POLLINATIONS_MODEL": os.getenv("POLLINATIONS_MODEL", "seedream").strip(),
        "MAKE_WEBHOOK_URL": os.getenv("MAKE_WEBHOOK_URL", "").strip(),
        "WEBHOOK_SHARED_SECRET": os.getenv("WEBHOOK_SHARED_SECRET", "group14-partb-secret").strip(),
        "SMTP_HOST": os.getenv("SMTP_HOST", "smtp.gmail.com").strip(),
        "SMTP_PORT": int(os.getenv("SMTP_PORT", "587")),
        "SMTP_USER": os.getenv("SMTP_USER", "").strip(),
        "SMTP_PASSWORD": os.getenv("SMTP_PASSWORD", "").strip(),
        "ALERT_EMAIL": os.getenv("ALERT_EMAIL", "").strip(),
        "SUPABASE_URL": os.getenv("SUPABASE_URL", "").strip(),
        "SUPABASE_KEY": os.getenv("SUPABASE_KEY", "").strip(),
        "SUPABASE_BUCKET": os.getenv("SUPABASE_BUCKET", "furniture-media").strip(),
        "PUBLIC_BASE_URL": os.getenv("PUBLIC_BASE_URL", "http://127.0.0.1:8000").strip().rstrip("/"),
    }


ALLOWED_DOMAINS = (
    "agora.co.il",
    "www.agora.co.il",
    "lemesira.co.il",
    "www.lemesira.co.il",
    "lamesira.co.il",
    "www.lamesira.co.il",
)

FURNITURE_TYPES = [
    "ספה",
    "כורסה",
    "שולחן סלון",
    "שולחן כתיבה",
    "שולחן אוכל",
    "כיסא מחשב",
    "כיסאות",
    "מיטה",
    "ארון",
    "שידה / קומודה",
    "ספרייה / מדפים",
    "מזנון",
]
