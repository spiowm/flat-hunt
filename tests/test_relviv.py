"""real-estate.lviv.ua. The markup below is made up after the real one."""
from datetime import UTC, datetime, timedelta

import pytest

from flathunt import alive, lun, match, photo, relviv

from .conftest import put

CFG = {"collector": {"delay": 0}}


def card(ext_id=100, rooms=2, price="18 000</span> грн", heading="Оренда квартири, Чешка",
         street="Шевченка Т. вул.", house="10а", days=3, who="від агента"):
    house_link = f', <a href="/оренда-квартир/місто-львів/вулиця-x/б-{house}">{house}</a>' if house else ""
    return f"""
    <div class="col" data-name="object" data-id="{ext_id}"
         data-lat="49.8400" data-lng="24.0200">
      <a class="image-slider" data-images="[&quot;\\/img\\/a.webp&quot;,&quot;\\/img\\/b.webp&quot;]"
         href="/{ext_id}-x.html"></a>
      <p class="object-listing-description object-listing-headline">Простора &amp; світла</p>
      <p class="object-listing-price"><span class="lead">{price}</p>
      <p class="object-listing-price object-listing-params">{rooms} <span>кімн</span> <span>•</span>
         60 / 40 / 9 <span>кв.м</span> <span>•</span> 4 / 9 <span>пов</span></p>
      <p class="object-listing-address geo-links"><a href="/оренда-квартир/місто-львів/вулиця-x">{street}</a>{house_link},
         <a href="/оренда-квартир/місто-львів">Львів</a>,
         <a href="/оренда-квартир/місто-львів/рн-франківський">Франківський район</a></p>
      <p class="object-listing-text">{heading}</p>
      <p class="object-listing-text mb-3">{days} днів на сайті • {who}</p>
    </div>"""


def page(cards, total, last=1):
    links = "".join(f'<a data-page="{n}">{n}</a>' for n in range(2, last + 1))
    return (f'<span class="text-muted">{total} квартир</span>{"".join(cards)}'
            f'<ul class="list__pagination-custom">{links}</ul>')


class Session:
    """Answers with the prepared pages and 403 for any other address."""

    def __init__(self, pages):
        self.pages, self.asked = pages, []

    def get(self, url):
        self.asked.append(url)
        body = self.pages.get(url)

        class Response:
            text = body

            def raise_for_status(self):
                if body is None:
                    raise RuntimeError("HTTP Error 403")

        return Response()


def serve(monkeypatch, pages):
    session = Session(pages)
    monkeypatch.setattr(relviv.http, "Session", lambda **_: session)
    return session


def url(rooms, n=1):
    return relviv.CATALOG.format(rooms) + (f"/p-{n}" if n > 1 else "")


def test_a_card_is_parsed():
    ad = relviv.normalize(card())
    assert ad["id"] == "relviv:100"
    assert ad["url"] == "https://www.real-estate.lviv.ua/100-x.html"
    assert (ad["price"], ad["rooms"], ad["area"], ad["floor"], ad["total_floors"]) == (18000, 2, 60, 4, 9)
    assert (ad["street"], ad["street_conf"], ad["street_kind"]) == ("Шевченка, 10а", "вул+буд", "вулиця")
    assert (ad["district"], ad["city"], ad["house_type"]) == ("Франківський", "Львів", "Чешка")
    assert (ad["lat"], ad["lon"], ad["coords_from_source"]) == (49.84, 24.02, True)
    assert ad["description"] == "Простора & світла"
    assert ad["photo_urls"] == ["https://www.real-estate.lviv.ua/img/a.webp",
                                "https://www.real-estate.lviv.ua/img/b.webp"]
    assert ad["is_business"] == 1
    assert ad["created_time"].startswith(str(datetime.now(UTC).date() - timedelta(days=3)))


def test_one_day_is_read_too():
    one_day = card(days=1).replace("1 днів", "1 день")
    assert relviv.normalize(one_day)["created_time"].startswith(str(datetime.now(UTC).date() - timedelta(days=1)))


def test_a_room_in_a_flat_is_hidden():
    ad = relviv.normalize(card(heading="Оренда кімнати"))
    assert match.unfit(ad, {"exclude_text": ["оренда кімнати"]})


def test_a_street_without_a_house_has_no_point():
    ad = relviv.normalize(card(street="Лазаренка Дж. Є. акад. просп.", house=None, who="від власника"))
    assert (ad["street"], ad["street_conf"], ad["street_kind"]) == ("Лазаренка", "вул", "проспект")
    assert (ad["lat"], ad["lon"], ad["coords_from_source"]) == (None, None, False)
    assert ad["is_business"] == 0


def test_dollars_become_hryvnias(monkeypatch):
    monkeypatch.setattr(lun, "_rates", {"uah": 1.0, "usd": 40.0, "eur": 45.0})
    assert relviv.normalize(card(price="1 200</span> $"))["price"] == 48000


def test_four_rooms_means_four_or_more(monkeypatch):
    session = serve(monkeypatch, {url(n): page([card(ext_id=n, rooms=n)], 1) for n in (4, 5, 6)})
    found = relviv.collect(4, CFG, deep=True)
    assert [ad["rooms"] for ad in found.ads] == [4, 4, 4]
    assert found.complete
    assert session.asked == [url(4), url(5), url(6)]


def test_a_shallow_pass_reads_one_page(monkeypatch):
    session = serve(monkeypatch, {url(2): page([card()], 50, last=2)})
    assert not relviv.collect(2, CFG).complete
    assert session.asked == [url(2)]


def test_a_list_read_to_the_end_is_complete(monkeypatch):
    paid = card(ext_id=1)
    serve(monkeypatch, {url(2): page([paid, card(ext_id=2)], 3, last=2),
                        url(2, 2): page([paid, card(ext_id=3)], 3, last=2)})
    found = relviv.collect(2, CFG, deep=True)
    assert found.live == ["relviv:1", "relviv:2", "relviv:3"]
    assert found.complete


@pytest.mark.parametrize("pages", [
    {url(2): page([card()], 3, last=2)},                                        # the second page is refused
    {url(2): page([card()], 30)},                                               # fewer than the counter says
    {url(2): page([card()], 3, last=3), url(2, 2): page([card()], 3, last=3)},  # nothing new
])
def test_a_list_read_in_part_is_not_complete(monkeypatch, pages):
    serve(monkeypatch, pages)
    found = relviv.collect(2, CFG, deep=True)
    assert found.ads and not found.complete


def test_changed_markup_is_an_error():
    with pytest.raises(RuntimeError):
        relviv.parse_page("<html></html>")


@pytest.mark.parametrize("status", [404, 410])
def test_a_removed_listing_is_dead(monkeypatch, status):
    class Response:
        status_code = status

    monkeypatch.setattr(alive.http, "get", lambda *a, **k: Response())
    assert alive.check(relviv.normalize(card())["url"]) is False


def test_photos_are_taken_from_the_site_one_by_one(conn, monkeypatch):
    waits = []
    monkeypatch.setattr(photo, "hash_url", lambda url: "0" * 16)
    monkeypatch.setattr(photo.time, "sleep", waits.append)
    for n in range(photo.SLOW_PER_PASS + 5):
        put(conn, id=f"relviv:{n}", photo_url="https://x/1.webp")
    put(conn, id="olx:1", photo_url="https://y/1.jpg")
    assert photo.fill_missing(conn, limit=100) == photo.SLOW_PER_PASS + 1
    assert len(waits) == photo.SLOW_PER_PASS
