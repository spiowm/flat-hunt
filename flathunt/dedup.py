"""One flat, one card.

The same flat arrives many times: directly and through LUN, from the owner
and from three agencies, with a rounded area and another price. Three signs
link two listings: the same link, the same address with the same numbers, the
same first photo.

All links are gathered first and only then is one listing chosen per group.
Three independent passes used to do this, and they could mark two copies as
duplicates of each other, which hid the flat altogether.
"""
from . import photo, risk, store

STOLEN = "ті самі фото в іншої квартири"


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


def _fingerprint(row):
    """Property key, robust to the source and small price differences."""
    street, _ = store.split_address(row["street"])
    if not street or not row["area"] or not row["price"]:
        return None
    # 500 UAH step: agencies round differently
    return round(row["price"] / 500), round(row["area"]), row["floor"], street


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
            if photo.distance(row["photo_hash"], cluster[0]["photo_hash"]) <= photo.SAME:
                cluster.append(row)
                break
        else:
            clusters.append([row])
    return [c for c in clusters if len(c) > 1]


def _rank(row):
    """The owner's listing comes first, since it is the one without a fee,
    then the site itself before an aggregator copy, then the oldest."""
    return (row["is_business"] or 0, row["id"].startswith("lun:"), row["first_seen"] or "")


def sweep(conn):
    """Recompute duplicates over live listings. Returns (duplicates, stolen photos)."""
    rows = conn.execute(
        """SELECT id, url, source, price, area, floor, rooms, street, first_seen, is_business,
                  photo_hash, risk_flags, risk_level, user_created
           FROM ads WHERE ifnull(misses, 0) < ? AND unfit IS NULL""", (store.MISS_LIMIT,)).fetchall()
    groups = _Groups()

    by_url, by_numbers = {}, {}
    for row in rows:
        url, numbers = store.norm_url(row["url"]), _fingerprint(row)
        if url:
            groups.join(row["id"], by_url.setdefault(url, row["id"]))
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
        if len({groups.find(r["id"]) for r in cluster}) > 1 and len(cluster) <= 4:
            for row in cluster:
                age = risk.age_days(row["user_created"])
                risk.mark(conn, row, STOLEN, "high" if age is not None and age < 365 else "medium")
                stolen += 1

    members = {}
    for row in rows:
        members.setdefault(groups.find(row["id"]), []).append(row)

    conn.execute("UPDATE ads SET dup_of = NULL, source_group = NULL WHERE dup_of IS NOT NULL")
    marked = 0
    for group in members.values():
        if len(group) < 2:
            continue
        group.sort(key=_rank)
        canonical = group[0]["id"]
        sources = ",".join(sorted({r["source"] for r in group}))
        for other in group[1:]:
            conn.execute("UPDATE ads SET dup_of = ? WHERE id = ?", (canonical, other["id"]))
            store.merge_from_duplicate(conn, canonical, other["id"])
            marked += 1
        conn.execute("UPDATE ads SET source_group = ? WHERE id = ?", (sources, canonical))
    conn.commit()
    return marked, stolen
