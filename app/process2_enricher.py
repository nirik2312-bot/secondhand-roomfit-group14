from __future__ import annotations

import base64
import io
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from PIL import Image
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.cities import (
    calculate_fit_score,
    estimate_delivery_cost_ils,
    haversine_km,
    normalize_city,
)
from app.cloud_persistence import backup_db_to_cloud, persist_media_file
from app.config import ALLOWED_DOMAINS, get_settings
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

    @field_validator("raw_city", "style_match_level", "source_site", "title", "listing_url", mode="before")
    @classmethod
    def coerce_str(cls, v: Any) -> str:
        return str(v or "").strip()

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
    category_match: bool = True
    visual_style_match: Literal["גבוהה", "בינונית", "נמוכה", "לא צוין"] = "לא צוין"
    color_match: Literal["גבוהה", "בינונית", "נמוכה", "לא צוין"] = "לא צוין"
    shape_match: Literal["גבוהה", "בינונית", "נמוכה", "לא צוין"] = "לא צוין"
    material_style_match: Literal["גבוהה", "בינונית", "נמוכה", "לא צוין"] = "לא צוין"

    @field_validator("neighborhood", "short_summary_he", mode="before")
    @classmethod
    def clean_text(cls, v: Any) -> str:
        return str(v or "").strip()[:240]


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


def is_allowed_listing_url(url: str) -> bool:
    """Deterministic domain check (prevents foreign sites like giventake.net)."""
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        return any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS)
    except Exception:
        return False


def fetch_listing_page_details(
    url: str,
    timeout: int = 12,
) -> dict[str, Any]:
    """
    Deterministic HTTP + BeautifulSoup deep scraper for individual Agora/Lamesira ad pages.
    Solves Part A Section 3.13 limitation (extracts the real product photo + full text).
    """
    try:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=timeout)
        if resp.status_code != 200:
            return {"ok": False, "error": f"HTTP_{resp.status_code}"}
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

        # 3. Extract description text
        og_desc = soup.find("meta", attrs={"property": "og:description"}) or soup.find(
            "meta", attrs={"name": "description"}
        )
        desc_parts = []
        if og_desc and og_desc.get("content"):
            desc_parts.append(og_desc["content"].strip())

        for selector in (".description", ".objectDescription", ".item-description", "article", "main"):
            el = soup.select_one(selector)
            if el:
                txt = " ".join(el.get_text(" ", strip=True).split())
                if len(txt) > 20:
                    desc_parts.append(txt[:800])
                    break

        full_desc = " | ".join(dict.fromkeys([d for d in desc_parts if d]))[:900]
        return {"ok": True, "image_url": image_url, "description": full_desc}
    except Exception as exc:
        return {"ok": False, "error": f"FETCH_ERROR: {exc}"}


def verify_image_url_reachable(
    image_url: str,
    timeout: int = 12,
    cache_key: str = "",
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

        resp = requests.get(image_url, headers=HTTP_HEADERS, timeout=timeout, allow_redirects=True)
        if resp.status_code != 200:
            # Cloud geo-block fallback: verified Agora CDN deal photos still render in Israeli browsers
            if "cdn.agora.co.il/deals_images/" in image_url.lower() and resp.status_code in (403, 429, 503):
                return True, "AGORA_CDN_PASSTHROUGH", image_url
            return False, f"IMAGE_HTTP_{resp.status_code}", ""
        raw = resp.content
        if not raw or len(raw) < 2_000:
            return False, f"IMAGE_TOO_SMALL:{len(raw)}B", ""
        with Image.open(BytesIO(raw)) as img:
            rgb = img.convert("RGB")
            rgb.thumbnail((1024, 1024))
            fname = f"prod_{(cache_key or sha256_text(image_url))[:16]}.jpg"
            dest = UPLOADS_DIR / fname
            rgb.save(dest, format="JPEG", quality=88)
        public_img_url = persist_media_file(dest, "uploads", "image/jpeg")
        return True, "OK", public_img_url
    except Exception as exc:
        if "cdn.agora.co.il/deals_images/" in image_url.lower():
            return True, "AGORA_CDN_PASSTHROUGH", image_url
        return False, f"IMAGE_FETCH_ERROR:{exc}", ""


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
    summary = (description or title).strip()[:160]
    return {
        "item_condition": cond,
        "size_class": size,
        "floor_no_elevator": no_elev,
        "neighborhood": "",
        "short_summary_he": summary,
    }


def _load_small_jpeg_b64(image_ref: str, max_dim: int = 512) -> Optional[str]:
    """Safely loads a local (/media/uploads/...) or remote image as compact base64 JPEG for Gemini Vision."""
    if not image_ref:
        return None
    try:
        from app.config import UPLOADS_DIR

        if image_ref.startswith("/media/uploads/"):
            raw = (UPLOADS_DIR / image_ref.split("/media/uploads/", 1)[1]).read_bytes()
        elif image_ref.startswith("http"):
            r = requests.get(image_ref, headers=HTTP_HEADERS, timeout=10)
            if r.status_code != 200 or not r.content:
                return None
            raw = r.content
        else:
            p = Path(image_ref)
            if not p.exists():
                return None
            raw = p.read_bytes()
        with Image.open(io.BytesIO(raw)) as img:
            rgb = img.convert("RGB")
            rgb.thumbnail((max_dim, max_dim))
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=80)
            return base64.b64encode(out.getvalue()).decode("ascii")
    except Exception:
        return None


def extract_attributes_with_gemini(
    *,
    title: str,
    description: str,
    furniture_type: str,
    inspiration_image_ref: str = "",
    item_image_ref: str = "",
) -> tuple[dict[str, Any], str]:
    """
    AI step in Process 2: extracts structured JSON fields from unstructured Hebrew listing text
    AND visually compares the listing photo against the user's inspiration photo (category + style)
    using free Gemini 3.1 Flash-Lite multimodal API.
    Returns (raw_dict, provider_label). Output MUST pass ExtractedAttributesGate!
    """
    settings = get_settings()
    api_key = settings["GEMINI_API_KEY"]
    if not api_key:
        return _deterministic_heuristic_extract(title, description, furniture_type), "deterministic_fallback_no_key"

    model = settings["GEMINI_TEXT_MODEL"]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"

    insp_b64 = _load_small_jpeg_b64(inspiration_image_ref)
    item_b64 = _load_small_jpeg_b64(item_image_ref)
    has_vision = bool(insp_b64 and item_b64)

    vision_instructions = (
        f'חשוב מאוד: בתמונה 1 (תמונת ההשראה) עשויים להופיע כמה רהיטים בחדר. התמקד אך ורק ברהיט מסוג "{furniture_type}" בתוך תמונה 1 והתעלם מיתר הרהיטים בחדר ההשראה!\n'
        '- "category_match": true רק אם הרהיט שבתמונה 2 (תמונת המודעה) ובתיאור הוא אכן רהיט שלם מהסוג המבוקש '
        f'("{furniture_type}") ולא רהיט מקטגוריה אחרת (למשל שולחן כתיבה/ספרייה/שולחן אוכל אינם "שולחן סלון") ולא כיסוי/כרית/חלק שבור; אחרת false.\n'
        '- "color_match": השווה את הצבע והגוון של הרהיט במודעה (תמונה 2) מול הרהיט המבוקש בתמונה 1. אחד בלבד: "גבוהה", "בינונית", "נמוכה".\n'
        '- "shape_match": השווה את הצורה, המבנה והפרופורציות (עגול/מלבני/נמוך/גבוה) של הרהיט בתמונה 2 מול הרהיט המבוקש בתמונה 1. אחד בלבד: "גבוהה", "בינונית", "נמוכה".\n'
        '- "material_style_match": השווה את החומר והסגנון העיצובי (עץ/שיש/בד/מודרני/מינימליסטי/כפרי) בין תמונה 2 לתמונה 1. אחד בלבד: "גבוהה", "בינונית", "נמוכה".\n'
        '- "visual_style_match": סיכום ההתאמה החזותית הכוללת ("גבוהה", "בינונית", "נמוכה").\n'
        if has_vision
        else (
            '- "category_match": true רק אם כותרת ותיאור המודעה מתאימים באמת לסוג המבוקש '
            f'("{furniture_type}") ולא לקטגוריה אחרת או למודעת "מחפש/דרוש"; אחרת false.\n'
            '- "color_match": "לא צוין"\n'
            '- "shape_match": "לא צוין"\n'
            '- "material_style_match": "לא צוין"\n'
            '- "visual_style_match": "לא צוין"\n'
        )
    )

    prompt = (
        "חלץ ממודעת רהיט יד שנייה את השדות הבאים כ-JSON תקני בלבד:\n"
        '- "item_condition": אחד מהערכים המדויקים בלבד: "כמו חדש", "טוב", "דורש תיקון", "לא צוין"\n'
        '- "size_class": אחד מהערכים המדויקים בלבד: "קטן", "בינוני", "גדול"\n'
        '- "floor_no_elevator": true או false\n'
        '- "neighborhood": שם השכונה אם מוזכר, אחרת מחרוזת ריקה\n'
        '- "short_summary_he": סיכום קצר בעברית עד 120 תווים\n'
        f"{vision_instructions}\n"
        f"סוג מבוקש: {furniture_type}\n"
        f"כותרת: {title}\n"
        f"תיאור: {description}\n"
    )
    parts: list[dict[str, Any]] = [{"text": prompt}]
    if has_vision:
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": insp_b64}})
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": item_b64}})

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": 0.0,
            "responseMimeType": "application/json",
        },
    }
    try:
        resp = requests.post(url, json=payload, timeout=25)
        if resp.status_code != 200:
            return _deterministic_heuristic_extract(title, description, furniture_type), f"fallback_http_{resp.status_code}"
        data = resp.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
        parsed = json.loads(text)
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            parsed = parsed[0]
        if not isinstance(parsed, dict):
            return _deterministic_heuristic_extract(title, description, furniture_type), "fallback_non_dict"
        return parsed, ("gemini_vision" if has_vision else "gemini_text")
    except Exception:
        return _deterministic_heuristic_extract(title, description, furniture_type), "fallback_parse_error"


def run_process2_enrich(
    payload: RawMatchesWebhookPayload,
    *,
    db_path: Path | None = None,
    skip_network_fetch: bool = False,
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

    for m in payload.matches:
        url_hash = sha256_text(m.listing_url)

        # Save raw record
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
            continue

        # GATE 2: Deterministic Deduplication Check (SHA-256)
        with get_conn(db_path) as conn:
            dup = conn.execute(
                "SELECT id FROM catalog_items WHERE search_id = ? AND url_hash = ?",
                (payload.search_id, url_hash),
            ).fetchone()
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
            continue

        # Deep fetch real image & description from listing page if not already provided
        image_url = (m.image_url or "").strip()
        description = (m.description or "").strip()
        if not skip_network_fetch and (not image_url or not description):
            page_info = fetch_listing_page_details(m.listing_url)
            if page_info.get("ok"):
                image_url = image_url or page_info.get("image_url", "")
                description = description or page_info.get("description", "")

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
            quarantined_count += 1
            continue

        # GATE 3: Image URL Reachability & Local Cache Gate
        if skip_network_fetch:
            img_ok = bool(image_url)
            img_reason = "OK" if img_ok else "MISSING_IMAGE_URL"
            resolved_img_url = image_url
        else:
            img_ok, img_reason, resolved_img_url = verify_image_url_reachable(image_url, cache_key=url_hash)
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
            quarantined_count += 1
            continue

        # GATE 4: City Normalization Gate
        norm_city = normalize_city(m.raw_city) or normalize_city(description)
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
            quarantined_count += 1
            continue

        # AI STEP: Extract unstructured attributes + visual category/style check against inspiration image
        raw_attrs, provider_label = extract_attributes_with_gemini(
            title=m.title,
            description=description,
            furniture_type=furniture_type,
            inspiration_image_ref="" if skip_network_fetch else search_row.get("inspiration_image_path", ""),
            item_image_ref="" if skip_network_fetch else image_url,
        )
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
            quarantined_count += 1
            continue

        # GATE 5B: Deterministic Category Relevance Gate (blocks cross-category mismatches like bookshelf-desk in coffee-table search)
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
            quarantined_count += 1
            continue

        effective_style_match = (
            validated_attrs.visual_style_match
            if validated_attrs.visual_style_match != "לא צוין"
            else m.style_match_level
        )
        eff_color = "" if validated_attrs.color_match == "לא צוין" else validated_attrs.color_match
        eff_shape = "" if validated_attrs.shape_match == "לא צוין" else validated_attrs.shape_match
        eff_mat = "" if validated_attrs.material_style_match == "לא צוין" else validated_attrs.material_style_match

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
        fit_score = calculate_fit_score(
            style_match_level=effective_style_match,
            has_valid_image=True,
            color_match=eff_color,
            shape_match=eff_shape,
            material_style_match=eff_mat,
        )

        # Persist verified catalog item
        with get_conn(db_path) as conn:
            cur = conn.execute(
                """
                INSERT INTO catalog_items (
                    search_id, source_site, title, city, neighborhood,
                    listing_url, url_hash, image_url, description, short_summary_he,
                    item_condition, size_class, floor_no_elevator, style_match_level,
                    color_match, shape_match, material_style_match,
                    price_ils, distance_km, estimated_delivery_ils, total_cost_ils,
                    fit_score, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.search_id,
                    m.source_site,
                    m.title,
                    norm_city,
                    validated_attrs.neighborhood,
                    m.listing_url,
                    url_hash,
                    image_url,
                    description,
                    validated_attrs.short_summary_he or m.title,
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

        approved_items.append(
            {
                "id": item_id,
                "title": m.title,
                "source_site": m.source_site,
                "city": norm_city,
                "distance_km": dist_km,
                "estimated_delivery_ils": est_delivery,
                "total_cost_ils": total_cost,
                "fit_score": fit_score,
            }
        )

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
        details=f"email={email_status['reason']}",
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
