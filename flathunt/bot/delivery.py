"""Getting cards to people: who gets what, when, and how it is sent."""
import asyncio
import logging
from datetime import UTC, datetime, timedelta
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


def table(conn):
    return market.medians(store.live_ads(conn))


def matches(conn, cfg, prefs):
    """Everything that fits right now, best first, with routed times where known."""
    rows = store.live_ads(conn)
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
    ad["cost"] = match.real_cost(ad, cfg, prefs.payers)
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


async def send_card(bot, chat_id, ad, prefs, medians, *, liked=False, note=None, what="-", pos=-1, total=0):
    """A photo with a caption, or plain text when the photo does not load."""
    text = cards.card(ad, prefs, medians, note)
    keyboard = screens.ad_buttons(ad, prefs, liked, what, pos, total)
    if ad.get("photo_url"):
        try:
            return await bot.send_photo(chat_id, ad["photo_url"], caption=text, reply_markup=keyboard)
        except TelegramBadRequest as exc:
            log.info("photo of %s refused: %s", ad["id"], exc.message)
    return await bot.send_message(chat_id, text, reply_markup=keyboard)


async def edit_card(message, ad, prefs, medians, *, liked=False, what="-", pos=-1, total=0):
    """Replace the listing inside an existing message."""
    text = cards.card(ad, prefs, medians)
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
    sent = await send_card(message.bot, message.chat.id, ad, prefs, medians,
                           liked=liked, what=what, pos=pos, total=total)
    try:
        await message.delete()
    except TelegramBadRequest:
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


def remember_backlog(conn, cfg, chat_id, prefs):
    """After the filters change, what is on the market already is not news.

    It stays in the list on request, and only listings that appear from now on
    are pushed. Otherwise a new budget would bring forty messages at once.
    """
    store.mark_sent(conn, chat_id, [ad["id"] for ad in matches(conn, cfg, prefs)], "backlog")


async def _notify(bot, conn, cfg, user, medians):
    prefs, chat_id = Prefs.loads(user["prefs"]), user["chat_id"]
    daily = prefs.schedule == DAILY
    if daily and not digest_due(user):
        return 0
    if not daily and quiet_now(prefs):
        return 0

    found = fresh_for(conn, cfg, user, prefs)
    limit, sent = (DIGEST_SIZE if daily else PER_PASS), 0
    left = list(found)
    while left and sent < limit:
        ad = left.pop(0)
        if not await verify(ad["id"], cfg, prefs):
            continue
        # The routed time replaces the estimate and may push the flat over the limit
        ad = dress(conn, cfg, store.get_ad(conn, ad["id"]), prefs)
        if match.reject(ad, prefs, ad["walk"]) or ad["score"] < prefs.min_score:
            continue
        await send_card(bot, chat_id, ad, prefs, medians)
        store.mark_sent(conn, chat_id, [ad["id"]], "push")
        store.log_event(conn, chat_id, "push", ad["id"], score=ad["score"])
        sent += 1
        await asyncio.sleep(PAUSE)
    if left and sent:
        store.mark_sent(conn, chat_id, [ad["id"] for ad in left], "backlog")
        text = f"І ще {cards.flats(len(left))} під твої фільтри."
        await bot.send_message(chat_id, text, reply_markup=screens.markup(
            [[screens._button("Показати", screens.Go(to="find"))]]))
    if daily:
        store.set_user(conn, chat_id, last_digest=store.now())
    return sent


async def _favourites_news(bot, conn, user):
    """A saved flat got cheaper or disappeared: the two things worth a message."""
    chat_id, prefs = user["chat_id"], Prefs.loads(user["prefs"])
    if quiet_now(prefs):
        return
    for ad in store.favourites(conn, chat_id):
        name = cards.escape(ad["street"] or ad["title"] or "квартира")
        if (ad["misses"] or 0) >= store.MISS_LIMIT:
            store.react(conn, chat_id, ad["id"], "gone")
            await bot.send_message(chat_id, f"😔 Збережене оголошення зняли: <b>{name}</b>, {cards.money(ad['price'])}.")
        elif ad["saved_price"] and ad["price"] and ad["price"] < ad["saved_price"]:
            drop = ad["saved_price"] - ad["price"]
            store.react(conn, chat_id, ad["id"], "like")        # remembers the new price
            await bot.send_message(
                chat_id, f"📉 Збережена квартира подешевшала на {cards.money(drop)}: "
                         f"<b>{name}</b>, тепер {cards.money(ad['price'])}.\n{ad['url']}")


async def deliver(bot, conn, cfg):
    """One round over all active users. One person's failure never stops the rest."""
    medians, total = table(conn), 0
    for user in store.active_users(conn):
        try:
            total += await _notify(bot, conn, cfg, user, medians)
            await _favourites_news(bot, conn, user)
        except TelegramForbiddenError:
            store.set_user(conn, user["chat_id"], state="blocked")
            store.log_event(conn, user["chat_id"], "blocked")
        except TelegramRetryAfter as exc:
            log.warning("telegram asks to wait %s s", exc.retry_after)
            await asyncio.sleep(exc.retry_after)
        except Exception:
            log.exception("delivery to a user failed")
    if total:
        log.info("sent %d cards", total)
    return total


def since(days):
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
