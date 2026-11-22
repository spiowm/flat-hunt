"""Signs of possible fraud.

Nothing is rejected here, only flagged. The decision is up to the person,
but the card must show what to look at before transferring a deposit.
"""
import re
from datetime import UTC, datetime

YOUNG_ACCOUNT_DAYS = 120       # "the account is only a few months old"
VERY_YOUNG_ACCOUNT_DAYS = 30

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


def _age_days(created):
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

    age = _age_days(ad.get("user_created"))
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
        if own < median_price_per_m2 * 0.6:
            out.append("ціна нижча за ринок на 40%+")

    if not ad.get("photos"):
        out.append("без фото")

    # A phone number in the text instead of the OLX button bypasses moderation
    if re.search(r"\+?38?0\d{2}[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}", text):
        out.append("телефон у тексті")

    return out


def corpus_flags(conn):
    """Signs visible only across the whole set, not in a single listing.

    The main one: a fresh account with several listings. An owner who has
    just registered posts one flat. Several in a day from a day-old account
    is either a new middleman or a scheme, and in both cases worth a closer
    look.
    """
    rows = conn.execute(
        """SELECT user_id, count(*) n, min(user_created) created
           FROM ads WHERE user_id IS NOT NULL AND rejected IS NULL
           GROUP BY user_id HAVING n > 1"""
    ).fetchall()

    marked = 0
    for row in rows:
        age = _age_days(row["created"])
        if age is None or age >= YOUNG_ACCOUNT_DAYS:
            continue
        mark = f"акаунту {age} дн. і вже {row['n']} оголошення"
        for ad in conn.execute(
            "SELECT id, risk_flags FROM ads WHERE user_id = ? AND rejected IS NULL",
            (row["user_id"],),
        ).fetchall():
            if mark in (ad["risk_flags"] or ""):
                continue
            flags = [f for f in (ad["risk_flags"] or "").split("; ") if f and "акаунту" not in f]
            flags.append(mark)
            conn.execute(
                "UPDATE ads SET risk_flags = ?, risk_level = ?, score = max(0, score - 12) WHERE id = ?",
                ("; ".join(flags), "medium" if age > 3 else "high", ad["id"]),
            )
            marked += 1
    conn.commit()
    return marked


def level(flag_list):
    """Overall level: the more matches, the more suspicious."""
    if not flag_list:
        return None
    heavy = {"просить передоплату", "не показує особисто", "ціна нижча за ринок на 40%+"}
    # A fresh account is no longer "low": this is exactly what contact harvesting looks like
    fresh = any(f.startswith("акаунту лише") or "і вже" in f for f in flag_list)
    if fresh or len(set(flag_list) & heavy) >= 2 or len(flag_list) >= 3:
        return "high"
    if set(flag_list) & heavy:
        return "medium"
    return "low"
