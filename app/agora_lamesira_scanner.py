from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import re
import time
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup

from app.cities import haversine_km, normalize_city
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
    "שידת לילה": ("שידת לילה", "שידות לילה", "שידת מיטה", "שידות מיטה", "שידה ליד המיטה", "שידה קטנה", "שידות קטנות"),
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
    "שולחן אוכל": ("כתיבה", "מחשב", "סלון", "קפה", "החתלה", "איפור", "גיהוץ", "מנורת", "מנורה", "טניס", "פינג פונג", "סנוקר"),
    "כיסא מחשב": ("אוכל", "בר", "תינוק", "בטיחות", "רכב", "אמבטיה"),
    "כיסאות": ("תינוק", "בטיחות", "רכב", "אמבטיה", "גלגלים", "מחשב", "גיימינג", "משרדי", "בר"),
    "כיסאות בר": ("תינוק", "בטיחות", "רכב"),
    "מיטה": ("תינוק", "כלב", "חתול", "בובה", "שיזוף", "עיסוי", "מסאז", "טיפולים", "קוסמטיקה"),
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


def scan_agora_live_with_status(
    furniture_type: str,
    city: str,
    limit: int = 40,
    max_pages: int = 6,
) -> tuple[list[RawMatchInput], str]:
    """
    Live HTTP scanner for agora.co.il (/cache/YYYY-MM/<id>_o.asp) across ALL search result pages
    (&page=1..max_pages) with strict deterministic Hebrew keyword filtering.
    Returns (matches, status_note) so cloud IP geo-blocks are logged explicitly in Audit Log.
    """
    results: list[RawMatchInput] = []
    q = AGORA_SEARCH_TERMS.get(furniture_type, furniture_type.split()[0])
    seen_urls: set[str] = set()
    pages_scanned = 0
    scan_t0 = time.perf_counter()

    session = requests.Session()
    session.headers.update(HTTP_HEADERS)
    try:
        for page in range(1, max_pages + 1):
            if (time.perf_counter() - scan_t0) > 18.0 or len(results) >= limit:
                break
            search_url = f"https://www.agora.co.il/toGet.asp?dealType=1&iseek={quote(q)}"
            if page > 1:
                search_url += f"&page={page}"
            resp = session.get(search_url, timeout=(3.0, 5.5))
            if resp.status_code != 200:
                if page == 1:
                    return results, f"agora=BLOCKED_HTTP_{resp.status_code}"
                break
            pages_scanned += 1
            if not resp.encoding or resp.encoding.lower() in ("iso-8859-1", "latin-1"):
                resp.encoding = resp.apparent_encoding or "utf-8"
            soup = BeautifulSoup(resp.text, "html.parser")
            new_on_page = 0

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
                new_on_page += 1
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

            # Stop paging as soon as there is no link to page+1
            has_next = any(
                f"page={page + 1}" in a["href"]
                for a in soup.find_all("a", href=True)
            )
            if not has_next or (page > 1 and new_on_page == 0):
                break

        status = f"agora=OK({len(results)},p={pages_scanned})" if results else "agora=0_MATCHES_OR_CLOUD_FILTERED"
        return results, status
    except Exception as exc:
        if results:
            return results, f"agora=OK({len(results)},p={pages_scanned})"
        return results, f"agora=ERR({type(exc).__name__})"
    finally:
        session.close()


def scan_agora_live(furniture_type: str, city: str, limit: int = 40) -> list[RawMatchInput]:
    items, _ = scan_agora_live_with_status(furniture_type, city, limit=limit)
    return items


LEMESIRA_SEARCH_QUERIES: dict[str, tuple[str, ...]] = {
    "ספה": ("ספה",),
    "כורסה": ("כורסה", "כורסא"),
    "שולחן סלון": ("שולחן סלון", "שולחן"),
    "שולחן כתיבה": ("שולחן כתיבה", "שולחן"),
    "שולחן אוכל": ("שולחן אוכל", "פינת אוכל"),
    "כיסא מחשב": ("כיסא",),
    "כיסאות": ("כיסאות", "כיסא"),
    "כיסאות בר": ("כיסא בר", "כסא בר", "כיסאות בר"),
    "מיטה": ("מיטה",),
    "שידת לילה": ("שידה",),
    "ארון": ("ארון",),
    "שידה / קומודה": ("שידה", "קומודה"),
    "ספרייה / מדפים": ("ספרייה", "מדפים"),
    "מזנון": ("מזנון", "שידת טלוויזיה"),
    "ארון נעליים / מתלה": ("נעליים", "מתלה"),
    "שטיח": ("שטיח",),
    "מראה": ("מראה",),
    "מנורה / גוף תאורה": ("מנורה", "תאורה"),
    "הדום / פוף": ("פוף", "הדום"),
    "תמונה / ציור לקיר": ("תמונה", "ציור"),
    "רהיטי מרפסת / גינה": ("גינה", "מרפסת"),
    "טלוויזיה": ("טלוויזיה", "טלויזיה"),
}


def _find_lemesira_next_cursor(soup: BeautifulSoup, visited: set[str]) -> str:
    """Finds the next-page cursor link ('לעמוד הבא') on Lemesira search/listings pages safely."""
    candidates: list[tuple[int, str]] = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if "cursor=" not in href:
            continue
        full = urljoin("https://lemesira.co.il/", href)
        if full in visited:
            continue
        txt = a.get_text(" ", strip=True)
        if "הקודם" in txt or "prev" in txt.lower():
            continue
        prio = 0 if ("הבא" in txt or "next" in txt.lower()) else 1
        candidates.append((prio, full))
    if not candidates:
        return ""
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


def scan_lamesira_live_with_status(
    furniture_type: str,
    city: str,
    limit: int = 40,
    max_pages_per_query: int = 10,
) -> tuple[list[RawMatchInput], str]:
    """
    Full-site live HTTP scanner for lemesira.co.il (/listings/<slug>-<id>):
    1. Queries targeted server-side search (?q=<keyword>) and follows ALL cursor pagination links
       ('לעמוד הבא') until the very last relevant listing on the site (up to `limit` items).
    2. Falls back to latest feed (/listings?page=1) only if targeted queries found 0 items.
    All candidates pass strict deterministic Hebrew keyword inclusion/exclusion filtering.
    """
    import threading

    results: list[RawMatchInput] = []
    query_terms = LEMESIRA_SEARCH_QUERIES.get(furniture_type, (furniture_type.split()[0],))
    seen_urls: set[str] = set()
    visited_pages: set[str] = set()
    state_lock = threading.Lock()
    last_err = ""
    pages_scanned = 0
    scan_t0 = time.perf_counter()
    consecutive_net_errs = 0

    def _scrape_cursor_chain(start_url: str, max_hops: int) -> None:
        nonlocal last_err, pages_scanned, consecutive_net_errs
        local_session = requests.Session()
        local_session.headers.update(HTTP_HEADERS)
        next_url = start_url
        hops = 0
        try:
            while next_url and hops < max_hops:
                with state_lock:
                    if len(results) >= limit or next_url in visited_pages or consecutive_net_errs >= 2:
                        break
                    if (time.perf_counter() - scan_t0) > 22.0:
                        break
                    visited_pages.add(next_url)
                hops += 1
                try:
                    resp = local_session.get(next_url, timeout=(3.5, 6.5))
                    with state_lock:
                        consecutive_net_errs = 0
                    if resp.status_code != 200:
                        with state_lock:
                            last_err = f"HTTP_{resp.status_code}"
                        break
                    with state_lock:
                        pages_scanned += 1
                    if not resp.encoding or resp.encoding.lower() in ("iso-8859-1", "latin-1"):
                        resp.encoding = resp.apparent_encoding or "utf-8"
                    soup = BeautifulSoup(resp.text, "html.parser")
                    links_seen_on_page = 0

                    for a in soup.find_all("a", href=True):
                        href = a["href"].strip()
                        if "/listings/" not in href or href.rstrip("/").endswith(("/listings", "/listings/new")):
                            continue
                        full_url = urljoin("https://lemesira.co.il/", href)
                        title = " ".join(a.get_text(" ", strip=True).split())
                        if len(title) < 4 or title in ("חדש", "למסירה", "צפייה", "פרסום מודעה"):
                            continue
                        links_seen_on_page += 1
                        if not _title_matches_category(title, furniture_type):
                            continue
                        card_text = title
                        if a.parent:
                            p_txt = " ".join(a.parent.get_text(" ", strip=True).split())
                            if len(p_txt) <= 260:
                                card_text = p_txt
                        detected_city = normalize_city(card_text) or ""
                        with state_lock:
                            if full_url in seen_urls or len(results) >= limit:
                                continue
                            seen_urls.add(full_url)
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
                                return

                    if links_seen_on_page == 0:
                        break
                    with state_lock:
                        visited_snapshot = set(visited_pages)
                    next_url = _find_lemesira_next_cursor(soup, visited_snapshot)
                except Exception as exc:
                    with state_lock:
                        last_err = type(exc).__name__
                        consecutive_net_errs += 1
                    break
        finally:
            local_session.close()

    if len(query_terms) > 1:
        with ThreadPoolExecutor(max_workers=min(2, len(query_terms))) as qpool:
            futs = [
                qpool.submit(
                    _scrape_cursor_chain,
                    f"https://lemesira.co.il/listings?q={quote(term)}",
                    max_pages_per_query,
                )
                for term in query_terms
            ]
            for fut in futs:
                try:
                    fut.result()
                except Exception:
                    pass
    else:
        for term in query_terms:
            if len(results) >= limit or (time.perf_counter() - scan_t0) > 22.0:
                break
            _scrape_cursor_chain(f"https://lemesira.co.il/listings?q={quote(term)}", max_pages_per_query)

    if not results and consecutive_net_errs < 2:
        _scrape_cursor_chain("https://lemesira.co.il/listings?page=1", 1)

    status = (
        f"lemesira=OK({len(results)},p={pages_scanned})"
        if results
        else f"lemesira=0_MATCHES({last_err or 'empty'})"
    )
    return results, status


def scan_lamesira_live(furniture_type: str, city: str, limit: int = 40) -> list[RawMatchInput]:
    items, _ = scan_lamesira_live_with_status(furniture_type, city, limit=limit)
    return items


def run_local_live_scan_with_diagnostics(
    furniture_type: str,
    city: str,
    limit_per_site: int = 40,
) -> tuple[list[RawMatchInput], str]:
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(scan_agora_live_with_status, furniture_type, city, limit_per_site)
        fut_l = pool.submit(scan_lamesira_live_with_status, furniture_type, city, limit_per_site)
        a_items, a_stat = fut_a.result()
        l_items, l_stat = fut_l.result()
    combined = a_items + l_items

    # Prioritize nearest cities first so the user sees local items streaming into the Gallery within seconds!
    user_norm_city = normalize_city(city) or city

    def _sort_key(item: RawMatchInput) -> tuple[int, float]:
        if item.raw_city and user_norm_city:
            d = haversine_km(user_norm_city, item.raw_city)
            if d is not None:
                return (0, d)
        return (1, 9999.0)

    combined.sort(key=_sort_key)
    return combined, f"{a_stat} | {l_stat}"


def run_local_live_scan(furniture_type: str, city: str) -> list[RawMatchInput]:
    items, _ = run_local_live_scan_with_diagnostics(furniture_type, city)
    return items
