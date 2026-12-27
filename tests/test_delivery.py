"""Nothing due is lost and nothing comes twice, whatever breaks on the way."""
# ruff: noqa: F811
import asyncio
from datetime import datetime

import pytest
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage

from flathunt import store
from flathunt.bot import delivery
from flathunt.prefs import DAILY

from .test_bot import env, flats, ready  # noqa: F401

EVENING = datetime(2026, 12, 28, 19, 5, tzinfo=delivery.KYIV)


@pytest.fixture()
def evening(monkeypatch):
    """Five past seven, for the digest and for the note that it has been sent."""
    clock = type("Clock", (datetime,), {"now": classmethod(lambda cls, tz=None: EVENING.astimezone(tz))})
    monkeypatch.setattr(delivery, "datetime", clock)
    monkeypatch.setattr(store, "now", lambda: "2026-12-28T17:05:00+00:00")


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
def test_a_digest_that_broke_off_is_continued(env, conn, cfg, evening, error, cards):
    """The day used to be ticked off first, and the rest of the digest was gone till tomorrow."""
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
