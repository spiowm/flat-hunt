"""Answers of the sites: trimmed copies of the real ones of 27 December 2026."""
import json
import socket
import threading

import pytest
from curl_cffi import requests as http

from flathunt import alive, dimria, lun, net, olx


class Site:
    """Gives the prepared pages one after another. An exception among them is raised."""

    def __init__(self, *pages):
        self.pages, self.asked = list(pages), []

    def get(self, url, **_):
        self.asked.append(url)
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return Answer(page)


class Answer:
    status_code = 200

    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass

    def json(self):
        return self.text


def serve(monkeypatch, source, *pages):
    site = Site(*pages)
    monkeypatch.setattr(source.http, "Session", lambda **_: site)
    return site


def lun_card(ext_id=1, **over):
    return {"id": ext_id, "urlRaw": f"https://rieltor.ua/lvov/flats-rent/view/{ext_id}/", "price": 850,
            "currency": "usd", "roomCount": 1, "areaTotal": 45, "floor": 14, "floorCount": 23,
            "insertTime": "2026-12-27T18:40:21", "header": "В'ячеслава Чорновола просп., 69-А",
            "text": "Світла квартира", "site": {"displayName": "rieltor.ua"},
            "location": [24.018, 49.861], "images": []} | over


def lun_page(cards, total=1, rows=""):
    realties = json.dumps({"residentialComplexCards": [], "cards": cards, "totalGroupedCount": total},
                          ensure_ascii=False, separators=(",", ":"))
    payload = f'64:["$","div",null,{{}}]\n{rows}5:["$","$L65",null,{{"realties":{realties}}}]\n'
    return f"<html><script>self.__next_f.push([1,{json.dumps(payload, ensure_ascii=False)}])</script></html>"


def text_row(key, text):
    return f"{key}:T{len(text.encode()):x},{text}"


def test_lun_long_description_is_read_from_its_own_row():
    """28% of the descriptions were stored as "$66", so nothing was ever found in them."""
    first, second = "🏡 Квартира на вул. Новий Світ. " * 40, "Подобово!\n66:T5,не рядок " * 50
    page = lun_page([lun_card(1, text="$66"), lun_card(2, text="$67"), lun_card(3, text="$100 на місяць")],
                    rows=text_row("66", first) + text_row("67", second))
    assert [c["text"] for c in lun.parse_page(page)[0]] == [first, second, "$100 на місяць"]


def test_lun_bracket_in_a_description_does_not_lose_the_page():
    """Brackets used to be counted, so one smile emptied the page, like the end of the list."""
    cards, total = lun.parse_page(lun_page([lun_card(1, text="Чекаємо на вас :]"), lun_card(2)], 2))
    assert ([c["id"] for c in cards], total) == ([1, 2], 2)


def test_lun_is_read_until_its_own_total(cfg, monkeypatch):
    pages = [lun_page([lun_card(1), lun_card(2)], 3), lun_page([lun_card(2), lun_card(3)], 3)]
    site = serve(monkeypatch, lun, *pages)
    found = lun.collect(1, cfg, deep=True)
    assert found.live == ["lun:1", "lun:2", "lun:3"]
    assert found.complete
    assert site.asked == ["https://lun.ua/rent/lviv/flats-odnokimnatni",
                          "https://lun.ua/rent/lviv/flats-odnokimnatni?page=2"], "nothing is asked after the last page"


def test_lun_empty_page_in_the_middle_is_not_the_end(cfg, monkeypatch):
    """Two such crawls in a row would take down everything after that page."""
    serve(monkeypatch, lun, lun_page([lun_card(i) for i in range(24)], 30), lun_page([], 30))
    found = lun.collect(1, cfg, deep=True)
    assert len(found.ads) == 24
    assert not found.complete


def test_lun_page_without_the_list_is_an_error(cfg, monkeypatch):
    serve(monkeypatch, lun, "<html><title>Just a moment...</title></html>")
    with pytest.raises(RuntimeError):
        lun.collect(1, cfg)


def test_lun_rates_survive_a_silent_bank(monkeypatch):
    """A rate of 42 instead of 44.82 makes every flat priced in dollars 6% cheaper."""
    answers = [OSError("timeout"), [{"cc": "USD", "rate": 44.82}, {"cc": "EUR", "rate": 52.2927}], OSError("timeout")]
    card, clock, prices = {"price": 600, "currency": "usd"}, [0.0], []
    monkeypatch.setattr(lun, "_rates", {"uah": 1.0, "usd": 45.0, "eur": 52.0})
    monkeypatch.setattr(lun, "_rates_until", 0.0)
    monkeypatch.setattr(lun.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(lun.http, "get", Site(*answers).get)
    for hours in (1, 2, 20):
        clock[0] = hours * 3600.0
        prices.append(lun._price_uah(card))
    assert prices == [27000, 26892, 26892]
    assert lun._price_uah(card | {"currency": "pln"}) is None, "zlotys are not hryvnias"


# --------------------------------------------------------------------------
# DIM.RIA
# --------------------------------------------------------------------------

def ria_page(ids, total):
    items = [{"realty_id": i, "realty_type_id": 2, "rooms_count": 1, "price": 600, "currency_type": "$",
              "priceArr": {"1": "600", "2": "559", "3": "27 120"}, "total_square_meters": 45.3, "floor": 8,
              "floors_count": 10, "street_name_uk": "вул. Черкаська", "publishing_date": "2026-12-27 16:07:04",
              "beautiful_url": f"realty-orenda-{i}.html", "description_uk": "Дзвоніть :}"} for i in ids]
    state = {"catalog": {"realtyForCatalog": items, "realtyCountCatalog": total}, "route": {}}
    return f"<script>{dimria.STATE_KEY}{json.dumps(state, ensure_ascii=False)};(function(){{}}())</script>"


def test_dimria_is_read_to_the_end(cfg, monkeypatch):
    site = serve(monkeypatch, dimria, ria_page(range(20), 41), ria_page(range(20, 40), 41), ria_page([40], 41))
    found = dimria.collect(1, cfg, deep=True)
    assert len(found.ads) == 41 and found.complete
    assert site.asked[1:] == [dimria.CATALOG.format(rooms=1) + f"?page={n}" for n in (2, 3)]
    assert (found.ads[0]["price"], found.ads[0]["area"], found.ads[0]["floor"]) == (27120, 45.3, 8)


def test_dimria_empty_page_in_the_middle_is_not_the_end(cfg, monkeypatch):
    """Such a page says that the list has zero listings, and forty are more than zero."""
    serve(monkeypatch, dimria, ria_page(range(20), 50), ria_page(range(20, 40), 50), ria_page([], 0))
    found = dimria.collect(1, cfg, deep=True)
    assert len(found.ads) == 40
    assert not found.complete


@pytest.mark.parametrize("page", ["<html>captcha</html>", dimria.STATE_KEY + '{"catalog": {}}',
                                  dimria.STATE_KEY + '{"catalog": {"realty'])
def test_dimria_page_without_the_list_is_an_error(cfg, monkeypatch, page):
    serve(monkeypatch, dimria, page)
    with pytest.raises((RuntimeError, KeyError)):
        dimria.collect(1, cfg)


# --------------------------------------------------------------------------
# OLX
# --------------------------------------------------------------------------

def olx_ad(ext_id, price=20000):
    return {"id": ext_id, "url": f"https://www.olx.ua/{ext_id}", "title": "Квартира", "status": "active",
            "category": {"id": olx.FLATS_LONG_TERM}, "location": {"city": {"id": 176, "name": "Львів"}},
            "params": [{"key": "price", "value": {"value": price, "currency": "UAH", "converted_value": None}},
                       {"key": "number_of_rooms_string", "value": {"key": "odnokomnatnye"}}]}


def test_olx_description_is_plain_text():
    raw = olx_ad(1) | {"description": "<p>Площа 45&nbsp;м&#178;<br />Ціна &lt;20 тис. &amp; комунальні</p>\r\n<p>&#128205; Центр</p>"}
    assert olx.normalize(raw)["description"] == "Площа 45 м²\nЦіна <20 тис. & комунальні\n📍 Центр"


class Olx:
    """The search as it is: fifty listings a page and nothing beyond the offset of a thousand."""

    def __init__(self, prices):
        self.ads, self.asked = [olx_ad(i, price) for i, price in enumerate(prices)], []

    def fetch(self, rooms, offset, low=None, high=None):
        self.asked.append((offset, low, high))
        assert offset <= olx.DEEPEST, "400"
        found = [ad for ad in self.ads if (low or 0) <= ad["params"][0]["value"]["value"] <= (high or 10**9)]
        return {"data": found[offset:offset + olx.PAGE], "metadata": {"visible_total_count": len(found)}}


@pytest.mark.parametrize("prices", [
    [10000 + i * 7 % 9000 for i in range(960)],
    [10000 + i * 7 % 9000 for i in range(1080)],            # just over the limit: thirty used to be cut off
    [10000 + i * 7 % 9000 for i in range(2500)],
])
def test_olx_list_of_any_length_is_read_in_full(cfg, monkeypatch, prices):
    monkeypatch.setattr(olx, "fetch", Olx(prices).fetch)
    found = olx.collect(1, cfg, deep=True)
    assert len(found.ads) == len(prices)
    assert found.complete


def test_olx_list_that_cannot_be_split_is_not_complete(cfg, monkeypatch):
    site = Olx([15000] * 1080)
    monkeypatch.setattr(olx, "fetch", site.fetch)
    found = olx.collect(1, cfg, deep=True)
    assert len(found.ads) == 1050
    assert not found.complete, "thirty unread listings are not removed ones"
    assert len(site.asked) < 70


def test_olx_page_with_paid_listings_does_not_skip_an_ordinary_one(cfg, monkeypatch):
    def fetch(rooms, offset, *prices):
        """One paid listing on top of every page, and one ordinary less."""
        organic = [olx_ad(i) for i in range(120)][offset:offset + 49]
        return {"data": [olx_ad(119), *organic], "metadata": {
            "visible_total_count": 120, "source": {"promoted": [0], "organic": list(range(1, len(organic) + 1))}}}

    monkeypatch.setattr(olx, "fetch", fetch)
    found = olx.collect(1, cfg, deep=True)
    assert sorted(found.live) == sorted(f"olx:{i}" for i in range(120))


def test_olx_is_asked_for_a_band_of_prices_in_hryvnias(monkeypatch):
    asked = []
    monkeypatch.setattr(olx.http, "get", lambda url, params, **_: asked.append(params) or Answer({}))
    olx.fetch(1, 50, 9000, 17000)
    olx.fetch(1, 0)
    assert asked[0] | {"offset": 50, "filter_float_price:from": 9000, "filter_float_price:to": 17000,
                       "currency": "UAH", "filter_enum_number_of_rooms_string[0]": "odnokomnatnye"} == asked[0]
    assert not any("price" in key for key in asked[1])


def test_olx_fresh_pass_reads_one_page_of_a_long_list(cfg, monkeypatch):
    site = Olx(range(5000, 6500))
    monkeypatch.setattr(olx, "fetch", site.fetch)
    assert len(olx.collect(1, cfg).ads) == olx.PAGE
    assert site.asked == [(0, None, None)]


# --------------------------------------------------------------------------
# All of them
# --------------------------------------------------------------------------

def olx_answers(monkeypatch, *pages):
    pages = iter(pages)

    def fetch(*_):
        page = next(pages)
        if isinstance(page, Exception):
            raise page
        return page

    monkeypatch.setattr(olx, "fetch", fetch)


def test_a_failed_page_does_not_cost_the_ones_before_it(cfg, monkeypatch):
    """The first crawl of a new database would have lost 950 flats for three hours."""
    refused = RuntimeError("HTTP Error 403")
    olx_answers(monkeypatch, {"data": [olx_ad(i) for i in range(50)], "metadata": {"visible_total_count": 60}}, refused)
    serve(monkeypatch, lun, lun_page([lun_card(i) for i in range(24)], 30), refused)
    lists = [olx.collect(1, cfg, deep=True), lun.collect(1, cfg, deep=True)]
    serve(monkeypatch, dimria, ria_page(range(20), 30), refused)
    lists.append(dimria.collect(1, cfg, deep=True))
    assert [(len(found.ads), found.complete) for found in lists] == [(50, False), (24, False), (20, False)]


def test_every_request_is_followed_by_a_pause(cfg, monkeypatch):
    """A fresh pass asked OLX for five lists within a second and a half."""
    waits = []
    monkeypatch.setattr(olx.time, "sleep", waits.append)
    cfg["collector"]["delay"] = 2.5
    for deep, pages in ((False, 1), (True, 2)):
        olx_answers(monkeypatch, *[{"data": [olx_ad(i + n * 50) for i in range(50)],
                                    "metadata": {"visible_total_count": 100}} for n in range(2)])
        olx.collect(1, cfg, deep=deep)
        serve(monkeypatch, lun, lun_page([lun_card(1)], 2), lun_page([lun_card(2)], 2))
        lun.collect(1, cfg, deep=deep)
        serve(monkeypatch, dimria, ria_page(range(20), 40), ria_page(range(20, 40), 40))
        dimria.collect(1, cfg, deep=deep)
        assert waits == [2.5] * 3 * pages
        waits.clear()


def test_a_refused_list_is_an_error(cfg, monkeypatch):
    refused = RuntimeError("HTTP Error 403")
    olx_answers(monkeypatch, refused)
    for source in (olx, lun, dimria):
        if source is not olx:
            serve(monkeypatch, source, refused)
        with pytest.raises(RuntimeError):
            source.collect(1, cfg, deep=True)


# --------------------------------------------------------------------------
# The network
# --------------------------------------------------------------------------

OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"


def answer(status, extra=b""):
    return b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\nConnection: close\r\n" + extra + b"\r\n"


@pytest.fixture()
def ask(monkeypatch):
    """Requests to a real local server that gives the prepared answers, one per connection."""
    waits = []
    monkeypatch.setattr(net.time, "sleep", waits.append)

    def run(*answers):
        waits.clear()
        with socket.create_server(("127.0.0.1", 0)) as server:
            def serve():
                for body in answers:
                    client, _ = server.accept()
                    with client:
                        client.recv(65536)
                        client.sendall(body)

            threading.Thread(target=serve, daemon=True).start()

            def once():
                r = http.get(f"http://127.0.0.1:{server.getsockname()[1]}/", timeout=5)
                r.raise_for_status()
                return r.text

            return net.with_retry(once), list(waits)
    return run


@pytest.mark.parametrize("failure", [
    b"",                                                            # the connection is closed without a word
    b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nhalf",          # and in the middle of the page
    answer(b"503 Service Unavailable"),
    answer(b"520 Web Server Returned an Unknown Error"),            # Cloudflare could not reach the site
])
def test_a_passing_failure_is_retried(ask, failure):
    assert ask(failure, OK) == ("ok", [2])


def test_a_site_that_is_down_is_asked_three_times(monkeypatch):
    waits, asked = [], []
    monkeypatch.setattr(net.time, "sleep", waits.append)

    def once():
        asked.append(1)
        return http.get("http://127.0.0.1:1/", timeout=5)

    with pytest.raises(http.exceptions.ConnectionError):
        net.with_retry(once)
    assert (len(asked), waits) == (3, [2, 6])


def test_a_refusal_is_not_argued_with(ask):
    for refusal in (b"403 Forbidden", b"404 Not Found", b"429 Too Many Requests"):
        with pytest.raises(http.exceptions.HTTPError):
            ask(answer(refusal), OK)


def test_the_site_says_how_long_to_wait(ask):
    assert ask(answer(b"429 Too Many Requests", b"Retry-After: 20\r\n"), OK) == ("ok", [20])
    with pytest.raises(http.exceptions.HTTPError):
        ask(answer(b"503 Service Unavailable", b"Retry-After: 3600\r\n"), OK)


# --------------------------------------------------------------------------
# Whether a listing is still there
# --------------------------------------------------------------------------

@pytest.mark.parametrize(("realty", "expected"), [
    ({"status": "archive", "is_delete": 1, "isArchive": True, "isActive": False}, False),
    ({"isArchive": False}, True),
    (None, True),
])
def test_a_removed_dimria_listing_answers_200(monkeypatch, realty, expected):
    state = {"listing": {"data": {"realty": realty}, "complainsList": {"4": {"1": "Оголошення неактуальне"}}}}
    page = Answer(f"<script>{dimria.STATE_KEY}{json.dumps(state)};</script>")
    monkeypatch.setattr(alive.http, "get", lambda *_, **__: page)
    assert alive.check("https://dom.ria.com/uk/realty-orenda-35281380.html") is expected


def test_a_refused_link_does_not_hide_a_listing(monkeypatch):
    page = Answer("")
    monkeypatch.setattr(alive.http, "get", lambda *_, **__: page)
    for status in (403, 429, 503):
        page.status_code = status
        assert alive.check("https://www.olx.ua/1") is None
    assert alive.check(None) is None
