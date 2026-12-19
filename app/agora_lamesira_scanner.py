from __future__ import annotations

import re
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup

from app.cities import normalize_city
from app.process2_enricher import HTTP_HEADERS, RawMatchInput

# Plural/search keyword helpers for Agora's iseek parameter
AGORA_SEARCH_TERMS = {
    "ספה": "ספות",
    "כורסה": "כורסא",
    "שולחן סלון": "שולחן",
    "שולחן כתיבה": "שולחן",
    "שולחן אוכל": "פינת אוכל",
    "כיסא מחשב": "כיסא",
    "כיסאות": "כיסא",
    "מיטה": "מיטה",
    "ארון": "ארון",
    "שידה / קומודה": "שידה",
    "ספרייה / מדפים": "מדפים",
    "מזנון": "מזנון",
}

FURNITURE_KEYWORDS = {
    "ספה": ("ספה", "ספות", "ספת", "סלון", "רביצה", "כורס"),
    "כורסה": ("כורס", "ספה", "הדום"),
    "שולחן סלון": ("שולחן", "סלון", "קפה"),
    "שולחן כתיבה": ("שולחן", "כתיבה", "מחשב", "עבודה", "משרד"),
    "שולחן אוכל": ("שולחן", "אוכל", "פינת אוכל"),
    "כיסא מחשב": ("כיסא", "כסא", "מחשב", "משרד"),
    "כיסאות": ("כיסא", "כסא", "שרפרף"),
    "מיטה": ("מיטה", "מיטת", "מזרן", "מזרון"),
    "ארון": ("ארון", "ארונית", "מלתחה"),
    "שידה / קומודה": ("שידה", "קומודה", "שידת", "מגירות", "ארונית"),
    "ספרייה / מדפים": ("ספרי", "מדף", "מדפים", "כוננית", "כונניות"),
    "מזנון": ("מזנון", "שידת טלוויזיה", "ויטרינה"),
}


def scan_agora_live_with_status(furniture_type: str, city: str, limit: int = 5) -> tuple[list[RawMatchInput], str]:
    """
    Live HTTP scanner for agora.co.il (/cache/YYYY-MM/<id>_o.asp).
    Returns (matches, status_note) so cloud IP geo-blocks are logged explicitly in Audit Log.
    """
    results: list[RawMatchInput] = []
    q = AGORA_SEARCH_TERMS.get(furniture_type, furniture_type.split()[0])
    keywords = FURNITURE_KEYWORDS.get(furniture_type, (furniture_type.split()[0],))
    search_url = f"https://www.agora.co.il/toGet.asp?dealType=1&iseek={quote(q)}"
    try:
        resp = requests.get(search_url, headers=HTTP_HEADERS, timeout=14)
        if resp.status_code != 200:
            return results, f"agora=BLOCKED_HTTP_{resp.status_code}"
        resp.encoding = resp.apparent_encoding or "utf-8"
        soup = BeautifulSoup(resp.text, "html.parser")
        seen_urls: set[str] = set()

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not re.search(r"/cache/\d{4}-\d{2}/\d+_o\.asp", href):
                continue
            full_url = urljoin("https://www.agora.co.il/", href)
            if full_url in seen_urls:
                continue
            title = " ".join(a.get_text(" ", strip=True).split())
            if len(title) < 2:
                continue
            if not any(kw in title for kw in keywords):
                continue
            seen_urls.add(full_url)
            parent_text = a.parent.get_text(" ", strip=True) if a.parent else ""
            detected_city = normalize_city(parent_text) or ""
            match_level = "גבוהה" if furniture_type.split()[0][:3] in title else "בינונית"
            results.append(
                RawMatchInput(
                    source_site="אגורה",
                    title=title[:120],
                    raw_city=detected_city,
                    style_match_level=match_level,
                    listing_url=full_url,
                    price_ils=0,
                )
            )
            if len(results) >= limit:
                break
        status = f"agora=OK({len(results)})" if results else "agora=0_MATCHES_OR_CLOUD_FILTERED"
        return results, status
    except Exception as exc:
        return results, f"agora=ERR({type(exc).__name__})"


def scan_agora_live(furniture_type: str, city: str, limit: int = 5) -> list[RawMatchInput]:
    items, _ = scan_agora_live_with_status(furniture_type, city, limit=limit)
    return items


def scan_lamesira_live_with_status(furniture_type: str, city: str, limit: int = 5) -> tuple[list[RawMatchInput], str]:
    """
    Live HTTP scanner for lemesira.co.il (/listings/<slug>-<id>) across pages 1-3
    with deterministic Hebrew keyword relevance filtering.
    """
    results: list[RawMatchInput] = []
    keywords = FURNITURE_KEYWORDS.get(furniture_type, (furniture_type.split()[0],))
    seen_urls: set[str] = set()
    last_err = ""

    for page in (1, 2, 3):
        search_url = f"https://lemesira.co.il/listings?page={page}"
        try:
            resp = requests.get(search_url, headers=HTTP_HEADERS, timeout=14)
            if resp.status_code != 200:
                last_err = f"HTTP_{resp.status_code}"
                continue
            resp.encoding = resp.apparent_encoding or "utf-8"
            soup = BeautifulSoup(resp.text, "html.parser")

            for a in soup.find_all("a", href=True):
                href = a["href"].strip()
                if "/listings/" not in href or href.rstrip("/").endswith(("/listings", "/listings/new")):
                    continue
                full_url = urljoin("https://lemesira.co.il/", href)
                title = " ".join(a.get_text(" ", strip=True).split())
                if len(title) < 4 or title in ("חדש", "למסירה", "צפייה"):
                    continue
                if full_url in seen_urls:
                    continue
                if not any(kw in title for kw in keywords):
                    continue
                seen_urls.add(full_url)
                parent_text = a.parent.parent.get_text(" ", strip=True) if (a.parent and a.parent.parent) else ""
                detected_city = normalize_city(parent_text) or ""
                match_level = "גבוהה" if furniture_type.split()[0][:3] in title else "בינונית"
                results.append(
                    RawMatchInput(
                        source_site="למסירה",
                        title=title[:120],
                        raw_city=detected_city,
                        style_match_level=match_level,
                        listing_url=full_url,
                        price_ils=0,
                    )
                )
                if len(results) >= limit:
                    return results, f"lemesira=OK({len(results)})"
        except Exception as exc:
            last_err = type(exc).__name__
            continue

    status = f"lemesira=OK({len(results)})" if results else f"lemesira=0_MATCHES({last_err or 'empty'})"
    return results, status


def scan_lamesira_live(furniture_type: str, city: str, limit: int = 5) -> list[RawMatchInput]:
    items, _ = scan_lamesira_live_with_status(furniture_type, city, limit=limit)
    return items


def run_local_live_scan_with_diagnostics(furniture_type: str, city: str) -> tuple[list[RawMatchInput], str]:
    a_items, a_stat = scan_agora_live_with_status(furniture_type, city, limit=5)
    l_items, l_stat = scan_lamesira_live_with_status(furniture_type, city, limit=5)
    return a_items + l_items, f"{a_stat} | {l_stat}"


def run_local_live_scan(furniture_type: str, city: str) -> list[RawMatchInput]:
    items, _ = run_local_live_scan_with_diagnostics(furniture_type, city)
    return items
