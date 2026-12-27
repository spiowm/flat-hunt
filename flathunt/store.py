"""SQLite storage.

Facts about listings and everything about users live in separate tables: a
listing row never says how good it is, because that depends on who asks.
"""
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import budget
from .prefs import Prefs

# In the container FLAT_HUNT_DB=/data/flathunt.db is set, so the database lives in the volume
DB_PATH = Path(os.environ.get("FLAT_HUNT_DB")
                or Path(__file__).resolve().parent.parent / "flathunt.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS ads (
    id             TEXT PRIMARY KEY,      -- "<collector>:<id on the site>"
    source         TEXT NOT NULL,         -- the site the listing was posted on
    ext_id         TEXT NOT NULL,
    url            TEXT,
    title          TEXT,
    description    TEXT,
    price          INTEGER,
    rooms          INTEGER,
    area           REAL,
    floor          INTEGER,
    total_floors   INTEGER,
    layout         TEXT,
    layout_status  TEXT,
    separate_rooms TEXT,
    renovation     TEXT,
    furniture      TEXT,
    house_type     TEXT,
    heating        TEXT,
    city           TEXT,
    district       TEXT,
    street         TEXT,
    street_conf    TEXT,
    street_kind    TEXT,                  -- вулиця, проспект, площа
    lat            REAL,
    lon            REAL,
    is_business    INTEGER,
    seller         TEXT,
    phone          TEXT,
    user_id        TEXT,
    user_created   TEXT,
    commission     TEXT,
    utilities      TEXT,
    deposit        TEXT,
    min_term       TEXT,
    pets           TEXT,
    kids           TEXT,
    backup_power   TEXT,
    blackout       TEXT,                  -- what works without mains power
    restrictions   TEXT,
    risk_flags     TEXT,
    risk_level     TEXT,
    unfit          TEXT,                  -- why nobody should see it
    created_time   TEXT,
    photos         INTEGER,
    photo_url      TEXT,
    photo_urls     TEXT,                  -- JSON list
    photo_rooms    TEXT,
    photo_hash     TEXT,
    price_drop     INTEGER,
    days_listed    INTEGER,
    llm_done       INTEGER DEFAULT 0,
    llm_tries      INTEGER DEFAULT 0,
    dup_of         TEXT,
    source_group   TEXT,
    price_other    INTEGER,               -- the most another listing asks for the same flat
    misses         INTEGER DEFAULT 0,
    first_seen     TEXT,
    last_seen      TEXT
);
CREATE INDEX IF NOT EXISTS idx_ads_live ON ads(misses, unfit, dup_of);

CREATE TABLE IF NOT EXISTS users (
    chat_id     INTEGER PRIMARY KEY,
    name        TEXT,
    username    TEXT,
    prefs       TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'new',   -- new, active, paused, blocked, banned
    awaiting    TEXT,                          -- which typed answer is expected
    created     TEXT,
    seen        TEXT,
    last_digest TEXT
);

CREATE TABLE IF NOT EXISTS deliveries (
    ad_id   TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    kind    TEXT NOT NULL,                     -- push, browse, backlog, price
    ts      TEXT,
    PRIMARY KEY (ad_id, chat_id)
);

CREATE TABLE IF NOT EXISTS reactions (
    ad_id   TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    kind    TEXT NOT NULL,                     -- like, hide, scam, rented
    price   INTEGER,                           -- at the moment of saving, to notice a drop
    ts      TEXT,
    PRIMARY KEY (ad_id, chat_id)
);

-- What people do, for understanding which screens work and which do not.
-- Texts typed by a person and their coordinates are never written here.
CREATE TABLE IF NOT EXISTS events (
    ts      TEXT NOT NULL,
    chat_id INTEGER,
    action  TEXT NOT NULL,
    ad_id   TEXT,
    data    TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_chat ON events(chat_id, ts);

CREATE TABLE IF NOT EXISTS geocache (
    q       TEXT PRIMARY KEY,
    lat     REAL,
    lon     REAL,
    display TEXT,
    ts      TEXT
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
    seconds   REAL,
    note      TEXT
);
"""

# Fields where None means "clear", not "unknown"
CLEARABLE = {"unfit", "risk_level", "risk_flags", "dup_of", "price_drop",
             "source_group", "layout_status"}


# What an older version stored instead of a long LUN description. The model has
# not read such a listing, although it is marked as parsed. An ordinary edit does
# not count: the model only fills the gaps, so paying again would change little
REFERENCE = re.compile(r"\$[0-9a-f]+$")


def now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect(path=None):
    """One connection per thread. WAL lets the bot read while the collector writes."""
    conn = sqlite3.connect(path or DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    # The default waits for the disk on every commit with the lock held. While a
    # list of a thousand was being saved, the bot stood still for a second and a
    # half. With WAL only a power cut can take the last commits, nothing breaks
    conn.execute("PRAGMA synchronous = NORMAL")
    _add_columns(conn)
    conn.executescript(SCHEMA)
    conn.executescript(budget.SCHEMA)
    conn.commit()
    return conn


def _add_columns(conn):
    """Bring tables made by an older version up to the schema above.

    This goes before the schema itself: an index over a column that an old table
    lacks stopped the whole database from opening. The default matters too:
    without it `llm_tries` stayed NULL, and NULL + 1 never reaches the limit.
    """
    for table, body in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.+?)\n\);", SCHEMA, re.DOTALL):
        known = columns(conn, table)
        for name, kind in re.findall(r"^    ([a-z]\w*) +([A-Z]+(?: DEFAULT \d+)?)", body, re.MULTILINE):
            if known and name not in known:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")


def columns(conn, table="ads"):
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


@contextmanager
def draft(conn):
    """A copy in memory to work on for long. What has changed in `ads` is then
    written back in one go.

    Judging takes seconds and passes through states nobody should see: scams not
    marked yet, copies not merged. In place it also rewrote every listing on every
    pass, 23 MB each time, and kept the bot waiting for its turn to write.
    """
    conn.commit()                # with a transaction open the copy would be waited for forever
    work = sqlite3.connect(":memory:")
    work.row_factory = sqlite3.Row
    try:
        conn.backup(work)
        # What has been gone for long is there to compare with, but nobody looks at its verdict
        month_ago = (datetime.now(UTC) - timedelta(days=31)).isoformat(timespec="seconds")
        before = {row["id"]: row for row in work.execute(
            """SELECT * FROM ads WHERE ifnull(misses, 0) < ? OR last_seen > ?
               OR dup_of IS NOT NULL OR source_group IS NOT NULL""", (MISS_LIMIT, month_ago))}
        yield work
        changes = {}             # gathered first: the first write locks the others out
        for ad_id, old in before.items():
            row = get_ad(work, ad_id)
            if row != old:
                changes[ad_id] = {k: v for k, v in dict(row).items() if v != old[k]}
        for ad_id, changed in changes.items():
            conn.execute(f"UPDATE ads SET {', '.join(f'{k} = ?' for k in changed)} WHERE id = ?",
                         [*changed.values(), ad_id])
        follow_copies(conn)      # here too: somebody may have saved a flat in the meantime
        conn.commit()
    finally:
        work.close()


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
    if isinstance(ad.get("photo_urls"), list):
        ad = ad | {"photo_urls": json.dumps(ad["photo_urls"])}
    present = [k for k in ad if k in known and k != "id"]
    # An empty value must not erase a non-empty one, except for fields where
    # emptiness is the decision itself: the listing is fit again,
    # the risk is gone, the duplicate came apart. There None must be written.
    present = [k for k in present if ad[k] is not None or k in CLEARABLE]

    old = conn.execute("SELECT description FROM ads WHERE id = ?", (ad["id"],)).fetchone()
    if old is None:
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
        text = ad.get("description")
        if text and REFERENCE.match(old["description"] or "") and not REFERENCE.match(text):
            conn.execute("UPDATE ads SET llm_done = 0, llm_tries = 0 WHERE id = ?", (ad["id"],))
    return old is None


MISS_LIMIT = 2
# The link itself answered "removed", which is final for an aggregator copy
DEAD = 1000


def mark_seen(conn, collector, seen_ids):
    """Bring back what a source shows again, whether or not its list was read to the end."""
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM seen")
    conn.executemany("INSERT OR IGNORE INTO seen VALUES (?)", [(i,) for i in seen_ids])
    # LUN keeps listing what the original site has removed, so a dead link stays
    # dead there. On the site itself a listing really can be opened again.
    revivable = DEAD if collector == "lun" else DEAD + 1
    conn.execute("UPDATE ads SET misses = 0 WHERE id IN (SELECT id FROM seen) AND misses > 0 AND misses < ?",
                 (revivable,))


def mark_missing(conn, collector, rooms, seen_ids):
    """Count a miss for listings that have disappeared from the results.

    The scope is "collector + room count", exactly what one crawl covers, and
    that is essential. The first version counted misses more broadly, so an
    OLX pass gave a miss to every LUN listing: of course they are not in the
    OLX results. Within two passes a whole new source died completely.

    One network error must not hide half the database either, so a listing is
    gone only after two consecutive misses, and an empty crawl counts nothing.
    """
    if not seen_ids:
        return 0
    mark_seen(conn, collector, seen_ids)
    # What is gone already is not counted further: that would rewrite everything
    # ever collected on every crawl, and in four months reach the mark of a dead link
    missed = conn.execute(
        """UPDATE ads SET misses = ifnull(misses, 0) + 1
           WHERE id LIKE ? AND rooms = ? AND ifnull(misses, 0) < ?
             AND id NOT IN (SELECT id FROM seen) RETURNING misses""",
        (f"{collector}:%", rooms, MISS_LIMIT)).fetchall()
    return sum(row["misses"] == MISS_LIMIT for row in missed)


def shrunk(conn, collector, rooms, count):
    """Whether a list read to the end is far shorter than it recently was.

    A site in trouble answers 200 with an empty page, which looks like the end
    of the list. Two such crawls in a row took down 1,200 live listings and
    told people that the flats they had saved were gone.
    """
    since = (datetime.now(UTC) - timedelta(days=3)).isoformat(timespec="seconds")
    last = conn.execute(
        "SELECT fetched FROM runs WHERE source = ? AND note = ? AND ts > ? ORDER BY ts DESC LIMIT 1",
        (collector, f"rooms={rooms} full", since)).fetchone()
    return last is not None and last["fetched"] >= 20 and count < last["fetched"] * 0.75


def forget_unseen(conn, collector, days):
    """Drop what has not been met for long in a source that is never read in full."""
    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    conn.execute("UPDATE ads SET misses = ? WHERE id LIKE ? AND last_seen < ? AND ifnull(misses, 0) < ?",
                 (MISS_LIMIT, f"{collector}:%", cutoff, MISS_LIMIT))
    conn.commit()


def forget_gone(conn, keep_days=90):
    """Delete what was taken down long ago, unless somebody has saved or hidden it.

    Two hundred listings a day are a quarter of a gigabyte a year, and every
    pass looks through all of them.
    """
    cutoff = (datetime.now(UTC) - timedelta(days=keep_days)).isoformat(timespec="seconds")
    conn.execute("""DELETE FROM ads WHERE ifnull(misses, 0) >= ? AND last_seen < ?
                    AND id NOT IN (SELECT ad_id FROM reactions)""", (MISS_LIMIT, cutoff))
    for table in ("price_history", "deliveries"):
        conn.execute(f"DELETE FROM {table} WHERE ad_id NOT IN (SELECT id FROM ads)")
    conn.commit()


def mark_gone(conn, ad_id):
    """Take a listing out of the lists at once, without waiting for two misses."""
    conn.execute("UPDATE ads SET misses = ? WHERE id = ?", (DEAD, ad_id))


def live_ads(conn):
    """Everything that can be shown to anybody right now."""
    return conn.execute(
        """SELECT * FROM ads WHERE unfit IS NULL AND dup_of IS NULL
           AND ifnull(misses, 0) < ? AND ifnull(risk_level, '') != 'high'""",
        (MISS_LIMIT,)).fetchall()


def get_ad(conn, ad_id):
    return conn.execute("SELECT * FROM ads WHERE id = ?", (ad_id,)).fetchone()


def current(conn, ad_id):
    """The listing that now stands for this flat. Buttons under old messages
    keep the id of a copy that may have given way to a cheaper one."""
    return conn.execute("SELECT * FROM ads WHERE id = (SELECT ifnull(dup_of, id) FROM ads WHERE id = ?)",
                        (ad_id,)).fetchone()


def copies(conn, ad_id):
    """Other live listings of the same flat, cheapest first, one per link."""
    rows = conn.execute(
        """SELECT * FROM ads WHERE dup_of = ? AND unfit IS NULL AND ifnull(misses, 0) < ?
           AND ifnull(risk_level, '') != 'high' AND price IS NOT NULL ORDER BY price, id LIKE 'lun:%'""",
        (ad_id, MISS_LIMIT)).fetchall()
    links = {norm_url(get_ad(conn, ad_id)["url"])}
    return [r for r in rows if (link := norm_url(r["url"])) not in links and not links.add(link)]


def split_address(street):
    """"вул. Тараса Шевченка, 152-А" -> ("шевченка", "152а").

    Only the last word of the name is kept: one site writes "Генерала
    Чупринки", another "Чупринки", a third one "вул. Ген. Чупринки".
    """
    if not street:
        return None, None
    name, _, house = street.lower().replace("’", "'").replace("ʼ", "'").replace("`", "'").partition(",")
    words = re.sub(r"[^a-zа-яіїєґ0-9' -]", " ", name).replace("'", "").split()
    house = re.sub(r"[^0-9a-zа-яіїєґ]", "", house)
    return (words[-1] if words else None), house or None


def norm_url(url):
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
INHERIT = ("photo_rooms", "photo_url", "photo_urls", "utilities", "backup_power", "pets", "kids",
           "area", "floor", "total_floors", "renovation", "heating", "blackout")
# These belong to whoever posted the listing. Between competing agencies they
# would put "no commission" and a stranger's phone on somebody else's offer.
INHERIT_FROM_SELF = ("phone", "commission", "deposit", "min_term", "user_created")


def _same_seller(a, b):
    return norm_url(a["url"]) == norm_url(b["url"]) or bool(a["user_id"] and a["user_id"] == b["user_id"])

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

    fields = INHERIT + INHERIT_FROM_SELF if _same_seller(can, dup) else INHERIT
    updates = {f: dup[f] for f in fields if dup[f] is not None and can[f] is None}

    # Coordinates are taken only when the copy knows the address more precisely
    if dup["lat"] is not None and CONF_RANK.get(dup["street_conf"], 0) > CONF_RANK.get(can["street_conf"], 0):
        updates.update({"lat": dup["lat"], "lon": dup["lon"], "street_conf": dup["street_conf"]})
        if dup["street"]:
            updates["street"] = dup["street"]

    if not updates:
        return 0
    sets = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(f"UPDATE ads SET {sets} WHERE id = ?", [*updates.values(), canonical_id])
    return 1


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


# --------------------------------------------------------------------------
# Users
# --------------------------------------------------------------------------

def get_user(conn, chat_id):
    return conn.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,)).fetchone()


def touch_user(conn, chat_id, name=None, username=None):
    """Create the user on first contact, otherwise note that they are around."""
    conn.execute(
        """INSERT INTO users (chat_id, name, username, prefs, created, seen) VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(chat_id) DO UPDATE SET name = excluded.name, username = excluded.username,
                                              seen = excluded.seen""",
        (chat_id, name, username, Prefs().dumps(), now(), now()))
    conn.commit()
    return get_user(conn, chat_id)


def save_prefs(conn, chat_id, prefs):
    conn.execute("UPDATE users SET prefs = ? WHERE chat_id = ?", (prefs.dumps(), chat_id))
    conn.commit()


def set_user(conn, chat_id, **values):
    allowed = {"state", "awaiting", "last_digest"}
    if not values or set(values) - allowed:
        raise ValueError(f"unexpected user fields: {set(values) - allowed}")
    sets = ", ".join(f"{k} = ?" for k in values)
    conn.execute(f"UPDATE users SET {sets} WHERE chat_id = ?", [*values.values(), chat_id])
    conn.commit()


def active_users(conn):
    return conn.execute("SELECT * FROM users WHERE state = 'active' ORDER BY created").fetchall()


def forget_user(conn, chat_id):
    """Erase a person completely, including their trail in the event log and the
    walks to every place they have had: whatever leads to nobody's place now."""
    for table in ("deliveries", "reactions", "events", "users"):
        conn.execute(f"DELETE FROM {table} WHERE chat_id = ?", (chat_id,))
    people = [Prefs.loads(row["prefs"]) for row in conn.execute("SELECT prefs FROM users")]
    places = {f"{p.place_lat:.4f},{p.place_lon:.4f}" for p in people if p.has_place}
    walks = conn.execute("SELECT q FROM geocache WHERE q LIKE 'foot:%'").fetchall()
    conn.executemany("DELETE FROM geocache WHERE q = ?",
                     [(w["q"],) for w in walks if w["q"].partition(">")[2] not in places])
    conn.commit()


# --------------------------------------------------------------------------
# What was shown to whom, and what they thought of it
# --------------------------------------------------------------------------

def mark_sent(conn, chat_id, ad_ids, kind="push"):
    # A flat known only from the backlog becomes a viewed one, never the reverse
    clash = ("DO NOTHING" if kind == "backlog" else
             "DO UPDATE SET kind = excluded.kind, ts = excluded.ts WHERE kind = 'backlog'")
    conn.executemany(
        f"""INSERT INTO deliveries (ad_id, chat_id, kind, ts) VALUES (?, ?, ?, ?)
            ON CONFLICT(ad_id, chat_id) {clash}""",
        [(ad_id, chat_id, kind, now()) for ad_id in ad_ids])
    conn.commit()


def viewed_ids(conn, chat_id):
    """What the person has really looked at, as opposed to the unseen backlog."""
    return _delivered(conn, chat_id, "AND d.kind != 'backlog'")


def seen_ids(conn, chat_id):
    return _delivered(conn, chat_id)


def _delivered(conn, chat_id, only=""):
    """Already shown. A duplicate of something shown counts as shown too: the
    canonical row can change when a cheaper copy of the same flat appears."""
    return {i for r in conn.execute(
        f"""SELECT d.ad_id, a.dup_of FROM deliveries d LEFT JOIN ads a ON a.id = d.ad_id
            WHERE d.chat_id = ? {only}""", (chat_id,)) for i in r if i}


def react(conn, chat_id, ad_id, kind):
    """Save a reaction, or drop it when kind is None."""
    if kind is None:
        conn.execute("DELETE FROM reactions WHERE chat_id = ? AND ad_id = ?", (chat_id, ad_id))
    else:
        conn.execute(
            """INSERT OR REPLACE INTO reactions (ad_id, chat_id, kind, price, ts)
               VALUES (?, ?, ?, (SELECT price FROM ads WHERE id = ?), ?)""",
            (ad_id, chat_id, kind, ad_id, now()))
    conn.commit()


def reactions(conn, chat_id):
    return {r["ad_id"]: r["kind"] for r in conn.execute(
        "SELECT ad_id, kind FROM reactions WHERE chat_id = ?", (chat_id,))}


def follow_copies(conn):
    """Move reactions to the listing that now stands for the flat.

    A saved flat whose listing was taken down is saved again when another
    listing of it is there.
    """
    copies = "(SELECT id FROM ads WHERE dup_of IS NOT NULL)"
    conn.execute(f"""UPDATE OR IGNORE reactions SET ad_id = (SELECT dup_of FROM ads WHERE id = ad_id)
                     WHERE ad_id IN {copies}""")
    conn.execute(f"DELETE FROM reactions WHERE ad_id IN {copies}")
    conn.execute("""UPDATE reactions SET kind = 'like' WHERE kind = 'gone' AND ad_id IN
                    (SELECT id FROM ads WHERE ifnull(misses, 0) < ? AND unfit IS NULL)""", (MISS_LIMIT,))


def favourites(conn, chat_id):
    return conn.execute(
        """SELECT a.*, r.price saved_price FROM reactions r JOIN ads a ON a.id = r.ad_id
           WHERE r.chat_id = ? AND r.kind = 'like' ORDER BY r.ts DESC""", (chat_id,)).fetchall()


def log_event(conn, chat_id, action, ad_id=None, **data):
    conn.execute(
        "INSERT INTO events (ts, chat_id, action, ad_id, data) VALUES (?, ?, ?, ?, ?)",
        (now(), chat_id, action, ad_id, json.dumps(data, ensure_ascii=False) if data else None))
    conn.commit()


def prune_events(conn, keep_days=90):
    cutoff = (datetime.now(UTC) - timedelta(days=keep_days)).isoformat(timespec="seconds")
    conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
    conn.execute("DELETE FROM runs WHERE ts < ?", (cutoff,))
    # A card that was on its way while its reader deleted everything
    for table in ("deliveries", "reactions", "events"):
        conn.execute(f"DELETE FROM {table} WHERE chat_id NOT IN (SELECT chat_id FROM users)")
    conn.commit()


# --------------------------------------------------------------------------
# Prices and market signals
# --------------------------------------------------------------------------

# Most rents are set in dollars and converted at the rate of the day, so a
# hryvnia price moves by itself. Only a larger step is somebody's decision.
RATE_NOISE = 0.02


def drop_between(before, after):
    """How much cheaper it became, or None when it did not or the rate explains it."""
    if not before or not after or before - after <= before * RATE_NOISE:
        return None
    return before - after


def record_price(conn, ad_id, price):
    """Remember the price: a new line for a decision of the seller, the same line for the rate.

    Three prices out of five are in dollars, and a line for every move of the
    rate made two thousand of them a day. The first price stays as it was, since
    discounts are counted from it.
    """
    if price is None:
        return
    lines = conn.execute(
        "SELECT rowid, price FROM price_history WHERE ad_id = ? ORDER BY ts, rowid", (ad_id,)).fetchall()
    if not lines or abs(price - lines[-1]["price"]) > lines[-1]["price"] * RATE_NOISE:
        conn.execute("INSERT OR IGNORE INTO price_history (ad_id, price, ts) VALUES (?, ?, ?)",
                     (ad_id, price, now()))
    elif len(lines) > 1 and price != lines[-1]["price"]:
        conn.execute("UPDATE OR IGNORE price_history SET price = ? WHERE rowid = ?", (price, lines[-1]["rowid"]))


def refresh_market_signals(conn):
    """Set price drops and days listed across the whole database.

    Listed for long = either overpriced or has a flaw the photos do not show.
    A price drop is the opposite: the owner is flexible, there is room to bargain.
    """
    updated = 0
    for row in conn.execute("SELECT id, first_seen, created_time FROM ads").fetchall():
        drop, days = market_signals(conn, row["id"], row["created_time"] or row["first_seen"])
        conn.execute(
            "UPDATE ads SET price_drop = ?, days_listed = ? WHERE id = ?",
            (drop, days, row["id"]),
        )
        updated += 1
    conn.commit()
    return updated


def market_signals(conn, ad_id, first_seen):
    """Signals from history: price drop and how long it has been listed."""
    rows = conn.execute(
        "SELECT price FROM price_history WHERE ad_id = ? ORDER BY ts, rowid", (ad_id,)
    ).fetchall()
    drop = drop_between(rows[0]["price"], rows[-1]["price"]) if len(rows) > 1 else None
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


def log_run(conn, source, fetched, new_ads, seconds=0.0, note=""):
    conn.execute(
        "INSERT INTO runs (ts, source, fetched, new_ads, seconds, note) VALUES (?, ?, ?, ?, ?, ?)",
        (now(), source, fetched, new_ads, round(seconds, 1), note))
    conn.commit()
