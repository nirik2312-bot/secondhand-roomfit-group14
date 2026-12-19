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
    "כיסאות בר": "כיסא בר",
    "מיטה": "מיטה",
    "שידת לילה": "שידה",
    "ארון": "ארון",
    "שידה / קומודה": "שידה",
    "ספרייה / מדפים": "מדפים",
    "מזנון": "מזנון",
    "ארון נעליים / מתלה": "ארון נעליים",
    "שטיח": "שטיח",
    "מראה": "מראה",
    "מנורה / גוף תאורה": "מנורה",
    "הדום / פוף": "פוף",
    "תמונה / ציור לקיר": "תמונה",
    "רהיטי מרפסת / גינה": "גינה",
    "טלוויזיה": "טלויזיה",
}

FURNITURE_KEYWORDS = {
    "ספה": ("ספה", "ספות", "ספת", "סלון", "רביצה"),
    "כורסה": ("כורסה", "כורסא", "כורסאות", "כורסת", "הדום"),
    "שולחן סלון": ("שולחן סלון", "שולחן קפה", "שולחן צד", "שולחנות צד", "שולחן", "שולחנות"),
    "שולחן כתיבה": ("שולחן כתיבה", "שולחן מחשב", "שולחן עבודה", "שולחן משרדי", "שולחן"),
    "שולחן אוכל": ("שולחן אוכל", "פינת אוכל", "שולחן מטבח"),
    "כיסא מחשב": ("כיסא מחשב", "כסא מחשב", "כיסא משרדי", "כסא משרדי", "כיסא גיימינג", "כסא גיימינג"),
    "כיסאות": ("כיסא", "כסא", "כיסאות", "כסאות", "שרפרף", "שרפרפים"),
    "כיסאות בר": ("כיסא בר", "כסא בר", "כיסאות בר", "כסאות בר"),
    "מיטה": ("מיטה", "מיטת", "מיטות", "מזרן", "מזרון"),
    "שידת לילה": ("שידת לילה", "שידות לילה", "שידת מיטה", "שידות מיטה", "שידה ליד המיטה", "שידה קטנה"),
    "ארון": ("ארון", "ארונית", "ארונות", "מלתחה"),
    "שידה / קומודה": ("שידה", "שידות", "קומודה", "שידת", "מגירות"),
    "ספרייה / מדפים": ("ספרייה", "ספריה", "מדף", "מדפים", "כוננית", "כונניות"),
    "מזנון": ("מזנון", "שידת טלוויזיה", "שידת טלויזיה", "ויטרינה"),
    "ארון נעליים / מתלה": ("ארון נעליים", "ארונית נעליים", "מעמד נעליים", "מתלה מעילים", "מתלה בגדים", "מתלה כניסה", "קולב עומד", "קונסולה"),
    "שטיח": ("שטיח", "שטיחים", "שטיחון"),
    "מראה": ("מראה", "מראות"),
    "מנורה / גוף תאורה": ("מנורה", "מנורת", "מנורות", "גוף תאורה", "גופי תאורה", "אהיל", "עמוד תאורה", "תאורה"),
    "הדום / פוף": ("הדום", "הדומים", "פוף", "פופים"),
    "תמונה / ציור לקיר": ("תמונה", "תמונות", "ציור", "ציורים", "קנבס", "מסגרת לתמונה"),
    "רהיטי מרפסת / גינה": ("מרפסת", "גינה", "פינת ישיבה", "שולחן גינה", "כיסא גינה", "כסא גינה", "ערסל", "נדנדה"),
    "טלוויזיה": ("טלוויזיה", "טלויזיה", "טלוויזיות", "טלויזיות"),
}

# Deterministic negative keywords to block cross-category false positives (e.g. bookshelf-desk or lamp in coffee-table search)
FURNITURE_EXCLUDE_KEYWORDS = {
    "ספה": ("שולחן", "מזנון", "ספרייה", "ספריה", "ארון", "שטיח", "וילון"),
    "כורסה": ("שולחן", "ארון", "ספרייה", "ספריה"),
    "שולחן סלון": ("כתיבה", "מחשב", "משרד", "אוכל", "פינת אוכל", "מטבח", "ספרייה", "ספריה", "איפור", "החתלה", "טניס", "פינג פונג", "סנוקר", "גיהוץ", "מנורת", "מנורה", "מעמד", "משטח"),
    "שולחן כתיבה": ("סלון", "קפה", "אוכל", "פינת אוכל", "החתלה", "איפור", "גיהוץ", "מנורת", "מנורה"),
    "שולחן אוכל": ("כתיבה", "מחשב", "סלון", "קפה", "החתלה", "איפור", "גיהוץ", "מנורת", "מנורה"),
    "כיסא מחשב": ("אוכל", "בר", "תינוק", "בטיחות", "רכב", "אמבטיה"),
    "כיסאות": ("תינוק", "בטיחות", "רכב", "אמבטיה", "גלגלים"),
    "כיסאות בר": ("תינוק", "בטיחות", "רכב"),
    "מיטה": ("תינוק", "כלב", "חתול", "בובה"),
    "שידת לילה": ("החתלה", "טלוויזיה", "טלויזיה"),
    "ארון": ("חשמל", "תקשורת", "מפתחות", "נעליים"),
    "שידה / קומודה": ("החתלה",),
    "ספרייה / מדפים": (),
    "מזנון": (),
    "ארון נעליים / מתלה": ("קולבים", "כביסה", "מגבות", "מגבת", "מפתחות", "אופניים", "טלוויזיה", "טלויזיה", "גיטרה"),
    "שטיח": ("רכב", "אמבטיה", "מקלחת", "יוגה", "פעילות", "תינוק", "עכבר", "ריקוד", "מנגן", "דשא", "סינטטי"),
    "מראה": ("רכב", "אופנוע", "אופניים", "ארון", "שידה", "קומודה", "איפור קטנה", "במראה", "למראה", "ספה", "שולחן", "מיטה", "כיסא", "כורסה", "מזנון"),
    "מנורה / גוף תאורה": ("רכב", "אופניים", "נורה בלבד", "פנס", "לילה לתינוק", "אקווריום", "מקלדת", "גיימינג", "מחשב"),
    "הדום / פוף": ("תינוק",),
    "תמונה / ציור לקיר": ("אלבום", "ללא תמונה", "ללא תמונות", "כמו בתמונה", "תמונות בפרטי", "תמונה בפרטי", "בוואטסאפ", "מצלמה", "ספר", "ספה", "ארון", "שולחן", "מיטה", "כיסא", "כורסה", "מזנון", "שידה"),
    "רהיטי מרפסת / גינה": ("צינור", "ממטרה", "מכסחת", "דשן", "אדמה", "עציץ", "אדנית", "אדניות", "כלי עבודה", "דשא", "מנגל", "גריל", "בריכה", "בגד", "נעלי", "כלב", "חתול"),
    "טלוויזיה": ("שידת", "מזנון", "זרוע", "מתקן", "שלט", "כבל", "ממיר", "אנטנה"),
}


# Global negative keywords: block "Wanted" ads, baby gear & small accessories/parts across ALL categories
GLOBAL_EXCLUDE_KEYWORDS = (
    "מחפש ",
    "מחפשת ",
    "דרוש ",
    "דרושה ",
    "זקוק ",
    "זקוקה ",
    "כיסוי ל",
    "כיסויים ל",
    "כרית ל",
    "כריות ל",
    "מפת שולחן",
    "מפה ל",
    "רגל ל",
    "רגליים ל",
    "ידית ל",
    "ידיות ל",
    "זכוכית בלבד",
    "חלקי חילוף",
    "מתאם ",
    "מתאמים ",
    "עגלת ",
    "סלקל",
    "צעצוע",
    "תחפושת",
)


def _title_matches_category(title: str, furniture_type: str) -> bool:
    """Deterministic word-boundary inclusion + exclusion keyword gate (blocks Wanted ads, baby gear & lamps)."""
    norm_title = re.sub(r"[־\-–/+]+", " ", title)
    t = f" {norm_title.strip()} "
    if any(g in t for g in GLOBAL_EXCLUDE_KEYWORDS):
        return False
    keywords = FURNITURE_KEYWORDS.get(furniture_type, (furniture_type.split()[0],))
    excludes = FURNITURE_EXCLUDE_KEYWORDS.get(furniture_type, ())
    has_kw = any(
        re.search(rf"(?:^|[\s,.:;()\"'])[בוהלמכש]?{re.escape(kw)}(?:$|[\s,.:;()\"'!?])", norm_title)
        for kw in keywords
    )
    if not has_kw:
        return False
    if any(ex in norm_title for ex in excludes):
        return False
    return True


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
        resp = requests.get(search_url, headers=HTTP_HEADERS, timeout=10)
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
            if not _title_matches_category(title, furniture_type):
                continue
            seen_urls.add(full_url)
            parent_text = a.parent.get_text(" ", strip=True) if a.parent else ""
            detected_city = normalize_city(parent_text) or ""
            results.append(
                RawMatchInput(
                    source_site="אגורה",
                    title=title[:120],
                    raw_city=detected_city,
                    style_match_level="בינונית",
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

    session = requests.Session()
    session.headers.update(HTTP_HEADERS)
    try:
        for page in (1, 2, 3, 4, 5, 6):
            search_url = f"https://lemesira.co.il/listings?page={page}"
            try:
                resp = session.get(search_url, timeout=8)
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
                    if not _title_matches_category(title, furniture_type):
                        continue
                    seen_urls.add(full_url)
                    # Inspect only this card's own text (never climb to a multi-card grid container!)
                    card_text = title
                    if a.parent:
                        p_txt = " ".join(a.parent.get_text(" ", strip=True).split())
                        if len(p_txt) <= 260:
                            card_text = p_txt
                    detected_city = normalize_city(card_text) or ""
                    results.append(
                        RawMatchInput(
                            source_site="למסירה",
                            title=title[:120],
                            raw_city=detected_city,
                            style_match_level="בינונית",
                            listing_url=full_url,
                            price_ils=0,
                        )
                    )
                    if len(results) >= limit:
                        return results, f"lemesira=OK({len(results)})"
            except Exception as exc:
                last_err = type(exc).__name__
                continue
    finally:
        session.close()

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
