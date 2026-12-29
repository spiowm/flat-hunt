"""Command line: `flat-hunt run` is the service, the rest is for a look inside."""
import argparse
import asyncio
import logging
import os
import re

from . import log, pipeline, settings, stats, store


def cmd_run(args):
    cfg = settings.load()
    if not cfg["bot"]["token"]:
        raise SystemExit("TELEGRAM_TOKEN is not set, see .env.example")
    if not cfg["bot"]["webapp_url"]:           # the filters are set nowhere else
        raise SystemExit("WEBAPP_URL is not set, see .env.example")
    from .bot import app
    asyncio.run(app.serve(cfg, collect=not args.no_collect))


def cmd_collect(args):
    """One pass without sending anything."""
    cfg = settings.load()
    if args.no_llm:
        cfg["llm"]["gemini_key"] = ""
    pipeline.run(store.connect(), cfg, only=args.only)


def cmd_stats(_):
    print(re.sub(r"</?b>", "", stats.report(store.connect())))


def main():
    ap = argparse.ArgumentParser(prog="flat-hunt")
    sub = ap.add_subparsers(required=True)

    run = sub.add_parser("run", help="the bot, the web app and the collector together")
    run.add_argument("--no-collect", action="store_true", help="only answer people, do not visit the sites")
    run.set_defaults(func=cmd_run)

    collect = sub.add_parser("collect", help="one collection pass, nothing is sent")
    collect.add_argument("--only", nargs="+", choices=list(pipeline.SOURCES), help="only these sources")
    collect.add_argument("--no-llm", action="store_true", help="do not spend money on the model")
    collect.set_defaults(func=cmd_collect)

    sub.add_parser("stats", help="people, listings and sources in numbers").set_defaults(func=cmd_stats)

    args = ap.parse_args()
    settings.load_env()                    # LOG_DIR and LOG_LEVEL may be there
    log.setup(os.environ.get("LOG_DIR"))
    logging.captureWarnings(True)
    args.func(args)


if __name__ == "__main__":
    main()
