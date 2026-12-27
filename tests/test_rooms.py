"""A room is a flat with zero rooms, and zero is an answer, not a missing value."""

import pytest

from flathunt import dedup, layout, llm, market, match, room, store
from flathunt.prefs import COUPLE, FRIENDS, ROOM, Prefs

from .conftest import base_ad, put
from .test_bot import env, flats, person, saved_prefs  # noqa: F401
from .test_web import FILTERS, ask  # noqa: F401


def a_room(**over):
    return base_ad(**({"rooms": ROOM, "price": 6000, "area": None} | over))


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


def test_model_reads_that_utilities_are_in_the_price():
    data = {"utilities": "входить"}
    llm._grounded(data, "К.п. враховані в оплату")
    assert data["utilities"] == "входить"
