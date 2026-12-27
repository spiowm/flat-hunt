"""A room is a flat with zero rooms, and zero is an answer, not a missing value."""
import asyncio
import json
import types

import pytest

from flathunt import budget, dedup, dimria, layout, llm, market, match, olx, pipeline, room, store
from flathunt.bot import cards, delivery, screens
from flathunt.bot.screens import ONBOARDING, Go, Pick
from flathunt.found import Found
from flathunt.prefs import COUPLE, FRIENDS, ROOM, Prefs

from .conftest import base_ad, put
from .test_bot import env, flats, person, saved_prefs  # noqa: F401
from .test_web import FILTERS, ask  # noqa: F401


def a_room(**over):
    return base_ad(**({"rooms": ROOM, "price": 6000, "area": None} | over))


def raw_olx(ad_id=1, category=olx.ROOMS_LONG_TERM, **params):
    values = {"price": {"value": 6000, "currency": "UAH"}, "total_area": {"key": "14", "label": "14 м²"},
              "floor": {"key": "3", "label": "3"}, "total_floors": {"key": "9", "label": "9"},
              "number_of_rooms": {"key": "3", "label": "3"}}
    values |= {key: {"key": value, "label": str(value)} for key, value in params.items()}
    return {"id": ad_id, "url": f"https://www.olx.ua/{ad_id}", "title": "Здам кімнату", "description": "Затишно",
            "status": "active", "category": {"id": category}, "location": {"city": {"id": 176, "name": "Львів"}},
            "params": [{"key": key, "value": value} for key, value in values.items()]}


# --------------------------------------------------------------------------
# Collecting
# --------------------------------------------------------------------------

def test_olx_asks_for_the_category_of_rooms_and_not_for_a_size(monkeypatch):
    asked = []

    def get(url, params, **_):
        asked.append(params)
        return types.SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {
            "data": [raw_olx(1), raw_olx(2, category=olx.FLATS_LONG_TERM)], "metadata": {"visible_total_count": 1}})

    monkeypatch.setattr(olx.http, "get", get)
    found = olx.collect(ROOM, {"collector": {"delay": 0}}, deep=True)
    assert asked[0]["category_id"] == olx.ROOMS_LONG_TERM
    assert not any("number_of_rooms" in key for key in asked[0])
    assert found.live == ["olx:1"], "a flat that pads the results is not a room"
    assert found.complete


def test_area_of_the_whole_flat_is_not_the_area_of_the_room():
    ad = olx.normalize(raw_olx())
    assert (ad["rooms"], ad["area"], ad["floor"]) == (ROOM, 14, 3)
    assert olx.normalize(raw_olx(total_area="72"))["area"] is None
    assert olx.normalize(raw_olx(category=olx.FLATS_LONG_TERM, total_area="72"))["area"] == 72


def test_room_for_a_family_and_for_students_is_for_both():
    def restrictions(*extra, **over):
        return olx.normalize(raw_olx(additional=list(extra), **over))["restrictions"]

    assert restrictions("only_family") == "лише для сім'ї"
    assert restrictions("only_family", "students") is None
    assert restrictions("with_owner", "students") == room.WITH_OWNERS
    assert restrictions("only_family", "students", category=olx.FLATS_LONG_TERM) == "лише для сім'ї"


def test_dimria_tells_a_room_from_a_one_room_flat():
    item = {"realty_id": 7, "rooms_count": 1, "total_square_meters": 18, "realty_type_id": dimria.ROOM_TYPE,
            "street_name_uk": "Зелена"}
    ad = dimria.normalize(item)
    assert (ad["rooms"], ad["area"]) == (ROOM, 18)
    assert ad["title"].startswith("Кімната")
    assert dimria.normalize(item | {"realty_type_id": 2})["rooms"] == 1


def test_a_site_without_rooms_is_not_asked_about_them(conn, cfg, monkeypatch):
    asked = []

    def source(name, **marks):
        def collect(rooms, *_, **__):
            asked.append((name, rooms))
            return Found([], complete=True)
        return types.SimpleNamespace(collect=collect, **marks)

    monkeypatch.setattr(pipeline, "SOURCES", {"olx": source("olx", HAS_ROOMS=True), "lun": source("lun")})
    monkeypatch.setattr(budget, "due", lambda *_: True)
    pipeline.crawl(conn, cfg)
    assert ("olx", ROOM) in asked and ("lun", 1) in asked
    assert ("lun", ROOM) not in asked


# --------------------------------------------------------------------------
# Hiding, conditions and the price
# --------------------------------------------------------------------------

@pytest.mark.parametrize("ad,reason", [
    ({"title": "Підселення, здам кімнату в 2-кімнатній"}, None),
    ({"title": "Окрема кімната в гуртожитку"}, None),
    ({"price": 3000}, None),
    ({"price": 2000}, "not a monthly price"),
    ({"title": "Кімната подобово"}, "text: подобово"),
    ({"title": "Ліжко-місце в центрі"}, "text: ліжко-місц"),
    ({"description": "Ціна 3000 на тиждень"}, "text: 00 на тиждень"),
])
def test_words_that_hide_rooms_among_flats_do_not_hide_rooms(cfg, ad, reason):
    assert match.unfit(a_room(**ad), cfg) == reason


def test_the_same_words_still_hide_a_room_posted_as_a_flat(cfg):
    assert match.unfit(base_ad(title="Здам кімнату"), cfg) == "text: здам кімнату"
    assert match.unfit(base_ad(price=3000), cfg) == "not a monthly price"


def test_room_is_shown_only_to_those_who_look_for_one():
    flat_hunter, room_hunter = Prefs(rooms=[1, 4], price_max=20000), Prefs(rooms=[ROOM], price_max=20000)
    assert match.reject(a_room(), flat_hunter) == "rooms"
    assert match.reject(a_room(), room_hunter) is None
    assert match.reject(base_ad(), room_hunter) == "rooms"
    assert match.reject(base_ad(rooms=None), room_hunter) is None, "an unknown size is not a zero"


def test_false_is_not_a_room():
    assert Prefs.clean({"rooms": [0, 1]}).rooms == [0, 1]
    with pytest.raises(ValueError):
        Prefs.clean({"rooms": [False]})


def test_a_couple_does_not_call_about_a_room_for_one():
    couple = Prefs(rooms=[ROOM], price_max=20000, household=COUPLE)
    assert match.reject(a_room(title="Кімната для дівчини"), couple) == "single occupant only"
    assert match.reject(a_room(title="Кімната для пари"), couple) is None
    assert match.reject(a_room(description="Для дівчини або пари"), couple) is None
    # Friends take a room each, so each of them is one person
    friends = Prefs(rooms=[ROOM], price_max=20000, household=FRIENDS, people=2, separate=True)
    assert match.reject(a_room(title="Кімната для дівчини"), friends) is None


def test_utilities_of_a_room_are_for_one_person_and_friends_do_not_split_it(cfg):
    friends = Prefs(rooms=[ROOM, 3], price_max=20000, household=FRIENDS, people=3)
    ad = a_room(commission="немає")
    assert match.real_cost(ad, cfg) == 6000 + cfg["utilities_estimate"][ROOM]
    assert match.payers_of(ad, friends) == 1
    assert match.payers_of(base_ad(rooms=3), friends) == 3


def test_friends_do_not_lose_points_on_a_room(cfg):
    alone = Prefs(rooms=[ROOM], price_max=9000)
    friends = Prefs(rooms=[ROOM], price_max=9000, household=FRIENDS, people=3, separate=True)
    assert match.score(a_room(), friends, cfg) == match.score(a_room(), alone, cfg)


def test_layout_of_the_flat_says_nothing_about_the_room():
    assert layout.status(a_room(layout="Суміжна", separate_rooms="ні")) is None


# --------------------------------------------------------------------------
# The market
# --------------------------------------------------------------------------

def test_rooms_have_a_median_rent_and_no_price_per_metre():
    prices = market.survey(
        [a_room(price=5000 + i * 200, area=15, district=None) for i in range(12)]
        + [base_ad(price=18000 + i * 200, district=None) for i in range(12)])
    assert 5000 < prices.rent[(ROOM, None)] < 8000
    assert prices.rent[(1, None)] >= 18000, "cheap rooms do not pull the flats down"
    assert not [key for key in prices.per_m2 if key[0] == ROOM]
    assert market.versus(a_room(area=15), prices) is None


# --------------------------------------------------------------------------
# Duplicates
# --------------------------------------------------------------------------

SAME = {"price": 9000, "area": 20, "floor": 3, "street": "Зелена, 5", "photo_hash": "ff00ff00ff00ff00",
        "url": "https://x/same", "user_created": "2026-11-01T10:00:00+02:00"}


def test_a_room_is_never_a_copy_of_the_flat_it_is_in(conn):
    put(conn, id="olx:flat", **SAME)
    put(conn, id="olx:room", rooms=ROOM, **SAME)
    assert dedup.sweep(conn) == (0, 0)


def test_photos_shared_by_a_room_and_a_flat_are_not_stolen(conn):
    put(conn, id="olx:flat", **SAME | {"url": "https://x/1", "street": "Наукова, 1"})
    put(conn, id="olx:room", rooms=ROOM, **SAME)
    dedup.sweep(conn)
    assert not store.get_ad(conn, "olx:room")["risk_flags"]
    # Two different rooms under one picture are judged as before
    put(conn, id="olx:room2", rooms=ROOM, **SAME | {"url": "https://x/2", "price": 5000, "floor": 8})
    dedup.sweep(conn)
    assert dedup.STOLEN in store.get_ad(conn, "olx:room")["risk_flags"]
    assert not store.get_ad(conn, "olx:flat")["risk_flags"]


def test_two_listings_of_one_room_are_one(conn):
    put(conn, id="olx:1", rooms=ROOM, **SAME)
    put(conn, id="dimria:1", source="dimria", rooms=ROOM, **SAME | {"url": "https://y/1"})
    assert dedup.sweep(conn)[0] == 1


# --------------------------------------------------------------------------
# Whom they want and who lives there
# --------------------------------------------------------------------------

@pytest.mark.parametrize("text,cons", [
    ("Здам кімнату для дівчини", ["шукають дівчину"]),
    ("Візьму хлопця на підселення, який працює", ["шукають хлопця, який працює"]),
    ("Для дівчат або хлопців, студентів", []),
    ("Для дівчини, в іншій кімнаті проживає хлопець", ["шукають дівчину"]),
    ("Кімната вільна, в сусідній кімнаті живе дівчина", []),
    ("Для 1 особи.( дівчини)", ["шукають дівчину"]),
    ("Кімната в квартирі з господинею", ["з господарями"]),
    ("Оренда від господаря", []),
    ("Кімната прохідна", ["кімната прохідна"]),
    ("Кімната не прохідна", []),
    ("Підселення в кімнату до дівчини", ["шукають дівчину", "схоже, це місце в спільній кімнаті"]),
    ("Окрема кімната в гуртожитку", ["у гуртожитку"]),
])
def test_what_to_know_before_calling(text, cons):
    assert room.cons(a_room(description=text)) == cons


def test_living_without_the_owner_is_a_reason_for():
    assert room.pros(a_room(description="Квартира без господарів")) == ["без господарів"]
    assert room.cons(a_room(description="Квартира без господарів")) == []


def test_card_of_a_room(prefs):
    ad = a_room(area=14, floor=3, total_floors=9, description="Для дівчини", restrictions=room.WITH_OWNERS,
                url="https://x/1", days_listed=1)
    text = cards.card(ad | {"walk": None, "score": 50, "cost": 6800}, prefs)
    assert "Кімната" in text and "14 м²" in text and "3/9 поверх" in text
    assert "0 кімнат" not in text and "0-кімн" not in text
    assert text.index("шукають дівчину") < text.index("з господарями")


def test_model_reads_that_utilities_are_in_the_price():
    data = {"utilities": "входить"}
    llm._grounded(data, "К.п. враховані в оплату")
    assert data["utilities"] == "входить"


# --------------------------------------------------------------------------
# The chat and the page
# --------------------------------------------------------------------------

@pytest.mark.parametrize("rooms,n,words", [
    ([1], 3, "3 квартири"), ([ROOM], 1, "1 кімната"), ([ROOM], 5, "5 кімнат"), ([ROOM, 1], 2, "2 варіанти")])
def test_the_count_is_called_by_what_was_chosen(rooms, n, words):
    assert cards.flats(n, rooms) == words


def test_budget_buttons_of_a_room_are_all_different():
    for table in ({}, {(ROOM, None): 5500}):
        presets = screens.budget_presets(Prefs(rooms=[ROOM]), table)
        assert len(set(presets)) == len(presets) and presets[0] >= 2500


def test_a_room_is_chosen_in_the_chat(env, conn):  # noqa: F811
    flats(conn, 2)
    flats(conn, 1, id="olx:room", rooms=ROOM, price=6000, url="https://x/room")

    async def talk():
        user = person(env)
        await user.send("/start")
        await user.click(Go(to="rooms", flow=ONBOARDING).pack())
        await user.click(Pick(step="rooms", value="0", flow=ONBOARDING).pack())
        await user.click(Go(to="budget", flow=ONBOARDING).pack())
        await user.send("7000")
    asyncio.run(talk())
    assert saved_prefs(conn).rooms == [ROOM]
    assert "кімната" in screens.summary(saved_prefs(conn))


def test_only_those_who_look_for_a_room_get_one(conn, cfg):
    flats(conn, 1, id="olx:room", rooms=ROOM, price=6000)
    assert [ad["id"] for ad in delivery.matches(conn, cfg, Prefs(rooms=[ROOM], price_max=9000))] == ["olx:room"]
    assert not delivery.matches(conn, cfg, Prefs(rooms=[1], price_max=9000))


def test_the_page_gets_rooms_with_their_median(ask, conn):  # noqa: F811
    for i in range(12):
        flats(conn, 1, id=f"olx:r{i}", rooms=ROOM, price=6000, url=f"https://x/r{i}", area=12 + i,
              description="Для дівчини, без господарів")
    only_rooms = FILTERS | {"rooms": [ROOM], "price_min": None, "price_max": 9000}
    (_, saved), (_, me), (_, page) = ask(
        ("POST", "/api/prefs", only_rooms), ("GET", "/api/me"), ("GET", "/api/ads"))
    assert saved["count"] == page["total"] > 0
    assert me["prefs"]["rooms"] == [ROOM] and me["medians"][str(ROOM)] == 6000
    ad = page["items"][0]
    assert ad["rooms"] == ROOM and ad["market"] is None
    assert "шукають дівчину" in json.dumps(ad, ensure_ascii=False)
