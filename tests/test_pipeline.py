"""One pass from the outside: what people see while it runs and after it."""
import pytest

from flathunt import pipeline, risk, store
from flathunt.found import Found

from .conftest import base_ad, put


@pytest.fixture()
def during(monkeypatch):
    """Do something from the bot's connection in the middle of judging."""
    def run(action):
        step = risk.corpus_flags

        def spy(conn):
            bot = store.connect()
            action(bot)
            bot.close()
            return step(conn)

        monkeypatch.setattr(risk, "corpus_flags", spy)
    return run


def test_a_hidden_listing_does_not_show_up_while_the_market_is_judged(conn, cfg, during):
    """Every pass first cleared the verdicts and then took seconds to restore them."""
    put(conn, id="olx:1", photos=5, misses=0)
    for person in (1, 2):
        store.react(conn, person, "olx:1", "scam")
    pipeline.judge(conn, cfg)
    assert not store.live_ads(conn)

    seen = []
    during(lambda bot: seen.append([r["id"] for r in store.live_ads(bot)]))
    pipeline.judge(conn, cfg)
    assert seen == [[]]


def test_what_people_do_while_the_market_is_judged_is_kept(conn, cfg, during):
    put(conn, id="olx:1", url="https://x/1", photos=5, misses=0)
    put(conn, id="lun:1", url="https://x/1", source="olx.ua", photos=5, misses=0)
    put(conn, id="olx:2", photos=5, misses=0)

    def act(bot):
        store.react(bot, 1, "lun:1", "like")
        store.mark_gone(bot, "olx:2")
        bot.commit()

    during(act)
    pipeline.judge(conn, cfg)
    assert store.get_ad(conn, "lun:1")["dup_of"] == "olx:1"
    assert store.reactions(conn, 1) == {"olx:1": "like"}, "a saved copy follows the flat"
    assert store.get_ad(conn, "olx:2")["misses"] == store.DEAD


def site(*ads, complete=False):
    """A source that returns these listings on the list of one-room flats."""
    class Site:
        @staticmethod
        def collect(rooms, cfg, conn, deep):
            return Found([dict(ad) for ad in ads] if rooms == 1 else [], complete)
    return Site


def test_a_listing_that_came_back_is_shown_again(conn, cfg, monkeypatch):
    """relviv is never read to the end, and only a complete list used to bring
    anything back: a flat bumped to the first page after ten days stayed hidden."""
    cfg["sources"] = {"x": {"deep": False, "keep_days": 10}}
    monkeypatch.setattr(pipeline, "SOURCES", {"x": site(base_ad(id="x:1", photos=5))})
    put(conn, id="x:1", photos=5, misses=0)
    store.react(conn, 1, "x:1", "gone")
    conn.execute("UPDATE ads SET last_seen = '2020-01-01T00:00:00+00:00'")
    store.forget_unseen(conn, "x", 10)
    assert not store.live_ads(conn)

    pipeline.crawl(conn, cfg)
    pipeline.judge(conn, cfg)
    assert [r["id"] for r in store.live_ads(conn)] == ["x:1"]
    assert store.reactions(conn, 1) == {"x:1": "like"}


COPY = {"id": "lun:1", "source": "olx.ua", "url": "https://www.olx.ua/d/uk/obyavlenie/x-ID1.html", "photos": 5,
        "is_business": 1}


def original_and_copy(conn, **original):
    put(conn, **{"id": "olx:1", "source": "olx", "url": COPY["url"] + "?reason=x", "photos": 5,
                 "misses": 0, "is_business": 1, "user_id": "7", "user_created": "2015-01-01T00:00:00+02:00"} | original)
    put(conn, **COPY, misses=0, created_time=store.now())


def test_a_copy_does_not_make_an_old_bait_new(conn, cfg):
    """LUN dates a listing by the day it met it: thirty agency listings bumped for
    years were hidden on OLX and shown from LUN."""
    original_and_copy(conn, created_time="2024-01-01T00:00:00+02:00")
    pipeline.judge(conn, cfg)
    assert not store.live_ads(conn)


def test_a_copy_goes_together_with_its_original(conn, cfg, monkeypatch):
    original_and_copy(conn, created_time=store.now(), misses=store.MISS_LIMIT)
    pipeline.judge(conn, cfg)
    assert not store.live_ads(conn)

    cfg["sources"] = {"lun": {}}
    monkeypatch.setattr(pipeline, "SOURCES", {"lun": site(base_ad(**COPY), complete=True)})
    pipeline.crawl(conn, cfg)
    pipeline.judge(conn, cfg)
    assert not store.live_ads(conn), "LUN goes on showing it, OLX does not"
