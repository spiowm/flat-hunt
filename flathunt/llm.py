"""Parsing listing descriptions with the Gemini model.

OLX structured parameters lack what matters most for the decision:
whether utilities are included in the price, the deposit, the agency fee,
whether pets are allowed, whether there is a generator. All of that lives
in free text.

The model is called once per listing and the result is stored, however many
people see it, so the cost depends on the market and not on the users.
Without a key the module silently does
nothing, and the rest of the pipeline works as before.
"""
import difflib
import json
import logging
import re

import requests

from . import budget, store

log = logging.getLogger(__name__)

SERVICE = "gemini"
PATIENCE = 3           # failures in a row after which the rest wait for the next pass

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

SCHEMA = {
    "type": "object",
    "properties": {
        "street": {"type": "string", "description": "Назва вулиці українською без слова «вулиця», порожньо якщо не вказана"},
        "house": {"type": "string", "description": "Номер будинку, порожньо якщо не вказаний"},
        "landmark": {"type": "string", "description": "Орієнтир, якщо вулиці немає: ТРЦ, парк, вокзал"},
        "commission": {"type": "string", "enum": ["немає", "половина", "повна", "невідомо"]},
        "utilities": {"type": "string", "enum": ["входить", "окремо", "невідомо"]},
        "deposit_months": {"type": "integer", "description": "Депозит у місячних платежах, 0 якщо не названий"},
        "min_term_months": {"type": "integer", "description": "Мінімальний термін оренди в місяцях, 0 якщо не названий"},
        "pets_allowed": {"type": "string", "enum": ["так", "ні", "невідомо"]},
        "kids_allowed": {"type": "string", "enum": ["так", "ні", "невідомо"]},
        "backup_power": {"type": "string", "enum": ["є", "немає", "невідомо"],
                          "description": "Генератор, інвертор, EcoFlow, зарядна станція, автономне живлення"},
        "separate_rooms": {"type": "string", "enum": ["так", "ні", "невідомо"],
                            "description": "Чи кімнати роздільні, тобто чи можна жити по кімнатах"},
        "red_flags": {"type": "string", "description": "Стисло: що в тексті насторожує, або порожньо"},
    },
    "required": ["street", "commission", "utilities", "backup_power", "separate_rooms"],
}

PROMPT = """Ти розбираєш оголошення про оренду квартири або кімнати у Львові.
Витягни факти ЛИШЕ з тексту. Нічого не вигадуй і не додумуй:
якщо чогось не написано, став «невідомо» або порожнє значення.

Заголовок: {title}

Опис:
{description}
"""


def enabled(cfg):
    return bool(cfg.get("llm", {}).get("gemini_key"))


class Unavailable(Exception):
    """The model did not answer. That says nothing about the description."""


def analyse(cfg, title, description, is_business=None):
    """Return a dict matching the schema, or None when there is no answer for this very text."""
    key = cfg["llm"]["gemini_key"]
    model = cfg["llm"]["model"]
    body = {
        "contents": [{"parts": [{"text": PROMPT.format(title=title or "", description=(description or "")[:4000])}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": SCHEMA,
            # An answer takes about a hundred tokens. A model that starts to repeat
            # itself would otherwise go on, and be paid for, up to 64 thousand
            "maxOutputTokens": 2048,
            # Extracting facts from a short description needs no reasoning,
            # and thinking is billed as output tokens at the highest rate:
            # without this line every call spent three to seven hundred
            # thinking tokens and cost four times more for the same result.
            "thinkingConfig": {"thinkingLevel": "low"},
        },
    }
    try:
        r = requests.post(ENDPOINT.format(model=model), headers={"x-goog-api-key": key}, json=body, timeout=60)
    except requests.RequestException as exc:
        raise Unavailable(type(exc).__name__) from exc
    if not r.ok:
        # A refused key is quoted in the answer
        log.warning("gemini answered %s: %s", r.status_code, r.text.replace(key, "***")[:200])
        raise Unavailable(str(r.status_code))
    answer = None
    try:
        answer = r.json()
        parts = answer["candidates"][0]["content"]["parts"]
        data = _sane(json.loads("".join(p.get("text", "") for p in parts if not p.get("thought"))))
    except Exception as exc:
        log.warning("gemini gave no answer: %s", _refusal(answer) or type(exc).__name__)
        return None
    _grounded(data, f"{title} {description}", is_business)
    return data


def _refusal(answer):
    """Why the text is missing or cut off: SAFETY, PROHIBITED_CONTENT, MAX_TOKENS."""
    try:
        blocked = (answer.get("promptFeedback") or {}).get("blockReason")
        return blocked or answer["candidates"][0].get("finishReason")
    except (AttributeError, LookupError, TypeError):
        return None


# Months above this are a sum of money that got into the wrong field
MAX_MONTHS = {"deposit_months": 6, "min_term_months": 36}
# The description is written by a stranger, who can also ask the model to pass something on
CONTACT = re.compile(r"https?:|www\.|t\.me|@|\b(?:38)?\(?0[3-9]\d[\s)-]*\d\d|\d{4}[ -]?\d{4}[ -]?\d{4}")


def _sane(data):
    """Only the fields and the values of the schema, whatever the text talked the model into."""
    clean = {}
    for field, rule in SCHEMA["properties"].items():
        value = data.get(field)
        if rule["type"] == "integer":
            whole = isinstance(value, int) and not isinstance(value, bool)
            clean[field] = value if whole and 0 <= value <= MAX_MONTHS[field] else 0
        elif "enum" in rule:
            clean[field] = value if value in rule["enum"] else "невідомо"
        else:
            clean[field] = " ".join(value.split())[:120] if isinstance(value, str) else ""
    if CONTACT.search(clean["red_flags"]):
        clean["red_flags"] = ""
    return clean


# Evidence in the text for every claim. The model tends to fill in
# something plausible instead of "невідомо" (unknown), especially a cheap
# one, and an invented "commission: none" immediately lowers the cost
# estimate and adds points. So every claim must be backed by the description itself.
# "кот" alone is found in "котел", and every third flat has one
PETS = ("тварин", "животн", "улюбленц", " кіт", "котик", "котів", " коти", " кота", " котом", "кошк", "собак", "песик")
KIDS = ("дітей", "дітьми", "діти", "дитин", "детей", "детьми")
POWER = ("генератор", "інвертор", "ecoflow", "резервн", "акумулятор", "зарядна станц", "зарядною станц",
         "безперебійн", "без електроенерг", "не залежить від світл", "при відключенн")

EVIDENCE = {
    ("commission", "немає"): ("без комісі", "без комиссии", "комісії нема", "безкомісійн",
                               "без посередник", "від власника", "власник здає"),
    ("commission", "повна"): ("комісі", "комиссия"),
    ("commission", "половина"): ("комісі", "комиссия"),
    ("utilities", "входить"): ("включен", "врахован", "входить", "все включ", "з комунал"),
    ("utilities", "окремо"): ("комунал", "окремо", "додатково", "лічильник"),
    ("backup_power", "є"): POWER,
    ("backup_power", "немає"): POWER,
    ("pets_allowed", "ні"): PETS,
    ("pets_allowed", "так"): PETS,
    ("kids_allowed", "ні"): KIDS,
    ("kids_allowed", "так"): KIDS,
}
# "міс" alone is in "місто" and in "грн/міс"
MONTHS = {
    "deposit_months": ("депозит", "застав", "завдат", "гарантійн", "страхов", "останній міс", "останнього міс",
                       "перший і останн", "перший та останн", "за 2 міс", "за два міс"),
    "min_term_months": ("термін", "довгостр", "тривал", "місяців", "6 міс", "12 міс", " рік", " року", "півроку"),
}


def _grounded(data, text, is_business=None):
    """Drop claims that have nothing in the text to back them.

    Support is not only the words of the description. If the listing was
    posted by an owner rather than an agency, "no commission" is a sound
    conclusion, not an invention: owners do not charge a commission.
    """
    low = (text or "").lower()
    dropped = []
    for (field, value), markers in EVIDENCE.items():
        if data.get(field) != value:
            continue
        if field == "commission" and value == "немає" and is_business == 0:
            continue
        if not any(m in low for m in markers):
            data[field] = "невідомо"
            dropped.append(f"{field}={value}")
    for field, markers in MONTHS.items():
        if data.get(field) and not any(m in low for m in markers):
            data[field] = 0
            dropped.append(field)
    # The model corrects typos and declension, so the street is compared loosely
    street = re.findall(r"[^\W\d_]+", (data.get("street") or "").lower())
    if street and not difflib.get_close_matches(street[-1], set(re.findall(r"[^\W\d_]+", low)), 1, 0.7):
        data["street"] = data["house"] = ""
        dropped.append("street")
    house = re.match(r"\d+", data.get("house") or "")
    if data.get("house") and not (house and re.search(rf"(?<!\d){house.group()}(?!\d)", low)):
        data["house"] = ""
        dropped.append("house")
    return dropped


def _clean(value):
    value = (value or "").strip()
    return None if value in ("", "невідомо", "0") else value


def apply_to(ad, data):
    """Spread the model's answer over the listing fields."""
    if not data:
        return ad

    # Street only if the regex failed; it is more precise where it worked
    if not ad.get("street"):
        street = _clean(data.get("street"))
        if street:
            house = _clean(data.get("house"))
            ad["street"] = f"{street}, {house}" if house else street
            ad["street_conf"] = "модель+буд" if house else "модель"
        elif _clean(data.get("landmark")):
            ad["landmark"] = _clean(data.get("landmark"))

    ad["commission"] = _clean(data.get("commission"))
    ad["utilities"] = _clean(data.get("utilities"))
    ad["deposit"] = str(data["deposit_months"]) if data.get("deposit_months") else None
    ad["min_term"] = str(data["min_term_months"]) if data.get("min_term_months") else None
    ad["backup_power"] = _clean(data.get("backup_power"))
    ad["pets"] = _clean(data.get("pets_allowed"))
    ad["kids"] = _clean(data.get("kids_allowed"))

    limits = []
    if (data.get("min_term_months") or 0) >= 12:
        limits.append(f"мінімум {data['min_term_months']} міс.")
    if _clean(data.get("red_flags")):
        limits.append(data["red_flags"].strip())
    ad["restrictions"] = "; ".join(limits) or None

    # This used to be written to an underscored field, which upsert drops,
    # so the model's verdict on separate rooms was lost every time.
    verdict = data.get("separate_rooms")
    ad["separate_rooms"] = verdict if verdict in ("так", "ні") else None
    ad["llm_done"] = 1
    return ad


# Everything the model can fill in. The address goes separately, see below.
ENRICHED = ("commission", "utilities", "deposit", "min_term", "restrictions",
            "backup_power", "pets", "kids", "separate_rooms")


def enrich(conn, cfg, ad_ids):
    """Run the given listings through the model, once each. Returns how many were parsed.

    The caller picks the listings: a description nobody would ever be shown is
    not worth the money.
    """
    done = failures = 0
    for ad_id in ad_ids:
        row = store.get_ad(conn, ad_id)
        if row is None or row["llm_done"]:
            continue
        if failures >= PATIENCE:
            log.warning("gemini does not answer, the rest waits for the next pass")
            break
        # One by one: an outage used to take forty off the daily allowance on every
        # pass, and after an hour and a half the model was silent for a day
        budget.charge(conn, SERVICE)
        try:
            data = analyse(cfg, row["title"], row["description"], row["is_business"])
        except Unavailable as exc:
            # The model is down or the quota is over. Three such passes used to
            # write off forty best listings for good
            log.warning("gemini failed: %s", exc)
            failures += 1
            continue
        if data is None:
            # This text has no answer. It is tried a few times, not on every pass
            conn.execute("UPDATE ads SET llm_done = CASE WHEN llm_tries >= 2 THEN -1 ELSE 0 END, "
                         "llm_tries = llm_tries + 1 WHERE id = ?", (ad_id,))
            conn.commit()
            failures += 1
            continue
        failures = 0

        # A street the geocoder does not know is most often a typo, and the model corrects those
        unknown = row["street_conf"] == "район" and not row["street_kind"]
        ad = {"id": ad_id, "street": None if unknown else row["street"]}
        apply_to(ad, data)
        # A fact the site itself gave is never replaced by a guess from the text
        values = {f: ad[f] for f in ENRICHED if ad.get(f) is not None and row[f] is None}
        if ad.get("street") and ad["street"] != row["street"]:
            # A new address invalidates the point derived from the old one.
            # Without this the record has "модель+буд" precision while the
            # coordinates stay at the district centre.
            values |= {"street": ad["street"], "street_conf": ad["street_conf"], "lat": None, "lon": None}
        values["llm_done"] = 1
        sets = ", ".join(f"{k} = ?" for k in values)
        conn.execute(f"UPDATE ads SET {sets} WHERE id = ?", [*values.values(), ad_id])
        conn.commit()
        done += 1
    return done
