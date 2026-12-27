"""Nothing due is lost and nothing comes twice, whatever breaks on the way."""
# ruff: noqa: F811
import asyncio
import itertools
import socket
import threading
from datetime import UTC, datetime

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import GetMe, SendMessage, SetMyCommands

from flathunt import geo, match, store
from flathunt.bot import app, delivery
from flathunt.prefs import DAILY, Prefs

from .conftest import put
from .test_bot import env, flats, ready  # noqa: F401

quiet_now = delivery.quiet_now          # the fixture `env` turns the night off
send_card = delivery.send_card


@pytest.fixture()
def at(monkeypatch):
    """Set the clock in Kyiv, for the rounds and for the notes they leave."""
    def set_clock(*moment):
        now = datetime(*moment, tzinfo=delivery.KYIV)
        clock = type("Clock", (datetime,), {"now": classmethod(lambda cls, tz=None: now.astimezone(tz))})
        monkeypatch.setattr(delivery, "datetime", clock)
        monkeypatch.setattr(store, "now", lambda: now.astimezone(UTC).isoformat(timespec="seconds"))
    return set_clock


def told(env):
    """The cards that reached people, in order."""
    return [m.text.split("\n")[0] for m in env.chat(1001).messages if m.text and m.text.startswith("🏠")]


def rounds(env, conn, cfg, n):
    async def go():
        return [await delivery.deliver(env.bot, conn, cfg) for _ in range(n)]
    return asyncio.run(go())


def breaks_once(env, error, on=3):
    """The `on`-th message fails, the ones after it go through."""
    seen = []
    env.on(SendMessage).where(lambda m: seen.append(m) or len(seen) == on).raises(error)


@pytest.mark.parametrize("error,cards", [
    (TelegramRetryAfter(method=SendMessage(chat_id=1001, text="-"), message="Too Many Requests", retry_after=0), [5, 0]),
    (TelegramNetworkError(method=SendMessage(chat_id=1001, text="-"), message="timeout"), [0, 3]),
], ids=["asked to wait", "connection lost"])
def test_a_digest_that_broke_off_is_continued(env, conn, cfg, at, error, cards):
    """The day used to be ticked off first, and the rest of the digest was gone till tomorrow."""
    at(2026, 12, 28, 19, 5)
    ready(conn, schedule=DAILY)
    flats(conn, 5)
    breaks_once(env, error)
    assert rounds(env, conn, cfg, 2) == cards
    assert len(told(env)) == len(set(told(env))) == 5
    flats(conn, 6)
    assert rounds(env, conn, cfg, 1) == [0], "one digest a day"


def test_the_rest_is_offered_again_when_the_offer_did_not_get_through(env, conn, cfg):
    """Left out of the cards and never mentioned, such flats were lost without a trace."""
    ready(conn)
    flats(conn, 9)
    breaks_once(env, TelegramNetworkError(method=SendMessage(chat_id=1001, text="-"), message="timeout"),
                on=delivery.PER_PASS + 1)
    rounds(env, conn, cfg, 2)
    assert "І ще 1 квартира" in env.chat(1001).messages[-1].text


def test_a_late_digest_waits_for_the_next_evening_and_not_for_the_night(env, conn, cfg, at, monkeypatch):
    """The bot was down from seven to eleven, and the digest came in the middle of the quiet hours."""
    monkeypatch.setattr(delivery, "quiet_now", quiet_now)
    ready(conn, schedule=DAILY)
    flats(conn, 2)
    came = []
    for moment in ((2026, 12, 28, 23, 10), (2026, 12, 29, 9, 0), (2026, 12, 29, 19, 0), (2026, 12, 29, 19, 10)):
        at(*moment)
        came += rounds(env, conn, cfg, 1)
    assert came == [0, 0, 2, 0]


@pytest.mark.parametrize("day,after", [((2027, 3, 27), (2027, 3, 28)), ((2027, 10, 30), (2027, 10, 31))])
def test_the_digest_keeps_its_hour_when_the_clocks_change(env, conn, cfg, at, day, after):
    ready(conn, schedule=DAILY)
    came = []
    for n, moment in enumerate(((*day, 18, 59), (*day, 19, 0), (*after, 18, 59), (*after, 19, 0))):
        at(*moment)
        flats(conn, n + 1)
        came += rounds(env, conn, cfg, 1)
    assert came == [0, 2, 0, 2]


@pytest.mark.parametrize("routed,sent", [(None, 1), (39, 1), (41, 0)])
def test_a_silent_router_does_not_hold_back_what_the_list_shows(env, conn, cfg, routed, sent):
    """An estimate a little over the limit is forgiven in the list, and was never pushed:
    at a limit of 40 minutes that was 44 flats out of 494, checked anew in every round."""
    place = (49.8355, 24.0149)
    ready(conn, place_name="Львівська політехніка", place_lat=place[0], place_lon=place[1], max_walk=40)
    flats(conn, 1, lat=49.8355, lon=24.0500)
    if routed:
        store.geocache_put(conn, geo._route_key(49.8355, 24.0500, *place), routed, 3, "osrm")
    else:
        assert geo.estimate_walk(49.8355, 24.0500, *place) > 40
    assert rounds(env, conn, cfg, 1) == [sent]


def test_a_card_telegram_refuses_does_not_stop_the_rest(env, conn, cfg):
    ready(conn)
    flats(conn, 3)
    env.on(SendMessage).where(lambda m: "Зелена, 1," in m.text).raises(
        TelegramBadRequest, "Bad Request: BUTTON_URL_INVALID")
    assert rounds(env, conn, cfg, 2) == [2, 0]
    assert env.calls.count(SendMessage) == 3, "the refused one is not tried in every round"
    assert "olx:0" not in store.viewed_ids(conn, 1001)


def test_a_chat_that_refuses_everything_is_not_tried_with_every_flat(env, conn, cfg):
    ready(conn)
    flats(conn, 30)
    env.on(SendMessage).raises(TelegramBadRequest, "Bad Request: chat not found")
    assert rounds(env, conn, cfg, 1) == [0]
    assert env.calls.count(SendMessage) == delivery.PER_PASS


def while_on_its_way(monkeypatch, happens):
    """Something happens after Telegram has taken a card and before its answer is back."""
    real = delivery.send_card

    async def slow(*args, **kwargs):
        message = await real(*args, **kwargs)
        happens()
        await asyncio.sleep(0.01)
        return message

    monkeypatch.setattr(delivery, "send_card", slow)


def test_a_card_sent_while_the_bot_was_being_stopped_does_not_come_again(env, conn, cfg, monkeypatch):
    ready(conn)
    flats(conn, 2)

    async def stopped():
        round_ = asyncio.ensure_future(delivery.deliver(env.bot, conn, cfg))
        while_on_its_way(monkeypatch, round_.cancel)
        with pytest.raises(asyncio.CancelledError):
            await round_

    asyncio.run(stopped())
    monkeypatch.setattr(delivery, "send_card", send_card)
    assert rounds(env, conn, cfg, 1) == [1]
    assert len(told(env)) == len(set(told(env))) == 2


def test_nothing_is_noted_about_somebody_who_has_just_deleted_everything(env, conn, cfg, monkeypatch):
    ready(conn)
    flats(conn, 9)
    while_on_its_way(monkeypatch, lambda: store.forget_user(conn, 1001))
    rounds(env, conn, cfg, 1)
    for table in ("users", "deliveries", "events", "reactions"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, table
    assert len(told(env)) == 1


def test_a_saved_flat_is_reported_at_every_turn_and_only_once(env, conn, cfg):
    """Cheaper twice, dearer and back, taken down, back again and cheaper."""
    ready(conn)
    flats(conn, 1)
    store.mark_sent(conn, 1001, ["olx:0"])
    store.react(conn, 1001, "olx:0", "like")

    def price(value):
        conn.execute("UPDATE ads SET price = ?", (value,))

    def misses(value):
        conn.execute("UPDATE ads SET misses = ?", (value,))
        store.follow_copies(conn)

    for change, value in ((price, 9000), (price, 8000), (price, 9500), (price, 8000), (misses, 2), (misses, 0),
                          (price, 7000)):
        change(value)
        conn.commit()
        rounds(env, conn, cfg, 2)
    assert [m.text[0] for m in env.calls.all(SendMessage)] == ["📉", "📉", "😔", "📉"]


def test_what_a_seller_typed_never_breaks_the_markup(env, conn, cfg):
    nasty = "<b>Зелена & Ко"
    ready(conn)
    flats(conn, 1, street=nasty, title=nasty, district=None, renovation=nasty, restrictions=nasty,
          url="https://x/?a=1&lt=<b>")
    rounds(env, conn, cfg, 1)
    store.react(conn, 1001, "olx:0", "like")
    put(conn, id="olx:0", price=8000)
    rounds(env, conn, cfg, 1)
    card, news = (m.text for m in env.chat(1001).messages)
    assert nasty in card
    assert nasty in news and news.endswith("https://x/?a=1&lt=<b>")


# --------------------------------------------------------------------------
# Starting and stopping
# --------------------------------------------------------------------------

@pytest.fixture()
def service(env, cfg, monkeypatch):
    """The whole process around the fake Telegram. `polling` stands for the time it runs."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        cfg["bot"] |= {"host": "127.0.0.1", "port": probe.getsockname()[1]}
    monkeypatch.setattr(app, "make_bot", lambda token: env.bot)
    monkeypatch.setattr(app, "make_dispatcher", lambda conn, cfg: env.dispatcher)
    monkeypatch.setattr(app, "RECONNECT", 0)

    def run(polling):
        async def start_polling(*args, **kwargs):
            await polling()

        monkeypatch.setattr(env.dispatcher, "start_polling", start_polling)
        asyncio.run(asyncio.wait_for(app.serve(cfg), 5))
    return run


def test_a_stop_does_not_wait_for_the_end_of_a_pass(service, monkeypatch):
    """A pass takes minutes, and Docker kills the process after ten seconds."""
    began, may_end = threading.Event(), threading.Event()

    def long_pass(conn, cfg):
        began.set()
        may_end.wait(5)

    monkeypatch.setattr(app.pipeline, "run", long_pass)

    async def until_it_has_begun():
        while not began.is_set():
            await asyncio.sleep(0.01)

    service(until_it_has_begun)
    assert not may_end.is_set() and any(t.name == "_collect" for t in threading.enumerate())
    may_end.set()


def test_a_start_without_a_connection_waits_for_it(service, env, monkeypatch):
    """The network may come up after the container, and the whole process used to die."""
    monkeypatch.setattr(app.pipeline, "run", lambda conn, cfg: None)
    lost = TelegramNetworkError(method=GetMe(), message="Cannot connect to host api.telegram.org")
    env.bot._me = None
    env.on(GetMe).raises(lost, times=2)
    env.on(SetMyCommands).raises(lost, times=1)
    polled = []

    async def polling():
        polled.append(1)

    service(polling)
    assert polled and env.calls.count(SetMyCommands) == 2


def test_a_failed_pass_is_not_the_last_one(env, conn, cfg, monkeypatch):
    passes, pause = [], asyncio.sleep

    def broken(conn, cfg):
        passes.append(1)
        raise RuntimeError("a site has changed")

    async def soon(seconds):
        if len(passes) == 3:
            raise asyncio.CancelledError
        await pause(0)

    monkeypatch.setattr(app.pipeline, "run", broken)
    monkeypatch.setattr(app.asyncio, "sleep", soon)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(app.collector(env.bot, conn, cfg))
    assert len(passes) == 3


@pytest.mark.parametrize("over", [
    {}, {"rooms": []}, {"rooms": [0]}, {"rooms": [4]}, {"price_min": 10000}, {"price_max": None},
    {"price_min": 10000, "price_max": 10000}, {"max_walk": 15}], ids=str)
def test_the_quick_look_at_the_market_loses_nothing(conn, cfg, over):
    """Prices and rooms are looked at before the ranking, and must not decide otherwise than it does."""
    for i, (price, rooms) in enumerate(itertools.product((None, 0, 9999, 10000, 10001, 15000, 15001),
                                                         (None, 0, 1, 2, 4, 6))):
        put(conn, id=f"olx:{i}", price=price, rooms=rooms, street=f"Зелена, {i}", url=f"https://x/{i}",
            misses=0, is_business=0, lat=49.83, lon=24.02 + i / 1000, street_conf="вулиця")
    conn.commit()
    prefs = Prefs(**{"rooms": [1, 2], "price_max": 15000, "place_name": "-", "place_lat": 49.83, "place_lon": 24.02,
                     **over})
    assert delivery.matches(conn, cfg, prefs) == match.rank(store.live_ads(conn), prefs, cfg)
    assert delivery.matches(conn, cfg, prefs), "there is something to compare"
