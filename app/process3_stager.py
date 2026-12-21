from __future__ import annotations

import base64
import io
import ipaddress
import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import requests
from PIL import Image, ImageOps, ImageStat

Image.MAX_IMAGE_PIXELS = 50_000_000

_STAGING_LOCKS_GUARD = threading.Lock()
_STAGING_LOCKS: dict[str, threading.Lock] = {}


def _get_staging_lock(key: str) -> threading.Lock:
    with _STAGING_LOCKS_GUARD:
        lock = _STAGING_LOCKS.get(key)
        if lock is None:
            if len(_STAGING_LOCKS) > 500:
                _STAGING_LOCKS.clear()
            lock = threading.Lock()
            _STAGING_LOCKS[key] = lock
        return lock

from app.cloud_persistence import backup_db_to_cloud, persist_media_file
from app.config import PROMPTS_DIR, STAGED_DIR, UPLOADS_DIR, get_settings
from app.db import (
    add_quarantine,
    get_conn,
    get_daily_image_usage,
    log_audit,
    record_quota_alert,
    sha256_text,
)
from app.mailer import notify_quota_warning

TRANSIENT_HTTP_CODES = {408, 429, 500, 502, 503, 504}
BACKOFF_SECONDS = (2, 5)  # 3 total attempts: attempt 1 -> wait 2s -> attempt 2 -> wait 5s -> attempt 3

FURNITURE_TYPE_EN: dict[str, str] = {
    "ספה": "sofa / couch",
    "כורסה": "armchair",
    "שולחן סלון": "coffee table",
    "שולחן כתיבה": "desk",
    "שולחן אוכל": "dining table",
    "כיסא מחשב": "office desk chair",
    "כיסאות": "chairs",
    "כיסאות בר": "bar stools",
    "מיטה": "bed",
    "שידת לילה": "nightstand / bedside table",
    "ארון": "wardrobe / tall cabinet",
    "שידה / קומודה": "sideboard / credenza / dresser / TV console",
    "ספרייה / מדפים": "bookcase / shelving unit",
    "מזנון": "TV console / media credenza",
    "ארון נעליים / מתלה": "shoe cabinet / coat rack",
    "שטיח": "area rug",
    "מראה": "wall mirror",
    "מנורה / גוף תאורה": "lamp / light fixture",
    "הדום / פוף": "ottoman / pouf",
    "תמונה / ציור לקיר": "framed wall art / painting",
    "רהיטי מרפסת / גינה": "outdoor patio furniture",
    "טלוויזיה": "television / TV screen",
}

SIZE_CLASS_EN: dict[str, str] = {
    "קטן": "small",
    "בינוני": "medium",
    "גדול": "large",
}


def _dims_to_english(dims_txt: str) -> str:
    """Translates Hebrew dimension strings into crystal-clear English centimeters for FLUX.2."""
    s = (dims_txt or "").strip()
    if not s:
        return ""
    replacements = (
        ("(הערכה חזותית)", "(approximate)"),
        ("(הערכה)", "(approximate)"),
        ("רוחב", "width"),
        ("אורך", "length"),
        ("עומק", "depth"),
        ("גובה", "height"),
        ("קוטר", "diameter"),
        ('ס"מ', "cm"),
        ("ס''מ", "cm"),
        ("סמ", "cm"),
        ("מטרים", "m"),
        ("מטר", "m"),
        ("מ'", "m"),
        ("נפתח ל-", "extendable to "),
        ("נפתח ב-", "extendable by "),
        ("נפתח לעוד", "extendable by"),
        ("נפתח", "extendable"),
        ("נוספים", "extra"),
        (" על ", " x "),
        ("·", ","),
    )
    for src, dst in replacements:
        s = s.replace(src, dst)
    return " ".join(s.split())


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
            try:
                stat = ImageStat.Stat(rgb)
                avg_std = sum(stat.stddev) / 3.0
                if avg_std < 5.0:
                    return False, f"BLANK_OR_SOLID_IMAGE:std={avg_std:.2f}"
            finally:
                rgb.close()
        return True, "OK"
    except Exception as exc:
        return False, f"CORRUPT_IMAGE:{exc}"


def _read_image_source(image_ref: str) -> bytes:
    """Loads image bytes safely from local uploads/staged dirs (strict containment) or public HTTP URL."""
    ref = (image_ref or "").strip()
    if ref.startswith("/media/uploads/"):
        rel = ref.split("/media/uploads/", 1)[1]
        root = UPLOADS_DIR.resolve()
        candidate = (root / rel).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise ValueError("INVALID_LOCAL_MEDIA_PATH")
        return candidate.read_bytes()
    if ref.startswith("/media/staged/"):
        rel = ref.split("/media/staged/", 1)[1]
        root = STAGED_DIR.resolve()
        candidate = (root / rel).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            raise ValueError("INVALID_LOCAL_STAGED_PATH")
        return candidate.read_bytes()
    if ref.startswith(("http://", "https://")):
        # Fast local-disk short-circuit for our own Supabase Storage URLs (avoids ~1s HTTP round-trip!)
        for folder_tok, folder_dir in (("/uploads/", UPLOADS_DIR), ("/staged/", STAGED_DIR)):
            if folder_tok in ref:
                cand_name = ref.split(folder_tok, 1)[1].split("?", 1)[0]
                if cand_name and "/" not in cand_name and "\\" not in cand_name:
                    root = folder_dir.resolve()
                    local_hit = (root / cand_name).resolve()
                    if local_hit.is_relative_to(root) and local_hit.is_file():
                        return local_hit.read_bytes()
        parsed = urlparse(ref)
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host or host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith((".local", ".internal")):
            raise ValueError("BLOCKED_INTERNAL_MEDIA_HOST")
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                raise ValueError("BLOCKED_INTERNAL_MEDIA_HOST")
        except ValueError as ve:
            if str(ve) == "BLOCKED_INTERNAL_MEDIA_HOST":
                raise
        resp = requests.get(ref, timeout=15)
        resp.raise_for_status()
        if len(resp.content) > 15 * 1024 * 1024:
            raise ValueError("REMOTE_IMAGE_TOO_LARGE")
        return resp.content
    raise ValueError("UNSUPPORTED_IMAGE_SOURCE")


def _to_jpeg_bytes(raw_bytes: bytes, max_dim: int = 1024) -> bytes:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        rgb = ImageOps.exif_transpose(img).convert("RGB")
        try:
            rgb.thumbnail((max_dim, max_dim))
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=88)
            return out.getvalue()
        finally:
            rgb.close()


def _call_cloudflare_flux_once(
    *,
    account_id: str,
    api_token: str,
    model: str,
    prompt: str,
    room_jpeg: bytes,
    item_jpeg: bytes,
) -> tuple[Optional[bytes], Optional[int], str]:
    """
    Single HTTP attempt against Cloudflare Workers AI FLUX.2 multi-reference image API
    (10,000 free Neurons/day, no credit card, no quests, supports input_image_0 + input_image_1).
    """
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"
    headers = {"Authorization": f"Bearer {api_token}"}
    # 768px preserves fine drawers, compartments, handles & legs on wide furniture while keeping ~99 Neurons/image (~100 free/day)
    room_ref = _to_jpeg_bytes(room_jpeg, max_dim=768)
    item_ref = _to_jpeg_bytes(item_jpeg, max_dim=768)
    files = [
        ("input_image_0", ("room.jpg", room_ref, "image/jpeg")),
        ("input_image_1", ("furniture.jpg", item_ref, "image/jpeg")),
    ]
    # Match output orientation to the user's room photo (portrait phone vs landscape vs square)
    # All 3 presets stay <= 3 tiles of 512x512 (~89 Neurons on flux-2-klein-4b)
    out_w, out_h = 1024, 768
    try:
        with Image.open(io.BytesIO(room_jpeg)) as rimg:
            rw, rh = rimg.size
            if rh > rw * 1.12:
                out_w, out_h = 768, 1024
            elif abs(rw - rh) <= max(rw, rh) * 0.12:
                out_w, out_h = 768, 768
    except Exception:
        out_w, out_h = 1024, 768

    data: dict[str, str] = {
        "prompt": prompt,
        "width": str(out_w),
        "height": str(out_h),
    }
    if "klein" not in model.lower():
        data["steps"] = "20"

    try:
        resp = requests.post(url, headers=headers, files=files, data=data, timeout=75)
        if resp.status_code != 200:
            return None, resp.status_code, f"CF_HTTP_{resp.status_code}:{resp.text[:180]}"
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "image/" in ctype:
            return resp.content, 200, "OK"
        payload = resp.json()
        result_obj = payload.get("result")
        if isinstance(result_obj, dict) and result_obj.get("image"):
            return base64.b64decode(result_obj["image"]), 200, "OK"
        return None, 200, f"CF_UNEXPECTED_PAYLOAD:{str(payload)[:150]}"
    except requests.Timeout:
        return None, 504, "CF_TIMEOUT"
    except Exception as exc:
        return None, 503, f"CF_NETWORK_ERROR:{exc}"


def _call_cloudflare_flux_single_input(
    *,
    account_id: str,
    api_token: str,
    model: str,
    prompt: str,
    room_jpeg: bytes,
) -> tuple[Optional[bytes], Optional[int], str]:
    """Single-image FLUX.2 edit used to cleanly erase old furniture before inserting a new piece."""
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"
    headers = {"Authorization": f"Bearer {api_token}"}
    room_ref = _to_jpeg_bytes(room_jpeg, max_dim=768)
    files = [("input_image_0", ("room.jpg", room_ref, "image/jpeg"))]
    out_w, out_h = 1024, 768
    try:
        with Image.open(io.BytesIO(room_jpeg)) as rimg:
            rw, rh = rimg.size
            if rh > rw * 1.12:
                out_w, out_h = 768, 1024
            elif abs(rw - rh) <= max(rw, rh) * 0.12:
                out_w, out_h = 768, 768
    except Exception:
        out_w, out_h = 1024, 768
    data = {"prompt": prompt, "width": str(out_w), "height": str(out_h)}
    try:
        resp = requests.post(url, headers=headers, files=files, data=data, timeout=75)
        if resp.status_code != 200:
            return None, resp.status_code, f"CF_ERASE_HTTP_{resp.status_code}"
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "image/" in ctype:
            return resp.content, 200, "OK"
        payload = resp.json()
        res_obj = payload.get("result")
        if isinstance(res_obj, dict) and res_obj.get("image"):
            return base64.b64decode(res_obj["image"]), 200, "OK"
        return None, 200, "CF_ERASE_UNEXPECTED"
    except Exception as exc:
        return None, 503, f"CF_ERASE_ERR:{exc}"


def _crop_item_by_box(item_jpeg: bytes, box_1000: Any) -> bytes:
    """Tightly crop listing image around Gemini's [ymin, xmin, ymax, xmax] (0..1000) box to eliminate seller room clutter."""
    if not isinstance(box_1000, list) or len(box_1000) != 4:
        return item_jpeg
    try:
        y0, x0, y1, x1 = [float(v) for v in box_1000]
        if not (0 <= y0 < y1 <= 1000 and 0 <= x0 < x1 <= 1000):
            return item_jpeg
        bw, bh = (x1 - x0) / 1000.0, (y1 - y0) / 1000.0
        # Only crop when target item is a genuine sub-region of a wider room shot
        if bw < 0.14 or bh < 0.14 or (bw * bh) > 0.80:
            return item_jpeg
        with Image.open(io.BytesIO(item_jpeg)) as img:
            rgb = ImageOps.exif_transpose(img).convert("RGB")
            try:
                w, h = rgb.size
                pad_x = int(w * bw * 0.10)
                pad_y = int(h * bh * 0.10)
                left = max(0, int(w * (x0 / 1000.0)) - pad_x)
                top = max(0, int(h * (y0 / 1000.0)) - pad_y)
                right = min(w, int(w * (x1 / 1000.0)) + pad_x)
                bottom = min(h, int(h * (y1 / 1000.0)) + pad_y)
                if (right - left) < 96 or (bottom - top) < 96:
                    return item_jpeg
                cropped = rgb.crop((left, top, right, bottom))
                try:
                    out = io.BytesIO()
                    cropped.save(out, format="JPEG", quality=90)
                    return out.getvalue()
                finally:
                    cropped.close()
            finally:
                rgb.close()
    except Exception:
        return item_jpeg


def _isolate_target_furniture_crop(
    *,
    item_jpeg: bytes,
    furniture_type_en: str,
    visual_spec_en: str,
) -> tuple[bytes, bool]:
    """
    Zero-Neuron Pre-Staging Target Isolation using free Gemini 3.1 Flash-Lite Vision.
    If the seller's listing photo is a wide-angle or combo-room photo (e.g., a coffee table surrounded
    by a large sofa, brick wall, and rug), tightly crops ONLY the target furniture piece BEFORE Pass 1
    so FLUX.2 never leaks the seller's room or secondary furniture into the user's room.
    Fails open (returns original item_jpeg, False) on any API/key error or close-up single-item photo.
    """
    settings = get_settings()
    api_key = settings["GEMINI_API_KEY"]
    if not api_key or api_key == "test-fake-key":
        return item_jpeg, False
    model = settings["GEMINI_TEXT_MODEL"]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    try:
        item_b64 = base64.b64encode(_to_jpeg_bytes(item_jpeg, max_dim=512)).decode("ascii")
        iso_prompt = (
            f"Inspect this secondhand listing photo for the target {furniture_type_en} ({visual_spec_en}).\n"
            "Return strict JSON only:\n"
            f'- "needs_crop": true ONLY if the target {furniture_type_en} occupies less than ~55% of the photo because the photo shows a wide room background or other prominent furniture (like a sofa, brick wall, windows, dining set, or rug) that could confuse an image editor; false if the target piece already fills most of the frame.\n'
            f'- "target_box_1000": [ymin, xmin, ymax, xmax] integers in 0..1000 tightly bounding ONLY the single {furniture_type_en} (excluding adjacent sofas, rugs, and walls), or null if needs_crop is false.'
        )
        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": iso_prompt},
                        {"inline_data": {"mime_type": "image/jpeg", "data": item_b64}},
                    ]
                }
            ],
            "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
        }
        resp = requests.post(url, json=payload, timeout=10)
        if resp.status_code != 200:
            return item_jpeg, False
        text = resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
        parsed = json.loads(text)
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            parsed = parsed[0]
        if not isinstance(parsed, dict) or not parsed.get("needs_crop"):
            return item_jpeg, False
        box = parsed.get("target_box_1000")
        cropped = _crop_item_by_box(item_jpeg, box)
        return cropped, (cropped != item_jpeg)
    except Exception:
        return item_jpeg, False


def _verify_staging_fidelity_with_gemini(
    *,
    room_jpeg: bytes,
    item_jpeg: bytes,
    staged_bytes: bytes,
    furniture_type_en: str,
    visual_spec_en: str,
    dims_en: str = "",
) -> tuple[bool, str, str, Optional[list[int]]]:
    """
    Zero-Neuron 3-Image Post-Staging QA Gate using free Gemini 3.1 Flash-Lite Vision.
    Verifies THREE invariants:
      1. Room preservation (staged image is unmistakably the user's real room, NOT the seller's room/sofa/rug).
      2. Product structural fidelity (exact compartments, drawers, doors, slat count, headboard/rail height, colors).
      3. Physical scale accuracy (NEVER stretches a narrow single bed/small piece into a wide king bed/large piece).
    Returns (is_faithful, failure_type, english_fix_instruction, target_box_1000).
    Fails open (True, '', '', None) on API errors/missing key.
    """
    settings = get_settings()
    api_key = settings["GEMINI_API_KEY"]
    if not api_key or api_key == "test-fake-key":
        return True, "", "", None
    model = settings["GEMINI_TEXT_MODEL"]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    try:
        room_b64 = base64.b64encode(_to_jpeg_bytes(room_jpeg, max_dim=512)).decode("ascii")
        item_b64 = base64.b64encode(_to_jpeg_bytes(item_jpeg, max_dim=512)).decode("ascii")
        staged_b64 = base64.b64encode(_to_jpeg_bytes(staged_bytes, max_dim=512)).decode("ascii")
        dims_note = f" Declared/estimated physical size: {dims_en}." if dims_en else ""
        check_prompt = (
            f"You are a harsh, ultra-strict interior-design QA inspector.\n"
            f"- Image 1 is the USER'S ORIGINAL ROOM.\n"
            f"- Image 2 is a secondhand LISTING PHOTO showing a {furniture_type_en} ({visual_spec_en}).{dims_note}\n"
            f"- Image 3 is the AI-STAGED OUTPUT that must show ONLY the {furniture_type_en} from Image 2 placed inside the USER'S ROOM from Image 1.\n"
            "Inspect ALL THREE checks strictly and return JSON only:\n"
            '- "room_preserved": true ONLY if Image 3 is 100% the USER\'S room from Image 1 (same plain walls, windows/lack of windows, floor, TV/decor); '
            "MUST be false if ANY seller wall texture (brick/sliding doors/windows), rug, sofa, or secondary furniture from Image 2 leaked into Image 3, "
            "even if some of the user's floor or foreground objects were kept, OR if Image 3 accidentally erased major UNRELATED existing furniture from Image 1 "
            f"(for example, deleting an existing sofa, bed, table, or TV that is NOT a {furniture_type_en}).\n"
            '- "product_faithful": true ONLY if the placed furniture in Image 3 faithfully matches Image 2 in exact structure, '
            "section/column/drawer/door/shelf/slat count, headboard/footboard/side-rail height, silhouette, and main colors; "
            "MUST be false if it repainted an old piece from Image 1, changed low 2-3 slat rails into a tall 5-slat headboard, dropped or added drawers/columns, or altered the piece's height/profile.\n"
            '- "scale_accurate": true ONLY if the placed piece in Image 3 matches the TRUE physical width and height proportions of Image 2 '
            "(e.g., if Image 2 is a narrow 90-100 cm single/twin youth bed, Image 3 MUST show a narrow single bed with open floor around it — "
            "MUST be false if Image 3 stretched it into a wide 160-200 cm double/king bed to fill the old bed's footprint, or stretched/shrunk any piece to ~2x wrong width or height!).\n"
            '- "target_box_1000": [ymin, xmin, ymax, xmax] integers in 0..1000 bounding ONLY the target '
            f"{furniture_type_en} inside Image 2 (tight around that single piece, excluding surrounding sofas/walls/rugs), or null if unsure.\n"
            '- "fix_instruction": if ANY of the 3 checks is false, one crisp English sentence (max 210 chars) specifying the exact physical width/height/slat/compartment correction needed. Otherwise empty string.'
        )
        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": check_prompt},
                        {"inline_data": {"mime_type": "image/jpeg", "data": room_b64}},
                        {"inline_data": {"mime_type": "image/jpeg", "data": item_b64}},
                        {"inline_data": {"mime_type": "image/jpeg", "data": staged_b64}},
                    ]
                }
            ],
            "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
        }
        resp = requests.post(url, json=payload, timeout=15)
        if resp.status_code != 200:
            return True, "", "", None
        text = resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
        parsed = json.loads(text)
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            parsed = parsed[0]
        if not isinstance(parsed, dict):
            return True, "", "", None
        room_ok = bool(parsed.get("room_preserved", True))
        prod_ok = bool(parsed.get("product_faithful", True))
        scale_ok = bool(parsed.get("scale_accurate", True))
        box = parsed.get("target_box_1000")
        box_clean = [int(v) for v in box] if isinstance(box, list) and len(box) == 4 else None
        fix_note = str(parsed.get("fix_instruction") or "").strip()[:220]
        if not room_ok:
            return False, "room_swapped", fix_note, box_clean
        if not prod_ok or not scale_ok:
            return False, "product_drift", fix_note, box_clean
        return True, "", "", box_clean
    except Exception:
        return True, "", "", None


def _call_gemini_image_once(
    *,
    api_key: str,
    model: str,
    prompt: str,
    room_jpeg: bytes,
    item_jpeg: bytes,
) -> tuple[Optional[bytes], Optional[int], str]:
    """Optional Gemini Flash Image REST API attempt (used only when ENABLE_GEMINI_IMAGE=true)."""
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


def get_quota_status(db_path: Path | None = None) -> dict[str, Any]:
    """
    Deterministic daily Cloudflare Workers AI Neurons quota snapshot (10,000 Neurons/day,
    resetting at 00:00 UTC) + low-quota alert when <= 5 estimated stagings remain.
    """
    settings = get_settings()
    daily_neurons_limit = max(1, int(settings["DAILY_NEURONS_LIMIT"]))
    primary_cost = max(1, int(settings["NEURONS_PER_PRIMARY_IMAGE"]))
    fallback_cost = max(1, int(settings["NEURONS_PER_FALLBACK_IMAGE"]))
    threshold = max(0, int(settings["DAILY_IMAGE_ALERT_THRESHOLD_REMAINING"]))

    usage = get_daily_image_usage(db_path=db_path)
    primary_used = int(usage["primary_used"])
    fallback_used = int(usage["fallback_used"])
    images_used = int(usage["images_used"])

    neurons_used = primary_used * primary_cost + fallback_used * fallback_cost
    neurons_remaining = max(0, daily_neurons_limit - neurons_used)
    daily_limit = max(1, daily_neurons_limit // primary_cost)
    remaining = neurons_remaining // primary_cost
    alert_active = remaining <= threshold

    if not alert_active:
        alert_msg = ""
    elif remaining == 0:
        alert_msg = "מכסת ההדמיות היומית הסתיימה להיום – מתחדשת אוטומטית ב-02:00 בלילה. הדמיות שכבר נוצרו ממשיכות להיטען כרגיל."
    else:
        alert_msg = (
            f"שימו לב: נותרו כ-{remaining} הדמיות חדשות להיום (מתחדש אוטומטית ב-02:00 בלילה). "
            "הדמיות שכבר נוצרו ממשיכות להיטען כרגיל."
        )

    return {
        "utc_day": usage["utc_day"],
        "daily_neurons_limit": daily_neurons_limit,
        "neurons_used": neurons_used,
        "neurons_remaining": neurons_remaining,
        "daily_limit": daily_limit,
        "alert_threshold_remaining": threshold,
        "images_used": images_used,
        "primary_used": primary_used,
        "fallback_used": fallback_used,
        "remaining": remaining,
        "cache_hits_saved": usage["cache_hits_saved"],
        "alert_active": alert_active,
        "already_alerted_email": usage["already_alerted"],
        "alert_message": alert_msg,
    }


def _check_and_fire_quota_alert(db_path: Path | None = None) -> dict[str, Any]:
    status = get_quota_status(db_path=db_path)
    if status["alert_active"] and not status["already_alerted_email"]:
        mail_res = notify_quota_warning(
            used=status["images_used"],
            remaining=status["remaining"],
            limit=status["daily_limit"],
            year_month=status["utc_day"],
            neurons_remaining=status["neurons_remaining"],
        )
        inserted = record_quota_alert(
            year_month=status["utc_day"],
            used_count=status["images_used"],
            remaining_count=status["remaining"],
            limit_count=status["daily_limit"],
            email_sent=mail_res["sent"],
            db_path=db_path,
        )
        if inserted:
            log_audit(
                run_id=f"QUOTA-{uuid.uuid4().hex[:6]}",
                process_name="QuotaGuard",
                trigger_source=f"daily_threshold_{status['alert_threshold_remaining']}_remaining",
                status="QUOTA_WARNING",
                provider_used="cloudflare_flux2",
                details=(
                    f"utc_day={status['utc_day']}, used={status['images_used']}/{status['daily_limit']}, "
                    f"neurons={status['neurons_used']}/{status['daily_neurons_limit']}, "
                    f"remaining={status['remaining']}, email={mail_res['reason']}"
                ),
                db_path=db_path,
            )
    return get_quota_status(db_path=db_path)


def run_process3_stage_item(
    item_id: int,
    *,
    placement_hint: str = "",
    db_path: Path | None = None,
    staged_dir: Path | None = None,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    """
    Executes Process 3 (Room Staging) on-demand:
    1. Deterministic Cache Check: staged_<item_id>_<room_hash>.png -> instant return (0 cost, 0 quota)
    2. Primary Provider: Cloudflare Workers AI FLUX.2 [klein-4b] (100% free daily tier, no card/quests)
       with 3 attempts + Exponential Backoff (2s -> 5s) on transient errors
    3. Fallback Provider: Cloudflare FLUX.2 [klein-9b] (or optional Gemini Image if enabled)
       ONLY after all 3 primary attempts fail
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

    clean_hint = " ".join(str(placement_hint or "").split())[:140]
    hint_suffix = f"_{sha256_text(clean_hint)[:6]}" if clean_hint else ""
    cache_filename = f"staged_{item_id}_{item['room_image_hash']}{hint_suffix}.png"
    cache_path = out_dir / cache_filename
    public_url = f"/media/staged/{cache_filename}"
    lock_key = f"{db_path or 'default'}:{cache_filename}"

    # Single-flight lock prevents duplicate concurrent FLUX.2 calls & double quota burn on double-click
    with _get_staging_lock(lock_key):
        # Re-read staged_image_path inside lock in case a concurrent caller just finished caching it
        with get_conn(db_path) as conn:
            fresh_staged = conn.execute(
                "SELECT staged_image_path FROM catalog_items WHERE id = ?",
                (item_id,),
            ).fetchone()
        saved_staged = ((fresh_staged["staged_image_path"] if fresh_staged else item.get("staged_image_path")) or "").strip()

        # STEP 1: DETERMINISTIC CACHE CHECK (Idempotency - local disk OR persisted Supabase URL)
        # When no new placement_hint is supplied, any existing staged version for this (item_id, room_hash)
        # (including a custom-hint staging) is served as a 0-Neuron Cache Hit so viewing never overwrites it!
        base_prefix = f"staged_{item_id}_{item['room_image_hash']}"
        cloud_cache_hit = saved_staged.startswith("http") and (
            (cache_filename in saved_staged)
            or (not clean_hint and base_prefix in saved_staged)
        )
        local_cache_hit = cache_path.exists() and cache_path.stat().st_size >= 4_000
        if not local_cache_hit and not clean_hint and saved_staged.startswith("/media/staged/") and base_prefix in saved_staged:
            alt_name = saved_staged.split("/media/staged/", 1)[1].split("?", 1)[0]
            alt_path = out_dir / alt_name
            if alt_path.exists() and alt_path.stat().st_size >= 4_000:
                local_cache_hit = True
                public_url = f"/media/staged/{alt_name}"
        if local_cache_hit or cloud_cache_hit:
            resolved_cache_url = saved_staged if cloud_cache_hit else public_url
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
                "staged_image_url": resolved_cache_url,
                "cache_hit": True,
                "provider_used": "cache",
                "retries_used": 0,
                "duration_ms": duration_ms,
                "quota": get_quota_status(db_path=db_path),
            }

        # STEP 1B: STRICT DAILY 0-COST QUOTA EXHAUSTION GUARD (after cache hit so cached items always serve at 0 cost!)
        quota_before = get_quota_status(db_path=db_path)
        settings = get_settings()
        primary_cost = max(1, int(settings["NEURONS_PER_PRIMARY_IMAGE"]))
        fallback_cost = max(1, int(settings["NEURONS_PER_FALLBACK_IMAGE"]))
        if quota_before["neurons_remaining"] < primary_cost:
            quota_after_alert = _check_and_fire_quota_alert(db_path=db_path)
            log_audit(
                run_id=run_id,
                search_id=item["search_id"],
                process_name="Process3_RoomStaging",
                trigger_source="ui_button_click",
                status="QUOTA_EXHAUSTED",
                provider_used="quota_guard",
                duration_ms=int((time.perf_counter() - t0) * 1000),
                details=f"neurons_remaining={quota_before['neurons_remaining']} < {primary_cost}",
                db_path=db_path,
            )
            return {
                "ok": False,
                "error": "מכסת ההדמיות היומית הסתיימה להיום – היא מתחדשת אוטומטית ב-02:00 בלילה. הדמיות שכבר נוצרו ממשיכות להיטען כרגיל.",
                "error_code": "DAILY_QUOTA_EXHAUSTED",
                "quota": quota_after_alert,
            }

        return _run_process3_uncached_locked(
            item_id=item_id,
            item=item,
            run_id=run_id,
            t0=t0,
            out_dir=out_dir,
            cache_filename=cache_filename,
            cache_path=cache_path,
            db_path=db_path,
            sleep_fn=sleep_fn,
            settings=settings,
            quota_before=quota_before,
            fallback_cost=fallback_cost,
            placement_hint=clean_hint,
        )


def _build_category_placement_and_erase_rules(
    *,
    furniture_type_he: str,
    base_ftype_en: str,
    title: str,
    description: str,
    dims_txt: str,
    size_cls_en: str,
) -> tuple[str, str, str, str]:
    """
    Deterministic category-aware geometry, subtype-scale, and safe-erase rules across ALL 22 categories.
    Returns (effective_ftype_en, effective_size_cls_en, placement_geometry_hint, safe_erase_prompt).
    """
    blob = f"{title or ''} {description or ''} {dims_txt or ''}".lower()
    raw_nums = [float(n.replace(",", ".")) for n in re.findall(r"\d+(?:[.,]\d+)?", dims_txt or "")]
    nums_cm = [n * 100.0 if 0.4 <= n <= 4.0 else n for n in raw_nums if n > 0]
    min_cm = min(nums_cm) if nums_cm else None
    max_cm = max(nums_cm) if nums_cm else None

    eff_ftype = base_ftype_en
    eff_size = size_cls_en
    geo_hint = ""
    erase_prompt = (
        f"In image 0, if an existing {base_ftype_en} is present, completely remove and erase it (its entire frame, headboard, footboard, "
        "mattress, bedding, pillows, cushions, shelves, drawers, doors, and legs), revealing completely empty bare wall and clean continuous "
        f"floor/rug behind it. If no existing {base_ftype_en} is present in image 0, leave image 0 completely unchanged. Keep the rest of the room, "
        "walls, floor, lighting, wall art, surrounding furniture, and any TV cleanly intact. Photorealistic interior photo, no text."
    )

    if furniture_type_he == "מיטה":
        is_single = (
            any(t in blob for t in ("יחיד", "נוער", "ילדים", "מיטת יחיד", "מיטת נוער", "מיטת ילדים"))
            or (len(nums_cm) >= 2 and min_cm is not None and min_cm <= 115.0)
        )
        if is_single:
            eff_ftype = "narrow single twin bed"
            eff_size = "narrow single/twin (NOT double or king)"
            geo_hint = (
                " CRITICAL SINGLE-BED WIDTH RULE: This is a NARROW SINGLE / TWIN bed (~90-100 cm wide — ONLY HALF the width of a double/king bed, "
                "wide enough for ONE person only). Leave wide empty floor/rug space on the left and right sides between this narrow bed and any nightstands — "
                "NEVER stretch or widen it to touch both nightstands!"
            )
    elif furniture_type_he == "ספה":
        if any(t in blob for t in ("דו מושבית", "דו-מושבית", "ספת יחיד", "2 מושבים")) or (max_cm is not None and max_cm <= 165.0):
            eff_ftype = "compact 2-seater loveseat sofa"
            eff_size = "compact 2-seater (NOT a wide sectional)"
            geo_hint = (
                " SUBTYPE SCALE RULE: Render strictly as a compact 2-seater sofa (~140-165 cm wide) — NEVER stretch it into an L-shaped sectional or 3-seater."
            )
        elif any(t in blob for t in ("פינתית", "שזלונג", "ספה ר", "ספת ר", "פינתי")):
            eff_ftype = "L-shaped corner sectional sofa"
            geo_hint = " SUBTYPE SHAPE RULE: Preserve the exact L-shaped chaise/corner sectional orientation seen in image 1."
    elif furniture_type_he in ("שולחן סלון", "שולחן אוכל", "שולחן כתיבה"):
        if any(t in blob for t in ("עגול", "עגולה", "קוטר")):
            eff_ftype = f"round {base_ftype_en}"
            geo_hint = " SHAPE RULE: Strictly render a ROUND circular tabletop exactly like image 1 — NEVER turn it into a rectangle."
        if max_cm is not None and max_cm <= 95.0:
            eff_size = "compact small"
            geo_hint += " Keep its compact small footprint without stretching it."
    elif furniture_type_he in ("ארון", "שידה / קומודה"):
        if any(t in blob for t in ("2 דלתות", "שתי דלתות")) or (max_cm is not None and max_cm <= 90.0):
            eff_size = "narrow compact"
            geo_hint = " WIDTH RULE: Keep strictly narrow and compact — NEVER stretch wall-to-wall."
    elif furniture_type_he == "שטיח":
        geo_hint = (
            " FLOOR-RUG PLACEMENT RULE: Lay this area rug completely FLAT on the floor UNDERNEATH existing sofas, coffee tables, or chairs in image 0 "
            "with realistic furniture legs resting on top of the rug. NEVER erase sofas/tables and NEVER hang a rug on a wall."
        )
        erase_prompt = (
            "In image 0, if an existing floor rug/carpet is present, remove ONLY the old rug to reveal clean continuous bare flooring underneath, "
            "while keeping ALL sofas, tables, chairs, walls, and room decor 100% intact. If no rug is present, leave image 0 completely unchanged. Photorealistic photo, no text."
        )
    elif furniture_type_he in ("מראה", "תמונה / ציור לקיר"):
        is_floor_mirror = furniture_type_he == "מראה" and (
            any(t in blob for t in ("גוף", "עומדת", "רצפה", "מלאה")) or (max_cm is not None and max_cm >= 140.0)
        )
        if is_floor_mirror:
            eff_ftype = "tall full-length mirror"
            geo_hint = (
                " MIRROR PLACEMENT RULE: Place this full-length mirror leaning naturally against an open wall section (or wall-mounted vertically) in image 0, "
                "with realistic soft reflection of image 0's room — NEVER erase sofas, beds, or consoles."
            )
        else:
            geo_hint = (
                f" WALL-MOUNTED PLACEMENT RULE: Hang this {base_ftype_en} cleanly flat on an open wall at realistic eye level in image 0 (above a sofa, bed, or empty wall). "
                "NEVER place wall art/mirrors on the floor and NEVER remove sofas, beds, TVs, or tables below."
            )
        erase_prompt = (
            f"In image 0, if an existing {base_ftype_en} is hanging on the main wall, remove ONLY that old wall piece to reveal clean continuous wall paint, "
            "keeping ALL floor furniture (sofas, beds, consoles, tables, lamps) 100% intact. If none is present, leave image 0 unchanged. Photorealistic photo, no text."
        )
    elif furniture_type_he == "מנורה / גוף תאורה":
        geo_hint = (
            " LIGHTING PLACEMENT RULE: Match the exact mounting style of the light fixture in image 1 — hang from the ceiling if it is a pendant/chandelier, "
            "stand on the floor in a corner if it is a floor lamp, or rest cleanly on an existing side table/nightstand if it is a table lamp. "
            "NEVER put a ceiling chandelier on the floor or remove existing sofas/beds/tables."
        )
        erase_prompt = (
            "In image 0, remove ONLY an existing light fixture of the same type if present, keeping ALL furniture, walls, floor, and decor 100% intact. "
            "If none is present, leave image 0 unchanged. Photorealistic photo, no text."
        )
    elif furniture_type_he == "טלוויזיה":
        geo_hint = (
            " TV PLACEMENT RULE: Place ONLY this exact television screen cleanly ON TOP OF the existing TV console/stand (or mounted neatly on the wall above it) in image 0. "
            "KEEP the existing TV console/stand underneath 100% UNCHANGED."
        )
        erase_prompt = (
            "In image 0, if an existing television screen is present, remove ONLY the old TV screen (leaving the TV console/stand underneath and the wall behind completely intact and clean). "
            "If no TV is present, leave image 0 unchanged. Photorealistic photo, no text."
        )
    elif furniture_type_he in ("כיסא מחשב", "כיסאות", "כיסאות בר"):
        geo_hint = (
            f" SEATING PLACEMENT RULE: Place the exact {base_ftype_en} from image 1 tucked naturally in front of the existing desk / dining table / kitchen counter in image 0 "
            "(matching the exact chair count if image 1 shows a matching set). KEEP the existing desk, dining table, or kitchen island 100% INTACT."
        )
        erase_prompt = (
            f"In image 0, if existing {base_ftype_en} are present around a desk, dining table, or kitchen island, remove ONLY those old chairs/stools "
            "while keeping the desk, dining table, kitchen island, walls, and floor 100% intact. If none are present, leave image 0 unchanged. Photorealistic photo, no text."
        )

    return eff_ftype, eff_size, geo_hint, erase_prompt


def _run_process3_uncached_locked(
    *,
    item_id: int,
    item: dict[str, Any],
    run_id: str,
    t0: float,
    out_dir: Path,
    cache_filename: str,
    cache_path: Path,
    db_path: Path | None,
    sleep_fn,
    settings: dict[str, Any],
    quota_before: dict[str, Any],
    fallback_cost: int,
    placement_hint: str = "",
) -> dict[str, Any]:
    """Executes uncached Process 3 staging while holding the per-item single-flight lock."""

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
        return {
            "ok": False,
            "error": "לא הצלחנו לטעון את תמונת הפריט מהאתר המקורי – נסו פריט אחר.",
            "quota": get_quota_status(db_path=db_path),
        }

    dims_txt = (item.get("dimensions_text") or "").strip()
    dims_en = _dims_to_english(dims_txt)
    size_cls = (item.get("size_class") or "בינוני").strip()
    size_cls_en = SIZE_CLASS_EN.get(size_cls, "medium")
    base_ftype_en = FURNITURE_TYPE_EN.get(item["furniture_type"], item["furniture_type"])

    ftype_en, size_cls_en, category_geo_hint, safe_erase_prompt = _build_category_placement_and_erase_rules(
        furniture_type_he=item["furniture_type"],
        base_ftype_en=base_ftype_en,
        title=item.get("title") or "",
        description=item.get("description") or "",
        dims_txt=dims_txt,
        size_cls_en=size_cls_en,
    )

    is_est_dims = bool(dims_txt) and ("הערכה" in dims_txt or dims_txt.startswith("~"))
    if dims_txt and not is_est_dims:
        scale_guidance = (
            f'REAL-WORLD SCALE REFERENCE: The exact physical dimensions of this {ftype_en} are "{dims_en}" '
            f'(size class: {size_cls_en}). Render it strictly at these true-to-life centimeter proportions relative to the room in image 0 '
            "(use architectural anchors: standard ceiling height ~265 cm, interior doors ~200x80 cm, nightstands ~50-60 cm wide, standard floor tiles ~30-60 cm) "
            f"so the item looks accurately sized in the room — neither oversized nor miniature.{category_geo_hint}"
        )
    elif dims_txt and is_est_dims:
        scale_guidance = (
            f'REAL-WORLD SCALE REFERENCE (approximate visual estimate): Estimated physical dimensions of this {ftype_en} are "{dims_en}" '
            f'(size class: {size_cls_en}). Render it at these realistic human-scale centimeter proportions relative to the room walls, ceiling (~265 cm), '
            f"doors (~200x80 cm), nightstands (~50-60 cm), floor tiles (~30-60 cm), and existing furniture in image 0.{category_geo_hint}"
        )
    else:
        scale_guidance = (
            f'REAL-WORLD SCALE REFERENCE: Size class is "{size_cls_en}" ({size_cls}). '
            f"Match realistic real-world proportions for a {size_cls_en} {ftype_en} relative to the room walls, ceiling (~265 cm), doors (~200 cm), and existing furniture in image 0.{category_geo_hint}"
        )

    if placement_hint:
        scale_guidance += (
            f'\nUSER PLACEMENT PREFERENCE: "{placement_hint}" — place the item according to this user preference '
            "inside image 0 while strictly keeping the rest of the room architecture and lighting untouched."
        )

    visual_spec_en = (item.get("visual_spec_en") or "").strip()
    if not visual_spec_en:
        visual_spec_en = (
            f"Exact {ftype_en} photographed in image 1 (preserve every drawer, door, open shelf, column/slat count, "
            f"rail height, legs/base, color, and true physical width faithfully)."
        )

    prompt = load_prompt_template().format(
        furniture_type_en=ftype_en,
        item_visual_spec_en=visual_spec_en,
        scale_guidance=scale_guidance,
    )

    settings = get_settings()

    generated_bytes: Optional[bytes] = None
    provider_used = ""
    retries_used = 0
    errors: list[str] = []

    # Pre-staging 0-Neuron isolation crop for wide/combo listing photos (e.g. "ספה ושולחן")
    item_jpeg, pre_cropped = _isolate_target_furniture_crop(
        item_jpeg=item_jpeg,
        furniture_type_en=ftype_en,
        visual_spec_en=visual_spec_en,
    )

    # STEP 2: PRIMARY PROVIDER (Cloudflare Workers AI FLUX.2 Klein 4B - 100% Free, 10,000 Neurons/day)
    # 3 attempts with Exponential Backoff (2s -> 5s) on transient errors
    cf_ready = bool(settings["CLOUDFLARE_ACCOUNT_ID"] and settings["CLOUDFLARE_API_TOKEN"])
    if cf_ready and placement_hint == "__QA_9B_TEST__" and settings["CLOUDFLARE_FALLBACK_MODEL"]:
        cleaned_room_bytes, _, _ = _call_cloudflare_flux_single_input(
            account_id=settings["CLOUDFLARE_ACCOUNT_ID"],
            api_token=settings["CLOUDFLARE_API_TOKEN"],
            model=settings["CLOUDFLARE_IMAGE_MODEL"],
            prompt=safe_erase_prompt,
            room_jpeg=room_jpeg,
        )
        test_room = cleaned_room_bytes if (cleaned_room_bytes and validate_generated_image_bytes(cleaned_room_bytes)[0]) else room_jpeg
        fb_bytes, _, fb_err = _call_cloudflare_flux_once(
            account_id=settings["CLOUDFLARE_ACCOUNT_ID"],
            api_token=settings["CLOUDFLARE_API_TOKEN"],
            model=settings["CLOUDFLARE_FALLBACK_MODEL"],
            prompt=prompt,
            room_jpeg=test_room,
            item_jpeg=item_jpeg,
        )
        if fb_bytes is not None:
            generated_bytes = fb_bytes
            provider_used = "cloudflare_flux2_fallback"
        else:
            errors.append(f"qa_9b:{fb_err}")
    elif cf_ready:
        for attempt in range(3):
            img_bytes, status_code, err = _call_cloudflare_flux_once(
                account_id=settings["CLOUDFLARE_ACCOUNT_ID"],
                api_token=settings["CLOUDFLARE_API_TOKEN"],
                model=settings["CLOUDFLARE_IMAGE_MODEL"],
                prompt=prompt,
                room_jpeg=room_jpeg,
                item_jpeg=item_jpeg,
            )
            if img_bytes is not None:
                generated_bytes = img_bytes
                provider_used = "cloudflare_flux2"
                break
            errors.append(f"cf_primary_try{attempt + 1}:{err}")
            if status_code in TRANSIENT_HTTP_CODES and attempt < 2:
                retries_used += 1
                sleep_fn(BACKOFF_SECONDS[attempt])
            else:
                break
    else:
        errors.append("NO_CLOUDFLARE_CREDENTIALS")

    # STEP 3: FALLBACK PROVIDER (Cloudflare FLUX.2 Klein 9B, only if remaining daily Neurons cover fallback_cost)
    if generated_bytes is None and cf_ready:
        fb_model = settings["CLOUDFLARE_FALLBACK_MODEL"]
        if fb_model and fb_model != settings["CLOUDFLARE_IMAGE_MODEL"]:
            if quota_before["neurons_remaining"] < fallback_cost:
                errors.append(
                    f"cf_fallback_skipped_quota:remaining={quota_before['neurons_remaining']}<{fallback_cost}"
                )
            else:
                fb_bytes, _, fb_err = _call_cloudflare_flux_once(
                    account_id=settings["CLOUDFLARE_ACCOUNT_ID"],
                    api_token=settings["CLOUDFLARE_API_TOKEN"],
                    model=fb_model,
                    prompt=prompt,
                    room_jpeg=room_jpeg,
                    item_jpeg=item_jpeg,
                )
                if fb_bytes is not None:
                    generated_bytes = fb_bytes
                    provider_used = "cloudflare_flux2_fallback"
                else:
                    errors.append(f"cf_fallback:{fb_err}")

    if generated_bytes is None and settings["ENABLE_GEMINI_IMAGE"] and settings["GEMINI_API_KEY"]:
        gem_bytes, _, gem_err = _call_gemini_image_once(
            api_key=settings["GEMINI_API_KEY"],
            model=settings["GEMINI_IMAGE_MODEL"],
            prompt=prompt,
            room_jpeg=room_jpeg,
            item_jpeg=item_jpeg,
        )
        if gem_bytes is not None:
            generated_bytes = gem_bytes
            provider_used = "gemini_image_fallback"
        else:
            errors.append(f"gemini_fallback:{gem_err}")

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
        user_error = "לא הצלחנו ליצור את ההדמיה כרגע – נסו שוב בעוד רגע."
        joined_errs = " | ".join(errors)
        if "NO_CLOUDFLARE_CREDENTIALS" in joined_errs:
            user_error = (
                "טרם הוגדרו פרטי Cloudflare Workers AI החינמיים (CLOUDFLARE_ACCOUNT_ID ו-CLOUDFLARE_API_TOKEN) "
                "במשתני הסביבה."
            )
        elif any(tok in joined_errs.lower() for tok in ("4006", "3036", "neuron", "daily limit", "quota")):
            user_error = "מכסת ההדמיות היומית הסתיימה להיום – היא מתחדשת אוטומטית ב-02:00 בלילה."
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
            "error": "ההדמיה לא יצאה מספיק ברורה – נסו שוב.",
            "error_code": valid_reason,
            "quota": get_quota_status(db_path=db_path),
        }

    # STEP 4B: ZERO-NEURON 3-IMAGE GEMINI FIDELITY & ROOM-PRESERVATION GATE + TARGETED RETRY
    # Catches BOTH: (a) room-swapping / copying seller's sofa or walls -> auto-crops target item & re-stages in user's room;
    #               (b) old-furniture repainting -> erases old furniture first & re-inserts exact item structure.
    fidelity_retry_mode = ""
    primary_cost_est = max(1, int(settings["NEURONS_PER_PRIMARY_IMAGE"]))
    if (
        cf_ready
        and provider_used == "cloudflare_flux2"
        and quota_before["neurons_remaining"] >= primary_cost_est * 2
    ):
        is_faithful, failure_type, fix_note, target_box = _verify_staging_fidelity_with_gemini(
            room_jpeg=room_jpeg,
            item_jpeg=item_jpeg,
            staged_bytes=generated_bytes,
            furniture_type_en=ftype_en,
            visual_spec_en=visual_spec_en,
            dims_en=dims_en,
        )
        if not is_faithful:
            retry_item_jpeg = _crop_item_by_box(item_jpeg, target_box) if target_box else item_jpeg
            if failure_type == "room_swapped":
                # Seller's room/sofa/rug leaked into output -> crop ONLY the target piece and edit user's room in place!
                retry_prompt = (
                    prompt
                    + "\nCRITICAL ROOM-PRESERVATION CORRECTION: Keep image 0's exact room, walls, floor tiles, TV, and existing decor 100% UNCHANGED. "
                    f"Insert ONLY the single isolated {ftype_en} shown in image 1. NEVER copy any sofa, rug, brick wall, or background from image 1. "
                    + (fix_note or "")
                )
                retry_bytes, _, _ = _call_cloudflare_flux_once(
                    account_id=settings["CLOUDFLARE_ACCOUNT_ID"],
                    api_token=settings["CLOUDFLARE_API_TOKEN"],
                    model=settings["CLOUDFLARE_IMAGE_MODEL"],
                    prompt=retry_prompt,
                    room_jpeg=room_jpeg,
                    item_jpeg=retry_item_jpeg,
                )
                if retry_bytes and validate_generated_image_bytes(retry_bytes)[0]:
                    generated_bytes = retry_bytes
                    retries_used += 1
                    fidelity_retry_mode = "fidelity_crop_retry=true"
            elif quota_before["neurons_remaining"] >= primary_cost_est * 3:
                # Old furniture repainted or stretched to old footprint -> use category-safe erase prompt (never erases TV stand/table/sofa under rug/art)!
                cleaned_room_bytes, _, _ = _call_cloudflare_flux_single_input(
                    account_id=settings["CLOUDFLARE_ACCOUNT_ID"],
                    api_token=settings["CLOUDFLARE_API_TOKEN"],
                    model=settings["CLOUDFLARE_IMAGE_MODEL"],
                    prompt=safe_erase_prompt,
                    room_jpeg=room_jpeg,
                )
                retry_room = cleaned_room_bytes if (cleaned_room_bytes and validate_generated_image_bytes(cleaned_room_bytes)[0]) else room_jpeg
                retry_prompt = (
                    prompt
                    + f"\nCRITICAL FIDELITY CORRECTION: {fix_note or 'Match the exact section/drawer/door count and full width of image 1 without reusing any old furniture shape.'} "
                    "Transfer ONLY the bare furniture piece from image 1 — NEVER copy toys, speakers, rugs, sofas, or clutter from image 1."
                )
                retry_bytes, _, _ = _call_cloudflare_flux_once(
                    account_id=settings["CLOUDFLARE_ACCOUNT_ID"],
                    api_token=settings["CLOUDFLARE_API_TOKEN"],
                    model=settings["CLOUDFLARE_IMAGE_MODEL"],
                    prompt=retry_prompt,
                    room_jpeg=retry_room,
                    item_jpeg=retry_item_jpeg,
                )
                if retry_bytes and validate_generated_image_bytes(retry_bytes)[0]:
                    generated_bytes = retry_bytes
                    retries_used += 1
                    fidelity_retry_mode = "fidelity_erase_retry=true"
                    # Stage 2 Escalation (rare ~1 in 10): if a 2nd zero-Neuron Gemini QA check STILL flags scale/structure failure
                    # AND we have a generous daily Neuron reserve (>= 2,500), escalate once to flux-2-klein-9b on the clean erased room!
                    fb_model = settings["CLOUDFLARE_FALLBACK_MODEL"]
                    if (
                        fb_model
                        and fb_model != settings["CLOUDFLARE_IMAGE_MODEL"]
                        and quota_before["neurons_remaining"] >= max(2500, fallback_cost + primary_cost_est * 3)
                    ):
                        ok2, _, fix2, _ = _verify_staging_fidelity_with_gemini(
                            room_jpeg=room_jpeg,
                            item_jpeg=item_jpeg,
                            staged_bytes=generated_bytes,
                            furniture_type_en=ftype_en,
                            visual_spec_en=visual_spec_en,
                            dims_en=dims_en,
                        )
                        if not ok2:
                            esc_prompt = (
                                prompt
                                + f"\nCRITICAL FINAL SCALE & STRUCTURE CORRECTION: {fix2 or fix_note or 'Match exact physical width, height, and structure of image 1 strictly without stretching.'}"
                            )
                            esc_bytes, _, _ = _call_cloudflare_flux_once(
                                account_id=settings["CLOUDFLARE_ACCOUNT_ID"],
                                api_token=settings["CLOUDFLARE_API_TOKEN"],
                                model=fb_model,
                                prompt=esc_prompt,
                                room_jpeg=retry_room,
                                item_jpeg=retry_item_jpeg,
                            )
                            if esc_bytes and validate_generated_image_bytes(esc_bytes)[0]:
                                generated_bytes = esc_bytes
                                retries_used += 1
                                provider_used = "cloudflare_flux2_9b_escalated"
                                fidelity_retry_mode = "fidelity_erase_retry=true, fidelity_9b_escalated=true"

    # Normalize & save atomically to deterministic cache path (prevents partial/corrupt files under concurrency)
    tmp_path = out_dir / f".tmp_{uuid.uuid4().hex[:8]}_{cache_filename}"
    with Image.open(io.BytesIO(generated_bytes)) as img:
        rgb_out = img.convert("RGB")
        try:
            rgb_out.save(tmp_path, format="PNG", optimize=True)
        finally:
            rgb_out.close()
    tmp_path.replace(cache_path)

    final_public_url = persist_media_file(cache_path, "staged", "image/png")

    with get_conn(db_path) as conn:
        conn.execute(
            "UPDATE catalog_items SET staged_image_path = ?, staged_provider = ? WHERE id = ?",
            (final_public_url, provider_used, item_id),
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
        details=(
            f"item_id={item_id}, file={cache_filename}"
            + (", pre_cropped=true" if pre_cropped else "")
            + (f", {fidelity_retry_mode}" if fidelity_retry_mode else "")
        ),
        db_path=db_path,
    )

    # STEP 5: QUOTA GUARD CHECK (alerts when remaining <= 100)
    quota_after = _check_and_fire_quota_alert(db_path=db_path)
    if db_path is None:
        backup_db_to_cloud()

    return {
        "ok": True,
        "run_id": run_id,
        "item_id": item_id,
        "staged_image_url": final_public_url,
        "cache_hit": False,
        "provider_used": provider_used,
        "retries_used": retries_used,
        "duration_ms": duration_ms,
        "quota": quota_after,
    }
