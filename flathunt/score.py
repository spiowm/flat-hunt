"""Hard rejection rules and listing score (0–100)."""

from . import layout, risk

GOOD_RENOVATION = ("євроремонт", "дизайнерськ", "авторськ", "після ремонту", "новий ремонт")
OK_RENOVATION = ("житловий стан", "косметичний")
WALKTHROUGH = ("прохідн", "суміжн", "смежн")
# A studio is an open plan without separate rooms. For a shared rental
# where everyone has their own room, it is almost always a miss. But the
# term is used loosely ("квартира-студія" often just means a kitchen-living
# room), so it is not rejected: the score drops noticeably and the card says so.
STUDIO = ("студія", "студіо", "-студія", "студийн", "відкрите планування")
SOLO_ONLY = ("для однієї особи", "для 1 особи", "для одної особи", "тільки для дівчин",
             "тільки дівчатам", "для дівчини", "лише для дівчат")
# Three brothers are not a family with children. Such listings are dropped
# right away, otherwise a phone call is wasted on them.
FAMILY_ONLY = ("тільки сімейні пари", "лише сімейні пари", "тільки сімейним",
               "лише сімейним", "сімейні пари з дітьми", "тільки для сім'ї",
               "лише для сім'ї", "тільки сім'ям", "для сімейної пари")

# "розглядають пару 1-особу" (a couple or one person considered): two
# brothers are neither a couple nor one person. There are many wordings,
# and each new one was found only after it had already cost a phone call.
COUPLE_OR_SOLO = ("пару 1-особу", "пару або 1 особу", "пара або одна особа",
                  "пару чи одну особу", "для пари або однієї особи",
                  "розглядають пару", "тільки пара", "лише пара",
                  "пара без дітей", "для пари")


def _text(ad):
    return f"{ad.get('title') or ''} {ad.get('description') or ''}".lower()


def reject_reason(ad, cfg):
    """Return the rejection reason or None."""
    text = _text(ad)

    # Check against the current config. Without it the database keeps
    # listings collected under old criteria: the list of one-room flats up
    # to twelve thousand held fourteen-thousand options, and three-room
    # flats stayed alive after their config was removed.
    search = next((s for s in cfg["searches"] if s["key"] == ad.get("search_key")), None)
    if search is None:
        return "search config disabled"
    price = ad.get("price")
    if price is not None and not (search["price_min"] <= price <= search["price_max"]):
        return f"outside band {search['price_min']}-{search['price_max']}"
    if ad.get("rooms") and search.get("rooms_count") and ad["rooms"] != search["rooms_count"]:
        return "wrong room count"
    area = " ".join(filter(None, [ad.get("district"), ad.get("street"), ad.get("title")])).lower()

    for bad in cfg["exclude_areas"]:
        if bad.lower() in area or bad.lower() in text:
            return f"area: {bad}"

    for bad in cfg["exclude_text"]:
        if bad.lower() in text:
            return f"text: {bad}"

    walk = ad.get("walk_min")
    conf = ad.get("street_conf")
    # A district-centre point proves nothing: Lychakivskyi stretches from
    # ten minutes to an hour away from St. Anne's. Such an estimate is for
    # reference only and cannot affect rejection.
    if walk is not None and conf != "район":
        exact = conf in ("вул+буд", "модель+буд")
        cap = cfg["walk_tiers"]["ok"] if exact else cfg["walk_tiers"].get("ok_street_only", 90)
        if walk > cap:
            return f"too far: {walk} min walk"
    dist = ad.get("dist_km")
    if walk is None and dist is not None and dist > cfg["tiers"]["ok"]:
        return f"too far: {dist} km"

    rooms = ad.get("rooms") or 0
    # A walk-through room no longer disqualifies. It is inconvenient for
    # living in separate rooms, but it is a reason to look closer, not to
    # discard: this rule kept a flat twenty-one minutes from St. Anne's out
    # of the top, and there are only a handful of those.
    if rooms >= cfg["require_separate_layout_from_rooms"] and any(w in text for w in SOLO_ONLY):
        return "single occupant only"

    if rooms == 1 and any(w in text for w in SOLO_ONLY) and (ad.get("people") or 1) > 1:
        return "single occupant only"

    if any(w in text for w in FAMILY_ONLY):
        return "families with children only"

    if (ad.get("people") or 1) > 1 and any(w in text for w in COUPLE_OR_SOLO):
        return "couple or single person only"

    age_cfg = cfg.get("account_age") or {}
    floor_days = age_cfg.get("reject_below_days")
    if floor_days:
        age = risk._age_days(ad.get("user_created"))
        if age is not None and age < floor_days:
            return f"seller account {age} days old — too fresh"

    cap = cfg.get("max_days_listed")
    if cap and (ad.get("days_listed") or 0) > cap:
        return f"listed {ad['days_listed']} days — bait, not housing"

    # What the model extracted from the description: a dormitory is not a flat
    haystack = f"{text} {(ad.get('restrictions') or '').lower()}"
    for bad in cfg.get("exclude_llm") or []:
        if bad.lower() in haystack:
            return f"description: {bad}"

    return None


def real_cost(ad, cfg):
    """What it really costs per person per month in the first year.

    Listings "17 500 все включено" (all inclusive) and "17 500 + комуналка +
    комісія" (plus utilities and fee) look the same in a list, although the
    difference is noticeable.
    """
    price = ad.get("price")
    if not price:
        return None
    total = float(price)

    if (ad.get("utilities") or "") != "входить":
        table = cfg.get("utilities_estimate") or {}
        total += float(table.get(ad.get("rooms") or 1, 2000))

    # Agent fee spread over a year
    commission = ad.get("commission")
    if commission == "повна":
        total += price / 12
    elif commission == "половина":
        total += price / 24
    elif commission is None and ad.get("is_business"):
        total += price / 24      # agency without an explicit mention: assume half a month

    return round(total / max(1, ad.get("people") or 1))


def tier_of(ad, cfg):
    """Tier by walking minutes, or by straight-line distance if there is no route."""
    walk = ad.get("walk_min")
    if walk is not None:
        t = cfg["walk_tiers"]
        if walk <= t["ideal"]:
            return "ideal"
        if walk <= t["good"]:
            return "good"
        if walk <= t["ok"]:
            return "far"
        return "out"

    dist = ad.get("dist_km")
    if dist is None:
        return "unknown"
    t = cfg["tiers"]
    if dist <= t["ideal"]:
        return "ideal"
    if dist <= t["good"]:
        return "good"
    if dist <= t["ok"]:
        return "far"
    return "out"


def score(ad, cfg):
    """0–100. The main weights are distance and price per person."""
    pts = 0
    text = _text(ad)

    # Score as for an unknown address, not as for a precise distant one
    tier = "unknown" if ad.get("street_conf") == "район" else tier_of(ad, cfg)
    pts += {"ideal": 40, "good": 30, "far": 15}.get(
        tier, 12 if "центр" in text else 6)

    # Price per person relative to the upper bound of the range
    search = next((s for s in cfg["searches"] if s["key"] == ad.get("search_key")), None)
    if search and ad.get("price"):
        per_person = ad["price"] / max(1, ad.get("people") or 1)
        ceiling = search["price_max"] / max(1, search["people"])
        ratio = per_person / ceiling if ceiling else 1
        pts += max(0, min(25, round((1.25 - ratio) * 60)))

    if not ad.get("is_business"):
        pts += 12

    floor, total = ad.get("floor"), ad.get("total_floors")
    if floor and total and 1 < floor < total:
        pts += 6
    elif floor == 1:
        pts -= 3

    reno = (ad.get("renovation") or "").lower()
    if any(w in reno or w in text for w in GOOD_RENOVATION):
        pts += 6
    elif any(w in reno for w in OK_RENOVATION):
        pts += 2

    if "меблям" in (ad.get("furniture") or "").lower() or "з меблями" in text:
        pts += 5

    if (ad.get("photos") or 0) >= 5:
        pts += 3

    if ad.get("street_conf") in ("вул+буд", "модель+буд"):
        pts += 4

    if (ad.get("backup_power") or "") == "є":
        pts += 4
    if (ad.get("commission") or "") == "немає":
        pts += 5
    if (ad.get("utilities") or "") == "входить":
        pts += 4

    if (ad.get("rooms") or 0) >= 2 and any(w in text for w in STUDIO):
        pts -= 12

    # Layout. For a three-room flat this is the main question: it only makes
    # sense when the rooms are isolated. A guess from the area is penalised
    # less than a confirmed walk-through layout, since it is still a guess.
    verdict = layout.status(ad, cfg)
    if verdict == layout.NO:
        pts -= 20
    elif verdict == layout.MAYBE_NO:
        pts -= 10
    elif verdict == layout.YES and (ad.get("rooms") or 0) >= 3:
        pts += 8

    # Listed for a long time: the market has already seen it and passed
    days = ad.get("days_listed") or 0
    if days >= 30:
        pts -= 8
    elif days >= 14:
        pts -= 4
    if (ad.get("price_drop") or 0) > 0:
        pts += 5      # the owner is willing to move on price

    haystack = f"{text} {(ad.get('restrictions') or '').lower()}"
    for phrase, penalty in (cfg.get("penalise_llm") or {}).items():
        if phrase.lower() in haystack:
            pts -= penalty

    return max(0, min(100, pts))


def evaluate(ad, cfg, median_ppm=None):
    """Set rejected / tier / score / risk flags."""
    ad["rejected"] = reject_reason(ad, cfg)
    ad["tier"] = tier_of(ad, cfg)
    ad["score"] = 0 if ad["rejected"] else score(ad, cfg)

    verdict = layout.status(ad, cfg)
    ad["layout_status"] = verdict
    if verdict in (layout.NO, layout.MAYBE_NO):
        note = layout.WORD[verdict]
        existing = ad.get("restrictions")
        if note not in (existing or ""):
            ad["restrictions"] = "; ".join(filter(None, [existing, note]))

    if (ad.get("rooms") or 0) >= 2 and any(w in _text(ad) for w in STUDIO):
        note = "студія — окремих кімнат може не бути"
        existing = ad.get("restrictions")
        if note not in (existing or ""):
            ad["restrictions"] = "; ".join(filter(None, [existing, note]))

    marks = risk.flags(ad, median_ppm)
    ad["risk_flags"] = "; ".join(marks) or None
    ad["risk_level"] = risk.level(marks)
    # Suspicious listings are not rejected, the person decides, but they move down the list
    if ad["risk_level"] == "high":
        ad["score"] = max(0, ad["score"] - 20)
    elif ad["risk_level"] == "medium":
        ad["score"] = max(0, ad["score"] - 8)

    ad["real_cost"] = real_cost(ad, cfg)

    if ad.get("lat") and ad.get("lon"):
        ad["map_url"] = f"https://www.google.com/maps/search/?api=1&query={ad['lat']},{ad['lon']}"
    return ad
