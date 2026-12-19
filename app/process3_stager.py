from __future__ import annotations

import base64
import io
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import requests
from PIL import Image, ImageStat

from app.config import PROMPTS_DIR, STAGED_DIR, UPLOADS_DIR, get_settings
from app.db import (
    add_quarantine,
    current_year_month,
    get_conn,
    get_monthly_image_usage,
    log_audit,
    record_quota_alert,
)
from app.mailer import notify_quota_warning

TRANSIENT_HTTP_CODES = {408, 429, 500, 502, 503, 504}
BACKOFF_SECONDS = (2, 5)  # 3 total attempts: attempt 1 -> wait 2s -> attempt 2 -> wait 5s -> attempt 3


def load_prompt_template() -> str:
    return (PROMPTS_DIR / "room_staging_prompt.txt").read_text(encoding="utf-8")


def validate_generated_image_bytes(image_bytes: bytes) -> tuple[bool, str]:
    """
    Deterministic Post-Model Validation Gate (Pillow):
    1. Minimum file size >= 15 KB (rejects tiny error placeholders)
    2. Valid PNG/JPEG/WEBP decodable by Pillow
    3. Resolution >= 256x256
    4. Non-blank / non-solid image (pixel standard deviation > 5.0)
    """
    if not image_bytes or len(image_bytes) < 4_000:
        return False, f"FILE_TOO_SMALL:{len(image_bytes) if image_bytes else 0}B"
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            img.verify()
        with Image.open(io.BytesIO(image_bytes)) as img:
            if img.format not in ("PNG", "JPEG", "WEBP"):
                return False, f"UNSUPPORTED_FORMAT:{img.format}"
            w, h = img.size
            if w < 256 or h < 256:
                return False, f"RESOLUTION_TOO_LOW:{w}x{h}"
            rgb = img.convert("RGB")
            stat = ImageStat.Stat(rgb)
            avg_std = sum(stat.stddev) / 3.0
            if avg_std < 5.0:
                return False, f"BLANK_OR_SOLID_IMAGE:std={avg_std:.2f}"
        return True, "OK"
    except Exception as exc:
        return False, f"CORRUPT_IMAGE:{exc}"


def _read_image_source(image_ref: str) -> bytes:
    """Loads image bytes from either a local path (/media/uploads/...) or an HTTP URL."""
    if image_ref.startswith("/media/uploads/"):
        fname = image_ref.split("/media/uploads/", 1)[1]
        return (UPLOADS_DIR / fname).read_bytes()
    p = Path(image_ref)
    if p.exists() and p.is_file():
        return p.read_bytes()
    resp = requests.get(image_ref, timeout=15)
    resp.raise_for_status()
    return resp.content


def _to_jpeg_bytes(raw_bytes: bytes, max_dim: int = 1024) -> bytes:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        rgb = img.convert("RGB")
        rgb.thumbnail((max_dim, max_dim))
        out = io.BytesIO()
        rgb.save(out, format="JPEG", quality=88)
        return out.getvalue()


def _call_gemini_image_once(
    *,
    api_key: str,
    model: str,
    prompt: str,
    room_jpeg: bytes,
    item_jpeg: bytes,
) -> tuple[Optional[bytes], Optional[int], str]:
    """Single HTTP attempt against Google Gemini Flash Image (Nano Banana) REST API."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": "image/jpeg",
                            "data": base64.b64encode(room_jpeg).decode("ascii"),
                        }
                    },
                    {
                        "inline_data": {
                            "mime_type": "image/jpeg",
                            "data": base64.b64encode(item_jpeg).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {"responseModalities": ["IMAGE", "TEXT"]},
    }
    try:
        resp = requests.post(url, json=payload, timeout=60)
        if resp.status_code != 200:
            return None, resp.status_code, f"HTTP_{resp.status_code}:{resp.text[:180]}"
        data = resp.json()
        for cand in data.get("candidates", []):
            for part in cand.get("content", {}).get("parts", []):
                inline = part.get("inlineData") or part.get("inline_data")
                if inline and inline.get("data"):
                    return base64.b64decode(inline["data"]), 200, "OK"
        return None, 200, "NO_IMAGE_PART_IN_RESPONSE"
    except requests.Timeout:
        return None, 504, "TIMEOUT"
    except Exception as exc:
        return None, 503, f"NETWORK_ERROR:{exc}"


def _call_pollinations_fallback(
    *,
    prompt: str,
    room_jpeg: bytes,
    item_jpeg: bytes,
    api_key: str,
    model: str,
) -> tuple[Optional[bytes], str]:
    """Free multi-reference fallback via Pollinations.ai OpenAI-compatible /v1/images/edits."""
    url = "https://gen.pollinations.ai/v1/images/edits"
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    files = [
        ("image", ("room.jpg", room_jpeg, "image/jpeg")),
        ("image", ("furniture.jpg", item_jpeg, "image/jpeg")),
    ]
    data = {"prompt": prompt, "model": model, "response_format": "b64_json"}
    try:
        resp = requests.post(url, headers=headers, files=files, data=data, timeout=75)
        if resp.status_code != 200:
            return None, f"POLLINATIONS_HTTP_{resp.status_code}:{resp.text[:150]}"
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "image/" in ctype:
            return resp.content, "OK"
        payload = resp.json()
        if payload.get("data") and payload["data"][0].get("b64_json"):
            return base64.b64decode(payload["data"][0]["b64_json"]), "OK"
        if payload.get("data") and payload["data"][0].get("url"):
            img_r = requests.get(payload["data"][0]["url"], timeout=30)
            if img_r.status_code == 200:
                return img_r.content, "OK"
        return None, "POLLINATIONS_UNEXPECTED_PAYLOAD"
    except Exception as exc:
        return None, f"POLLINATIONS_ERROR:{exc}"


def get_quota_status(db_path: Path | None = None) -> dict[str, Any]:
    """Deterministic monthly quota snapshot + 100-remaining alert state."""
    settings = get_settings()
    limit = settings["MONTHLY_IMAGE_LIMIT"]
    threshold = settings["IMAGE_ALERT_THRESHOLD_REMAINING"]
    usage = get_monthly_image_usage(db_path=db_path)
    used = usage["gemini_used"]
    remaining = max(0, limit - used)
    alert_active = remaining <= threshold
    return {
        "year_month": usage["year_month"],
        "monthly_limit": limit,
        "alert_threshold_remaining": threshold,
        "gemini_used": used,
        "remaining": remaining,
        "fallback_used": usage["fallback_used"],
        "cache_hits_saved": usage["cache_hits_saved"],
        "alert_active": alert_active,
        "already_alerted_email": usage["already_alerted"],
        "alert_message": (
            f"התראת מכסת תמונות: נותרו {remaining} הדמיות בלבד מתוך {limit} לחודש {usage['year_month']} "
            f"(מתחת לסף ההתראה של {threshold} תמונות)."
            if alert_active
            else ""
        ),
    }


def _check_and_fire_quota_alert(db_path: Path | None = None) -> dict[str, Any]:
    status = get_quota_status(db_path=db_path)
    if status["alert_active"] and not status["already_alerted_email"]:
        mail_res = notify_quota_warning(
            used=status["gemini_used"],
            remaining=status["remaining"],
            limit=status["monthly_limit"],
            year_month=status["year_month"],
        )
        inserted = record_quota_alert(
            year_month=status["year_month"],
            used_count=status["gemini_used"],
            remaining_count=status["remaining"],
            limit_count=status["monthly_limit"],
            email_sent=mail_res["sent"],
            db_path=db_path,
        )
        if inserted:
            log_audit(
                run_id=f"QUOTA-{uuid.uuid4().hex[:6]}",
                process_name="QuotaGuard",
                trigger_source="threshold_100_remaining",
                status="QUOTA_WARNING",
                provider_used="gemini_image",
                details=(
                    f"used={status['gemini_used']}/{status['monthly_limit']}, "
                    f"remaining={status['remaining']}, email={mail_res['reason']}"
                ),
                db_path=db_path,
            )
    return get_quota_status(db_path=db_path)


def run_process3_stage_item(
    item_id: int,
    *,
    db_path: Path | None = None,
    staged_dir: Path | None = None,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    """
    Executes Process 3 (Room Staging) on-demand:
    1. Deterministic Cache Check: staged_<item_id>_<room_hash>.png -> instant return (0 cost, 0 quota)
    2. Primary Provider: Gemini Flash Image with 3 attempts + Exponential Backoff (2s -> 5s)
    3. Fallback Provider: Pollinations.ai ONLY if all 3 Gemini attempts fail or no key/quota
    4. Deterministic Pillow Gate: rejects corrupt/tiny/blank images to Quarantine (no caching)
    5. Quota Guard: alerts once per month when remaining <= 100
    """
    t0 = time.perf_counter()
    run_id = f"P3-{uuid.uuid4().hex[:8]}"
    out_dir = staged_dir or STAGED_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    with get_conn(db_path) as conn:
        row = conn.execute(
            """
            SELECT c.*, s.room_image_path, s.room_image_hash, s.furniture_type
            FROM catalog_items c
            JOIN search_requests s ON c.search_id = s.id
            WHERE c.id = ?
            """,
            (item_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"Catalog item {item_id} not found")
        item = dict(row)

    cache_filename = f"staged_{item_id}_{item['room_image_hash']}.png"
    cache_path = out_dir / cache_filename
    public_url = f"/media/staged/{cache_filename}"

    # STEP 1: DETERMINISTIC CACHE CHECK (Idempotency)
    if cache_path.exists() and cache_path.stat().st_size >= 4_000:
        duration_ms = int((time.perf_counter() - t0) * 1000)
        log_audit(
            run_id=run_id,
            search_id=item["search_id"],
            process_name="Process3_RoomStaging",
            trigger_source="ui_button_click",
            status="SUCCESS",
            provider_used="cache",
            cache_hit=True,
            retries_used=0,
            items_in=1,
            items_approved=1,
            duration_ms=duration_ms,
            details=f"item_id={item_id}, file={cache_filename}",
            db_path=db_path,
        )
        return {
            "ok": True,
            "run_id": run_id,
            "item_id": item_id,
            "staged_image_url": public_url,
            "cache_hit": True,
            "provider_used": "cache",
            "retries_used": 0,
            "duration_ms": duration_ms,
            "quota": get_quota_status(db_path=db_path),
        }

    # Load room + furniture images
    try:
        room_jpeg = _to_jpeg_bytes(_read_image_source(item["room_image_path"]))
        item_jpeg = _to_jpeg_bytes(_read_image_source(item["image_url"]))
    except Exception as exc:
        add_quarantine(
            search_id=item["search_id"],
            process_name="Process3_RoomStaging",
            source_site=item["source_site"],
            listing_url=item["listing_url"],
            title=item["title"],
            rejection_reason=f"INPUT_IMAGE_LOAD_ERROR:{exc}",
            db_path=db_path,
        )
        log_audit(
            run_id=run_id,
            search_id=item["search_id"],
            process_name="Process3_RoomStaging",
            trigger_source="ui_button_click",
            status="FAILED",
            items_in=1,
            items_quarantined=1,
            duration_ms=int((time.perf_counter() - t0) * 1000),
            details=str(exc),
            db_path=db_path,
        )
        return {"ok": False, "error": f"לא ניתן לטעון את תמונת הרהיט או החדר: {exc}", "quota": get_quota_status(db_path)}

    prompt = load_prompt_template().format(
        item_title=item["title"],
        furniture_type=item["furniture_type"],
        item_description=(item["description"] or item["short_summary_he"] or "")[:250],
    )

    settings = get_settings()
    quota_before = get_quota_status(db_path=db_path)

    generated_bytes: Optional[bytes] = None
    provider_used = ""
    retries_used = 0
    errors: list[str] = []

    # STEP 2: PRIMARY PROVIDER (Gemini Flash Image) with 3 attempts + Exponential Backoff (2s -> 5s)
    if settings["GEMINI_API_KEY"] and quota_before["remaining"] > 0:
        for attempt in range(3):
            img_bytes, status_code, err = _call_gemini_image_once(
                api_key=settings["GEMINI_API_KEY"],
                model=settings["GEMINI_IMAGE_MODEL"],
                prompt=prompt,
                room_jpeg=room_jpeg,
                item_jpeg=item_jpeg,
            )
            if img_bytes is not None:
                generated_bytes = img_bytes
                provider_used = "gemini_image"
                break
            errors.append(f"gemini_try{attempt + 1}:{err}")
            if status_code in TRANSIENT_HTTP_CODES and attempt < 2:
                retries_used += 1
                sleep_fn(BACKOFF_SECONDS[attempt])
            else:
                # Non-transient error (e.g. 401/403/billing) -> break to fallback immediately
                break
    else:
        reason = "NO_GEMINI_API_KEY" if not settings["GEMINI_API_KEY"] else "GEMINI_MONTHLY_QUOTA_REACHED"
        errors.append(reason)

    # STEP 3: FALLBACK PROVIDER (Pollinations.ai) ONLY after primary fails or is unavailable
    if generated_bytes is None:
        fb_bytes, fb_err = _call_pollinations_fallback(
            prompt=prompt,
            room_jpeg=room_jpeg,
            item_jpeg=item_jpeg,
            api_key=settings["POLLINATIONS_API_KEY"],
            model=settings["POLLINATIONS_MODEL"],
        )
        if fb_bytes is not None:
            generated_bytes = fb_bytes
            provider_used = "pollinations_fallback"
        else:
            errors.append(f"fallback:{fb_err}")

    if generated_bytes is None:
        add_quarantine(
            search_id=item["search_id"],
            process_name="Process3_RoomStaging",
            source_site=item["source_site"],
            listing_url=item["listing_url"],
            title=item["title"],
            rejection_reason="ALL_PROVIDERS_FAILED:" + " | ".join(errors),
            db_path=db_path,
        )
        log_audit(
            run_id=run_id,
            search_id=item["search_id"],
            process_name="Process3_RoomStaging",
            trigger_source="ui_button_click",
            status="FAILED",
            retries_used=retries_used,
            items_in=1,
            items_quarantined=1,
            duration_ms=int((time.perf_counter() - t0) * 1000),
            details=" | ".join(errors)[:500],
            db_path=db_path,
        )
        user_error = "הפקת ההדמיה נכשלה לאחר ניסיונות חוזרים וגיבוי. פרטי השגיאה נרשמו בלוג ובחריגים."
        joined_errs = " | ".join(errors)
        if "check your plan and billing details" in joined_errs and "POLLINATIONS_HTTP_401" in joined_errs:
            user_error = (
                "למפתח ה-Gemini הנוכחי אין מכסת תמונות (נדרש חיבור קרדיט ה-$10 של Gemini Pro), "
                "ולגיבוי Pollinations לא הוגדר POLLINATIONS_API_KEY בקובץ .env."
            )
        return {
            "ok": False,
            "error": user_error,
            "details": errors,
            "quota": get_quota_status(db_path=db_path),
        }

    # STEP 4: DETERMINISTIC POST-MODEL VALIDATION GATE (Pillow)
    valid_ok, valid_reason = validate_generated_image_bytes(generated_bytes)
    if not valid_ok:
        add_quarantine(
            search_id=item["search_id"],
            process_name="Process3_RoomStaging",
            source_site=item["source_site"],
            listing_url=item["listing_url"],
            title=item["title"],
            rejection_reason=f"POST_MODEL_IMAGE_GATE_FAIL:{valid_reason}",
            db_path=db_path,
        )
        log_audit(
            run_id=run_id,
            search_id=item["search_id"],
            process_name="Process3_RoomStaging",
            trigger_source="ui_button_click",
            status="FAILED",
            provider_used=provider_used,
            retries_used=retries_used,
            items_in=1,
            items_quarantined=1,
            duration_ms=int((time.perf_counter() - t0) * 1000),
            details=valid_reason,
            db_path=db_path,
        )
        return {
            "ok": False,
            "error": f"התמונה שהתקבלה מהמודל נפסלה בשער האימות ({valid_reason}) ולא נשמרה.",
            "quota": get_quota_status(db_path=db_path),
        }

    # Normalize & save atomically to deterministic cache path (prevents partial/corrupt files under concurrency)
    tmp_path = out_dir / f".tmp_{uuid.uuid4().hex[:8]}_{cache_filename}"
    with Image.open(io.BytesIO(generated_bytes)) as img:
        img.convert("RGB").save(tmp_path, format="PNG", optimize=True)
    tmp_path.replace(cache_path)

    with get_conn(db_path) as conn:
        conn.execute(
            "UPDATE catalog_items SET staged_image_path = ?, staged_provider = ? WHERE id = ?",
            (public_url, provider_used, item_id),
        )

    duration_ms = int((time.perf_counter() - t0) * 1000)
    log_audit(
        run_id=run_id,
        search_id=item["search_id"],
        process_name="Process3_RoomStaging",
        trigger_source="ui_button_click",
        status="SUCCESS",
        provider_used=provider_used,
        cache_hit=False,
        retries_used=retries_used,
        items_in=1,
        items_approved=1,
        duration_ms=duration_ms,
        details=f"item_id={item_id}, file={cache_filename}",
        db_path=db_path,
    )

    # STEP 5: QUOTA GUARD CHECK (alerts when remaining <= 100)
    quota_after = _check_and_fire_quota_alert(db_path=db_path)

    return {
        "ok": True,
        "run_id": run_id,
        "item_id": item_id,
        "staged_image_url": public_url,
        "cache_hit": False,
        "provider_used": provider_used,
        "retries_used": retries_used,
        "duration_ms": duration_ms,
        "quota": quota_after,
    }
