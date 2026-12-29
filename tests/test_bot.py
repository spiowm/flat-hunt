"""Conversations with the bot against a fake Telegram, without network."""
import asyncio
import re
import threading

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageMedia,
    EditMessageReplyMarkup,
    EditMessageText,
    SendChatAction,
    SendLocation,
    SendMediaGroup,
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
from flathunt.bot.screens import EDITING, ONBOARDING, Act, Go, Nav, Pick
from flathunt.prefs import DAILY, FRIENDS, Prefs

from .conftest import put


@pytest.fixture()
def env(conn, cfg, monkeypatch, caplog):
    async def alive(ad_id, cfg, prefs):
        return store.get_ad(conn, ad_id)["misses"] < store.MISS_LIMIT

    monkeypatch.setattr(delivery, "verify", alive)
    monkeypatch.setattr(delivery, "quiet_now", lambda prefs, now=None: False)
    handlers._lists.clear()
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


def cards_in(env):
    """How many cards have been sent, those since replaced by another one included."""
    return sum("🏠" in m.text for m in env.calls.all(SendMessage))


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


def test_a_stranger_goes_from_start_to_the_first_flat(env, conn):
    flats(conn, 3)

    async def talk():
        user = person(env)
        await user.send("/start")
        for step, value in (("who", FRIENDS), ("people", "3")):
            await user.click(Pick(step=step, value=value, flow=ONBOARDING).pack())
        await user.click(Go(to="rooms", flow=ONBOARDING).pack())
        await user.click(Pick(step="rooms", value="1", flow=ONBOARDING).pack())
        await user.click(Go(to="budget", flow=ONBOARDING).pack())
        await user.send("8-12 тис")                         # typed instead of a button
        await user.click(Pick(step="place", value="lp", flow=ONBOARDING).pack())
        await user.click(Go(to="walk", flow=ONBOARDING).pack())
        await user.click(Pick(step="walk", value="25", flow=ONBOARDING).pack())
        await user.click(Go(to="extras", flow=ONBOARDING).pack())
        await user.click(Pick(step="extras", value="pets", flow=ONBOARDING).pack())
        await user.click(Go(to="finish", flow=ONBOARDING).pack())

    asyncio.run(talk())
    prefs = saved_prefs(conn)
    assert (prefs.household, prefs.people, prefs.separate) == (FRIENDS, 3, True)
    assert (prefs.rooms, prefs.price_min, prefs.price_max) == ([1], 8000, 12000)
    assert (prefs.place_name, prefs.max_walk, prefs.pets) == ("Львівська політехніка", 25, True)
    assert store.get_user(conn, 1001)["state"] == "active"
    assert "Зелена" in last_text(env), "the first flat follows at once"


def test_the_market_at_the_moment_of_signing_up_is_not_news(env, conn, cfg):
    """Forty notifications in the first minute is how a bot gets muted."""
    flats(conn, 5)

    async def talk():
        user = person(env)
        await user.send("/start")
        for data in (Go(to="rooms", flow=ONBOARDING), Pick(step="rooms", value="1", flow=ONBOARDING),
                     Go(to="budget", flow=ONBOARDING), Pick(step="budget", value="13000", flow=ONBOARDING),
                     Go(to="place", flow=ONBOARDING), Go(to="walk", flow=ONBOARDING), Go(to="finish", flow=ONBOARDING)):
            await user.click(data.pack())
        assert await delivery.deliver(env.bot, conn, cfg) == 0
        put(conn, id="olx:new", price=9000, street="Наукова, 7", url="https://x/new", misses=0, is_business=0)
        assert await delivery.deliver(env.bot, conn, cfg) == 1
        assert await delivery.deliver(env.bot, conn, cfg) == 0, "the same flat is never sent twice"

    asyncio.run(talk())
    assert "Наукова" in last_text(env)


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


def test_a_found_home_pressed_by_mistake_is_easy_to_take_back(env, conn, cfg):
    """The message used to promise that /start brings the notifications back. It did
    not, nothing said so, and the first person of the bot waited two days in silence."""
    ready(conn)
    flats(conn, 2)
    resume = Go(to="resume").pack()

    def buttons(message):
        return [b.callback_data for row in message.reply_markup.inline_keyboard for b in row]

    async def talk():
        user = person(env)
        await user.send("/settings")
        await user.click(Go(to="found").pack())
        assert store.get_user(conn, 1001)["state"] == "paused"
        assert resume in buttons(env.calls.all(EditMessageText)[-1])

        await user.send("/start")
        greeting, filters = env.calls.all(SendMessage)[-2:]
        assert "на паузі" in greeting.text
        assert filters.text.startswith("<b>Сповіщення на паузі</b>")
        assert buttons(filters)[0] == resume
        assert store.get_user(conn, 1001)["state"] == "paused"

        await user.click(resume)
        assert store.get_user(conn, 1001)["state"] == "active"
        assert resume not in buttons(env.calls.all(EditMessageText)[-1])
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


def test_hidden_flat_leaves_the_list_and_never_returns(env, conn, cfg):
    ready(conn)
    flats(conn, 2)

    async def talk():
        user = person(env)
        await user.send(screens.FIND)
        first = handlers._lists[(1001, "f")][0]
        await user.click(Act(do="hide", ad=first, what="f", pos=0).pack())
        assert first not in handlers._lists[(1001, "f")]
        await user.send(screens.FIND)
        assert first not in handlers._lists[(1001, "f")]

    asyncio.run(talk())


def test_a_saved_flat_that_is_gone_says_so(env, conn):
    """On a pause no message tells about it, and the card looked like a flat to call about."""
    ready(conn)
    flats(conn, 2)
    for ad_id in ("olx:0", "olx:1"):
        store.react(conn, 1001, ad_id, "like")
    conn.execute("UPDATE ads SET misses = ? WHERE id = 'olx:0'", (store.MISS_LIMIT,))
    conn.commit()

    async def talk():
        user, said = person(env), {}
        await user.send(screens.SAVED)
        said[handlers._lists[(1001, "s")][0]] = last_text(env)
        await user.click(Nav(what="s", pos=1).pack())
        said[handlers._lists[(1001, "s")][1]] = last_text(env)
        return said

    said = asyncio.run(talk())
    assert "Оголошення зняли" in said["olx:0"] and "Оголошення зняли" not in said["olx:1"]


def test_the_filters_promise_as_many_flats_as_the_list_shows(env, conn):
    ready(conn)
    flats(conn, 3)
    store.react(conn, 1001, "olx:0", "hide")

    async def talk():
        user = person(env)
        await user.send("/settings")
        promised = last_text(env)
        await user.send(screens.FIND)
        return promised

    assert "Зараз підходить: 2 квартири" in re.sub("<.*?>", "", asyncio.run(talk()))
    assert len(handlers._lists[(1001, "f")]) == 2


def test_a_hidden_flat_does_not_come_back_as_its_own_copy(env, conn):
    """A pass ended while the list was open, and a cheaper listing stands for the flat now."""
    ready(conn)
    flats(conn, 2)

    async def talk():
        user = person(env)
        await user.send(screens.FIND)
        first = handlers._lists[(1001, "f")][0]
        put(conn, id="olx:cheaper", price=9000, street="Зелена, 1", url="https://x/c", misses=0, is_business=0)
        conn.execute("UPDATE ads SET dup_of = 'olx:cheaper' WHERE id = ?", (first,))
        conn.commit()
        await user.click(Act(do="hide", ad=first, what="f", pos=0).pack())

    asyncio.run(talk())
    assert "Зелена, 2" in last_text(env)


def test_paging_edits_one_message(env, conn):
    ready(conn)
    flats(conn, 3, photo_url="https://x/1.jpg", photos=3)

    async def talk():
        user = person(env)
        await user.send(screens.FIND)
        await user.click(Nav(what="f", pos=1).pack())
        await user.click(Nav(what="f", pos=2).pack())

    asyncio.run(talk())
    assert env.calls.count(SendPhoto) == 1 and env.calls.count(EditMessageMedia) == 2


def test_favourite_reports_a_price_drop_once(env, conn, cfg):
    ready(conn)
    flats(conn, 1)
    store.mark_sent(conn, 1001, ["olx:0"])
    store.react(conn, 1001, "olx:0", "like")
    put(conn, id="olx:0", price=9000)

    for _ in range(2):
        asyncio.run(delivery.deliver(env.bot, conn, cfg))
    assert env.calls.count(SendMessage) == 1 and "подешевшала на 1 000 ₴" in last_text(env)


def test_web_app_buttons_appear_only_when_it_is_configured(env, conn, cfg, monkeypatch):
    ready(conn)
    flats(conn, 1, photos=3, photo_urls=["https://x/1.jpg", "https://x/2.jpg"])

    def labels():
        ad = delivery.dress(conn, cfg, store.get_ad(conn, "olx:0"), saved_prefs(conn))
        return {b.text: b for row in screens.ad_buttons(ad, saved_prefs(conn)).inline_keyboard for b in row}

    assert "Усі фото (3)" in labels() and "Детальніше" not in labels()
    monkeypatch.setattr(screens, "app_url", "https://flats.example.com")
    assert labels()["Детальніше"].web_app.url == "https://flats.example.com/#ad=olx:0"

    asyncio.run(person(env, 1002).send("/start"))
    first = env.calls.all(SendMessage)[-1].reply_markup.inline_keyboard[0][0]
    assert first.web_app.url == "https://flats.example.com/#filters"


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


def test_delete_forgets_the_open_list_too(env, conn):
    ready(conn)
    flats(conn, 2)

    async def talk():
        user = person(env)
        await user.send(screens.FIND)
        assert handlers._lists[(1001, "f")]
        await user.send("/delete")
        await user.click(Go(to="erase", flow=EDITING).pack())

    asyncio.run(talk())
    assert not [key for key in handlers._lists if key[0] == 1001]


def test_delete_erases_everything(env, conn):
    ready(conn)
    flats(conn, 1)
    store.react(conn, 1001, "olx:0", "like")

    async def talk():
        user = person(env)
        await user.send("/delete")
        await user.click(Go(to="erase", flow=EDITING).pack())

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
        await env.bot.send_message(1002, "-", reply_markup=screens.markup([[screens._button("-", Go(to="find"))]]))
        await user.click(Go(to="find").pack())

    asyncio.run(talk())
    assert "місця зайняті" in env.calls.first(SendMessage).text
    assert "місця зайняті" in env.calls.last(AnswerCallbackQuery).text
    assert store.get_user(conn, 1002) is None


@pytest.mark.parametrize("rooms,count,label", [
    ([1], 1, "Показати 1 квартиру"), ([1], 111, "Показати 111 квартир"), ([1], 22, "Показати 22 квартири"),
    ([0], 21, "Показати 21 кімнату"), ([0, 1], 21, "Показати 21 варіант")])
def test_the_button_speaks_grammatically(rooms, count, label):
    _, buttons = screens.settings(Prefs(rooms=rooms, price_max=9000), "active", count)
    assert buttons[-1][0].text == label


def test_admin_report_is_only_for_the_admin(env, conn, cfg):
    ready(conn)
    asyncio.run(person(env).send("/admin"))
    assert env.calls.count(SendMessage) == 0
    cfg["bot"]["admin_id"] = "1001"
    asyncio.run(person(env).send("/admin"))
    assert env.calls.count(SendMessage) == 1


@pytest.mark.parametrize("text,expected", [
    ("17500", (None, 17500)), ("17 500 грн", (None, 17500)), ("17,5к", (None, 17500)),
    ("17.500", (None, 17500)), ("10000-17500", (10000, 17500)), ("10-17 тис", (10000, 17000)),
    ("до 15", (None, 15000)), ("дорого", None), ("5", (None, 5000)), ("1, 2, 3", None), ("9" * 400, None),
    ("15 000 - 20 000", (15000, 20000)), ("10 15", (10000, 15000)), ("10000, 15000", (10000, 15000)),
    ("15\u202f000", (None, 15000)), ("17.500,00", (None, 17500)), ("від 10 до 15 тис", (10000, 15000)),
    ("-5000", (None, 5000)), ("0", None), ("💰", None),
    # Read as the opposite, or as half a million, and saved without a word
    ("від 10000", None), ("400", None), ("400-500", None), ("€400", None), ("100к", (None, 100000)),
    ("https://www.olx.ua/d/uk/obyavlenie/kvartira-ID12345.html", None),
])
def test_budget_as_people_type_it(text, expected):
    assert handlers.parse_budget(text) == expected


def test_a_budget_in_dollars_becomes_hryvnias(env, conn):
    """"500$" used to be read as five hundred thousand hryvnias."""
    ready(conn)

    async def talk():
        user = person(env)
        await user.send("/settings")
        await user.click(Go(to="budget").pack())
        await user.send("400-500$")

    asyncio.run(talk())
    assert (saved_prefs(conn).price_min, saved_prefs(conn).price_max) == (18000, 22500)


def test_an_address_can_be_typed_again_when_the_geocoder_is_down(env, conn, monkeypatch):
    """No answer is not the answer "there is no such address"."""
    ready(conn)
    answers = [geo.Unavailable("ConnectTimeout"), ("Наукова, 7", 49.81, 24.0)]

    def find(text, cfg):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(geo, "find_place", find)

    async def talk():
        user = person(env)
        await user.send("/settings")
        await user.click(Go(to="place").pack())
        await user.send("Наукова 7")
        said = env.calls.last(SendMessage)
        assert "не відповідає" in said.text and "Не знаходжу" not in said.text
        offered = [b.callback_data for row in said.reply_markup.inline_keyboard for b in row]
        assert Pick(step="place", value="none", flow=EDITING).pack() in offered, "a place can be picked right there"
        await user.send("Наукова 7")

    asyncio.run(talk())
    assert saved_prefs(conn).place_name == "Наукова, 7"


def test_a_choice_made_while_an_address_is_looked_up_is_not_undone(env, conn, monkeypatch):
    ready(conn)
    looking = threading.Event()

    def slowly(text, cfg):
        looking.wait(2)
        return "Наукова, 7", 49.81, 24.0

    monkeypatch.setattr(geo, "find_place", slowly)
    env.on(SendLocation).raises(TelegramBadRequest, "Bad Request: not enough rights")       # and it is no reason to forget

    async def talk():
        user = person(env)
        await user.send("/settings")
        await user.click(Go(to="place").pack())
        address = asyncio.ensure_future(user.send("Наукова 7"))
        async with asyncio.timeout(2):
            while not env.calls.count(SendChatAction):
                await asyncio.sleep(0)
        await user.send("/settings")
        await user.click(Go(to="extras").pack())
        await user.click(Pick(step="extras", value="pets", flow=EDITING).pack())
        looking.set()
        await address

    asyncio.run(talk())
    assert (saved_prefs(conn).pets, saved_prefs(conn).place_name) == (True, "Наукова, 7")
    assert "Скільки" in last_text(env)


# --------------------------------------------------------------------------
# Nothing due is lost, and nothing old is sent as new
# --------------------------------------------------------------------------

def test_a_look_at_the_settings_does_not_cancel_the_digest(env, conn, cfg, monkeypatch):
    ready(conn, schedule=DAILY)
    monkeypatch.setattr(delivery, "digest_due", lambda user, now=None: True)

    async def talk():
        user = person(env)
        flats(conn, 3)
        await user.send("/settings")
        await user.click(Go(to="alerts").pack())
        await user.click(Go(to="settings").pack())
        assert await delivery.deliver(env.bot, conn, cfg) == 3

    asyncio.run(talk())


@pytest.mark.parametrize("button", ["resume", "finish"])
def test_an_old_button_does_not_cancel_what_is_due(env, conn, cfg, button):
    """Turned on by /pause, and then once more under a message from before that."""
    ready(conn)
    flats(conn, 2)
    env.on(AnswerCallbackQuery).returns(True)

    async def talk():
        await person(env).send("/settings")
        await press(env, Go(to=button), env.chat(1001).messages[-1])
        assert await delivery.deliver(env.bot, conn, cfg) == (2 if button == "resume" else 1)

    asyncio.run(talk())


def test_a_flat_hidden_while_it_is_being_checked_takes_nothing_else_with_it(env, conn, monkeypatch):
    ready(conn)
    flats(conn, 3)
    checked = []

    async def gone(ad_id, cfg, prefs):
        if not checked:             # hidden from another message, and then the site says it is gone
            checked.append(ad_id)
            handlers._lists[(1001, "f")].remove(ad_id)
            return False
        return True

    async def talk():
        monkeypatch.setattr(delivery, "verify", gone)
        await person(env).send(screens.FIND)

    asyncio.run(talk())
    assert len(handlers._lists[(1001, "f")]) == 2


def test_new_filters_keep_what_was_due_and_hide_what_was_there(env, conn, cfg):
    ready(conn)

    async def talk():
        user = person(env)
        put(conn, id="olx:due", street="Наукова, 7", url="https://x/due", misses=0, is_business=0)
        for i in range(9):
            put(conn, id=f"olx:{i}", rooms=2, price=9000 + i, url=f"https://x/{i}", misses=0, is_business=0)
        await user.send("/settings")
        await user.click(Go(to="rooms").pack())
        await user.click(Pick(step="rooms", value="2", flow=EDITING).pack())
        assert await delivery.deliver(env.bot, conn, cfg) == 1

    asyncio.run(talk())
    assert "Наукова" in last_text(env)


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


@pytest.mark.parametrize("way", ["pause twice", "old buttons", "a location instead of a budget"])
def test_nobody_is_sent_flats_without_having_named_a_budget(env, conn, cfg, way):
    """An empty filter fits everything, and such a person got the whole city."""
    async def talk():
        user = person(env)
        if way == "pause twice":
            await user.send("/start")
            await user.send("/pause")
            await user.send("/pause")
        elif way == "old buttons":
            ready(conn)
            await user.send("/settings")
            await user.send("/delete")
            await user.click(Go(to="erase").pack())
            await user.click(Go(to="pause").pack())
        else:
            await user.send("/start")
            await user.click(Go(to="rooms", flow=ONBOARDING).pack())
            await user.click(Pick(step="rooms", value="1", flow=ONBOARDING).pack())
            await user.click(Go(to="budget", flow=ONBOARDING).pack())
            await user.send(None, fields={"location": Location(latitude=49.8355, longitude=24.0149)})
            await user.click(Go(to="extras", flow=ONBOARDING).pack())
            await user.click(Go(to="finish", flow=ONBOARDING).pack())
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


def test_a_like_after_a_restart_keeps_the_paging_buttons(env, conn):
    ready(conn)
    flats(conn, 3)

    async def talk():
        user = person(env)
        await user.send(screens.FIND)
        shown = handlers._lists[(1001, "f")][0]
        handlers._lists.clear()
        await user.click(Act(do="like", ad=shown, what="f", pos=0).pack())

    asyncio.run(talk())
    buttons = env.calls.all(EditMessageReplyMarkup)[-1].reply_markup.inline_keyboard
    assert any("▶" in b.text for row in buttons for b in row)


def test_a_like_counts_even_under_a_message_too_old_to_edit(env, conn):
    ready(conn)
    flats(conn, 1)
    env.on(AnswerCallbackQuery).returns(True)
    asyncio.run(press(env, Act(do="like", ad="olx:0"), InaccessibleMessage(chat=PRIVATE, message_id=5, date=0)))
    assert store.reactions(conn, 1001) == {"olx:0": "like"}


@pytest.mark.parametrize("data", [
    Go(to="find"), Go(to="finish"), Go(to="found"), Go(to="erase"), Go(to="budget"), Go(to="settings"),
    Nav(what="f", pos=1), Act(do="photos", ad="olx:0")], ids=lambda data: data.pack())
def test_every_button_answers_under_a_message_too_old_to_edit(env, conn, data):
    ready(conn)
    flats(conn, 3)
    env.on(AnswerCallbackQuery).returns(True)
    asyncio.run(press(env, data, InaccessibleMessage(chat=PRIVATE, message_id=5, date=0)))
    assert env.calls.count(SendMessage) or env.calls.last(AnswerCallbackQuery).text


@pytest.mark.parametrize("press", ["find", "next", "photos", "hide"])
def test_a_press_made_while_the_bot_was_down_still_counts(env, conn, press):
    """After a restart Telegram refuses to answer old presses, and half of them did nothing."""
    ready(conn)
    flats(conn, 3, photos=3, photo_urls=["https://x/1.jpg", "https://x/2.jpg"])

    async def talk():
        user = person(env)
        await user.send("/settings")
        await user.send(screens.FIND)
        shown = handlers._lists[(1001, "f")][0]
        env.on(AnswerCallbackQuery).raises(TelegramBadRequest, "Bad Request: query is too old")
        before = env.calls.count(SendMessage) + env.calls.count(SendMediaGroup)
        await user.click({"find": Go(to="find"), "next": Nav(what="f", pos=1),
                          "photos": Act(do="photos", ad=shown, what="f", pos=0),
                          "hide": Act(do="hide", ad=shown, what="f", pos=0)}[press].pack())
        return env.calls.count(SendMessage) + env.calls.count(SendMediaGroup) - before

    assert asyncio.run(talk()) == 1


@pytest.mark.parametrize("button", ["next", "hide", "find", "finish"])
def test_two_quick_taps_bring_one_card(env, conn, monkeypatch, button):
    ready(conn)
    flats(conn, 4)

    async def slow(ad_id, cfg, prefs):
        await asyncio.sleep(0.01)
        return True

    async def talk():
        await person(env).send(screens.FIND)
        shown, first = env.chat(1001).messages[-1], handlers._lists[(1001, "f")][0]
        tap = {"next": Nav(what="f", pos=1), "hide": Act(do="hide", ad=first, what="f", pos=0),
               "find": Go(to="find"), "finish": Go(to="finish", flow=ONBOARDING)}[button]
        monkeypatch.setattr(delivery, "verify", slow)
        before = cards_in(env)
        await asyncio.gather(press(env, tap, shown), press(env, tap, shown))
        return cards_in(env) - before

    env.on(AnswerCallbackQuery).returns(True)

    assert asyncio.run(talk()) == 1
    assert not handlers._working


def test_a_write_that_failed_halfway_does_not_lock_the_database(env, conn, cfg, monkeypatch, caplog):
    """The connection is shared: with a transaction left open every later write is refused until a restart."""
    ready(conn)
    flats(conn, 1)

    def halfway(conn, chat_id, *_):
        conn.execute("UPDATE users SET name = 'half' WHERE chat_id = ?", (chat_id,))
        raise OSError("disk is full")

    monkeypatch.setattr(store, "touch_user", halfway)
    asyncio.run(person(env).send("/settings"))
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
        await user.send("/settings")
        monkeypatch.setattr(handlers, "_render", lambda *a: 1 / 0)
        await (user.click(Go(to="budget").pack()) if way == "a button" else user.send("/settings"))

    asyncio.run(talk())
    said = env.calls.last(AnswerCallbackQuery if way == "a button" else SendMessage).text
    assert "Щось пішло не так" in said
    assert "ZeroDivisionError" in caplog.text, "and the operator sees the reason"
    caplog.clear()


def test_a_card_that_is_gone_from_the_chat_does_not_stop_the_paging(env, conn):
    ready(conn)
    flats(conn, 3)
    gone = "Bad Request: message to edit not found"
    env.on(DeleteMessage).raises(TelegramBadRequest, "Bad Request: message can't be deleted for everyone")
    env.on(EditMessageReplyMarkup).raises(TelegramBadRequest, gone)

    async def talk():
        user = person(env)
        await user.send(screens.FIND)
        shown = handlers._lists[(1001, "f")][0]
        await user.click(Act(do="like", ad=shown, what="f", pos=0).pack())
        assert env.calls.last(AnswerCallbackQuery).text == "Збережено"
        await user.click(Nav(what="f", pos=1).pack())

    asyncio.run(talk())
    assert len(store.viewed_ids(conn, 1001)) == 2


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


def test_a_voice_message_is_not_met_with_silence(env, conn):
    ready(conn)
    voice = Voice(file_id="x", file_unique_id="x", duration=3)
    asyncio.run(person(env).send(None, fields={"voice": voice}))
    assert "лише текст" in last_text(env)
