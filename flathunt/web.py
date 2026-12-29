"""The web app inside Telegram: a small JSON API and the static page.

Every request carries the `initData` string that Telegram signs with the bot
token, so there are no passwords or sessions of our own.
"""
import asyncio
import json
import logging
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web

from . import geo, market, store
from .bot import cards, delivery, handlers
from .match import EXACT, payers_of
from .prefs import DISTRICTS, Prefs

log = logging.getLogger(__name__)

PAGE = Path(__file__).parent / "webapp"
FRESH = timedelta(hours=24)          # a leaked initData must not work forever
PER_REQUEST = 20
STALE = timedelta(hours=1)
# One answer takes a tenth of a second of the only thread, and the bot waits meanwhile.
# The page itself stays far below this even when somebody plays with the filters
REQUESTS_PER_MINUTE = 120
PLACES_PER_MINUTE = 10               # each one stands in the queue to the public geocoders
# Opening a listing asks its site whether it is still there. The sites refuse those
# who ask too often, and the collector comes from the same address
CHECKS_PER_MINUTE = 30
CHECKED_FOR = 600                    # seconds an answer of the site is good for
PATIENCE = 5                         # seconds a person waits for that answer
# The pool of threads may be as small as five, and the static files need it too
THREADS = 3

# Public places most people measure their way to
PLACES = (("Львівська політехніка", 49.8355, 24.0149), ("ЛНУ ім. Франка", 49.8403, 24.0222),
          ("Площа Ринок", 49.8419, 24.0324), ("Залізничний вокзал", 49.8398, 23.9940))

CONN, CFG = web.AppKey("conn", object), web.AppKey("cfg", dict)
PACE, PRICES = web.AppKey("pace", dict), web.AppKey("prices", dict)
CHECKED, OUTSIDE = web.AppKey("checked", dict), web.AppKey("outside", asyncio.Semaphore)
USER, PREFS = web.RequestKey("user", object), web.RequestKey("prefs", Prefs)


def _hurries(app, key, limit):
    """Whether there were already `limit` requests with this key within a minute."""
    now, times = time.monotonic(), app[PACE].setdefault(key, deque())
    while times and now - times[0] > 60:
        times.popleft()
    if len(times) >= limit:
        return True
    times.append(now)
    return False


def _enter(request):
    """Find out who is asking. Returns a refusal, or None when the person may go on."""
    cfg, conn = request.app[CFG], request.app[CONN]
    scheme, _, raw = request.headers.get("Authorization", "").partition(" ")
    try:
        if scheme != "tma":
            raise ValueError("no init data")
        init = safe_parse_webapp_init_data(cfg["bot"]["token"], raw)
        if init.user is None or datetime.now(UTC) - init.auth_date > FRESH:
            raise ValueError("stale init data")
    except ValueError:
        return web.json_response({"error": "unauthorized"}, status=401)
    if _hurries(request.app, init.user.id, REQUESTS_PER_MINUTE):
        return web.json_response({"error": "too many"}, status=429)
    user = handlers.admit(conn, cfg, init.user)
    if user is None:
        return web.json_response({"error": "full"}, status=403)
    request[USER], request[PREFS] = user, Prefs.loads(user["prefs"])
    return None


@web.middleware
async def finish(request, handler):
    """What every answer has in common, whoever made it."""
    response = await handler(request)
    # The browser must not guess that a file is something else than it says
    response.headers["X-Content-Type-Options"] = "nosniff"
    # The flats of a wide filter are a megabyte for the map, and a tenth of that compressed.
    # Files are left alone: aiohttp adds stray bytes to a compressed 304, which break the
    # connection. It takes a ready `app.js.gz` instead, and the Dockerfile makes one
    if (isinstance(response, web.Response) and len(response.body or b"") > 1000
            and "gzip" in request.headers.get("Accept-Encoding", "")):
        response.headers["Vary"] = "Accept-Encoding"
        response.enable_compression(web.ContentCoding.gzip)
    return response


@web.middleware
async def guard(request, handler):
    """Check who is asking and turn failures into JSON."""
    if not request.path.startswith("/api/"):
        response = await handler(request)
        # Telegram keeps the page for long, and an old page breaks against a new API
        response.headers["Cache-Control"] = "no-cache"
        return response
    try:
        refusal = _enter(request)
        return refusal if refusal is not None else await handler(request)
    except web.HTTPException as exc:
        return web.json_response({"error": exc.reason.lower()}, status=exc.status)
    except ValueError as exc:
        log.info("bad request %r: %s", request.path, exc)
        status, error = 400, "bad request"
    except Exception:
        log.exception("%r failed", request.path)
        status, error = 500, "server"
    # The connection is shared with the bot. A write that failed halfway leaves a
    # transaction open, and after the next commit of the collector everybody gets
    # "database is locked" until a restart
    request.app[CONN].rollback()
    return web.json_response({"error": error}, status=status)


async def _body(request):
    """The JSON object sent by the page. Raises ValueError for anything else."""
    try:
        data = await request.json()
    except (LookupError, RecursionError) as exc:       # an unknown charset, brackets without end
        raise ValueError(type(exc).__name__) from exc
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


async def _filters(request):
    try:
        return Prefs.clean(await _body(request))
    except TypeError as exc:                           # a list in place of a word
        raise ValueError("filters") from exc


def _brief(ad, prefs, prices, reacted, viewed):
    """One listing as the page needs it. Wording comes from the same place as the chat card."""
    pro, con = cards.reasons(ad, prefs, prices)
    compared = market.versus(ad, prices)
    suspect = cards.RISK_TITLE.get(ad.get("risk_level")) if ad.get("risk_flags") else None
    exact = ad.get("street_conf") in EXACT
    return {
        "id": ad["id"], "url": ad["url"], "title": ad["title"],
        "price": ad["price"], "cost": ad["cost"], "payers": payers_of(ad, prefs),
        "rooms": ad["rooms"], "area": ad["area"], "floor": ad["floor"], "total_floors": ad["total_floors"],
        "address": ad["street"], "district": ad["district"],
        "lat": ad["lat"], "lon": ad["lon"],
        # house: the building itself, street: somewhere on it, district: only its centre
        "precision": "house" if exact else "district" if ad.get("street_conf") == "район" else "street",
        "walk": ad["walk"], "walk_exact": ad["walk_exact"],
        "owner": not ad["is_business"], "phone": cards.phone_pretty(ad["phone"]),
        "pro": pro, "con": con,
        "risk": ad["risk_flags"] if suspect else None, "risk_title": suspect,
        "market": dict(zip(("percent", "local", "usual"), compared, strict=True)) if compared else None,
        "photo": ad["photo_url"], "photos_count": ad["photos"] or 0,
        "posted": cards.posted(ad["days_listed"]),
        "sources": sorted({cards.SITES.get(s, s) for s in (ad["source_group"] or ad["source"]).split(",")}),
        "liked": reacted.get(ad["id"]) == "like", "viewed": ad["id"] in viewed,
        "gone": (ad["misses"] or 0) >= store.MISS_LIMIT,
    }


def _prices(app):
    """The medians, counted once a minute and not in every request: only a pass of the
    collector moves them, and the count reads the whole market."""
    kept, now = app[PRICES], time.monotonic()
    if not kept or now - kept["at"] > 60:
        kept |= {"at": now, "market": delivery.market_now(app[CONN])}
    return kept["market"]


def _posted(ad):
    """The time a listing was posted. Every site writes it in its own way, and sorted
    as text a listing of DIM.RIA stood below all the others of the same day."""
    for raw in (ad["created_time"], ad["first_seen"]):
        try:
            at = datetime.fromisoformat(raw or "")
        except ValueError:
            continue
        return at if at.tzinfo else at.replace(tzinfo=UTC)
    return datetime.min.replace(tzinfo=UTC)


def _shown(request, prefs):
    """What the list shows: everything that fits except what the person has hidden."""
    conn = request.app[CONN]
    reacted = store.reactions(conn, request[USER]["chat_id"])
    return [ad for ad in delivery.matches(conn, request.app[CFG], prefs) if reacted.get(ad["id"]) in (None, "like")]


async def me(request):
    conn, user, prefs = request.app[CONN], request[USER], request[PREFS]
    store.log_event(conn, user["chat_id"], "app_open")
    rent = _prices(request.app).rent
    return web.json_response({
        "prefs": json.loads(prefs.dumps()), "ready": prefs.ready, "state": user["state"],
        "saved": len(store.favourites(conn, user["chat_id"])),
        "districts": DISTRICTS,
        "places": [{"name": n, "lat": lat, "lon": lon} for n, lat, lon in PLACES],
        "medians": {str(rooms): price for (rooms, district), price in rent.items() if district is None},
    })


async def count(request):
    """How many flats fit filters that are not saved yet: the number on the button."""
    prefs = await _filters(request)
    return web.json_response({"count": len(_shown(request, prefs))})


def _shape(prefs):
    """Filters without anything personal: no place name and no coordinates."""
    return {"rooms": prefs.rooms, "price_max": prefs.price_max, "household": prefs.household,
            "has_place": prefs.has_place, "max_walk": prefs.max_walk}


async def save(request):
    conn, cfg, chat_id = request.app[CONN], request.app[CFG], request[USER]["chat_id"]
    prefs = await _filters(request)
    if not prefs.ready:
        raise ValueError("rooms and budget are required")
    store.save_prefs(conn, chat_id, prefs)
    was = request[USER]["state"]
    first = was == "new"
    if was in ("new", "blocked"):
        store.set_user(conn, chat_id, state="active")
    delivery.remember_backlog(conn, cfg, chat_id, prefs, request[PREFS] if was == "active" else None)
    found = len(_shown(request, prefs))
    store.log_event(conn, chat_id, "onboarded" if first else "filters", found=found, app=True,
                    **_shape(prefs))
    return web.json_response({"count": found})


async def ads(request):
    conn, cfg, chat_id, prefs = request.app[CONN], request.app[CFG], request[USER]["chat_id"], request[PREFS]
    tab, offset = request.query.get("tab", "all"), max(0, int(request.query.get("offset", 0)))
    reacted, viewed, prices = store.reactions(conn, chat_id), store.viewed_ids(conn, chat_id), _prices(request.app)
    if tab == "saved":
        found = [delivery.dress(conn, cfg, row, prefs) for row in store.favourites(conn, chat_id)]
    elif tab == "hidden":
        found = [delivery.dress(conn, cfg, store.get_ad(conn, ad_id), prefs)
                 for ad_id, kind in reacted.items() if kind != "like"]
    else:
        found = _shown(request, prefs)
        if tab == "new":
            found = [ad for ad in found if ad["id"] not in viewed]
    if request.query.get("sort") == "cheap":
        found.sort(key=lambda ad: ad["price"])
    elif request.query.get("sort") == "fresh":
        found.sort(key=_posted, reverse=True)
    # The map needs every point at once, the list is loaded as it is scrolled
    part = found if request.query.get("all") else found[offset:offset + PER_REQUEST]
    return web.json_response({"total": len(found),
                              "items": [_brief(ad, prefs, prices, reacted, viewed) for ad in part]})


def _due(checked, key):
    """Whether to ask the site now. `checked` remembers when each question was asked."""
    now = time.monotonic()
    for old in [k for k, at in checked.items() if now - at > CHECKED_FOR]:
        del checked[old]
    if key in checked or sum(now - at < 60 for at in checked.values()) >= CHECKS_PER_MINUTE:
        return False
    checked[key] = now
    return True


async def _alive(request, row):
    """False when the listing has been taken down. No answer in time counts as alive:
    everything there is to show is in the database already."""
    app, prefs = request.app, request[PREFS]
    if (row["misses"] or 0) >= store.MISS_LIMIT:
        return False
    # The place is a part of the key, because the check also finds the way to it
    if app[OUTSIDE].locked() or not _due(app[CHECKED], (row["id"], prefs.place_lat, prefs.place_lon)):
        return True

    async def check():
        async with app[OUTSIDE]:
            try:
                return await delivery.verify(row["id"], app[CFG], prefs)
            except Exception:
                log.exception("check of %s failed", row["id"])
                return True

    task = asyncio.create_task(check())
    done, _ = await asyncio.wait({task}, timeout=PATIENCE)
    return task.result() if done else True


async def ad_page(request):
    conn, cfg, chat_id, prefs = request.app[CONN], request.app[CFG], request[USER]["chat_id"], request[PREFS]
    row = store.current(conn, request.match_info["id"])
    if row is None:
        return web.json_response({"error": "gone"}, status=404)
    ad_id = row["id"]
    alive = await _alive(request, row)
    row = store.get_ad(conn, ad_id)
    ad = delivery.dress(conn, cfg, row, prefs)
    store.mark_sent(conn, chat_id, [ad_id], "browse")
    store.log_event(conn, chat_id, "view", ad_id)
    full = _brief(ad, prefs, _prices(request.app), store.reactions(conn, chat_id), {ad_id})
    photos = json.loads(row["photo_urls"] or "[]") or ([row["photo_url"]] if row["photo_url"] else [])
    return web.json_response(full | {
        "gone": not alive, "description": row["description"], "photos": photos,
        "renovation": row["renovation"], "utilities": row["utilities"], "commission": row["commission"],
        "deposit": row["deposit"], "min_term": row["min_term"], "pets": row["pets"], "kids": row["kids"],
        "backup_power": row["backup_power"], "seller_age": cards.age_words(row["user_created"]),
        "route": cards.route_link(ad, prefs),
        "copies": [{"url": r["url"], "price": r["price"], "owner": not r["is_business"],
                    "site": cards.SITES.get(r["source"], r["source"]),
                    "warn": r["risk_level"] == "medium"} for r in store.copies(conn, ad_id)]})


async def react(request):
    conn, chat_id = request.app[CONN], request[USER]["chat_id"]
    row, kind = store.current(conn, request.match_info["id"]), (await _body(request)).get("kind")
    if kind not in (None, "like", "hide", "rented", "scam") or row is None:
        raise ValueError("reaction")
    ad_id = row["id"]
    store.react(conn, chat_id, ad_id, kind)
    store.log_event(conn, chat_id, kind or "unreact", ad_id, where="app")
    if kind == "rented":
        await _alive(request, row)
    return web.json_response({"ok": True})


async def place(request):
    if _hurries(request.app, ("place", request[USER]["chat_id"]), PLACES_PER_MINUTE):
        return web.json_response({"error": "too many"}, status=429)
    try:
        async with request.app[OUTSIDE]:
            found = await asyncio.to_thread(geo.find_place, request.query.get("q", ""), request.app[CFG])
    except geo.Unavailable:
        return web.json_response({"error": "unavailable"}, status=503)
    store.log_event(request.app[CONN], request[USER]["chat_id"], "place", how="app", found=bool(found))
    if not found:
        return web.json_response({"error": "not found"}, status=404)
    return web.json_response({"name": found[0], "lat": found[1], "lon": found[2]})


async def state(request):
    body = await _body(request)
    value, found = body.get("state"), body.get("found") is True
    if value not in ("active", "paused") or not request[PREFS].ready:
        raise ValueError("state")
    conn, chat_id = request.app[CONN], request[USER]["chat_id"]
    if value == "active" and request[USER]["state"] != "active":      # otherwise it cancels what is due
        delivery.remember_backlog(conn, request.app[CFG], chat_id, request[PREFS])
    store.set_user(conn, chat_id, state=value)
    store.log_event(conn, chat_id, "resume" if value == "active" else "found_home" if found else "pause", where="app")
    return web.json_response({"state": value})


async def index(_):
    return web.FileResponse(PAGE / "index.html")


async def health(request):
    """For the container: the collector must have brought something recently, and what it
    brought must have been judged. Until then a new listing is hidden from everybody."""
    conn, limit = request.app[CONN], (datetime.now(UTC) - STALE).isoformat(timespec="seconds")
    last = conn.execute("SELECT ts FROM runs WHERE fetched > 0 ORDER BY rowid DESC LIMIT 1").fetchone()
    stuck = conn.execute("""SELECT count(*) FROM ads WHERE unfit = 'not checked yet' AND first_seen < ?
                            AND ifnull(misses, 0) < ?""", (limit, store.MISS_LIMIT)).fetchone()[0]
    fine = last is not None and last["ts"] > limit and not stuck
    return web.json_response({"last_run": last and last["ts"], "not_judged": stuck}, status=200 if fine else 503)


def build(conn, cfg):
    app = web.Application(middlewares=[finish, guard], client_max_size=64 * 1024)
    app[CONN], app[CFG] = conn, cfg
    app[PACE], app[PRICES], app[CHECKED], app[OUTSIDE] = {}, {}, {}, asyncio.Semaphore(THREADS)
    app.add_routes([
        web.get("/", index), web.get("/health", health),
        web.get("/api/me", me), web.post("/api/count", count), web.post("/api/prefs", save),
        web.get("/api/ads", ads), web.get("/api/ads/{id}", ad_page), web.post("/api/ads/{id}/react", react),
        web.get("/api/place", place), web.post("/api/state", state),
        web.static("/static", PAGE),
    ])
    return app
