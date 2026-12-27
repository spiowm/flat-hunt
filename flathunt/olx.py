"""OLX collector.

The search page is rendered from an open JSON endpoint, and robots.txt allows
it. One request brings fifty complete listings: the description, every
parameter with a machine-readable key, all photos, and the date the seller's
account was created, which is the cheapest fraud signal there is.
"""
import html
import logging
import re
import time

# Cloudflare on OLX filters by TLS fingerprint, not by headers: plain requests
# gets through from Fedora, but from debian-slim in a container it gets 403
# even with a full set of browser headers. curl_cffi reproduces a real Chrome
# handshake and solves this on any host.
from curl_cffi import requests as http

from . import net, room
from .found import Found
from .prefs import ROOM

API = "https://www.olx.ua/api/v1/offers/"
FLATS_LONG_TERM, ROOMS_LONG_TERM = 1760, 1756
HAS_ROOMS = True
LVIV = {"region_id": 5, "city_id": 176}

ROOMS = {1: ("odnokomnatnye",), 2: ("dvuhkomnatnye",), 3: ("trehkomnatnye",),
         4: ("chetyrehkomnatnye", "pyatikomnatnye")}
ROOMS_TO_INT = {word: n for n, words in ROOMS.items() for word in words}

PAGE = 50              # their maximum
DEEPEST = 1000         # a larger offset answers 400

HEATING = {"individual_gas": "індивідуальне газове", "individual_electro": "індивідуальне електричне",
           "centralized": "централізоване", "own_boiler-house": "власна котельня"}
BLACKOUT = {"water_supply": "вода", "heating": "опалення", "internet": "інтернет", "elevator": "ліфт"}

log = logging.getLogger(__name__)


def fetch(rooms, offset, low=None, high=None):
    params = {"category_id": ROOMS_LONG_TERM if rooms == ROOM else FLATS_LONG_TERM, **LVIV,
              "limit": PAGE, "offset": offset, "sort_by": "created_at:desc"}
    if low is not None:
        params |= {"filter_float_price:from": low, "currency": "UAH"}
    if high is not None:
        params |= {"filter_float_price:to": high, "currency": "UAH"}
    for i, word in enumerate(ROOMS.get(rooms, ())):
        params[f"filter_enum_number_of_rooms_string[{i}]"] = word

    def once():
        r = http.get(API, params=params, impersonate="chrome", timeout=30,
                     headers={"Accept-Language": "uk-UA,uk;q=0.9"})
        r.raise_for_status()
        return r.json()

    return net.with_retry(once)


def _params(ad):
    """{key: (list of machine keys, label)}"""
    out = {}
    for p in ad.get("params") or []:
        value = p.get("value") or {}
        keys = value.get("key")
        out[p.get("key")] = (keys if isinstance(keys, list) else [keys], value.get("label"))
    return out


def _num(value):
    if value is None:
        return None
    m = re.search(r"\d+(\.\d+)?", str(value).replace(",", ".").replace(" ", "").replace("\u00a0", ""))
    return float(m.group()) if m else None


def _price(ad):
    """Price in hryvnias: a listing in dollars comes with the converted value."""
    value = next((p["value"] for p in ad.get("params") or [] if p.get("key") == "price"), None) or {}
    amount = value.get("value") if value.get("currency") == "UAH" else value.get("converted_value")
    return round(amount) if amount else None


def _photos(ad):
    return [p["link"].replace("{width}x{height}", "1000x1000").replace(":443", "")
            for p in ad.get("photos") or [] if p.get("link")]


def _restrictions(extra, is_room):
    if not is_room:
        return "лише для сім'ї" if "only_family" in extra else None
    if "with_owner" in extra:
        return room.WITH_OWNERS
    # Four rooms out of five "only for families" are for students as well:
    # people tick everything, and a student would never see these rooms
    return "лише для сім'ї" if "only_family" in extra and "students" not in extra else None


def normalize(ad):
    """Convert an OLX listing to the internal schema."""
    params = _params(ad)

    def keys(name):
        return [k for k in params.get(name, ([], None))[0] if k is not None]

    def label(name):
        return params.get(name, ([], None))[1]

    def integer(name):
        number = _num(label(name))
        return int(number) if number is not None else None

    location, user, photos = ad.get("location") or {}, ad.get("user") or {}, _photos(ad)
    extra, pets, blackout = keys("additional"), keys("pets"), keys("blackout_autonomy")
    is_room, area = (ad.get("category") or {}).get("id") == ROOMS_LONG_TERM, _num(label("total_area"))
    return {
        "id": f"olx:{ad['id']}",
        "source": "olx",
        "ext_id": str(ad["id"]),
        "url": ad.get("url"),
        "title": (ad.get("title") or "").strip(),
        "description": _plain(ad.get("description"))[:4000],
        "price": _price(ad),
        "rooms": ROOM if is_room else next(
            (ROOMS_TO_INT[k] for k in keys("number_of_rooms_string") if k in ROOMS_TO_INT), None),
        "area": room.area(area) if is_room else area,
        "floor": integer("floor"),
        "total_floors": integer("total_floors"),
        "layout": label("layout"),
        "renovation": label("repair"),
        "furniture": label("furnish"),
        "house_type": label("property_type_appartments_sale"),
        "heating": next((HEATING[k] for k in keys("heating") if k in HEATING), None),
        "city": (location.get("city") or {}).get("name"),
        "district": (location.get("district") or {}).get("name"),
        "is_business": 1 if ad.get("business") else 0,
        "seller": (ad.get("contact") or {}).get("name") or user.get("name"),
        "user_id": str(user["id"]) if user.get("id") else None,
        "user_created": user.get("created"),
        "commission": "немає" if "1" in [str(k) for k in keys("commission")] else None,
        "pets": None if not pets else "ні" if pets == ["no"] else "так",
        "kids": "так" if "with_children" in extra else None,
        "restrictions": _restrictions(extra, is_room),
        "backup_power": "є" if "backup_power_supply" in blackout else None,
        "blackout": ", ".join(BLACKOUT[k] for k in blackout if k in BLACKOUT) or None,
        "created_time": ad.get("created_time"),
        "photos": len(photos),
        "photo_url": photos[0] if photos else None,
        "photo_urls": photos,
    }


def _plain(markup):
    text = re.sub(r"<br\s*/?>|</p>|</li>", "\n", markup or "")
    text = html.unescape(re.sub(r"<[^>]+>", "", text))         # "45 м&#178;"
    text = re.sub(r"[ \t\r\u00a0]+", " ", text)
    return re.sub(r"\s*\n\s*", "\n", text).strip()


def _read(ads, rooms, deep, delay, low=None, high=None):
    """Put the listings into `ads` and tell whether the whole list was read.

    A list longer than the site lets anybody page through is read in two halves
    by price. Its tail would never be seen otherwise, and nothing in it would
    ever be noticed as removed: there are 950 one-room flats already.
    """
    here, offset, total = {}, 0, 0
    while True:
        page = fetch(rooms, offset, low, high)
        time.sleep(delay)          # after the last page too: the next list is the same site
        batch, meta = page["data"], page.get("metadata") or {}
        for raw in batch:
            city = ((raw.get("location") or {}).get("city") or {}).get("id")
            ad = normalize(raw)
            if city == LVIV["city_id"] and ad["rooms"] == rooms and raw.get("status") == "active":
                here[ad["id"]] = ads[ad["id"]] = ad
        total = max(total, meta.get("visible_total_count") or 0)
        if deep and offset == 0 and total > DEEPEST:
            prices = sorted(ad["price"] for ad in here.values() if ad["price"])
            middle = prices[len(prices) // 2] if prices else None
            if middle not in (None, low, high):
                cheaper = _read(ads, rooms, deep, delay, low, middle)
                dearer = _read(ads, rooms, deep, delay, middle, high)
                return cheaper and dearer and len(ads) >= total * 0.95
        # A paid listing may take the place of an ordinary one. Such a page holds 49
        # of them, and the site itself continues from 49, not from 50
        offset += len((meta.get("source") or {}).get("organic") or ()) or PAGE
        if not deep or not batch or offset >= total or offset > DEEPEST:
            # Several listings may move between pages while they are being read
            return deep and offset >= total and len(here) >= total * 0.95 > 0


def collect(rooms, cfg, conn=None, deep=False):
    """Listings with this many rooms: the newest page, or all of them when `deep`.

    Paid listings come on top of every page and repeat between pages, and an
    exhausted search is padded with unrelated ones, so the filters are checked
    again here.
    """
    ads, complete = {}, False
    try:
        complete = _read(ads, rooms, deep, cfg["collector"]["delay"])
    except Exception as exc:
        # One failed page of twenty must not cost the listings of the others
        if not ads:
            raise
        log.warning("olx stopped after %d listings, rooms=%s: %s", len(ads), rooms, exc)
    return Found(list(ads.values()), complete=complete)
