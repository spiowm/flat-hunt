"""DIM.RIA (dom.ria.com) as a source.

What it adds over the others: an exact house number and true building
coordinates, where OLX gives only a district centroid.

The catalogue page carries twenty complete listings in
`window.__INITIAL_STATE__`, and `?page=` walks through all of them. The
official API is not used: its free key allows a thousand requests a month, one
per listing, and the page gives the same fields without a key.
"""
import json
import logging
import re
import time

from curl_cffi import requests as http

from . import geo, net, room
from .found import Found
from .prefs import ROOM

CATALOG = "https://dom.ria.com/uk/arenda-kvartir/lvov-{rooms}k/"
ROOMS_CATALOG = "https://dom.ria.com/uk/arenda-komnat/lvov/"
HAS_ROOMS = True
ROOM_TYPE = 3                  # `realty_type_id`
SITE = "https://dom.ria.com/uk/"
PHOTO = "https://cdn.riastatic.com/photosnew/dom/photo/{slug}__{id}fl.jpg"
STATE_KEY = "window.__INITIAL_STATE__="
CURRENCY_UAH = 3
PER_PAGE = 20

STREET_PREFIX = re.compile(r"^(вул|вулиця|просп|проспект|пров|провулок|пл|площа)\.?\s+", re.IGNORECASE)

log = logging.getLogger(__name__)


def _extract_state(html):
    start = html.find(STATE_KEY)
    if start < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(html, start + len(STATE_KEY))[0]
    except json.JSONDecodeError:
        return None


def archived(html):
    """Whether the page of a listing says that it has been removed.

    The answer is 200 all the same. The words on the page are no help: "the
    listing is out of date" is also a reason to complain about a live one.
    """
    listing = (_extract_state(html) or {}).get("listing") or {}
    realty = (listing.get("data") or {}).get("realty") or {}
    return bool(realty.get("is_delete") or realty.get("isArchive"))


def fetch_page(session, rooms, page):
    """(listings, how many there are in total)"""
    base = ROOMS_CATALOG if rooms == ROOM else CATALOG.format(rooms=rooms)
    url = base + (f"?page={page}" if page > 1 else "")

    def once():
        r = session.get(url)
        r.raise_for_status()
        return r.text

    state = _extract_state(net.with_retry(once))
    if state is None:
        raise RuntimeError(f"{STATE_KEY} not found in {url}")
    catalog = state["catalog"]
    return catalog["realtyForCatalog"] or [], catalog["realtyCountCatalog"] or 0


def _num(value):
    if value is None:
        return None
    m = re.search(r"[\d.]+", str(value).replace(",", ".").replace(" ", "").replace(" ", ""))
    return float(m.group()) if m else None


def _price_uah(item):
    """Price in hryvnias.

    `priceArr` holds the same price in three currencies, where key 3 is
    the hryvnia. This is the only reliable source: `price` is in the
    listing's currency, and the `priceUAH` field the previous code relied
    on does not exist in the API at all.
    """
    raw = (item.get("priceArr") or {}).get("3")
    if raw is not None:
        digits = re.sub(r"[^\d]", "", str(raw))
        if digits:
            return int(digits)
    if str(item.get("currency_type_id") or "") == str(CURRENCY_UAH):
        value = _num(item.get("price_total")) or _num(item.get("price"))
        return int(value) if value else None
    return None


def _hidden_house(item):
    """The seller hid the house number, and the point is blurred on purpose."""
    return bool(item.get("isRadiusLocation") or item.get("radius_location")
                or str(item.get("is_show_building_no", 1)) == "0")


def _street(item):
    """"вул. Шептицьких" + 40 -> ("Шептицьких, 40", "вул+буд").

    The format matches the other sources, otherwise the same flat from two
    sites would not be merged.
    """
    raw = (item.get("street_name_uk") or item.get("street_name") or "").strip()
    name = STREET_PREFIX.sub("", raw).strip()
    if not name:
        return None, None
    # The house number is often empty in building_number_str but present
    # in building_number_for_map, which is what the map uses to show the building.
    house = str(item.get("building_number_str") or "").strip()
    house = house or str(item.get("building_number_for_map") or "").strip()
    if house and not _hidden_house(item):
        return f"{name}, {house}", "вул+буд"
    return name, "вул"


def _photos(item):
    """The path in `main_photo` answers 415. The real link is built from the
    listing slug and the photo number."""
    slug = re.sub(r"-\d+\.html$", "", re.sub(r"^realty-", "", item.get("beautiful_url") or ""))
    if not slug:
        return []
    photos = sorted(item.get("photos") or [], key=lambda p: (not p.get("is_main"), p.get("ordering") or 0))
    return [PHOTO.format(slug=slug, id=p["id"]) for p in photos if p.get("id")]


def normalize(item):
    """Convert a DIM.RIA listing to the internal schema."""
    street, conf = _street(item)
    lat, lon = _num(item.get("latitude")), _num(item.get("longitude"))
    # A blurred point passed off as an exact one gives the flat false minutes
    exact = bool(lat and lon) and not _hidden_house(item)
    realty_id, photos = item.get("realty_id"), _photos(item)
    rooms, area = item.get("rooms_count") or item.get("roomsCount"), _num(item.get("total_square_meters"))
    is_room = item.get("realty_type_id") == ROOM_TYPE
    kind = "Кімната" if is_room else f"{rooms}-кімнатна" if rooms else None
    url = item.get("beautiful_url") or ""

    return {
        "id": f"dimria:{realty_id}",
        "source": "dimria",
        "ext_id": str(realty_id),
        "url": url if url.startswith("http") else SITE + url.lstrip("/"),
        "title": " ".join(x for x in (kind, street) if x),
        "description": (item.get("description_uk") or item.get("description") or "").strip()[:4000],
        "price": _price_uah(item),
        "rooms": ROOM if is_room else min(rooms, 4) if rooms else None,
        "area": room.area(area) if is_room else area,
        "floor": item.get("floor"),
        "total_floors": item.get("floors_count"),
        "house_type": item.get("wall_type_uk") or item.get("realty_type_name_uk"),
        "city": item.get("city_name_uk"),
        "district": geo.official_district(item.get("district_name_uk")),
        "street": street,
        "street_conf": conf,
        "street_kind": geo.kind_of(item.get("street_name_uk") or ""),
        "lat": lat if exact else None,
        "lon": lon if exact else None,
        "coords_from_source": exact,
        "is_business": 1 if item.get("agency_id") else 0,
        "user_id": str(item["user_id"]) if item.get("user_id") else None,
        "pets": "так" if item.get("withAnimal") else "ні" if item.get("withoutAnimal") else None,
        "created_time": item.get("publishing_date"),
        "photos": item.get("photos_count") or len(photos),
        "photo_url": photos[0] if photos else None,
        "photo_urls": photos,
    }


def collect(rooms, cfg, conn=None, deep=False):
    """Listings with this many rooms: the first page, or all of them when `deep`."""
    session = http.Session(impersonate="chrome", timeout=30)
    ads, page, total = {}, 1, 0
    while True:
        try:
            items, count = fetch_page(session, rooms, page)
        except Exception as exc:
            # One failed page of eight must not cost the listings of the others
            if not ads:
                raise
            log.warning("dimria stopped at page %d, rooms=%s: %s", page, rooms, exc)
            return Found(list(ads.values()))
        time.sleep(cfg["collector"]["delay"])      # after the last page too: the next list is the same site
        # A page in trouble says that there are no listings at all
        total, before = max(total, count), len(ads)
        for item in items:
            ad = normalize(item)
            if ad["rooms"] == rooms:
                ads[ad["id"]] = ad
        if not deep or len(ads) == before or page * PER_PAGE >= total:
            return Found(list(ads.values()), complete=deep and len(ads) >= total * 0.95 > 0)
        page += 1
