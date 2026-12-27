"""Texts of the listing card.

The markup is HTML, not MarkdownV2: that one requires escaping some fifteen
characters, and any dash or bracket in a street name breaks the whole message.

The card answers four questions in this order: what and where, how much it
really costs, how far it is, and why it was sent. The score itself is not
shown: "78/100" explains nothing, two reasons for and two against do.
"""
import re
from datetime import UTC, datetime
from html import escape

from .. import layout, market, room
from ..match import EXACT, fee, payers_of
from ..prefs import FAMILY, ROOM

CAPTION_LIMIT = 1024
ROOMS_WORD = {ROOM: "Кімната", 1: "1-кімнатна", 2: "2-кімнатна", 3: "3-кімнатна"}
SITES = {"olx": "OLX", "olx.ua": "OLX", "dimria": "DIM.RIA", "dom.ria.com": "DIM.RIA", "lun.ua": "ЛУН",
         "relviv": "Real Estate Lviv"}
RISK_TITLE = {"high": "Схоже на шахрайство", "medium": "Обережно", "low": "Перевір"}


def money(value):
    return f"{round(value):,}".replace(",", " ") + " ₴"


def plural(n, one, few, many):
    """1 квартира, 2 квартири, 5 квартир."""
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} {one}"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} {few}"
    return f"{n} {many}"


def kind(ad):
    return "кімната" if ad["rooms"] == ROOM else "квартира"


def flats(n, rooms=()):
    """The count in the words of the filter: with a room in it not every result is a flat."""
    if ROOM not in rooms:
        return plural(n, "квартира", "квартири", "квартир")
    if len(rooms) == 1:
        return plural(n, "кімната", "кімнати", "кімнат")
    return plural(n, "варіант", "варіанти", "варіантів")


def age_words(iso):
    """"11 років", "3 місяці", "14 днів", so the age reads at a glance."""
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(str(iso))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    days = max(0, (datetime.now(UTC) - dt).days)
    if days < 31:
        return plural(days, "день", "дні", "днів")
    if days < 365:
        return plural(days // 30, "місяць", "місяці", "місяців")
    return plural(days // 365, "рік", "роки", "років")


def posted(days):
    if days is None:
        return None
    if days <= 0:
        return "викладено сьогодні"
    if days == 1:
        return "викладено вчора"
    return f"висить {plural(days, 'день', 'дні', 'днів')}"


def phone_pretty(raw):
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) == 10 and digits.startswith("0"):
        digits = "38" + digits
    return f"+{digits}" if digits else None


def map_link(ad):
    if ad.get("lat") is None:
        return None
    return f"https://www.google.com/maps/search/?api=1&query={ad['lat']},{ad['lon']}"


def route_link(ad, prefs):
    """The route in Google Maps shows both the walk and the buses."""
    if ad.get("lat") is None or not prefs.has_place:
        return map_link(ad)
    return ("https://www.google.com/maps/dir/?api=1"
            f"&origin={ad['lat']},{ad['lon']}&destination={prefs.place_lat},{prefs.place_lon}"
            "&travelmode=transit")


def place_line(ad, prefs):
    """How far it is, honest about how well the address is known."""
    walk, conf = ad.get("walk"), ad.get("street_conf")
    if not prefs.has_place:
        return None
    to = f"до «{escape(prefs.place_name or 'твоєї точки')}»"
    if walk is None:
        return "🚶 Відстань невідома: адреси в оголошенні немає"
    if conf == "район":
        return f"🚶 Точної адреси немає; від центру району ~{walk} хв {to}"
    if conf == "сумнівно":
        return f"🚶 ~{walk} хв {to}, але адреса сумнівна, уточни"
    if conf in EXACT:
        return f"🚶 <b>{'' if ad.get('walk_exact') else '~'}{walk} хв</b> пішки {to}"
    return f"🚶 <b>~{walk} хв</b> пішки {to} (без номера будинку)"


def reasons(ad, prefs, prices=None):
    """(for, against): the few facts that decide whether to open the listing."""
    # A room is taken together with the people behind the wall, so they come first
    pro, con = (room.pros(ad), room.cons(ad)) if ad.get("rooms") == ROOM else ([], [])

    compared = market.versus(ad, prices or market.Market())
    if compared:
        percent, local, _ = compared
        where = "у районі" if local else "у місті"
        if percent <= -15:
            pro.append(f"на {-percent}% дешевше за схожі {where}")
        elif percent >= 15:
            con.append(f"на {percent}% дорожче за схожі {where}")

    if ad.get("price_other"):
        pro.append(f"в інших оголошеннях ця {kind(ad)} до {money(ad['price_other'])}")
    if ad.get("price_drop"):
        pro.append(f"ціна впала на {money(ad['price_drop'])}")
    if ad.get("commission") == "немає":
        pro.append("без комісії")
    if ad.get("utilities") == "входить":
        pro.append("комуналка входить у ціну")
    if ad.get("backup_power") == "є":
        pro.append("є резервне живлення")
    if prefs.pets and ad.get("pets") == "так":
        pro.append("можна з тваринами")
    if prefs.household == FAMILY and ad.get("kids") == "так":
        pro.append("можна з дітьми")
    if ad.get("layout_status") == layout.YES and (ad.get("rooms") or 0) >= 2:
        pro.append("кімнати роздільні")

    if ad.get("layout_status") == layout.NO:
        con.append("кімнати прохідні")
    elif ad.get("layout_status") == layout.MAYBE_NO:
        con.append("кімнати, мабуть, прохідні")
    if ad.get("commission") in ("повна", "половина"):
        fee = ad["price"] if ad["commission"] == "повна" else ad["price"] / 2
        con.append(f"комісія {money(fee)}")
    if ad.get("deposit"):
        months = int(ad["deposit"])
        con.append(f"депозит за {plural(months, 'місяць', 'місяці', 'місяців')}")
    if prefs.pets and ad.get("pets") != "так":
        con.append("про тварин не сказано, запитай")
    if prefs.power and ad.get("backup_power") != "є":
        con.append("про резервне живлення не сказано")
    if ad.get("floor") and ad.get("floor") == ad.get("total_floors") and ad["floor"] > 1:
        con.append("останній поверх")
    shot = ad.get("photo_rooms")
    if shot:
        missing = [w for w in ("кухні", "санвузла") if {"кухні": "кухня", "санвузла": "санвузол"}[w] not in shot]
        if missing:
            con.append("немає фото " + " і ".join(missing))
    if ad.get("restrictions") and ad["restrictions"] not in con:
        con.append(str(ad["restrictions"]))
    return pro, con


def _clip(items, limit):
    out, used = [], 0
    for item in items:
        item = item if len(item) <= 160 else item[:157].rstrip() + "…"
        if used + len(item) > limit:
            break
        out.append(item)
        used += len(item)
    return out


def card(ad, prefs, prices=None, note=None):
    """The whole card. `note` is a line above it: "Нова", "Ціна впала"."""
    rooms = ad.get("rooms")
    head = ROOMS_WORD.get(rooms, f"{rooms}-кімнатна" if rooms else "Квартира")
    where = ad.get("street") or (f"{ad['district']} район" if ad.get("district") else "адреси немає")
    if ad.get("street") and ad.get("district") and ad.get("street_conf") != "район":
        where += f", {ad['district']} район"
    lines = [f"<b>{note}</b>"] if note else []
    lines += [f"🏠 <b>{escape(head)}</b> · {escape(str(where))}", ""]

    lines.append(f"💰 <b>{money(ad['price'])}</b>")
    payers = payers_of(ad, prefs)
    if ad.get("cost") and (payers > 1 or round(ad["cost"]) > ad["price"]):
        # One honest number: utilities and the fee spread over the first year
        who = " з людини" if payers > 1 else ""
        lines[-1] += f"  →  ≈{money(ad['cost'])}{who} з комуналкою" + (
            " й комісією" if fee({"commission": None, "is_business": None, **ad}) else "")

    facts = []
    if ad.get("area"):
        facts.append(f"{ad['area']:g} м²")
    if ad.get("floor") and ad.get("total_floors"):
        facts.append(f"{ad['floor']}/{ad['total_floors']} поверх")
    if ad.get("renovation"):
        facts.append(str(ad["renovation"]).lower())
    if facts:
        lines.append("📐 " + escape(" · ".join(facts)))
    distance = place_line(ad, prefs)
    if distance:
        lines.append(distance)
    lines.append("🏢 Агенція" if ad.get("is_business") else "👤 Власник")

    pro, con = reasons(ad, prefs, prices)
    if pro:
        lines += ["", "✅ " + escape(" · ".join(_clip(pro, 220)))]
    if con:
        lines += ([] if pro else [""]) + ["⚠️ " + escape(" · ".join(_clip(con, 260)))]
    if ad.get("risk_level") in RISK_TITLE and ad.get("risk_flags"):
        lines += ["", f"<blockquote>{RISK_TITLE[ad['risk_level']]}: {escape(ad['risk_flags'])}</blockquote>"]

    sources = sorted({SITES.get(s, s) for s in (ad.get("source_group") or ad.get("source") or "").split(",") if s})
    account = age_words(ad.get("user_created"))
    tail = [posted(ad.get("days_listed")), f"акаунту {account}" if account else None, ", ".join(sources)]
    lines += ["", "<i>" + escape(" · ".join(x for x in tail if x)) + "</i>"]
    return "\n".join(lines)
