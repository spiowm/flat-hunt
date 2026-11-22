"""flat-hunt: a flat search in Lviv near St. Anne's Church.

  python3 run.py collect          one pass: collect, score, send what is new
  python3 run.py collect --quiet  the same, without sending (for the first run)
  python3 run.py report           table of the best listings in the database
  python3 run.py report --all     including rejected ones
  python3 run.py stats            database overview
"""
import argparse
import os
import re
from datetime import datetime
from pathlib import Path

import yaml

from . import alive, budget, commands, dimria, geo, llm, lun, notify, olx, photo, score, store, sync

ROOT = Path(__file__).resolve().parent.parent


def _find(name, env_var):
    """Find a file: environment variable → current directory → project root."""
    override = os.environ.get(env_var)
    if override:
        return Path(override)
    here = Path.cwd() / name
    return here if here.exists() else ROOT / name


CONFIG = _find("config.yaml", "FLAT_HUNT_CONFIG")
ENV_FILE = _find(".env", "FLAT_HUNT_ENV")


def load_env():
    """Load .env into os.environ. The file is in .gitignore and never ends up in a chat."""
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _from_env(value):
    """`${VAR}` in config.yaml → the variable's value. An unset variable gives an empty
    string, not a literal `${VAR}` that would go into a request as a real chat_id."""
    value = os.path.expandvars(str(value or ""))
    return "" if "${" in value else value


def load_config():
    load_env()
    with open(CONFIG, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    # Personal data (chat_id, email) lives in .env; the yaml only references it
    cfg["geo"]["contact_email"] = _from_env(cfg["geo"].get("contact_email"))
    for who in cfg["notify"].get("recipients") or []:
        who["chat_id"] = _from_env(who.get("chat_id"))
    # Secrets always come from the environment and override the yaml
    cfg["notify"]["telegram_token"] = os.environ.get("TELEGRAM_TOKEN", "")
    # Fallback recipient from .env if the list in config.yaml is empty
    fallback = os.environ.get("TELEGRAM_CHAT_ID", "")
    cfg["notify"]["telegram_chat_id"] = fallback
    if not cfg["notify"].get("recipients") and fallback:
        cfg["notify"]["recipients"] = [{"name": "основний", "chat_id": fallback}]
    cfg["llm"] = {
        "gemini_key": os.environ.get("GEMINI_API_KEY", ""),
        # gemini-3.7-flash is the newest Flash (13.08.2026); on tier 1 it is
        # 1K RPM / 2M TPM / 10K RPD, a large margin over the ~10 a day needed here
        "model": os.environ.get("GEMINI_MODEL", "gemini-3.7-flash"),
    }
    return cfg


def cmd_collect(args):
    cfg = load_config()
    conn = store.connect()

    mongo = sync.client()
    if mongo:
        got_ads, got_geo = sync.pull(conn, mongo)
        if got_ads or got_geo:
            print(f"mongo pull: {got_ads} sent-marks, {got_geo} geocache")
    elif sync.configured():
        # Silent degradation is the worst case here: the shared state drops
        # off, and the only sign is duplicate notifications
        print("WARNING: MONGODB_URI is set but mongo is unreachable — "
              "running without shared state")

    if not args.force:
        hour = datetime.now().astimezone().hour
        lo, hi = cfg["collector"]["active_hours"]
        if not (lo <= hour < hi):
            print(f"outside active hours {lo}:00-{hi}:00, skipping")
            return

    total_fetched = total_new = total_sent = 0

    batches = []
    for search in cfg["searches"]:
        try:
            batches.append((search["key"], olx.collect(search, cfg)))
        except Exception as exc:
            print(f"[{search['key']}] olx fetch failed: {exc}")
            store.log_run(conn, "olx", 0, 0, 0, f"{search['key']}: {exc}")

    # A full LUN crawl runs once an hour; only after it is the listing set
    # complete enough to judge disappearance.
    deep = datetime.now().astimezone().minute < 10
    try:
        # A full LUN crawl is fifty requests and three minutes, so it runs
        # once an hour. Other passes only need the first pages: new listings
        # appear at the top, and depth is needed only to avoid missing
        # something that has never been seen yet.
        found = lun.collect(cfg["searches"], cfg,
                            max_pages=25 if deep else 3,
                            delay=1.5 if deep else 1.0)
        if found:
            batches.append(("lun", found))
            print(f"[lun] fetched {len(found)}" + (" (deep)" if deep else ""))
    except Exception as exc:
        print(f"[lun] fetch failed: {exc}")
        store.log_run(conn, "lun", 0, 0, 0, str(exc))

    # DIM.RIA runs on its own clock: the free key allows only 1000
    # requests a month, and the collector wakes every ten minutes.
    ria_cfg = cfg.get("dimria") or {}
    ria_live = {}
    if ria_cfg.get("enabled", True) and budget.due(conn, dimria.SERVICE,
                                                   ria_cfg.get("every_hours", 6)):
        try:
            ria, ria_live = dimria.collect(cfg["searches"], cfg, conn)
            if ria:
                batches.append(("dimria", ria))
            spent_month, _ = budget.remaining(
                conn, dimria.SERVICE,
                ria_cfg.get("monthly_cap", 900), ria_cfg.get("hourly_cap", 25))
            print(f"[dimria] fetched {len(ria)}, quota left this month {spent_month}")
        except Exception as exc:
            print(f"[dimria] fetch failed: {exc}")
            store.log_run(conn, "dimria", 0, 0, 0, str(exc))

    for label, ads in batches:

        ppm = [a["price"] / a["area"] for a in ads if a.get("price") and a.get("area")]
        ppm.sort()
        median_ppm = ppm[len(ppm) // 2] if ppm else None

        new_here = 0
        known = {r["id"]: r for r in conn.execute(
            "SELECT id, street, street_conf, lat, lon, dist_km, walk_min, walk_km FROM ads"
        ).fetchall()}

        for ad in ads:
            # The collector only knows what OLX returned. It does not know the
            # address found by the model or the computed distance, and without
            # them locate falls back to the district centre and writes worse
            # precision over better. So what is already known is filled in first.
            prev = known.get(ad["id"])
            # But a source with its own coordinates must not get the stored
            # values: it knows the address better, and with this overwrite a
            # corrected point would never reach rows that already exist.
            if ad.get("coords_from_source"):
                prev = None
            if prev is not None and prev["street"]:
                for field in ("street", "street_conf", "lat", "lon", "dist_km", "walk_min", "walk_km"):
                    if prev[field] is not None:
                        ad.setdefault(field, prev[field])
                        ad[field] = prev[field]

            geo.locate(conn, ad, cfg)
            score.evaluate(ad, cfg, median_ppm)
            prev = store.record_price(conn, ad["id"], ad.get("price"))
            if prev:
                ad["price_prev"] = prev
                ad["price_drop"] = prev - (ad.get("price") or prev)
            if store.upsert(conn, ad):
                new_here += 1
        conn.commit()

        # Listings missing from the results for two passes are treated as
        # removed. Only for configs that were collected successfully:
        # otherwise a network failure would mark everything as gone.
        # LUN needs the disappearance check too, but each collector is
        # responsible only for its own sources
        if label == "lun":
            # Only after a full crawl. A shallow pass sees three pages out of
            # a hundred listings and would mark the rest as gone: two such
            # passes are enough to hide most of LUN from delivery between
            # the hourly deep crawls.
            # And it must be counted per config: the LUN batch mixes both,
            # and previously only the first one was taken.
            if deep and ads:
                by_key = {}
                for ad in ads:
                    by_key.setdefault(ad.get("search_key"), []).append(ad)
                for key, part in by_key.items():
                    gone = store.mark_missing(conn, key, part)
                    if gone:
                        print(f"[lun/{key}] gone from source: {gone}")
                conn.commit()
        elif label != "dimria" and ads:
            gone = store.mark_missing(conn, label, ads)
            if gone:
                print(f"[{label}] gone from olx: {gone}")
            conn.commit()

        total_fetched += len(ads)
        total_new += new_here
        if label != "dimria":
            print(f"[{label}] fetched {len(ads)}, new {new_here}")

    # DIM.RIA is handled separately: details are fetched only for new
    # listings, so the batch is not the full result set and cannot be used
    # to mark listings as gone. The search, however, already returned the
    # full list of live ids, which shows disappearance for free.
    for search_key, live in ria_live.items():
        if not live:
            continue  # an empty response is a failure, not the whole result set vanishing
        gone = store.mark_missing(conn, search_key, live)
        if gone:
            print(f"[dimria] gone from dom.ria: {gone}")
        conn.commit()

    # Model parsing of descriptions: the street where the regex failed, plus
    # agent fee, utilities and restrictions, all of which live only in free text
    if llm.enabled(cfg):
        done, streets = llm.enrich_pending(conn, cfg, limit=args.llm_limit)
        if done:
            print(f"llm parsed {done}, streets found {streets}")
            for row in conn.execute(
                "SELECT * FROM ads WHERE llm_done = 1 AND rejected IS NULL"
            ).fetchall():
                ad = dict(row)
                score.evaluate(ad, cfg)
                conn.execute("UPDATE ads SET score=?, rejected=?, real_cost=? WHERE id=?",
                             (ad["score"], ad["rejected"], ad["real_cost"], ad["id"]))
            conn.commit()

    # Addresses found by the model are not geocoded yet: geo runs during
    # collection, and the model parses descriptions after it. Without this
    # step a listing with a model-found address stayed without walking
    # minutes forever.
    # Not only those with no coordinates at all: the district-centre
    # fallback also writes lat, and without this condition a precise address
    # found by the model would never be geocoded, the district would block
    # the street forever.
    pending_geo = conn.execute(
        """SELECT * FROM ads WHERE street IS NOT NULL
           AND (lat IS NULL OR ifnull(street_conf,'') = 'район')
           AND rejected IS NULL LIMIT 40"""
    ).fetchall()
    located = 0
    for row in pending_geo:
        ad = dict(row)
        ad["lat"] = ad["lon"] = ad["walk_min"] = None   # otherwise the old point would stay
        geo.locate(conn, ad, cfg)
        if ad.get("lat"):
            score.evaluate(ad, cfg)
            conn.execute(
                """UPDATE ads SET lat=?, lon=?, dist_km=?, walk_min=?, walk_km=?,
                       score=?, rejected=?, tier=? WHERE id=?""",
                (ad["lat"], ad["lon"], ad.get("dist_km"), ad.get("walk_min"),
                 ad.get("walk_km"), ad["score"], ad["rejected"], ad["tier"], row["id"]),
            )
            located += 1
    if located:
        conn.commit()
        print(f"geocoded llm addresses: {located}")

    photo.fill_missing(conn, limit=60)
    store.refresh_market_signals(conn)

    # Rescoring after all enrichment. The order matters: listing age, model
    # data and photo hashes appear only after the first scoring, so without
    # this pass the "listed for over a year" filter would never fire on a
    # new listing.
    rescored = 0
    for row in conn.execute("SELECT * FROM ads").fetchall():
        ad = dict(row)
        before = (ad["score"], ad["rejected"])
        score.evaluate(ad, cfg)
        if (ad["score"], ad["rejected"]) != before:
            conn.execute(
                "UPDATE ads SET score=?, rejected=?, tier=?, real_cost=? WHERE id=?",
                (ad["score"], ad["rejected"], ad["tier"], ad["real_cost"], ad["id"]),
            )
            rescored += 1
    conn.commit()
    if rescored:
        print(f"rescored after enrichment: {rescored}")

    from . import risk
    suspicious = risk.corpus_flags(conn)
    if suspicious:
        print(f"flagged fresh account with multiple ads: {suspicious}")

    by_url = store.sweep_by_url(conn)
    dups = store.sweep_duplicates(conn)
    conn.commit()
    photo_dups, stolen = photo.group_by_photo(conn)
    if dups or photo_dups or by_url:
        print(f"duplicates: {dups} by address, {by_url} by url, {photo_dups} by photo")
    if stolen:
        print(f"suspected stolen photos: {stolen}")

    # Here and not earlier: merging duplicates may have just given the
    # canonical listing better coordinates, and distance must be computed from them.
    stale = conn.execute(
        "SELECT id, lat, lon FROM ads WHERE lat IS NOT NULL AND dist_km IS NULL LIMIT 80"
    ).fetchall()
    for row in stale:
        dist = geo.haversine(cfg["anchor"]["lat"], cfg["anchor"]["lon"], row["lat"], row["lon"])
        walk = geo.walk_route(conn, row["lat"], row["lon"], cfg)
        conn.execute("UPDATE ads SET dist_km = ?, walk_min = ?, walk_km = ? WHERE id = ?",
                     (round(dist, 2), walk[0] if walk else None, walk[1] if walk else None, row["id"]))
    if stale:
        ids = ",".join("?" for _ in stale)
        for row in conn.execute(f"SELECT * FROM ads WHERE id IN ({ids})",
                                [r["id"] for r in stale]).fetchall():
            ad = dict(row)
            score.evaluate(ad, cfg)
            conn.execute("UPDATE ads SET score=?, rejected=?, tier=? WHERE id=?",
                         (ad["score"], ad["rejected"], ad["tier"], row["id"]))
        conn.commit()
        print(f"recomputed distance after merge: {len(stale)}")

    if args.seed:
        chats = [r["chat_id"] for r in recipients(cfg)]
        n = store.seed_notifications(conn, chats)
        conn.commit()
        print(f"backlog marked as seen: {n} marks for {len(chats)} recipient(s). "
              f"Only ads appearing from now on will be sent.")
        return

    if not args.quiet:
        total_sent = deliver(cfg, conn)

    store.log_run(conn, "olx", total_fetched, total_new, total_sent)
    conn.commit()

    if mongo:
        try:
            n_ads, n_geo = sync.push(conn, mongo)
            print(f"mongo push: {n_ads} ads, {n_geo} geocache")
        except Exception as exc:
            print(f"mongo unreachable, skipping sync: {exc}")

    print(f"total: fetched {total_fetched}, new {total_new}, sent {total_sent} "
          f"[{datetime.now().astimezone():%H:%M:%S}]")


def recipients(cfg):
    """Recipients from config.yaml. Empty chat_id entries are ignored."""
    return [r for r in (cfg["notify"].get("recipients") or []) if r.get("chat_id")]


def deliver(cfg, conn):
    """Send each recipient their own selection. Each has their own filters."""
    default_min = cfg["notify"]["min_score"]
    sent_total = 0
    for who in recipients(cfg):
        pending = store.pending_for(conn, who, default_min)
        if not pending:
            continue

        # LUN shows listings that the original source has already removed:
        # three dead links reached the user while the miss counter stayed
        # silent. So the link is checked before sending.
        pending, dead = alive.prune(conn, pending, store.mark_gone)
        if dead:
            print(f"[{who['name']}] dead links skipped: {dead}")
        if not pending:
            continue
        sent = 0
        for row in pending:
            ok, err = notify.send_ad(cfg, row, who["chat_id"])
            if not ok:
                print(f"[{who['name']}] send failed: {err}")
                break
            store.mark_sent(conn, row["id"], who["chat_id"])
            sent += 1
        conn.commit()
        sent_total += sent
        if sent:
            print(f"[{who['name']}] sent {sent}")
    return sent_total


def cmd_report(args):
    load_config()  # for .env: the database path may be set there
    conn = store.connect()
    where = "" if args.all else "WHERE rejected IS NULL AND dup_of IS NULL"
    rows = conn.execute(
        f"SELECT * FROM ads {where} ORDER BY score DESC, walk_min IS NULL, walk_min LIMIT ?",
        (args.limit,),
    ).fetchall()

    if not rows:
        print("empty — run first: flat-hunt collect --quiet --force")
        return

    header = (f"{'score':>5} {'min':>4} {'price':>7} {'real':>8} {'r':>1} {'m2':>4} "
              f"{'who':<7} {'src':<6} street")
    print(header)
    print("-" * len(header))
    for r in rows:
        who = "owner" if not r["is_business"] else "agency"
        walk = f"{r['walk_min']}" if r["walk_min"] else "?"
        real = r["real_cost"] or round((r["price"] or 0) / max(1, r["people"] or 1))
        where_txt = r["street"] or ((r["district"] or "") + " " + (r["title"] or ""))[:34]
        marks = []
        if r["risk_level"]:
            marks.append("risk:" + r["risk_level"])
        if r["commission"] == "немає":
            marks.append("no-fee")
        if r["price_drop"]:
            marks.append("price-drop")
        if r["rejected"]:
            marks.append("✗ " + r["rejected"])
        print(f"{r['score']:>4} {walk:>4} {r['price'] or 0:>7} {real:>8} {r['rooms'] or 0:>1} "
              f"{r['area'] or 0:>4.0f} {who:<7} {(r['source'] or '')[:6]:<6} "
              f"{where_txt[:32]:<32} {' '.join(marks)}")
    print(f"\ntotal rows: {len(rows)}")


def cmd_chatid(args):
    """Find the chat_id and append it to .env. Send the bot any message first."""
    import json
    import urllib.request

    cfg = load_config()
    token = cfg["notify"]["telegram_token"]
    if not token:
        print("TELEGRAM_TOKEN missing in .env")
        return

    with urllib.request.urlopen(
        f"https://api.telegram.org/bot{token}/getUpdates", timeout=20
    ) as resp:
        data = json.load(resp)

    chats = {}
    for upd in data.get("result", []):
        msg = upd.get("message") or upd.get("channel_post") or {}
        chat = msg.get("chat") or {}
        if chat.get("id"):
            chats[chat["id"]] = chat.get("username") or chat.get("first_name") or chat.get("title")

    if not chats:
        print("no updates. Open the bot in Telegram, press Start\n"
              "or send it any message, then run this command again.")
        return

    chat_id, who = next(iter(chats.items()))
    text = ENV_FILE.read_text(encoding="utf-8")
    if "TELEGRAM_CHAT_ID=" in text:
        text = re.sub(r"TELEGRAM_CHAT_ID=.*", f"TELEGRAM_CHAT_ID={chat_id}", text)
    else:
        text += f"\nTELEGRAM_CHAT_ID={chat_id}\n"
    ENV_FILE.write_text(text, encoding="utf-8")
    print(f"found chat_id {chat_id} ({who}) — written to .env")


def cmd_test(args):
    """Send the best listing from the database as a test card."""
    cfg = load_config()
    conn = store.connect()
    row = conn.execute(
        """SELECT * FROM ads WHERE rejected IS NULL AND dup_of IS NULL
           ORDER BY score DESC LIMIT 1"""
    ).fetchone()
    if row is None:
        print("database is empty")
        return
    for who in recipients(cfg):
        ok, err = notify.send_ad(cfg, row, who["chat_id"])
        print(f"[{who['name']}] " + ("sent" if ok else f"failed: {err}"))


def cmd_watch(args):
    """Endless loop for the container: collect at an interval and send what is new."""
    import threading
    import time

    window = "around the clock" if args.force else "active hours from config.yaml"
    print(f"watch: interval {args.interval}s, {window}", flush=True)

    cfg = load_config()
    if recipients(cfg):
        threading.Thread(target=commands.listen_forever, args=(cfg, recipients(cfg)),
                         daemon=True).start()
        print("buttons: listening in a separate thread", flush=True)
    while True:
        started = time.time()
        # Without a timestamp there is no way to tell why a listing arrived
        # in twenty minutes instead of ten: whether the pass ran long, or
        # OLX did not show it in the results right away
        print(f"\n--- pass {datetime.now().astimezone():%H:%M:%S} ---", flush=True)
        try:
            cmd_collect(argparse.Namespace(
                quiet=args.quiet, force=args.force, seed=False, llm_limit=args.llm_limit))
        except Exception as exc:  # the loop must not die because of one network error
            print(f"pass failed: {exc}", flush=True)
        sleep_for = max(60, args.interval - (time.time() - started))
        time.sleep(sleep_for)


def cmd_sync(args):
    """Manual two-way sync with Mongo."""
    load_config()
    conn = store.connect()
    cli = sync.client()
    if cli is None:
        print("mongo unreachable or MONGODB_URI not set")
        return
    got = sync.pull(conn, cli)
    put = sync.push(conn, cli)
    print(f"pulled: {got[0]} marks, {got[1]} geocache")
    print(f"pushed: {put[0]} ads, {put[1]} geocache")


def cmd_doctor(args):
    """Environment check: what works, what does not, and why."""
    cfg = load_config()
    print("=== Mongo ===")
    for line in sync.diagnose():
        print("  " + line)
    print("\n=== Telegram ===")
    token = cfg["notify"].get("telegram_token")
    print(f"  token set: {bool(token)}")
    print(f"  recipients: {len(recipients(cfg))}")
    print("\n=== Gemini ===")
    print(f"  key set: {bool(cfg['llm'].get('gemini_key'))} | model: {cfg['llm'].get('model')}")
    print("\n=== DIM.RIA ===")
    conn = store.connect()
    ria = cfg.get("dimria") or {}
    monthly, hourly = ria.get("monthly_cap", 900), ria.get("hourly_cap", 25)
    month_left, hour_left = budget.remaining(conn, dimria.SERVICE, monthly, hourly)
    used = budget.spent(conn, dimria.SERVICE, budget._month_start())
    last = budget.last_spend(conn, dimria.SERVICE)
    print(f"  key set: {bool(os.environ.get('RIA_API_KEY'))} | enabled: {ria.get('enabled', True)}")
    # Their free tier is 1000 a month and 30 an hour, and going over
    # blocks the key, so the caps leave a margin
    print(f"  quota: {used}/{monthly} used this month, {month_left} left "
          f"({hour_left} left this hour)")
    print(f"  last request: {last or 'never'} | interval: {ria.get('every_hours', 6)} h")
    print("\n=== Database ===")
    print(f"  file: {store.DB_PATH}")
    print(f"  ads: {conn.execute('SELECT count(*) FROM ads').fetchone()[0]}")


def cmd_stats(args):
    conn = store.connect()
    q = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
    print("ads in database:    ", q("SELECT count(*) FROM ads"))
    print("live candidates:    ", q("SELECT count(*) FROM ads WHERE rejected IS NULL AND dup_of IS NULL"))
    print("rejected:           ", q("SELECT count(*) FROM ads WHERE rejected IS NOT NULL"))
    print("duplicates:         ", q("SELECT count(*) FROM ads WHERE dup_of IS NOT NULL"))
    print("from owners:        ", q("SELECT count(*) FROM ads WHERE is_business = 0"))
    print("with street:        ", q("SELECT count(*) FROM ads WHERE street IS NOT NULL"))
    print("with coordinates:   ", q("SELECT count(*) FROM ads WHERE dist_km IS NOT NULL"))
    print("llm parsed:         ", q("SELECT count(*) FROM ads WHERE llm_done = 1"))
    print("listed 30+ days:    ", q("SELECT count(*) FROM ads WHERE days_listed >= 30"))
    conn2 = conn.execute("SELECT chat_id, count(*) n FROM notifications GROUP BY chat_id").fetchall()
    if conn2:
        print("sent:")
        for row in conn2:
            print(f"   {row['n']:>4}  chat {row['chat_id']}")
    else:
        print("sent:                nothing")
    print("\nrejection reasons:")
    for row in conn.execute(
        "SELECT rejected, count(*) n FROM ads WHERE rejected IS NOT NULL GROUP BY rejected ORDER BY n DESC LIMIT 12"
    ):
        print(f"  {row['n']:>3}  {row['rejected']}")


def main():
    ap = argparse.ArgumentParser(description="flat-hunt")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("collect")
    c.add_argument("--quiet", action="store_true", help="do not send to Telegram")
    c.add_argument("--force", action="store_true", help="ignore active hours")
    c.add_argument("--seed", action="store_true", help="mark existing listings as seen, send nothing")
    c.add_argument("--llm-limit", type=int, default=40, help="how many descriptions the model parses per pass")
    c.set_defaults(func=cmd_collect)

    r = sub.add_parser("report")
    r.add_argument("--all", action="store_true")
    r.add_argument("--limit", type=int, default=40)
    r.set_defaults(func=cmd_report)

    d = sub.add_parser("doctor", help="check the environment and connections")
    d.set_defaults(func=cmd_doctor)

    s = sub.add_parser("stats")
    s.set_defaults(func=cmd_stats)

    ci = sub.add_parser("chatid", help="find the chat_id and write it to .env")
    ci.set_defaults(func=cmd_chatid)

    t = sub.add_parser("test", help="send a test card to Telegram")
    t.set_defaults(func=cmd_test)

    sy = sub.add_parser("sync", help="sync state with MongoDB")
    sy.set_defaults(func=cmd_sync)

    w = sub.add_parser("watch", help="endless loop (for the container)")
    w.add_argument("--interval", type=int, default=600, help="seconds between passes")
    w.add_argument("--force", action="store_true", help="ignore active hours")
    w.add_argument("--quiet", action="store_true", help="collect, but do not send")
    w.add_argument("--llm-limit", type=int, default=40)
    w.set_defaults(func=cmd_watch)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
