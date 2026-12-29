"""One pass from the outside: what people see while it runs and after it."""
import logging
import os
import sys

import pytest

from flathunt import cli, log, pipeline, risk, settings, store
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


def test_judging_does_not_wait_for_a_write_of_its_own(conn, cfg):
    ad_id = put(conn)
    conn.execute("UPDATE ads SET unfit = 'not checked yet' WHERE id = ?", (ad_id,))
    assert conn.in_transaction
    pipeline.judge(conn, cfg)
    assert store.get_ad(conn, ad_id)["unfit"] is None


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


# --------------------------------------------------------------------------
# The command line and the log
# --------------------------------------------------------------------------

@pytest.fixture()
def env(tmp_path, monkeypatch):
    """An environment of its own, so that nothing leaks from the machine or stays after the test."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", {})
    root = logging.getLogger()
    before = root.handlers[:], root.level
    yield os.environ
    for handler in set(root.handlers) - set(before[0]):
        handler.close()
    root.handlers[:], root.level = before


def test_the_log_is_set_up_from_the_env_file(conn, env, tmp_path, monkeypatch):
    """It used to be set up before the file was read, so LOG_DIR from there meant nothing."""
    (tmp_path / ".env").write_text(f"# comment\nLOG_DIR={tmp_path / 'logs'}\nLOG_LEVEL=\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["flat-hunt", "stats"])
    cli.main()
    logging.getLogger("flathunt").info("written")
    assert "written" in (tmp_path / "logs" / "flat-hunt.log").read_text(encoding="utf-8")


def test_a_secret_never_reaches_the_log(env, tmp_path):
    """Google names the key in the answer about a suspended one."""
    env |= {"GEMINI_API_KEY": "AIzaSecret", "TELEGRAM_TOKEN": "42:Secret"}
    log.setup(tmp_path)
    try:
        raise RuntimeError("https://api.telegram.org/bot42:Secret/getMe")
    except RuntimeError:
        logging.getLogger("x").exception("Consumer 'api_key:%s' has been suspended", "AIzaSecret")
    text = (tmp_path / "flat-hunt.log").read_text(encoding="utf-8")
    assert "has been suspended" in text and "getMe" in text and "Secret" not in text


@pytest.mark.parametrize("missing", ["TELEGRAM_TOKEN", "WEBAPP_URL"])
def test_the_bot_says_what_it_cannot_start_without(env, missing):
    env |= {"FLAT_HUNT_ENV": "missing", "TELEGRAM_TOKEN": "42:TEST", "WEBAPP_URL": "https://app.test", missing: ""}
    with pytest.raises(SystemExit, match=missing):
        cli.cmd_run(None)


@pytest.mark.parametrize("value", [None, ""])
def test_settings_without_a_file_and_with_empty_variables(env, value):
    if value is not None:
        env |= dict.fromkeys(("TELEGRAM_TOKEN", "ADMIN_CHAT_ID", "WEBAPP_URL", "GEMINI_API_KEY", "GEMINI_MODEL"), value)
    env["FLAT_HUNT_ENV"] = "missing"
    cfg = settings.load()
    assert cfg["bot"]["token"] == cfg["bot"]["admin_id"] == cfg["llm"]["gemini_key"] == ""
    assert cfg["llm"]["model"] == "gemini-3.5-flash-lite"
