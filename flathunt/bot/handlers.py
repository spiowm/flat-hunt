"""What happens when a person presses something or writes."""
import asyncio
import json
import logging
import re
from contextlib import contextmanager, suppress

from aiogram import BaseMiddleware, F, Router
from aiogram.enums import ChatAction, ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import KICKED, MEMBER, ChatMemberUpdatedFilter, Command, CommandStart
from aiogram.types import CallbackQuery, ChatMemberUpdated, InputMediaPhoto, Message

from .. import geo, lun, store
from ..prefs import DAILY, INSTANT, QUALITY, Prefs
from . import cards, delivery, screens
from .screens import EDITING, ONBOARDING, Act, Go, Nav, Pick

log = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE)
# Being thrown out of a group says nothing about the private chat
router.my_chat_member.filter(F.chat.type == ChatType.PRIVATE)

# The order of the list each person is paging through. Kept in memory: after a
# restart it is simply computed again.
_lists: dict[tuple[int, str], list[str]] = {}
# Messages under which a card is on its way: the second of two quick taps used to
# bring a second one
_working: set[tuple[int, int]] = set()


@contextmanager
def _first_tap(query):
    """Whether nothing is being brought yet by a button of the same message."""
    this = (query.from_user.id, query.message.message_id)
    first = this not in _working
    _working.add(this)
    try:
        yield first
    finally:
        if first:
            _working.discard(this)


def admit(conn, cfg, who):
    """The person behind a request, created on first contact.

    None means "not allowed": banned, or a stranger when all places are taken.
    The free services behind the bot cannot carry an unlimited crowd.
    """
    user = store.get_user(conn, who.id)
    if user is None:
        if conn.execute("SELECT count(*) FROM users").fetchone()[0] >= cfg["bot"]["max_users"]:
            return None
    elif user["state"] == "banned":
        return None
    return store.touch_user(conn, who.id, who.first_name, who.username)


class People(BaseMiddleware):
    """Loads the person behind an update."""

    def __init__(self, conn, cfg):
        self.conn, self.cfg = conn, cfg

    async def __call__(self, handler, event, data):
        who, chat = data.get("event_from_user"), data.get("event_chat")
        # Whoever writes in a group with the bot has not come to it, and would take one of the places
        if who is None or who.is_bot or (chat and chat.type != ChatType.PRIVATE):
            return None
        if isinstance(event, ChatMemberUpdated):
            # Blocking the bot after /delete must not bring the person back,
            # and blocking it to come in again must not lift a ban
            user = store.get_user(self.conn, who.id)
            if user is not None and user["state"] == "banned":
                return None
        else:
            user = admit(self.conn, self.cfg, who)
        if user is None:
            text = "Поки що всі місця зайняті. Спробуй, будь ласка, пізніше."
            if isinstance(event, Message):
                await event.answer(text)
            elif isinstance(event, CallbackQuery):
                await _answer(event, text)
            return None
        data |= {"conn": self.conn, "cfg": self.cfg, "user": user, "prefs": Prefs.loads(user["prefs"])}
        return await handler(event, data)


# --------------------------------------------------------------------------
# Screens
# --------------------------------------------------------------------------

OUTDATED = "Повідомлення застаріле, відкрий підбірку знову"


async def _answer(query, text=None):
    """Stop the clock on the button, with a notice or without one.

    A press made while the bot was down is too late to answer, and that is no
    reason not to do what it asked for.
    """
    with suppress(TelegramBadRequest):
        await query.answer(text)


async def _put(query, text, keyboard=None):
    """Write over the message under the button, or below it when it can no longer be changed."""
    if isinstance(query.message, Message) and query.message.text:
        try:
            return await query.message.edit_text(text, reply_markup=keyboard)
        except TelegramBadRequest as exc:
            if "not modified" in exc.message:
                return None
            log.info("a screen is sent anew: %s", exc.message)
    return await query.bot.send_message(query.from_user.id, text, reply_markup=keyboard)


@router.errors()
async def failed(event, conn):
    """Something has broken. Silence looks like a dead bot, and the button keeps spinning."""
    conn.rollback()                 # a write left halfway would lock the database for everybody
    update = event.update
    log.error("update %s failed", update.update_id, exc_info=event.exception)
    text = "Щось пішло не так. Спробуй, будь ласка, ще раз за хвилину."
    with suppress(TelegramAPIError):
        if update.callback_query:
            await update.callback_query.answer(text, show_alert=True)
        elif update.message:
            await update.message.answer(text)


def _fitting(conn, cfg, chat_id, prefs):
    """What fits, best first, without what the person has hidden or reported."""
    reacted = store.reactions(conn, chat_id)
    return [ad["id"] for ad in delivery.matches(conn, cfg, prefs) if reacted.get(ad["id"]) in (None, "like")]


def _render(step, flow, conn, cfg, user, prefs):
    count = len(_fitting(conn, cfg, user["chat_id"], prefs))
    if step == "settings":
        return screens.settings(prefs, user["state"], count)
    if step == "budget":
        return screens.budget(prefs, flow, count, delivery.market_now(conn).rent)
    return screens.QUESTIONS[step](prefs, flow, count)


async def _show(target, step, flow, conn, cfg, user, prefs):
    """Draw a screen: in place after a button, as a new message after a text."""
    # The typed answer is expected only while its question is on the screen
    store.set_user(conn, user["chat_id"], awaiting=f"{step}:{flow}" if step in ("budget", "place") else None)
    text, rows = _render(step, flow, conn, cfg, user, prefs)
    if isinstance(target, CallbackQuery):
        await _put(target, text, screens.markup(rows))
    else:
        await target.answer(text, reply_markup=screens.markup(rows))


def _save(conn, cfg, user, prefs):
    """New filters, without losing what was about to be sent under the old ones."""
    store.save_prefs(conn, user["chat_id"], prefs)
    if user["state"] == "active":
        delivery.remember_backlog(conn, cfg, user["chat_id"], prefs, Prefs.loads(user["prefs"]))


def _activate(conn, cfg, chat_id, prefs):
    """Start sending: only what appears from now on, and only with filters to go by."""
    if not prefs.ready:
        return False
    was = store.get_user(conn, chat_id)["state"]
    store.set_user(conn, chat_id, state="active", awaiting=None)
    if was != "active":             # an old button must not cancel what is due this evening
        delivery.remember_backlog(conn, cfg, chat_id, prefs)
    return True


def _unanswered(prefs):
    return "budget" if prefs.rooms else "rooms"


@router.message(CommandStart())
async def start(message, conn, cfg, user, prefs):
    store.log_event(conn, user["chat_id"], "start", again=user["state"] != "new")
    if user["state"] == "blocked":
        if not _activate(conn, cfg, user["chat_id"], prefs):
            store.set_user(conn, user["chat_id"], state="new")
        user = store.get_user(conn, user["chat_id"])
    if prefs.ready and user["state"] != "new":
        # A pause may be deliberate, so coming back does not end it, but nobody should
        # wait for messages that will not come
        paused = ", але сповіщення на паузі" if user["state"] == "paused" else ""
        await message.answer(f"Знову вітаю! Фільтри збережено{paused}.", reply_markup=screens.main_menu())
        return await _show(message, "settings", EDITING, conn, cfg, user, prefs)
    button = screens.open_app("Налаштувати пошук", "#filters")
    if button:
        # The web app asks everything on one screen; the questions in the chat
        # stay for those whose Telegram cannot open it
        in_chat = screens._button("Відповісти на питання в чаті", Go(to="who", flow=ONBOARDING))
        return await message.answer(screens.WELCOME, reply_markup=screens.markup([[button], [in_chat]]))
    await message.answer(screens.WELCOME)
    await _show(message, "who", ONBOARDING, conn, cfg, user, prefs)


@router.message(Command("settings"))
@router.message(F.text == screens.SETTINGS)
async def open_settings(message, conn, cfg, user, prefs):
    if not prefs.ready:
        return await _show(message, "who", ONBOARDING, conn, cfg, user, prefs)
    store.log_event(conn, user["chat_id"], "settings")
    await _show(message, "settings", EDITING, conn, cfg, user, prefs)


@router.message(Command("help"))
@router.message(F.text == screens.HELP)
async def help_(message, conn, user):
    store.log_event(conn, user["chat_id"], "help")
    await message.answer(screens.HELP_TEXT, reply_markup=screens.main_menu())


@router.callback_query(Go.filter())
async def go(query, callback_data, conn, cfg, user, prefs):
    to, flow = callback_data.to, callback_data.flow
    chat_id = user["chat_id"]

    if to == "walk" and not prefs.has_place:
        # Without a place there is nothing to limit: skip in the direction of travel
        came_back = isinstance(query.message, Message) and "Особливі умови" in (query.message.text or "")
        to = "place" if came_back else "extras"

    if to in ("finish", "settings", "pause", "resume") and not prefs.ready:
        # Buttons of an old message, after /delete for example
        await _answer(query, "Спершу обери кімнати й бюджет")
        return await _show(query, _unanswered(prefs), ONBOARDING, conn, cfg, user, prefs)
    if to in ("finish", "find"):
        await _answer(query)
        with _first_tap(query) as first:
            if first and to == "finish":
                await _finish(query, conn, cfg, user, prefs)
            elif first:
                await _page(query.message, "f", 0, conn, cfg, user, prefs, new=True)
        return
    if to in ("pause", "resume"):
        if to == "pause":
            store.set_user(conn, chat_id, state="paused")
        else:
            _activate(conn, cfg, chat_id, prefs)
        store.log_event(conn, chat_id, to)
        await _answer(query, "Сповіщення на паузі" if to == "pause" else "Сповіщення увімкнено")
        return await _show(query, "settings", EDITING, conn, cfg, store.get_user(conn, chat_id), prefs)
    if to == "found":
        store.set_user(conn, chat_id, state="paused")
        store.log_event(conn, chat_id, "found_home")
        await _put(
            query, "🎉 Вітаю з новим житлом! Сповіщення вимкнено, фільтри й обране збережено.\n\n"
            "Шукатимеш знову, увімкни їх кнопкою нижче. Видалити всі дані: /delete.",
            screens.markup([[screens.resume_button()]]))
        return await _answer(query)
    if to == "erase":
        store.forget_user(conn, chat_id)
        for what in "fs":
            _lists.pop((chat_id, what), None)
        await _put(query, "Усе видалено. Захочеш повернутися, натисни /start.")
        return await _answer(query)
    if to != "settings" and to not in screens.QUESTIONS:
        return await _answer(query)
    await _show(query, to, flow, conn, cfg, user, prefs)
    await _answer(query)


async def _finish(query, conn, cfg, user, prefs):
    """The questions are answered: start the search and show what there is already."""
    _activate(conn, cfg, user["chat_id"], prefs)
    found = len(_fitting(conn, cfg, user["chat_id"], prefs))
    store.log_event(conn, user["chat_id"], "onboarded", found=found, **_shape(prefs))
    await _put(query, f"<b>Готово, шукаю для тебе</b>\n\n{screens.summary(prefs)}")
    text = (f"Уже є {cards.flats(found, prefs.rooms)}, дивись нижче. Про нові напишу, щойно з'являться."
            if found else
            "Зараз нічого не підходить. Напишу, щойно щось з'явиться. "
            "Щоб побачити більше, підніми бюджет або збільш відстань у «Фільтрах».")
    await query.message.answer(text, reply_markup=screens.main_menu())
    if found:
        await _page(query.message, "f", 0, conn, cfg, user, prefs, new=True)


def _shape(prefs):
    """Filters without anything personal: no place name and no coordinates."""
    return {"rooms": prefs.rooms, "price_max": prefs.price_max, "household": prefs.household,
            "has_place": prefs.has_place, "max_walk": prefs.max_walk}


@router.callback_query(Pick.filter())
async def pick(query, callback_data, conn, cfg, user, prefs):
    step, value, flow = callback_data.step, callback_data.value, callback_data.flow
    show, notice = step, None
    if step == "who":
        prefs.set_household(value)
    elif step == "people":
        prefs.people, show = int(value), "who"
    elif step == "rooms":
        prefs.rooms = sorted(set(prefs.rooms) ^ {int(value)})
        if not prefs.rooms and flow == EDITING:
            prefs.rooms, notice = [int(value)], "Потрібен хоча б один варіант"
    elif step == "budget":
        prefs.price_min, prefs.price_max = None, int(value)
    elif step == "place":
        if value == "none":
            prefs.place_name = prefs.place_lat = prefs.place_lon = prefs.max_walk = None
        else:
            _set_place(prefs, *screens.PLACES[value])
    elif step == "walk":
        prefs.max_walk = int(value) or None
    elif step == "extras" and value in dict(screens.EXTRAS):
        setattr(prefs, value, not getattr(prefs, value))
    elif step == "districts":
        prefs.districts = [] if value == "all" else sorted(set(prefs.districts) ^ {value})
    elif step == "alerts":
        if value in QUALITY:
            prefs.quality = value
        elif value in (INSTANT, DAILY):
            prefs.schedule = value
        elif value == "quiet":
            prefs.quiet = not prefs.quiet
    _save(conn, cfg, user, prefs)
    # The value itself is a button label, never something typed
    store.log_event(conn, user["chat_id"], "pick", step=step, value=value, flow=flow)
    await _show(query, show, flow, conn, cfg, user, prefs)
    await _answer(query, notice)


def _set_place(prefs, name, lat, lon):
    prefs.place_name, prefs.place_lat, prefs.place_lon = name, lat, lon
    if prefs.max_walk is None:
        prefs.max_walk = 40


# --------------------------------------------------------------------------
# Typed answers
# --------------------------------------------------------------------------

# A space inside a number stands before three digits: "15 000", but "10 15" are two
NUMBER = re.compile(r"(\d+(?:\s\d{3}(?!\d)|[.,]\d+)*)\s*(к|k|тис|т)?", re.IGNORECASE)
AT_LEAST = re.compile(r"\b(від|понад)\b", re.IGNORECASE)
DOLLARS = re.compile(r"\$|дол|usd|у\.?\s?о|бакс", re.IGNORECASE)


def parse_budget(text, dollar=1):
    """"17500", "17 500 грн", "17,5к", "10-17 тис" -> (min or None, max), or None.

    `dollar` is the rate when the sum is in dollars, as most rents here are.
    A guess is worse than a question: the filters are saved without asking again.
    """
    if "://" in text:
        return None
    found = []
    for raw, unit in NUMBER.findall(text):
        digits = re.sub(r"\s", "", raw)
        # "17.500" is seventeen thousand, "17.5" is seventeen and a half
        digits = re.sub(r"[.,](?=\d{3}(\D|$))", "", digits).replace(",", ".")
        try:
            value = float(digits)
        except ValueError:
            return None
        if value > 1_000_000:
            return None
        found.append((value, bool(unit)))
    if not found or len(found) > 2 or (len(found) == 1 and AT_LEAST.search(text)):
        return None
    # Nobody rents for "17 hryvnias": small numbers are thousands. But "400" is what
    # people say about dollars, and it was read as four hundred thousand hryvnias
    if dollar == 1 and any(100 <= v < 1000 and not unit for v, unit in found):
        return None
    if dollar != 1:
        values = sorted(round(v * dollar / 100) * 100 for v, _ in found)
    else:
        values = sorted(round(v * 1000) if unit or v < 1000 else round(v) for v, unit in found)
    if not 1000 <= values[-1] <= 500_000:
        return None
    return (values[0] if len(values) == 2 else None), values[-1]


async def _next_after(message, step, flow, conn, cfg, user, prefs):
    _save(conn, cfg, user, prefs)
    await _show(message, step, flow, conn, cfg, user, prefs)


@router.message(F.location)
async def got_location(message, conn, cfg, user, prefs):
    lat, lon = message.location.latitude, message.location.longitude
    if not geo.in_lviv(lat, lon):
        return await message.answer("Ця точка поза Львовом, а я шукаю лише тут. Надішли іншу або напиши адресу.")
    _set_place(prefs, "моя точка", lat, lon)
    store.log_event(conn, user["chat_id"], "place", how="location")
    flow = (user["awaiting"] or f"place:{EDITING if prefs.ready else ONBOARDING}").split(":")[1]
    await _next_after(message, "walk", flow, conn, cfg, user, prefs)


@router.message(Command("find"))
@router.message(F.text == screens.FIND)
async def find(message, conn, cfg, user, prefs):
    if not prefs.ready:
        return await _show(message, "who", ONBOARDING, conn, cfg, user, prefs)
    store.log_event(conn, user["chat_id"], "find")
    await _page(message, "f", 0, conn, cfg, user, prefs, new=True)


@router.message(Command("saved"))
@router.message(F.text == screens.SAVED)
async def saved(message, conn, cfg, user, prefs):
    store.log_event(conn, user["chat_id"], "saved")
    await _page(message, "s", 0, conn, cfg, user, prefs, new=True)


@router.message(Command("pause"))
async def pause(message, conn, cfg, user, prefs):
    if not prefs.ready:
        return await _show(message, _unanswered(prefs), ONBOARDING, conn, cfg, user, prefs)
    paused = user["state"] == "paused"
    if paused:
        _activate(conn, cfg, user["chat_id"], prefs)
    else:
        store.set_user(conn, user["chat_id"], state="paused")
    store.log_event(conn, user["chat_id"], "resume" if paused else "pause")
    await message.answer("Сповіщення увімкнено." if paused else "Сповіщення на паузі. Увімкнути: /pause ще раз.")


@router.message(Command("delete"))
async def delete(message):
    await message.answer("Видалити фільтри, обране й історію? Повернути їх не вийде.",
                         reply_markup=screens.markup([[
                             screens._button("Так, видалити", Go(to="erase")),
                             screens._button("Ні", Go(to="settings"))]]))


@router.message(Command("admin"))
async def admin(message, conn, cfg):
    if str(message.from_user.id) != str(cfg["bot"]["admin_id"]):
        return
    from .. import stats
    await message.answer(stats.report(conn))


@router.message(F.text)
async def typed(message, conn, cfg, user, prefs):
    step, _, flow = (user["awaiting"] or "").partition(":")
    if step == "budget":
        dollar = (await asyncio.to_thread(lun.rates))["usd"] if DOLLARS.search(message.text) else 1
        found = parse_budget(message.text, dollar)
    elif step == "place":
        with suppress(TelegramAPIError):
            await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)
        try:
            found = await asyncio.to_thread(geo.find_place, message.text, cfg)
        except geo.Unavailable:
            return await _no_lookup(message, flow, conn, cfg, user["chat_id"])
    else:
        store.log_event(conn, user["chat_id"], "unknown_text")
        return await message.answer("Користуйся кнопками внизу", reply_markup=screens.main_menu())

    # An address is looked up for seconds, and a button pressed meanwhile counts too
    user = store.get_user(conn, user["chat_id"])
    if user is None:
        return None
    prefs = Prefs.loads(user["prefs"])
    if step == "budget":
        if not found:
            return await message.answer("Не можу розібрати суму. Напиши, скільки щонайбільше на місяць, наприклад "
                                        "<code>17500</code>, <code>10000-17500</code> або <code>400$</code>.")
        prefs.price_min, prefs.price_max = found
        store.log_event(conn, user["chat_id"], "budget_typed", price_max=prefs.price_max)
        return await _next_after(message, "place" if flow == ONBOARDING else "budget",
                                 flow, conn, cfg, user, prefs)
    store.log_event(conn, user["chat_id"], "place", how="typed", found=bool(found))
    if not found:
        return await message.answer("Не знаходжу такої адреси у Львові. Напиши вулицю з номером, "
                                    "наприклад <code>Наукова 7</code>, або надішли геопозицію.")
    _set_place(prefs, *found)
    _save(conn, cfg, user, prefs)
    with suppress(TelegramAPIError):            # only shows what has been found
        await message.answer_location(found[1], found[2])
    await _show(message, "walk", flow, conn, cfg, user, prefs)


async def _no_lookup(message, flow, conn, cfg, chat_id):
    """The address may well be right, so nothing is said against it, and it can be typed again."""
    store.log_event(conn, chat_id, "place_unavailable")
    user = store.get_user(conn, chat_id)
    if user is None:
        return
    _, rows = _render("place", flow, conn, cfg, user, Prefs.loads(user["prefs"]))
    await message.answer("Пошук адрес зараз не відповідає. Напиши адресу ще раз за хвилину, "
                         "обери місце кнопкою або надішли геопозицію (📎 → Геопозиція).",
                         reply_markup=screens.markup(rows))


@router.message(F.voice | F.video_note | F.sticker | F.photo | F.video | F.document | F.audio | F.contact)
async def not_text(message, conn, user):
    store.log_event(conn, user["chat_id"], "unknown_message", kind=message.content_type)
    await message.answer("Розумію лише текст, геопозицію й кнопки внизу", reply_markup=screens.main_menu())


# --------------------------------------------------------------------------
# Lists and listings
# --------------------------------------------------------------------------

def _build_list(what, conn, cfg, user, prefs):
    chat_id = user["chat_id"]
    if what == "s":
        return [r["id"] for r in store.favourites(conn, chat_id)]
    viewed = store.viewed_ids(conn, chat_id)
    found = _fitting(conn, cfg, chat_id, prefs)
    # What has not been looked at yet goes first, both parts best first
    return [i for i in found if i not in viewed] + [i for i in found if i in viewed]


async def _page(message, what, pos, conn, cfg, user, prefs, new=False):
    """Show one listing of a list. Dead listings are dropped on the way."""
    chat_id, key = user["chat_id"], (user["chat_id"], what)
    if new or key not in _lists:
        _lists[key] = _build_list(what, conn, cfg, user, prefs)
    ids = _lists[key]
    while ids:
        pos %= len(ids)
        ad_id = ids[pos]
        if what == "s" or await delivery.verify(ad_id, cfg, prefs):
            break
        if ad_id in ids:            # may have been hidden from another message meanwhile
            ids.remove(ad_id)
    if not ids:
        text = ("Тут поки порожньо. Натисни «❤️ Зберегти» під оголошенням, і воно з'явиться тут."
                if what == "s" else
                "Зараз нічого не підходить. Спробуй підняти бюджет або збільшити відстань у «Фільтрах».")
        return await message.answer(text)

    ad = delivery.dress(conn, cfg, store.current(conn, ad_id), prefs)
    liked = store.reactions(conn, chat_id).get(ad["id"]) == "like"
    # The rest of the lists hold only live listings, and a saved one stays when it is taken down
    note = "Оголошення зняли" if (ad["misses"] or 0) >= store.MISS_LIMIT else None
    options = {"liked": liked, "note": note, "what": what, "pos": pos, "total": len(ids)}
    prices = delivery.market_now(conn)
    if new:
        await delivery.send_card(message.bot, chat_id, ad, prefs, prices, **options)
    else:
        await delivery.edit_card(message, ad, prefs, prices, **options)
    store.mark_sent(conn, chat_id, [ad["id"]], "browse")


@router.callback_query(Nav.filter())
async def nav(query, callback_data, conn, cfg, user, prefs):
    if not isinstance(query.message, Message):
        return await _answer(query, OUTDATED)
    await _answer(query)
    with _first_tap(query) as first:
        if first:
            store.log_event(conn, user["chat_id"], "page", what=callback_data.what, pos=callback_data.pos)
            await _page(query.message, callback_data.what, callback_data.pos, conn, cfg, user, prefs)


DONE = {"like": "Збережено", "unlike": "Прибрано з обраного", "unhide": "Повернуто",
        "hide": "Більше не покажу", "rented": "Дякую, перевірю", "scam": "Дякую, попереджу інших"}


async def _buttons(query, ad, prefs, conn, cfg, user, data):
    liked = store.reactions(conn, query.from_user.id).get(ad["id"]) == "like"
    key = (query.from_user.id, data.what)
    if data.pos >= 0 and key not in _lists:         # the bot has been restarted
        _lists[key] = _build_list(data.what, conn, cfg, user, prefs)
    total = len(_lists.get(key, []))
    await _keyboard(query, screens.ad_buttons(dict(ad), prefs, liked, data.what, data.pos, total))


async def _keyboard(query, buttons):
    """Other buttons under the same card. The same ones again are no mistake, and neither
    is a card that is gone: what was pressed has been done."""
    with suppress(TelegramBadRequest):
        await query.message.edit_reply_markup(reply_markup=buttons)


async def _photos(query, ad):
    urls = json.loads(ad["photo_urls"] or "[]")[:10]
    if len(urls) < 2:
        return await _answer(query, "Інших фото немає")
    await _answer(query)
    try:
        await query.message.answer_media_group([InputMediaPhoto(media=u) for u in urls])
    except TelegramBadRequest as exc:
        log.info("album of %s refused: %s", ad["id"], exc.message)
        await query.message.answer(f"Фото не завантажились, подивись на сайті: {cards.escape(ad['url'])}")


@router.callback_query(Act.filter())
async def act(query, callback_data, conn, cfg, user, prefs):
    do, chat_id, data = callback_data.do, user["chat_id"], callback_data
    ad = store.current(conn, data.ad)
    if ad is None:
        return await _answer(query, "Це оголошення вже недоступне")
    store.log_event(conn, chat_id, do, ad["id"], where=data.what)
    if not isinstance(query.message, Message):
        # Telegram no longer lets the bot change an old message, but the choice still counts
        if do not in DONE:
            return await _answer(query, OUTDATED)
        store.react(conn, chat_id, ad["id"], None if do in ("unlike", "unhide") else do)
        return await _answer(query, DONE[do])

    if do == "photos":
        with _first_tap(query) as first:
            return await (_photos(query, ad) if first else _answer(query))
    if do == "report":
        await _keyboard(query, screens.report_buttons(ad["id"], data.what, data.pos))
        return await _answer(query)
    if do in ("like", "unlike", "back"):
        if do != "back":
            store.react(conn, chat_id, ad["id"], "like" if do == "like" else None)
        await _buttons(query, ad, prefs, conn, cfg, user, data)
        return await _answer(query, DONE.get(do))
    if do == "unhide":
        store.react(conn, chat_id, ad["id"], None)
        await _answer(query, DONE[do])
        shown = delivery.dress(conn, cfg, ad, prefs)
        with _first_tap(query) as first:
            if first:
                await delivery.edit_card(query.message, shown, prefs, delivery.market_now(conn))
        return
    if do in ("hide", "rented", "scam"):
        store.react(conn, chat_id, ad["id"], do)
        await _answer(query, DONE[do])
        if do == "rented":
            await delivery.verify(ad["id"], cfg, prefs)
        ids = _lists.get((chat_id, data.what))
        if ids and data.pos >= 0:
            # Inside a list the next listing takes the place of the hidden one. The list may
            # know the flat by the listing that stood for it when the list was made
            ids[:] = [i for i in ids if i not in (ad["id"], data.ad)]
            with _first_tap(query) as first:
                if first:
                    await _page(query.message, data.what, data.pos, conn, cfg, user, prefs)
            return
        text = f"Сховано: {cards.escape(ad['street'] or ad['title'] or cards.kind(ad))}, {cards.money(ad['price'])}"
        edit = query.message.edit_caption if query.message.photo else query.message.edit_text
        with suppress(TelegramBadRequest):          # tapped twice, or the card is gone
            await edit(**{"caption" if query.message.photo else "text": text},
                       reply_markup=screens.hidden_buttons(ad["id"]))


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=KICKED))
async def kicked(event, conn, user):
    store.set_user(conn, user["chat_id"], state="blocked")
    store.log_event(conn, user["chat_id"], "blocked")


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=MEMBER))
async def returned(event, conn, cfg, user, prefs):
    if user["state"] == "blocked" and not _activate(conn, cfg, user["chat_id"], prefs):
        store.set_user(conn, user["chat_id"], state="new")
