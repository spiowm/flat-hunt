"""How often a site is asked, and what happens when it refuses."""
import pytest

from flathunt import geo, olx, pipeline, store
from flathunt.found import Found
from flathunt.prefs import ROOMS

from .conftest import base_ad, put


class Site:
    def __init__(self, fails=()):
        self.asked, self.fails = [], fails

    def collect(self, rooms, cfg, conn, deep):
        self.asked.append(deep)
        if rooms in self.fails:
            raise RuntimeError("403")
        return Found([base_ad(id=f"x:{rooms}", rooms=rooms)])


@pytest.fixture()
def passes(conn, cfg, monkeypatch):
    def run(count=2, options=None, **sites):
        monkeypatch.setattr(pipeline, "SOURCES", sites)
        cfg["sources"] = {name: options or {} for name in sites}
        for _ in range(count):
            pipeline.crawl(conn, cfg)
        return [site.asked for site in sites.values()]
    return run


def test_a_site_that_refuses_is_left_alone_and_does_not_disturb_the_others(passes):
    """One failing source used to make every pass a full crawl of all of them."""
    refusing, fine = passes(a=Site(fails=ROOMS), b=Site())
    assert refusing == [True] * len(ROOMS)
    assert fine == [True] * len(ROOMS) + [False] * len(ROOMS)


def test_one_failed_list_does_not_stop_the_source(passes):
    assert passes(a=Site(fails=(1,))) == [[True] * len(ROOMS) + [False] * len(ROOMS)]


def test_a_slow_source_is_asked_rarely_and_never_in_full(passes):
    assert passes(a=Site(), options={"deep": False, "every_hours": 1}) == [[False] * len(ROOMS)]


def test_a_source_never_read_in_full_forgets_what_it_has_not_met(conn, passes):
    passes(1, x=Site())
    conn.execute("UPDATE ads SET last_seen = '2020-01-01T00:00:00+00:00' WHERE id = 'x:1'")
    store.forget_unseen(conn, "x", 10)
    assert {r["id"] for r in store.live_ads(conn)} == {"x:2", "x:3", "x:4"}


def test_an_outage_of_the_geocoder_is_not_a_missing_address(conn, cfg, monkeypatch):
    """The centre of the district used to be written, and stayed there for good."""
    store.geocache_put(conn, "Франківський район, Львів, Україна", 49.81, 24.0, "x")
    for i in range(6):
        put(conn, id=f"olx:{i}", title=f"Здам 1к вул. Наукова, {i + 1}", district="Франківський", misses=0)
    asked = []

    def down(*args, **kwargs):
        asked.append(1)
        raise OSError("timeout")

    monkeypatch.setattr(geo.requests, "get", down)
    pipeline.locate_pending(conn, cfg)
    assert conn.execute("SELECT count(*) FROM ads WHERE lat IS NOT NULL").fetchone()[0] == 0
    assert len(asked) == pipeline.GEOCODER_PATIENCE, "a server that is down is not asked about every address"

    class Answer:
        def raise_for_status(self):
            pass

        def json(self):
            return [{"lat": "49.8021", "lon": "24.0088", "display_name": "Наукова вулиця, Львів, Франківський район"}]

    monkeypatch.setattr(geo.requests, "get", lambda *args, **kwargs: Answer())
    pipeline.locate_pending(conn, cfg)
    assert {r["lat"] for r in conn.execute("SELECT lat FROM ads")} == {49.8021}
