from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Generator, Optional

try:
    from zoneinfo import ZoneInfo

    _ISRAEL_TZ = ZoneInfo("Asia/Jerusalem")
except Exception:
    _ISRAEL_TZ = timezone(timedelta(hours=2))

from app.cloud_persistence import backup_db_to_cloud, restore_db_from_cloud
from app.config import DB_PATH, get_settings


def _redact_secrets(text: str) -> str:
    """Prevents API keys, tokens, or SMTP passwords from ever leaking into audit/quarantine logs."""
    out = str(text or "")
    if not out:
        return ""
    try:
        settings = get_settings()
        for k in ("GEMINI_API_KEY", "CLOUDFLARE_API_TOKEN", "SUPABASE_KEY", "SMTP_PASSWORD", "ADMIN_TOKEN"):
            val = (settings.get(k) or "").strip()
            if val and len(val) >= 6 and val in out:
                out = out.replace(val, "[REDACTED]")
    except Exception:
        pass
    return out


def utc_now_iso() -> str:
    """Returns exact Israel local time (Asia/Jerusalem) in ISO-8601 format."""
    return datetime.now(_ISRAEL_TZ).isoformat(timespec="seconds")


def current_year_month() -> str:
    return datetime.now(_ISRAEL_TZ).strftime("%Y-%m")


def current_utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.strip().lower().encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


@contextmanager
def get_conn(db_path: Path | None = None) -> Generator[sqlite3.Connection, None, None]:
    path = db_path or DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> None:
    if db_path is None:
        restore_db_from_cloud(DB_PATH)
    with get_conn(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS search_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_id TEXT NOT NULL DEFAULT '',
                furniture_type TEXT NOT NULL,
                city TEXT NOT NULL,
                max_cost_ils INTEGER DEFAULT 500,
                user_email TEXT DEFAULT '',
                inspiration_image_path TEXT NOT NULL,
                room_image_path TEXT NOT NULL,
                room_image_hash TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Active',
                created_at TEXT NOT NULL,
                last_run_at TEXT
            );

            CREATE TABLE IF NOT EXISTS raw_matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                search_id INTEGER NOT NULL,
                source_site TEXT NOT NULL,
                title TEXT NOT NULL,
                raw_city TEXT DEFAULT '',
                style_match_level TEXT DEFAULT 'בינונית',
                listing_url TEXT NOT NULL,
                url_hash TEXT NOT NULL,
                trigger_source TEXT NOT NULL DEFAULT 'make_webhook',
                received_at TEXT NOT NULL,
                FOREIGN KEY (search_id) REFERENCES search_requests(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS catalog_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                search_id INTEGER NOT NULL,
                source_site TEXT NOT NULL,
                title TEXT NOT NULL,
                city TEXT NOT NULL,
                neighborhood TEXT DEFAULT '',
                listing_url TEXT NOT NULL,
                url_hash TEXT NOT NULL,
                image_url TEXT NOT NULL,
                description TEXT DEFAULT '',
                short_summary_he TEXT DEFAULT '',
                visual_spec_en TEXT NOT NULL DEFAULT '',
                dimensions_text TEXT NOT NULL DEFAULT '',
                pickup_details TEXT NOT NULL DEFAULT '',
                item_condition TEXT NOT NULL DEFAULT 'לא צוין',
                size_class TEXT NOT NULL DEFAULT 'בינוני',
                floor_no_elevator INTEGER NOT NULL DEFAULT 0,
                style_match_level TEXT NOT NULL DEFAULT 'בינונית',
                color_match TEXT NOT NULL DEFAULT '',
                shape_match TEXT NOT NULL DEFAULT '',
                material_style_match TEXT NOT NULL DEFAULT '',
                price_ils INTEGER NOT NULL DEFAULT 0,
                distance_km REAL NOT NULL DEFAULT 0.0,
                estimated_delivery_ils INTEGER NOT NULL DEFAULT 0,
                total_cost_ils INTEGER NOT NULL DEFAULT 0,
                fit_score INTEGER NOT NULL DEFAULT 50,
                staged_image_path TEXT DEFAULT '',
                staged_provider TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE(search_id, url_hash),
                FOREIGN KEY (search_id) REFERENCES search_requests(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS quarantine (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                search_id INTEGER,
                process_name TEXT NOT NULL,
                source_site TEXT DEFAULT '',
                listing_url TEXT DEFAULT '',
                title TEXT DEFAULT '',
                rejection_reason TEXT NOT NULL,
                raw_payload TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pipeline_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                search_id INTEGER,
                process_name TEXT NOT NULL,
                trigger_source TEXT NOT NULL,
                status TEXT NOT NULL,
                provider_used TEXT DEFAULT '',
                cache_hit INTEGER NOT NULL DEFAULT 0,
                retries_used INTEGER NOT NULL DEFAULT 0,
                items_in INTEGER NOT NULL DEFAULT 0,
                items_approved INTEGER NOT NULL DEFAULT 0,
                items_quarantined INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                details TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS quota_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                year_month TEXT NOT NULL UNIQUE,
                used_count INTEGER NOT NULL,
                remaining_count INTEGER NOT NULL,
                limit_count INTEGER NOT NULL,
                email_sent INTEGER NOT NULL DEFAULT 0,
                alerted_at TEXT NOT NULL
            );
            """
        )
        # Safe additive schema migration for existing SQLite/Supabase DBs
        existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(catalog_items)").fetchall()}
        for col_name in ("color_match", "shape_match", "material_style_match", "dimensions_text", "pickup_details", "visual_spec_en"):
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE catalog_items ADD COLUMN {col_name} TEXT NOT NULL DEFAULT ''")
        search_cols = {r["name"] for r in conn.execute("PRAGMA table_info(search_requests)").fetchall()}
        if "client_id" not in search_cols:
            conn.execute("ALTER TABLE search_requests ADD COLUMN client_id TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_proc_status ON pipeline_audit_log(process_name, status, created_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_catalog_search ON catalog_items(search_id)"
        )


def log_audit(
    *,
    run_id: str,
    process_name: str,
    trigger_source: str,
    status: str,
    search_id: Optional[int] = None,
    provider_used: str = "",
    cache_hit: bool = False,
    retries_used: int = 0,
    items_in: int = 0,
    items_approved: int = 0,
    items_quarantined: int = 0,
    duration_ms: int = 0,
    details: str = "",
    db_path: Path | None = None,
) -> int:
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO pipeline_audit_log (
                run_id, search_id, process_name, trigger_source, status,
                provider_used, cache_hit, retries_used,
                items_in, items_approved, items_quarantined,
                duration_ms, details, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                search_id,
                process_name,
                trigger_source,
                status,
                provider_used,
                1 if cache_hit else 0,
                retries_used,
                items_in,
                items_approved,
                items_quarantined,
                duration_ms,
                _redact_secrets(details),
                utc_now_iso(),
            ),
        )
        return int(cur.lastrowid)


def add_quarantine(
    *,
    process_name: str,
    rejection_reason: str,
    search_id: Optional[int] = None,
    source_site: str = "",
    listing_url: str = "",
    title: str = "",
    raw_payload: Any = None,
    db_path: Path | None = None,
) -> int:
    payload_str = (
        json.dumps(raw_payload, ensure_ascii=False)
        if raw_payload is not None and not isinstance(raw_payload, str)
        else (raw_payload or "")
    )
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO quarantine (
                search_id, process_name, source_site, listing_url,
                title, rejection_reason, raw_payload, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                search_id,
                process_name,
                source_site,
                listing_url,
                title,
                _redact_secrets(rejection_reason),
                _redact_secrets(payload_str)[:2000],
                utc_now_iso(),
            ),
        )
        return int(cur.lastrowid)


def get_daily_image_usage(
    utc_day: Optional[str] = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """
    Deterministically counts non-cached Process 3 room-staging calls & cache hits
    for the current UTC day (matching Cloudflare Workers AI 00:00 UTC daily reset).
    """
    day_key = utc_day or current_utc_day()
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, provider_used, cache_hit, status, details, created_at
            FROM pipeline_audit_log
            WHERE process_name = 'Process3_RoomStaging'
              AND status IN ('SUCCESS', 'QUOTA_EXHAUSTED')
            """
        ).fetchall()
        alert_row = conn.execute(
            "SELECT * FROM quota_alerts WHERE year_month = ?",
            (day_key,),
        ).fetchone()

    primary_used = 0
    fallback_used = 0
    cache_hits_saved = 0
    latest_cf_exhausted_key: Optional[tuple[datetime, int]] = None
    latest_cf_success_key: Optional[tuple[datetime, int]] = None
    now_utc = datetime.now(timezone.utc)
    for r in rows:
        raw_ts = (r["created_at"] or "").strip()
        row_id = int(r["id"] or 0)
        row_dt_utc: Optional[datetime] = None
        try:
            dt = datetime.fromisoformat(raw_ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_ISRAEL_TZ)
            row_dt_utc = dt.astimezone(timezone.utc)
            row_utc_day = row_dt_utc.strftime("%Y-%m-%d")
        except Exception:
            row_utc_day = raw_ts[:10]
        if row_utc_day != day_key:
            continue
        if (r["status"] or "") == "QUOTA_EXHAUSTED":
            if (r["provider_used"] or "") == "cloudflare_quota_sync":
                if row_dt_utc is not None:
                    cand = (row_dt_utc, row_id)
                    if latest_cf_exhausted_key is None or cand > latest_cf_exhausted_key:
                        latest_cf_exhausted_key = cand
            continue
        if int(r["cache_hit"] or 0) == 1:
            cache_hits_saved += 1
        else:
            if row_dt_utc is not None:
                cand_s = (row_dt_utc, row_id)
                if latest_cf_success_key is None or cand_s > latest_cf_success_key:
                    latest_cf_success_key = cand_s
            det = r["details"] or ""
            pm = re.search(r"p_calls=(\d+)", det)
            fm = re.search(r"fb_calls=(\d+)", det)
            if pm or fm:
                primary_used += int(pm.group(1)) if pm else 0
                fallback_used += int(fm.group(1)) if fm else 0
            elif "fallback" in (r["provider_used"] or "").lower():
                fallback_used += 1
            elif "9b_escalated" in (r["provider_used"] or "").lower() or "fidelity_9b_escalated=true" in det:
                primary_used += 3
                fallback_used += 1
            elif "fidelity_erase_retry=true" in det:
                primary_used += 3
            elif "fidelity_crop_retry=true" in det:
                primary_used += 2
            else:
                primary_used += 1

    # Smart 15-minute cooldown on real Cloudflare 429 exhaustion so the app self-heals automatically
    # as soon as Cloudflare's rolling/daily window resets (instead of deadlocking all day!).
    cloudflare_exhausted = bool(
        latest_cf_exhausted_key is not None
        and (latest_cf_success_key is None or latest_cf_exhausted_key > latest_cf_success_key)
        and (now_utc - latest_cf_exhausted_key[0]).total_seconds() < 900
    )

    total_used = primary_used + fallback_used
    return {
        "utc_day": day_key,
        "year_month": day_key,
        "primary_used": primary_used,
        "fallback_used": fallback_used,
        "images_used": total_used,
        "cache_hits_saved": cache_hits_saved,
        "cloudflare_exhausted": cloudflare_exhausted,
        "already_alerted": bool(alert_row),
    }


def get_monthly_image_usage(
    year_month: Optional[str] = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Backward-compatible wrapper returning current UTC day usage."""
    return get_daily_image_usage(utc_day=year_month, db_path=db_path)


def record_quota_alert(
    *,
    year_month: str,
    used_count: int,
    remaining_count: int,
    limit_count: int,
    email_sent: bool,
    db_path: Path | None = None,
) -> bool:
    """Atomically records one-time daily quota warning. Returns True if newly inserted."""
    with get_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO quota_alerts (
                year_month, used_count, remaining_count, limit_count, email_sent, alerted_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                year_month,
                used_count,
                remaining_count,
                limit_count,
                1 if email_sent else 0,
                utc_now_iso(),
            ),
        )
        return cur.rowcount > 0
