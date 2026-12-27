"""One flat, one card.

The same flat arrives many times: directly and through LUN, from the owner
and from three agencies, with a rounded area and another price. Three signs
link two listings: the same link, the same address with the same numbers, the
same first photo.

All links are gathered first and only then is one listing chosen per group.
Three independent passes used to do this, and they could mark two copies as
duplicates of each other, which hid the flat altogether.
"""
from datetime import UTC, datetime, timedelta

from . import match, photo, risk, store

STOLEN = "ті самі фото в іншої квартири"

# Listings that differ by less ask the same: every site has its own dollar rate
SAME_PRICE = 1.03
# A listing taken down this recently still links the flat to its next listing,
# so that a repost is not news to those who have already seen or hidden it
REMEMBER = timedelta(days=30)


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


def _fingerprint(row):
    """Property key, robust to the source and small price differences."""
    street, _ = store.split_address(row["street"])
    if not street or not row["area"] or not row["price"]:
        return None
    # 500 UAH step: agencies round differently
    return _is_room(row), round(row["price"] / 500), round(row["area"]), row["floor"], street


def _same_place(a, b):
    """Whether two addresses may be one: the house matters only when both know it."""
    (street_a, house_a), (street_b, house_b) = store.split_address(a), store.split_address(b)
    if not street_a or not street_b:
        return True
    # "Алейхема" and "Алейхема-Шолома", "Крип'якевича" with another apostrophe
    return street_a[:5] == street_b[:5] and (not house_a or not house_b or house_a == house_b)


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
    clusters = []
    for row in rows:
        if not row["photo_hash"]:
            continue
        for cluster in clusters:
            if (_is_room(row) == _is_room(cluster[0])
                    and photo.distance(row["photo_hash"], cluster[0]["photo_hash"]) <= photo.SAME):
                cluster.append(row)
                break
        else:
            clusters.append([row])
    return [c for c in clusters if len(c) > 1]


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
        """SELECT id, url, source, price, area, floor, rooms, street, first_seen, is_business, commission,
                  photo_hash, risk_flags, risk_level, user_created, misses
           FROM ads WHERE unfit IS NULL AND (ifnull(misses, 0) < ? OR last_seen > ?)""",
        (store.MISS_LIMIT, recent)).fetchall()
    suspicious = {r["id"] for r in rows if r["risk_level"] in ("medium", "high")}
    groups = _Groups()

    by_url, by_numbers = {}, {}
    for row in rows:
        url, numbers = store.norm_url(row["url"]), _fingerprint(row)
        if url:
            groups.join(row["id"], by_url.setdefault((_is_room(row), url), row["id"]))
        if numbers:
            twins = by_numbers.setdefault(numbers, [])
            for twin in twins:
                if _same_place(row["street"], twin["street"]):
                    groups.join(row["id"], twin["id"])
            twins.append(row)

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
