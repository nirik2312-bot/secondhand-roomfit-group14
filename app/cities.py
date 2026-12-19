from __future__ import annotations

import math
from typing import Optional, Tuple

# Deterministic coordinate lookup table for Israeli cities (lat, lon)
ISRAEL_CITIES: dict[str, Tuple[float, float]] = {
    "באר שבע": (31.252973, 34.791462),
    "תל אביב-יפו": (32.085300, 34.781769),
    "תל אביב": (32.085300, 34.781769),
    "ירושלים": (31.768319, 35.213710),
    "חיפה": (32.794044, 34.989571),
    "ראשון לציון": (31.973001, 34.792501),
    "פתח תקווה": (32.084041, 34.887762),
    "אשדוד": (31.804381, 34.655314),
    "נתניה": (32.321458, 34.853196),
    "חולון": (32.015833, 34.787384),
    "בני ברק": (32.083333, 34.833333),
    "רמת גן": (32.068424, 34.824785),
    "גבעתיים": (32.071667, 34.810278),
    "אשקלון": (31.668789, 34.574252),
    "רחובות": (31.892773, 34.811272),
    "בת ים": (32.017136, 34.745441),
    "הרצליה": (32.162413, 34.844675),
    "כפר סבא": (32.175000, 34.906944),
    "רעננה": (32.184781, 34.871326),
    "מודיעין": (31.890312, 35.010402),
    "לוד": (31.951400, 34.895300),
    "רמלה": (31.929200, 34.865600),
    "נס ציונה": (31.929330, 34.798680),
    "יבנה": (31.877950, 34.739830),
    "קריית גת": (31.610000, 34.764200),
    "אופקים": (31.314100, 34.620300),
    "נתיבות": (31.423100, 34.589100),
    "שדרות": (31.525000, 34.596900),
    "דימונה": (31.069500, 35.033200),
    "ערד": (31.258800, 35.212800),
    "עומר": (31.264700, 34.848200),
    "להבים": (31.372800, 34.816200),
    "מיתר": (31.326400, 34.937800),
    "אילת": (29.557669, 34.951925),
    "חדרה": (32.434046, 34.919652),
    "עפולה": (32.607900, 35.289700),
    "נצרת": (32.699635, 35.303546),
    "עכו": (32.927770, 35.081670),
    "נהריה": (33.008900, 35.098100),
    "קריית ביאליק": (32.827500, 35.085800),
    "קריית מוצקין": (32.837100, 35.077600),
    "קריית ים": (32.849300, 35.068900),
    "קריית אתא": (32.811500, 35.113200),
    "כרמיאל": (32.919900, 35.290100),
    "טבריה": (32.792210, 35.531240),
    "הוד השרון": (32.150000, 34.883333),
    "ראש העין": (32.095600, 34.956600),
    "קריית אונו": (32.063600, 34.855300),
    "אור יהודה": (32.029200, 34.857900),
    "יהוד": (32.033300, 34.883300),
    "שוהם": (31.998600, 34.945600),
    "גדרה": (31.814600, 34.779400),
    "בית שמש": (31.747000, 34.988100),
}

# Canonical UI city list (deduplicated)
UI_CITIES = sorted([c for c in ISRAEL_CITIES.keys() if c != "תל אביב"])


def normalize_city(raw_city: str) -> Optional[str]:
    """Deterministically normalize a Hebrew city name against ISRAEL_CITIES."""
    if not raw_city:
        return None
    cleaned = (
        raw_city.strip()
        .replace("״", '"')
        .replace("'", "")
        .replace("–", "-")
        .replace("קרית ", "קריית ")
        .replace("פתח תקוה", "פתח תקווה")
        .replace("פתח-תקווה", "פתח תקווה")
        .replace("באר-שבע", "באר שבע")
        .replace("תל-אביב", "תל אביב")
    )
    if cleaned in ISRAEL_CITIES:
        return "תל אביב-יפו" if cleaned == "תל אביב" else cleaned
    for city in ISRAEL_CITIES:
        if city in cleaned or cleaned in city:
            return "תל אביב-יפו" if city == "תל אביב" else city
    return None


def haversine_km(city_a: str, city_b: str) -> Optional[float]:
    """Pure deterministic Haversine distance in km between two Israeli cities."""
    ca = normalize_city(city_a)
    cb = normalize_city(city_b)
    if not ca or not cb:
        return None
    lat1, lon1 = ISRAEL_CITIES[ca]
    lat2, lon2 = ISRAEL_CITIES[cb]
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return round(r * c, 1)


def estimate_delivery_cost_ils(
    distance_km: float,
    size_class: str,
    floor_no_elevator: bool,
) -> int:
    """
    Pure deterministic logistics cost model (ILS):
    - Base by item size: קטן=0 (fits in car), בינוני=120, גדול=250
    - Distance surcharge: <=10km: 0, 10-30km: 80, 30-70km: 160, >70km: 280
      (for small items carried in private car: fuel estimate = round(distance_km * 1.4))
    - Stairs surcharge (no elevator & non-small): +70 ILS
    """
    if size_class == "קטן":
        return int(round(distance_km * 1.4))

    base = 120 if size_class == "בינוני" else 250
    if distance_km <= 10:
        dist_fee = 0
    elif distance_km <= 30:
        dist_fee = 80
    elif distance_km <= 70:
        dist_fee = 160
    else:
        dist_fee = 280

    stairs_fee = 70 if floor_no_elevator else 0
    return int(base + dist_fee + stairs_fee)


def calculate_fit_score_breakdown(
    style_match_level: str,
    distance_km: float,
    item_condition: str,
    has_valid_image: bool,
) -> dict[str, int]:
    """Deterministic DSS score breakdown (0-100) for full UI transparency."""
    style_map = {"גבוהה": 45, "בינונית": 30, "נמוכה": 15}
    style_pts = style_map.get(style_match_level.strip(), 25)

    if distance_km <= 5:
        dist_pts = 35
    elif distance_km <= 15:
        dist_pts = 30
    elif distance_km <= 35:
        dist_pts = 22
    elif distance_km <= 70:
        dist_pts = 12
    else:
        dist_pts = 4

    cond_map = {"כמו חדש": 15, "טוב": 12, "לא צוין": 9, "דורש תיקון": 4}
    cond_pts = cond_map.get(item_condition, 9)

    img_pts = 5 if has_valid_image else 0
    total = max(0, min(100, int(style_pts + dist_pts + cond_pts + img_pts)))
    return {
        "style_pts": style_pts,
        "distance_pts": dist_pts,
        "condition_pts": cond_pts,
        "image_pts": img_pts,
        "total": total,
    }


def calculate_fit_score(
    style_match_level: str,
    distance_km: float,
    item_condition: str,
    has_valid_image: bool,
) -> int:
    return calculate_fit_score_breakdown(
        style_match_level=style_match_level,
        distance_km=distance_km,
        item_condition=item_condition,
        has_valid_image=has_valid_image,
    )["total"]
