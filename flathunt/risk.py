"""Signs of possible fraud.

Nothing is rejected here, only flagged. The decision is up to the person,
but the card must show what to look at before transferring a deposit.
"""
import re
from collections import defaultdict
from datetime import UTC, datetime
from statistics import median

from . import market, store

YOUNG_ACCOUNT_DAYS = 120       # "the account is only a few months old"
VERY_YOUNG_ACCOUNT_DAYS = 30

# Nine or ten alike one-room flats from an account of five weeks are the same
# scheme as from one of three: the accounts simply grow old. A new agent has
# fewer, the next account with as many is over a hundred days old
CROWD_SIZE = 8
CROWD_DAYS = 60

# Six accounts kept 208 listings between them: template texts, photos taken from
# one another, seven to ten months on the site and still 13-30% below the market.
# A cheap flat is gone in days, so a seller whose every flat is cheap and stays
# is collecting phone numbers. Agencies with as many old listings ask more than
# the market, not less
FARM_SIZE = 10
FARM_DAYS = 180
FARM_DISCOUNT = -10

# The rental classic: a price well below the market plus money up front.
# Words about booking mean nothing on their own: "вільна, готова до
# бронювання та перегляду" (available, ready to book and view) is an
# ordinary invitation to come and look. So money context is needed nearby,
# otherwise the best find of the day gets a scary warning for nothing.
PREPAY = ("завдаток", "передоплат", "предоплат", "аванс наперед",
          "закріпити за собою", "перерахувати на карт", "перекажіть",
          "оплата за бронь", "за бронювання", "внести бронь")
REMOTE = ("не можу показати", "перебуваю за кордоном", "виїхав за кордон",
          "покажу по відео", "огляд по відеозв", "ключі надішлю",
          "ключі передам через", "нова пошта ключі")
URGENCY = ("тільки сьогодні", "терміново здам", "перший хто", "залишилось кілька годин")


CHEAP = "ціна підозріло низька"
# A daily rate, a typo or bait. Between 0.26 and 0.35 of the median there was
# not a single listing, so the line is drawn there
UNREAL = "ціна втричі нижча за ринок"


LEVELS = (None, "low", "medium", "high")


def age_days(created):
    if not created:
        return None
    try:
        dt = datetime.fromisoformat(created)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (datetime.now(UTC) - dt).days


def flags(ad, median_price_per_m2=None):
    """Return a list of short risk labels."""
    out = []
    text = f"{ad.get('title') or ''} {ad.get('description') or ''}".lower()

    age = age_days(ad.get("user_created"))
    if age is not None:
        if age < VERY_YOUNG_ACCOUNT_DAYS:
            # An account younger than a month is a heavy signal on its own.
            # A real owner usually has an account older than the listing.
            out.append(f"акаунту лише {age} дн.")
        elif age < YOUNG_ACCOUNT_DAYS:
            out.append(f"акаунту {age // 30 or 1} міс.")

    if any(w in text for w in PREPAY):
        out.append("просить передоплату")
    if any(w in text for w in REMOTE):
        out.append("не показує особисто")
    if any(w in text for w in URGENCY):
        out.append("тисне терміновістю")

    # A too-good price is the main bait in a rental scam
    if median_price_per_m2 and ad.get("price") and ad.get("area"):
        own = ad["price"] / ad["area"]
        if own < median_price_per_m2 * 0.3:
            out.append(UNREAL)
        elif own < median_price_per_m2 * 0.6:
            out.append(CHEAP)

    if not ad.get("photos"):
        out.append("без фото")

    # A phone number in the text instead of the OLX button bypasses moderation
    if re.search(r"\+?38?0\d{2}[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}", text):
        out.append("телефон у тексті")

    return out


def mark(conn, row, flag, lvl):
    """Add one flag to a stored listing. The level only goes up."""
    flags = [f for f in (row["risk_flags"] or "").split("; ") if f]
    if flag not in flags:
        flags.append(flag)
    conn.execute("UPDATE ads SET risk_flags = ?, risk_level = ? WHERE id = ?",
                 ("; ".join(flags), max(lvl, row["risk_level"], key=LEVELS.index), row["id"]))


def corpus_flags(conn):
    """Signs visible only across the whole set, not in a single listing.

    The main one: a fresh account with several listings. An owner who has
    just registered posts one flat. Several in a day from a day-old account
    is either a new middleman or a scheme, and in both cases worth a closer
    look.
    """
    rows = conn.execute(
        """SELECT user_id, sum(id LIKE 'olx:%') n, min(user_created) created   -- copies are not counted
           FROM ads WHERE user_id IS NOT NULL AND unfit IS NULL AND user_created IS NOT NULL
           GROUP BY user_id HAVING n > 1"""
    ).fetchall()

    marked = 0
    for row in rows:
        age = age_days(row["created"])
        if age is None or age >= YOUNG_ACCOUNT_DAYS:
            continue
        crowd = age < CROWD_DAYS and row["n"] >= CROWD_SIZE
        for ad in conn.execute(
            "SELECT id, risk_flags, risk_level FROM ads WHERE user_id = ? AND unfit IS NULL",
            (row["user_id"],),
        ).fetchall():
            fresh = age < VERY_YOUNG_ACCOUNT_DAYS or crowd or ad["risk_level"] == "high"
            mark(conn, ad, f"новий акаунт, оголошень: {row['n']}", "high" if fresh else "medium")
            marked += 1
    _mark_farms(conn)
    conn.commit()
    return marked


def _mark_farms(conn):
    """Hide sellers whose many flats are all cheap and all old."""
    # Listings already hidden for their age count too: they are the same bait
    rows = [dict(r) for r in conn.execute(
        """SELECT id, user_id, price, rooms, area, district, days_listed, risk_flags, risk_level
           FROM ads WHERE ifnull(misses, 0) < ?""", (store.MISS_LIMIT,))]
    prices = market.survey(rows)
    sellers = defaultdict(list)
    for ad in rows:
        if ad["user_id"]:
            # LUN copies carry the account of OLX, while DIM.RIA numbers its own
            sellers[ad["id"].startswith("dimria:"), ad["user_id"]].append(ad)
    for ads in sellers.values():
        own = [ad for ad in ads if not ad["id"].startswith("lun:")]
        against = [v[0] for v in (market.versus(ad, prices) for ad in own) if v]
        if (len(own) >= FARM_SIZE and against and median(against) <= FARM_DISCOUNT
                and median(ad["days_listed"] or 0 for ad in own) >= FARM_DAYS):
            for ad in ads:
                mark(conn, ad, f"старі дешеві оголошення, у продавця їх {len(own)}", "high")


ENOUGH_REPORTS = 2


def reported(conn):
    """What people said about a listing with the buttons under it.

    One report warns the others, two different people hide the listing from
    everybody. One is not enough to hide: it may be a slip of the finger, or
    somebody clearing the way to a flat they want.
    """
    for row in conn.execute(
            """SELECT a.id, a.risk_flags, a.risk_level, r.kind, count(DISTINCT r.chat_id) n
               FROM reactions r JOIN ads a ON a.id = r.ad_id
               WHERE r.kind IN ('scam', 'rented') GROUP BY a.id, r.kind""").fetchall():
        enough = row["n"] >= ENOUGH_REPORTS
        if row["kind"] == "scam":
            mark(conn, row, "скаржаться на шахрайство",
                 "high" if enough or row["risk_level"] == "high" else "medium")
        elif enough:
            conn.execute("UPDATE ads SET unfit = 'reported as rented' WHERE id = ?", (row["id"],))
    conn.commit()


def level(flag_list):
    """Overall level: the more matches, the more suspicious."""
    if not flag_list:
        return None
    heavy = {"просить передоплату", "не показує особисто", UNREAL} & set(flag_list)
    # Thirty-four "owners" from accounts under a month old, all with one style
    # of description and a price just below the market: that is a farm
    fresh = any(f.startswith("акаунту лише") for f in flag_list)
    young = any(f.startswith("акаунту") for f in flag_list)
    if fresh or len(heavy) >= 2 or len(flag_list) >= 3:
        return "high"
    # A low price alone is mostly an honest old flat, the best find there is:
    # the median is set by new buildings. It counts next to another sign.
    if heavy or (CHEAP in flag_list and young):
        return "medium"
    return "low"
