"""Logging setup: the console for `docker logs`, a rotating file for later.

This is the technical log. What people do in the bot goes to the `events`
table, where it can be counted.
"""
import logging
import logging.handlers
import os
from pathlib import Path

FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def setup(directory=None):
    level = (os.environ.get("LOG_LEVEL") or "INFO").upper()
    handlers = [logging.StreamHandler()]
    if directory:
        Path(directory).mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            Path(directory) / "flat-hunt.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"))
    logging.basicConfig(level=level, format=FORMAT, handlers=handlers, force=True)
    # One line per handled update is noise next to the events table
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
