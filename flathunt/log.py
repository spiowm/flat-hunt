"""Logging setup: the console for `docker logs`, a rotating file for later.

This is the technical log. What people do in the bot goes to the `events`
table, where it can be counted.
"""
import logging
import logging.handlers
import os
from pathlib import Path

FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


class Discreet(logging.Formatter):
    """Leaves the secrets out of the log. Google names the key in its answer about
    a suspended one, and every address of the Telegram API has the token in it."""

    def format(self, record):
        text = super().format(record)
        for name in ("TELEGRAM_TOKEN", "GEMINI_API_KEY"):
            if secret := os.environ.get(name):
                text = text.replace(secret, "***")
        return text


def setup(directory=None):
    level = (os.environ.get("LOG_LEVEL") or "INFO").upper()
    handlers = [logging.StreamHandler()]
    if directory:
        Path(directory).mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            Path(directory) / "flat-hunt.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"))
    for handler in handlers:
        handler.setFormatter(Discreet(FORMAT))
    logging.basicConfig(level=level, handlers=handlers, force=True)
    # One line per handled update is noise next to the events table
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
