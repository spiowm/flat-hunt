"""SQLite storage for listings and the geocoding cache."""
import os
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from . import budget

# In the container FLAT_HUNT_DB=/data/flats.db is set, so the database lives in the volume
DB_PATH = Path(os.environ.get("FLAT_HUNT_DB")
                or Path(__file__).resolve().parent.parent / "flats.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS ads (
    id            TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    ext_id        TEXT NOT NULL,
    url           TEXT,
    title         TEXT,
    description   TEXT,
    search_key    TEXT,
    people        INTEGER,
    price         INTEGER,
    rooms         INTEGER,
    area          REAL,
    floor         INTEGER,
    total_floors  INTEGER,
    layout        TEXT,
    renovation    TEXT,
    furniture     TEXT,
    house_type    TEXT,
    city          TEXT,
    district      TEXT,
    street        TEXT,
    street_conf   TEXT,
    lat           REAL,
    lon           REAL,
    dist_km       REAL,
    is_business   INTEGER,
    seller        TEXT,
    user_id       TEXT,
    user_created  TEXT,
    user_verified TEXT,
    risk_flags    TEXT,
    risk_level    TEXT,
    map_url       TEXT,
    created_time  TEXT,
    refresh_time  TEXT,
    photos        INTEGER,
    score         INTEGER,
    tier          TEXT,
    rejected      TEXT,
    dup_of        TEXT,
    first_seen    TEXT,
    last_seen     TEXT,
    notified      INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_ads_notified ON ads(notified, rejected);
CREATE INDEX IF NOT EXISTS idx_ads_fingerprint ON ads(price, area, floor, street);

CREATE TABLE IF NOT EXISTS geocache (
    q       TEXT PRIMARY KEY,
    lat     REAL,
    lon     REAL,
    display TEXT,
    ts      TEXT
);

CREATE TABLE IF NOT EXISTS notifications (
    ad_id   TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    ts      TEXT,
    PRIMARY KEY (ad_id, chat_id)
);

CREATE TABLE IF NOT EXISTS price_history (
    ad_id TEXT NOT NULL,
    price INTEGER,
    ts    TEXT,
    PRIMARY KEY (ad_id, price, ts)
);
CREATE INDEX IF NOT EXISTS idx_price_ad ON price_history(ad_id, ts);

CREATE TABLE IF NOT EXISTS runs (
    ts        TEXT,
    source    TEXT,
    fetched   INTEGER,
    new_ads   INTEGER,
    notified  INTEGER,
    note      TEXT
);
"""

FIELDS = [
    "id", "source", "ext_id", "url", "title", "description", "search_key", "people",
    "price", "rooms", "area", "floor", "total_floors", "layout", "renovation",
    "furniture", "house_type", "city", "district", "street", "street_conf", "lat",
    "lon", "dist_km", "is_business", "seller", "user_id", "user_created",
    "user_verified", "risk_flags", "risk_level", "map_url", "created_time",
    "separate_rooms", "layout_status",
    "refresh_time", "photos", "score", "tier", "rejected", "dup_of",
]


# Fields where None means "clear", not "unknown"
CLEARABLE = {"rejected", "risk_level", "risk_flags", "dup_of", "price_drop",
             "price_prev", "source_group", "layout_status"}


def now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect(path=DB_PATH):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.executescript(budget.SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn):
    """Add columns missing from an existing database."""
    have = {r["name"] for r in conn.execute("PRAGMA table_info(ads)")}
    for column, decl in (
        ("user_created", "TEXT"), ("user_verified", "TEXT"),
        ("risk_flags", "TEXT"), ("risk_level", "TEXT"), ("map_url", "TEXT"),
        ("source_group", "TEXT"), ("walk_min", "INTEGER"), ("walk_km", "REAL"),
        ("photo_hash", "TEXT"), ("photo_url", "TEXT"), ("commission", "TEXT"),
        ("utilities", "TEXT"), ("deposit", "TEXT"), ("min_term", "TEXT"),
        ("restrictions", "TEXT"), ("backup_power", "TEXT"), ("real_cost", "INTEGER"),
        ("llm_done", "INTEGER"), ("price_prev", "INTEGER"), ("price_drop", "INTEGER"),
        ("days_listed", "INTEGER"), ("misses", "INTEGER"), ("phone", "TEXT"), ("photo_rooms", "TEXT"),
        ("separate_rooms", "TEXT"), ("layout_status", "TEXT"),
    ):
        if column not in have:
            conn.execute(f"ALTER TABLE ads ADD COLUMN {column} {decl}")
    conn.commit()


def columns(conn):
    return {r["name"] for r in conn.execute("PRAGMA table_info(ads)")}


def upsert(conn, ad):
    """Update only the columns actually present in ad, and never overwrite
    something already known with an empty value.

    The second condition turned out to be critical. The collector builds a
    fresh object with nothing but OLX data. It does not know the address
    found by the model, so street = None there, and that None overwrote the
    stored address. On the next pass the model was not called again because
    of llm_done = 1, and the address was lost for good. This ate the flat on
    Mentsynskoho twice.
    """
    known = columns(conn)
    present = [k for k in ad if k in known and k != "id"]
    # An empty value must not erase a non-empty one, except for fields where
    # emptiness is the decision itself: the listing is no longer rejected,
    # the risk is gone, the duplicate came apart. There None must be written.
    present = [k for k in present if ad[k] is not None or k in CLEARABLE]

    is_new = conn.execute("SELECT 1 FROM ads WHERE id = ?", (ad["id"],)).fetchone() is None
    if is_new:
        cols = ["id", *present]
        marks = ", ".join("?" for _ in cols)
        conn.execute(
            f"INSERT INTO ads ({', '.join(cols)}, first_seen, last_seen) VALUES ({marks}, ?, ?)",
            [ad["id"]] + [ad[k] for k in present] + [now(), now()],
        )
    else:
        sets = ", ".join(f"{k} = ?" for k in present)
        conn.execute(
            f"UPDATE ads SET {sets}, last_seen = ? WHERE id = ?",
            [ad[k] for k in present] + [now(), ad["id"]],
        )
    return is_new


def mark_missing(conn, search_key, ads, threshold=2):
    """Mark listings that have disappeared from the results.

    The scope is the "config + source" pair, and that is essential. The
    first version counted misses by config only, so an OLX pass gave a miss
    to every LUN listing: they have the same r1 and r2, but of course they
    are not in the OLX results. Within two passes a whole new source died
    completely.

    Caution with the threshold is essential too: one network error must not
    hide half the database, so two consecutive misses are required.
    """
    if not ads:
        return 0
    seen_ids = [a["id"] for a in ads]
    sources = sorted({a.get("source") for a in ads if a.get("source")})
    if not sources:
        return 0
    marks = ",".join("?" for _ in seen_ids)
    src = ",".join("?" for _ in sources)
    conn.execute(f"UPDATE ads SET misses = 0 WHERE id IN ({marks})", list(seen_ids))
    conn.execute(
        f"""UPDATE ads SET misses = ifnull(misses, 0) + 1
            WHERE search_key = ? AND source IN ({src}) AND id NOT IN ({marks})""",
        [search_key, *sources, *seen_ids],
    )
    # Disappearance lives in a separate misses column, not in rejected. The
    # first version wrote it there, and the rescoring step, which recomputes
    # rejected on every pass, erased the mark a minute after it appeared.
    return conn.execute(
        f"""SELECT count(*) FROM ads WHERE search_key = ? AND source IN ({src})
            AND ifnull(misses, 0) >= ?""",
        [search_key, *sources, threshold],
    ).fetchone()[0]


MISS_LIMIT = 2


def mark_gone(conn, ad_id):
    """Take a listing out of the lists without touching rejected."""
    conn.execute("UPDATE ads SET misses = ? WHERE id = ?", (MISS_LIMIT, ad_id))


def gone_clause(alias="a"):
    """The "listing is still in the results" condition for queries."""
    return f"ifnull({alias}.misses, 0) < {MISS_LIMIT}"


def _norm_street(street):
    """"вул. Генерала Чупринки, 59" and "Чупринки 59" must match."""
    if not street:
        return None
    s = street.lower().replace("’", "'").replace("`", "'")
    for junk in ("вулиця ", "вул. ", "вул ", "проспект ", "просп. ", "пр. ", "площа ", "пл. "):
        s = s.replace(junk, "")
    for title in ("генерала ", "святого ", "св. ", "митрополита ", "академіка "):
        s = s.replace(title, "")
    return re.sub(r"[^a-zа-яіїєґ0-9]", "", s)


def _fingerprint(row):
    """Property key, robust to the source and small price differences."""
    return (
        round((row["price"] or 0) / 500),      # 500 UAH step: agencies round differently
        round(row["area"] or 0),
        row["floor"],
        _norm_street(row["street"]),
    )


def _norm_url(url):
    """The same listing from different sources has the same link."""
    if not url:
        return None
    u = url.split("?")[0].rstrip("/").lower()
    u = re.sub(r"^https?://(www\.)?", "", u)
    return u or None


# Fields the canonical listing takes from a duplicate if it lacks them.
# Deduplication must not lose data: a copy from another source often knows
# what the original does not. Measured on the live database: twenty-three
# pairs out of thirty-four lost photo categories, two lost the phone.
INHERIT = ("phone", "photo_rooms", "commission", "utilities", "backup_power",
           "deposit", "min_term", "area", "floor", "total_floors", "renovation")

# Address precision in decreasing order: coordinates from the source itself
# beat a guess at the middle of the street.
CONF_RANK = {"вул+буд": 4, "модель+буд": 3, "вул": 2, "модель": 2,
             "сумнівно": 1, "район": 0}


def merge_from_duplicate(conn, canonical_id, dup_id):
    """Copy into the canonical listing what it lacks, plus better coordinates."""
    can = conn.execute("SELECT * FROM ads WHERE id = ?", (canonical_id,)).fetchone()
    dup = conn.execute("SELECT * FROM ads WHERE id = ?", (dup_id,)).fetchone()
    if can is None or dup is None:
        return 0

    updates = {f: dup[f] for f in INHERIT if dup[f] is not None and can[f] is None}

    # Coordinates are taken only when the copy knows the address more precisely
    if dup["lat"] is not None and CONF_RANK.get(dup["street_conf"], 0) > CONF_RANK.get(can["street_conf"], 0):
        updates.update({"lat": dup["lat"], "lon": dup["lon"],
                        "street_conf": dup["street_conf"],
                        "dist_km": None, "walk_min": None, "walk_km": None})
        if dup["street"]:
            updates["street"] = dup["street"]

    if not updates:
        return 0
    sets = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(f"UPDATE ads SET {sets} WHERE id = ?", [*updates.values(), canonical_id])
    return 1


def sweep_by_url(conn):
    """Merge what arrived two ways: directly from OLX and via LUN.

    An address fingerprint does not work here: for LUN cards that originate
    from OLX, the header field is the listing title, not the street, so there
    is no address at all. The link, however, is the same.
    """
    groups = {}
    for r in conn.execute("SELECT id, url, source, first_seen FROM ads WHERE url IS NOT NULL"):
        key = _norm_url(r["url"])
        if key:
            groups.setdefault(key, []).append(r)

    marked = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        # Primary source first: the OLX collector has more fields
        members.sort(key=lambda r: (r["source"] not in ("olx", "dimria"), r["first_seen"] or ""))
        canonical = members[0]
        conn.execute("UPDATE ads SET dup_of = NULL WHERE id = ?", (canonical["id"],))
        sources = ",".join(sorted({m["source"] for m in members}))
        for other in members[1:]:
            conn.execute("UPDATE ads SET dup_of = ?, source_group = ? WHERE id = ?",
                         (canonical["id"], sources, other["id"]))
            merge_from_duplicate(conn, canonical["id"], other["id"])
            marked += 1
        conn.execute("UPDATE ads SET source_group = ? WHERE id = ?", (sources, canonical["id"]))
    return marked


def sweep_duplicates(conn):
    """Mark repeats across the whole database, including across sources.

    The owner's listing stays canonical, since it is the one without a fee.
    If there is no owner among the clones, the oldest one is taken.
    """
    rows = conn.execute(
        """SELECT id, price, area, floor, street, first_seen, is_business, source FROM ads
           WHERE street IS NOT NULL AND area IS NOT NULL"""
    ).fetchall()

    groups = {}
    for r in rows:
        key = _fingerprint(r)
        if key[3]:
            groups.setdefault(key, []).append(r)

    marked = 0
    for members in groups.values():
        # Owner first, then by first appearance
        members.sort(key=lambda r: (r["is_business"] or 0, r["first_seen"] or ""))
        canonical = members[0]
        conn.execute("UPDATE ads SET dup_of = NULL WHERE id = ?", (canonical["id"],))
        sources = ",".join(sorted({m["source"] for m in members}))
        for other in members[1:]:
            conn.execute(
                "UPDATE ads SET dup_of = ?, source_group = ? WHERE id = ?",
                (canonical["id"], sources, other["id"]),
            )
            merge_from_duplicate(conn, canonical["id"], other["id"])
            marked += 1
        if len(members) > 1:
            conn.execute("UPDATE ads SET source_group = ? WHERE id = ?", (sources, canonical["id"]))
    return marked


def geocache_get(conn, q):
    row = conn.execute("SELECT lat, lon, display FROM geocache WHERE q = ?", (q,)).fetchone()
    if row is None:
        return None
    return (row["lat"], row["lon"], row["display"])


def geocache_put(conn, q, lat, lon, display):
    conn.execute(
        "INSERT OR REPLACE INTO geocache (q, lat, lon, display, ts) VALUES (?, ?, ?, ?, ?)",
        (q, lat, lon, display, now()),
    )


def pending_for(conn, recipient, default_min_score):
    """What has not yet gone to this particular recipient, respecting their filters."""
    keys = recipient.get("searches") or []
    min_score = recipient.get("min_score", default_min_score)
    params = [recipient["chat_id"], min_score]

    # High risk is never delivered. It used to only lower the score, and a
    # high-risk listing could still clear the threshold: that is how two flats
    # from a group of four by an account created the same day reached the
    # chat. The threshold means "worth your time", and such a listing by
    # definition is not. They stay visible in report.
    sql = f"""SELECT a.* FROM ads a
             WHERE a.rejected IS NULL AND a.dup_of IS NULL
               AND {gone_clause('a')}
               AND ifnull(a.risk_level, '') != 'high'
               AND NOT EXISTS (SELECT 1 FROM notifications n
                               WHERE n.ad_id = a.id AND n.chat_id = ?)
               AND a.score >= ?"""
    if keys:
        key_marks = ",".join("?" for _ in keys)
        sql += f" AND a.search_key IN ({key_marks})"
        params += list(keys)

    walk_cap = recipient.get("max_walk_min")
    if walk_cap:
        # Unknown walking time is not filtered out: an extra card is better than a missed flat
        # An approximate district point counts as "unknown"
        sql += " AND (a.walk_min IS NULL OR ifnull(a.street_conf,'') = 'район' OR a.walk_min <= ?)"
        params.append(walk_cap)

    sql += " ORDER BY a.score DESC"
    return conn.execute(sql, params).fetchall()


def mark_sent(conn, ad_id, chat_id):
    conn.execute(
        "INSERT OR IGNORE INTO notifications (ad_id, chat_id, ts) VALUES (?, ?, ?)",
        (ad_id, chat_id, now()),
    )


def seed_notifications(conn, chat_ids):
    """Mark the whole existing backlog as sent to all recipients."""
    ids = [r["id"] for r in conn.execute("SELECT id FROM ads")]
    for ad_id in ids:
        for chat_id in chat_ids:
            mark_sent(conn, ad_id, chat_id)
    return len(ids) * max(1, len(chat_ids))


def record_price(conn, ad_id, price):
    """Price snapshot. Returns the previous price if it changed."""
    if price is None:
        return None
    prev = conn.execute(
        "SELECT price FROM price_history WHERE ad_id = ? ORDER BY ts DESC LIMIT 1", (ad_id,)
    ).fetchone()
    if prev is None:
        conn.execute("INSERT OR IGNORE INTO price_history (ad_id, price, ts) VALUES (?, ?, ?)",
                     (ad_id, price, now()))
        return None
    if prev["price"] != price:
        conn.execute("INSERT OR IGNORE INTO price_history (ad_id, price, ts) VALUES (?, ?, ?)",
                     (ad_id, price, now()))
        return prev["price"]
    return None


def refresh_market_signals(conn):
    """Set price drops and days listed across the whole database.

    Listed for long = either overpriced or has a flaw the photos do not show.
    A price drop is the opposite: the owner is flexible, there is room to bargain.
    """
    updated = 0
    for row in conn.execute("SELECT id, first_seen, created_time FROM ads").fetchall():
        drop, days = market_signals(conn, row["id"], row["created_time"] or row["first_seen"])
        conn.execute(
            "UPDATE ads SET price_drop = coalesce(?, price_drop), days_listed = ? WHERE id = ?",
            (drop, days, row["id"]),
        )
        updated += 1
    conn.commit()
    return updated


def market_signals(conn, ad_id, first_seen):
    """Signals from history: price drop and how long it has been listed."""
    rows = conn.execute(
        "SELECT price, ts FROM price_history WHERE ad_id = ? ORDER BY ts", (ad_id,)
    ).fetchall()
    drop = None
    if len(rows) > 1 and rows[0]["price"] and rows[-1]["price"]:
        diff = rows[0]["price"] - rows[-1]["price"]
        if diff > 0:
            drop = diff
    days = None
    if first_seen:
        try:
            seen = datetime.fromisoformat(first_seen)
            if seen.tzinfo is None:
                seen = seen.replace(tzinfo=UTC)
            days = (datetime.now(UTC) - seen).days
        except ValueError:
            pass
    return drop, days


def log_run(conn, source, fetched, new_ads, notified, note=""):
    conn.execute(
        "INSERT INTO runs (ts, source, fetched, new_ads, notified, note) VALUES (?, ?, ?, ?, ?, ?)",
        (now(), source, fetched, new_ads, notified, note),
    )
