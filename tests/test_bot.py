"""Conversations with the bot against a fake Telegram, without network."""
import asyncio
import re

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageReplyMarkup,
    EditMessageText,
    SendMessage,
    SendPhoto,
)
from aiogram.test import Blueprint, BotTestEnvironment
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatMemberBanned,
    ChatMemberMember,
    ChatMemberUpdated,
    InaccessibleMessage,
    Location,
    Update,
    User,
    Voice,
)
from aiogram.types import Message as TelegramMessage

from flathunt import geo, store
from flathunt.bot import app, delivery, handlers, screens
from flathunt.bot.screens import Act, Go
from flathunt.prefs import DAILY, Prefs

from .conftest import put


@pytest.fixture()
def env(conn, cfg, monkeypatch, caplog):
    async def alive(ad_id, cfg, prefs):
        return store.get_ad(conn, ad_id)["misses"] < store.MISS_LIMIT

    monkeypatch.setattr(delivery, "verify", alive)
    monkeypatch.setattr(delivery, "quiet_now", lambda prefs, now=None: False)
    world = Blueprint(default=app.make_bot("42:TEST").default)     # broken markup is refused here too
    for uid, name in ((1001, "Оля"), (1002, "Іван")):
        world.add_private_chat(world.add_user(id=uid, first_name=name))
    environment = BotTestEnvironment(blueprint=world, dispatcher=app.make_dispatcher(conn, cfg))
    yield environment
    environment.dispose_sync()
    # The person gets an apology instead of an exception, and a test must not take it for an answer
    broken = [r for r in caplog.get_records("call") if r.name == handlers.log.name and r.levelname == "ERROR"]
    assert not broken, broken[0].exc_text or broken[0].exc_info[1]


def person(env, uid=1001):
    return env.user(uid).in_(uid)


def last_text(env):
    sent = env.calls.all(SendMessage)
    return sent[-1].text if sent else ""


def press(env, data, message):
    """A press as the phone sends it: under the message it still shows, even when that one has changed."""
    query = CallbackQuery(id="1", from_user=User(id=1001, is_bot=False, first_name="Оля"), chat_instance="x",
                          data=data.pack(), message=message)
    return env.dispatcher.feed_update(env.bot, Update(update_id=8, callback_query=query))


def flats(conn, n, **over):
    for i in range(n):
        put(conn, **({"id": f"olx:{i}", "price": 10000 + i * 100, "street": f"Зелена, {i + 1}",
                      "street_conf": "вул+буд", "lat": 49.8355, "lon": 24.0149 + i * 0.002,
                      "district": "Галицький", "url": f"https://x/{i}", "is_business": 0, "misses": 0} | over))


def ready(conn, uid=1001, **over):
    store.touch_user(conn, uid, "Оля", None)
    store.save_prefs(conn, uid, Prefs(rooms=[1], price_max=15000, quality="all", **over))
    store.set_user(conn, uid, state="active")
    return store.get_user(conn, uid)


def saved_prefs(conn, uid=1001):
    return Prefs.loads(store.get_user(conn, uid)["prefs"])


def buttons(message):
    return [b for row in message.reply_markup.inline_keyboard for b in row]


def test_a_stranger_is_led_to_the_filters(env, conn):
    asyncio.run(person(env).send("/start"))
    assert [b.web_app.url for b in buttons(env.calls.last(SendMessage))] == ["https://app.test/#filters"]
    assert store.get_user(conn, 1001)["state"] == "new"


def test_people_get_only_what_they_asked_for(env, conn, cfg):
    ready(conn, 1001)
    ready(conn, 1002)
    store.save_prefs(conn, 1002, Prefs(rooms=[2], price_max=20000, quality="all"))
    flats(conn, 1)

    asyncio.run(delivery.deliver(env.bot, conn, cfg))
    assert [m.chat_id for m in env.calls.all(SendMessage)] == [1001]


def test_a_wall_of_messages_is_cut_and_the_rest_is_offered(env, conn, cfg):
    ready(conn)
    flats(conn, 9)
    asyncio.run(delivery.deliver(env.bot, conn, cfg))
    assert env.calls.count(SendMessage) == delivery.PER_PASS + 1
    assert "5 квартир" in last_text(env)
    asyncio.run(delivery.deliver(env.bot, conn, cfg))
    assert env.calls.count(SendMessage) == delivery.PER_PASS + 1


def test_a_pause_and_a_block_stop_the_cards(env, conn, cfg):
    ready(conn)

    async def talk():
        await person(env).send("/pause")
        flats(conn, 1)
        assert await delivery.deliver(env.bot, conn, cfg) == 0

    asyncio.run(talk())
    assert "на паузі" in last_text(env)


def test_a_pause_is_seen_and_has_a_way_out(env, conn, cfg):
    """The bot used to promise that /start brings the notifications back. It did not,
    nothing said so, and the first person of the bot waited two days in silence."""
    ready(conn)
    flats(conn, 2)
    store.set_user(conn, 1001, state="paused")
    resume = Go(to="resume").pack()

    async def talk():
        user = person(env)
        await user.send("/start")
        assert "на паузі" in last_text(env)
        assert buttons(env.calls.last(SendMessage))[0].callback_data == resume
        assert store.get_user(conn, 1001)["state"] == "paused", "it may be deliberate"

        await user.click(resume)
        assert store.get_user(conn, 1001)["state"] == "active"
        assert resume not in [b.callback_data for b in buttons(env.calls.last(EditMessageText))]
        # What was on the market already is in the list, only what comes later is news
        assert await delivery.deliver(env.bot, conn, cfg) == 0
        put(conn, id="olx:new", price=9000, street="Нова, 1", url="https://x/new", misses=0)
        assert await delivery.deliver(env.bot, conn, cfg) == 1

    asyncio.run(talk())


def test_blocked_user_does_not_break_the_round_for_others(env, conn, cfg):
    ready(conn, 1001)
    ready(conn, 1002)
    flats(conn, 1)
    with env.blocked(1001):
        assert asyncio.run(delivery.deliver(env.bot, conn, cfg)) == 1
    assert store.get_user(conn, 1001)["state"] == "blocked"


def test_a_refused_photo_turns_into_a_text_card(env, conn, cfg):
    ready(conn)
    flats(conn, 1, photo_url="https://x/broken.jpg", photos=3)
    env.on(SendPhoto).raises(message="Bad Request: wrong file identifier/HTTP URL specified")
    assert asyncio.run(delivery.deliver(env.bot, conn, cfg)) == 1
    assert "Зелена" in last_text(env)


@pytest.mark.parametrize("photo", [None, "https://x/1.jpg"])
def test_a_hidden_flat_never_returns_unless_asked_to(env, conn, cfg, photo):
    ready(conn)
    flats(conn, 1, photo_url=photo)
    shown = lambda: env.chat(1001).messages[-1]                                   # noqa: E731
    text = lambda: shown().caption if photo else shown().text                    # noqa: E731

    async def talk():
        await delivery.deliver(env.bot, conn, cfg)
        card = text()
        assert "Зелена, 1" in card
        await person(env).click(Act(do="hide", ad="olx:0").pack())
        assert text().startswith("Сховано") and not delivery.fresh_for(
            conn, cfg, store.get_user(conn, 1001), saved_prefs(conn))
        await person(env).click(Act(do="unhide", ad="olx:0").pack())
        assert text() == card, "the same card in the same place"

    asyncio.run(talk())
    assert store.reactions(conn, 1001) == {}


def test_a_hidden_flat_does_not_come_back_as_its_own_copy(env, conn, cfg):
    """A pass ended after the card had come, and a cheaper listing stands for the flat now."""
    ready(conn)
    flats(conn, 1)

    async def talk():
        await delivery.deliver(env.bot, conn, cfg)
        put(conn, id="olx:cheaper", price=9000, street="Зелена, 1", url="https://x/c", misses=0, is_business=0)
        conn.execute("UPDATE ads SET dup_of = 'olx:cheaper' WHERE id = 'olx:0'")
        conn.commit()
        await person(env).click(Act(do="hide", ad="olx:0").pack())
        assert await delivery.deliver(env.bot, conn, cfg) == 0

    asyncio.run(talk())


def test_favourite_reports_a_price_drop_once(env, conn, cfg):
    ready(conn)
    flats(conn, 1)
    store.mark_sent(conn, 1001, ["olx:0"])
    store.react(conn, 1001, "olx:0", "like")
    put(conn, id="olx:0", price=9000)

    for _ in range(2):
        asyncio.run(delivery.deliver(env.bot, conn, cfg))
    assert env.calls.count(SendMessage) == 1 and "подешевшала на 1 000 ₴" in last_text(env)


def test_the_card_and_the_rest_of_the_news_open_the_app(env, conn, cfg):
    ready(conn)
    flats(conn, delivery.PER_PASS + 1)
    asyncio.run(delivery.deliver(env.bot, conn, cfg))
    card, rest = env.calls.first(SendMessage), env.calls.last(SendMessage)
    assert re.fullmatch(r"https://app\.test/#ad=olx:\d", next(b.web_app.url for b in buttons(card) if b.web_app))
    assert "І ще 1 квартира" in rest.text and buttons(rest)[0].web_app.url == "https://app.test/"


def test_two_reports_hide_a_scam_from_everybody(env, conn, cfg):
    from flathunt import pipeline
    flats(conn, 1, photos=5)
    for n, uid in enumerate((1001, 1002), 1):
        ready(conn, uid)
        store.react(conn, uid, "olx:0", "scam")
        pipeline.judge(conn, cfg)
        assert len(store.live_ads(conn)) == 2 - n
    assert "скаржаться" in store.get_ad(conn, "olx:0")["risk_flags"]


def test_daily_digest_waits_for_the_evening(conn):
    from datetime import datetime
    user = ready(conn, schedule=DAILY)
    morning, evening = (datetime(2026, 12, 27, h, 0, tzinfo=delivery.KYIV) for h in (9, 19))
    assert not delivery.digest_due(user, morning)
    assert delivery.digest_due(user, evening)
    store.set_user(conn, 1001, last_digest=evening.isoformat())
    assert not delivery.digest_due(store.get_user(conn, 1001), evening)


def test_delete_erases_everything(env, conn):
    ready(conn)
    flats(conn, 1)
    store.react(conn, 1001, "olx:0", "like")

    async def talk():
        user = person(env)
        await user.send("/delete")
        await user.click(Go(to="erase").pack())

    asyncio.run(talk())
    for table in ("users", "reactions", "deliveries", "events"):
        assert conn.execute(f"SELECT count(*) FROM {table} WHERE chat_id = 1001").fetchone()[0] == 0, table


def test_no_room_for_strangers_when_the_limit_is_reached(env, conn, cfg):
    cfg["bot"]["max_users"] = 1
    ready(conn, 1001)

    async def talk():
        user = person(env, 1002)
        await user.send("/start")
        # A button left from before /delete
        await env.bot.send_message(1002, "-", reply_markup=screens.search_buttons(paused=True))
        await user.click(Go(to="resume").pack())

    asyncio.run(talk())
    assert "місця зайняті" in env.calls.first(SendMessage).text
    assert "місця зайняті" in env.calls.last(AnswerCallbackQuery).text
    assert store.get_user(conn, 1002) is None


def test_admin_report_is_only_for_the_admin(env, conn, cfg):
    ready(conn)
    asyncio.run(person(env).send("/admin"))
    assert env.calls.count(SendMessage) == 0
    cfg["bot"]["admin_id"] = "1001"
    asyncio.run(person(env).send("/admin"))
    assert env.calls.count(SendMessage) == 1


# --------------------------------------------------------------------------
# Nothing due is lost, and nothing old is sent as new
# --------------------------------------------------------------------------

def test_an_old_button_does_not_cancel_what_is_due(env, conn, cfg):
    """Turned on by /pause, and then once more under a message from before that."""
    ready(conn)
    env.on(AnswerCallbackQuery).returns(True)

    async def talk():
        await person(env).send("/pause")
        old = env.chat(1001).messages[-1]
        await person(env).send("/pause")
        flats(conn, 2)
        await press(env, Go(to="resume"), old)
        assert await delivery.deliver(env.bot, conn, cfg) == 2

    asyncio.run(talk())


def from_telegram(env, new, chat):
    """The bot has been thrown out of a chat, or let back in."""
    who, bot = User(id=1001, is_bot=False, first_name="Оля"), User(id=42, is_bot=True, first_name="Бот")
    states = {"kicked": ChatMemberBanned(user=bot, until_date=0), "member": ChatMemberMember(user=bot)}
    old = "member" if new == "kicked" else "kicked"
    return env.dispatcher.feed_update(env.bot, Update(update_id=7, my_chat_member=ChatMemberUpdated(
        chat=chat, from_user=who, date=0, old_chat_member=states[old], new_chat_member=states[new])))


PRIVATE, GROUP = Chat(id=1001, type="private", first_name="Оля"), Chat(id=-500, type="group", title="Друзі")


def test_coming_back_does_not_bring_a_pile_of_old_flats(env, conn, cfg):
    ready(conn)

    async def talk():
        user = person(env)
        await user.send("/pause")
        flats(conn, 9)
        await user.send("/pause")
        assert await delivery.deliver(env.bot, conn, cfg) == 0
        await from_telegram(env, "kicked", PRIVATE)
        assert store.get_user(conn, 1001)["state"] == "blocked"
        put(conn, id="olx:missed", price=9000, street="Наукова, 7", url="https://x/missed", misses=0)
        await from_telegram(env, "member", PRIVATE)
        assert store.get_user(conn, 1001)["state"] == "active"
        assert await delivery.deliver(env.bot, conn, cfg) == 0

    asyncio.run(talk())


def test_a_group_that_removes_the_bot_does_not_silence_the_private_chat(env, conn):
    ready(conn)
    asyncio.run(from_telegram(env, "kicked", GROUP))
    assert store.get_user(conn, 1001)["state"] == "active"


def test_a_ban_outlives_a_block(env, conn):
    ready(conn)
    store.set_user(conn, 1001, state="banned")

    async def talk():
        await from_telegram(env, "kicked", PRIVATE)
        await from_telegram(env, "member", PRIVATE)

    asyncio.run(talk())
    assert store.get_user(conn, 1001)["state"] == "banned"


def test_strangers_in_a_group_do_not_take_the_places(env, conn, cfg):
    cfg["bot"]["max_users"] = 1
    asyncio.run(env.dispatcher.feed_update(env.bot, Update(update_id=9, message=TelegramMessage(
        message_id=1, date=0, chat=GROUP, from_user=User(id=777, is_bot=False, first_name="Чужий"), text="/start"))))
    assert store.get_user(conn, 777) is None and len(env.calls) == 0


@pytest.mark.parametrize("way", ["pause twice", "an old button"])
def test_nobody_is_sent_flats_without_having_named_a_budget(env, conn, cfg, way):
    """An empty filter fits everything, and such a person got the whole city."""
    env.on(AnswerCallbackQuery).returns(True)

    async def talk():
        user = person(env)
        if way == "pause twice":
            await user.send("/start")
            await user.send("/pause")
            await user.send("/pause")
        else:
            ready(conn)
            await user.send("/pause")
            old = env.chat(1001).messages[-1]
            await user.send("/delete")
            await user.click(Go(to="erase").pack())
            await press(env, Go(to="resume"), old)
        assert store.get_user(conn, 1001)["state"] == "new"
        store.set_user(conn, 1001, state="active")
        flats(conn, 1, rooms=3, price=90000)
        assert await delivery.deliver(env.bot, conn, cfg) == 0

    asyncio.run(talk())


def test_a_round_notices_who_left_in_the_middle_of_it(env, conn, cfg, monkeypatch):
    ready(conn, 1001)
    ready(conn, 1002)
    flats(conn, 2)
    real = delivery.send_card

    async def leaves(bot, chat_id, *args, **kwargs):
        store.forget_user(conn, 1002)
        store.set_user(conn, 1001, state="paused")
        return await real(bot, chat_id, *args, **kwargs)

    monkeypatch.setattr(delivery, "send_card", leaves)
    assert asyncio.run(delivery.deliver(env.bot, conn, cfg)) == 1
    assert [m.chat_id for m in env.calls.all(SendMessage)] == [1001]
    assert conn.execute("SELECT count(*) FROM deliveries WHERE chat_id = 1002").fetchone()[0] == 0


def test_a_round_lets_the_bot_answer_in_between(env, conn, cfg):
    for uid in range(5):
        ready(conn, 2000 + uid)
    turns = []

    async def talk():
        async def ticking():
            while True:
                turns.append(1)
                await asyncio.sleep(0)
        clock = asyncio.create_task(ticking())
        await delivery.deliver(env.bot, conn, cfg)
        clock.cancel()

    asyncio.run(talk())
    assert len(turns) >= 5


def test_news_about_a_saved_flat_survives_a_broken_connection(env, conn, cfg, monkeypatch):
    ready(conn)
    flats(conn, 1)
    store.react(conn, 1001, "olx:0", "like")
    store.mark_gone(conn, "olx:0")
    conn.commit()
    real, broken = type(env.bot).send_message, [True]

    async def flaky(bot, *args, **kwargs):
        if broken.pop() if broken else False:
            raise TelegramNetworkError(method=SendMessage(chat_id=1001, text="-"), message="timeout")
        return await real(bot, *args, **kwargs)

    monkeypatch.setattr(type(env.bot), "send_message", flaky)

    async def talk():
        for _ in range(3):
            await delivery.deliver(env.bot, conn, cfg)

    asyncio.run(talk())
    assert [m.text[:1] for m in env.calls.all(SendMessage)] == ["😔"], "told once, after the failure"


# --------------------------------------------------------------------------
# Leaving no trace, and buttons that keep working
# --------------------------------------------------------------------------

def test_delete_takes_the_walks_to_the_place_and_a_block_brings_nothing_back(env, conn):
    ready(conn, 1001, place_name="моя точка", place_lat=49.81234, place_lon=24.05678)
    ready(conn, 1002, place_name="Політехніка", place_lat=49.8355, place_lon=24.0149)
    for place in ((49.81234, 24.05678), (49.8355, 24.0149)):
        store.geocache_put(conn, geo._route_key(49.84, 24.03, *place), 20, 1.5, "osrm")

    async def talk():
        user = person(env)
        await user.send("/delete")
        await user.click(Go(to="erase").pack())
        await from_telegram(env, "kicked", PRIVATE)

    asyncio.run(talk())
    assert store.get_user(conn, 1001) is None
    assert [r["q"] for r in conn.execute("SELECT q FROM geocache")] == ["foot:49.8400,24.0300>49.8355,24.0149"]


def test_a_like_counts_even_under_a_message_too_old_to_edit(env, conn):
    ready(conn)
    flats(conn, 1)
    env.on(AnswerCallbackQuery).returns(True)
    asyncio.run(press(env, Act(do="like", ad="olx:0"), InaccessibleMessage(chat=PRIVATE, message_id=5, date=0)))
    assert store.reactions(conn, 1001) == {"olx:0": "like"}


@pytest.mark.parametrize("data", [
    Go(to="resume"), Go(to="erase"), Go(to="keep"), Act(do="hide", ad="olx:0"), Act(do="report", ad="olx:0")],
    ids=lambda data: data.pack())
def test_every_button_answers_under_a_message_too_old_to_edit(env, conn, data):
    ready(conn)
    flats(conn, 3)
    env.on(AnswerCallbackQuery).returns(True)
    asyncio.run(press(env, data, InaccessibleMessage(chat=PRIVATE, message_id=5, date=0)))
    assert env.calls.count(SendMessage) or env.calls.last(AnswerCallbackQuery).text


@pytest.mark.parametrize("data", ["go:settings:e", "p:rooms:1:o", "n:f:1", "a|like|olx:0|f|0"])
def test_a_button_of_an_older_version_does_not_spin_forever(env, conn, data):
    """The chat used to have filters and lists of its own, and their messages are still there."""
    ready(conn)
    flats(conn, 1)
    env.on(AnswerCallbackQuery).returns(True)
    query = CallbackQuery(id="1", from_user=User(id=1001, is_bot=False, first_name="Оля"), chat_instance="x",
                          data=data, message=InaccessibleMessage(chat=PRIVATE, message_id=5, date=0))
    asyncio.run(env.dispatcher.feed_update(env.bot, Update(update_id=8, callback_query=query)))
    assert "застаріла" in env.calls.last(AnswerCallbackQuery).text


def test_a_press_made_while_the_bot_was_down_still_counts(env, conn, cfg):
    """After a restart Telegram refuses to answer old presses, and half of them did nothing."""
    ready(conn)
    flats(conn, 1)

    async def talk():
        await delivery.deliver(env.bot, conn, cfg)
        env.on(AnswerCallbackQuery).raises(TelegramBadRequest, "Bad Request: query is too old")
        await person(env).click(Act(do="hide", ad="olx:0").pack())

    asyncio.run(talk())
    assert store.reactions(conn, 1001) == {"olx:0": "hide"}
    assert "Сховано" in env.chat(1001).messages[-1].text


def test_a_write_that_failed_halfway_does_not_lock_the_database(env, conn, cfg, monkeypatch, caplog):
    """The connection is shared: with a transaction left open every later write is refused until a restart."""
    ready(conn)
    flats(conn, 1)

    def halfway(conn, chat_id, *_):
        conn.execute("UPDATE users SET name = 'half' WHERE chat_id = ?", (chat_id,))
        raise OSError("disk is full")

    monkeypatch.setattr(store, "touch_user", halfway)
    asyncio.run(person(env).send("/help"))
    assert not conn.in_transaction
    monkeypatch.setattr(delivery, "fresh_for", lambda conn, cfg, user, prefs: halfway(conn, user["chat_id"]))
    assert asyncio.run(delivery.deliver(env.bot, conn, cfg)) == 0
    assert not conn.in_transaction
    caplog.clear()


@pytest.mark.parametrize("way", ["a button", "a message"])
def test_a_failure_is_admitted_and_not_kept_silent(env, conn, monkeypatch, caplog, way):
    ready(conn)

    async def talk():
        user = person(env)
        await user.send("/pause")
        monkeypatch.setattr(delivery, "remember_backlog", lambda *a: 1 / 0)
        await (user.click(Go(to="resume").pack()) if way == "a button" else user.send("/pause"))

    asyncio.run(talk())
    said = env.calls.last(AnswerCallbackQuery if way == "a button" else SendMessage).text
    assert "Щось пішло не так" in said
    assert "ZeroDivisionError" in caplog.text, "and the operator sees the reason"
    caplog.clear()


def test_a_like_counts_on_a_card_that_is_gone_from_the_chat(env, conn, cfg):
    ready(conn)
    flats(conn, 1)
    env.on(EditMessageReplyMarkup).raises(TelegramBadRequest, "Bad Request: message to edit not found")

    async def talk():
        await delivery.deliver(env.bot, conn, cfg)
        await person(env).click(Act(do="like", ad="olx:0").pack())

    asyncio.run(talk())
    assert env.calls.last(AnswerCallbackQuery).text == "Збережено"
    assert store.reactions(conn, 1001) == {"olx:0": "like"}


def test_the_same_button_twice_is_not_a_failure(env, conn, cfg):
    ready(conn)
    flats(conn, 1)
    env.on(AnswerCallbackQuery).returns(True)

    async def talk():
        await delivery.deliver(env.bot, conn, cfg)
        card = env.chat(1001).messages[-1]
        for do in ("report", "report", "back", "like", "like", "hide", "hide"):
            await press(env, Act(do=do, ad="olx:0"), card)

    asyncio.run(talk())             # the fixture looks for apologies
    assert "Сховано" in env.chat(1001).messages[-1].text


@pytest.mark.parametrize("fields", [
    {"text": "2 кімнати до 15 тис"}, {"text": "/settings"}, {"location": Location(latitude=49.8, longitude=24.0)},
    {"voice": Voice(file_id="x", file_unique_id="x", duration=3)}], ids=["words", "an old command", "a place", "a voice"])
def test_whatever_is_written_leads_to_the_app(env, conn, fields):
    ready(conn)
    asyncio.run(person(env).send(fields.pop("text", None), fields=fields))
    assert buttons(env.calls.last(SendMessage))[0].web_app.url == "https://app.test/"
