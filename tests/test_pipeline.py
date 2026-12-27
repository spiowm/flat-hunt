"""One pass from the outside: what people see while it runs and after it."""
import pytest

from flathunt import pipeline, risk, store

from .conftest import put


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
