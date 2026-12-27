"""Whether the rooms can be lived in separately.

For a three-room flat this is the main question: it only makes sense when
the rooms are isolated rather than walk-through. The signal comes from four
sources, in decreasing order of reliability.

**OLX field.** The site returns "Планування" (layout) right in the listing
parameters as `layout`. The code used to look for it as `flat_planning` and
`planning`, which OLX does not have, so the column was empty across the
whole database. In fact the field is filled in 69 percent of three-room ads.

**Words in the text.** "Суміжна", "прохідна", "вагончик" (adjoining,
walk-through, "railcar" layout).

**Model parsing.** The model extracted `separate_rooms` before too, but the
result was written to an underscored field and silently lost on save.

**Area.** When nothing is said, the floor area is left. On 126 OLX
listings with a known layout:

    under 55 m²   separate 40%,  walk-through 60%
    55-64 m²      separate 28%,  walk-through 57%
    65-74 m²      separate 88%,  walk-through  3%
    75+   m²      separate 79%,  walk-through  4%

So a three-room flat under 65 m² is walk-through more often than not: an
old Khrushchev-era block. Above the threshold about eight in ten are
isolated. Two-room flats show no such pattern, so the area guess is made
only for three-room flats and is honestly marked as a guess.
"""
import re

# Values of the OLX "Планування" (layout) field
SEPARATE_WORDS = ("роздільн", "ізольован", "двосторонн")
JOINED_WORDS = ("суміжн", "прохідн", "смежн", "вагончик", "трамвайчик")
# "Санвузол суміжний" is a bathroom with a toilet in it, "непрохідна територія"
# a closed yard: two thirds of the flats found by these words were not walk-through.
# A separate toilet in the same way passed for separate rooms
NOT_ROOMS = re.compile(
    r"\b(?:[сc]ан\w*вуз|с/[ву]|вигод|вбиральн|ванн|туалет|душ)\w*[^.;,\n•]{0,20}(?:суміжн|смежн)\w*"
    r"|\b(?:[сc]ан\w*вуз|с/[ву])\w*[^.;,\n•]{0,20}роздільний|вигоди\W{1,3}роздільні"
    r"|роздільний\s+(?:[сc]ан\w*вуз|с/[ву])\w*|роздільні\s+вигоди"
    r"|(?:суміжн|смежн)\w*[^.;,\n•]{0,12}?\b(?:[сc]ан\w*вуз|с/[ву]|вигод|ванн|туалет)\w*"
    r"|непрохідн\w*|(?:суміжн|смежн)\w*[\s-]*(?:ізольован|роздільн)\w*")
# "Дві окремі кімнати" says it only when it counts every room of the flat
ALL_APART = {n: re.compile(rf"\b(?:{n}|{word}) окрем(?:і|их) (?:\w+ )?(?:кімнат|спальн)")
             for n, word in ((2, "дві"), (3, "три"))}
# "Вільне планування" (open plan) is an empty shell without walls, not ready rooms
OPEN_PLAN = ("вільне планування", "відкрите планування")

YES, NO, MAYBE_NO = "так", "ні", "мабуть ні"

SMALL_THREE_ROOM_M2 = 65


def _text(ad):
    return f"{ad.get('title') or ''} {ad.get('description') or ''}".lower()


def status(ad, cfg=None):
    """"так" (yes) / "ні" (no) / "мабуть ні" (probably not) / None.

    None means genuinely unknown, which is not the same as "probably not":
    the card must show them differently, otherwise a guess reads as a fact.
    """
    rooms = ad.get("rooms") or 0
    if rooms < 2:
        return None

    layout = (ad.get("layout") or "").lower()
    if any(w in layout for w in JOINED_WORDS):
        return NO
    if any(w in layout for w in OPEN_PLAN):
        return NO
    if any(w in layout for w in SEPARATE_WORDS):
        return YES

    text = NOT_ROOMS.sub(" ", _text(ad))
    if any(w in text for w in JOINED_WORDS):
        return NO
    if any(w in text for w in SEPARATE_WORDS) or (rooms in ALL_APART and ALL_APART[rooms].search(text)):
        return YES

    from_model = ad.get("separate_rooms")
    if from_model in (YES, NO):
        return from_model

    # Only the area is left, and it can be trusted only for three-room flats
    limit = (cfg or {}).get("layout", {}).get("small_three_room_m2", SMALL_THREE_ROOM_M2)
    area = ad.get("area")
    if rooms >= 3 and area and area < limit:
        return MAYBE_NO
    return None


WORD = {
    YES: "кімнати роздільні",
    NO: "кімнати прохідні — по окремих жити не вийде",
    MAYBE_NO: "площа замала для роздільних — швидше за все прохідні",
}
