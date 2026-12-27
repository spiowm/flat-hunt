"""real-estate.lviv.ua as a source.

About half of its listings are not on LUN. A list page holds everything a
listing needs, so listing pages are not opened. The default order is paid
listings first and then the rest from the newest, so the first page of a list
holds the latest ones. Sorting by date exists only as a POST to /ajax/, which
robots.txt forbids, and `?sort=` answers 500.
"""
import html
import json
import logging
import re
import time
from datetime import UTC, datetime, timedelta

from curl_cffi import requests as http

from . import geo, lun, net
from .found import Found

SITE = "https://www.real-estate.lviv.ua"
CATALOG = SITE + "/оренда-квартир/місто-львів/кімнат-{}"
# The site has a list for every room count, and four here means "four or more"
LISTS = {1: (1,), 2: (2,), 3: (3,), 4: (4, 5, 6)}
CURRENCY = {"грн": "uah", "$": "usd", "€": "eur"}

CARD_START = re.compile(r'(?=<div[^>]*data-name="object" data-id=")')
TOTAL = re.compile(r'<span class="text-muted">([\d\s]+)квартир')
# "Шевченка Т.", "Лазаренка Є. акад.", "Миська Е. (Врубеля М.)": deduplication
# compares the last word of a name, so initials and titles have to go
NOT_NAME = re.compile(r"\([^)]*\)|(?<![\w'’-])(?:[А-ЯІЇЄҐ]|Дж|акад|гетьм|ген|проф|митр|кн|св)\.")

log = logging.getLogger(__name__)


def _text(pattern, block):
    m = re.search(pattern, block, re.DOTALL)
    if not m:
        return ""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", m.group(1))).split())


def _price_uah(text):
    m = re.search(r"\d[\d\s]*", text)
    currency = next((code for sign, code in CURRENCY.items() if sign in text), None)
    if not m or not currency:
        return None
    return round(int("".join(m.group().split())) * lun.rates().get(currency, 1.0))


def normalize(card):
    """Convert one card of a list page to the internal schema."""
    ext_id = re.search(r'data-id="(\d+)"', card).group(1)
    href = re.search(rf'href="(/{ext_id}-[^"]*)"', card)
    params = _text(r'object-listing-params">(.*?)</p>', card)
    rooms = re.search(r"(\d+) кімн", params)
    rooms = int(rooms.group(1)) if rooms else None
    # "88 / 60 / 12 кв.м" is total, living and kitchen
    area = re.search(r"([\d.]+)(?: / [\d.]+)* кв\.м", params)
    floor = re.search(r"(\d+) / (\d+) пов", params)

    address = re.search(r'geo-links">(.*?)</p>', card, re.DOTALL)
    links = re.findall(r'href="([^"]*)">([^<]*)<', address.group(1)) if address else []
    street = house = kind = district = city = None
    for path, name in links:
        last, name = path.rsplit("/", 1)[-1], html.unescape(name).strip()
        if last.startswith("вулиця-"):
            name, _, kind = name.rpartition(" ")
            street = " ".join(NOT_NAME.sub(" ", name).split()) or None
        elif last.startswith("б-"):
            house = name
        elif last.startswith("рн-"):
            district = name.removesuffix(" район")
        elif last.startswith("місто-"):
            city = name

    # Without a house number the point is the middle of the street, the same
    # for every flat on it
    point = re.search(r'data-lat="([\d.]+)"\s+data-lng="([\d.]+)"', card)
    lat, lon = (float(point.group(1)), float(point.group(2))) if point and house else (None, None)

    notes = [" ".join(html.unescape(re.sub(r"<[^>]+>", " ", n)).split()) for n in
             re.findall(r'class="object-listing-text[^"]*">(.*?)</p>', card, re.DOTALL)]
    heading = notes[0] if notes else ""           # "Оренда квартири, Чешка"
    footer = " ".join(notes[1:])                  # "11 днів на сайті • від агента"
    days = re.search(r"(\d+) (?:день|дн[іяів]+) на сайті", footer)
    # A date without the time, so that the value does not move on every pass
    created = datetime.now(UTC).date() - timedelta(days=int(days.group(1))) if days else None
    images = re.search(r'data-images="([^"]*)"', card)
    photos = [SITE + p for p in json.loads(html.unescape(images.group(1)))] if images else []

    return {
        "id": f"relviv:{ext_id}",
        "source": "relviv",
        "ext_id": ext_id,
        "url": SITE + href.group(1) if href else None,
        # The heading tells a room in a flat or a hostel apart from a flat
        "title": ", ".join(x for x in (heading, street) if x),
        "description": _text(r'object-listing-headline">(.*?)</p>', card),
        "price": _price_uah(_text(r'object-listing-price">(.*?)</p>', card)),
        "rooms": min(rooms, 4) if rooms else None,
        "area": float(area.group(1)) if area else None,
        "floor": int(floor.group(1)) if floor else None,
        "total_floors": int(floor.group(2)) if floor else None,
        "house_type": heading.partition(", ")[2] or None,
        "city": city,
        "district": geo.official_district(district),
        "street": f"{street}, {house}" if street and house else street,
        "street_conf": ("вул+буд" if house else "вул") if street else None,
        "street_kind": geo.kind_of(kind or ""),
        "lat": lat,
        "lon": lon,
        "coords_from_source": lat is not None,
        "is_business": 1 if "від агента" in footer else 0 if "від власника" in footer else None,
        "created_time": f"{created}T00:00:00+00:00" if created else None,
        "photos": len(photos),                    # a card carries six at most
        "photo_url": photos[0] if photos else None,
        "photo_urls": photos,
    }


def parse_page(page_html):
    """(cards, how many listings the list has, the number of its last page)"""
    total = TOTAL.search(page_html)
    cards = CARD_START.split(page_html.split("list__pagination")[0])[1:]
    total = int("".join(total.group(1).split())) if total else None
    if total is None or (total and not cards):
        raise RuntimeError("no listings found, the markup has changed")
    last = max(map(int, re.findall(r'data-page="(\d+)"', page_html)), default=1)
    return cards, total, last


def fetch_page(session, url):
    def once():
        r = session.get(url)
        r.raise_for_status()
        return r.text

    return parse_page(net.with_retry(once))


def _read_list(session, url, deep, delay):
    """(listings by id, whether the whole list was read)"""
    cards, total, last = fetch_page(session, url)
    ads, page = {}, 1
    while True:
        before = len(ads)
        ads.update((ad["id"], ad) for ad in map(normalize, cards))
        # Paid listings repeat on every page, the end is a page with nothing else
        if not deep or page >= last or len(ads) == before:
            break
        page += 1
        time.sleep(delay)
        try:
            cards, _, last = fetch_page(session, f"{url}/p-{page}")
        except Exception as exc:
            # What has been read is still worth saving. Raising would also keep
            # the full crawl due, and it would be repeated on every pass
            log.warning("relviv stopped at page %d of %s: %s", page, url, exc)
            break
    return ads, deep and len(ads) >= total * 0.95


def collect(rooms, cfg, conn=None, deep=False):
    """Listings with this many rooms: the first page, or all of them when `deep`."""
    session = http.Session(impersonate="chrome", timeout=30)
    delay = cfg["collector"]["delay"]
    ads, complete = {}, True
    for i, count in enumerate(LISTS[rooms]):
        if i:
            time.sleep(delay)
        found, whole = _read_list(session, CATALOG.format(count), deep, delay)
        ads.update(found)
        complete = complete and whole
    time.sleep(delay)
    return Found([ad for ad in ads.values() if ad["rooms"] == rooms], complete=complete)
