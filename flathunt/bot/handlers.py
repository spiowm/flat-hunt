"""What happens when a person presses something or writes."""
import logging
from contextlib import suppress

from aiogram import BaseMiddleware, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import KICKED, MEMBER, ChatMemberUpdatedFilter, Command, CommandStart
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message

from .. import store
from ..prefs import Prefs
from . import cards, delivery, screens
from .screens import Act, Go

log = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE)
# Being thrown out of a group says nothing about the private chat
router.my_chat_member.filter(F.chat.type == ChatType.PRIVATE)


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


OUTDATED = "Ця кнопка застаріла. Усе потрібне за кнопкою «Пошук» біля поля вводу"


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


RESUMED = "Сповіщення увімкнено, про нове житло напишу."


def _activate(conn, cfg, chat_id, prefs):
    """Start sending: only what appears from now on, and only with filters to go by."""
    if not prefs.ready:
        return False
    was = store.get_user(conn, chat_id)["state"]
    store.set_user(conn, chat_id, state="active")
    if was != "active":             # an old button must not cancel what is due this evening
        delivery.remember_backlog(conn, cfg, chat_id, prefs)
    return True


@router.message(CommandStart())
async def start(message, conn, cfg, user, prefs):
    store.log_event(conn, user["chat_id"], "start", again=user["state"] != "new")
    if user["state"] == "blocked":
        if not _activate(conn, cfg, user["chat_id"], prefs):
            store.set_user(conn, user["chat_id"], state="new")
        user = store.get_user(conn, user["chat_id"])
    if not prefs.ready or user["state"] == "new":
        return await message.answer(screens.WELCOME, reply_markup=screens.welcome_buttons())
    # A pause may be deliberate, so coming back does not end it, but nobody should
    # wait for messages that will not come
    paused = user["state"] == "paused"
    await message.answer(
        "Знову вітаю! Фільтри збережено, але <b>сповіщення на паузі</b>." if paused else
        "Знову вітаю! Фільтри збережено, про нове житло напишу.", reply_markup=screens.search_buttons(paused))


@router.message(Command("help"))
async def help_(message, conn, user):
    store.log_event(conn, user["chat_id"], "help")
    await message.answer(screens.HELP_TEXT, reply_markup=screens.search_buttons())


@router.message(Command("pause"))
async def pause(message, conn, cfg, user, prefs):
    if not prefs.ready:
        return await message.answer("Спершу обери кімнати й бюджет.", reply_markup=screens.welcome_buttons())
    paused = user["state"] == "paused"
    if paused:
        _activate(conn, cfg, user["chat_id"], prefs)
    else:
        store.set_user(conn, user["chat_id"], state="paused")
    store.log_event(conn, user["chat_id"], "resume" if paused else "pause")
    await message.answer(RESUMED if paused else "Сповіщення на паузі.",
                         reply_markup=screens.search_buttons(not paused))


@router.message(Command("delete"))
async def delete(message):
    await message.answer("Видалити фільтри, обране й історію? Повернути їх не вийде.",
                         reply_markup=screens.delete_buttons())


@router.callback_query(Go.filter(F.to == "resume"))
async def resume(query, conn, cfg, user, prefs):
    if not _activate(conn, cfg, user["chat_id"], prefs):      # a button from before /delete
        await _put(query, "Спершу обери кімнати й бюджет.", screens.welcome_buttons())
        return await _answer(query)
    store.log_event(conn, user["chat_id"], "resume")
    await _put(query, RESUMED, screens.search_buttons())
    await _answer(query)


@router.callback_query(Go.filter(F.to == "erase"))
async def erase(query, conn, user):
    store.forget_user(conn, user["chat_id"])
    await _put(query, "Усе видалено. Захочеш повернутися, натисни /start.")
    await _answer(query)


@router.callback_query(Go.filter(F.to == "keep"))
async def keep(query):
    await _put(query, "Нічого не видалено.")
    await _answer(query)


@router.message(Command("admin"))
async def admin(message, conn, cfg):
    if str(message.from_user.id) != str(cfg["bot"]["admin_id"]):
        return
    from .. import stats
    await message.answer(stats.report(conn))


# Not the notices of Telegram itself, such as a pinned message
@router.message(F.text | F.location | F.voice | F.video_note | F.sticker | F.photo | F.video | F.animation
                | F.document | F.audio | F.contact)
async def anything_else(message, conn, user):
    """There is nothing to talk about here, but silence looks like a dead bot."""
    store.log_event(conn, user["chat_id"], "unknown_message", kind=message.content_type)
    await message.answer("Тут лише пишу про нове житло. Шукати, дивитись обране й міняти фільтри можна в застосунку.",
                         reply_markup=screens.search_buttons())


# --------------------------------------------------------------------------
# Listings
# --------------------------------------------------------------------------

DONE = {"like": "Збережено", "unlike": "Прибрано з обраного", "unhide": "Повернуто",
        "hide": "Більше не покажу", "rented": "Дякую, перевірю", "scam": "Дякую, попереджу інших"}


async def _keyboard(query, buttons):
    """Other buttons under the same card. The same ones again are no mistake, and neither
    is a card that is gone: what was pressed has been done."""
    with suppress(TelegramBadRequest):
        await query.message.edit_reply_markup(reply_markup=buttons)


async def _rewrite(message, text, buttons):
    """Another text in the same card, with a photo or without."""
    with suppress(TelegramBadRequest):              # tapped twice, or the card is gone
        if message.photo:
            await message.edit_caption(caption=text, reply_markup=buttons)
        else:
            await message.edit_text(text, reply_markup=buttons)


@router.callback_query(Act.filter())
async def act(query, callback_data, conn, cfg, user, prefs):
    do, chat_id = callback_data.do, user["chat_id"]
    ad = store.current(conn, callback_data.ad)
    if ad is None:
        return await _answer(query, "Це оголошення вже недоступне")
    store.log_event(conn, chat_id, do, ad["id"])
    if do in DONE:
        store.react(conn, chat_id, ad["id"], None if do in ("unlike", "unhide") else do)
    # Telegram no longer lets the bot change an old message, but the choice still counts
    if not isinstance(query.message, Message):
        return await _answer(query, DONE.get(do, OUTDATED))

    if do == "report":
        await _keyboard(query, screens.report_buttons(ad["id"]))
    elif do in ("like", "unlike", "back"):
        liked = store.reactions(conn, chat_id).get(ad["id"]) == "like"
        await _keyboard(query, screens.ad_buttons(dict(ad), prefs, liked))
    elif do == "unhide":
        shown = delivery.dress(conn, cfg, ad, prefs)
        await _rewrite(query.message, cards.card(shown, prefs, delivery.market_now(conn)),
                       screens.ad_buttons(shown, prefs))
    elif do in ("hide", "rented", "scam"):
        await _rewrite(
            query.message,
            f"Сховано: {cards.escape(ad['street'] or ad['title'] or cards.kind(ad))}, {cards.money(ad['price'])}",
            screens.hidden_buttons(ad["id"]))
    await _answer(query, DONE.get(do))
    if do == "rented":
        await delivery.verify(ad["id"], cfg, prefs)


@router.callback_query()
async def outdated(query):
    """A button of an older version. Without an answer it would keep spinning."""
    await _answer(query, OUTDATED)


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=KICKED))
async def kicked(event, conn, user):
    store.set_user(conn, user["chat_id"], state="blocked")
    store.log_event(conn, user["chat_id"], "blocked")


@router.my_chat_member(ChatMemberUpdatedFilter(member_status_changed=MEMBER))
async def returned(event, conn, cfg, user, prefs):
    if user["state"] == "blocked" and not _activate(conn, cfg, user["chat_id"], prefs):
        store.set_user(conn, user["chat_id"], state="new")
