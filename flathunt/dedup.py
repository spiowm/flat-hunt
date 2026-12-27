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

STOLEN = "ті самі фото на іншій адресі"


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
                  photo_hash, risk_flags, risk_level
           FROM ads WHERE ifnull(misses, 0) < ? AND unfit IS NULL""", (store.MISS_LIMIT,)).fetchall()
    groups = _Groups()

    by_url, by_numbers = {}, {}
    for row in rows:
        url, numbers = store._norm_url(row["url"]), _fingerprint(row)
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
        first = cluster[0]
        same = [r for r in cluster if r["rooms"] == first["rooms"] and
                (r["price"] == first["price"] or _same_place(r["street"], first["street"]))]
        for row in same[1:]:
            groups.join(row["id"], first["id"])
        # Different addresses under the same pictures: the pictures were taken
        # from somewhere. An agency logo as the first photo looks the same way,
        # but it repeats dozens of times, a stolen set does not.
        others = [r for r in cluster if r not in same]
        if others and len(cluster) <= 4:
            for row in cluster:
                risk.mark(conn, row, STOLEN, "high")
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
