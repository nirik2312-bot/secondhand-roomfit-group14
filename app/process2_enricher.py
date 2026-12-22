from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import io
import ipaddress
import json
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Literal, Optional
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlparse, urlunparse

import requests
from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup
from PIL import Image, ImageOps
from pydantic import BaseModel, Field, ValidationError, field_validator

Image.MAX_IMAGE_PIXELS = 50_000_000

from app.cities import (
    calculate_fit_score,
    estimate_delivery_cost_ils,
    haversine_km,
    normalize_city,
)
from app.cloud_persistence import backup_db_to_cloud, persist_media_file
from app.config import (
    ALLOWED_DOMAINS,
    get_ordered_gemini_models,
    get_settings,
    mark_gemini_model_unhealthy,
)
from app.db import (
    add_quarantine,
    get_conn,
    log_audit,
    sha256_text,
    utc_now_iso,
)
from app.mailer import notify_new_matches

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "he-IL,he;q=0.9,en-US;q=0.8",
}

_ORIG_REQUESTS_GET = requests.get
_ORIG_REQUESTS_POST = requests.post
_HTTP_POOL = requests.Session()
_HTTP_POOL.headers.update(HTTP_HEADERS)
_pool_adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
_HTTP_POOL.mount("https://", _pool_adapter)
_HTTP_POOL.mount("http://", _pool_adapter)


def _pooled_get(url: str, **kwargs: Any) -> requests.Response:
    """Uses persistent TLS connection pool in production while remaining 100% patchable by requests.get in tests."""
    if requests.get is not _ORIG_REQUESTS_GET:
        return requests.get(url, **kwargs)
    return _HTTP_POOL.get(url, **kwargs)


def _pooled_post(url: str, **kwargs: Any) -> requests.Response:
    """Uses persistent TLS connection pool in production while remaining 100% patchable by requests.post in tests."""
    if requests.post is not _ORIG_REQUESTS_POST:
        return requests.post(url, **kwargs)
    return _HTTP_POOL.post(url, **kwargs)


class RawMatchInput(BaseModel):
    source_site: str = Field(default="אגורה", min_length=1)
    title: str = Field(..., min_length=1, max_length=250)
    raw_city: str = ""
    style_match_level: str = "בינונית"
    listing_url: str = Field(..., min_length=1)
    price_ils: int = Field(default=0, ge=0, le=50000)
    # Optional pre-supplied fields (helpful for tests or enriched webhooks)
    image_url: Optional[str] = None
    description: Optional[str] = None

    @field_validator("raw_city", "style_match_level", "source_site", "listing_url", mode="before")
    @classmethod
    def coerce_str(cls, v: Any) -> str:
        return str(v or "").strip()

    @field_validator("title", mode="before")
    @classmethod
    def coerce_and_trim_title(cls, v: Any) -> str:
        return str(v or "").strip()[:240]

    @field_validator("source_site", mode="after")
    @classmethod
    def normalize_source_site(cls, v: str) -> str:
        low = v.strip().lower()
        if any(k in low for k in ("למסירה", "lemesira", "lamesira")):
            return "למסירה"
        if any(k in low for k in ("אגורה", "agora")):
            return "אגורה"
        return v or "אגורה"

    @field_validator("price_ils", mode="before")
    @classmethod
    def coerce_price(cls, v: Any) -> int:
        if v is None or v == "":
            return 0
        if isinstance(v, (int, float)):
            return max(0, int(v))
        digits = re.sub(r"[^\d]", "", str(v))
        return int(digits) if digits else 0


class RawMatchesWebhookPayload(BaseModel):
    search_id: int = Field(..., ge=1)
    trigger_source: str = "make_webhook"
    matches: list[RawMatchInput] = Field(default_factory=list)


class ExtractedAttributesGate(BaseModel):
    """Strict deterministic Pydantic gate validated AFTER the Gemini extraction & vision step."""

    item_condition: Literal["כמו חדש", "טוב", "דורש תיקון", "לא צוין"]
    size_class: Literal["קטן", "בינוני", "גדול"]
    floor_no_elevator: bool
    neighborhood: str = Field(default="", max_length=80)
    short_summary_he: str = Field(default="", max_length=240)
    visual_spec_en: str = Field(default="", max_length=260)
    dimensions_text: str = Field(default="", max_length=140)
    estimated_dimensions_cm: str = Field(default="", max_length=120)
    pickup_details: str = Field(default="", max_length=140)
    best_photo_index: int = Field(default=0, ge=0, le=3)
    category_match: bool = True
    visual_style_match: Literal["גבוהה", "בינונית", "נמוכה", "לא צוין"] = "לא צוין"
    color_match: Literal["גבוהה", "בינונית", "נמוכה", "לא צוין"] = "לא צוין"
    shape_match: Literal["גבוהה", "בינונית", "נמוכה", "לא צוין"] = "לא צוין"
    material_style_match: Literal["גבוהה", "בינונית", "נמוכה", "לא צוין"] = "לא צוין"

    @field_validator("item_condition", mode="before")
    @classmethod
    def normalize_condition(cls, v: Any) -> Any:
        s = str(v or "").strip()
        cond_aliases = {
            "חדש": "כמו חדש",
            "חדשה": "כמו חדש",
            "מעולה": "כמו חדש",
            "מצוין": "כמו חדש",
            "מצוינת": "כמו חדש",
            "משומש": "טוב",
            "משומשת": "טוב",
            "תקין": "טוב",
            "תקינה": "טוב",
            "שמור": "טוב",
            "שמורה": "טוב",
            "טובה": "טוב",
            "סביר": "טוב",
            "לתיקון": "דורש תיקון",
            "פגום": "דורש תיקון",
            "בלוי": "דורש תיקון",
            "": "לא צוין",
        }
        return cond_aliases.get(s, s)

    @field_validator("size_class", mode="before")
    @classmethod
    def normalize_size(cls, v: Any) -> Any:
        s = str(v or "").strip()
        return {"קטנה": "קטן", "בינונית": "בינוני", "גדולה": "גדול"}.get(s, s)

    @field_validator("visual_style_match", "color_match", "shape_match", "material_style_match", mode="before")
    @classmethod
    def normalize_match_level(cls, v: Any) -> Any:
        s = str(v or "").strip()
        if not s:
            return "לא צוין"
        return {"גבוה": "גבוהה", "בינוני": "בינונית", "נמוך": "נמוכה"}.get(s, s)

    @field_validator("best_photo_index", mode="before")
    @classmethod
    def coerce_best_photo_index(cls, v: Any) -> int:
        try:
            idx = int(v)
            return idx if 0 <= idx <= 3 else 0
        except Exception:
            return 0

    @field_validator("neighborhood", mode="before")
    @classmethod
    def clean_neighborhood(cls, v: Any) -> str:
        return str(v or "").strip()[:80]

    @field_validator("dimensions_text", "estimated_dimensions_cm", mode="before")
    @classmethod
    def clean_dims_spec(cls, v: Any) -> str:
        s = str(v or "").strip()[:140]
        low = s.lower()
        empty_markers = (
            "לא צוין",
            "לא מופיע",
            "אין מידות",
            "ללא מידות",
            "לא ידוע",
            "לא נמסר",
            "אין פרטים",
            "בתמונות",
            "none",
            "null",
            "n/a",
        )
        if not s or low in ("אין", "ללא", "-", "–", "—") or any(m in low for m in empty_markers):
            return ""
        if not re.search(r"\d", s):
            return ""
        return s

    @field_validator("pickup_details", mode="before")
    @classmethod
    def clean_pickup_spec(cls, v: Any) -> str:
        s = str(v or "").strip()[:140]
        if s.lower() in ("לא צוין", "אין", "ללא", "none", "null", "n/a", "-", "–", "—"):
            return ""
        return s

    @field_validator("short_summary_he", mode="before")
    @classmethod
    def clean_summary_he(cls, v: Any) -> str:
        s = str(v or "").strip()
        if not s:
            return ""
        # Strip any stray Arabic/Cyrillic/CJK script bleed occasionally emitted inside Hebrew words by Flash-Lite
        if re.search(r"[\u0600-\u06FF\u0400-\u04FF\u4E00-\u9FFF]", s):
            # Repair common Arabic-in-Hebrew character bleed in furniture words, otherwise strip foreign chars
            s = re.sub(r"מג[\u0600-\u06FF]+(?:ות)?", "מגירות", s)
            s = re.sub(r"[\u0600-\u06FF\u0400-\u04FF\u4E00-\u9FFF]+", "", s)
            s = " ".join(s.split())
        if len(s) > 230:
            cut = s[:230]
            sp = cut.rfind(" ")
            s = cut[:sp].rstrip(",.;:-– ") if sp > 120 else cut
        return s

    @field_validator("visual_spec_en", mode="before")
    @classmethod
    def clean_visual_spec_en(cls, v: Any) -> str:
        s = " ".join(str(v or "").split()).strip()
        if len(s) > 255:
            cut = s[:255]
            sp = cut.rfind(" ")
            s = cut[:sp].rstrip(",;:- ") if sp > 140 else cut
        return s


# Deterministic physical sanity bounds (min_cm, max_cm) for ANY single dimension axis per furniture category.
# Prevents hallucinated phone numbers, years, miniature (3 cm) or giant (900 cm) estimates from ever reaching UI/staging.
FURNITURE_DIM_BOUNDS_CM: dict[str, tuple[int, int]] = {
    "ספה": (45, 360),
    "כורסה": (45, 160),
    "שולחן סלון": (25, 180),
    "שולחן כתיבה": (40, 220),
    "שולחן אוכל": (55, 320),
    "כיסא מחשב": (40, 145),
    "כיסאות": (35, 125),
    "כיסאות בר": (30, 125),
    "מיטה": (25, 250),
    "שידת לילה": (25, 95),
    "ארון": (30, 340),
    "שידה / קומודה": (25, 240),
    "ספרייה / מדפים": (15, 260),
    "מזנון": (25, 260),
    "ארון נעליים / מתלה": (15, 220),
    "שטיח": (50, 420),
    "מראה": (25, 240),
    "מנורה / גוף תאורה": (12, 230),
    "הדום / פוף": (25, 130),
    "תמונה / ציור לקיר": (20, 220),
    "רהיטי מרפסת / גינה": (35, 320),
    "טלוויזיה": (3, 210),
}

ESTIMATE_TAG = "(הערכה חזותית)"


def is_estimated_dimensions(dims_text: str) -> bool:
    s = (dims_text or "").strip()
    if not s:
        return False
    return (
        "הערכה" in s
        or "משוער" in s
        or "בערך" in s
        or s.startswith("~")
        or bool(re.search(r"(?:^|\s)כ-\d", s))
    )


def has_verified_dimensions(dims_text: str) -> bool:
    s = (dims_text or "").strip()
    return bool(s) and not is_estimated_dimensions(s)


def sanitize_estimated_dimensions(raw_est: str, furniture_type: str) -> str:
    """
    Deterministic physical-bounds gate for AI visual dimension estimates.
    Accepts structured axes (רוחב/אורך/עומק/גובה/קוטר) or WxDxH / WxH patterns,
    validates every number against realistic cm bounds for the furniture type,
    and tags the output explicitly with '(הערכה חזותית)' so estimates are never confused with seller facts.
    Returns '' if unparseable or physically implausible.
    """
    s = (raw_est or "").strip()
    if not s:
        return ""
    # Strip any pre-existing estimate labels, Hebrew כ- prefix, or tildes before re-formatting cleanly
    s = re.sub(r"\(?\s*(?:הערכה(?:\s+חזותית)?|משוער(?:ות)?|בערך)\s*\)?", "", s)
    s = re.sub(r"(?:^|(?<=[\s:·]))כ-(?=\d)", "", s).replace("~", "").strip()
    min_cm, max_cm = FURNITURE_DIM_BOUNDS_CM.get(furniture_type, (15, 320))

    def _to_cm(num_str: str, unit_str: str) -> Optional[int]:
        try:
            val = float(num_str.replace(",", "."))
        except Exception:
            return None
        u = (unit_str or "").strip().lower()
        if u in ("מ'", "מ", "מטר", "מטרים", "m"):
            val *= 100.0
        cm = int(round(val))
        if cm < min_cm or cm > max_cm:
            return None
        return cm

    parts: list[str] = []
    seen_axes: set[str] = set()
    axis_re = re.compile(
        r"(רוחב|אורך|עומק|גובה|קוטר)\s*[:\-–~]?\s*(\d+(?:[.,]\d+)?)\s*(ס\"מ|ס''מ|סמ|מ'|מטר|מטרים|cm|m)?"
    )
    for m in axis_re.finditer(s):
        axis, num_s, unit_s = m.group(1), m.group(2), m.group(3) or ""
        if axis in seen_axes:
            continue
        cm = _to_cm(num_s, unit_s)
        if cm is None:
            return ""  # Any physically absurd axis rejects the whole estimate cleanly
        seen_axes.add(axis)
        parts.append(f"{axis} ~{cm}")

    if len(parts) >= 2:
        return f'{" · ".join(parts)} ס"מ {ESTIMATE_TAG}'[:140]
    if len(parts) == 1 and ("קוטר" in parts[0] or furniture_type in ("מראה", "מנורה / גוף תאורה", "שטיח")):
        return f'{parts[0]} ס"מ {ESTIMATE_TAG}'[:140]

    # Fallback: WxDxH or WxH compact numeric form (e.g. "120x45x75" or "1.8x0.85x0.8 מ'")
    mx = re.search(
        r"(?:^|[\s,(])(\d+(?:[.,]\d+)?)\s*[xX×*]\s*(\d+(?:[.,]\d+)?)(?:\s*[xX×*]\s*(\d+(?:[.,]\d+)?))?\s*(ס\"מ|ס''מ|סמ|מ'|מטר|מטרים|cm|m)?(?=$|[\s,.;:()\-–])",
        s,
    )
    if mx:
        unit_s = mx.group(4) or ""
        nums = [mx.group(1), mx.group(2)] + ([mx.group(3)] if mx.group(3) else [])
        cms: list[int] = []
        for n in nums:
            cm = _to_cm(n, unit_s)
            if cm is None:
                return ""
            cms.append(cm)
        joined = "×".join(str(c) for c in cms)
        return f'~{joined} ס"מ {ESTIMATE_TAG}'[:140]

    return ""


def extract_structured_specs(title: str, description: str) -> tuple[str, str]:
    """
    Deterministic zero-loss extractor for real secondhand furniture specs:
    1. Dimensions: רוחב / אורך / עומק / גובה / קוטר (and NxM fallback)
    2. Pickup logistics: קומה / מעלית / צורך בפירוק
    """
    blob = f"{title or ''} | {description or ''}"
    # Remove trailing related-ad chunks if any old scraped descriptions contain them
    for cut_marker in ("עוד מודעות מאותה קטגוריה", "דיווח על מודעה", "מכירים מישהו"):
        if cut_marker in blob:
            blob = blob.split(cut_marker, 1)[0]

    # 1. Dimensions (named Hebrew axes)
    dim_parts: list[str] = []
    seen_axes: set[str] = set()
    axis_pattern = re.compile(
        r"(רוחב|אורך|עומק|גובה|קוטר)\s*[:\-–]?\s*"
        r"(\d+(?:[.,]\d+)?(?:\s*(?:ס\"מ|ס''מ|סמ|מ'|מטר|מטרים|cm|m))?"
        r"(?:\s*(?:ו[-\s]?|עד\s*)\d+(?:[.,]\d+)?(?:\s*(?:ס\"מ|ס''מ|סמ|מ'|מטר))?)?)"
    )
    for m in axis_pattern.finditer(blob):
        axis = m.group(1)
        val = " ".join(m.group(2).strip().split())
        if axis in seen_axes or not val:
            continue
        seen_axes.add(axis)
        dim_parts.append(f"{axis} {val}")

    if not dim_parts:
        # Fallback for patterns like "140x200", "120*60*75", "1.80x0.90", or Hebrew "200 על 100" / "1.80 על 90"
        mx = re.search(
            r"(?:^|[\s,(])(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:[xX×*]|\s+על\s+)\s*(\d{1,3}(?:[.,]\d{1,2})?)(?:\s*(?:[xX×*]|\s+על\s+)\s*(\d{1,3}(?:[.,]\d{1,2})?))?(?=$|[\s,.;:()\-–\"'])",
            blob,
        )
        if mx:
            raw_vals = [mx.group(1), mx.group(2)] + ([mx.group(3)] if mx.group(3) else [])
            cm_vals: list[str] = []
            valid_mx = True
            for rv in raw_vals:
                try:
                    fv = float(rv.replace(",", "."))
                except Exception:
                    valid_mx = False
                    break
                if 0.3 <= fv <= 4.0:
                    cm_vals.append(str(int(round(fv * 100))))
                elif 15.0 <= fv <= 420.0:
                    cm_vals.append(str(int(round(fv))) if fv.is_integer() else rv.replace(",", "."))
                else:
                    valid_mx = False
                    break
            if valid_mx and len(cm_vals) >= 2:
                dim_parts.append(f'{"×".join(cm_vals)} ס"מ')

    dimensions_text = " · ".join(dim_parts)
    # Add ס"מ suffix cleanly if dimensions are bare numbers >= 15 without an explicit unit
    if dimensions_text and not any(u in dimensions_text for u in ('ס"מ', "ס''מ", "סמ", "מ'", "מטר", "cm", "m")):
        nums = [float(n.replace(",", ".")) for n in re.findall(r"\d+(?:[.,]\d+)?", dimensions_text)]
        if nums and all(n >= 15 for n in nums):
            dimensions_text = f'{dimensions_text} ס"מ'

    # 2. Pickup details (floor, elevator, disassembly)
    pickup_parts: list[str] = []
    if re.search(r"קומת\s*קרקע|קומה\s*[:\-]?\s*(?:0|קרקע)", blob):
        pickup_parts.append("קומת קרקע")
    else:
        fl = re.search(r"קומה\s*[:\-]?\s*(\d{1,2})\b", blob)
        if fl:
            pickup_parts.append(f"קומה {fl.group(1)}")

    if re.search(r"ללא\s+מעלית|בלי\s+מעלית|אין\s+מעלית|יש\s+מעלית\?\s*לא", blob):
        pickup_parts.append("ללא מעלית")
    elif re.search(r"עם\s+מעלית|יש\s+מעלית\?\s*(?:כן|מעלית|יש)|יש\s+מעלית(?!\?)", blob):
        pickup_parts.append("יש מעלית")

    if re.search(r"נדרש\s+פירוק\?\s*כן|דורש\s+פירוק|נדרש\s+פירוק(?!\?)|צריך\s+פירוק|יש\s+לפרק", blob):
        pickup_parts.append("נדרש פירוק")
    elif re.search(r"נדרש\s+פירוק\?\s*לא|ללא\s+פירוק|אין\s+צורך\s+בפירוק|לא\s+נדרש\s+פירוק", blob):
        pickup_parts.append("ללא פירוק")

    pickup_details = " · ".join(pickup_parts)
    return dimensions_text[:140], pickup_details[:140]


SOLD_OR_INACTIVE_PHRASES = (
    "הפריט נמסר",
    "נמסר בהצלחה",
    "כבר נמסר",
    "מודעה זו אינה פעילה",
    "המודעה אינה פעילה",
    "המודעה הוסרה",
    "לא רלוונטי",
    "לא אקטואלי",
)


def is_listing_sold_or_inactive(title: str, description: str) -> bool:
    """Deterministic gate catching already-given-away / closed listings still returning HTTP 200."""
    blob = f"{title} {description}"
    return any(phrase in blob for phrase in SOLD_OR_INACTIVE_PHRASES)


_TRACKING_QUERY_KEYS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "yclid",
    "ref",
    "ref_src",
    "mc_cid",
    "mc_eid",
}


def is_allowed_listing_url(url: str) -> bool:
    """Strict deterministic domain allowlist (blocks foreign sites, userinfo '@' tricks, backslashes, non-HTTP)."""
    try:
        raw = (url or "").strip()
        if not raw or "\\" in raw:
            return False
        parsed = urlparse(raw)
        if parsed.scheme not in ("http", "https"):
            return False
        if parsed.username or parsed.password:
            return False
        host = (parsed.hostname or "").lower().rstrip(".")
        return host in ALLOWED_DOMAINS
    except Exception:
        return False


def canonicalize_listing_url(url: str) -> str:
    """
    Normalizes scheme, host (stripping www. on known listing domains), case-insensitive Agora paths,
    percent-encoding consistency on Hebrew Lemesira paths, trailing slash, #fragment & tracking params
    before SHA-256 deduplication so Make (UPPERCASE Agora / raw Hebrew) and local scans NEVER duplicate.
    """
    u = (url or "").strip()
    if not u:
        return ""
    try:
        p = urlparse(u)
        if p.scheme.lower() in ("http", "https") and p.hostname:
            host = p.hostname.lower().rstrip(".")
            if host in ("www.agora.co.il", "www.lemesira.co.il", "www.lamesira.co.il"):
                host = host[4:]
            netloc = f"{host}:{p.port}" if p.port and p.port not in (80, 443) else host
            raw_path = p.path.rstrip("/") or ""
            if host == "agora.co.il":
                path = unquote(raw_path).lower()
            else:
                path = quote(unquote(raw_path), safe="/:@!$&'()*+,;=-._~")
            filtered_q = [
                (k, v)
                for k, v in parse_qsl(p.query, keep_blank_values=False)
                if k.lower() not in _TRACKING_QUERY_KEYS
            ]
            query = urlencode(sorted(filtered_q))
            return urlunparse(("https", netloc, path, "", query, ""))
    except Exception:
        pass
    if u.lower().startswith("http://"):
        u = "https://" + u[7:]
    return u.rstrip("/")


def normalize_display_listing_url(url: str) -> str:
    """Normalizes uppercase Agora /CACHE/YYYY-MM/<id>_O.ASP URLs from Make HTMLToText to clean lowercase."""
    u = (url or "").strip()
    if "agora.co.il/cache/" in u.lower():
        u = re.sub(
            r"(agora\.co\.il)/cache/(\d{4}-\d{2})/(\d+)_o\.asp",
            lambda m: f"{m.group(1).lower()}/cache/{m.group(2)}/{m.group(3)}_o.asp",
            u,
            flags=re.IGNORECASE,
        )
    return u


WANTED_OR_NON_FURNITURE_PHRASES = (
    "מחפש ",
    "מחפשת ",
    "דרוש ",
    "דרושה ",
    "זקוק ",
    "זקוקה ",
    "כיסוי ל",
    "כיסויים ל",
    "חלקי חילוף",
    "שידת החתלה",
    "משטח החתלה",
    "כיסא תינוק",
    "כסא תינוק",
    "כיסא בטיחות",
    "סלקל",
    "עגלת תינוק",
    "דלי פופקורן",
    "צירים לדלתות",
    "לא מראה כלום",
    "שלט לטלוויזיה",
    "שלט אוניברסלי",
)


def is_wanted_or_excluded_listing(title: str) -> bool:
    """Deterministic Gate 2C: blocks Wanted ads & non-furniture/baby-gear items sent by Make at 0 AI cost."""
    norm = f" {re.sub(r'[\u05be\u2013/+\-]+', ' ', (title or '').strip())} "
    return any(tok in norm for tok in WANTED_OR_NON_FURNITURE_PHRASES)


def fetch_listing_page_details(
    url: str,
    timeout: int = 6,
) -> dict[str, Any]:
    """
    Deterministic HTTP + BeautifulSoup deep scraper for individual Agora/Lamesira ad pages.
    Solves Part A Section 3.13 limitation (extracts the real product photo + full text).
    """
    try:
        resp = _pooled_get(url, headers=HTTP_HEADERS, timeout=timeout)
        if resp.status_code != 200:
            return {"ok": False, "error": f"HTTP_{resp.status_code}"}
        if not resp.encoding or resp.encoding.lower() in ("iso-8859-1", "latin-1"):
            resp.encoding = resp.apparent_encoding or "utf-8"
        soup = BeautifulSoup(resp.text, "html.parser")

        image_url = ""
        # 1. Prefer og:image meta tag
        og_img = soup.find("meta", attrs={"property": "og:image"})
        if og_img and og_img.get("content"):
            candidate = og_img["content"].strip()
            if not any(bad in candidate.lower() for bad in ("logo", "icon", "placeholder", "banner", "agora200", "default")):
                image_url = urljoin(url, candidate)

        # 2. Fallback: find largest content <img> likely belonging to the item
        if not image_url:
            for img in soup.find_all("img"):
                src = (img.get("src") or img.get("data-src") or "").strip()
                if not src:
                    continue
                low = src.lower()
                if any(bad in low for bad in ("logo", "icon", "sprite", "pixel", "avatar", "flag", "banner", ".svg")):
                    continue
                if any(good in low for good in ("upload", "item", "object", "image", "photo", "pic", ".jpg", ".jpeg", ".png", ".webp")):
                    image_url = urljoin(url, src)
                    break

        # 2B. Collect up to 3 extra gallery photos belonging strictly to THIS listing
        # (enables Gemini Vision OCR on seller text slides, IKEA dimension screenshots, labels & defects)
        extra_image_urls: list[str] = []
        primary_base = image_url.split("?", 1)[0] if image_url else ""
        seen_img_bases = {primary_base} if primary_base else set()
        is_lemesira = "lemesira.co.il" in url.lower() or "lamesira.co.il" in url.lower()
        agora_deal_match = re.search(r"/(\d+)_o\.asp|dealId=(\d+)", url, flags=re.IGNORECASE)
        agora_deal_id = (agora_deal_match.group(1) or agora_deal_match.group(2)) if agora_deal_match else ""
        gallery_scope = soup.select_one("main") or soup
        for img in gallery_scope.find_all("img"):
            if img.find_parent("a") is not None and is_lemesira:
                continue  # Skip related-listings cards wrapped in <a>
            src = (img.get("src") or img.get("data-src") or "").strip()
            if not src:
                continue
            full_src = urljoin(url, src)
            low = full_src.lower()
            img_host = (urlparse(full_src).hostname or "").lower()
            if not any(img_host == d or img_host.endswith("." + d) for d in ("lemesira.co.il", "lamesira.co.il", "agora.co.il")):
                continue  # Strict host allowlist prevents foreign/tracking pixels
            if is_lemesira:
                if "/listing-images/" not in low:
                    continue
                full_src = full_src.split("?", 1)[0]  # Full-res without ?variant=card for crisp OCR
            else:
                if "deals_images" not in low or any(b in low for b in ("agora200", "logo", "icon", "placeholder")):
                    continue
                # Prevent pulling sidebar related-deal thumbnails on Agora: MUST match current deal ID!
                if agora_deal_id and agora_deal_id not in low:
                    continue
            base_src = full_src.split("?", 1)[0]
            if base_src in seen_img_bases:
                continue
            seen_img_bases.add(base_src)
            extra_image_urls.append(full_src)
            if len(extra_image_urls) >= 3:
                break

        # 3. Extract full listing description without pulling related-ads cards at bottom of page
        og_desc = soup.find("meta", attrs={"property": "og:description"}) or soup.find(
            "meta", attrs={"name": "description"}
        )
        og_text = og_desc["content"].strip() if (og_desc and og_desc.get("content")) else ""
        # Extract authoritative listing city from og:description (e.g. "למסירה בחינם בגן יבנה · ...")
        page_city = ""
        city_head = og_text.split("·", 1)[0].split(":", 1)[0] if og_text else ""
        if city_head:
            page_city = normalize_city(city_head) or ""

        desc_parts = []
        if og_text:
            desc_parts.append(og_text)

        if is_lemesira:
            main_el = soup.select_one("main")
            if main_el:
                main_txt = " ".join(main_el.get_text(" ", strip=True).split())
                for stop_tok in ("פורסם על ידי", "דיווח על מודעה", "מכירים מישהו", "עוד מודעות מאותה קטגוריה"):
                    if stop_tok in main_txt:
                        main_txt = main_txt.split(stop_tok, 1)[0].strip()
                if not page_city:
                    page_city = normalize_city(main_txt[:140]) or ""
                if len(main_txt) > 20:
                    desc_parts.append(main_txt[:900])
        else:
            for selector in (".description", ".objectDescription", ".item-description", "main"):
                el = soup.select_one(selector)
                if el:
                    txt = " ".join(el.get_text(" ", strip=True).split())
                    if len(txt) > 20:
                        desc_parts.append(txt[:800])
                        break

        full_desc = " | ".join(dict.fromkeys([d for d in desc_parts if d]))[:1200]
        return {
            "ok": True,
            "image_url": image_url,
            "extra_image_urls": extra_image_urls,
            "description": full_desc,
            "page_city": page_city,
        }
    except Exception as exc:
        return {"ok": False, "error": f"FETCH_ERROR: {exc}"}


def _is_internal_host(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if not h or h in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or h.endswith((".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(h)
        return bool(
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        return False


def verify_image_url_reachable(
    image_url: str,
    timeout: int = 8,
    cache_key: str = "",
    upload_to_cloud: bool = True,
) -> tuple[bool, str, str]:
    """
    Deterministic post-scrape image gate:
    Verifies HTTP 200 + real decodable image bytes, and caches remote images locally under
    /media/uploads/prod_<hash>.jpg to avoid browser hotlink/CORP blocks (e.g., lemesira.co.il)
    and speed up Process 3 room staging.
    Returns (ok, reason, resolved_display_url).
    """
    if not image_url:
        return False, "MISSING_IMAGE_URL", ""
    if any(bad in image_url.lower() for bad in ("agora200", "placeholder", "no-image", "default-logo")):
        return False, "PLACEHOLDER_OR_LOGO_IMAGE", ""
    if image_url.startswith("/media/") or image_url.startswith("/static/"):
        return True, "LOCAL_MEDIA", image_url
    try:
        from io import BytesIO
        from PIL import Image
        from app.config import UPLOADS_DIR

        parsed_img = urlparse(image_url.strip())
        if parsed_img.scheme not in ("http", "https") or not parsed_img.hostname or parsed_img.username or parsed_img.password or "\\" in image_url:
            return False, "INVALID_IMAGE_URL_SCHEME", ""
        img_host = parsed_img.hostname.lower()
        if _is_internal_host(img_host):
            return False, "INTERNAL_IMAGE_HOST_BLOCKED", ""

        resp = _pooled_get(image_url, headers=HTTP_HEADERS, timeout=timeout, allow_redirects=True)
        final_url = getattr(resp, "url", "") or image_url
        if final_url:
            fp = urlparse(final_url)
            if _is_internal_host(fp.hostname or ""):
                return False, "INTERNAL_REDIRECT_BLOCKED", ""
        if resp.status_code != 200:
            # Cloud geo-block fallback: verified Agora CDN deal photos still render in Israeli browsers
            if "cdn.agora.co.il/deals_images/" in image_url.lower() and resp.status_code in (403, 429, 503):
                return True, "AGORA_CDN_PASSTHROUGH", image_url
            return False, f"IMAGE_HTTP_{resp.status_code}", ""
        ctype = (resp.headers.get("Content-Type") or "").lower()
        # Critical Agora CDN guard: missing deal photos return HTTP 200 with a 30KB text/html error page!
        if any(bad_ct in ctype for bad_ct in ("text/html", "application/json", "text/plain", "image/svg", "application/xml")):
            return False, "IMAGE_NOT_IMAGE_HTML", ""
        raw = resp.content
        if not raw or len(raw) < 2_000:
            return False, f"IMAGE_TOO_SMALL:{len(raw)}B", ""
        if len(raw) > 12 * 1024 * 1024:
            return False, f"IMAGE_TOO_LARGE:{len(raw)}B", ""
        # Double-check magic bytes against HTML documents masquerading with empty Content-Type
        head_sniff = raw[:64].lstrip().lower()
        if head_sniff.startswith((b"<!doctype", b"<html", b"<head", b"<body", b"<?xml", b"{")):
            return False, "IMAGE_NOT_IMAGE_HTML", ""
        with Image.open(BytesIO(raw)) as img:
            rgb = ImageOps.exif_transpose(img).convert("RGB")
            try:
                rgb.thumbnail((1024, 1024))
                fname = f"prod_{(cache_key or sha256_text(image_url))[:16]}.jpg"
                dest = UPLOADS_DIR / fname
                rgb.save(dest, format="JPEG", quality=88)
            finally:
                rgb.close()
        if upload_to_cloud:
            public_img_url = persist_media_file(dest, "uploads", "image/jpeg")
        else:
            public_img_url = f"/media/uploads/{fname}"
        return True, "OK", public_img_url
    except requests.RequestException as exc:
        if "cdn.agora.co.il/deals_images/" in image_url.lower():
            return True, "AGORA_CDN_PASSTHROUGH", image_url
        return False, f"IMAGE_FETCH_ERROR:{exc}", ""
    except Exception as exc:
        # NEVER passthrough Pillow decode errors on HTTP 200 responses (prevents broken HTML/corrupt images!)
        return False, f"IMAGE_DECODE_ERROR:{exc}", ""


def _deterministic_heuristic_extract(title: str, description: str, furniture_type: str) -> dict[str, Any]:
    """Deterministic fallback attribute extractor if Gemini API key is not configured."""
    blob = f"{title} {description} {furniture_type}"

    if any(k in blob for k in ("כמו חדש", "חדשה", "חדש באריזה", "מעולה", "שמור מאוד", "שמורה מאוד")):
        cond = "כמו חדש"
    elif any(k in blob for k in ("תיקון", "שבור", "קרוע", "שרוט", "חלק חסר")):
        cond = "דורש תיקון"
    elif any(k in blob for k in ("תקין", "תקינה", "טוב", "טובה", "שמור", "שמורה")):
        cond = "טוב"
    else:
        cond = "לא צוין"

    if any(k in blob for k in ("ספה", "ארון", "מיטה", "מזנון", "שולחן אוכל", "תלת מושבית", "דו מושבית")):
        size = "גדול"
    elif any(k in blob for k in ("כיסא", "שרפרף", "מדף", "מנורה", "שידת לילה")):
        size = "קטן"
    else:
        size = "בינוני"

    no_elev = bool(re.search(r"ללא מעלית|בלי מעלית|אין מעלית|יש מעלית\?\s*לא", blob))
    det_dims, det_pickup = extract_structured_specs(title, description)
    clean_desc = re.sub(r"•\s*(?:רוחב|גובה|עומק|קומה)\s*:\s*(?=,|•|$)", "", description or "")
    clean_desc = re.sub(r"•\s*(?:יש מעלית\?|נדרש פירוק\?)\s*(?=•|$)", "", clean_desc)
    clean_desc = re.sub(r"[,\s•]+", " ", clean_desc).strip()
    summary = (clean_desc or title).strip()[:220]
    return {
        "item_condition": cond,
        "size_class": size,
        "floor_no_elevator": no_elev,
        "neighborhood": "",
        "dimensions_text": det_dims,
        "pickup_details": det_pickup,
        "short_summary_he": summary,
    }


def _load_small_jpeg_b64(
    image_ref: str,
    max_dim: int = 512,
    timeout: int = 8,
    session: Optional[requests.Session] = None,
) -> Optional[str]:
    """Safely loads a local (/media/uploads/...) or remote image as compact base64 JPEG for Gemini Vision."""
    if not image_ref:
        return None
    try:
        from app.config import UPLOADS_DIR

        if image_ref.startswith("/media/uploads/"):
            rel_name = image_ref.split("/media/uploads/", 1)[1]
            root = UPLOADS_DIR.resolve()
            candidate = (root / rel_name).resolve()
            if not candidate.is_relative_to(root) or not candidate.is_file():
                return None
            raw = candidate.read_bytes()
        elif image_ref.startswith(("http://", "https://")):
            # Fast local-disk short-circuit for our own Supabase Storage URLs (avoids ~1s HTTP round-trip!)
            if "/uploads/" in image_ref:
                cand_name = image_ref.split("/uploads/", 1)[1].split("?", 1)[0]
                if cand_name and "/" not in cand_name and "\\" not in cand_name:
                    root = UPLOADS_DIR.resolve()
                    local_hit = (root / cand_name).resolve()
                    if local_hit.is_relative_to(root) and local_hit.is_file():
                        raw = local_hit.read_bytes()
                    else:
                        raw = b""
                else:
                    raw = b""
            else:
                raw = b""
            if not raw:
                parsed_ref = urlparse(image_ref)
                if _is_internal_host(parsed_ref.hostname or ""):
                    return None
                getter = session.get if session is not None else _pooled_get
                r = getter(image_ref, headers=HTTP_HEADERS, timeout=timeout)
                if r.status_code != 200 or not r.content or len(r.content) > 10 * 1024 * 1024:
                    return None
                raw = r.content
        else:
            return None
        with Image.open(io.BytesIO(raw)) as img:
            rgb = ImageOps.exif_transpose(img).convert("RGB")
            try:
                rgb.thumbnail((max_dim, max_dim))
                out = io.BytesIO()
                rgb.save(out, format="JPEG", quality=80)
                return base64.b64encode(out.getvalue()).decode("ascii")
            finally:
                rgb.close()
    except Exception:
        return None


def extract_attributes_with_gemini(
    *,
    title: str,
    description: str,
    furniture_type: str,
    inspiration_image_ref: str = "",
    item_image_ref: str = "",
    extra_image_refs: Optional[list[str]] = None,
    preloaded_insp_b64: Optional[str] = None,
) -> tuple[dict[str, Any], str]:
    """
    AI step in Process 2: extracts structured JSON fields from unstructured Hebrew listing text
    AND inspects ALL listing photos (main + up to 3 extra gallery photos for OCR of dimensions,
    brands, accessories, defects or text cards) + visual style comparison against inspiration photo
    using free Gemini 3.1 Flash-Lite multimodal API.
    Returns (raw_dict, provider_label). Output MUST pass ExtractedAttributesGate!
    """
    settings = get_settings()
    api_key = settings["GEMINI_API_KEY"]
    if not api_key:
        return _deterministic_heuristic_extract(title, description, furniture_type), "deterministic_fallback_no_key"

    model = settings["GEMINI_TEXT_MODEL"]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"

    insp_b64 = (
        preloaded_insp_b64
        if preloaded_insp_b64 is not None
        else _load_small_jpeg_b64(inspiration_image_ref, max_dim=512, timeout=6)
    )
    item_b64 = _load_small_jpeg_b64(item_image_ref, max_dim=512, timeout=6)
    loaded_extras: list[tuple[str, str]] = []
    if extra_image_refs:
        refs = [r for r in extra_image_refs[:3] if r]
        needs_fine_ocr = any(tok in (description or "") for tok in ("בתמונ", "תמונה", "תמונות", "מידות"))
        extra_dim = 512 if needs_fine_ocr else 384

        def _fetch_extra_ref(orig_ref: str) -> Optional[str]:
            fetch_url = orig_ref
            # On Lemesira, ?variant=card (~20KB, ~640px) is 3.6x smaller and 6x fewer pixels to decode on 0.1 vCPU
            # while keeping full-res whenever seller notes details/dimensions are inside the photos!
            if (
                not needs_fine_ocr
                and "lemesira.co.il/listing-images/" in orig_ref.lower()
                and "?" not in orig_ref
            ):
                fetch_url = f"{orig_ref}?variant=card"
            b64 = _load_small_jpeg_b64(fetch_url, max_dim=extra_dim, timeout=4)
            if not b64 and fetch_url != orig_ref:
                b64 = _load_small_jpeg_b64(orig_ref, max_dim=extra_dim, timeout=4)
            return b64

        if len(refs) == 1:
            b64 = _fetch_extra_ref(refs[0])
            if b64:
                loaded_extras.append((refs[0], b64))
        elif len(refs) > 1:
            # Fetch up to 3 gallery photos in parallel (3x faster than sequential) with 4.5s hard cap
            results_by_idx: dict[int, tuple[str, str]] = {}
            with ThreadPoolExecutor(max_workers=min(3, len(refs))) as epool:
                futs = {epool.submit(_fetch_extra_ref, ref): (i, ref) for i, ref in enumerate(refs)}
                try:
                    for fut in as_completed(futs, timeout=4.5):
                        i, ref = futs[fut]
                        try:
                            b64 = fut.result(timeout=0.5)
                            if b64:
                                results_by_idx[i] = (ref, b64)
                        except Exception:
                            pass
                except Exception:
                    pass
            loaded_extras = [results_by_idx[i] for i in sorted(results_by_idx.keys())]
    extra_b64s = [b64 for _, b64 in loaded_extras]

    has_both_vision = bool(insp_b64 and item_b64)
    has_item_only_vision = bool(item_b64 and not insp_b64)
    extra_note = (
        f"מצורפות בסך הכול {1 + len(extra_b64s)} תמונות של המודעה (אינדקס 0 = תמונת המודעה הראשית, ואינדקסים 1..{len(extra_b64s)} = תמונות ההמשך לפי הסדר). "
        "סרוק בעיון את כל תמונות ההמשך וקרא מהן כל טקסט, מידה, מותג, דגם, מדבקה, צילום מסך של מידות, אביזרים או הערות של המוכר (במיוחד אם בטקסט כתוב 'פרטים בתמונות' / 'הפירוט בתמונות'). "
        f'- "best_photo_index": בחר מספר שלם בין 0 ל-{len(extra_b64s)} המציין איזו מתמונות המודעה מציגה את המוצר בצורה המחמיאה, השלמה והברורה ביותר מבחוץ (זווית חזיתית או 3/4, רואים את כל הפריט שלם, דלתות/מגירות סגורות – לעולם אל תבחר שקופית טקסט, לא תמונת גב/צד צר, לא פנים-ארון פתוח ולא תקריב של פגם/מדבקה!). אם אינדקס 0 כבר הכי מחמיא – החזר 0.\n'
        "שים לב: את צבע/צורה/סגנון/קטגוריית המוצר שפוט לפי התמונה הכי טובה של המוצר – שקופית טקסט או רקע של חדר בתמונות ההמשך אינם פוסלים את המוצר ואינם מורידים ציון צבע!\n"
        if extra_b64s
        else '- "best_photo_index": 0\nאם מופיע טקסט, מידה, מדבקה או מותג בתוך תמונת המודעה – קרא אותו ושלב אותו בנתונים.\n'
    )

    if has_both_vision:
        vision_instructions = (
            f'חשוב מאוד: בתמונה 1 (תמונת ההשראה) עשויים להופיע כמה רהיטים בחדר. התמקד אך ורק ברהיט מסוג "{furniture_type}" בתוך תמונה 1 והתעלם מיתר הרהיטים בחדר ההשראה!\n'
            f"{extra_note}"
            '- "category_match": true רק אם הפריט שבתמונות המודעה (תמונה 2 ואילך) ובתיאור הוא אכן פריט שלם מהסוג המבוקש '
            f'("{furniture_type}") ולא פריט מקטגוריה אחרת (למשל שולחן כתיבה/ספרייה/שולחן אוכל אינם "שולחן סלון") ולא כיסוי/כרית/חלק שבור; אחרת false.\n'
            '- "color_match": השווה את הצבע והגוון של הפריט במודעה (תמונה 2) מול הפריט המבוקש בתמונה 1. אחד בלבד: "גבוהה", "בינונית", "נמוכה".\n'
            '- "shape_match": השווה את הצורה, המבנה והפרופורציות (עגול/מלבני/נמוך/גבוה) של הפריט בתמונה 2 מול הפריט המבוקש בתמונה 1. אחד בלבד: "גבוהה", "בינונית", "נמוכה".\n'
            '- "material_style_match": השווה את החומר והסגנון העיצובי (עץ/שיש/בד/מודרני/מינימליסטי/כפרי) בין תמונה 2 לתמונה 1. אחד בלבד: "גבוהה", "בינונית", "נמוכה".\n'
            '- "visual_style_match": סיכום ההתאמה החזותית הכוללת ("גבוהה", "בינונית", "נמוכה").\n'
        )
    elif has_item_only_vision:
        vision_instructions = (
            f"{extra_note}"
            '- "category_match": true רק אם הפריט המצולם בתמונות המודעה ובתיאור הוא אכן פריט שלם מהסוג המבוקש '
            f'("{furniture_type}") ולא פריט מקטגוריה אחרת ולא כיסוי/אביזר/חלק שבור; אחרת false.\n'
            '- "color_match": "לא צוין"\n'
            '- "shape_match": "לא צוין"\n'
            '- "material_style_match": "לא צוין"\n'
            '- "visual_style_match": "לא צוין"\n'
        )
    else:
        vision_instructions = (
            '- "category_match": true רק אם כותרת ותיאור המודעה מתאימים באמת לסוג המבוקש '
            f'("{furniture_type}") ולא לקטגוריה אחרת או למודעת "מחפש/דרוש"; אחרת false.\n'
            '- "color_match": "לא צוין"\n'
            '- "shape_match": "לא צוין"\n'
            '- "material_style_match": "לא צוין"\n'
            '- "visual_style_match": "לא צוין"\n'
        )

    prompt = (
        "חלץ ממודעת רהיט יד שנייה את השדות הבאים כ-JSON תקני בלבד:\n"
        '- "item_condition": אחד מהערכים המדויקים בלבד: "כמו חדש", "טוב", "דורש תיקון", "לא צוין" (אם אין תיאור טקסטואלי, הערך את המצב החזותי הסביר מהתמונה אם הוא נראה ברור – שלם ונקי = "טוב" או "כמו חדש", שבור/קרוע = "דורש תיקון")\n'
        '- "size_class": אחד מהערכים המדויקים בלבד: "קטן", "בינוני", "גדול"\n'
        '- "floor_no_elevator": true או false\n'
        '- "neighborhood": שם השכונה אם מוזכר, אחרת מחרוזת ריקה\n'
        '- "dimensions_text": כל המידות שמופיעות במפורש בטקסט או בתמונות המודעה, מסודרות בצורה נקייה ואחידה (למשל "רוחב 143 · עומק 41 · גובה 64 ס\\"מ" או "רוחב 103 · גובה 69 ס\\"מ"). אם המידות כתובות בצורה מבולגנת כמו 69*103 סדר אותן נקי; אל תשמיט אף מידה! אם אין מידות מוצהרות במודעה החזר מחרוזת ריקה (אל תמציא כאן הערכה!)\n'
        '- "estimated_dimensions_cm": רק אם "dimensions_text" ריק וראית בבירור את הפריט בתמונת המודעה – שער את המידות החיצוניות הסבירות שלו בס"מ לפי עוגנים חזותיים בצילום (מרצפות 30–60 ס"מ, משקוף דלת ~200x80 ס"מ, שקע קיר, רהיטים סמוכים או מספר מושבים/דלתות/מגירות), בפורמט מדויק "רוחב X · עומק Y · גובה Z ס\\"מ" (או "רוחב X · גובה Y ס\\"מ" לתמונה/מראה/טלוויזיה). אם כבר יש מידות ב-"dimensions_text" או שלא ניתן להעריך מהתמונה – החזר מחרוזת ריקה\n'
        '- "pickup_details": פרטי איסוף חשובים אם מופיעים בטקסט או בתמונות (קומה, יש/ללא מעלית, נדרש/ללא פירוק) בפורמט קצר למשל "קומה 3 · יש מעלית · ללא פירוק"; אחרת מחרוזת ריקה\n'
        '- "short_summary_he": תיאור נקי, מסודר ומועיל בעברית תקנית בלבד (אותיות א-ת בלבד, לעולם אל תערבב אותיות בערבית או שגיאות כתיב!) עד 200 תווים שמרכז את כל המידע החשוב מהטקסט ומהתמונות: מותג/דגם, מידות מסודרות, תכונות מיוחדות (לא חכמה / נפתחת למיטה / ארגז מצעים / מדפים), אביזרים נלווים (שלט, מתקן תלייה, מזרן) ופגמים אם יש. אל תכתוב משפטים ריקים כמו "למסירה בחינם בעיר X" או "פרטים נוספים בתמונות" – שלוף וכתוב את הפרטים עצמם!\n'
        '- "visual_spec_en": concise 1-sentence ENGLISH structural description (max 210 chars, complete sentence!) of the exact physical geometry seen in the listing photo going STRICTLY LEFT-TO-RIGHT: exact count and left-to-right order of columns/drawers/doors/open shelves/slats/seats, single/twin vs double/king bed size, exact headboard/rail height (low vs tall), hardware/handles, base/legs style, proportions (narrow/wide/low/tall), material, and colors (e.g. "wide white TV console with 2 stacked black drawers on left, center open shelf above black drawer, and 2 stacked black drawers on right, flush floor base"). Empty string if no photo.\n'
        f"{vision_instructions}\n"
        f"סוג מבוקש: {furniture_type}\n"
        f"כותרת: {title}\n"
        f"תיאור: {description}\n"
    )
    base_parts: list[dict[str, Any]] = [{"text": prompt}]
    if has_both_vision:
        base_parts.append({"inline_data": {"mime_type": "image/jpeg", "data": insp_b64}})
        base_parts.append({"inline_data": {"mime_type": "image/jpeg", "data": item_b64}})
    elif has_item_only_vision:
        base_parts.append({"inline_data": {"mime_type": "image/jpeg", "data": item_b64}})

    full_parts = list(base_parts)
    if has_both_vision or has_item_only_vision:
        for eb64 in extra_b64s:
            full_parts.append({"inline_data": {"mime_type": "image/jpeg", "data": eb64}})

    def _invoke_gemini(req_parts: list[dict[str, Any]], req_timeout: int) -> tuple[Optional[dict[str, Any]], str]:
        payload = {
            "contents": [{"parts": req_parts}],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
            },
        }
        models_to_try = get_ordered_gemini_models(model)[:3]
        last_err = "fallback_parse_error"
        for idx, cand_model in enumerate(models_to_try):
            cand_url = f"https://generativelanguage.googleapis.com/v1beta/models/{cand_model}:generateContent?key={api_key}"
            is_last = idx == len(models_to_try) - 1
            step_timeout = min(req_timeout, 12) if is_last else min(req_timeout, 8)
            try:
                resp = _pooled_post(cand_url, json=payload, timeout=step_timeout)
                if resp.status_code in (404, 408, 429, 500, 502, 503, 504):
                    last_err = f"fallback_http_{resp.status_code}"
                    mark_gemini_model_unhealthy(cand_model, cooldown_s=300.0 if resp.status_code == 404 else 180.0)
                    continue
                if resp.status_code != 200:
                    return None, f"fallback_http_{resp.status_code}"
                data = resp.json()
                parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                text = next((str(p["text"]).strip() for p in parts if isinstance(p, dict) and p.get("text")), "")
                if not text:
                    last_err = "fallback_empty_text"
                    continue
                if text.startswith("```"):
                    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
                if not text.startswith(("{", "[")) and "{" in text and "}" in text:
                    text = text[text.find("{") : text.rfind("}") + 1]
                parsed = json.loads(text)
                if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                    parsed = parsed[0]
                if not isinstance(parsed, dict):
                    last_err = "fallback_non_dict"
                    continue
                return parsed, "ok"
            except requests.Timeout:
                last_err = "fallback_timeout"
                mark_gemini_model_unhealthy(cand_model, cooldown_s=180.0)
                continue
            except Exception:
                last_err = "fallback_parse_error"
                continue
        return None, last_err

    parsed, err_code = _invoke_gemini(full_parts, 14 if extra_b64s else 12)
    # Graceful degradation: if multi-image payload failed (non-429), retry cleanly with primary image(s) only!
    if parsed is None and extra_b64s and err_code != "fallback_http_429":
        parsed, err_code = _invoke_gemini(base_parts, 12)

    if parsed is None:
        return _deterministic_heuristic_extract(title, description, furniture_type), err_code
    try:
        best_idx = int(parsed.get("best_photo_index") or 0)
    except Exception:
        best_idx = 0
    if 1 <= best_idx <= len(loaded_extras):
        parsed["_best_photo_url"] = loaded_extras[best_idx - 1][0]
    provider_tag = "gemini_vision" if (has_both_vision or has_item_only_vision) else "gemini_text"
    return parsed, provider_tag


_INFLIGHT_ENRICH_LOCK = threading.Lock()
_INFLIGHT_ENRICH_KEYS: set[tuple[int, str]] = set()


def run_process2_enrich(
    payload: RawMatchesWebhookPayload,
    *,
    db_path: Path | None = None,
    skip_network_fetch: bool = False,
    max_items: int = 50,
    time_budget_s: float = 70.0,
    progress_cb: Optional[Callable[[int, int, int], None]] = None,
) -> dict[str, Any]:
    """
    Executes Process 2 end-to-end:
    1. Loads search request
    2. Saves raw matches
    3. Runs Domain Gate -> Page Scrape -> Gemini AI Extract -> Pydantic Post-Model Gate -> Dedup Gate
    4. Runs Pure Deterministic Core (Haversine distance, Delivery cost, Weighted Fit Score)
    5. Writes Catalog_Items, Quarantine, Audit Log, and sends email on daily scheduled new matches
    """
    t0 = time.perf_counter()
    run_id = f"P2-{uuid.uuid4().hex[:8]}"

    with get_conn(db_path) as conn:
        req = conn.execute(
            "SELECT * FROM search_requests WHERE id = ?",
            (payload.search_id,),
        ).fetchone()
        if not req:
            raise ValueError(f"Search request {payload.search_id} not found")
        search_row = dict(req)

    user_city = search_row["city"]
    furniture_type = search_row["furniture_type"]

    approved_items: list[dict[str, Any]] = []
    quarantined_count = 0
    providers_seen: set[str] = set()
    budget_stopped = False
    state_lock = threading.Lock()
    processed_count = 0

    batch_matches = payload.matches[: max(1, int(max_items))]
    total_batch = len(batch_matches)
    if progress_cb:
        progress_cb(0, total_batch, 0)

    # Preload the user's inspiration photo ONCE per batch instead of downloading it N times
    insp_ref = "" if skip_network_fetch else (search_row.get("inspiration_image_path") or "").strip()
    preloaded_insp_b64 = _load_small_jpeg_b64(insp_ref, max_dim=512, timeout=6) if insp_ref else ""

    # Phase A (fast deterministic sequential pass): save raw_matches, run Gate 1 (Domain) & Gate 2 (Dedup)
    pending_work: list[tuple[int, RawMatchInput, str]] = []
    seen_hashes_in_batch: set[str] = set()

    for idx, m in enumerate(batch_matches):
        url_hash = sha256_text(canonicalize_listing_url(m.listing_url))

        with get_conn(db_path) as conn:
            conn.execute(
                """
                INSERT INTO raw_matches (
                    search_id, source_site, title, raw_city, style_match_level,
                    listing_url, url_hash, trigger_source, received_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.search_id,
                    m.source_site,
                    m.title,
                    m.raw_city,
                    m.style_match_level,
                    m.listing_url,
                    url_hash,
                    payload.trigger_source,
                    utc_now_iso(),
                ),
            )

        # GATE 1: Deterministic Domain Check (Agora / Lamesira only)
        if not is_allowed_listing_url(m.listing_url):
            add_quarantine(
                search_id=payload.search_id,
                process_name="Process2_Enricher",
                source_site=m.source_site,
                listing_url=m.listing_url,
                title=m.title,
                rejection_reason="FOREIGN_OR_INVALID_DOMAIN",
                raw_payload=m.model_dump(),
                db_path=db_path,
            )
            quarantined_count += 1
            processed_count += 1
            continue

        # GATE 2: Deterministic Deduplication Check (SHA-256 against DB & within current batch)
        if url_hash in seen_hashes_in_batch:
            dup = True
        else:
            with get_conn(db_path) as conn:
                dup = bool(
                    conn.execute(
                        "SELECT id FROM catalog_items WHERE search_id = ? AND url_hash = ?",
                        (payload.search_id, url_hash),
                    ).fetchone()
                )
        if dup:
            add_quarantine(
                search_id=payload.search_id,
                process_name="Process2_Enricher",
                source_site=m.source_site,
                listing_url=m.listing_url,
                title=m.title,
                rejection_reason="DUPLICATE_LISTING_SHA256",
                raw_payload=m.model_dump(),
                db_path=db_path,
            )
            quarantined_count += 1
            processed_count += 1
            continue

        seen_hashes_in_batch.add(url_hash)
        pending_work.append((idx, m, url_hash))

    if progress_cb and processed_count > 0:
        progress_cb(processed_count, total_batch, 0)

    def _enrich_single_candidate(work_pos: int, m: RawMatchInput, url_hash: str) -> None:
        nonlocal quarantined_count, processed_count, budget_stopped

        # Wall-clock guard per batch
        if work_pos > 0 and (time.perf_counter() - t0) > time_budget_s:
            with state_lock:
                budget_stopped = True
            return

        # Gentle pacing on very large batches (after first 15 burst items) to stay under Gemini RPM
        if not skip_network_fetch and work_pos >= 15:
            time.sleep(1.0)

        inflight_key = (payload.search_id, url_hash)
        acquired_inflight = False
        try:
            image_url = (m.image_url or "").strip()
            description = (m.description or "").strip()
            extra_image_urls: list[str] = []
            page_city = ""
            if not skip_network_fetch:
                page_info = fetch_listing_page_details(m.listing_url)
                if page_info.get("ok"):
                    image_url = image_url or page_info.get("image_url", "")
                    if len(page_info.get("description", "")) > len(description):
                        description = page_info["description"]
                    extra_image_urls = page_info.get("extra_image_urls", [])
                    page_city = page_info.get("page_city", "")

            # Deterministic Agora CDN image derivation:
            # When Make sends an Agora /CACHE/YYYY-MM/<id>_O.ASP listing without image_url and Render's US IP
            # gets HTTP 403 from www.agora.co.il, derive the exact deterministic CDN photo URL directly!
            if not image_url and "agora.co.il" in m.listing_url.lower():
                agora_m = re.search(
                    r"agora\.co\.il/cache/(\d{4}-\d{2})/(\d+)_o\.asp",
                    m.listing_url,
                    flags=re.IGNORECASE,
                )
                if agora_m:
                    image_url = f"https://cdn.agora.co.il/deals_images/{agora_m.group(1)}/{agora_m.group(2)}.jpg"

            # GATE 2B: Deterministic Sold / Already Given Away Listing Gate
            if is_listing_sold_or_inactive(m.title, description):
                add_quarantine(
                    search_id=payload.search_id,
                    process_name="Process2_Enricher",
                    source_site=m.source_site,
                    listing_url=m.listing_url,
                    title=m.title,
                    rejection_reason="LISTING_ALREADY_GIVEN_AWAY",
                    raw_payload=m.model_dump(),
                    db_path=db_path,
                )
                with state_lock:
                    quarantined_count += 1
                return

            # GATE 2C: Deterministic Wanted-Ad / Baby-Gear Exclusion Gate (blocks Make false positives at 0 AI cost)
            if is_wanted_or_excluded_listing(m.title):
                add_quarantine(
                    search_id=payload.search_id,
                    process_name="Process2_Enricher",
                    source_site=m.source_site,
                    listing_url=m.listing_url,
                    title=m.title,
                    rejection_reason="EXCLUDED_KEYWORD_OR_WANTED_AD",
                    raw_payload=m.model_dump(),
                    db_path=db_path,
                )
                with state_lock:
                    quarantined_count += 1
                return

            # Dual-source concurrent guard: if Local & Make both enrich the exact same listing at the same second,
            # skip redundant Gemini Vision call cleanly instead of double-burning API quota!
            if db_path is None:
                with _INFLIGHT_ENRICH_LOCK:
                    if inflight_key in _INFLIGHT_ENRICH_KEYS:
                        return
                    _INFLIGHT_ENRICH_KEYS.add(inflight_key)
                    acquired_inflight = True

            # GATE 3: Image URL Reachability & Local Disk Cache Gate (defer cloud upload until approved!)
            if skip_network_fetch:
                img_ok = bool(image_url)
                img_reason = "OK" if img_ok else "MISSING_IMAGE_URL"
                resolved_img_url = image_url
            else:
                img_ok, img_reason, resolved_img_url = verify_image_url_reachable(
                    image_url,
                    cache_key=url_hash,
                    upload_to_cloud=False,
                )
                if img_ok:
                    image_url = resolved_img_url

            if not img_ok:
                add_quarantine(
                    search_id=payload.search_id,
                    process_name="Process2_Enricher",
                    source_site=m.source_site,
                    listing_url=m.listing_url,
                    title=m.title,
                    rejection_reason=f"INVALID_IMAGE:{img_reason}",
                    raw_payload={**m.model_dump(), "image_url": image_url},
                    db_path=db_path,
                )
                with state_lock:
                    quarantined_count += 1
                return

            # GATE 4: City Normalization Gate (authoritative page city beats listing-grid guess!)
            norm_city = normalize_city(page_city) or normalize_city(m.raw_city) or normalize_city(description)
            if not norm_city:
                add_quarantine(
                    search_id=payload.search_id,
                    process_name="Process2_Enricher",
                    source_site=m.source_site,
                    listing_url=m.listing_url,
                    title=m.title,
                    rejection_reason=f"UNRECOGNIZED_CITY:{m.raw_city}",
                    raw_payload=m.model_dump(),
                    db_path=db_path,
                )
                with state_lock:
                    quarantined_count += 1
                return

            # AI STEP: Extract unstructured attributes + OCR extra gallery photos + visual category/style check
            ai_kwargs: dict[str, Any] = {
                "title": m.title,
                "description": description,
                "furniture_type": furniture_type,
                "inspiration_image_ref": insp_ref,
                "item_image_ref": "" if skip_network_fetch else image_url,
                "extra_image_refs": [] if skip_network_fetch else extra_image_urls,
            }
            if preloaded_insp_b64:
                ai_kwargs["preloaded_insp_b64"] = preloaded_insp_b64
            raw_attrs, provider_label = extract_attributes_with_gemini(**ai_kwargs)
            with state_lock:
                providers_seen.add(provider_label)

            # GATE 5: Strict Pydantic Post-Model Validation Gate
            try:
                validated_attrs = ExtractedAttributesGate.model_validate(raw_attrs)
            except ValidationError as exc:
                add_quarantine(
                    search_id=payload.search_id,
                    process_name="Process2_Enricher",
                    source_site=m.source_site,
                    listing_url=m.listing_url,
                    title=m.title,
                    rejection_reason=f"POST_MODEL_SCHEMA_FAIL:{exc.errors()[0]['msg']}",
                    raw_payload=raw_attrs,
                    db_path=db_path,
                )
                with state_lock:
                    quarantined_count += 1
                return

            # GATE 5B: Deterministic Category Relevance Gate
            if not validated_attrs.category_match:
                add_quarantine(
                    search_id=payload.search_id,
                    process_name="Process2_Enricher",
                    source_site=m.source_site,
                    listing_url=m.listing_url,
                    title=m.title,
                    rejection_reason=f"CATEGORY_MISMATCH:not_{furniture_type}",
                    raw_payload=raw_attrs,
                    db_path=db_path,
                )
                with state_lock:
                    quarantined_count += 1
                return

            # GATE 5C: Deterministic Best-Photo Upgrade + Single Final Cloud Upload (approved items only!)
            best_photo_url = str(raw_attrs.get("_best_photo_url") or "").strip() if isinstance(raw_attrs, dict) else ""
            uploaded_final = False
            if best_photo_url and not skip_network_fetch:
                best_ok, _, resolved_best_url = verify_image_url_reachable(
                    best_photo_url,
                    cache_key=f"{url_hash}_best",
                    upload_to_cloud=True,
                )
                if best_ok and resolved_best_url:
                    image_url = resolved_best_url
                    uploaded_final = True
            if not uploaded_final and not skip_network_fetch and image_url.startswith("/media/uploads/"):
                from app.config import UPLOADS_DIR

                local_fname = image_url.split("/media/uploads/", 1)[1]
                local_img_path = UPLOADS_DIR / local_fname
                if local_img_path.exists():
                    image_url = persist_media_file(local_img_path, "uploads", "image/jpeg")

            effective_style_match = (
                validated_attrs.visual_style_match
                if validated_attrs.visual_style_match != "לא צוין"
                else m.style_match_level
            )
            eff_color = "" if validated_attrs.color_match == "לא צוין" else validated_attrs.color_match
            eff_shape = "" if validated_attrs.shape_match == "לא צוין" else validated_attrs.shape_match
            eff_mat = "" if validated_attrs.material_style_match == "לא צוין" else validated_attrs.material_style_match

            # Zero-loss smart merge for dimensions & pickup specs
            det_dims, det_pickup = extract_structured_specs(m.title, description)
            raw_ai_dims = (validated_attrs.dimensions_text or "").strip()
            ai_dims = "" if is_estimated_dimensions(raw_ai_dims) else raw_ai_dims
            ai_pickup = (validated_attrs.pickup_details or "").strip()
            ai_num_cnt = len(re.findall(r"\d+", ai_dims))
            det_num_cnt = len(re.findall(r"\d+", det_dims))
            verified_dims = ai_dims if (ai_dims and ai_num_cnt >= det_num_cnt) else (det_dims or ai_dims)
            if verified_dims:
                final_dims = verified_dims
            elif provider_label == "gemini_vision":
                est_candidate = validated_attrs.estimated_dimensions_cm or (
                    raw_ai_dims if is_estimated_dimensions(raw_ai_dims) else ""
                )
                final_dims = sanitize_estimated_dimensions(est_candidate, furniture_type)
            else:
                final_dims = ""
            final_pickup = ai_pickup if (ai_pickup and len(ai_pickup) >= len(det_pickup)) else (det_pickup or ai_pickup)

            # PURE DETERMINISTIC CORE (ZERO AI): Distance, Delivery Cost, Pure Visual Fit Score
            dist_km = haversine_km(user_city, norm_city)
            if dist_km is None:
                dist_km = 999.0

            est_delivery = estimate_delivery_cost_ils(
                distance_km=dist_km,
                size_class=validated_attrs.size_class,
                floor_no_elevator=validated_attrs.floor_no_elevator,
            )
            total_cost = int(m.price_ils + est_delivery)
            has_insp = bool((search_row.get("inspiration_image_path") or "").strip())
            fit_score = calculate_fit_score(
                style_match_level=effective_style_match,
                item_condition=validated_attrs.item_condition,
                has_valid_image=True,
                color_match=eff_color,
                shape_match=eff_shape,
                material_style_match=eff_mat,
                has_inspiration=has_insp,
                has_dimensions=has_verified_dimensions(final_dims),
                description_len=len(description),
            )

            eff_source_site = m.source_site
            low_url = m.listing_url.lower()
            if "lemesira.co.il" in low_url or "lamesira.co.il" in low_url:
                eff_source_site = "למסירה"
            elif "agora.co.il" in low_url:
                eff_source_site = "אגורה"

            clean_display_url = normalize_display_listing_url(m.listing_url)
            try:
                with get_conn(db_path) as conn:
                    cur = conn.execute(
                        """
                        INSERT INTO catalog_items (
                            search_id, source_site, title, city, neighborhood,
                            listing_url, url_hash, image_url, description, short_summary_he,
                            visual_spec_en, dimensions_text, pickup_details,
                            item_condition, size_class, floor_no_elevator, style_match_level,
                            color_match, shape_match, material_style_match,
                            price_ils, distance_km, estimated_delivery_ils, total_cost_ils,
                            fit_score, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            payload.search_id,
                            eff_source_site,
                            m.title,
                            norm_city,
                            validated_attrs.neighborhood,
                            clean_display_url,
                            url_hash,
                            image_url,
                            description,
                            validated_attrs.short_summary_he or m.title,
                            validated_attrs.visual_spec_en,
                            final_dims,
                            final_pickup,
                            validated_attrs.item_condition,
                            validated_attrs.size_class,
                            1 if validated_attrs.floor_no_elevator else 0,
                            effective_style_match,
                            eff_color,
                            eff_shape,
                            eff_mat,
                            m.price_ils,
                            dist_km,
                            est_delivery,
                            total_cost,
                            fit_score,
                            utc_now_iso(),
                        ),
                    )
                    item_id = int(cur.lastrowid)
            except sqlite3.IntegrityError:
                add_quarantine(
                    search_id=payload.search_id,
                    process_name="Process2_Enricher",
                    source_site=eff_source_site,
                    listing_url=m.listing_url,
                    title=m.title,
                    rejection_reason="DUPLICATE_LISTING_SHA256",
                    raw_payload=m.model_dump(),
                    db_path=db_path,
                )
                with state_lock:
                    quarantined_count += 1
                return

            should_checkpoint = False
            with state_lock:
                approved_items.append(
                    {
                        "id": item_id,
                        "title": m.title,
                        "source_site": eff_source_site,
                        "city": norm_city,
                        "distance_km": dist_km,
                        "estimated_delivery_ils": est_delivery,
                        "total_cost_ils": total_cost,
                        "fit_score": fit_score,
                    }
                )
                should_checkpoint = db_path is None and len(approved_items) % 10 == 0
            if should_checkpoint:
                backup_db_to_cloud()
        finally:
            if acquired_inflight:
                with _INFLIGHT_ENRICH_LOCK:
                    _INFLIGHT_ENRICH_KEYS.discard(inflight_key)
            with state_lock:
                processed_count += 1
                p_now = processed_count
                a_now = len(approved_items)
            if progress_cb:
                progress_cb(p_now, total_batch, a_now)

    # Phase B: Priority fast-lane on item #1 (0 CPU contention -> user sees first card ~2x sooner!),
    # followed by 3-way parallel enrichment (optimal for Render Free 0.1 vCPU without CPU thrashing);
    # strict sequential order when skip_network_fetch=True or single item (deterministic offline tests).
    if skip_network_fetch or len(pending_work) <= 1:
        for work_pos, (_, m, url_hash) in enumerate(pending_work):
            _enrich_single_candidate(work_pos, m, url_hash)
    else:
        first_idx, first_m, first_hash = pending_work[0]
        _enrich_single_candidate(0, first_m, first_hash)
        rest = pending_work[1:]
        if rest:
            with ThreadPoolExecutor(max_workers=min(3, len(rest))) as pool:
                futs = [
                    pool.submit(_enrich_single_candidate, work_pos, m, url_hash)
                    for work_pos, (_, m, url_hash) in enumerate(rest, start=1)
                ]
                for fut in as_completed(futs):
                    try:
                        fut.result()
                    except Exception:
                        pass

    if progress_cb:
        progress_cb(total_batch, total_batch, len(approved_items))

    # Update search request last_run_at
    with get_conn(db_path) as conn:
        conn.execute(
            "UPDATE search_requests SET last_run_at = ? WHERE id = ?",
            (utc_now_iso(), payload.search_id),
        )

    # Deterministic Business Rule: Email notification when new matches found on daily scheduled run
    email_status = {"sent": False, "reason": "NOT_REQUIRED"}
    if approved_items and search_row.get("user_email") and payload.trigger_source in ("daily_schedule", "make_daily"):
        email_status = notify_new_matches(
            to_email=search_row["user_email"],
            furniture_type=furniture_type,
            city=user_city,
            new_items=approved_items,
            search_id=payload.search_id,
        )

    duration_ms = int((time.perf_counter() - t0) * 1000)
    log_audit(
        run_id=run_id,
        search_id=payload.search_id,
        process_name="Process2_Enricher",
        trigger_source=payload.trigger_source,
        status="SUCCESS",
        provider_used=",".join(sorted(providers_seen)) or "none",
        items_in=len(payload.matches),
        items_approved=len(approved_items),
        items_quarantined=quarantined_count,
        duration_ms=duration_ms,
        details=f"email={email_status['reason']}"
        + (", batch_time_budget_capped=true" if budget_stopped else ""),
        db_path=db_path,
    )

    if db_path is None:
        backup_db_to_cloud()

    return {
        "run_id": run_id,
        "search_id": payload.search_id,
        "items_in": len(payload.matches),
        "items_approved": len(approved_items),
        "items_quarantined": quarantined_count,
        "approved_items": approved_items,
        "email_notification": email_status,
        "duration_ms": duration_ms,
    }
