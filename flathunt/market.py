"""What similar flats cost right now.

"17 000 for two rooms" says nothing to somebody who has just started
looking. "12% cheaper than similar ones" does.
"""
from dataclasses import dataclass, field
from statistics import median

from .prefs import ROOM

ENOUGH = 8          # fewer listings than this is an anecdote, not a market


@dataclass(frozen=True)
class Market:
    """Medians by (rooms, district). The district None stands for the whole city."""
    rent: dict = field(default_factory=dict)
    per_m2: dict = field(default_factory=dict)


def survey(ads):
    rent, per_m2 = {}, {}
    for ad in ads:
        if not ad["price"] or ad["rooms"] is None:
            continue
        for district in {None, ad["district"]}:
            key = min(ad["rooms"], 4), district
            rent.setdefault(key, []).append(ad["price"])
            if ad["area"] and ad["rooms"] != ROOM:
                per_m2.setdefault(key, []).append(ad["price"] / ad["area"])
    return Market(*({key: median(values) for key, values in groups.items() if len(values) >= ENOUGH}
                    for groups in (rent, per_m2)))


def versus(ad, market):
    """(percent against similar flats, whether they are from the same district,
    what this one would usually cost), or None when there is nothing to compare with.

    Similar means as many rooms and the same area. The plain median by rooms made
    every flat "cheaper than similar ones" for a person whose budget is below it.

    A room has no such comparison. Three quarters of the listings give the area
    of the whole flat, and in the rest the rent does not depend on it at all: the
    correlation over 21 rooms is -0.04, and 12 m² may cost more than 25.
    """
    if not ad.get("price") or not ad.get("rooms") or not ad.get("area"):
        return None
    rooms, district = min(ad["rooms"], 4), ad.get("district")
    local = market.per_m2.get((rooms, district)) if district else None
    rate = local or market.per_m2.get((rooms, None))
    if not rate:
        return None
    usual = rate * ad["area"]
    return round((ad["price"] / usual - 1) * 100), bool(local), round(usual)
