"""LUN as a source.

The most valuable source of the three. LUN aggregates other sites, and
roughly seventy percent of its inventory comes from rieltor.ua, which is
not watched directly at all — that is why listings visible on LUN were
missing from the lists.

Its cards also carry what OLX hides: exact coordinates, a house number,
the seller phone, an owner flag, the commission rate and a price history.
Half the machinery built for OLX — geocoding, model parsing, heuristics —
is unnecessary here because the data arrives structured.

Listings live in the Next.js streaming payload (self.__next_f), not in
plain HTML, so the page has to be reassembled before parsing.
"""
import json
import logging
import re
import time

from curl_cffi import requests as http

from . import geo, net
from .found import Found

# Paths per room count. A mixed list would take twice as long to page
# through for the same result: the separate paths hold 358 one-room and
# 355 two-room flats, and neither runs out within fifteen pages.
ROOM_PATH = {1: "flats-odnokimnatni", 2: "flats-dvokimnatni", 3: "flats-trykimnatni",
             4: "flats-chotyrikimnatni"}
# The canonical address: /uk/rent/... leads here through two redirects on every page
CATALOG = "https://lun.ua/rent/lviv/"
NBU_RATES = "https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange?json"
IMAGE_CDN = "https://market-images.lunstatic.net/lun-ua/720/960/images/{}.webp"

# LUN classifies every photo by room. This directly answers "why is there
# no photo of the kitchen": it shows what the listing is missing.
ROOM_WORD = {"kitchen": "кухня", "bathroom": "санвузол", "living": "вітальня",
             "bedroom": "спальня", "room": "кімната", "hall": "коридор", "hallway": "коридор",
             "corridor": "коридор", "balcony": "балкон", "plan": "план", "layout": "план",
             "house": "будинок", "stairout": "під'їзд", "yard": "двір", "view": "вид",
             "equipment": "техніка"}

log = logging.getLogger(__name__)


def photo_rooms(card):
    """Which rooms the photos show, and by difference, which are missing."""
    cats = [i.get("category") for i in (card.get("images") or []) if isinstance(i, dict)]
    seen = []
    for c in cats:
        word = ROOM_WORD.get(c)
        if word and word not in seen:
            seen.append(word)
    return seen

# Rough values of December 2026 until the bank answers. They have to be close: with
# 42 for a dollar a restart without the bank looks like a price drop everywhere
_rates = {"uah": 1.0, "usd": 45.0, "eur": 52.0}
_rates_until = 0.0


def _session():
    return http.Session(impersonate="chrome", timeout=30)


def rates():
    """NBU exchange rates. Prices on LUN can be in dollars and euros."""
    global _rates_until
    if time.monotonic() < _rates_until:
        return _rates
    # The process runs for weeks, and the rate of the first day would slowly
    # part the prices of LUN from those of the other sites
    _rates_until = time.monotonic() + 12 * 3600

    def once():
        r = http.get(NBU_RATES, impersonate="chrome", timeout=20)
        r.raise_for_status()
        return r.json()

    try:
        for row in net.with_retry(once):
            code = str(row.get("cc", "")).lower()
            if code in ("usd", "eur"):
                _rates[code] = float(row["rate"])
    except Exception as exc:
        # The last rate or a rough one is better than losing the listing
        log.warning("no exchange rates, asking again in ten minutes: %s", exc)
        _rates_until = time.monotonic() + 600
    return _rates


LIST_KEY = '"realties":'
TEXT_ROW = re.compile(rb"(?:^|\n)([0-9a-f]+):T([0-9a-f]+),")


def _long_texts(payload):
    """{"$66": text}. A text over a kilobyte is not in the card: the card holds a
    reference, and the text goes before it as a row "66:T78e,..." with its length
    in bytes and no line break after it. 397 descriptions out of 1406 were stored
    as "$66", so no rule and no model had read them."""
    data, texts = payload.encode(), {}
    while row := TEXT_ROW.search(data):
        end = row.end() + int(row[2], 16)
        texts[f"${row[1].decode()}"] = data[row.end():end].decode()
        data = data[end:]
    return texts


def parse_page(html):
    """(cards, how many listings the whole list has), from the Next.js streaming payload."""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,\s*"((?:[^"\\]|\\.)*)"\]\)', html)
    payload = "".join(json.loads(f'"{c}"') for c in chunks)
    start = payload.find(LIST_KEY)
    if start < 0:
        # An empty answer would look like the end of the list
        raise RuntimeError("no listings found, the markup has changed")
    realties, _ = json.JSONDecoder().raw_decode(payload, start + len(LIST_KEY))
    cards, texts = realties["cards"], _long_texts(payload)
    for card in cards:
        card["text"] = texts.get(card.get("text"), card.get("text"))
    return cards, realties["totalGroupedCount"]


def fetch_page(session, page, path):
    url = CATALOG + path + (f"?page={page}" if page > 1 else "")

    def once():
        r = session.get(url)
        r.raise_for_status()
        return r.text

    return parse_page(net.with_retry(once))


STREET_TYPE = re.compile(r"\b(вулиця|вул\.?|проспект|просп\.?|провулок|пров\.?|площа|пл\.?)(?=\s|$)", re.IGNORECASE)
STREET_SUFFIX = re.compile(r"\s+(вул|вулиця|просп|проспект|пров|провулок|пл|площа)\.?\s*(\(.*\))?\s*$", re.IGNORECASE)


def _entities(card):
    """{"street": "вулиця Лазаренка", "house": "3", "district": "Франківський", ...}"""
    out = {}
    for e in card.get("geoEntities") or []:
        if e.get("name"):
            out.setdefault(e.get("type"), e["name"].replace("ʼ", "'"))
    return out


def _street(card):
    """(street with a house number, precision).

    The structured address comes first. The header is the fallback, and only in
    LUN's own format "Варшавська вул., 201-А": for cards that came from OLX the
    header is the listing title, and a title in the address field would break
    deduplication.
    """
    known = _entities(card)
    if known.get("street"):
        name = " ".join(STREET_TYPE.sub("", known["street"]).split())
        house = known.get("house")
        return (f"{name}, {house}", "вул+буд") if house else (name, "вул")

    parts = [p.strip() for p in (card.get("header") or "").split(",")]
    if not STREET_SUFFIX.search(parts[0]):
        return None, None
    name = STREET_SUFFIX.sub("", parts[0]).strip()
    if len(parts) > 1 and re.match(r"^\d", parts[1]):
        return f"{name}, {parts[1]}", "вул+буд"
    return name or None, "вул" if name else None


def _images(card):
    return [IMAGE_CDN.format(i["imageId"]) for i in card.get("images") or []
            if isinstance(i, dict) and i.get("imageId")]


def _price_uah(card):
    value = card.get("price")
    if not value:
        return None
    rate = rates().get((card.get("currency") or "uah").lower())
    return round(float(value) * rate) if rate else None


def _commission(card):
    """The fee comes as a percentage or as a sum, and "100 $" is a typo for 100 %."""
    if card.get("withoutCommission"):
        return "немає"
    rate, unit = card.get("commissionRate"), card.get("commissionType")
    price = _price_uah(card)
    if not rate:
        return None
    share = rate
    if unit in ("грн", "$") and rate not in (50, 100) and price:
        share = rate * (rates().get("usd", 1.0) if unit == "$" else 1.0) / price * 100
    if share >= 75:
        return "повна"
    if share >= 25:
        return "половина"
    return None


PETS = {"yes": "так", "some": "так", "no": "ні"}
KIDS = {True: "так", False: "ні"}
AUTONOMY = {"autonomyWater": "вода", "autonomyHeat": "опалення", "autonomyNet": "інтернет", "autonomyLift": "ліфт"}
HEATING = {"centralized": "централізоване", "individual": "індивідуальне", "individualGas": "індивідуальне газове"}


def normalize(card):
    known = _entities(card)
    street, conf = _street(card)
    site = (card.get("site") or {}).get("displayName") or "lun.ua"
    photos = _images(card)
    # A listing without a house number has a point somewhere on the street, and
    # one that came from OLX has only the district centre: one point repeats in
    # fourteen different flats. Such a point is not passed off as an address.
    loc = card.get("location") or []
    exact = conf == "вул+буд" or site != "olx.ua"
    lon, lat = (float(loc[0]), float(loc[1])) if len(loc) == 2 and exact else (None, None)

    return {
        "id": f"lun:{card.get('id')}",
        "source": site,
        "ext_id": str(card.get("id")),
        "url": card.get("urlRaw") or f"https://lun.ua/realty/{card.get('id')}",
        "title": (card.get("header") or "").strip(),
        "description": re.sub(r"[ \t]+", " ", card.get("text") or "").strip()[:4000],
        "price": _price_uah(card),
        "rooms": min(card["roomCount"], 4) if card.get("roomCount") else None,
        "area": card.get("areaTotal"),
        "floor": card.get("floor"),
        "total_floors": card.get("floorCount"),
        "renovation": "без ремонту" if card.get("withoutRenovation") else None,
        "heating": HEATING.get(card.get("heatingSystemName")),
        "house_type": card.get("houseTypeName"),
        "city": known.get("city", "Львів"),
        "district": geo.official_district(known.get("district")),
        "street": street,
        "street_conf": conf,
        "street_kind": geo.kind_of(known.get("street", "")),
        "lat": lat,
        "lon": lon,
        "coords_from_source": lat is not None,
        "is_business": 0 if card.get("isOwner") else 1,
        "commission": _commission(card),
        "phone": next(iter(card.get("phones") or []), None),
        "pets": PETS.get(card.get("petsAllowedFull")),
        "kids": KIDS.get(card.get("childrenAllowed")),
        "backup_power": "є" if card.get("autonomyPower") else None,
        "blackout": ", ".join(word for key, word in AUTONOMY.items() if card.get(key)) or None,
        "created_time": card.get("insertTime"),
        "photos": len(photos),
        "photo_url": photos[0] if photos else None,
        "photo_urls": photos,
        "photo_rooms": ", ".join(photo_rooms(card)) or None,
    }


def collect(rooms, cfg, conn=None, deep=False):
    """Listings with this many rooms: the first pages, or all of them when `deep`.

    Paging continues until exhausted, not up to a fixed limit: a page that gave
    no new listing is the end of the list. The limit remains only as a
    safeguard against an endless loop.
    """
    session, ads, seen, total = _session(), [], set(), 0
    last = 60 if deep else cfg["sources"]["lun"]["fresh_pages"]
    for page in range(1, last + 1):
        try:
            cards, count = fetch_page(session, page, ROOM_PATH[rooms])
        except Exception as exc:
            # One failed page of thirty must not cost the listings of the others
            if not ads:
                raise
            log.warning("lun stopped at page %d, rooms=%s: %s", page, rooms, exc)
            return Found(ads)
        total = max(total, count)
        fresh = {c["id"]: c for c in cards if c["id"] not in seen}
        seen.update(fresh)
        ads += [ad for ad in map(normalize, fresh.values()) if ad["rooms"] == rooms]
        time.sleep(cfg["collector"]["delay"])
        if not fresh or len(seen) >= total:
            break
    # An empty page in the middle of the list looks like its end
    return Found(ads, complete=deep and len(seen) >= total * 0.95 > 0)
