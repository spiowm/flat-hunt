"""What similar flats cost right now.

"17 000 for two rooms" says nothing to somebody who has just started
looking. "12% cheaper than similar ones" does.
"""
from statistics import median

ENOUGH = 8          # fewer listings than this is an anecdote, not a market


def medians(ads):
    """Median rent by (rooms, district), and by rooms alone for thin districts."""
    groups = {}
    for ad in ads:
        price, rooms = ad["price"], ad["rooms"]
        if not price or not rooms:
            continue
        rooms = min(rooms, 4)
        groups.setdefault((rooms, None), []).append(price)
        if ad["district"]:
            groups.setdefault((rooms, ad["district"]), []).append(price)
    return {key: median(prices) for key, prices in groups.items() if len(prices) >= ENOUGH}


def median_per_m2(ads):
    """Median price of a square metre by room count, for the scam signal."""
    groups = {}
    for ad in ads:
        if ad["price"] and ad["area"] and ad["rooms"]:
            groups.setdefault(min(ad["rooms"], 4), []).append(ad["price"] / ad["area"])
    return {rooms: median(v) for rooms, v in groups.items() if len(v) >= ENOUGH}


def versus(ad, table):
    """(percent against the median, whether the district itself was compared) or None."""
    if not ad.get("price") or not ad.get("rooms"):
        return None
    rooms = min(ad["rooms"], 4)
    local = table.get((rooms, ad.get("district")))
    base = local or table.get((rooms, None))
    if not base:
        return None
    return round((ad["price"] / base - 1) * 100), bool(local and ad.get("district"))
