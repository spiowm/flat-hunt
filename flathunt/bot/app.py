"""Everything that runs together: the bot, the web app and the collector."""
import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import BotCommand, LinkPreviewOptions, MenuButtonWebApp, WebAppInfo
from aiohttp import web as aioweb

from .. import pipeline, store, web
from . import delivery, handlers, screens

log = logging.getLogger(__name__)

COMMANDS = {"find": "Підбірка під твої фільтри", "saved": "Обране", "settings": "Фільтри й сповіщення",
            "pause": "Поставити на паузу або увімкнути", "help": "Як це працює", "delete": "Видалити мої дані"}


RECONNECT = 10          # seconds between attempts to reach Telegram at the start


def make_bot(token):
    return Bot(token, default=DefaultBotProperties(
        parse_mode=ParseMode.HTML, link_preview=LinkPreviewOptions(is_disabled=True)))


def make_dispatcher(conn, cfg):
    dp = Dispatcher()
    screens.app_url = cfg["bot"]["webapp_url"]
    people = handlers.People(conn, cfg)
    for kind in (dp.message, dp.callback_query, dp.my_chat_member):
        kind.outer_middleware(people)
    if handlers.router.parent_router is not None:        # tests build several dispatchers
        handlers.router._parent_router = None
    dp.include_router(handlers.router)
    return dp


def _collect(cfg):
    conn = store.connect()          # SQLite connections do not cross threads
    try:
        pipeline.run(conn, cfg)
    finally:
        conn.close()


async def collector(bot, conn, cfg):
    """Collect, deliver, sleep. A failed pass is logged and the next one runs as usual."""
    while True:
        started = asyncio.get_running_loop().time()
        try:
            await asyncio.to_thread(_collect, cfg)
        except Exception:
            log.exception("collection pass failed")
        try:
            await delivery.deliver(bot, conn, cfg)
        except Exception:
            log.exception("delivery failed")
        spent = asyncio.get_running_loop().time() - started
        await asyncio.sleep(max(60, cfg["collector"]["interval"] - spent))


async def introduce(bot, cfg):
    """The command list and the button next to the message field.

    A server may start before its network does, and the polling gives up when its
    first request fails, so this is also where Telegram is waited for.
    """
    url = cfg["bot"]["webapp_url"]
    while True:
        try:
            await bot.me()
            await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in COMMANDS.items()])
            if url:
                await bot.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(text="Пошук", web_app=WebAppInfo(url=url + "/")))
            return
        except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter) as exc:
            log.warning("telegram is out of reach, trying again: %s", exc)
            await asyncio.sleep(RECONNECT)


async def serve(cfg, collect=True):
    conn = store.connect()
    bot = make_bot(cfg["bot"]["token"])
    dp = make_dispatcher(conn, cfg)
    runner = aioweb.AppRunner(web.build(conn, cfg), access_log=None)
    await runner.setup()
    await aioweb.TCPSite(runner, cfg["bot"]["host"], cfg["bot"]["port"]).start()
    log.info("web app on http://%s:%s", cfg["bot"]["host"], cfg["bot"]["port"])
    background = asyncio.create_task(collector(bot, conn, cfg)) if collect else None
    try:
        await introduce(bot, cfg)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        if background:
            background.cancel()
        await runner.cleanup()
        conn.close()
