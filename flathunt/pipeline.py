"""One collection pass: from the sites to listings ready to be matched.

Everything here is about the flats and nothing about the people, with one
exception: the paid step, parsing descriptions, runs only for listings that
fit at least one active user.
"""
import logging
import time

from . import budget, dedup, dimria, geo, layout, llm, lun, market, match, olx, photo, relviv, risk, store
from .prefs import ROOMS, Prefs

log = logging.getLogger(__name__)

SOURCES = {"olx": olx, "lun": lun, "dimria": dimria, "relviv": relviv}
# Ledger entries, one per source: the last full crawl and the last reason to wait
DEEP, PAUSE = "deep", "pause"
REFUSED_HOURS = 0.5    # a site that answered nothing at all is left alone for a while
GEOCODER_PATIENCE = 3  # failures in a row after which the addresses wait for the next pass


def _known(conn):
    return {r["id"]: r for r in conn.execute(
        "SELECT id, street, street_conf, lat, lon FROM ads WHERE street IS NOT NULL")}


def save(conn, ads, cfg):
    """Store what a collector brought. Returns how many listings are new."""
    known, fresh = _known(conn), 0
    for ad in ads:
        # The collector knows only what the site returned. The address found by
        # the model lives in the database, and without it `locate` would fall
        # back to the district centre and write worse precision over better.
        # A source with its own coordinates knows the address better than us.
        if ad.get("coords_from_source") and not geo.in_lviv(ad["lat"], ad["lon"]):
            ad.update(lat=None, lon=None, coords_from_source=False)      # a seller's typo
        prev = known.get(ad["id"])
        if prev is not None and not ad.get("coords_from_source"):
            ad.update({f: prev[f] for f in ("street", "street_conf", "lat", "lon")
                       if prev[f] is not None})
        if ad.get("coords_from_source"):
            geo.locate(conn, ad, cfg)      # no requests: the point is already there
        store.record_price(conn, ad["id"], ad.get("price"))
        if store.upsert(conn, ad):
            # A crawl takes minutes, and until the end of it nobody has looked
            # whether this is a scam, a daily rent or a copy
            conn.execute("UPDATE ads SET unfit = 'not checked yet' WHERE id = ?", (ad["id"],))
            fresh += 1
        conn.commit()
    return fresh


def locate_pending(conn, cfg):
    """Find points for listings that came without one, the newest first.

    Geocoding is a request a second, and the first crawl brings over a thousand
    addresses. It is a separate step with a time budget, so that nobody waits
    for it: listings are in the database at once, the points catch up.
    """
    deadline = time.monotonic() + cfg["geo"]["seconds_per_pass"]
    rows = conn.execute(
        """SELECT id, title, description, district, street, street_kind, street_conf, lat, lon FROM ads
           WHERE lat IS NULL AND dup_of IS NULL AND unfit IS NULL AND ifnull(misses, 0) < ?
           ORDER BY created_time DESC""",
        (store.MISS_LIMIT,)).fetchall()
    done = failures = 0
    for row in rows:
        if time.monotonic() > deadline or failures >= GEOCODER_PATIENCE:
            log.info("geocoding: %d addresses wait for the next pass", len(rows) - done)
            break
        try:
            ad = geo.locate(conn, dict(row), cfg)
        except geo.Unavailable as exc:
            # The point stays empty. The district centre written here used to be final
            log.warning("geocoder failed: %s", exc)
            failures += 1
            continue
        failures = 0
        conn.execute("UPDATE ads SET street = ?, street_conf = ?, lat = ?, lon = ? WHERE id = ?",
                     (ad["street"], ad["street_conf"], ad["lat"], ad["lon"], ad["id"]))
        conn.commit()
        done += 1
    return done


def crawl(conn, cfg, only=None):
    """Ask every source. One failing source never stops the others."""
    for name, source in SOURCES.items():
        options = cfg["sources"].get(name) or {}
        if (only and name not in only) or not options.get("enabled", True):
            continue
        if not budget.due(conn, f"{PAUSE}:{name}", options.get("every_hours", REFUSED_HOURS)):
            continue
        deep = options.get("deep", True) and budget.due(
            conn, f"{DEEP}:{name}", cfg["collector"]["deep_every_hours"])
        failed = 0
        # A site without a list of rooms has nothing to answer about them
        lists = ROOMS if getattr(source, "HAS_ROOMS", False) else ROOMS[1:]
        for rooms in lists:
            started = time.monotonic()
            try:
                found = source.collect(rooms, cfg, conn, deep=deep)
                fresh = save(conn, found.ads, cfg)
                # Absence proves something only after the whole list has been read.
                # A shallow pass sees the first pages and would mark the rest as gone.
                if found.complete and store.shrunk(conn, name, rooms, len(found.ads)):
                    log.warning("%s/%s: only %d listings, not counted as the whole list", name, rooms, len(found.ads))
                    found.complete = False
                gone = 0
                if found.complete:
                    gone = store.mark_missing(conn, name, rooms, found.live)
                else:
                    store.mark_seen(conn, name, found.live)
                conn.commit()
                store.log_run(conn, name, len(found.ads), fresh, time.monotonic() - started,
                              f"rooms={rooms}{' full' if found.complete else ''}")
                log.info("%s/%s: %d fetched, %d new, %d gone%s", name, rooms, len(found.ads),
                         fresh, gone, " (full)" if found.complete else "")
            except Exception as exc:
                failed += 1
                conn.rollback()
                log.exception("%s/%s failed", name, rooms)
                store.log_run(conn, name, 0, 0, time.monotonic() - started,
                              f"rooms={rooms} error: {type(exc).__name__}: {str(exc)[:200]}")
        if options.get("keep_days"):
            store.forget_unseen(conn, name, options["keep_days"])
        refused = failed == len(lists)
        if deep and not refused:
            budget.charge(conn, f"{DEEP}:{name}")
        if refused or "every_hours" in options:
            budget.charge(conn, f"{PAUSE}:{name}")


def name_districts(conn):
    """Give a district to listings whose site did not name one."""
    precise = "lat IS NOT NULL AND street_conf IN ('вул+буд', 'модель+буд', 'вул')"
    points = [tuple(r) for r in conn.execute(
        f"SELECT lat, lon, district FROM ads WHERE district IS NOT NULL AND {precise}")]
    for row in conn.execute(f"SELECT id, lat, lon FROM ads WHERE district IS NULL AND {precise}").fetchall():
        conn.execute("UPDATE ads SET district = ? WHERE id = ?",
                     (geo.nearest_district(row["lat"], row["lon"], points), row["id"]))
    conn.commit()


def share_accounts(conn):
    """Tell LUN copies of OLX listings what only the original knows: who posted
    it, when, and that it has been taken down.

    LUN does not give the seller's account, so a copy of a listing hidden for
    its two-day-old account was shown as an ordinary flat: 126 copies walked
    around the main fraud check this way. It also dates a listing by the day it
    met it, and thirty agency listings bumped for years came back as new ones.
    """
    originals = {store.norm_url(r["url"]): r for r in conn.execute(
        "SELECT url, user_id, user_created, created_time, misses FROM ads WHERE id LIKE 'olx:%'")}
    for row in conn.execute("SELECT id, url FROM ads WHERE source = 'olx.ua'").fetchall():
        original = originals.get(store.norm_url(row["url"]))
        if not original:
            continue
        conn.execute(
            """UPDATE ads SET user_id = ifnull(?, user_id), user_created = ifnull(?, user_created),
                              created_time = ifnull(?, created_time) WHERE id = ?""",
            (original["user_id"], original["user_created"], original["created_time"], row["id"]))
        if (original["misses"] or 0) >= store.MISS_LIMIT:
            store.mark_gone(conn, row["id"])       # for good, or LUN brings it back with every crawl
    conn.commit()


def judge(conn, cfg):
    """Recompute everything derived: unfit, layout, risk, duplicates, market signals.

    Always over the whole live set and always after enrichment. The order
    matters: listing age, model data and photo hashes appear only after the
    listing was first saved.
    """
    with store.draft(conn) as work:
        _judge(work, cfg)


def _judge(conn, cfg):
    share_accounts(conn)                   # first: the date decides how long it has been listed
    store.refresh_market_signals(conn)
    name_districts(conn)
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM ads WHERE ifnull(misses, 0) < ?", (store.MISS_LIMIT,))]
    per_m2 = market.survey(rows).per_m2
    for ad in rows:
        marks = risk.flags(ad, per_m2.get((min(ad["rooms"] or 0, 4), None)))
        conn.execute(
            "UPDATE ads SET unfit = ?, layout_status = ?, risk_flags = ?, risk_level = ? WHERE id = ?",
            (match.unfit(ad, cfg), layout.status(ad, cfg), "; ".join(marks) or None,
             risk.level(marks), ad["id"]))
    conn.commit()
    newcomers = risk.corpus_flags(conn)
    risk.reported(conn)
    dups, stolen = dedup.sweep(conn)
    log.info("judged %d: %d duplicates, %d with someone else's photos, %d from fresh accounts",
             len(rows), dups, stolen, newcomers)


def _worth_parsing(conn, cfg):
    """Unparsed listings that fit somebody, best first."""
    people = [Prefs.loads(u["prefs"]) for u in store.active_users(conn)]
    pending = [dict(r) for r in store.live_ads(conn) if not r["llm_done"]]
    best = {}
    for prefs in people:
        for ad in match.rank(pending, prefs, cfg):
            best[ad["id"]] = max(best.get(ad["id"], 0), ad["score"])
    return sorted(best, key=best.get, reverse=True)


def enrich(conn, cfg):
    """Parse descriptions with the model, within the daily allowance."""
    if not llm.enabled(cfg):
        return 0
    left = budget.left_today(conn, llm.SERVICE, cfg["llm"]["daily_cap"])
    wanted = _worth_parsing(conn, cfg)
    todo = wanted[:min(left, cfg["llm"]["per_pass"])]
    if len(todo) < len(wanted):
        log.info("model: %d descriptions wait for the next pass", len(wanted) - len(todo))
    if not todo:
        return 0
    budget.charge(conn, llm.SERVICE, len(todo))
    done = llm.enrich(conn, cfg, todo)

    locate_pending(conn, cfg)              # the model may have found addresses
    log.info("model: %d descriptions parsed", done)
    return done


def run(conn, cfg, only=None):
    """The whole pass."""
    started = time.monotonic()
    crawl(conn, cfg, only)
    judge(conn, cfg)                       # first, so that copies are not geocoded
    photo.fill_missing(conn, limit=cfg["collector"]["photo_hashes_per_pass"])
    locate_pending(conn, cfg)
    judge(conn, cfg)
    if enrich(conn, cfg):
        judge(conn, cfg)
    store.forget_gone(conn)
    store.prune_events(conn)
    budget.prune(conn)
    log.info("pass finished in %.0f s", time.monotonic() - started)
