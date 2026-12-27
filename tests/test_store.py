"""What the database keeps, forgets and survives."""
import sqlite3

from flathunt import geo, pipeline, stats, store
from flathunt.prefs import Prefs

from .conftest import put

# The tables of the first version, as they are in a real database of November
OLD = """
CREATE TABLE ads (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, ext_id TEXT NOT NULL, url TEXT, title TEXT, description TEXT,
    search_key TEXT, price INTEGER, rooms INTEGER, area REAL, floor INTEGER, district TEXT, street TEXT,
    street_conf TEXT, lat REAL, lon REAL, is_business INTEGER, user_id TEXT, user_created TEXT, risk_flags TEXT,
    risk_level TEXT, created_time TEXT, photos INTEGER, rejected TEXT, dup_of TEXT, first_seen TEXT, last_seen TEXT,
    notified INTEGER DEFAULT 0, llm_done INTEGER, misses INTEGER);
CREATE INDEX idx_ads_notified ON ads(notified, rejected);
CREATE TABLE runs (ts TEXT, source TEXT, fetched INTEGER, new_ads INTEGER, notified INTEGER, note TEXT);
INSERT INTO ads (id, source, ext_id, price, rooms, photos) VALUES ('olx:1', 'olx', '1', 12000, 1, 5);
"""


def test_a_database_of_the_first_version_opens_and_works(tmp_path, cfg):
    path = tmp_path / "old.db"
    raw = sqlite3.connect(path)
    raw.executescript(OLD)
    raw.close()

    conn = store.connect(path)
    pipeline.judge(conn, cfg)
    assert [r["id"] for r in store.live_ads(conn)] == ["olx:1"]
    store.log_run(conn, "olx", 1, 1, 0.5)
    # NULL + 1 is NULL: a description that fails would be paid for on every pass
    assert store.get_ad(conn, "olx:1")["llm_tries"] == 0
    conn.close()
    store.connect(path).close()


def test_a_commit_does_not_wait_for_the_disk(conn):
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1


def test_the_upgrade_adds_nothing_to_a_new_database(conn):
    assert store.columns(conn, "deliveries") == {"ad_id", "chat_id", "kind", "ts"}


def test_a_listing_gone_for_months_is_not_a_dead_link(conn):
    """Misses went on growing with every crawl, eight a day, and after four months
    reached the mark of a dead link, which LUN can never bring back."""
    put(conn, id="lun:1", source="rieltor.ua", misses=0)
    put(conn, id="lun:2", source="rieltor.ua", misses=0)
    gone = [store.mark_missing(conn, "lun", 1, ["lun:2"]) for _ in range(store.DEAD + 5)]
    assert gone[:3] == [0, 1, 0], "it goes once"
    store.mark_missing(conn, "lun", 1, ["lun:1", "lun:2"])
    assert store.get_ad(conn, "lun:1")["misses"] == 0


def test_a_crawl_does_not_rewrite_what_has_not_changed(conn):
    put(conn, id="olx:1", misses=0)
    put(conn, id="olx:2", misses=store.MISS_LIMIT)
    before = conn.total_changes
    store.mark_missing(conn, "olx", 1, ["olx:1"])
    assert conn.total_changes - before == 1, "only the temporary list of what was seen"


def history(conn, *prices):
    for price in prices:
        store.record_price(conn, "olx:1", price)
        conn.execute("UPDATE ads SET price = ? WHERE id = 'olx:1'", (price,))
    store.refresh_market_signals(conn)
    lines = [r["price"] for r in conn.execute("SELECT price FROM price_history ORDER BY ts, rowid")]
    return lines, store.get_ad(conn, "olx:1")["price_drop"]


def test_the_rate_leaves_no_trail_in_the_price_history(conn):
    """Every move of the dollar used to add a line for three listings out of five."""
    put(conn, id="olx:1")
    assert history(conn, 27000, 27050, 26900, 27100) == ([27000], None)
    assert history(conn, 25000, 24950, 24900) == ([27000, 24900], 2100), "the discount counts to today's price"
    assert history(conn, 26950) == ([27000, 24900, 26950], None)


def test_small_steps_down_add_up_to_a_discount(conn):
    put(conn, id="olx:1")
    assert history(conn, 10000, 9850, 9700) == ([10000, 9700], 300)


def test_listings_gone_for_months_are_forgotten_unless_somebody_cares(conn):
    for name, misses, seen in (("old", 2, "2020"), ("saved", 2, "2020"), ("hidden", store.DEAD, "2020"),
                               ("recent", 2, store.now()), ("live", 0, "2020")):
        put(conn, id=name, misses=misses)
        store.record_price(conn, name, 10000)
        store.mark_sent(conn, 1, [name])
        conn.execute("UPDATE ads SET last_seen = ? WHERE id = ?", (seen, name))
    store.react(conn, 1, "saved", "gone")
    store.react(conn, 1, "hidden", "hide")
    store.forget_gone(conn)
    left = {"saved", "hidden", "recent", "live"}
    for table, column in (("ads", "id"), ("price_history", "ad_id"), ("deliveries", "ad_id")):
        assert {r[0] for r in conn.execute(f"SELECT {column} FROM {table}")} == left


def test_a_text_that_replaces_a_reference_is_parsed_again(conn):
    """LUN descriptions used to be stored as "$66", and the model was paid for reading that."""
    put(conn, id="lun:1", description="$66", llm_done=1, llm_tries=1)
    put(conn, id="lun:2", description="Затишна квартира", llm_done=1)
    put(conn, id="lun:1", description="$67")
    assert store.get_ad(conn, "lun:1")["llm_done"] == 1, "still not a text"
    for i in (1, 2):
        put(conn, id=f"lun:{i}", description="Затишна квартира, є генератор")
    assert (store.get_ad(conn, "lun:1")["llm_done"], store.get_ad(conn, "lun:1")["llm_tries"]) == (0, 0)
    assert store.get_ad(conn, "lun:2")["llm_done"] == 1, "a seller who edits a word costs nothing"


def walks(conn):
    return {r["q"].split(">")[1] for r in conn.execute("SELECT q FROM geocache WHERE q LIKE 'foot:%'")}


def test_a_deleted_person_leaves_no_walk_to_any_of_their_places(conn):
    """Only the walks to the last place went, and the home typed before the
    university stayed in the database."""
    for chat_id, places in ((1, ((49.8123, 24.0567), (49.8355, 24.0149))), (2, ((49.8403, 24.0222),))):
        store.touch_user(conn, chat_id)
        for lat, lon in places:
            store.save_prefs(conn, chat_id, Prefs(place_name="x", place_lat=lat, place_lon=lon))
            store.geocache_put(conn, geo._route_key(49.84, 24.03, lat, lon), 20, 1.5, "osrm")
    store.geocache_put(conn, "вулиця Наукова, Львів, Україна", 49.80, 24.01, "x")
    store.forget_user(conn, 1)
    assert walks(conn) == {"49.8403,24.0222"}
    assert store.geocache_get(conn, "вулиця Наукова, Львів, Україна"), "addresses are nobody's secret"


def test_what_was_on_its_way_to_a_deleted_person_does_not_stay(conn):
    """A card takes a moment to send, and it is written down after that."""
    for chat_id in (1, 2):
        store.touch_user(conn, chat_id)
    store.forget_user(conn, 1)
    for chat_id in (1, 2):
        store.mark_sent(conn, chat_id, ["olx:1"])
        store.react(conn, chat_id, "olx:1", "like")
        store.log_event(conn, chat_id, "push", "olx:1")
    store.prune_events(conn)
    for table in ("deliveries", "reactions", "events"):
        assert [r["chat_id"] for r in conn.execute(f"SELECT chat_id FROM {table}")] == [2]


def test_the_report_counts_what_people_can_see(conn):
    """Sixty-six listings hidden as risky were reported as live."""
    put(conn, id="olx:1", misses=0, street_conf="вул+буд")
    put(conn, id="olx:2", misses=0, street_conf="вул")
    put(conn, id="olx:3", misses=0, street_conf="вул+буд", risk_level="high")
    assert "живих 2, з них з точною адресою 1" in stats.report(conn)
