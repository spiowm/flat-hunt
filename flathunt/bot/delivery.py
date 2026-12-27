"""Getting cards to people: who gets what, when, and how it is sent."""
import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import InputMediaPhoto

from .. import alive, geo, market, match, store
from ..prefs import DAILY, Prefs
from . import cards, screens

log = logging.getLogger(__name__)

KYIV = ZoneInfo("Europe/Kyiv")
DIGEST_HOUR = 19
QUIET_FROM, QUIET_TO = 22, 8
# More than this at once is a wall of messages nobody reads
PER_PASS = 4
DIGEST_SIZE = 6
# The limit is about thirty messages a second for the whole bot
PAUSE = 0.05


def market_now(conn):
    return market.survey(store.live_ads(conn))


def matches(conn, cfg, prefs):
    """Everything that fits right now, best first, with routed times where known."""
    # `rank` decides, but the price and the rooms leave a fraction of the market, and
    # only that is worth looking up the walks for: every press of a button waits here
    low, high, rooms = prefs.price_min or 0, prefs.price_max or float("inf"), prefs.rooms
    rows = [row for row in store.live_ads(conn)
            if row["price"] and low <= row["price"] <= high
            and (not rooms or row["rooms"] is None or min(row["rooms"], 4) in rooms)]
    routes = {}
    if prefs.has_place:
        for row in rows:
            if row["lat"] is not None:
                walk = geo.cached_walk(conn, row["lat"], row["lon"], prefs.place_lat, prefs.place_lon)
                if walk is not None:
                    routes[row["id"]] = walk
    return match.rank(rows, prefs, cfg, routes)


def dress(conn, cfg, row, prefs):
    """One stored listing with this person's walk, score and cost."""
    ad = dict(row)
    walk = None
    if prefs.has_place and ad.get("lat") is not None:
        walk = geo.cached_walk(conn, ad["lat"], ad["lon"], prefs.place_lat, prefs.place_lon)
    ad["walk_exact"] = walk is not None
    ad["walk"] = walk if walk is not None else match.walk_estimate(ad, prefs)
    ad["score"] = match.score(ad, prefs, cfg, ad["walk"])
    ad["cost"] = match.real_cost(ad, cfg, match.payers_of(ad, prefs))
    return ad


def _verify(ad_id, cfg, prefs):
    """The slow checks, in a worker thread with its own connection.

    Returns False when the listing is already gone. LUN keeps showing ads the
    original site has removed, so the link is opened before a card is sent.
    """
    conn = store.connect()
    try:
        ad = store.get_ad(conn, ad_id)
        if ad is None:
            return False
        if alive.check(ad["url"]) is False:
            store.mark_gone(conn, ad_id)
            conn.commit()
            return False
        if prefs.has_place and ad["lat"] is not None and ad["street_conf"] != "район":
            geo.walk_route(conn, ad["lat"], ad["lon"], prefs.place_lat, prefs.place_lon, cfg)
        return True
    finally:
        conn.close()


async def verify(ad_id, cfg, prefs):
    return await asyncio.to_thread(_verify, ad_id, cfg, prefs)


async def send_card(bot, chat_id, ad, prefs, prices, *, liked=False, note=None, what="-", pos=-1, total=0):
    """A photo with a caption, or plain text when the photo does not load."""
    text = cards.card(ad, prefs, prices, note)
    keyboard = screens.ad_buttons(ad, prefs, liked, what, pos, total)
    if ad.get("photo_url"):
        try:
            return await bot.send_photo(chat_id, ad["photo_url"], caption=text, reply_markup=keyboard)
        except TelegramBadRequest as exc:
            log.info("photo of %s refused: %s", ad["id"], exc.message)
    return await bot.send_message(chat_id, text, reply_markup=keyboard)


async def edit_card(message, ad, prefs, prices, *, liked=False, note=None, what="-", pos=-1, total=0):
    """Replace the listing inside an existing message."""
    text = cards.card(ad, prefs, prices, note)
    keyboard = screens.ad_buttons(ad, prefs, liked, what, pos, total)
    if message.photo and ad.get("photo_url"):
        try:
            media = InputMediaPhoto(media=ad["photo_url"], caption=text, parse_mode="HTML")
            return await message.edit_media(media, reply_markup=keyboard)
        except TelegramBadRequest as exc:
            if "not modified" in exc.message:
                return message
            log.info("photo of %s refused: %s", ad["id"], exc.message)
    # A message cannot turn from a photo into a text or back, so it is replaced
    sent = await send_card(message.bot, message.chat.id, ad, prefs, prices,
                           liked=liked, note=note, what=what, pos=pos, total=total)
    try:
        await message.delete()
    except TelegramBadRequest:
        with suppress(TelegramBadRequest):          # too old to delete, or already gone
            await message.edit_reply_markup(reply_markup=None)
    return sent


def quiet_now(prefs, now=None):
    hour = (now or datetime.now(KYIV)).hour
    return prefs.quiet and (hour >= QUIET_FROM or hour < QUIET_TO)


def digest_due(user, now=None):
    now = now or datetime.now(KYIV)
    if now.hour < DIGEST_HOUR:
        return False
    last = user["last_digest"]
    return not last or datetime.fromisoformat(last).astimezone(KYIV).date() < now.date()


def fresh_for(conn, cfg, user, prefs):
    """New matches worth a notification: not shown, not hidden, good enough."""
    seen, reacted = store.seen_ids(conn, user["chat_id"]), store.reactions(conn, user["chat_id"])
    return [ad for ad in matches(conn, cfg, prefs)
            if ad["id"] not in seen and ad["id"] not in reacted and ad["score"] >= prefs.min_score]


def remember_backlog(conn, cfg, chat_id, prefs, before=None):
    """After the filters change, what is on the market already is not news.

    It stays in the list on request, and only listings that appear from now on
    are pushed. Otherwise a new budget would bring forty messages at once. What
    was due under the filters `before` and still fits is not lost: somebody who
    changes a filter at six still gets the digest at seven.
    """
    due = {ad["id"] for ad in matches(conn, cfg, before) if ad["score"] >= before.min_score} if before else set()
    store.mark_sent(conn, chat_id, [ad["id"] for ad in matches(conn, cfg, prefs) if ad["id"] not in due], "backlog")


def _unchanged(conn, user):
    """Whether the person still wants what this round is about to send.

    A round over everybody takes minutes, enough to pause, to change the
    filters or to delete everything.
    """
    now = store.get_user(conn, user["chat_id"])
    return now is not None and now["state"] == "active" and now["prefs"] == user["prefs"]


async def _sent(conn, chat_id, send, note):
    """Send a message and note it, as one step.

    While it is on its way the bot may be stopped, and the same card would come
    again after the restart. Or the person may delete everything, and then
    nothing is noted. If Telegram asks to wait, the message goes out after that.
    """
    async def both():
        await send()
        if store.get_user(conn, chat_id) is not None:
            note()

    for last in (False, True):
        step = asyncio.ensure_future(both())
        try:
            return await asyncio.shield(step)
        except asyncio.CancelledError:
            await asyncio.wait([step])
            raise
        except TelegramRetryAfter as exc:
            if last:
                raise
            log.warning("telegram asks to wait %s s", exc.retry_after)
            await asyncio.sleep(exc.retry_after)


def _note_push(conn, chat_id, ad):
    store.mark_sent(conn, chat_id, [ad["id"]], "push")
    store.log_event(conn, chat_id, "push", ad["id"], score=ad["score"])


async def _notify(bot, conn, cfg, user, prices):
    prefs, chat_id = Prefs.loads(user["prefs"]), user["chat_id"]
    daily = prefs.schedule == DAILY
    # The digest can be late, after a restart for example, and the night is quiet for it too
    if not prefs.ready or quiet_now(prefs) or (daily and not digest_due(user)):
        return 0

    found = fresh_for(conn, cfg, user, prefs)
    limit, sent = (DIGEST_SIZE if daily else PER_PASS), 0
    left = list(found)
    while left and sent < limit:
        ad = left.pop(0)
        if not await verify(ad["id"], cfg, prefs):
            continue
        # The routed time replaces the estimate and may push the flat over the limit.
        # Without a route the list and the notifications forgive the estimate alike
        ad = dress(conn, cfg, store.get_ad(conn, ad["id"]), prefs)
        routes = {ad["id"]: ad["walk"]} if ad["walk_exact"] else {}
        if not match.rank([ad], prefs, cfg, routes) or ad["score"] < prefs.min_score:
            continue
        if not _unchanged(conn, user):
            return sent
        try:
            await _sent(conn, chat_id, partial(send_card, bot, chat_id, ad, prefs, prices),
                        partial(_note_push, conn, chat_id, ad))
        except TelegramBadRequest as exc:
            # A card that cannot be sent stays in the list. Raised further, it would
            # come first in every round and stop everything behind it for good
            log.warning("card %s refused: %s", ad["id"], exc.message)
            store.mark_sent(conn, chat_id, [ad["id"]], "backlog")
            limit -= 1
            continue
        sent += 1
        await asyncio.sleep(PAUSE)
    if left and sent and _unchanged(conn, user):
        text = f"І ще {cards.flats(len(left), prefs.rooms)} під твої фільтри."
        show = screens.markup([[screens._button("Показати", screens.Go(to="find"))]])
        await _sent(conn, chat_id, partial(bot.send_message, chat_id, text, reply_markup=show),
                    partial(store.mark_sent, conn, chat_id, [ad["id"] for ad in left], "backlog"))
    if daily:
        # After sending: what is out is noted card by card, so a digest that broke
        # off is continued by the next round and not put off till tomorrow
        store.set_user(conn, chat_id, last_digest=store.now())
    return sent


async def _favourites_news(bot, conn, user):
    """A saved flat got cheaper or disappeared: the two things worth a message."""
    chat_id, prefs = user["chat_id"], Prefs.loads(user["prefs"])
    if quiet_now(prefs) or not _unchanged(conn, user):
        return
    for ad in store.favourites(conn, chat_id):
        name = cards.escape(ad["street"] or ad["title"] or cards.kind(ad))
        if (ad["misses"] or 0) >= store.MISS_LIMIT:
            text, now = f"😔 Збережене оголошення зняли: <b>{name}</b>, {cards.money(ad['price'])}.", "gone"
        elif drop := store.drop_between(ad["saved_price"], ad["price"]):
            text = (f"📉 Збережена {cards.kind(ad)} подешевшала на {cards.money(drop)}: "
                    f"<b>{name}</b>, тепер {cards.money(ad['price'])}.\n{cards.escape(ad['url'])}")
            now = "like"                    # saved again, it remembers the new price
        else:
            continue
        await _sent(conn, chat_id, partial(bot.send_message, chat_id, text),
                    partial(store.react, conn, chat_id, ad["id"], now))


async def deliver(bot, conn, cfg):
    """One round over all active users. One person's failure never stops the rest."""
    prices, total = market_now(conn), 0
    for user in store.active_users(conn):
        # Matching is all computation. Without a pause here the bot and the web
        # app stood still for thirteen seconds on every pass with 200 people
        await asyncio.sleep(0)
        user = store.get_user(conn, user["chat_id"])
        if user is None or user["state"] != "active":
            continue
        try:
            total += await _notify(bot, conn, cfg, user, prices)
            await _favourites_news(bot, conn, user)
        except TelegramForbiddenError:
            store.set_user(conn, user["chat_id"], state="blocked")
            if store.get_user(conn, user["chat_id"]) is not None:       # deleted everything, then blocked
                store.log_event(conn, user["chat_id"], "blocked")
        except TelegramRetryAfter as exc:
            log.warning("telegram asks to wait %s s", exc.retry_after)
            await asyncio.sleep(exc.retry_after)
        except Exception:
            conn.rollback()             # a write left halfway would lock the database for everybody
            log.exception("delivery to a user failed")
    if total:
        log.info("sent %d cards", total)
    return total


def since(days):
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
