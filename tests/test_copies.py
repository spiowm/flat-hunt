"""One flat in several listings: which one is shown, and what follows it."""
import sqlite3

import pytest

from flathunt import dedup, store
from flathunt.bot import cards
from flathunt.prefs import Prefs

from .conftest import put

ME = 1001


def twins(conn, **second):
    """Two agencies with the same flat on the same street."""
    put(conn, id="olx:1", url="https://x/1", is_business=1, price=31478, area=43, floor=7, photo_hash="c0f0ff69253ffec3")
    put(conn, id="olx:2", url="https://x/2", area=43, floor=7, photo_hash="c0f0ff69253ffec3",
        **{"is_business": 1, "price": 26981} | second)
    dedup.sweep(conn)
    return [r["id"] for r in store.live_ads(conn)]


def test_the_cheapest_listing_stands_for_the_flat(conn):
    assert twins(conn) == ["olx:2"]
    ad = dict(store.get_ad(conn, "olx:2"))
    assert ad["price_other"] == 31478
    assert "31 478 ₴" in cards.card(ad, Prefs())
    assert [r["id"] for r in store.copies(conn, "olx:2")] == ["olx:1"]


@pytest.mark.parametrize("second,shown", [
    ({"price": 31200}, "olx:1"),                          # another dollar rate, not another price
    ({"price": 32000, "is_business": 0}, "olx:2"),        # dearer by a little, but without a fee
    ({"price": 36000, "is_business": 0}, "olx:1"),
    ({"risk_level": "medium"}, "olx:1"),                  # a bargain with signs of fraud
    ({"risk_level": "high"}, "olx:1"),
])
def test_what_wins_besides_the_price(conn, second, shown):
    assert twins(conn, **second) == [shown]


def test_an_agency_silent_about_its_fee_is_not_cheaper(conn):
    """Of the agencies that name the fee 582 take a month's rent and 11 a half."""
    twins(conn, price=31478)
    conn.execute("UPDATE ads SET commission = 'повна', user_created = '2015-01-01T00:00:00+00:00' WHERE id = 'olx:2'")
    dedup.sweep(conn)
    assert [r["id"] for r in store.live_ads(conn)] == ["olx:2"], "the listing with a known account is preferred"


def test_a_suspicious_first_listing_does_not_hide_an_honest_one(conn):
    put(conn, id="olx:1", street="Зелена", floor=2, is_business=0, risk_level="high")
    put(conn, id="olx:2", street="Зелена", floor=2, is_business=1)
    dedup.sweep(conn)
    assert [r["id"] for r in store.live_ads(conn)] == ["olx:2"]
    assert store.copies(conn, "olx:2") == []


def test_what_one_agency_says_is_not_put_in_the_mouth_of_another(conn):
    """181 phones and 163 commissions of a full crawl belonged to somebody else."""
    twins(conn, user_id="7")
    conn.execute("UPDATE ads SET phone = '380670000000', commission = 'немає', heating = 'централізоване' WHERE id = 'olx:1'")
    dedup.sweep(conn)
    ad = store.get_ad(conn, "olx:2")
    assert (ad["phone"], ad["commission"], ad["heating"]) == (None, None, "централізоване")
    conn.execute("UPDATE ads SET user_id = '7' WHERE id = 'olx:1'")
    dedup.sweep(conn)
    assert store.get_ad(conn, "olx:2")["phone"] == "380670000000"


def test_reactions_and_views_follow_the_flat(conn):
    twins(conn, price=40000)
    store.mark_sent(conn, ME, ["olx:1"])
    store.react(conn, ME, "olx:1", "hide")
    conn.execute("UPDATE ads SET price = 26981 WHERE id = 'olx:2'")
    dedup.sweep(conn)
    assert store.reactions(conn, ME) == {"olx:2": "hide"}
    assert "olx:2" in store.seen_ids(conn, ME) and "olx:2" in store.viewed_ids(conn, ME)
    assert store.current(conn, "olx:1")["id"] == "olx:2"


def test_a_repost_of_a_seen_flat_is_not_news(conn):
    twins(conn, price=40000)
    store.mark_sent(conn, ME, ["olx:1"])
    store.react(conn, ME, "olx:1", "gone")
    store.mark_gone(conn, "olx:1")
    dedup.sweep(conn)
    assert [r["id"] for r in store.live_ads(conn)] == ["olx:2"]
    assert "olx:2" in store.seen_ids(conn, ME)
    assert store.reactions(conn, ME) == {"olx:2": "like"}, "a saved flat is on the market again"


def test_a_removed_listing_stays_removed_while_lun_keeps_it(conn):
    put(conn, id="lun:1", source="olx.ua")
    put(conn, id="olx:1")
    for collector in ("lun", "olx"):
        store.mark_gone(conn, f"{collector}:1")
        store.mark_missing(conn, collector, 1, [f"{collector}:1"])
    assert [r["id"] for r in store.live_ads(conn)] == ["olx:1"], "OLX itself can open a listing again"


@pytest.mark.parametrize("before,after,drop", [
    (26981, 26892, None), (26981, 28000, None), (26981, 24733, 2248), (None, 100, None), (100, None, None)])
def test_the_dollar_rate_is_not_a_discount(before, after, drop):
    assert store.drop_between(before, after) == drop


def test_a_database_of_an_older_version_gets_new_columns(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE ads (id TEXT PRIMARY KEY, misses INTEGER, unfit TEXT, dup_of TEXT)")
    old.execute("INSERT INTO ads (id) VALUES ('olx:1')")
    old.commit()
    conn = store.connect(path)
    assert "price_other" in store.columns(conn) and store.get_ad(conn, "olx:1")["price"] is None
