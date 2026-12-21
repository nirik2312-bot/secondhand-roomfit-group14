from __future__ import annotations

import os
import threading
import time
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

# Verified live free-tier Gemini Vision models in distinct-bucket failover order (no redundant aliases).
# If a model hits 503/429/404/Timeout, we fail over immediately and cool it down.
GEMINI_VISION_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3-flash-preview",
    "gemini-3.6-flash",
    "gemini-3.1-flash-lite",
)

_GEMINI_HEALTH_LOCK = threading.Lock()
_GEMINI_MODEL_COOLDOWN_UNTIL: dict[str, float] = {}


def mark_gemini_model_unhealthy(model: str, cooldown_s: float = 180.0) -> None:
    if not model:
        return
    eff_cd = max(600.0, float(cooldown_s)) if model == "gemini-3.1-flash-lite" else max(5.0, float(cooldown_s))
    with _GEMINI_HEALTH_LOCK:
        _GEMINI_MODEL_COOLDOWN_UNTIL[model] = time.monotonic() + eff_cd


def clear_gemini_model_cooldowns() -> None:
    with _GEMINI_HEALTH_LOCK:
        _GEMINI_MODEL_COOLDOWN_UNTIL.clear()


def get_ordered_gemini_models(primary_model: str) -> list[str]:
    """Returns deduplicated model list, placing fast gemini-3.5-flash-lite ahead of legacy gemini-3.1-flash-lite and skipping cooling-down models."""
    raw: list[str] = []
    p = (primary_model or "").strip()
    seed = GEMINI_VISION_FALLBACK_MODELS if p in ("", "gemini-3.1-flash-lite") else (p, *GEMINI_VISION_FALLBACK_MODELS)
    for m in seed:
        name = (m or "").strip()
        if name and name not in raw:
            raw.append(name)
    now = time.monotonic()
    with _GEMINI_HEALTH_LOCK:
        healthy = [m for m in raw if _GEMINI_MODEL_COOLDOWN_UNTIL.get(m, 0.0) <= now]
        cooling = [m for m in raw if _GEMINI_MODEL_COOLDOWN_UNTIL.get(m, 0.0) > now]
    if len(healthy) >= 2:
        return healthy
    return healthy + cooling


def get_settings() -> dict:
    return {
        "GEMINI_API_KEY": os.getenv("GEMINI_API_KEY", "").strip(),
        "GEMINI_TEXT_MODEL": os.getenv("GEMINI_TEXT_MODEL", "gemini-3.5-flash-lite").strip(),
        "GEMINI_IMAGE_MODEL": os.getenv("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-image").strip(),
        "ENABLE_GEMINI_IMAGE": os.getenv("ENABLE_GEMINI_IMAGE", "false").strip().lower() in ("1", "true", "yes"),
        "CLOUDFLARE_ACCOUNT_ID": os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip(),
        "CLOUDFLARE_API_TOKEN": os.getenv("CLOUDFLARE_API_TOKEN", "").strip(),
        "CLOUDFLARE_IMAGE_MODEL": os.getenv(
            "CLOUDFLARE_IMAGE_MODEL", "@cf/black-forest-labs/flux-2-klein-4b"
        ).strip(),
        "CLOUDFLARE_FALLBACK_MODEL": os.getenv(
            "CLOUDFLARE_FALLBACK_MODEL", "@cf/black-forest-labs/flux-2-klein-9b"
        ).strip(),
        "DAILY_NEURONS_LIMIT": int(os.getenv("DAILY_NEURONS_LIMIT", "10000")),
        "NEURONS_PER_PRIMARY_IMAGE": int(os.getenv("NEURONS_PER_PRIMARY_IMAGE", "89")),
        "NEURONS_PER_FALLBACK_IMAGE": int(os.getenv("NEURONS_PER_FALLBACK_IMAGE", "1550")),
        "DAILY_IMAGE_ALERT_THRESHOLD_REMAINING": int(os.getenv("DAILY_IMAGE_ALERT_THRESHOLD_REMAINING", "5")),
        "MAKE_WEBHOOK_URL": os.getenv("MAKE_WEBHOOK_URL", "").strip(),
        "WEBHOOK_SHARED_SECRET": os.getenv("WEBHOOK_SHARED_SECRET", "group14-partb-secret").strip(),
        "REQUIRE_WEBHOOK_SECRET": os.getenv("REQUIRE_WEBHOOK_SECRET", "false").strip().lower() in ("1", "true", "yes"),
        "ADMIN_TOKEN": os.getenv("ADMIN_TOKEN", "").strip(),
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
    "כיסאות בר",
    "מיטה",
    "שידת לילה",
    "ארון",
    "שידה / קומודה",
    "ספרייה / מדפים",
    "מזנון",
    "ארון נעליים / מתלה",
    "שטיח",
    "מראה",
    "מנורה / גוף תאורה",
    "הדום / פוף",
    "תמונה / ציור לקיר",
    "רהיטי מרפסת / גינה",
    "טלוויזיה",
]
