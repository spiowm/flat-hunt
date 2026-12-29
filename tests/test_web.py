"""The API behind the web app: who is let in, and what the page receives."""
import asyncio
import gzip
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from flathunt import geo, pipeline, store, web
from flathunt.bot import delivery

from .conftest import base_ad, put

FILTERS = {"rooms": [1, 2], "price_min": 8000, "price_max": 15000, "household": "solo", "quality": "all"}


def signed(token="42:TEST", age=0, uid=1001):
    data = {"auth_date": str(int(time.time()) - age), "user": json.dumps({"id": uid, "first_name": "Оля"})}
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    return "tma " + urlencode(data | {"hash": hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()})


@pytest.fixture()
def ask(conn, cfg, monkeypatch):
    """Send requests one after another: ask(("GET", "/api/me"), ...) -> [(status, body), ...]"""
    async def alive(ad_id, cfg, prefs):
        return True

    monkeypatch.setattr(delivery, "verify", alive)

    def run(*requests, auth=None):
        async def go():
            out = []
            async with TestClient(TestServer(web.build(conn, cfg))) as client:
                for method, path, *body in requests:
                    r = await client.request(method, path, json=body[0] if body else None,
                                             headers={"Authorization": auth or signed()})
                    out.append((r.status, await r.json()))
            return out
        return asyncio.run(go())
    return run


@pytest.mark.parametrize("auth", ["", "tma ", "tma user=1&hash=2", signed("43:OTHER"), signed(age=25 * 3600)])
def test_only_a_fresh_signature_of_this_bot_is_accepted(ask, conn, auth):
    assert ask(("GET", "/api/me"), auth=auth or "none")[0][0] == 401
    assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == 0


def test_filters_are_counted_before_they_are_saved(ask, conn):
    put(conn, id="olx:1", price=10000)
    put(conn, id="olx:2", price=14000, rooms=2)
    put(conn, id="olx:3", price=30000)
    me, count, me_after, saved, last = ask(
        ("GET", "/api/me"), ("POST", "/api/count", FILTERS), ("GET", "/api/me"),
        ("POST", "/api/prefs", FILTERS), ("GET", "/api/me"))
    assert me[1]["ready"] is False
    assert count[1] == {"count": 2}
    assert me_after[1]["ready"] is False, "counting must not save anything"
    assert saved == (200, {"count": 2})
    assert last[1]["ready"] and last[1]["state"] == "active"


@pytest.mark.parametrize("broken", [
    {"rooms": [9]}, {"rooms": "1"}, {"price_max": -5}, {"price_max": "багато"}, {"household": "cult"},
    {"districts": ["<script>"]}, {"place_lat": 0, "place_lon": 0}, {"price_max": None}, {"rooms": []},
    {"quality": []},
])
def test_filters_out_of_range_are_refused(ask, conn, broken):
    assert ask(("POST", "/api/prefs", FILTERS | broken))[0][0] == 400


def test_list_views_reactions_and_the_hidden_tab(ask, conn):
    for i in range(25):
        put(conn, id=f"olx:{i}", price=9000 + i * 100, url=f"https://x/{i}")
    _, first, second, _, new, _, hidden, visible, _, liked = ask(
        ("POST", "/api/prefs", FILTERS),
        ("GET", "/api/ads?sort=cheap"), ("GET", "/api/ads?sort=cheap&offset=20"),
        ("GET", "/api/ads/olx:0"), ("GET", "/api/ads?tab=new"),
        ("POST", "/api/ads/olx:1/react", {"kind": "hide"}), ("GET", "/api/ads?tab=hidden"),
        ("GET", "/api/ads"), ("POST", "/api/ads/olx:2/react", {"kind": "like"}), ("GET", "/api/ads?tab=saved"))
    assert first[1]["total"] == 25 and len(first[1]["items"]) == 20 and len(second[1]["items"]) == 5
    assert [ad["price"] for ad in first[1]["items"][:2]] == [9000, 9100]
    assert new[1]["total"] == 24, "an opened listing is no longer new"
    assert [ad["id"] for ad in hidden[1]["items"]] == ["olx:1"]
    assert visible[1]["total"] == 24
    assert [ad["id"] for ad in liked[1]["items"]] == ["olx:2"]


def test_fresh_ones_come_in_the_order_of_time_whatever_the_format(ask, conn):
    for i, posted in enumerate(("2026-12-27T09:00:00+02:00", "2026-12-27 16:00:00", "2026-12-27T12:00:00",
                                "2026-12-26T23:30:00+00:00", "0000-00-00 00:00:00")):
        put(conn, id=f"olx:{i}", ext_id=str(i), url=f"https://x/{i}", created_time=posted)
    conn.execute("UPDATE ads SET first_seen = '2026-12-20T00:00:00+00:00'")
    _, fresh = ask(("POST", "/api/prefs", FILTERS), ("GET", "/api/ads?sort=fresh"))
    assert [ad["id"] for ad in fresh[1]["items"]] == ["olx:1", "olx:2", "olx:0", "olx:3", "olx:4"]


def test_button_promises_as_many_flats_as_the_list_shows(ask, conn):
    for i, street in enumerate(("Зелена", "Наукова", "Стрийська")):
        put(conn, id=f"olx:{i}", ext_id=str(i), url=f"https://x/{i}", street=street, photo_url=None)
    ask(("POST", "/api/prefs", FILTERS), ("POST", "/api/ads/olx:0/react", {"kind": "hide"}),
        ("POST", "/api/ads/olx:1/react", {"kind": "scam"}))
    counted, listed, hidden = ask(("POST", "/api/count", FILTERS), ("GET", "/api/ads"), ("GET", "/api/ads?tab=hidden"))
    assert counted[1]["count"] == listed[1]["total"] == 1
    assert hidden[1]["total"] == 2, "a mistaken report can be taken back"


def test_saved_flat_that_became_suspicious_says_so(ask, conn):
    put(conn, id="olx:1")
    ask(("POST", "/api/prefs", FILTERS), ("POST", "/api/ads/olx:1/react", {"kind": "like"}))
    conn.execute("UPDATE ads SET risk_level = 'high', risk_flags = 'акаунту 2 дн.'")
    saved = ask(("GET", "/api/ads?tab=saved"))[0][1]["items"][0]
    assert (saved["risk_title"], saved["risk"]) == ("Схоже на шахрайство", "акаунту 2 дн.")


def test_listing_page_is_honest_about_the_address(ask, conn):
    put(conn, id="olx:1", street="Зелена, 5", street_conf="вул+буд", lat=49.8355, lon=24.0149,
        photo_urls=["https://x/1.jpg", "https://x/2.jpg"], photos=2, url="https://x/1")
    put(conn, id="olx:2", district="Галицький", street_conf="район", lat=49.84, lon=24.03, url="https://x/2")
    _, exact, vague, gone = ask(("POST", "/api/prefs", FILTERS), ("GET", "/api/ads/olx:1"),
                                ("GET", "/api/ads/olx:2"), ("GET", "/api/ads/olx:404"))
    assert exact[1]["precision"] == "house" and len(exact[1]["photos"]) == 2
    assert vague[1]["precision"] == "district" and vague[1]["photos"] == []
    assert gone[0] == 404


def test_silent_site_does_not_keep_the_listing_from_a_person(ask, conn, monkeypatch):
    async def hangs(ad_id, cfg, prefs):
        await asyncio.sleep(60)

    async def breaks(ad_id, cfg, prefs):
        raise OSError("disk")

    monkeypatch.setattr(web, "PATIENCE", 0.05)
    put(conn, id="olx:1", description="Дві кімнати")
    for site in (hangs, breaks):
        monkeypatch.setattr(delivery, "verify", site)
        status, page = ask(("GET", "/api/ads/olx:1"))[0]
        assert (status, page["description"], page["gone"]) == (200, "Дві кімнати", False), site.__name__


def test_site_is_not_asked_twice_in_a_row_nor_too_often(ask, conn, monkeypatch):
    asked = []

    async def verify(ad_id, cfg, prefs):
        asked.append(ad_id)
        return True

    monkeypatch.setattr(delivery, "verify", verify)
    for i in range(40):
        put(conn, id=f"olx:{i}", ext_id=str(i), url=f"https://x/{i}")
    ask(("GET", "/api/ads/olx:0"), ("GET", "/api/ads/olx:0"), ("POST", "/api/ads/olx:0/react", {"kind": "rented"}))
    assert asked == ["olx:0"]
    asked.clear()
    assert {status for status, _ in ask(*(("GET", f"/api/ads/olx:{i}") for i in range(40)))} == {200}
    assert len(asked) == web.CHECKS_PER_MINUTE


def test_listing_taken_down_stays_so_on_its_page(ask, conn):
    put(conn, id="olx:1")
    ask(("POST", "/api/prefs", FILTERS), ("POST", "/api/ads/olx:1/react", {"kind": "like"}))
    conn.execute("UPDATE ads SET misses = 2")
    saved, page = ask(("GET", "/api/ads?tab=saved"), ("GET", "/api/ads/olx:1"))
    assert saved[1]["items"][0]["gone"] and page[1]["gone"], "the page used to say the opposite of the list"


def test_unknown_reaction_and_unknown_place(ask, conn, monkeypatch):
    monkeypatch.setattr(geo, "find_place", lambda q, cfg: None)
    put(conn, id="olx:1")
    reaction, place = ask(("POST", "/api/ads/olx:1/react", {"kind": "explode"}), ("GET", "/api/place?q=ніде"))
    assert reaction[0] == 400 and place[0] == 404
    assert store.reactions(conn, 1001) == {}


def test_silent_geocoder_is_not_an_unknown_address(ask, conn, monkeypatch):
    def silent(q, cfg):
        raise geo.Unavailable("Timeout")

    monkeypatch.setattr(geo, "find_place", silent)
    assert ask(("GET", "/api/place?q=Наукова, 7"))[0] == (503, {"error": "unavailable"})


def test_one_person_cannot_take_the_service_from_the_others(ask, monkeypatch):
    looked = []
    monkeypatch.setattr(geo, "find_place", lambda q, cfg: looked.append(q))
    places = ask(*[("GET", "/api/place?q=Наукова")] * 12)
    assert [status for status, _ in places] == [404] * 10 + [429] * 2 and len(looked) == 10

    monkeypatch.setattr(web, "REQUESTS_PER_MINUTE", 3)
    mine = ask(*[("GET", "/api/me")] * 4)
    assert [status for status, _ in mine] == [200] * 3 + [429]


def test_limit_of_one_person_does_not_touch_another(conn, cfg, monkeypatch):
    monkeypatch.setattr(web, "REQUESTS_PER_MINUTE", 1)

    async def go():
        async with TestClient(TestServer(web.build(conn, cfg))) as client:
            for uid, status in ((1001, 200), (1001, 429), (1002, 200)):
                r = await client.get("/api/me", headers={"Authorization": signed(uid=uid)})
                assert r.status == status, uid
    asyncio.run(go())


def test_medians_are_counted_once_and_not_in_every_request(ask, conn, monkeypatch):
    counted, market_now = [], delivery.market_now
    monkeypatch.setattr(delivery, "market_now", lambda conn: counted.append(1) or market_now(conn))
    for i in range(8):
        put(conn, id=f"olx:{i}", ext_id=str(i), url=f"https://x/{i}")
    me, _, page = ask(("GET", "/api/me"), ("GET", "/api/ads"), ("GET", "/api/ads/olx:1"))
    assert me[1]["medians"] == {"1": 10000} and page[1]["market"]["percent"] == 0
    assert len(counted) == 1


def test_health_notices_a_dead_collector(ask, conn):
    assert ask(("GET", "/health"))[0][0] == 503
    store.log_run(conn, "olx", 10, 1)
    assert ask(("GET", "/health"))[0][0] == 200
    conn.execute("UPDATE runs SET ts = '2026-01-01T00:00:00+00:00'")
    store.log_run(conn, "olx", 0, 0, note="error: 403")
    assert ask(("GET", "/health"))[0][0] == 503, "a crawl that brings nothing is not health"


def test_health_notices_that_new_listings_are_not_judged(ask, conn, cfg):
    store.log_run(conn, "olx", 10, 1)
    pipeline.save(conn, [base_ad()], cfg)
    assert ask(("GET", "/health"))[0][0] == 200, "a pass is still going on"
    conn.execute("UPDATE ads SET first_seen = '2026-01-01T00:00:00+00:00'")
    status, body = ask(("GET", "/health"))[0]
    assert (status, body["not_judged"]) == (503, 1)
    pipeline.judge(conn, cfg)
    assert ask(("GET", "/health"))[0][0] == 200


def test_page_and_its_files_are_never_served_from_an_old_cache(conn, cfg):
    async def go():
        async with TestClient(TestServer(web.build(conn, cfg))) as client:
            for path in ("/", "/static/app.js", "/static/app.css"):
                r = await client.get(path)
                assert (r.status, r.headers["Cache-Control"]) == (200, "no-cache"), path
    asyncio.run(go())


def test_long_answers_are_compressed_and_a_repeated_visit_stays_empty(conn, cfg):
    for i in range(5):
        put(conn, id=f"olx:{i}", ext_id=str(i), url=f"https://x/{i}")

    async def go():
        async with TestClient(TestServer(web.build(conn, cfg)), auto_decompress=False) as client:
            who = {"Authorization": signed()}
            await client.post("/api/prefs", json=FILTERS, headers=who)
            for asks, encoding in (({"Accept-Encoding": "gzip"}, "gzip"), ({"Accept-Encoding": "identity"}, None)):
                r = await client.get("/api/ads", headers=who | asks)
                body = await r.read()
                assert r.headers.get("Content-Encoding") == encoding
                assert json.loads(gzip.decompress(body) if encoding else body)["total"] == 5
            page = await client.get("/static/app.js", headers={"Accept-Encoding": "gzip"})
            assert page.headers["X-Content-Type-Options"] == "nosniff"
            seen = {"Accept-Encoding": "gzip", "If-None-Match": page.headers["ETag"]}
            for _ in range(2):           # stray bytes of the first answer would spoil the second
                again = await client.get("/static/app.js", headers=seen)
                assert (again.status, await again.read()) == (304, b"")
    asyncio.run(go())


def test_what_is_on_the_market_when_the_filters_are_saved_is_not_news(ask, conn, cfg):
    """Forty notifications in the first minute is how a bot gets muted."""
    def due():
        user = store.get_user(conn, 1001)
        return [ad["id"] for ad in delivery.fresh_for(conn, cfg, user, web.Prefs.loads(user["prefs"]))]

    put(conn, id="olx:1")
    put(conn, id="olx:3", rooms=3)
    ask(("POST", "/api/prefs", FILTERS))
    assert due() == []
    put(conn, id="olx:2", street="Наукова, 7")
    ask(("POST", "/api/prefs", FILTERS | {"rooms": [1, 3]}))
    assert due() == ["olx:2"], "a new size brings no old flats, and what was due stays"


def test_saving_the_filters_does_not_cancel_what_was_due(ask, conn, cfg):
    ask(("POST", "/api/prefs", FILTERS))
    put(conn, id="olx:1")
    ask(("POST", "/api/prefs", FILTERS | {"price_max": 16000}))
    prefs = web.Prefs.loads(store.get_user(conn, 1001)["prefs"])
    assert [ad["id"] for ad in delivery.fresh_for(conn, cfg, store.get_user(conn, 1001), prefs)] == ["olx:1"]


@pytest.mark.parametrize(("before", "due"), [("active", ["olx:1"]), ("paused", [])])
def test_only_a_real_end_of_the_pause_forgets_what_was_due(ask, conn, cfg, before, due):
    ask(("POST", "/api/prefs", FILTERS), ("POST", "/api/state", {"state": before}))
    put(conn, id="olx:1")
    assert ask(("POST", "/api/state", {"state": "active"}))[0] == (200, {"state": "active"})
    user = store.get_user(conn, 1001)
    assert [ad["id"] for ad in delivery.fresh_for(conn, cfg, user, web.Prefs.loads(user["prefs"]))] == due


@pytest.mark.parametrize(("body", "action"), [
    ({"state": "paused", "found": True}, "found_home"), ({"state": "paused"}, "pause"),
    ({"state": "active", "found": True}, "resume")])
def test_a_found_home_is_a_pause_that_is_counted_apart(ask, conn, body, action):
    ask(("POST", "/api/prefs", FILTERS), ("POST", "/api/state", body))
    assert store.get_user(conn, 1001)["state"] == body["state"]
    assert conn.execute("SELECT action FROM events ORDER BY rowid DESC").fetchone()["action"] == action


def post(conn, cfg, path, body, kind="application/json"):
    """Send bytes as they are, for the bodies that no client would make."""
    async def go():
        async with TestClient(TestServer(web.build(conn, cfg))) as client:
            r = await client.post(path, data=body, headers={"Authorization": signed(), "Content-Type": kind})
            return r.status, await r.json()
    return asyncio.run(go())


@pytest.mark.parametrize("path", ["/api/count", "/api/prefs", "/api/state", "/api/ads/olx:1/react"])
@pytest.mark.parametrize(("body", "kind"), [
    (b"[]", "application/json"), (b"5", "application/json"), (b"null", "application/json"),
    (b"", "application/json"), (b'{"a": "\xff"}', "application/json"), (b"[" * 60_000, "application/json"),
    (b"{}", "application/json; charset=nonsense"),
])
def test_body_that_is_not_an_object_is_a_bad_request(conn, cfg, path, body, kind):
    assert post(conn, cfg, path, body, kind) == (400, {"error": "bad request"})


def test_body_too_large_and_unknown_path_are_told_in_json(ask, conn, cfg):
    assert post(conn, cfg, "/api/count", b" " * 70_000)[0] == 413
    unknown, method = ask(("GET", "/api/nothing"), ("GET", "/api/prefs"))
    assert unknown == (404, {"error": "not found"}) and method[0] == 405


def test_failure_is_logged_and_told_in_json(ask, monkeypatch, caplog):
    monkeypatch.setattr(delivery, "matches", lambda *_: {}["bug"])
    assert ask(("GET", "/api/ads"))[0] == (500, {"error": "server"})
    assert "KeyError" in caplog.text, "a mistake of ours must not pass for a bad request"


def test_refused_save_does_not_lock_the_database(ask, conn, cfg):
    place = {"place_lat": 49.84, "place_lon": 24.03, "place_name": "\ud800"}
    assert post(conn, cfg, "/api/prefs", json.dumps(FILTERS | place).encode())[0] == 400
    assert not conn.in_transaction
    ask(("GET", "/health"))              # reads, which would pin an open transaction to this moment
    collector = store.connect()
    store.log_run(collector, "olx", 10, 1)
    collector.close()
    assert ask(("GET", "/api/me"))[0][0] == 200
