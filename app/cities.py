from __future__ import annotations

import math
import re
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
    "גן יבנה": (31.787500, 34.706100),
    "מזכרת בתיה": (31.853600, 34.846100),
    "קריית מלאכי": (31.729200, 34.746100),
    "קריית עקרון": (31.863900, 34.822800),
    "רמת השרון": (32.146100, 34.839400),
    "גבעת שמואל": (32.078100, 34.847500),
    "פרדס חנה": (32.471100, 34.967500),
    "בנימינה": (32.521900, 34.945300),
    "זכרון יעקב": (32.570800, 34.951900),
    "יקנעם": (32.659400, 35.109700),
    "נשר": (32.766700, 35.033300),
    "טירת כרמל": (32.761100, 34.971900),
    "צפת": (32.964600, 35.496000),
    "קריית שמונה": (33.207500, 35.569700),
    "מעלה אדומים": (31.777500, 35.297800),
    "אריאל": (32.106500, 35.184400),
    "כפר יונה": (32.316700, 34.933300),
    "אבן יהודה": (32.269700, 34.887800),
    "תל מונד": (32.250000, 34.916700),
    "בית שמש": (31.747000, 34.988100),
    "באר יעקב": (31.942200, 34.835800),
    "גני תקווה": (32.060000, 34.871900),
    "קריית טבעון": (32.722200, 35.127800),
    "מגדל העמק": (32.675600, 35.240300),
    "רמת ישי": (32.704700, 35.170600),
    "קדימה צורן": (32.276700, 34.912500),
    "חריש": (32.459700, 35.043900),
    "עתלית": (32.687500, 34.938900),
    "ירוחם": (30.987800, 34.931700),
    "מצפה רמון": (30.610000, 34.801700),
    "אלעד": (32.052200, 34.951100),
    "אור עקיבא": (32.506900, 34.920600),
    "בית שאן": (32.497200, 35.497500),
    "יקנעם עילית": (32.659400, 35.109700),
    "מודיעין עילית": (31.933300, 35.043900),
    "מעלות תרשיחא": (33.016700, 35.270800),
    "שפרעם": (32.805600, 35.169400),
    "טירה": (32.234200, 34.950300),
    "כפר שמריהו": (32.186900, 34.822200),
    "בית דגן": (32.002800, 34.829400),
    "אזור": (32.023900, 34.806400),
    "תל שבע": (31.249400, 34.856100),
    "רהט": (31.392500, 34.754400),
    # Additional Israeli towns, suburbs, moshavim & kibbutzim frequently appearing on Agora / Lemesira
    "מבשרת ציון": (31.801700, 35.156100),
    "הר גילה": (31.723300, 35.166700),
    "מעיין צבי": (32.567800, 34.941100),
    "בני דרור": (32.261100, 34.896100),
    "אלונים": (32.720000, 35.144400),
    "צור הדסה": (31.716700, 35.095800),
    "אפרת": (31.653600, 35.148900),
    "גבעת זאב": (31.860300, 35.170000),
    "ביתר עילית": (31.700000, 35.116700),
    "נוף הגליל": (32.708300, 35.324700),
    "ראש פינה": (32.968900, 35.542500),
    "חצור הגלילית": (32.981400, 35.548900),
    "קצרין": (32.991700, 35.691400),
    "כפר ורדים": (32.993600, 35.276400),
    "קיסריה": (32.500000, 34.900000),
    "גבעת עדה": (32.517200, 35.002200),
    "פרדסיה": (32.305600, 34.908900),
    "סביון": (32.047200, 34.876700),
    "רשפון": (32.201900, 34.825600),
    "שפיים": (32.216700, 34.828100),
    "געש": (32.228600, 34.825300),
    "בית יצחק": (32.327800, 34.891900),
    "שלומי": (33.074700, 35.143600),
    "כוכב יאיר": (32.223600, 34.996700),
    "צור יגאל": (32.229200, 34.991400),
    "אורנית": (32.133300, 34.993600),
    "אלפי מנשה": (32.170300, 35.016100),
    "אלקנה": (32.109700, 35.034200),
    "שערי תקווה": (32.123300, 35.025800),
    "קרני שומרון": (32.172200, 35.095600),
    "בני ציון": (32.222500, 34.870300),
    "בצרה": (32.214700, 34.872500),
    "נורדיה": (32.313100, 34.897500),
    "כפר ויתקין": (32.379200, 34.878100),
    "מכמורת": (32.408300, 34.871400),
    "מעגן מיכאל": (32.556700, 34.916900),
    "שדות ים": (32.491700, 34.890300),
    "גבעת ברנר": (31.862800, 34.802200),
    "נען": (31.883300, 34.859200),
    "מוצא": (31.793100, 35.166900),
    "אבו גוש": (31.805800, 35.109200),
    "שורש": (31.795000, 35.064200),
    "כפר עציון": (31.648600, 35.116700),
    "אלון שבות": (31.656400, 35.125800),
    "תקוע": (31.652800, 35.228900),
    "כפר אדומים": (31.825600, 35.337500),
    "שדה בוקר": (30.873600, 34.793600),
    "חצרים": (31.239200, 34.715300),
    "ניצן": (31.741700, 34.633100),
    "באר טוביה": (31.734700, 34.725000),
    "קדרון": (31.820800, 34.797200),
    "בני עייש": (31.781900, 34.756400),
    "יבנאל": (32.707200, 35.505000),
    "דגניה": (32.708300, 35.575000),
    "נהלל": (32.690300, 35.196900),
    "עין חרוד": (32.561400, 35.390000),
    "נופית": (32.755600, 35.146400),
    "שמשית": (32.736400, 35.202200),
    "תמרת": (32.704200, 35.224400),
    "רכסים": (32.748600, 35.098900),
    "יגור": (32.740600, 35.076900),
    "שבי ציון": (32.980600, 35.083600),
    "כברי": (33.016900, 35.146400),
    "יודפת": (32.838900, 35.274700),
    "כפר תבור": (32.686900, 35.420300),
    "גבעת חיים": (32.394400, 34.930800),
    "עין ורד": (32.266900, 34.936900),
    "כפר הס": (32.244200, 34.938100),
    "חרות": (32.249200, 34.922500),
    "משמרת": (32.238900, 34.936700),
    "כפר בילו": (31.871900, 34.819400),
    "ניר צבי": (31.957500, 34.855600),
    "גני יוחנן": (31.868900, 34.844200),
    "עשרת": (31.825300, 34.749700),
    "אבן שמואל": (31.577800, 34.777500),
    "רמת אפעל": (32.046900, 34.843900),
    "נווה מונוסון": (32.028900, 34.882500),
    "נחושה": (31.621400, 34.940800),
}

CITY_ALIASES: dict[str, str] = {
    'ת"א': "תל אביב-יפו",
    "תל אביב יפו": "תל אביב-יפו",
    "תל אביב - יפו": "תל אביב-יפו",
    "תל אביב": "תל אביב-יפו",
    "יפו": "תל אביב-יפו",
    "רמת אביב": "תל אביב-יפו",
    'ב"ש': "באר שבע",
    'ראשל"צ': "ראשון לציון",
    'פ"ת': "פתח תקווה",
    "י-ם": "ירושלים",
    "טירת הכרמל": "טירת כרמל",
    "פרדס חנה כרכור": "פרדס חנה",
    "פרדס חנה-כרכור": "פרדס חנה",
    "יהוד מונוסון": "יהוד",
    "יהוד-מונוסון": "יהוד",
    "מודיעין מכבים רעות": "מודיעין",
    "מודיעין-מכבים-רעות": "מודיעין",
    "קדימה-צורן": "קדימה צורן",
    "קריית חיים": "חיפה",
    "מעין צבי": "מעיין צבי",
    "נצרת עילית": "נוף הגליל",
    "בנימינה גבעת עדה": "בנימינה",
    "בנימינה-גבעת עדה": "בנימינה",
    "כוכב יאיר צור יגאל": "כוכב יאיר",
    "כוכב יאיר-צור יגאל": "כוכב יאיר",
    "מבשרת": "מבשרת ציון",
    "טבעון": "קריית טבעון",
    "אור יהודה-נווה מונוסון": "אור יהודה",
}

# Canonical UI city list (deduplicated)
UI_CITIES = sorted([c for c in ISRAEL_CITIES.keys() if c != "תל אביב"])


def normalize_city(raw_city: str) -> Optional[str]:
    """Deterministically normalize a Hebrew city name against ISRAEL_CITIES (strict word boundaries, no false partial matches)."""
    if not raw_city:
        return None
    cleaned = (
        raw_city.strip()
        .replace("״", '"')
        .replace("'", "")
        .replace("–", "-")
        .replace("־", "-")
        .replace("קרית ", "קריית ")
        .replace("פתח תקוה", "פתח תקווה")
        .replace("פתח-תקווה", "פתח תקווה")
        .replace("באר-שבע", "באר שבע")
        .replace("תל-אביב", "תל אביב")
    )
    cleaned = " ".join(cleaned.split())
    if cleaned in CITY_ALIASES:
        return CITY_ALIASES[cleaned]
    if cleaned in ISRAEL_CITIES:
        return "תל אביב-יפו" if cleaned == "תל אביב" else cleaned

    # Check explicit aliases first (longest first, word-boundary safe)
    for alias in sorted(CITY_ALIASES.keys(), key=len, reverse=True):
        pat = rf"(?:^|[\s,·.\-:/()\"'•])[במלכה]?{re.escape(alias)}(?:$|[\s,·.\-:/()\"'•!?])"
        if re.search(pat, cleaned):
            return CITY_ALIASES[alias]

    # Match longest canonical city name first with Hebrew word/prefix boundary (prevents "לוד" inside "קלוד" or "קריית" -> wrong city)
    for city in sorted(ISRAEL_CITIES.keys(), key=len, reverse=True):
        pat = rf"(?:^|[\s,·.\-:/()\"'•])[במלכה]?{re.escape(city)}(?:$|[\s,·.\-:/()\"'•!?])"
        if re.search(pat, cleaned):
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
    style_match_level: str = "בינונית",
    distance_km: float = 0.0,
    item_condition: str = "לא צוין",
    has_valid_image: bool = True,
    color_match: str = "",
    shape_match: str = "",
    material_style_match: str = "",
    has_inspiration: bool = True,
    has_dimensions: bool = False,
    description_len: int = 0,
) -> dict[str, int | str]:
    """
    Pure Deterministic DSS Score Breakdown (0-100) — ZERO distance penalty!
    Mode 1 (with inspiration photo): Visual fit vs inspiration photo:
      - Color & tone: up to 35 | Shape & silhouette: up to 35 | Material & style: up to 25 | Verified photo: 5
    Mode 2 (general search without inspiration photo): Listing quality & completeness:
      - Condition: up to 45 | Verified photo: 30 | Full dimensions listed: 15 | Detailed description: 10
    """
    _ = distance_km
    if not has_inspiration:
        cond_map = {"כמו חדש": 45, "טוב": 35, "לא צוין": 25, "דורש תיקון": 10}
        cond_pts = cond_map.get((item_condition or "לא צוין").strip(), 25)
        img_pts = 30 if has_valid_image else 0
        specs_pts = 15 if has_dimensions else 0
        detail_pts = 10 if description_len >= 40 else (5 if description_len >= 15 else 0)
        total = max(0, min(100, int(cond_pts + img_pts + specs_pts + detail_pts)))
        return {
            "mode": "general",
            "condition_pts": cond_pts,
            "image_pts": img_pts,
            "specs_pts": specs_pts,
            "detail_pts": detail_pts,
            "total": total,
        }

    fallback_level = (style_match_level or "בינונית").strip()
    eff_color = (color_match or fallback_level).strip()
    eff_shape = (shape_match or fallback_level).strip()
    eff_mat = (material_style_match or fallback_level).strip()

    color_map = {"גבוהה": 35, "בינונית": 20, "נמוכה": 5}
    shape_map = {"גבוהה": 35, "בינונית": 20, "נמוכה": 5}
    mat_map = {"גבוהה": 25, "בינונית": 14, "נמוכה": 3}

    color_pts = color_map.get(eff_color, 20)
    shape_pts = shape_map.get(eff_shape, 20)
    material_pts = mat_map.get(eff_mat, 14)
    img_pts = 5 if has_valid_image else 0
    total = max(0, min(100, int(color_pts + shape_pts + material_pts + img_pts)))
    return {
        "mode": "visual",
        "color_pts": color_pts,
        "shape_pts": shape_pts,
        "material_pts": material_pts,
        "image_pts": img_pts,
        "total": total,
    }


def calculate_fit_score(
    style_match_level: str = "בינונית",
    distance_km: float = 0.0,
    item_condition: str = "לא צוין",
    has_valid_image: bool = True,
    color_match: str = "",
    shape_match: str = "",
    material_style_match: str = "",
    has_inspiration: bool = True,
    has_dimensions: bool = False,
    description_len: int = 0,
) -> int:
    return int(
        calculate_fit_score_breakdown(
            style_match_level=style_match_level,
            distance_km=distance_km,
            item_condition=item_condition,
            has_valid_image=has_valid_image,
            color_match=color_match,
            shape_match=shape_match,
            material_style_match=material_style_match,
            has_inspiration=has_inspiration,
            has_dimensions=has_dimensions,
            description_len=description_len,
        )["total"]
    )
