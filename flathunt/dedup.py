"""One flat, one card.

The same flat arrives many times: directly and through LUN, from the owner
and from three agencies, with a rounded area and another price. Four signs link
two listings: the same link, the same address with the same numbers, the same
description on the same floor, the same first photo.

All links are gathered first and only then is one listing chosen per group.
Independent passes used to do this, and they could mark two copies as
duplicates of each other, which hid the flat altogether.
"""
import re
from datetime import UTC, datetime, timedelta

from . import match, photo, risk, store

STOLEN = "ті самі фото в іншої квартири"

# Listings that differ by less ask the same: every site has its own dollar rate
SAME_PRICE = 1.03
# A listing taken down this recently still links the flat to its next listing,
# so that a repost is not news to those who have already seen or hidden it
REMEMBER = timedelta(days=30)
# Letters and digits of a description that have to match. Of 71 pairs found by
# them alone there was not one with two different flats
OPENING = 160


class _Groups:
    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def join(self, a, b):
        self.parent[self.find(a)] = self.find(b)


def _is_room(row):
    """A room and the flat it is in have one address and the same photos, and are two different offers."""
    return row["rooms"] == 0           # prefs.ROOM


def _opening(row):
    """The beginning of the description with the floor.

    Agencies copy it word for word and lose the address: one street is "Джорджа
    Вашингтона" on OLX and "Галицькі Пасіки" on LUN, one house 93 and 93к5.
    """
    text = re.sub(r"\W+", "", (row["description"] or "").lower())[:OPENING]
    return (_is_room(row), row["floor"], text) if row["floor"] and len(text) == OPENING else None


def _retold(a, b):
    """Whether two listings with one description are one flat. An agent describes similar studios alike."""
    same_seller = a["user_id"] and a["user_id"] == b["user_id"]
    return (_close(a["area"], b["area"], 0.1) and _close(a["price"], b["price"], 0.1)
            and not (same_seller and a["area"] != b["area"]))


def _corner(row):
    """What two listings of one flat have to share exactly to be compared by numbers."""
    street, _ = store.split_address(row["street"])
    if not street or not row["area"] or not row["price"]:
        return None
    return _is_room(row), row["floor"], street


def _same_place(a, b):
    """Whether two addresses may be one: the house matters only when both know it."""
    (street_a, house_a), (street_b, house_b) = store.split_address(a), store.split_address(b)
    if not street_a or not street_b:
        return True
    # "Алейхема" and "Алейхема-Шолома", "Крип'якевича" with another apostrophe
    return street_a[:5] == street_b[:5] and (not house_a or not house_b or house_a == house_b)


def _same_numbers(a, b):
    """The same price and area, up to a dollar rate and a rounded metre.

    Rounding both to a step and comparing the results lost every flat that fell on
    two sides of a step: 80677 on LUN and 80944 on OLX, 70.4 m² and 70.5.
    """
    if not _same_place(a["street"], b["street"]) or not _close(a["price"], b["price"], 0.02):
        return False
    gap = abs(a["area"] - b["area"])
    if gap <= 0.5:
        return True
    # A metre of difference is also how two studios of one new building differ
    houses = {store.split_address(r["street"])[1] for r in (a, b)}
    return (gap <= 1 and not (a["user_id"] and a["user_id"] == b["user_id"])
            and (a["total_floors"] == b["total_floors"] or (len(houses) == 1 and None not in houses)))


def _close(a, b, share):
    return not a or not b or abs(a - b) <= share * max(a, b)


def _same_flat(a, b):
    """Whether two listings under the same picture are one flat.

    Two of three have to agree: the floor, the area, the price. Agents competing
    for one flat mix up any one of these, write the neighbouring street and
    count the kitchen as a room or not, so the address is not asked at all.
    """
    agree = (not a["floor"] or not b["floor"] or a["floor"] == b["floor"],
             _close(a["area"], b["area"], 0.1), _close(a["price"], b["price"], 0.1))
    return sum(agree) >= 2


def _photo_clusters(rows):
    """Listings with the first photo of the first one in the cluster.

    Two and a half million comparisons, so the hashes are parsed once, and a call
    for each of them is too much: it took two seconds of every judging.
    """
    clusters = {True: [], False: []}
    for row in rows:
        if not row["photo_hash"]:
            continue
        own, alike = int(row["photo_hash"], 16), clusters[_is_room(row)]
        for first, cluster in alike:
            if (own ^ first).bit_count() <= photo.SAME:
                cluster.append(row)
                break
        else:
            alike.append((own, [row]))
    return [cluster for kind in clusters.values() for _, cluster in kind if len(cluster) > 1]


def _live(row):
    return (row["misses"] or 0) < store.MISS_LIMIT


def _in_order(group, suspicious):
    """The listing to show comes first.

    That is the cheapest one over a year with the agency fee, then the owner,
    then the one whose seller's account is known, then the site itself before an
    aggregator copy, then the oldest. A copy with
    signs of fraud never stands for the flat while there is a clean one: a low
    price over somebody else's photos is the usual bait.
    """
    def yearly(row):
        return row["price"] + match.fee(row) if row["price"] else float("inf")

    def doubtful(row):
        return not _live(row) or row["id"] in suspicious

    cheapest = min((yearly(r) for r in group if not doubtful(r)), default=float("inf"))
    return sorted(group, key=lambda r: (
        not _live(r), doubtful(r), yearly(r) > cheapest * SAME_PRICE, r["is_business"] or 0,
        r["user_created"] is None, r["id"].startswith("lun:"), r["first_seen"] or ""))


def _share_verdicts(conn):
    """One link is one listing: what hides it hides its aggregator copy too.

    LUN dates a copy by the day it noticed it, cuts the text and knows nothing of
    the reports, so thirty listings hidden as bait were still shown through it.
    """
    rows = conn.execute("SELECT id, url, rooms, unfit FROM ads WHERE url IS NOT NULL").fetchall()
    verdicts = {(_is_room(r), store.norm_url(r["url"])): r["unfit"]
                for r in rows if r["unfit"] and r["unfit"] != "not checked yet"}
    for row in rows:
        verdict = verdicts.get((_is_room(row), store.norm_url(row["url"])))
        if verdict and not row["unfit"]:
            conn.execute("UPDATE ads SET unfit = ? WHERE id = ?", (verdict, row["id"]))


def sweep(conn):
    """Recompute duplicates. Returns (duplicates, stolen photos)."""
    _share_verdicts(conn)
    recent = (datetime.now(UTC) - REMEMBER).isoformat(timespec="seconds")
    rows = conn.execute(
        """SELECT id, url, source, price, area, floor, total_floors, rooms, street, description, first_seen,
                  is_business, commission, photo_hash, risk_flags, risk_level, user_id, user_created, misses
           FROM ads WHERE unfit IS NULL AND (ifnull(misses, 0) < ? OR last_seen > ?)""",
        (store.MISS_LIMIT, recent)).fetchall()
    suspicious = {r["id"] for r in rows if r["risk_level"] in ("medium", "high")}
    groups = _Groups()

    by_url, alike = {}, {}
    for row in rows:
        url = store.norm_url(row["url"])
        if url:
            groups.join(row["id"], by_url.setdefault((_is_room(row), url), row["id"]))
        for key, same in ((_corner(row), _same_numbers), (_opening(row), _retold)):
            if key:
                others = alike.setdefault((same, key), [])
                for other in others:
                    if same(row, other):
                        groups.join(row["id"], other["id"])
                others.append(row)

    stolen = 0
    for cluster in _photo_clusters(rows):
        for i, row in enumerate(cluster):
            for other in cluster[:i]:
                if _same_flat(row, other):
                    groups.join(row["id"], other["id"])
        # Another flat under the same picture. Agencies do it out of laziness,
        # one photo for a whole building, a scheme does it with accounts made
        # for the purpose. An agency logo repeats dozens of times and is skipped.
        cluster = [r for r in cluster if _live(r)]
        if len({groups.find(r["id"]) for r in cluster}) > 1 and len(cluster) <= 4:
            for row in cluster:
                suspicious.add(row["id"])
                age = risk.age_days(row["user_created"])
                risk.mark(conn, row, STOLEN, "high" if age is not None and age < 365 else "medium")
                stolen += 1

    members = {}
    for row in rows:
        members.setdefault(groups.find(row["id"]), []).append(row)

    conn.execute("""UPDATE ads SET dup_of = NULL, source_group = NULL, price_other = NULL
                    WHERE dup_of IS NOT NULL OR source_group IS NOT NULL""")
    marked = 0
    for group in members.values():
        live = [r for r in group if _live(r)]
        if len(group) < 2 or not live:
            continue
        first, *others = _in_order(group, suspicious)
        for other in others:
            conn.execute("UPDATE ads SET dup_of = ? WHERE id = ?", (first["id"], other["id"]))
            store.merge_from_duplicate(conn, first["id"], other["id"])
            marked += _live(other)
        asked = [r["price"] for r in live if r["price"] and r["id"] not in suspicious]
        dearest = max(asked, default=0)
        conn.execute("UPDATE ads SET source_group = ?, price_other = ? WHERE id = ?", (
            ",".join(sorted({r["source"] for r in live})),
            dearest if first["price"] and dearest > first["price"] * SAME_PRICE else None, first["id"]))
    store.follow_copies(conn)
    conn.commit()
    return marked, stolen
