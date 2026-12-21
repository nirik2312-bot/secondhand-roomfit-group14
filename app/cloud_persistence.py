from __future__ import annotations

from pathlib import Path
import time
from typing import Optional

import requests
from requests.adapters import HTTPAdapter

from app.config import DB_PATH, STAGED_DIR, UPLOADS_DIR, get_settings

_ORIG_REQ_GET = requests.get
_ORIG_REQ_POST = requests.post
_SB_POOL = requests.Session()
_sb_adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
_SB_POOL.mount("https://", _sb_adapter)
_SB_POOL.mount("http://", _sb_adapter)


def is_supabase_configured() -> bool:
    s = get_settings()
    return bool(s["SUPABASE_URL"] and s["SUPABASE_KEY"])


def _headers(content_type: Optional[str] = None) -> dict[str, str]:
    key = get_settings()["SUPABASE_KEY"]
    h = {
        "Authorization": f"Bearer {key}",
        "apikey": key,
    }
    if content_type:
        h["Content-Type"] = content_type
    return h


def upload_bytes_to_supabase(
    remote_path: str,
    data: bytes,
    content_type: str = "application/octet-stream",
) -> Optional[str]:
    """
    Uploads bytes to Supabase Storage bucket (upsert=true).
    Returns public object URL on success, or None if not configured / failed.
    """
    if not is_supabase_configured():
        return None
    s = get_settings()
    base = s["SUPABASE_URL"].rstrip("/")
    bucket = s["SUPABASE_BUCKET"]
    url = f"{base}/storage/v1/object/{bucket}/{remote_path.lstrip('/')}"
    headers = _headers(content_type)
    headers["x-upsert"] = "true"
    for attempt in range(2):
        try:
            poster = _SB_POOL.post if requests.post is _ORIG_REQ_POST else requests.post
            r = poster(url, headers=headers, data=data, timeout=20)
            if r.status_code in (200, 201):
                return f"{base}/storage/v1/object/public/{bucket}/{remote_path.lstrip('/')}"
        except Exception:
            pass
        if attempt == 0:
            time.sleep(0.8)
    return None


def download_bytes_from_supabase(remote_path: str) -> Optional[bytes]:
    if not is_supabase_configured():
        return None
    s = get_settings()
    base = s["SUPABASE_URL"].rstrip("/")
    bucket = s["SUPABASE_BUCKET"]
    url = f"{base}/storage/v1/object/authenticated/{bucket}/{remote_path.lstrip('/')}"
    try:
        getter = _SB_POOL.get if requests.get is _ORIG_REQ_GET else requests.get
        r = getter(url, headers=_headers(), timeout=20)
        if r.status_code == 200 and r.content:
            return r.content
        pub_url = f"{base}/storage/v1/object/public/{bucket}/{remote_path.lstrip('/')}"
        r2 = getter(pub_url, timeout=20)
        if r2.status_code == 200 and r2.content:
            return r2.content
        return None
    except Exception:
        return None


def restore_db_from_cloud(db_path: Path | None = None) -> bool:
    """Restores SQLite DB snapshot from Supabase Storage on cold container startup."""
    if not is_supabase_configured():
        return False
    target = db_path or DB_PATH
    if target.exists() and target.stat().st_size > 0:
        return False
    blob = download_bytes_from_supabase("state/furniture_hub.db")
    if not blob or not blob.startswith(b"SQLite format 3"):
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(blob)
    return True


def backup_db_to_cloud(db_path: Path | None = None) -> bool:
    """Backs up SQLite DB snapshot to Supabase Storage so Render restarts never lose state."""
    if not is_supabase_configured():
        return False
    src = db_path or DB_PATH
    if not src.exists():
        return False
    try:
        # Use sqlite3 backup API into temp snapshot so WAL state is flushed cleanly
        import sqlite3
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        src_conn = None
        dst_conn = None
        try:
            src_conn = sqlite3.connect(str(src))
            dst_conn = sqlite3.connect(str(tmp_path))
            src_conn.backup(dst_conn)
        finally:
            if dst_conn is not None:
                dst_conn.close()
            if src_conn is not None:
                src_conn.close()
        try:
            data = tmp_path.read_bytes()
        finally:
            tmp_path.unlink(missing_ok=True)

        return upload_bytes_to_supabase(
            "state/furniture_hub.db",
            data,
            content_type="application/x-sqlite3",
        ) is not None
    except Exception:
        return False


def persist_media_file(local_path: Path, folder: str, content_type: str = "image/jpeg") -> str:
    """
    If Supabase Storage is configured, uploads media file and returns its permanent public URL.
    Otherwise returns the local /media/<folder>/<filename> path.
    """
    if is_supabase_configured() and local_path.exists():
        pub_url = upload_bytes_to_supabase(
            f"{folder}/{local_path.name}",
            local_path.read_bytes(),
            content_type=content_type,
        )
        if pub_url:
            return pub_url
    return f"/media/{folder}/{local_path.name}"
