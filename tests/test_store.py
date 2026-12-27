"""What the database keeps, forgets and survives."""
import sqlite3

from flathunt import pipeline, store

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


def test_the_upgrade_adds_nothing_to_a_new_database(conn):
    assert store.columns(conn, "deliveries") == {"ad_id", "chat_id", "kind", "ts"}
