from __future__ import annotations

import csv
import hmac
import io
import ipaddress
import json
import re
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional, Union
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from fastapi import BackgroundTasks, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps
from pydantic import BaseModel, Field, ValidationError

Image.MAX_IMAGE_PIXELS = 50_000_000

from app.agora_lamesira_scanner import run_local_live_scan, run_local_live_scan_with_diagnostics
from app.cities import UI_CITIES, calculate_fit_score_breakdown, normalize_city
from app.cloud_persistence import backup_db_to_cloud, persist_media_file
from app.config import (
    BASE_DIR,
    FURNITURE_TYPES,
    STAGED_DIR,
    UPLOADS_DIR,
    get_settings,
)
from app.db import (
    add_quarantine,
    get_conn,
    init_db,
    log_audit,
    sha256_bytes,
    utc_now_iso,
)
from app.process2_enricher import (
    RawMatchInput,
    RawMatchesWebhookPayload,
    extract_structured_specs,
    has_verified_dimensions,
    run_process2_enrich,
)
from app.process3_stager import get_quota_status, run_process3_stage_item

init_db()

app = FastAPI(
    title="SecondHand RoomFit – FurnitureHub Part B",
    description="מערכת מידע משולבת לאיתור רהיטי יד שנייה, אימות דטרמיניסטי, ניקוד והדמיה בחלל האמיתי",
    version="1.0.0",
)

STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.mount("/media/uploads", StaticFiles(directory=str(UPLOADS_DIR)), name="uploads")
app.mount("/media/staged", StaticFiles(directory=str(STAGED_DIR)), name="staged")


MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB deterministic cap (accommodates 48MP mobile cameras before downscaling)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Prevents raw server crashes / stacktraces; logs cleanly and returns safe Hebrew JSON."""
    log_audit(
        run_id=f"ERR-{uuid.uuid4().hex[:6]}",
        process_name="ServerGuard",
        trigger_source=str(request.url.path),
        status="ERROR",
        details=f"{type(exc).__name__}: {exc}"[:400],
    )
    return JSONResponse(
        status_code=500,
        content={"ok": False, "detail": "אירעה תקלה זמנית – נסו שוב בעוד רגע."},
    )


def _public_media_url(path_or_url: str, base_url: str) -> str:
    s = (path_or_url or "").strip()
    if not s:
        return ""
    if s.startswith(("http://", "https://")):
        return s
    return f"{base_url.rstrip('/')}{s}"


class StageItemRequest(BaseModel):
    item_id: int
    placement_hint: str = Field(default="", max_length=140)


class FetchImageUrlRequest(BaseModel):
    url: str


def _assert_safe_public_url(raw_url: str) -> str:
    """SSRF guard: allows only http/https URLs resolving strictly to public internet IPs."""
    url = (raw_url or "").strip()
    if "\\" in url:
        raise HTTPException(status_code=400, detail="כתובת התמונה אינה תקינה.")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="כתובת התמונה אינה תקינה.")
    host = parsed.hostname.lower().rstrip(".")
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(".local"):
        raise HTTPException(status_code=400, detail="לא ניתן לטעון תמונה מכתובת פנימית.")
    # Direct IP-literal check before DNS lookup (blocks private/link-local/metadata IPs immediately)
    try:
        lit_ip = ipaddress.ip_address(host)
        if (
            lit_ip.is_private
            or lit_ip.is_loopback
            or lit_ip.is_link_local
            or lit_ip.is_multicast
            or lit_ip.is_reserved
            or lit_ip.is_unspecified
        ):
            raise HTTPException(status_code=400, detail="לא ניתן לטעון תמונה מכתובת פנימית.")
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="לא ניתן להגיע לכתובת התמונה.") from exc
    if not infos:
        raise HTTPException(status_code=400, detail="לא ניתן להגיע לכתובת התמונה.")
    for _, _, _, _, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise HTTPException(status_code=400, detail="לא ניתן לטעון תמונה מכתובת פנימית.")
    return url


def _unwrap_image_redirect_url(raw_url: str) -> str:
    """Unwraps Google Images /imgres?imgurl=... redirect links directly to the actual image URL."""
    url = (raw_url or "").strip()
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if "google." in host and parsed.path.rstrip("/") == "/imgres":
            qs = parse_qs(parsed.query)
            if qs.get("imgurl"):
                return qs["imgurl"][0].strip()
    except Exception:
        pass
    return url


@app.post("/api/fetch-image-url")
def fetch_image_from_url(req: FetchImageUrlRequest) -> Response:
    """
    SSRF-safe image fetcher enabling drag-from-browser & paste-image-URL directly into dropzones.
    Validates public IP, size <= 15MB, real Pillow image + EXIF transpose, and returns clean JPEG.
    """
    url = _assert_safe_public_url(_unwrap_image_redirect_url(req.url))
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        ),
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    try:
        # Strict hop-by-hop SSRF-safe redirect loop: validates EVERY redirect target BEFORE connecting!
        current_url = url
        resp = None
        for _ in range(5):
            _assert_safe_public_url(current_url)
            r = requests.get(current_url, headers=headers, timeout=12, stream=True, allow_redirects=False)
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                loc = r.headers["Location"].strip()
                r.close()
                current_url = urljoin(current_url, loc)
                continue
            resp = r
            break
        if resp is None:
            raise HTTPException(status_code=400, detail="כתובת התמונה כוללת יותר מדי הפניות.")
        try:
            if resp.status_code != 200:
                raise HTTPException(
                    status_code=400,
                    detail="האתר חסם הורדה ישירה – לחצו ימני על התמונה -> העתק תמונה -> והדביקו כאן (Ctrl+V).",
                )
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=400, detail="גודל התמונה חורג מהמותר (מקסימום 15MB).")
            raw = bytes(buf)
        finally:
            resp.close()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail="לא הצלחנו לטעון את התמונה מהקישור – נסו 'העתק תמונה' והדבקה (Ctrl+V).",
        ) from exc

    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
        with Image.open(io.BytesIO(raw)) as img:
            fixed = ImageOps.exif_transpose(img).convert("RGB")
            try:
                fixed.thumbnail((1600, 1600))
                out = io.BytesIO()
                fixed.save(out, format="JPEG", quality=88)
                return Response(content=out.getvalue(), media_type="image/jpeg")
            finally:
                fixed.close()
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail="הקישור אינו מצביע על תמונה תקינה – נסו 'העתק תמונה' והדבקה (Ctrl+V).",
        ) from exc


def _save_upload(upload: UploadFile, prefix: str) -> tuple[str, str]:
    """
    Deterministic upload gate:
    1. Rejects empty or >10MB files
    2. Verifies real decodable image with Pillow (blocks .txt/.pdf/.exe disguised as .jpg)
    3. Auto-transposes phone EXIF orientation and normalizes size <= 1600px
    """
    raw = upload.file.read(MAX_UPLOAD_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=400, detail="קובץ התמונה ריק.")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="גודל התמונה חורג מהמותר (מקסימום 15MB).")

    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
        with Image.open(io.BytesIO(raw)) as img:
            fixed = ImageOps.exif_transpose(img).convert("RGB")
            try:
                fixed.thumbnail((1600, 1600))
                out_buf = io.BytesIO()
                fixed.save(out_buf, format="JPEG", quality=88)
                normalized_bytes = out_buf.getvalue()
            finally:
                fixed.close()
    except Exception as exc:
        add_quarantine(
            process_name="UploadValidationGate",
            title=upload.filename or prefix,
            rejection_reason=f"INVALID_UPLOADED_IMAGE:{exc}",
        )
        raise HTTPException(
            status_code=400,
            detail="הקובץ שהועלה אינו תמונה תקינה (נדרש JPG, PNG או WebP תקין).",
        ) from exc

    file_hash = sha256_bytes(normalized_bytes)
    fname = f"{prefix}_{file_hash}.jpg"
    dest = UPLOADS_DIR / fname
    dest.write_bytes(normalized_bytes)
    public_url = persist_media_file(dest, "uploads", "image/jpeg")
    return public_url, file_hash


@app.api_route("/api/health", methods=["GET", "HEAD"])
def health_check() -> dict[str, Any]:
    with get_conn() as conn:
        conn.execute("SELECT 1").fetchone()
    return {"status": "ok", "database": "connected", "timestamp": utc_now_iso()}


@app.get("/", include_in_schema=False)
@app.get("/admin", include_in_schema=False)
def serve_index() -> FileResponse:
    return FileResponse(
        str(STATIC_DIR / "index.html"),
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
def serve_apple_touch_icon() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "apple-touch-icon.png"), media_type="image/png")


@app.get("/favicon.ico", include_in_schema=False)
def serve_favicon() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "favicon.ico"), media_type="image/x-icon")


@app.get("/manifest.webmanifest", include_in_schema=False)
def serve_manifest() -> FileResponse:
    return FileResponse(
        str(STATIC_DIR / "manifest.webmanifest"),
        media_type="application/manifest+json",
    )


@app.get("/api/meta")
def get_meta() -> dict[str, Any]:
    settings = get_settings()
    return {
        "furniture_types": FURNITURE_TYPES,
        "cities": UI_CITIES,
        "make_connected": bool(settings["MAKE_WEBHOOK_URL"]),
        "gemini_configured": bool(settings["GEMINI_API_KEY"]),
        "system_health": {
            "database": "Supabase Storage + SQLite" if settings["SUPABASE_URL"] else "SQLite (מקומי – מוכן ל-Supabase)",
            "make_webhook": bool(settings["MAKE_WEBHOOK_URL"]),
            "gemini_text_model": settings["GEMINI_TEXT_MODEL"],
            "gemini_key_set": bool(settings["GEMINI_API_KEY"]),
            "cloudflare_configured": bool(settings["CLOUDFLARE_ACCOUNT_ID"] and settings["CLOUDFLARE_API_TOKEN"]),
            "cloudflare_image_model": settings["CLOUDFLARE_IMAGE_MODEL"].split("/")[-1],
            "cloudflare_fallback_model": settings["CLOUDFLARE_FALLBACK_MODEL"].split("/")[-1],
            "smtp_configured": bool(settings["SMTP_USER"] and settings["SMTP_PASSWORD"]),
        },
        "quota": get_quota_status(),
    }


@app.get("/api/quota-status")
def api_quota_status() -> dict[str, Any]:
    return get_quota_status()


@app.get("/api/searches")
def list_searches(
    x_client_id: Optional[str] = Header(default=None),
) -> list[dict[str, Any]]:
    cid = (x_client_id or "").strip()
    with get_conn() as conn:
        if cid:
            rows = conn.execute(
                """
                SELECT s.*,
                       (SELECT COUNT(*) FROM catalog_items c WHERE c.search_id = s.id) AS items_count
                FROM search_requests s
                WHERE s.client_id = ?
                ORDER BY s.id DESC
                """,
                (cid,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT s.*,
                       (SELECT COUNT(*) FROM catalog_items c WHERE c.search_id = s.id) AS items_count
                FROM search_requests s
                ORDER BY s.id DESC
                """
            ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/active-requests")
def list_active_requests(
    x_webhook_secret: Optional[str] = Header(default=None),
) -> list[dict[str, Any]]:
    """Called by Daniel's Make daily 20:00 scheduler to pull Active search requests."""
    settings = get_settings()
    if x_webhook_secret and x_webhook_secret != settings["WEBHOOK_SHARED_SECRET"]:
        raise HTTPException(status_code=401, detail="Invalid webhook secret")
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, furniture_type, city, max_cost_ils, user_email,
                   inspiration_image_path, status, created_at, last_run_at
            FROM search_requests
            WHERE status = 'Active'
            ORDER BY id ASC
            """
        ).fetchall()
    base = settings["PUBLIC_BASE_URL"]
    out = []
    for r in rows:
        d = dict(r)
        d["inspiration_image_url"] = _public_media_url(d["inspiration_image_path"], base)
        out.append(d)
    return out


_RUNNING_SEARCH_COUNTS: dict[int, int] = {}
_MAKE_CALLBACK_SEEN_IDS: set[int] = set()
_SEARCH_PROGRESS: dict[int, dict[str, int]] = {}
_SEARCH_RUN_LOCK = threading.Lock()


def _mark_search_started(search_id: int) -> None:
    with _SEARCH_RUN_LOCK:
        _RUNNING_SEARCH_COUNTS[search_id] = _RUNNING_SEARCH_COUNTS.get(search_id, 0) + 1


def _mark_search_finished(search_id: int) -> None:
    with _SEARCH_RUN_LOCK:
        rem = _RUNNING_SEARCH_COUNTS.get(search_id, 0) - 1
        if rem <= 0:
            _RUNNING_SEARCH_COUNTS.pop(search_id, None)
        else:
            _RUNNING_SEARCH_COUNTS[search_id] = rem


def _is_search_running(search_id: int) -> bool:
    with _SEARCH_RUN_LOCK:
        return _RUNNING_SEARCH_COUNTS.get(search_id, 0) > 0


def _execute_local_search_job(
    search_id: int,
    furniture_type: str,
    norm_city: str,
    run_id: str,
    *,
    is_async_full_scan: bool = False,
    manage_running_flag: bool = True,
) -> Optional[dict[str, Any]]:
    """Runs Process 1 (full-site live scan) + Process 2 (Gemini Vision enrich) + Supabase backup safely."""
    t0 = time.perf_counter()
    enrich_summary: Optional[dict[str, Any]] = None
    with _SEARCH_RUN_LOCK:
        _SEARCH_PROGRESS[search_id] = {"total": 0, "processed": 0, "approved": 0}

    def _on_progress(processed: int, total: int, approved: int) -> None:
        with _SEARCH_RUN_LOCK:
            _SEARCH_PROGRESS[search_id] = {
                "total": int(total),
                "processed": int(processed),
                "approved": int(approved),
            }

    try:
        live_matches, diag_note = run_local_live_scan_with_diagnostics(
            furniture_type,
            norm_city,
            limit_per_site=40 if is_async_full_scan else 15,
        )
        _on_progress(0, len(live_matches), 0)
        log_audit(
            run_id=run_id,
            search_id=search_id,
            process_name="Process1_LocalScan",
            trigger_source="web_app_submit",
            status="SUCCESS",
            provider_used="agora_lemesira_http",
            items_in=len(live_matches),
            items_approved=len(live_matches),
            duration_ms=int((time.perf_counter() - t0) * 1000),
            details=diag_note,
        )
        if live_matches:
            enrich_summary = run_process2_enrich(
                RawMatchesWebhookPayload(
                    search_id=search_id,
                    trigger_source="web_app_submit",
                    matches=live_matches,
                ),
                max_items=50 if is_async_full_scan else 15,
                time_budget_s=240.0 if is_async_full_scan else 70.0,
                progress_cb=_on_progress,
            )
        backup_db_to_cloud()
    except Exception as exc:
        log_audit(
            run_id=run_id,
            search_id=search_id,
            process_name="Process1_LocalScan",
            trigger_source="web_app_submit",
            status="FAILED",
            provider_used="agora_lemesira_http",
            duration_ms=int((time.perf_counter() - t0) * 1000),
            details=str(exc)[:240],
        )
    finally:
        if manage_running_flag:
            _mark_search_finished(search_id)
        with _SEARCH_RUN_LOCK:
            if len(_SEARCH_PROGRESS) > 100:
                oldest = next(iter(_SEARCH_PROGRESS))
                if oldest != search_id:
                    _SEARCH_PROGRESS.pop(oldest, None)
    return enrich_summary


def _execute_make_with_safety_fallback(
    search_id: int,
    furniture_type: str,
    norm_city: str,
    run_id: str,
    make_dispatched: bool,
    max_total_wait_seconds: float = 38.0,
    wait_seconds: Optional[float] = None,
) -> None:
    """
    Dual-Source Make + Local Resilience Orchestrator (refcounted — zero race conditions!):
    - Daniel's Make Scenario scans Agora and posts matches (or []) to /api/webhook/raw-matches.
    - Simultaneously runs our fast local scanner (fetching Lemesira listings live) so BOTH
      Agora (via Make) AND Lemesira stream into one unified gallery.
    - Holds the active search refcount until BOTH local scan finishes AND Make calls back
      (or max_total_wait_seconds elapses from search start), so the frontend NEVER prematurely
      stops polling or flashes "no items found" while Make is still delivering Agora items!
    """
    if wait_seconds is not None:
        max_total_wait_seconds = wait_seconds
    t_start = time.monotonic()
    try:
        _execute_local_search_job(
            search_id,
            furniture_type,
            norm_city,
            run_id,
            is_async_full_scan=True,
            manage_running_flag=False,
        )
        if make_dispatched and max_total_wait_seconds > 0:
            deadline = t_start + max_total_wait_seconds
            while time.monotonic() < deadline:
                with _SEARCH_RUN_LOCK:
                    cb_seen = search_id in _MAKE_CALLBACK_SEEN_IDS
                if cb_seen:
                    break
                time.sleep(1.0)
    finally:
        _mark_search_finished(search_id)
        with _SEARCH_RUN_LOCK:
            _MAKE_CALLBACK_SEEN_IDS.discard(search_id)


@app.post("/api/searches")
def create_search(
    background_tasks: BackgroundTasks,
    furniture_type: str = Form(...),
    city: str = Form(...),
    max_cost_ils: int = Form(500),
    user_email: str = Form(""),
    async_mode: bool = Form(default=False),
    inspiration_image: Union[UploadFile, str, None] = File(default=None),
    room_image: UploadFile = File(...),
    x_client_id: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    t0 = time.perf_counter()
    cid = (x_client_id or "").strip()[:80]
    if furniture_type not in FURNITURE_TYPES:
        raise HTTPException(status_code=400, detail="סוג רהיט אינו ברשימה המאושרת")
    norm_city = normalize_city(city)
    if not norm_city:
        raise HTTPException(status_code=400, detail="עיר אינה מזוהה בטבלת היישובים")
    if max_cost_ils < 0 or max_cost_ils > 10000:
        raise HTTPException(status_code=400, detail="תקציב ההובלה חייב להיות בין 0 ל-10,000 ש\"ח")
    clean_email = user_email.strip()
    if clean_email and not EMAIL_RE.match(clean_email):
        raise HTTPException(status_code=400, detail="כתובת המייל שהוזנה אינה תקינה")

    insp_url = ""
    if (
        inspiration_image is not None
        and not isinstance(inspiration_image, str)
        and hasattr(inspiration_image, "file")
        and (getattr(inspiration_image, "filename", "") or "").strip()
    ):
        insp_url, _ = _save_upload(inspiration_image, "insp")
    room_url, room_hash = _save_upload(room_image, "room")

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO search_requests (
                client_id, furniture_type, city, max_cost_ils, user_email,
                inspiration_image_path, room_image_path, room_image_hash,
                status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Active', ?)
            """,
            (
                cid,
                furniture_type,
                norm_city,
                int(max_cost_ils),
                user_email.strip(),
                insp_url,
                room_url,
                room_hash,
                utc_now_iso(),
            ),
        )
        search_id = int(cur.lastrowid)

    settings = get_settings()
    run_id = f"P1-{uuid.uuid4().hex[:8]}"
    pipeline_mode = "make_webhook"
    enrich_summary: Optional[dict[str, Any]] = None

    if settings["MAKE_WEBHOOK_URL"]:
        # Production path: fire Daniel's Make Process 1 via Instant Custom Webhook (with automatic safety fallback!)
        make_payload = {
            "search_id": search_id,
            "furniture_type": furniture_type,
            "city": norm_city,
            "max_cost_ils": int(max_cost_ils),
            "user_email": user_email.strip(),
            "inspiration_image_url": _public_media_url(insp_url, settings["PUBLIC_BASE_URL"]),
            "callback_url": f"{settings['PUBLIC_BASE_URL']}/api/webhook/raw-matches",
            "trigger_source": "web_app_submit",
        }
        make_ok = False
        try:
            r = requests.post(
                settings["MAKE_WEBHOOK_URL"],
                json=make_payload,
                headers={"X-Webhook-Secret": settings["WEBHOOK_SHARED_SECRET"]},
                timeout=15,
            )
            make_ok = r.status_code < 400
            log_audit(
                run_id=run_id,
                search_id=search_id,
                process_name="Process1_MakeTrigger",
                trigger_source="web_app_submit",
                status="DISPATCHED" if make_ok else "FAILED",
                provider_used="make_webhook",
                duration_ms=int((time.perf_counter() - t0) * 1000),
                details=f"http_status={r.status_code}",
            )
        except Exception as exc:
            log_audit(
                run_id=run_id,
                search_id=search_id,
                process_name="Process1_MakeTrigger",
                trigger_source="web_app_submit",
                status="FAILED",
                provider_used="make_webhook",
                duration_ms=int((time.perf_counter() - t0) * 1000),
                details=str(exc)[:240],
            )
        if async_mode:
            pipeline_mode = "local_async"
            _mark_search_started(search_id)
            with _SEARCH_RUN_LOCK:
                _SEARCH_PROGRESS[search_id] = {"total": 0, "processed": 0, "approved": 0}
            background_tasks.add_task(
                _execute_make_with_safety_fallback,
                search_id,
                furniture_type,
                norm_city,
                run_id,
                make_ok,
            )
            return {
                "ok": True,
                "search_id": search_id,
                "status": "Active",
                "pipeline_mode": pipeline_mode,
                "make_dispatched": make_ok,
                "room_image_url": room_url,
                "inspiration_image_url": insp_url,
                "enrich_summary": None,
            }
    else:
        if async_mode:
            # Mobile-safe async path: return immediately so iOS/Android app-switching never kills the search
            pipeline_mode = "local_async"
            _mark_search_started(search_id)
            background_tasks.add_task(
                _execute_local_search_job,
                search_id,
                furniture_type,
                norm_city,
                run_id,
                is_async_full_scan=True,
            )
            return {
                "ok": True,
                "search_id": search_id,
                "status": "Active",
                "pipeline_mode": pipeline_mode,
                "room_image_url": room_url,
                "inspiration_image_url": insp_url,
                "enrich_summary": None,
            }
        # Synchronous fallback for direct API calls & automated tests
        pipeline_mode = "local_live_scan"
        _mark_search_started(search_id)
        enrich_summary = _execute_local_search_job(search_id, furniture_type, norm_city, run_id)
    backup_db_to_cloud()

    return {
        "ok": True,
        "search_id": search_id,
        "status": "Active",
        "pipeline_mode": pipeline_mode,
        "room_image_url": room_url,
        "inspiration_image_url": insp_url,
        "enrich_summary": enrich_summary,
    }


@app.get("/api/searches/{search_id}/status")
def get_search_status(
    search_id: int,
    x_client_id: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    """Lightweight poll endpoint so mobile users can leave the app and return to ready results."""
    cid = (x_client_id or "").strip()
    with get_conn() as conn:
        if cid:
            row = conn.execute(
                """
                SELECT s.id, s.furniture_type, s.city, s.status, s.last_run_at,
                       (SELECT COUNT(*) FROM catalog_items c WHERE c.search_id = s.id) AS items_count
                FROM search_requests s
                WHERE s.id = ? AND s.client_id = ?
                """,
                (search_id, cid),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT s.id, s.furniture_type, s.city, s.status, s.last_run_at,
                       (SELECT COUNT(*) FROM catalog_items c WHERE c.search_id = s.id) AS items_count
                FROM search_requests s
                WHERE s.id = ?
                """,
                (search_id,),
            ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="בקשת החיפוש לא נמצאה")
    is_running = _is_search_running(search_id)
    with _SEARCH_RUN_LOCK:
        prog = dict(_SEARCH_PROGRESS.get(search_id) or {})
    return {
        "ok": True,
        "search_id": int(row["id"]),
        "furniture_type": row["furniture_type"],
        "city": row["city"],
        "status": row["status"],
        "scan_state": "running" if is_running else "done",
        "items_count": int(row["items_count"] or 0),
        "items_total": int(prog.get("total", 0)),
        "items_processed": int(prog.get("processed", 0)),
        "last_run_at": row["last_run_at"],
    }


@app.post("/api/searches/{search_id}/close")
def close_search(
    search_id: int,
    x_client_id: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    """Stops daily automatic tracking once the user marks 'מצאתי – עצור מעקב יומי'."""
    cid = (x_client_id or "").strip()
    with get_conn() as conn:
        if cid:
            cur = conn.execute(
                "UPDATE search_requests SET status = 'Closed' WHERE id = ? AND client_id = ?",
                (search_id, cid),
            )
        else:
            cur = conn.execute(
                "UPDATE search_requests SET status = 'Closed' WHERE id = ?",
                (search_id,),
            )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="בקשת החיפוש לא נמצאה")
    log_audit(
        run_id=f"CLOSE-{uuid.uuid4().hex[:6]}",
        search_id=search_id,
        process_name="SearchWatchManager",
        trigger_source="ui_close_watch",
        status="CLOSED",
        details="User stopped daily automatic watch",
    )
    backup_db_to_cloud()
    return {"ok": True, "search_id": search_id, "status": "Closed"}


@app.post("/api/searches/{search_id}/run-daily")
def trigger_daily_scan(
    search_id: int,
    x_client_id: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    """
    Runs a daily-watch pass for an Active search (called by cron/Make 20:00 or tester button).
    """
    cid = (x_client_id or "").strip()
    with get_conn() as conn:
        if cid:
            row = conn.execute(
                "SELECT * FROM search_requests WHERE id = ? AND client_id = ?",
                (search_id, cid),
            ).fetchone()
        else:
            row = conn.execute("SELECT * FROM search_requests WHERE id = ?", (search_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="בקשת החיפוש לא נמצאה")
        req = dict(row)

    if req["status"] != "Active":
        return {"ok": False, "message": "החיפוש סגור ואינו במעקב יומי פעיל."}

    # Idempotency guard: prevent duplicate concurrent 20:00 / manual daily scans for the same search_id
    with _SEARCH_RUN_LOCK:
        if _RUNNING_SEARCH_COUNTS.get(search_id, 0) > 0:
            return {"ok": True, "already_running": True, "daily_run": {"items_approved": 0, "items_in": 0}}
        _RUNNING_SEARCH_COUNTS[search_id] = 1
    try:
        settings = get_settings()
        make_dispatched = False
        # Also dispatch Make webhook on manual re-check so Agora listings are refreshed alongside Lemesira!
        if settings["MAKE_WEBHOOK_URL"]:
            t_mk = time.perf_counter()
            mk_payload = {
                "search_id": search_id,
                "furniture_type": req["furniture_type"],
                "city": req["city"],
                "max_cost_ils": int(req.get("max_cost_ils") or 500),
                "user_email": (req.get("user_email") or "").strip(),
                "inspiration_image_url": _public_media_url(req.get("inspiration_image_path") or "", settings["PUBLIC_BASE_URL"]),
                "callback_url": f"{settings['PUBLIC_BASE_URL']}/api/webhook/raw-matches",
                "trigger_source": "manual_recheck",
            }
            try:
                mk_r = requests.post(
                    settings["MAKE_WEBHOOK_URL"],
                    json=mk_payload,
                    headers={"X-Webhook-Secret": settings["WEBHOOK_SHARED_SECRET"]},
                    timeout=12,
                )
                make_dispatched = mk_r.status_code < 400
                log_audit(
                    run_id=f"P1-{uuid.uuid4().hex[:8]}",
                    search_id=search_id,
                    process_name="Process1_MakeTrigger",
                    trigger_source="manual_recheck",
                    status="DISPATCHED" if make_dispatched else "FAILED",
                    provider_used="make_webhook",
                    duration_ms=int((time.perf_counter() - t_mk) * 1000),
                    details=f"http_status={mk_r.status_code}",
                )
            except Exception as mk_exc:
                log_audit(
                    run_id=f"P1-{uuid.uuid4().hex[:8]}",
                    search_id=search_id,
                    process_name="Process1_MakeTrigger",
                    trigger_source="manual_recheck",
                    status="FAILED",
                    provider_used="make_webhook",
                    duration_ms=int((time.perf_counter() - t_mk) * 1000),
                    details=str(mk_exc)[:200],
                )
        live_matches = run_local_live_scan(req["furniture_type"], req["city"])
        result = run_process2_enrich(
            RawMatchesWebhookPayload(
                search_id=search_id,
                trigger_source="daily_schedule",
                matches=live_matches,
            ),
            max_items=25,
            time_budget_s=55.0,
        )
        return {"ok": True, "daily_run": result, "make_dispatched": make_dispatched}
    finally:
        _mark_search_finished(search_id)


@app.post("/api/webhook/raw-matches")
def webhook_raw_matches(
    raw_body: dict[str, Any],
    x_webhook_secret: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    """
    Inbound Webhook called automatically by Daniel's Make Scenario (end of Process 1).
    Resilient batch parsing: malformed individual items are routed to Quarantine
    without failing valid items in the same batch!
    """
    settings = get_settings()
    expected_secret = settings["WEBHOOK_SHARED_SECRET"]
    if settings["REQUIRE_WEBHOOK_SECRET"]:
        if not x_webhook_secret or not hmac.compare_digest(x_webhook_secret, expected_secret):
            log_audit(
                run_id=f"WH-{uuid.uuid4().hex[:6]}",
                process_name="Process2_WebhookGate",
                trigger_source="make_webhook",
                status="FAILED",
                provider_used="make_webhook",
                details="HTTP_401:INVALID_WEBHOOK_SECRET",
            )
            raise HTTPException(status_code=401, detail="Invalid webhook secret")
    elif x_webhook_secret and not hmac.compare_digest(x_webhook_secret, expected_secret):
        log_audit(
            run_id=f"WH-{uuid.uuid4().hex[:6]}",
            process_name="Process2_WebhookGate",
            trigger_source="make_webhook",
            status="FAILED",
            provider_used="make_webhook",
            details="HTTP_401:INVALID_WEBHOOK_SECRET",
        )
        raise HTTPException(status_code=401, detail="Invalid webhook secret")

    try:
        search_id = int(raw_body.get("search_id"))
        if search_id < 1:
            raise ValueError("search_id must be >= 1")
    except Exception as exc:
        log_audit(
            run_id=f"WH-{uuid.uuid4().hex[:6]}",
            process_name="Process2_WebhookGate",
            trigger_source="make_webhook",
            status="FAILED",
            provider_used="make_webhook",
            details=f"HTTP_400:INVALID_SEARCH_ID:{str(raw_body.get('search_id'))[:40]}",
        )
        raise HTTPException(status_code=400, detail="שדה search_id חסר או לא תקין") from exc

    trigger_source = str(raw_body.get("trigger_source") or "make_webhook").strip()
    raw_list = raw_body.get("matches")
    if isinstance(raw_list, str):
        try:
            raw_list = json.loads(raw_list)
        except Exception:
            raw_list = None
    if isinstance(raw_list, dict):
        raw_list = [raw_list]
    if not isinstance(raw_list, list):
        log_audit(
            run_id=f"WH-{uuid.uuid4().hex[:6]}",
            search_id=search_id,
            process_name="Process2_WebhookGate",
            trigger_source=trigger_source,
            status="FAILED",
            provider_used="make_webhook",
            details=f"HTTP_400:MATCHES_NOT_LIST:type={type(raw_body.get('matches')).__name__}",
        )
        raise HTTPException(status_code=400, detail="שדה matches חייב להיות רשימה")

    valid_matches: list[RawMatchInput] = []
    pre_quarantined = 0
    for entry in raw_list:
        try:
            valid_matches.append(RawMatchInput.model_validate(entry))
        except ValidationError as exc:
            add_quarantine(
                search_id=search_id,
                process_name="Process2_WebhookGate",
                title=str(entry.get("title", "")) if isinstance(entry, dict) else "",
                listing_url=str(entry.get("listing_url", "")) if isinstance(entry, dict) else "",
                rejection_reason=f"MALFORMED_WEBHOOK_ITEM:{exc.errors()[0]['msg']}",
                raw_payload=entry,
            )
            pre_quarantined += 1

    _mark_search_started(search_id)
    with _SEARCH_RUN_LOCK:
        _MAKE_CALLBACK_SEEN_IDS.add(search_id)
    try:
        res = run_process2_enrich(
            RawMatchesWebhookPayload(
                search_id=search_id,
                trigger_source=trigger_source,
                matches=valid_matches,
            )
        )
        res["items_in"] += pre_quarantined
        res["items_quarantined"] += pre_quarantined
        return res
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    finally:
        _mark_search_finished(search_id)


def _query_catalog(
    search_id: Optional[int] = None,
    max_distance_km: Optional[float] = None,
    max_cost_ils: Optional[int] = None,
    site: Optional[str] = None,
    sort_by: str = "fit_score",
    client_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    where = ["1=1"]
    params: list[Any] = []

    if client_id:
        where.append("s.client_id = ?")
        params.append(client_id)
    if search_id is not None:
        where.append("c.search_id = ?")
        params.append(search_id)
    if max_distance_km is not None:
        where.append("c.distance_km <= ?")
        params.append(max_distance_km)
    if max_cost_ils is not None:
        where.append("c.total_cost_ils <= ?")
        params.append(max_cost_ils)
    if site and site != "הכול":
        where.append("c.source_site = ?")
        params.append(site)

    order_map = {
        "fit_score": "c.fit_score DESC, c.distance_km ASC",
        "distance_km": "c.distance_km ASC, c.fit_score DESC",
        "total_cost_ils": "c.total_cost_ils ASC, c.fit_score DESC",
    }
    order_sql = order_map.get(sort_by, order_map["fit_score"])

    sql = f"""
        SELECT c.*, s.furniture_type, s.city AS user_city, s.room_image_path,
               s.inspiration_image_path, s.status AS search_status
        FROM catalog_items c
        JOIN search_requests s ON c.search_id = s.id
        WHERE {' AND '.join(where)}
        ORDER BY {order_sql}
    """
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if not d.get("dimensions_text") or not d.get("pickup_details"):
            det_dims, det_pickup = extract_structured_specs(d.get("title", ""), d.get("description", ""))
            if not d.get("dimensions_text"):
                d["dimensions_text"] = det_dims
            if not d.get("pickup_details"):
                d["pickup_details"] = det_pickup
        has_insp = bool((d.get("inspiration_image_path") or "").strip())
        d["has_inspiration"] = has_insp
        d["score_breakdown"] = calculate_fit_score_breakdown(
            style_match_level=d.get("style_match_level", "בינונית"),
            item_condition=d.get("item_condition", "לא צוין"),
            has_valid_image=bool(d.get("image_url")),
            color_match=d.get("color_match", ""),
            shape_match=d.get("shape_match", ""),
            material_style_match=d.get("material_style_match", ""),
            has_inspiration=has_insp,
            has_dimensions=has_verified_dimensions(d.get("dimensions_text", "")),
            description_len=len(d.get("description") or ""),
        )
        out.append(d)
    return out


@app.get("/api/catalog")
def get_catalog(
    search_id: Optional[int] = Query(default=None),
    max_distance_km: Optional[float] = Query(default=None),
    max_cost_ils: Optional[int] = Query(default=None),
    site: Optional[str] = Query(default=None),
    sort_by: str = Query(default="fit_score"),
    x_client_id: Optional[str] = Header(default=None),
) -> list[dict[str, Any]]:
    """Deterministic filter & sort query for the Web App gallery (scoped to user session)."""
    return _query_catalog(
        search_id=search_id,
        max_distance_km=max_distance_km,
        max_cost_ils=max_cost_ils,
        site=site,
        sort_by=sort_by,
        client_id=(x_client_id or "").strip() or None,
    )


@app.post("/api/catalog/clear")
def clear_catalog(
    search_id: Optional[int] = Query(default=None),
    x_client_id: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    """Clears gallery items & stagings strictly for the caller's X-Client-Id (preserves other users & audit logs)."""
    cid = (x_client_id or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="מזהה מכשיר חסר – לא ניתן לנקות גלריה.")
    with get_conn() as conn:
        if search_id is not None:
            cur = conn.execute(
                """
                DELETE FROM catalog_items
                WHERE search_id = ?
                  AND search_id IN (SELECT id FROM search_requests WHERE client_id = ?)
                """,
                (search_id, cid),
            )
        else:
            cur = conn.execute(
                """
                DELETE FROM catalog_items
                WHERE search_id IN (SELECT id FROM search_requests WHERE client_id = ?)
                """,
                (cid,),
            )
        deleted_count = int(cur.rowcount or 0)
    log_audit(
        run_id=f"CLR-{uuid.uuid4().hex[:6]}",
        search_id=search_id,
        process_name="GalleryManager",
        trigger_source="ui_clear_gallery",
        status="CLEARED",
        items_in=deleted_count,
        details=f"cleared={deleted_count}, scope={'search_' + str(search_id) if search_id is not None else 'all_client_items'}",
    )
    backup_db_to_cloud()
    return {"ok": True, "deleted_count": deleted_count, "search_id": search_id}


@app.post("/api/stage-item")
def api_stage_item(
    req: StageItemRequest,
    x_client_id: Optional[str] = Header(default=None),
) -> JSONResponse:
    """Process 3: On-demand Room Staging with deterministic Cache, 3x Retry, Fallback & Quota Alert."""
    cid = (x_client_id or "").strip()
    if cid:
        with get_conn() as conn:
            owned = conn.execute(
                """
                SELECT c.id FROM catalog_items c
                JOIN search_requests s ON c.search_id = s.id
                WHERE c.id = ? AND s.client_id = ?
                """,
                (req.item_id, cid),
            ).fetchone()
        if not owned:
            raise HTTPException(status_code=404, detail="הפריט לא נמצא.")
    try:
        result = run_process3_stage_item(req.item_id, placement_hint=req.placement_hint)
        code = 200 if result.get("ok") else 422
        return JSONResponse(content=result, status_code=code)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _require_admin_if_configured(x_admin_token: Optional[str]) -> None:
    expected = get_settings()["ADMIN_TOKEN"]
    if expected and (not x_admin_token or not hmac.compare_digest(x_admin_token.strip(), expected)):
        raise HTTPException(status_code=401, detail="נדרשת הזדהות למסוף הניהול.")


@app.get("/api/logs")
def get_logs(
    limit: int = Query(default=100, ge=1, le=500),
    x_admin_token: Optional[str] = Header(default=None),
) -> list[dict[str, Any]]:
    _require_admin_if_configured(x_admin_token)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM pipeline_audit_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/quarantine")
def get_quarantine(
    limit: int = Query(default=100, ge=1, le=500),
    x_admin_token: Optional[str] = Header(default=None),
) -> list[dict[str, Any]]:
    _require_admin_if_configured(x_admin_token)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM quarantine ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/export/catalog.csv")
def export_catalog_csv(
    search_id: Optional[int] = Query(default=None),
    client_id: Optional[str] = Query(default=None),
    x_client_id: Optional[str] = Header(default=None),
) -> StreamingResponse:
    """Downloads verified Catalog_Items as UTF-8-SIG Hebrew Excel-ready CSV (scoped to user session)."""
    cid = (x_client_id or client_id or "").strip() or None
    items = _query_catalog(search_id=search_id, client_id=cid)
    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM for clean Hebrew in Excel
    fieldnames = [
        "id",
        "search_id",
        "title",
        "source_site",
        "city",
        "distance_km",
        "price_ils",
        "estimated_delivery_ils",
        "total_cost_ils",
        "item_condition",
        "size_class",
        "dimensions_text",
        "pickup_details",
        "fit_score",
        "listing_url",
        "image_url",
        "staged_image_path",
        "created_at",
    ]
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in items:
        safe_row = {}
        for k in fieldnames:
            val = row.get(k, "")
            if isinstance(val, str) and val:
                stripped = val.lstrip()
                if val[0] in ("=", "+", "-", "@", "\t", "\r") or (stripped and stripped[0] in ("=", "+", "-", "@")):
                    val = "'" + val  # Neutralizes Excel CSV formula injection (including leading whitespace/tab tricks)
            safe_row[k] = val
        writer.writerow(safe_row)
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="catalog_items_export.csv"'},
    )
