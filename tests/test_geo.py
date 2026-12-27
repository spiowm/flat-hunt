"""Where the flat is: reading an address, finding its point, finding a place for a person."""
import threading
import time

import pytest

from flathunt import geo, store

from .conftest import base_ad, put


class Answer:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


def hit(lat, lon, name):
    return {"lat": str(lat), "lon": str(lon), "display_name": f"{name}, Львів, Україна"}


@pytest.fixture()
def nominatim(monkeypatch):
    """A geocoder that knows only what the test puts into it. Returns (known, asked)."""
    known, asked = {}, []

    def get(url, params=None, **kwargs):
        asked.append(params)
        return Answer(known.get(params["q"], []))

    monkeypatch.setattr(geo.requests, "get", get)
    return known, asked


def street(title, description=""):
    return geo.extract_street(title, description)[:2]


# --------------------------------------------------------------------------
# Reading the address
# --------------------------------------------------------------------------

@pytest.mark.parametrize("text,found", [
    # Over a hundred listings wrote it one of these ways and had no street at all
    ("Вул. Костюшки. Сам центр", ("Костюшки", None)),
    ("Вулиця Рудненська 8-В", ("Рудненська", "8В")),
    ("ПРОСПЕКТ ЧОРНОВОЛА", ("Чорновола", None)),
    ("на проспекті Свободи", ("Свободи", None)),
    ("вул. К. Левицького, 75А", ("Левицького", "75А")),
    ("вул.В.Великого ЖК Америка", ("Володимира Великого", None)),
    ("вул. Г.УПА", ("Героїв УПА", None)),
    ("12 вул. Дж. Вашингтона", ("Вашингтона", None)),
    ("вул. Гетьмана Пилипа Орлика", ("Гетьмана Пилипа Орлика", None)),
    ("вул. Проспект Червоної калини", ("Червоної Калини", None)),
    ("вул. Кн. Романа", ("Князя Романа", None)),
    ("вул.Підголоско", ("Під Голоском", None)),
    ("вул.\nЗелена, 184.", ("Зелена", "184")),
])
def test_ways_to_write_a_street(text, found):
    assert street(text) == found


@pytest.mark.parametrize("text,name", [
    ("вул. Кульпарківська\nЖК Парус", "Кульпарківська"),
    ("вул. Стрийська\n\nЗдається квартира", "Стрийська"),
    ("вул. Шевченка ЖК Семицвіт", "Шевченка"),
    ("вул. Залізнична ПЕРША здача", "Залізнична"),
    ("вул. Бігова Личаківський район", "Бігова"),
    ("вул. Чорновола Авалон", "Чорновола"),
    ("вул. Городоцька-Ряшівська", "Городоцька"),
    ("вул. Мазепи Замарстинівська", "Мазепи"),
    # Names that really consist of two words
    ("вул. Кривчицька Дорога, 1", "Кривчицька Дорога"),
    ("вул. Антоненка-Давидовича", "Антоненка-Давидовича"),
    ("вул. Тракт Глинянський", "Тракт Глинянський"),
    ("вул. Новий Світ", "Новий Світ"),
    ("пл. Старий Ринок", "Старий Ринок"),
    ("вул. Соломії Крушельницької", "Соломії Крушельницької"),
])
def test_what_follows_the_name_is_not_a_part_of_it(text, name):
    assert street(text)[0] == name


@pytest.mark.parametrize("text", [
    "Здам на вул. Здається в оренду", "Площа Кухня 12 м", "Житлова площа. Санвузол суміжний", "Площа: 50 м²",
    "Тиха вулиця. Львів", "Початок вулиці Польський будинок",
])
def test_a_capital_letter_does_not_make_a_street(text):
    assert street(text) == (None, None)


@pytest.mark.parametrize("tail,house", [
    (", 12/3", "12"), (" 152-А", "152А"), (", буд. 27-а, 7/7", "27А"), (" № 5", "5"), (", 122 А. Нова", "122А"),
    (" 7 а\nПропонується", "7А"), (" 60 ЖК Семицвіт", "60"), (", 93к4", "93"), (" 5(м.Львів)", "5"), (" 93 з меблями", "93"),
    (", 269м). Площа", "269М"), (" 170т", "170Т"),
    # A price, minutes, a floor, an area and rooms were taken for a house
    (" 700$ без тварин", None), (", 22 000 грн", None), (", 800 $", None), (" 5 хв до центру", None),
    (", 4й поверх", None), (" 5/9 цегла", None), ("\n2 кімнати", None), (" 2к квартира", None),
    (" 1-кімнатна", None), (" 45 м.кв.", None), (" 38м2", None), (", 450 м до ринку", None), (", 150м від парку", None), (" 14000 грн", None),
])
def test_house_number(tail, house):
    assert street(f"вул. Наукова{tail}") == ("Наукова", house)


def test_the_number_is_taken_from_a_later_mention():
    assert street("Квартира на вул. Наукова", "Адреса: вул. Наукова, 22") == ("Наукова", "22")
    assert street("вул. Пулюя", "вул. Івана Пулюя, 29") == ("Івана Пулюя", "29")
    # Agencies list the streets around in the title
    assert street("вул Угорська Тернопільська", "Новий Львів | вул. Тернопільська, 46") == ("Тернопільська", "46")
    assert street("вул. Кульпарківська Щирецька 26") == ("Кульпарківська", None), "that is a house on the other street"


@pytest.mark.parametrize("raw,kind", [
    ("Плугова вулиця", "вулиця"), ("Природна вулиця", "вулиця"), ("Промислова", "вулиця"), ("провулок Тихий", "вулиця"),
    ("пл.", "площа"), ("площа Ринок", "площа"), ("пр.", "проспект"), ("пр-т", "проспект"), ("Свободи просп.", "проспект"),
])
def test_kind_is_a_word_and_not_a_beginning(raw, kind):
    """"Плугова" was a square, and ten flats on it had no address."""
    assert geo.kind_of(raw) == kind


# --------------------------------------------------------------------------
# Finding the point
# --------------------------------------------------------------------------

def test_the_geocoder_is_asked_inside_the_city(conn, cfg, nominatim):
    """The first answer to "вулиця Стрийська" was a company in Stryi."""
    known, asked = nominatim
    known["вулиця Стрийська, Львів"] = [
        {"lat": "49.2561", "lon": "23.8505", "display_name": "ТзОВ Тексім-Україна, Стрий, Україна"},
        hit(49.7867, 24.0162, "Стрийська вулиця")]
    assert geo.geocode(conn, "Стрийська", None, cfg) == (49.7867, 24.0162)
    assert asked[0]["bounded"] == 1 and "Україна" not in asked[0]["q"]
    west, south, east, north = map(float, asked[0]["viewbox"].split(","))
    assert west < 24.03 < east and south < 49.84 < north


def test_a_street_instead_of_a_house_is_not_an_exact_address(conn, cfg, nominatim):
    """The middle of the street came as the answer and was shown as the building."""
    known, _ = nominatim
    known["вулиця Трускавецька, 115, Львів"] = [hit(49.8011, 23.9817, "Трускавецька вулиця")]
    known["вулиця Трускавецька, Львів"] = [hit(49.8011, 23.9817, "Трускавецька вулиця")]
    ad = base_ad(title="вул. Трускавецька, 115")
    geo.locate(conn, ad, cfg)
    assert (ad["lat"], ad["street"], ad["street_conf"]) == (49.8011, "Трускавецька, 115", "вул")


def test_an_unknown_letter_leads_to_the_building_next_door(conn, cfg, nominatim):
    known, _ = nominatim
    known["вулиця Наукова, 7, Львів"] = [hit(49.80, 24.0, "7-Б, Наукова вулиця")]
    ad = base_ad(title="вул. Науковій, 7Г")
    geo.locate(conn, ad, cfg)
    assert (ad["lat"], ad["street"], ad["street_conf"]) == (49.80, "Наукова, 7Г", "вул+буд")


def test_a_building_found_later_is_no_longer_a_district(conn, cfg, nominatim):
    known, _ = nominatim
    known["вулиця Наукова, 7, Львів"] = [hit(49.80, 24.0, "7, Наукова вулиця")]
    ad = base_ad(title="Здам", street="Наукова, 7", street_kind="вулиця", street_conf="район")
    geo.locate(conn, ad, cfg)
    assert (ad["lat"], ad["street_conf"]) == (49.80, "вул+буд")


def test_a_building_known_from_another_site_needs_no_request(conn, cfg, nominatim):
    _, asked = nominatim
    put(conn, id="lun:1", street="Стрийська, 99-А", street_kind="вулиця", street_conf="вул+буд", lat=49.789, lon=24.021)
    ad = base_ad(title="вул. Стрийська, 99а")
    geo.locate(conn, ad, cfg)
    assert (ad["lat"], ad["lon"], ad["street_conf"]) == (49.789, 24.021, "вул+буд") and not asked


def test_a_street_without_a_number_is_where_its_flats_are(conn, cfg, nominatim):
    """The map answers "Шевченка" with its far end in Riasne."""
    _, asked = nominatim
    flats = [("Тараса Шевченка, 19", "вулиця", 49.846, 24.010), ("Шевченка Тараса, 31А", "вулиця", 49.848, 24.004),
             ("Шевченка, 60", "вулиця", 49.849, 23.997), ("Тараса Шевченка, 10", "проспект", 49.836, 24.031)]
    for i, (address, kind, lat, lon) in enumerate(flats):
        put(conn, id=f"lun:{i}", street=address, street_kind=kind, street_conf="вул+буд", lat=lat, lon=lon)
    ad = base_ad(title="Квартира, вул. Шевченка")
    geo.locate(conn, ad, cfg)
    assert (ad["lat"], ad["lon"], ad["street_conf"]) == (49.848, 24.004, "вул") and not asked


def test_the_centre_of_a_district_is_where_its_flats_are(conn, cfg, nominatim):
    known, _ = nominatim
    known["Шевченківський район, Львів"] = [hit(49.8854, 23.9835, "Шевченківський район")]
    ad = base_ad(title="Здам квартиру", district="Шевченківський")
    geo.locate(conn, ad, cfg)
    assert (ad["lat"], ad["street"], ad["street_conf"]) == (49.8854, None, "район"), "nothing is known yet"
    for i in range(21):
        put(conn, id=f"lun:{i}", district="Шевченківський", street_conf="вул+буд", lat=49.860 + i / 1000, lon=24.02)
    geo.locate(conn, ad, cfg)
    assert (ad["lat"], ad["lon"], ad["street_conf"]) == (49.87, 24.02, "район")


@pytest.mark.parametrize("payload", [{"error": "busy"}, ValueError("not json"), [{"lat": "x", "lon": "y"}], None])
def test_a_broken_answer_is_not_a_missing_street(conn, cfg, monkeypatch, payload):
    monkeypatch.setattr(geo.requests, "get", lambda *a, **k: Answer(payload))
    with pytest.raises(geo.Unavailable):
        geo.geocode(conn, "Наукова", None, cfg)
    assert conn.execute("SELECT count(*) FROM geocache").fetchone()[0] == 0


def test_the_address_read_by_the_model_is_used(conn, cfg, nominatim):
    """The regex finds the same typo again, so what the model corrected goes first."""
    known, _ = nominatim
    known["проспект Чорновола, Львів"] = [hit(49.855, 24.022, "проспект В'ячеслава Чорновола")]
    ad = base_ad(title="вул. Чорнвола", street="проспект Чорновола", street_conf="модель")
    geo.locate(conn, ad, cfg)
    assert (ad["lat"], ad["street"], ad["street_conf"]) == (49.855, "Чорновола", "вул")


# --------------------------------------------------------------------------
# A place typed by a person
# --------------------------------------------------------------------------

@pytest.mark.parametrize("text,point", [
    ("49.84, 24.03", (49.84, 24.03)),
    ("49.8355 24.0149", (49.8355, 24.0149)),
    ("https://maps.google.com/?q=49.8355%2C24.0149", (49.8355, 24.0149)),
    ("https://www.google.com/maps/place/X/@49.8300,24.0100,17z/data=!3m1!8m2!3d49.8361!4d24.0150", (49.8361, 24.0150)),
    ("https://www.openstreetmap.org/?mlat=49.83&mlon=24.01#map=17/49.8/24.0", (49.83, 24.01)),
])
def test_coordinates_and_map_links(cfg, monkeypatch, text, point):
    monkeypatch.setattr(geo.requests, "get", lambda *a, **k: pytest.fail("nobody is asked about a ready point"))
    assert geo.find_place(text, cfg) == ("моя точка", *point)


@pytest.mark.parametrize("text", ["https://maps.app.goo.gl/AbC123", "49.99, 24.03", "ЛН", ""])
def test_nothing_to_look_for(cfg, monkeypatch, text):
    monkeypatch.setattr(geo.requests, "get", lambda *a, **k: pytest.fail("a link is not an address"))
    assert geo.find_place(text, cfg) is None


@pytest.mark.parametrize("text", ["ЛНУ", "лну ім. Франка", "ЛНУ ім. Івана Франка", "Франка"])
def test_the_university_by_any_of_its_names(cfg, monkeypatch, text):
    monkeypatch.setattr(geo.requests, "get", lambda *a, **k: pytest.fail("this place is known"))
    assert geo.find_place(text, cfg)[0] == "ЛНУ ім. Франка"


def test_an_unnamed_place_is_called_as_the_person_called_it(cfg, monkeypatch):
    found = [{"properties": {"city": "Львів"}, "geometry": {"coordinates": [24.01, 49.81]}}]
    monkeypatch.setattr(geo.requests, "get", lambda *a, **k: Answer({"features": found}))
    assert geo.find_place("Стрийський парк", cfg) == ("Стрийський парк", 49.81, 24.01)


def test_a_person_does_not_wait_half_a_minute(cfg, monkeypatch):
    waits = []

    def get(url, timeout, **kwargs):
        waits.append(timeout)
        raise OSError("timeout")

    monkeypatch.setattr(geo.requests, "get", get)
    with pytest.raises(geo.Unavailable):
        geo.find_place("Наукова 7", cfg)
    assert len(waits) == 2 and sum(waits) <= 20


def test_the_second_geocoder_answers_when_the_first_is_down(cfg, monkeypatch):
    def get(url, **kwargs):
        if "photon" in url:
            raise OSError("timeout")
        return Answer([hit(49.80, 24.0, "7, Наукова вулиця") | {"address": {"road": "Наукова вулиця", "house_number": "7"}}])

    monkeypatch.setattr(geo.requests, "get", get)
    assert geo.find_place("вул. Наукова 7а", cfg) == ("Наукова вулиця, 7", 49.80, 24.0)


@pytest.mark.parametrize("down", [(), ("photon",), ("nominatim",), ("photon", "nominatim")])
def test_no_such_place_is_said_only_when_both_have_answered(cfg, monkeypatch, down):
    """During an outage a person read that there is no such address in Lviv."""
    def get(url, **kwargs):
        server = "photon" if "photon" in url else "nominatim"
        if server in down:
            raise OSError("timeout")
        return Answer({"features": []} if server == "photon" else [])

    monkeypatch.setattr(geo.requests, "get", get)
    if down:
        with pytest.raises(geo.Unavailable):
            geo.find_place("Вигадана 7", cfg)
    else:
        assert geo.find_place("Вигадана 7", cfg) is None


def test_a_house_is_not_replaced_by_a_library(cfg, monkeypatch):
    def place(lon, lat, **props):
        return {"properties": {"city": "Львів"} | props, "geometry": {"coordinates": [lon, lat]}}

    found = [place(24.01, 49.81, name="Наукова бібліотека"), place(24.02, 49.82, street="Наукова", housenumber="71"),
             place(24.03, 49.83, street="Наукова", housenumber="7-А")]
    monkeypatch.setattr(geo.requests, "get", lambda *a, **k: Answer({"features": found}))
    assert geo.find_place("Наукова 7", cfg) == ("Наукова, 7-А", 49.83, 24.03)


def test_a_person_does_not_stand_behind_the_collector(cfg, monkeypatch):
    """One queue for all servers made a person wait for the turn of the collector."""
    cfg["geo"]["min_interval"] = 0.3
    monkeypatch.setattr(geo, "_next_request", {})
    for _ in range(3):
        threading.Thread(target=geo._throttle, args=(cfg, "nominatim"), daemon=True).start()
    started = time.monotonic()
    geo._throttle(cfg, "photon")
    assert time.monotonic() - started < 0.2
    geo._throttle(cfg, "nominatim")
    assert time.monotonic() - started >= 0.8, "the pace of one server is still kept"


# --------------------------------------------------------------------------
# Walking routes
# --------------------------------------------------------------------------

def test_route_is_asked_in_the_order_of_the_router_and_cached(conn, cfg, monkeypatch):
    asked = []
    monkeypatch.setattr(geo.requests, "get", lambda url, **k: asked.append(url) or Answer({"routes": [{"distance": 1500}]}))
    assert geo.walk_route(conn, 49.84, 24.03, 49.8355, 24.0149, cfg) == 20
    assert "/24.03,49.84;24.0149,49.8355" in asked[0], "longitude first"
    # Another flat in the same building
    assert geo.walk_route(conn, 49.84001, 24.03001, 49.8355, 24.0149, cfg) == 20
    assert geo.cached_walk(conn, 49.84, 24.03, 49.8355, 24.0149) == 20 and len(asked) == 1


def test_a_silent_router_is_asked_again(conn, cfg, monkeypatch):
    monkeypatch.setattr(geo.requests, "get", lambda *a, **k: Answer(ValueError("html")))
    assert geo.walk_route(conn, 49.84, 24.03, 49.8355, 24.0149, cfg) is None
    assert store.geocache_get(conn, geo._route_key(49.84, 24.03, 49.8355, 24.0149)) is None
