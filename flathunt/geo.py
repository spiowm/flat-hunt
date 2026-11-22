"""Street recognition from listing text and distance to the anchor point.

OLX returns district centroid coordinates (17 unique points for 80 listings,
all with show_detailed=false), so its map cannot be used.
The only reliable signal is the street name in the text.
"""
import math
import re
import time

import requests

from . import store

# "вул. Городоцька", "по вулиці Зерова", "просп. Свободи", "пл. Ринок"
STREET_RE = re.compile(
    r"(?P<kind>вул(?:иц[іяею]|\.)?|просп(?:ект|\.)?|пр\.|площ[аі]|пл\.)\s*\.?\s*"
    r"(?P<name>[А-ЯІЇЄҐ][А-ЯІЇЄҐа-яіїєґ'’\-]+(?:\s+[А-ЯІЇЄҐ][А-ЯІЇЄҐа-яіїєґ'’.\-]+)?)"
)

# "пр. Шевченка" is an avenue in the centre, while "вул. Шевченка" runs
# out to Riasne, an hour's walk away. The type must be kept: without it a
# central flat was rejected as being a hundred and six minutes away.
KIND = {"просп": "проспект", "пр.": "проспект", "площ": "площа", "пл.": "площа"}


def _kind_of(raw):
    raw = raw.lower().rstrip(".")
    for prefix, name in KIND.items():
        if raw.startswith(prefix.rstrip(".")):
            return name
    return "вулиця"
# House number right after the name: the point is then much more precise
HOUSE_RE = re.compile(r"\s*,?\s*(\d{1,3}[А-ЯA-Zа-яa-z]?)\b")

# Lviv bounds cut off geocoder misses (otherwise Stryiska from Lviv
# is found near Drohobych)
LVIV_BBOX = (49.75, 49.92, 23.90, 24.16)

# But the box alone is too big: it is nineteen by nineteen kilometres,
# and suburban villages fit inside. "Вулиця Святого Теодора" was found in
# Malechkovychi 10.7 km away, and a flat in the centre got 160 walking
# minutes and was rejected. So the distance from the anchor is checked too.
#
# Eight kilometres: the farthest tier is 90 minutes on foot, which is
# 6.75 km BY ROAD, so even less in a straight line. Anything beyond eight
# cannot be a candidate under any conditions, so the limit cuts nothing
# useful. A false point ten kilometres away, on the other hand, is worse
# than no address: without it the district-centre fallback would kick in.
MAX_KM_FROM_ANCHOR = 8

_last_request = [0.0]


def haversine(lat1, lon1, lat2, lon2):
    r = 6371.0
    p = math.pi / 180
    dlat = (lat2 - lat1) * p
    dlon = (lon2 - lon1) * p
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def in_lviv(lat, lon):
    a, b, c, d = LVIV_BBOX
    return a < lat < b and c < lon < d


# Titles in street names are abbreviated, and the regex stopped at the dot:
# "вул.Кн.Ольги" gave the name "Кн". One such card was already sent out.
ABBREV = {
    "кн": "Княгині", "св": "Святого", "ген": "Генерала", "акад": "Академіка",
    "митр": "Митрополита", "проф": "Професора", "марш": "Маршала",
    "кор": "Короля", "єп": "Єпископа",
}
ABBREV_RE = re.compile(r"\b(" + "|".join(ABBREV) + r")\.\s*", re.IGNORECASE)

# An initial at the end of the name is already the next street in a list:
# "Кн.Ольги-Л. Кобилиці" is a corner of two streets, not one name.
TRAILING_INITIAL = re.compile(r"[\s\-]+[А-ЯІЇЄҐ]\.?$")


def _expand(text):
    return ABBREV_RE.sub(lambda m: ABBREV[m.group(1).lower()] + " ", text)


def extract_street(title, description):
    """Return (name, house_number|None, confidence, kind)."""
    text = _expand(f"{title} . {description or ''}")
    m = STREET_RE.search(text)
    if m:
        name = TRAILING_INITIAL.sub("", m.group("name").strip(" .,")).strip(" .,-")
        tail = text[m.end():m.end() + 12]
        h = HOUSE_RE.match(tail)
        return name or None, (h.group(1) if h else None), "вул", _kind_of(m.group("kind"))
    return None, None, None, "вулиця"


# Listings write the street in the locative case: "на Садовій",
# "по Замарстинівській". The geocoder does not know these forms and returns
# nothing, so the flat is left without a distance. Decline back to nominative.
DECLENSION = (
    ("ській", "ська"), ("цькій", "цька"), ("зькій", "зька"),
    ("чній", "чна"), ("шній", "шня"), ("жній", "жня"),
    ("ній", "на"), ("вій", "ва"), ("бій", "ба"), ("дій", "да"),
    ("тій", "та"), ("лій", "ла"), ("рій", "ра"), ("мій", "ма"),
    ("ій", "а"), ("ої", "а"), ("ою", "а"),
)


def undecline(name):
    """"Садовій" -> "Садова". Returns None if the form is already nominative."""
    if not name:
        return None
    head, _, last = name.rpartition(" ")
    for suffix, replacement in DECLENSION:
        if last.lower().endswith(suffix) and len(last) > len(suffix) + 1:
            fixed = last[: -len(suffix)] + replacement
            return f"{head} {fixed}".strip()
    return None


def geocode(conn, name, house, cfg, kind="вулиця"):
    """Geocode a street via Nominatim, cached in the database."""
    query = f"{kind} {name}"
    if house:
        query += f", {house}"
    query += ", Львів, Україна"

    cached = store.geocache_get(conn, query)
    if cached is not None:
        lat, lon, _ = cached
        return (lat, lon) if lat is not None else None

    wait = cfg["geo"]["min_interval"] - (time.time() - _last_request[0])
    if wait > 0:
        time.sleep(wait)
    _last_request[0] = time.time()

    try:
        r = requests.get(
            cfg["geo"]["nominatim_url"],
            params={"format": "json", "limit": 1, "q": query},
            headers={"User-Agent": f"flat-hunt/1.0 ({cfg['geo']['contact_email']})"},
            timeout=20,
        )
        r.raise_for_status()
        data = r.json()
    except Exception:
        return None

    if not data:
        store.geocache_put(conn, query, None, None, None)
        conn.commit()
        return None

    lat, lon = float(data[0]["lat"]), float(data[0]["lon"])
    limit = cfg.get("max_km_from_anchor", MAX_KM_FROM_ANCHOR)
    too_far = haversine(cfg["anchor"]["lat"], cfg["anchor"]["lon"], lat, lon) > limit
    if not in_lviv(lat, lon) or too_far:
        store.geocache_put(conn, query, None, None, "поза Львовом: " + data[0].get("display_name", ""))
        conn.commit()
        return None

    store.geocache_put(conn, query, lat, lon, data[0].get("display_name"))
    conn.commit()
    return (lat, lon)


DISTRICTS = ("Галицький", "Личаківський", "Залізничний", "Франківський",
             "Шевченківський", "Сихівський")


def district_conflict(conn, query, olx_district):
    """Nominatim sometimes picks the wrong house on a long street.

    A cheap detector: if the geocoder says one Lviv district and OLX says
    another, the point cannot be trusted.
    """
    if not olx_district:
        return False
    cached = store.geocache_get(conn, query)
    if not cached:
        return False
    display = cached[2] or ""
    found = [d for d in DISTRICTS if d in display]
    return bool(found) and olx_district not in found


# The public OSRM demo server only runs the car profile: a /foot/ request
# is silently served by the car profile, and the duration comes out three
# times too low. The road distance is still sound, so it is taken and the
# time is computed from a normal walking speed.
OSRM = "https://router.project-osrm.org/route/v1/driving/{lon1},{lat1};{lon2},{lat2}"
WALK_KMH = 4.5


def walk_route(conn, lat, lon, cfg):
    """How long the walk really is. A straight line lies: near the railway
    station the tracks turn 1 km in a straight line into a good 25 minutes on foot.

    The result is cached in the same table as geocoding, under a key
    built from the coordinates.
    """
    anchor = cfg["anchor"]
    key = f"walk:{lat:.5f},{lon:.5f}"
    cached = store.geocache_get(conn, key)
    if cached is not None:
        minutes, km, _ = cached
        return (int(minutes), km) if minutes is not None else None

    url = OSRM.format(lon1=lon, lat1=lat, lon2=anchor["lon"], lat2=anchor["lat"])
    try:
        r = requests.get(url, params={"overview": "false"},
                         headers={"User-Agent": f"flat-hunt/1.0 ({cfg['geo']['contact_email']})"},
                         timeout=20)
        r.raise_for_status()
        data = r.json()
    except Exception:
        return None

    routes = data.get("routes") or []
    if not routes:
        store.geocache_put(conn, key, None, None, "маршруту немає")
        conn.commit()
        return None

    km = round(routes[0]["distance"] / 1000, 2)
    minutes = round(km / WALK_KMH * 60)
    store.geocache_put(conn, key, minutes, km, "osrm driving distance @ 4.5 км/год")
    conn.commit()
    return minutes, km


def _district_fallback(conn, ad, cfg):
    """Last resort: anchor at least to the district centre."""
    point = district_point(conn, ad.get("district"), cfg)
    if point is None:
        return ad
    ad["lat"], ad["lon"] = point
    ad["dist_km"] = round(haversine(cfg["anchor"]["lat"], cfg["anchor"]["lon"], *point), 2)
    ad["street_conf"] = "район"
    walk = walk_route(conn, point[0], point[1], cfg)
    if walk:
        ad["walk_min"], ad["walk_km"] = walk
    return ad


def _split_stored(street):
    """Split a stored address "Менцинського, 3" back into name and number."""
    if not street:
        return None, None
    parts = [p.strip() for p in street.split(",")]
    name = parts[0]
    house = parts[1] if len(parts) > 1 and re.match(r"^\d", parts[1]) else None
    return (name or None), house


def district_point(conn, district, cfg):
    """District centre as a rough anchor when no street was found.

    Better to show "about two kilometres, Halytskyi district" than an empty
    spot: the person at least knows which direction to look.
    """
    if not district:
        return None
    query = f"{district} район, Львів, Україна"
    cached = store.geocache_get(conn, query)
    if cached is not None:
        return (cached[0], cached[1]) if cached[0] is not None else None

    wait = cfg["geo"]["min_interval"] - (time.time() - _last_request[0])
    if wait > 0:
        time.sleep(wait)
    _last_request[0] = time.time()
    try:
        r = requests.get(cfg["geo"]["nominatim_url"],
                         params={"format": "json", "limit": 1, "q": query},
                         headers={"User-Agent": f"flat-hunt/1.0 ({cfg['geo']['contact_email']})"},
                         timeout=20)
        data = r.json() if r.ok else []
    except Exception:
        return None
    if not data:
        store.geocache_put(conn, query, None, None, None)
        conn.commit()
        return None
    lat, lon = float(data[0]["lat"]), float(data[0]["lon"])
    store.geocache_put(conn, query, lat, lon, data[0].get("display_name"))
    conn.commit()
    return (lat, lon)


def _measure(conn, ad, cfg):
    """Distance and walking minutes from an already known point."""
    lat, lon = ad["lat"], ad["lon"]
    ad["dist_km"] = round(haversine(cfg["anchor"]["lat"], cfg["anchor"]["lon"], lat, lon), 2)
    walk = walk_route(conn, lat, lon, cfg)
    if walk:
        ad["walk_min"], ad["walk_km"] = walk
    return ad


def locate(conn, ad, cfg):
    """Fill in street/lat/lon/dist_km for a listing. Modifies ad in place."""
    # LUN and DIM.RIA return the coordinates of the building itself.
    # Extracting the street from text and geocoding it on top means trading
    # an exact address for a guess: on a LUN sample nine cards out of twelve
    # drifted this way, the worst by 3.6 km. The flat got someone else's
    # walking minutes and was rejected because of them.
    #
    # The most striking DIM.RIA example: the API says "вул. Петра
    # Полтави", while the seller wrote the colloquial "вул. Патона
    # ( Полтави )" in the description, and the regex beat the API.
    if ad.get("coords_from_source") and ad.get("lat") and ad.get("lon"):
        if not ad.get("street"):
            # The source gave no address: the name from the text is used
            # only as a label, the point is not moved.
            name, house, _, _ = extract_street(ad.get("title"), ad.get("description"))
            if name:
                ad["street"] = f"{name}, {house}" if house else name
        if not ad.get("street_conf"):
            ad["street_conf"] = "вул"
        return _measure(conn, ad, cfg)

    name, house, conf, kind = extract_street(ad.get("title"), ad.get("description"))

    if name:
        ad["street"] = f"{name}, {house}" if house else name
        ad["street_conf"] = ("вул+буд" if house else conf)
    else:
        # The regex failed, but the model's description parsing may have
        # found the address, and it is already in the street field. Cases
        # like this are exactly why the model exists, so its result must not be ignored.
        name, house = _split_stored(ad.get("street"))
        if not name:
            ad["street"] = None
            ad["street_conf"] = None
            return _district_fallback(conn, ad, cfg)
        kind = "вулиця"

    if not name:
        return ad

    point = geocode(conn, name, house, cfg, kind)

    # Not found: the name may be in the locative case
    if point is None:
        alt = undecline(name)
        if alt:
            point = geocode(conn, alt, house, cfg, kind)
            if point is None and house:
                point = geocode(conn, alt, None, cfg, kind)
            if point is not None:
                name = alt
                ad["street"] = f"{alt}, {house}" if house else alt

    # The district cross-check is needed not only for the house number:
    # a long street with a namesake at the other end of the city gives the
    # same miss, "Шевченка" without a number was found in Riasne.
    #
    # But a district mismatch alone proves nothing: the boundaries in
    # OpenStreetMap and OLX do not match, and central streets on the border
    # trigger false alarms. The first version of this check knocked out
    # Rapaporta with its five walking minutes. So a mismatch counts only
    # together with a large distance: then it really is a different street.
    q = f"{kind} {name}" + (f", {house}" if house else "") + ", Львів, Україна"
    if point is not None and district_conflict(conn, q, ad.get("district")):
        far = haversine(cfg["anchor"]["lat"], cfg["anchor"]["lon"], point[0], point[1]) > 3.0
        if far:
            ad["street_conf"] = "сумнівно"
            point = geocode(conn, name, None, cfg, kind) if house else None

    if point is None and house:
        point = geocode(conn, name, None, cfg, kind)
        if point and ad["street_conf"] != "сумнівно":
            ad["street_conf"] = "вул"
    if point is None:
        return _district_fallback(conn, ad, cfg)

    ad["lat"], ad["lon"] = point
    ad["dist_km"] = round(
        haversine(cfg["anchor"]["lat"], cfg["anchor"]["lon"], point[0], point[1]), 2
    )

    walk = walk_route(conn, point[0], point[1], cfg)
    if walk:
        ad["walk_min"], ad["walk_km"] = walk
    return ad
