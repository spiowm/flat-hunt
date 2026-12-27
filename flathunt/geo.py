"""Where the flat is, and how long it takes to walk from it to a given place.

OLX returns district centroid coordinates (17 unique points for 80 listings,
all with show_detailed=false), so its map cannot be used.
The only reliable signal is the street name in the text.

The location of a flat is a fact and is stored with the listing. The walking
time depends on whose place it is measured to, so it is computed per user.
"""
import logging
import math
import os
import re
import statistics
import threading
import time
from urllib.parse import unquote

import requests

from . import store
from .prefs import DISTRICTS

# "вул. Городоцька", "по вулиці Зерова", "Просп. Свободи", "пл. Ринок". The name
# stays on one line: the next one begins with "Здається" or "ЖК" just as capital
WORD = r"[А-ЯІЇЄҐ][А-ЯІЇЄҐа-яіїєґ'\-]+"
STREET_RE = re.compile(
    r"\b(?P<kind>(?i:вул(?:иц[іяею]|\.)?|просп(?:ект[іуа]?|\.)?|пр(?:-т|\.)|площ[аі]|пл\.))[ \t.]*(?:(?<=\.)\n\s*)?"
    r"(?!(?i:проспект|площ[аі]|вул(?:иця|\.|\b)))"
    r"(?:(?:[А-ЯІЇЄҐ]|Дж)\.[ \t]*)*"
    rf"(?P<name>(?:(?:Гетьмана|Генерала|Академіка|Патріарха)[ \t]+)?{WORD}(?:[ \t]+{WORD})?)"
)

# "пр. Шевченка" is an avenue in the centre, while "вул. Шевченка" runs
# out to Riasne, an hour's walk away. The type must be kept: without it a
# central flat was rejected as being a hundred and six minutes away.
KIND_RE = re.compile(r"\b(?:(?P<avenue>просп\w*|пр(?:-т)?(?![\w-]))|(?P<square>площ[аі]|пл(?!\w)))", re.IGNORECASE)


def kind_of(raw):
    found = KIND_RE.search(raw)
    if not found:
        return "вулиця"             # "Плугова вулиця" is not a square, nor "Природна" an avenue
    return "проспект" if found.group("avenue") else "площа"


# House number right after the name: the point is then much more precise. What
# follows a street is as often a price, minutes, a floor or the number of rooms
HOUSE_RE = re.compile(
    r"[ \t]*,?[ \t]*(?:(?i:будинок|буд\.?|№)[ \t]*)?(?P<number>\d{1,3})(?!\d)"
    r"(?!к(?!\d)|[йх]\b|м\b(?![).])|[ \t]+м\b(?!\.?[ \t]*Льв)|[.,]\d|[ \t]\d{3}\b|[ \t]*[$€₴]|-(?:на|но|х|ох|ти|га|ма)\b"
    r"|[ \t-]*(?i:пр?ов|кім|к\.?[ \t]*кв|кв\.?[ \t]*м|м[²2]|м\.?[ \t]*кв|метр|хв|мин|гр[ин.]|дол|тис|у\.[ \t]*о|євро|usd))"
    r"(?:[ \t]*/[ \t]*(?P<of>\d{1,2})\b)?"
    r"(?:-?(?P<letter>[А-ЯІЇЄҐа-яіїєґ])\b(?!')|[ \t](?P<apart>[АБГДЕЖ]\b|[АБВГабвг](?=[ \t]*(?:[.,;)\n]|$))))?"
)

# City bounds cut off geocoder misses (otherwise Stryiska from Lviv is found
# near Drohobych). The box alone is too big: suburban villages fit inside, and
# "вулиця Святого Теодора" was once found in Malechkovychi, 10.7 km away. So the
# name of the city must also stand in the answer as a separate part.
LVIV_BBOX = (49.75, 49.92, 23.90, 24.16)
CITY = "Львів"

# No point of a Lviv district is farther than this from its centre
DISTRICT_REACH_KM = 4.0

log = logging.getLogger(__name__)
_lock = threading.Lock()          # the bot and the collector geocode from two threads
_next_request = {}                # server -> when it may be asked again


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


def _names_city(display):
    return CITY in [part.strip() for part in (display or "").split(",")]


# Titles in street names are abbreviated, and the regex stopped at the dot:
# "вул.Кн.Ольги" gave the name "Кн". One such card was already sent out.
ABBREV = {
    "кн": "Князя", "св": "Святого", "ген": "Генерала", "акад": "Академіка",
    "митр": "Митрополита", "проф": "Професора", "марш": "Маршала",
    "кор": "Короля", "єп": "Єпископа", "бр": "Братів", "тр": "Тракт",
}
ABBREV_RE = re.compile(r"\b(" + "|".join(ABBREV) + r")\.\s*", re.IGNORECASE)
# The same street in the spellings people use
SPELLING = (
    (re.compile(r"[’ʼ`´]"), "'"),
    (re.compile(r"\bкн\.\s*(?=ольг)", re.IGNORECASE), "Княгині "),
    (re.compile(r"\bпід[ .]*голоск\w*", re.IGNORECASE), "Під Голоском"),
    (re.compile(r"\bчервон\w+ калин\w*", re.IGNORECASE), "Червоної Калини"),
    (re.compile(r"\bвул\.? площа ринок", re.IGNORECASE), "площа Ринок"),
)
# What is left of a name when the first word is shortened to a letter
SHORTENED = {"Великого": "Володимира Великого", "УПА": "Героїв УПА", "Українки": "Лесі Українки"}

# An initial at the end of the name is already the next street in a list:
# "Кн.Ольги-Л. Кобилиці" is a corner of two streets, not one name.
TRAILING_INITIAL = re.compile(r"[\s\-]+[А-ЯІЇЄҐ]\.?$")
# These words are a whole name: "Городоцька-Ряшівська" is a corner, "Чорновола
# Авалон" a housing estate. Together with the second word the geocoder knows neither
WHOLE = re.compile(r"(?:(?:[сцз]ьк|чн|льн|зелен)(?:а|ій|ої)|[сц]ького|[єе]нк[ао]|ола)$", re.IGNORECASE)
PAIRED = {"дорога", "світ", "давидовича"}
# Capital letters after "вул." or after the name itself that name no street
NOT_A_NAME = re.compile(
    r"(?:жк|новобуд\w*|перша|центр\w*|львів|рясне|сихів|левандівка|автозавод|ближн\w+|район|площа|поверх|кухня"
    r"|кімнат\w*|санвузол|квартир\w*|зда[мєч]\w*|оренд\w*|пропону\w+|неподалік|поруч|біля|всі|до|без|від|для|є|це|ваш"
    r"|три|дві|новий|загальна|простор\w*|простір|затишн\w+|ціна|вартість|можливо|парк|\w+[сц]ьк(?:ий|а))",
    re.IGNORECASE)


def _expand(text):
    for pattern, spelling in SPELLING:
        text = pattern.sub(spelling, text)
    return ABBREV_RE.sub(lambda m: ABBREV[m.group(1).lower()] + " ", text)


def _street_name(raw):
    """The name without what stuck to it, or None when it is not a street."""
    words = TRAILING_INITIAL.sub("", raw.strip(" -")).strip(" -").split()
    while words and len(words[0]) < 3:
        del words[0]                      # "Дж Вашингтона"
    # An adjective is a street by itself, but next to a name it is another one
    if not words or (NOT_A_NAME.fullmatch(words[0]) and not WHOLE.search(words[0])
                     and words[-1].lower() not in PAIRED):
        return None
    name = []
    for word in words:
        head, _, tail = word.partition("-")
        if name and word.lower() not in PAIRED and name[0] != "Тракт" and (
                WHOLE.search(name[-1]) or NOT_A_NAME.fullmatch(word)
                or (word.isupper() and word != "УПА" and not words[0].isupper())):
            break
        corner = tail and tail.lower() not in PAIRED and (WHOLE.search(head) or NOT_A_NAME.fullmatch(tail))
        name.append(head if corner else word)
        if corner:
            break
    return " ".join(w.capitalize() if w.isupper() and w != "УПА" else w for w in name)


def _house(text, at):
    m = HOUSE_RE.match(text, at)
    # "5/9" is the floor, while "60/12" is a building of a large estate
    if not m or (m.group("of") and int(m.group("number")) <= int(m.group("of"))):
        return None
    return m.group("number") + (m.group("letter") or m.group("apart") or "").upper()


def _same_street(a, b):
    """"Зелена" and "Зеленій", "Пулюя" and "Івана Пулюя", but not "Городоцька" and "Городницька"."""
    a, b = a.split()[-1], b.split()[-1]
    return len(os.path.commonprefix((a, b))) >= 0.55 * max(len(a), len(b))


def extract_street(title, description):
    """Return (name, house_number|None, confidence, kind)."""
    text, seen, house = _expand(f"{title} . {description or ''}"), [], None
    for m in STREET_RE.finditer(text):
        found = _street_name(m.group("name"))
        if not found:
            continue
        seen.append((found, kind_of(m.group("kind"))))
        # After "Пасічна Личаківська" the number belongs to the other street
        if m.group("name").lower().endswith(found.split()[-1].lower()):
            house = _house(text, m.end())
        if house:
            break
    if not seen:
        return None, None, None, "вулиця"
    # Agencies list the streets around in the title and give the address itself
    # below, so a name with a number wins over the first one
    name, kind = seen[-1] if house else seen[0]
    name = max((n for n, _ in seen if _same_street(n, name)), key=lambda n: len(n.split()))
    return SHORTENED.get(name, name), house, "вул", kind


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


class Unavailable(Exception):
    """The geocoder did not answer. That says nothing about the address."""


def _ask_nominatim(query, cfg):
    """Answers inside the city as (lat, lon, display name)."""
    _throttle(cfg, "nominatim")
    a, b, c, d = LVIV_BBOX
    try:
        # Without the box the first answer to "вулиця Стрийська, Львів" is a
        # company in Stryi, and a hundred listings were left without a street
        r = requests.get(
            cfg["geo"]["nominatim_url"],
            params={"format": "json", "limit": 5, "viewbox": f"{c},{a},{d},{b}", "bounded": 1, "q": query},
            headers={"User-Agent": _user_agent(cfg)},
            timeout=20,
        )
        r.raise_for_status()
        found = [(float(i["lat"]), float(i["lon"]), i.get("display_name") or "") for i in r.json()]
    except Exception as exc:
        raise Unavailable(type(exc).__name__) from exc
    return [f for f in found if in_lviv(f[0], f[1]) and _names_city(f[2])]


def _search(conn, query, cfg):
    """The first answer as (lat, lon, display name) or None, cached in the database."""
    cached = store.geocache_get(conn, query)
    if cached is None:
        cached = next(iter(_ask_nominatim(query, cfg)), (None, None, None))
        store.geocache_put(conn, query, *cached)
        conn.commit()
    return cached if cached[0] is not None else None


def _query(kind, name, house=None):
    # No country here: "Україна" in the query finds companies with it in the name
    return f"{kind} {name}, " + (f"{house}, " if house else "") + CITY


def geocode(conn, name, house, cfg, kind="вулиця"):
    """The point of a street or of a house on it, None when there is no such."""
    found = _search(conn, _query(kind, name, house), cfg)
    # A house the map does not know is answered with the middle of the street,
    # which used to be shown as the exact address
    if found is None or (house and not any(
            _same_house(re.match(r"\d+", house).group(), part.strip()) for part in found[2].split(","))):
        return None
    return found[0], found[1]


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


def official_district(name):
    """DIM.RIA writes a neighbourhood ("Сихів", "Підзамче") where the other
    sites write one of the six districts, and the filter knows only those."""
    return name if name in DISTRICTS else None


def nearest_district(lat, lon, points, voters=5):
    """The district most of the nearest listings are in.

    `points` are (lat, lon, district) of listings whose site named the
    district. Over a thousand of them cover the city more evenly than any
    hand-written list of neighbourhoods.
    """
    near = sorted(points, key=lambda p: (p[0] - lat) ** 2 + ((p[1] - lon) * 0.645) ** 2)[:voters]
    names = [p[2] for p in near]
    return max(names, key=names.count) if names else None


# A straight line lies: near the railway station the tracks turn 1 km into a
# good 25 minutes on foot. So a straight line, stretched by the usual street
# detour, only sorts and filters, and the route itself is requested for the few
# cards that are about to be shown.
#
# The FOSSGIS server is used because it has a real foot profile. The OSRM demo
# server silently answers /foot/ with the car profile.
OSRM = "https://routing.openstreetmap.de/routed-foot/route/v1/foot/{lon1},{lat1};{lon2},{lat2}"
WALK_KMH = 4.5
DETOUR = 1.3
# The estimate is honest on average, so half of the flats are closer than it
# says. Filtering by it loses good ones: on 534 real pairs a factor of 1.3 lost
# up to 25 flats, and 1.1 lost none. Hence a softer figure for rejecting.
SOFTER = 1.1 / DETOUR


def estimate_walk(lat, lon, to_lat, to_lon):
    return round(haversine(lat, lon, to_lat, to_lon) * DETOUR / WALK_KMH * 60)


def _user_agent(cfg):
    contact = cfg["geo"].get("contact")
    return f"flat-hunt/1.0 ({contact})" if contact else "flat-hunt/1.0"


def _throttle(cfg, server):
    """Every public server asks for no more than one request a second.

    The turn is taken under the lock and waited for outside it, each server has
    its own: a person looking for a place does not stand behind the collector,
    which asks about addresses for minutes.
    """
    with _lock:
        turn = max(time.monotonic(), _next_request.get(server, 0))
        _next_request[server] = turn + cfg["geo"]["min_interval"]
    time.sleep(max(0, turn - time.monotonic()))


def _route_key(lat, lon, to_lat, to_lon):
    """Four decimals are eleven metres: precise enough, and two flats in one
    building or two students of one university share the cached route."""
    return f"foot:{lat:.4f},{lon:.4f}>{to_lat:.4f},{to_lon:.4f}"


def cached_walk(conn, lat, lon, to_lat, to_lon):
    cached = store.geocache_get(conn, _route_key(lat, lon, to_lat, to_lon))
    return int(cached[0]) if cached and cached[0] is not None else None


def walk_route(conn, lat, lon, to_lat, to_lon, cfg):
    """Minutes on foot along real streets, or None when the router did not answer."""
    key = _route_key(lat, lon, to_lat, to_lon)
    cached = store.geocache_get(conn, key)
    if cached is not None:
        return int(cached[0]) if cached[0] is not None else None

    _throttle(cfg, "osrm")
    try:
        r = requests.get(OSRM.format(lon1=lon, lat1=lat, lon2=to_lon, lat2=to_lat),
                         params={"overview": "false"},
                         headers={"User-Agent": _user_agent(cfg)}, timeout=15)
        r.raise_for_status()
        routes = r.json().get("routes") or []
    except Exception as exc:
        # The text of the error holds the address asked for, and in it the person's place
        log.warning("router failed: %s", type(exc).__name__)
        return None

    if not routes:
        store.geocache_put(conn, key, None, None, "no route")
        conn.commit()
        return None
    km = round(routes[0]["distance"] / 1000, 2)
    minutes = round(km / WALK_KMH * 60)
    store.geocache_put(conn, key, minutes, km, "osrm foot distance @ 4.5 km/h")
    conn.commit()
    return minutes


def _district_fallback(conn, ad, cfg):
    """Last resort: place it at least in the district centre."""
    point = district_point(conn, ad.get("district"), cfg)
    if point is not None:
        ad["lat"], ad["lon"] = point
        ad["street_conf"] = "район"
    return ad


def _split_stored(street):
    """Split a stored address "Менцинського, 3" back into name and number."""
    if not street:
        return None, None
    parts = [p.strip() for p in street.split(",")]
    name = parts[0]
    house = parts[1] if len(parts) > 1 and re.match(r"^\d", parts[1]) else None
    return (name or None), house


def _middle(points, enough):
    """The median building, None when too few are known. Rounded to a hundred
    metres: a new listing should not move the point for the next one."""
    points = {(round(lat, 4), round(lon, 4)) for lat, lon in points}
    if len(points) < enough:
        return None
    return tuple(round(statistics.median(axis), 3) for axis in zip(*points, strict=True))


def _words(name):
    return set(re.sub(r"[^а-яіїєґ]", " ", re.sub("[’ʼ`']", "", name.lower())).split())


def _neighbours(conn, names, kind):
    """(house, point) of the flats on this street whose address a site has given.

    The geocoder answers a street without a number with any piece of it: for
    "Шевченка" that is Riasne, seven kilometres from the other end. On 646 known
    addresses it missed by 1.2 km on average, and the middle of these by 0.6.
    New buildings it often does not know at all.
    """
    known = [(_words(r["street"].split(",")[0]), r) for r in conn.execute(
        """SELECT street, street_kind, lat, lon FROM ads WHERE street_conf = 'вул+буд' AND street IS NOT NULL
           AND street_kind IS NOT NULL AND lat IS NOT NULL""")]
    for name in map(_words, names):
        here = [r for words, r in known if name and words and (name <= words or words <= name)]
        # "вул. Чорновола" is an avenue, while "вул. Шевченка" and "пр. Шевченка" are two places
        here = [r for r in here if r["street_kind"] == kind] or here
        if here:
            return [(store.split_address(r["street"])[1], (r["lat"], r["lon"])) for r in here]
    return []


def district_point(conn, district, cfg):
    """District centre as a rough point when no street was found.

    Better to show "about two kilometres, Halytskyi district" than an empty
    spot: the person at least knows which direction to look. The centre is where
    the flats are: that of Shevchenkivskyi on the map is a forest four
    kilometres from them.
    """
    if not district:
        return None
    flats = conn.execute("SELECT lat, lon FROM ads WHERE district = ? AND street_conf = 'вул+буд' AND lat IS NOT NULL",
                         (district,)).fetchall()
    point = _middle([tuple(r) for r in flats], 20)
    if point is None:
        found = _search(conn, f"{district} район, {CITY}", cfg)
        point = found and found[:2]
    return point


def _misplaced(conn, query, point, ad, cfg):
    """Whether the geocoder took a namesake at the other end of the city.

    A district mismatch alone proves nothing: the boundaries in OpenStreetMap
    and OLX do not match, and central streets on the border trigger false
    alarms. So a mismatch counts only when the point is also far from the
    centre of the district the seller named.
    """
    if not district_conflict(conn, query, ad.get("district")):
        return False
    centre = district_point(conn, ad.get("district"), cfg)
    return bool(centre) and haversine(*centre, *point) > DISTRICT_REACH_KM


def locate(conn, ad, cfg):
    """Fill in street/lat/lon for a listing. Modifies ad in place."""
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
        return ad

    by_model = bool(ad.get("street")) and (ad.get("street_conf") or "").startswith("модель")
    if by_model or (ad.get("street") and ad.get("street_kind")):
        # The site named the street in a field of its own, or the model read it
        # where the regex had failed. Only the point is missing
        (name, house), kind = _split_stored(ad["street"]), ad.get("street_kind") or "вулиця"
    else:
        name, house, _, kind = extract_street(ad.get("title"), ad.get("description"))
        if not name:
            name, house = _split_stored(ad.get("street"))
    if not name:
        ad["street"] = ad["street_conf"] = None
        return _district_fallback(conn, ad, cfg)
    conf = ad["street_conf"] if by_model else "вул+буд" if house else "вул"

    word, _, rest = name.partition(" ")
    if rest and word.lower() in ("вулиця", "проспект", "площа"):
        name, kind = rest, word.lower()

    # The locative ends in "ій", and no name does
    declined = undecline(name)
    names = [n for n in ((declined, name) if name.endswith("ій") else (name, declined)) if n]
    # The map often knows the building and not its letter
    numbers = dict.fromkeys([house, re.match(r"\d+", house).group()]) if house else ()
    neighbours, doubt = _neighbours(conn, names, kind), False
    wanted = store.split_address(f"{name}, {house}")[1] if house else None
    point = next((p for number, p in neighbours if house and number == wanted), None)
    for number, spelling in [(n, s) for n in numbers for s in names]:
        if point:
            break
        point = geocode(conn, spelling, number, cfg, kind)
        if point and _misplaced(conn, _query(kind, spelling, number), point, ad, cfg):
            point, doubt = None, True
    if point is None:
        conf = "сумнівно" if doubt else "вул"
        point = _middle([p for _, p in neighbours], 2)
    for spelling in names:
        if point:
            break
        point = geocode(conn, spelling, None, cfg, kind)
        if point and _misplaced(conn, _query(kind, spelling), point, ad, cfg):
            point = None

    ad["street"] = f"{names[0]}, {house}" if house else names[0]
    ad["street_conf"] = conf
    if point is None:
        return _district_fallback(conn, ad, cfg)
    ad["lat"], ad["lon"] = point
    return ad


# --------------------------------------------------------------------------
# A place typed by a person
# --------------------------------------------------------------------------

PHOTON = "https://photon.komoot.io/api/"

# What people really type and both geocoders get wrong
ALIASES = {
    ("вокзал", "залізничний вокзал", "головний вокзал", "жд вокзал"): ("Залізничний вокзал", 49.8398, 23.9940),
    ("політех", "політехніка", "нулп", "львівська політехніка"): ("Львівська політехніка", 49.8355, 24.0149),
    ("франка", "лну", "універ франка", "франка універ", "університет франка", "лну франка", "лну ім. франка",
     "лну ім франка", "лну ім. івана франка"): ("ЛНУ ім. Франка", 49.8403, 24.0222),
    ("центр", "центр міста", "площа ринок", "ринок"): ("Площа Ринок", 49.8419, 24.0324),
}
# "49.84, 24.03" and every link to a map: "@49.84,24.03,17z", "mlat=49.84&mlon=24.03".
# In a link of Google "!3d…!4d…" is the place itself, the rest is the middle of the screen
POINT_RES = (re.compile(r"!3d(\d\d\.\d+)!4d(\d\d\.\d+)"), re.compile(r"\b(49\.\d+)\D{1,6}(2[34]\.\d+)"))
LINK_RE = re.compile(r"https?:|goo\.gl|www\.", re.IGNORECASE)
PATIENCE = 8                      # a person is waiting for the answer
HOUSE_IN_QUERY = re.compile(r"\b(\d{1,3})\s*-?\s*([а-яіїєґa-z]?)\b", re.IGNORECASE)


def _same_house(asked, found):
    """"226" matches "226" and "226-А", but not "22"."""
    return bool(found) and re.match(rf"{asked}(\D|$)", str(found)) is not None


def _photon(query, cfg):
    a, b, c, d = LVIV_BBOX
    r = requests.get(PHOTON, params={"q": f"{query}, {CITY}", "lat": 49.84, "lon": 24.03, "limit": 5,
                                     "bbox": f"{c},{a},{d},{b}"},
                     headers={"User-Agent": _user_agent(cfg)}, timeout=PATIENCE)
    r.raise_for_status()
    house = HOUSE_IN_QUERY.search(query)
    for item in r.json().get("features") or []:
        props, (lon, lat) = item["properties"], item["geometry"]["coordinates"]
        if props.get("city") != CITY or not in_lviv(lat, lon):
            continue
        if house:
            # Without this check "Наукова 7" becomes a scientific library
            if not (props.get("street") and _same_house(house.group(1), props.get("housenumber"))):
                continue
            return f"{props['street']}, {props['housenumber']}", lat, lon
        return props.get("name") or props.get("street") or query, lat, lon
    return None


def _nominatim(query, cfg):
    r = requests.get(cfg["geo"]["nominatim_url"],
                     params={"format": "json", "limit": 1, "addressdetails": 1, "q": f"{query}, {CITY}, Україна"},
                     headers={"User-Agent": _user_agent(cfg)}, timeout=PATIENCE)
    r.raise_for_status()
    for item in r.json():
        lat, lon = float(item["lat"]), float(item["lon"])
        address = item.get("address") or {}
        # The bare city means the street itself was not found
        if not in_lviv(lat, lon) or not address.get("road") or not _names_city(item.get("display_name")):
            continue
        number = address.get("house_number")
        return (f"{address['road']}, {number}" if number else address["road"]), lat, lon
    return None


def find_place(text, cfg):
    """(name, lat, lon) for an address or a landmark typed by a person.

    None means that both geocoders know no such place. When one of them did not
    answer and the other found nothing, it is Unavailable: Photon does not know
    many buildings and Nominatim many landmarks, so neither can say no alone.
    """
    if point := next(filter(None, (p.search(unquote(text)) for p in POINT_RES)), None):
        lat, lon = map(float, point.groups())
        return ("моя точка", lat, lon) if in_lviv(lat, lon) else None
    if LINK_RE.search(text):
        return None               # a short link says nothing, and a geocoder would find something for it
    query = _expand(" ".join(text.split()))[:120]
    for names, place in ALIASES.items():
        if query.lower().strip(" .,!") in names:
            return place
    if len(query) < 3:
        return None
    silent = None
    for ask in (_photon, _nominatim):
        _throttle(cfg, ask.__name__.strip("_"))
        try:
            found = ask(query, cfg)
        except Exception as exc:
            silent = type(exc).__name__
            log.warning("%s failed: %s", ask.__name__, silent)
            continue
        if found:
            return found
    if silent:
        raise Unavailable(silent)
    return None
