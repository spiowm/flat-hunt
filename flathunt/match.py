"""How well a listing fits one particular person.

Three separate questions, in this order:

  unfit(ad)            is this a rental flat at all, for anybody
  reject(ad, prefs)    does it break one of this person's hard conditions
  score(ad, prefs)     0-100, how good it is among those that remain

Nothing here is written back to the listing: the same flat is five minutes
from one person's university and an hour from another's office.
"""
import re

from . import geo, layout, risk, room
from .prefs import COUPLE, FAMILY, FRIENDS, ROOM, SOLO

GOOD_RENOVATION = ("євроремонт", "дизайнерськ", "авторськ", "після ремонту", "новий ремонт")
OK_RENOVATION = ("житловий стан", "косметичний")
# A studio is an open plan without separate rooms. The term is used loosely
# ("квартира-студія" often just means a kitchen-living room), so it lowers the
# score instead of rejecting.
STUDIO = ("студія", "студіо", "студийн", "відкрите планування")

# "Для 1го працюючого чоловіка", "тільки для однієї людини", "розглянемо лише 1 особу"
SOLO_ONLY = re.compile(r"\b(?:для|лише|тільки|виключно|розгля\w+)\s+(?:(?:для|лише|тільки|виключно)\s+)*"
                       r"(?:1|одн\w+)[- ]?(?:го|ю|ї|єї)?\s+(?:\w+\s+)?"
                       r"(?:особ|людин|дівчин|жін|чолов|хлоп|студент)")
# "Ідеально підійде для однієї людини або пари" praises the flat and refuses nobody
PRAISE = re.compile(r"(?:ідеальн|чудов|підійде|підходить|комфортн)[^.!?\n]*$")
WOMEN_ONLY = ("тільки для дівчин", "тільки дівчатам", "для дівчини", "лише для дівчат")
FAMILY_ONLY = ("тільки сімейні пари", "лише сімейні пари", "тільки сімейним",
               "лише сімейним", "сімейні пари з дітьми", "тільки для сім'ї",
               "лише для сім'ї", "тільки сім'ям", "для сімейної пари")
# There are many wordings, and each new one was found only after it had
# already cost somebody a phone call.
COUPLE_OR_SOLO = ("пару 1-особу", "пару або 1 особу", "пара або одна особа",
                  "пару чи одну особу", "для пари або однієї особи",
                  "розглядають пару", "тільки пара", "лише пара",
                  "пара без дітей", "для пари")

# Said in the text while the field is empty or, now and then, says the opposite.
# "Без малих дітей" is not here: the children of this person may be at school
_PETS, _KIDS = r"(?:домашніх )?(?:тварин|улюблен)\w*", r"(?:дітей|діток)\b"
NO_PETS = re.compile(rf"\bбез (?:{_KIDS},? (?:(?:та|і|й) )?(?:без )?)?{_PETS}")
NO_KIDS = re.compile(rf"\bбез (?:{_PETS},? (?:(?:та|і|й) )?(?:без )?)?{_KIDS}")

# "Для однієї особи або пари" is not a refusal to a couple. The same sentence
# is searched, since "пара" elsewhere may be about anything
INVITED = {
    SOLO: re.compile(r"\b(?:одн\w+|1) (?:особ|людин|дівчин|хлоп)|1-2 ос|студент"),
    COUPLE: re.compile(r"\bпар(?:а|и|у|і|ою|ам)?\b|подружж|для двох|1-2 ос"),
    FAMILY: re.compile(r"\bсім'?(?:я|ї|ю|єю|ям|ей)\b|родин|дітьми|дитин|дітк"),
    FRIENDS: re.compile(r"студент|(?:дво|трьо|2|3)\w*[ -]?(?:дівчат|хлопц|людей|осіб)|друз|подруг"),
}
NEARBY = 60

EXACT = ("вул+буд", "модель+буд")


def text_of(ad):
    text = f"{ad.get('title') or ''} {ad.get('description') or ''}".lower()
    return text.replace("’", "'").replace("ʼ", "'").replace("`", "'")


def _any(text, words):
    return any(w in text for w in words)


def unfit(ad, cfg):
    """Reason to hide a listing from everybody, or None."""
    if ad.get("city") and ad["city"] not in (cfg.get("towns") or [ad["city"]]):
        return f"town: {ad['city']}"
    text, is_room = text_of(ad), ad.get("rooms") == ROOM
    haystack = f"{text} {ad.get('restrictions') or ''} {ad.get('renovation') or ''}".lower()
    for bad in (cfg.get("exclude_text") or []) + (cfg.get(f"exclude_from_{'rooms' if is_room else 'flats'}") or []):
        if bad in haystack:
            return f"text: {bad}"
    for bad in cfg.get("exclude_title") or []:
        if bad in (ad.get("title") or "").lower():
            return f"title: {bad}"
    if ad.get("price") and ad["price"] < cfg.get("min_price_room" if is_room else "min_price", 0):
        return "not a monthly price"

    floor_days = (cfg.get("account_age") or {}).get("reject_below_days")
    if floor_days:
        age = risk.age_days(ad.get("user_created"))
        if age is not None and age < floor_days:
            return f"seller account {age} days old"

    # An owner with an old account who renews the same listing every time the
    # tenants change is not bait: fifteen such flats were hidden from everybody
    established = not ad.get("is_business") and (risk.age_days(ad.get("user_created")) or 0) > 365
    cap = cfg.get("max_days_listed")
    if cap and (ad.get("days_listed") or 0) > cap and not established:
        return f"listed {ad['days_listed']} days, bait"
    return None


def _invited(who, text, start, end):
    return INVITED[who].search(text[max(0, start - NEARBY):end + NEARBY])


def _for_one_only(who, text):
    for one in SOLO_ONLY.finditer(text):
        praise = one[0].startswith("для") and PRAISE.search(text[:one.start()])
        if not praise and not _invited(who, text, *one.span()):
            return True
    return False


def _wrong_tenant(ad, prefs):
    """The landlord wants somebody else. Such a listing only wastes a phone call."""
    text, who = f"{text_of(ad)} {(ad.get('restrictions') or '').lower()}", prefs.household
    if ad.get("rooms") == ROOM:
        if who in (COUPLE, FAMILY) and room.for_one(ad) and not INVITED[who].search(room.asked(ad)):
            return "single occupant only"
        if who == FRIENDS:
            who = SOLO                # each of them looks for a room of their own
    if who != SOLO and _for_one_only(who, text):
        return "single occupant only"
    for unwanted, phrases, reason in (
            ((COUPLE, FAMILY, FRIENDS), WOMEN_ONLY, "single occupant only"),
            ((SOLO, FRIENDS), FAMILY_ONLY, "families only"),
            ((FRIENDS, FAMILY), COUPLE_OR_SOLO, "couple or single person only")):
        if who not in unwanted:
            continue
        for phrase in phrases:
            at = text.find(phrase)
            if at >= 0 and not _invited(who, text, at, at + len(phrase)):
                return reason
    return None


def reject(ad, prefs, walk=None):
    """Reason this listing breaks the person's own conditions, or None.

    A condition the listing says nothing about never rejects: most
    descriptions do not mention pets or a generator, and dropping them all
    would leave an empty list. The card says "не вказано" instead.
    """
    price, rooms = ad.get("price"), ad.get("rooms")
    if not price:
        return "no price"
    if prefs.price_max and price > prefs.price_max:
        return "over budget"
    if prefs.price_min and price < prefs.price_min:
        return "under budget"
    if prefs.rooms and rooms is not None and min(rooms, 4) not in prefs.rooms:
        return "rooms"
    if prefs.districts and ad.get("district") and ad["district"] not in prefs.districts:
        return "district"
    if prefs.owner_only and ad.get("is_business"):
        return "agency"
    if prefs.no_fee and ad.get("commission") in ("повна", "половина"):
        return "agency fee"
    if prefs.pets and (ad.get("pets") == "ні" or NO_PETS.search(text_of(ad))):
        return "no pets"
    if prefs.household == FAMILY and (ad.get("kids") == "ні" or NO_KIDS.search(text_of(ad))):
        return "no kids"
    if prefs.power and ad.get("backup_power") == "немає":
        return "no backup power"
    if prefs.separate and ad.get("layout_status") == layout.NO:
        return "walk-through rooms"

    why = _wrong_tenant(ad, prefs)
    if why:
        return why

    # A district-centre point proves nothing: Lychakivskyi stretches from ten
    # minutes to an hour away from the centre. Without a house number a long
    # street is ambiguous too, so the limit is softer there: missing a good
    # flat costs more than one extra card.
    if prefs.max_walk and walk is not None and ad.get("street_conf") != "район":
        cap = prefs.max_walk * (1.0 if ad.get("street_conf") in EXACT else 1.4)
        if walk > cap:
            return "too far"
    return None


def fee(ad):
    """The agency fee spread over the first year, per month."""
    price, commission = ad["price"], ad["commission"]
    # An agency that does not mention its fee takes a month's rent: of those that
    # do mention it 582 take a month, 11 half a month and 43 nothing
    if commission == "повна" or (commission is None and ad["is_business"]):
        return price / 12
    return price / 24 if commission == "половина" else 0


def real_cost(ad, cfg, payers=1):
    """What it really costs per payer per month in the first year.

    "17 500 все включено" and "17 500 + комуналка + комісія" look the same in
    a list, although the difference is one or two thousand a month.
    """
    price = ad.get("price")
    if not price:
        return None
    total = float(price)
    if ad.get("utilities") != "входить":
        table = cfg.get("utilities_estimate") or {}
        rooms = 1 if ad.get("rooms") is None else min(ad["rooms"], 4)
        total += float(table.get(rooms, 2000))

    total += fee({"commission": None, "is_business": None, **ad})
    if total == price:
        return round(total / max(1, payers))
    return round(total / max(1, payers) / 100) * 100       # an estimate, and it should look like one


def payers_of(ad, prefs):
    """How many people split this rent. Friends take a room each, so one room is not split."""
    return 1 if ad.get("rooms") == ROOM and prefs.household == FRIENDS else prefs.payers


def score(ad, prefs, cfg, walk=None):
    """0-100. Distance and price carry most of the weight."""
    text = text_of(ad)
    pts = 0

    if not prefs.has_place:
        pts += 25                     # distance does not matter to this person
    elif walk is None or ad.get("street_conf") == "район":
        pts += 12
    else:
        # Full marks up to a third of the limit, then down to 10 at the limit itself
        limit = prefs.max_walk or 60
        share = min(1.0, max(0.0, (walk / limit - 0.33) / 0.67))
        pts += round(40 - 30 * share)

    if prefs.price_max and ad.get("price"):
        # By real cost and not by the headline price: the fee and the utilities count
        ratio = (real_cost(ad, cfg) or ad["price"]) / prefs.price_max
        pts += max(0, min(25, round((1.35 - ratio) * 50)))

    if not ad.get("is_business"):
        pts += 12

    floor, total = ad.get("floor"), ad.get("total_floors")
    if floor and total and 1 < floor < total:
        pts += 6
    elif floor == 1:
        pts -= 3

    reno = (ad.get("renovation") or "").lower()
    if _any(reno, GOOD_RENOVATION) or _any(text, GOOD_RENOVATION):
        pts += 6
    elif _any(reno, OK_RENOVATION):
        pts += 2
    if "меблям" in (ad.get("furniture") or "").lower() or "з меблями" in text:
        pts += 5
    if (ad.get("photos") or 0) >= 5:
        pts += 3
    if ad.get("street_conf") in EXACT:
        pts += 4
    if ad.get("backup_power") == "є":
        pts += 4 + (4 if prefs.power else 0)
    if ad.get("commission") == "немає":
        pts += 5
    if ad.get("utilities") == "входить":
        pts += 4
    if prefs.pets and ad.get("pets") == "так":
        pts += 6

    # Whether rooms are separate matters only to those who live one per room
    if prefs.separate and (ad.get("rooms") or 0) >= 2:
        verdict = ad.get("layout_status")
        pts += {layout.NO: -20, layout.MAYBE_NO: -10, layout.YES: 8}.get(verdict, 0)
        if _any(text, STUDIO):
            pts -= 12
    # Two people in a one-room flat is normal for a couple, not for friends
    if prefs.household == FRIENDS and ad.get("rooms") != ROOM and (ad.get("rooms") or 0) < prefs.people:
        pts -= 10

    # Listed for a long time: the market has already seen it and passed
    days = ad.get("days_listed") or 0
    pts -= 8 if days >= 30 else 4 if days >= 14 else 0
    if (ad.get("price_drop") or 0) > 0:
        pts += 5

    haystack = f"{text} {(ad.get('restrictions') or '').lower()}"
    for phrase, penalty in (cfg.get("penalise_text") or {}).items():
        if phrase.lower() in haystack:
            pts -= penalty

    pts -= {"high": 20, "medium": 8}.get(ad.get("risk_level"), 0)
    if risk.UNREAL in (ad.get("risk_flags") or ""):
        pts -= 25                     # the "bargain" would otherwise top every list
    return max(0, min(100, pts))


def walk_estimate(ad, prefs):
    """Minutes on foot without asking a router. Good enough to filter and sort."""
    if not prefs.has_place or ad.get("lat") is None:
        return None
    return geo.estimate_walk(ad["lat"], ad["lon"], prefs.place_lat, prefs.place_lon)


def _copy(row):
    """dict(row) looks every one of sixty columns up by name: half the time of a ranking went there."""
    return dict(row) if isinstance(row, dict) else dict(zip(row.keys(), row, strict=True))


def rank(ads, prefs, cfg, routes=None):
    """Listings that fit, best first, as dicts with `walk`, `score` and `cost` added.

    `routes` maps a listing id to a routed walking time where one is already known.
    """
    out = []
    for row in ads:
        ad = _copy(row)
        walk = (routes or {}).get(ad["id"])
        ad["walk_exact"] = walk is not None
        if walk is None:
            walk = walk_estimate(ad, prefs)
        softer = walk if ad["walk_exact"] or walk is None else walk * geo.SOFTER
        if reject(ad, prefs, softer):
            continue
        ad["walk"] = walk
        ad["score"] = score(ad, prefs, cfg, walk)
        ad["cost"] = real_cost(ad, cfg, payers_of(ad, prefs))
        out.append(ad)
    out.sort(key=lambda a: (-a["score"], a["walk"] if a["walk"] is not None else 999, a["price"]))
    return out


__all__ = ["COUPLE", "FAMILY", "FRIENDS", "SOLO", "rank", "real_cost", "reject", "score",
           "unfit", "walk_estimate"]
