"""Selection rules measured on the live database: what is hidden from everybody, and what is not."""
from datetime import UTC, datetime, timedelta

import pytest

from flathunt import dedup, layout, match, risk, store
from flathunt.prefs import Prefs

from .conftest import base_ad, put


def _ago(days):
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def _sell(conn, seller, count, price, days, account=400, prefix="olx"):
    ids = [put(conn, id=f"{prefix}:{seller}{i}", url=f"https://olx.ua/d/{seller}{i}", price=price + i * 10,
               area=40.0, user_id=str(seller), user_created=_ago(account)) for i in range(count)]
    conn.execute(f"UPDATE ads SET days_listed = ? WHERE id IN ({','.join('?' * count)})", (days, *ids))
    return ids


def _levels(conn, ids):
    return {conn.execute("SELECT risk_level FROM ads WHERE id = ?", (i,)).fetchone()[0] for i in ids}


def test_a_seller_of_many_old_cheap_flats_is_hidden(conn):
    _sell(conn, 1, 30, 20000, 5)
    farm = _sell(conn, 2, 12, 15000, 220)
    agency = _sell(conn, 3, 12, 24000, 220)          # old, but asks more than the others
    quick = _sell(conn, 4, 12, 15000, 9)             # cheap, but they do get taken
    few = _sell(conn, 5, 4, 15000, 220)
    copy = put(conn, id="lun:7", source="olx.ua", price=15000, area=40.0, user_id="2")
    namesake = put(conn, id="dimria:7", price=15000, area=40.0, user_id="2")
    risk.corpus_flags(conn)
    assert _levels(conn, [*farm, copy]) == {"high"}
    assert _levels(conn, [*agency, *quick, *few, namesake]) == {None}
    assert not {r["id"] for r in store.live_ads(conn)} & {*farm, copy}


def test_a_crowd_of_flats_from_a_new_account_is_hidden(conn):
    scheme = _sell(conn, 1, 9, 15000, 5, account=40)
    agent = _sell(conn, 2, 5, 15000, 5, account=40)
    settled = _sell(conn, 3, 9, 15000, 5, account=100)
    risk.corpus_flags(conn)
    assert _levels(conn, scheme) == {"high"}
    assert _levels(conn, [*agent, *settled]) == {"medium"}


def test_a_copy_of_a_hidden_listing_is_hidden_with_it(conn):
    link = "https://www.olx.ua/d/uk/obyavlenie/flat-IDabc.html"
    put(conn, id="olx:1", url=link + "?reason=x")
    put(conn, id="lun:1", source="olx.ua", url=link)
    put(conn, id="lun:2", source="olx.ua", url=link, rooms=0)       # a room there is another offer
    put(conn, id="olx:2", url="https://www.olx.ua/d/uk/obyavlenie/other-IDx.html", area=70)
    put(conn, id="lun:3", source="olx.ua", url="https://www.olx.ua/d/uk/obyavlenie/new-IDn.html", area=90)
    put(conn, id="olx:3", url="https://www.olx.ua/d/uk/obyavlenie/new-IDn.html", area=90)
    conn.execute("UPDATE ads SET unfit = 'listed 400 days, bait' WHERE id = 'olx:1'")
    conn.execute("UPDATE ads SET unfit = 'not checked yet' WHERE id = 'olx:3'")
    dedup.sweep(conn)
    assert {r["id"] for r in store.live_ads(conn)} == {"lun:2", "olx:2", "lun:3"}


@pytest.mark.parametrize("text, hidden", [
    ("Наразі квартира не придатна для житла, можна як склад", True),
    ("Квартира 54 кв.м, 4 поверх.\n0 - цикл.", True),
    ("Здається квартира під ремонт, цокольний поверх", True),
    ("Квартира під офіс, як нежитлове приміщення", True),
    ("Оренда квартири на Новий Рік 2027", True),
    ("Оренда кімнат в особняку, в інших кімнатах є орендарі", True),
    ("Без ремонту, стан житловий, здаю місцевим", False),
    ("Простора квартира, можна під офіс", False),
    ("Комерційний тариф на електроенергію", False),
])
def test_places_nobody_can_live_in_are_hidden(cfg, text, hidden):
    assert bool(match.unfit(base_ad(description=text), cfg)) is hidden


def test_the_state_of_repair_is_read_from_its_field_too(cfg):
    assert match.unfit(base_ad(renovation="Під чистову обробку"), cfg)
    assert not match.unfit(base_ad(renovation="Житловий стан"), cfg)


def test_towns_around_are_not_lviv(cfg):
    assert match.unfit(base_ad(city="Винники"), cfg)
    for city in ("Львів", "Сокільники", None):
        assert match.unfit(base_ad(city=city), cfg) is None


@pytest.mark.parametrize("who, text, welcome", [
    ("couple", "Квартира вільна, тільки для однієї людини. Без тварин", False),
    ("couple", "Маленька квартира для 1го працюючого чоловіка", False),
    ("couple", "Чудова квартира, розглянемо лише 1 працюючу особу", False),
    ("friends", "Розглядають одну особу або пару", False),
    ("couple", "Розглядають одну особу або пару", True),
    ("solo", "Тільки для однієї людини", True),
    ("friends", "Ідеально підійде для однієї людини або пари", True),       # praise, not a condition
    ("friends", "Розглядають пару, одну особу або двох дівчат", True),
    ("couple", "Опалення індивідуальне, лише одна кімната", True),
])
def test_a_flat_for_one_person_in_other_words(who, text, welcome):
    prefs = Prefs(rooms=[1], price_max=15000)
    prefs.set_household(who)
    assert (match.reject(base_ad(description=text), prefs) is None) == welcome


@pytest.mark.parametrize("text, expected", [
    ("Санвузол: роздільний (ванна 4 м², туалет 1 м²)", None),
    ("Окрема кухня, роздільний санвузол", None),
    ("Кімнати та санвузол роздільні", layout.YES),
    ("Санвузол і кімнати роздільні", layout.YES),
    ("Роздільні кімнати, санвузол суміжний", layout.YES),
])
def test_a_separate_toilet_does_not_make_separate_rooms(text, expected):
    assert layout.status(base_ad(rooms=2, description=text)) == expected


@pytest.mark.parametrize("rooms, text, expected", [
    (2, "Дві окремі кімнати і кухня-студія", layout.YES),
    (3, "Планування: 3 окремі кімнати, кухня", layout.YES),
    (3, "Дві окремі спальні, простора вітальня", None),
    (2, "Окрема кімната для гостей", None),
])
def test_rooms_counted_as_separate(rooms, text, expected):
    assert layout.status(base_ad(rooms=rooms, area=80.0, description=text)) == expected


def _shown_together(conn, a, b):
    """How many cards two listings of the third floor on one street make."""
    for i, ad in enumerate((a, b)):
        put(conn, **{"id": f"olx:{i}", "url": f"https://x/{i}", "street": "Пекарська", "floor": 3, "total_floors": 6,
                     "price": 80944, "area": 75.0} | ad)
    dedup.sweep(conn)
    return len(store.live_ads(conn))


@pytest.mark.parametrize("a, b, cards", [
    ({}, {"price": 80677, "street": "вул. Пекарська, 65-В"}, 1),      # another dollar rate, 500 UAH step crossed
    ({"area": 75.4}, {"area": 75.6}, 1),
    ({"area": 75}, {"area": 76}, 1),
    ({"area": 75}, {"area": 76, "total_floors": 10}, 2),
    ({"area": 75, "user_id": "7"}, {"area": 76, "user_id": "7"}, 2),
    ({}, {"price": 78000}, 2),
    ({}, {"floor": 4}, 2),
    ({"street": "Пекарська, 1"}, {"street": "Пекарська, 2"}, 2),
])
def test_two_listings_of_one_flat_by_numbers(conn, a, b, cards):
    assert _shown_together(conn, a, b) == cards


TEXT = "Пропонуємо в оренду простору квартиру з дизайнерським ремонтом у новобудові. " * 3


@pytest.mark.parametrize("a, b, cards", [
    ({"street": "Джорджа Вашингтона"}, {"street": "Галицькі Пасіки, 72", "price": 78000}, 1),
    ({"description": "Коротко про квартиру"}, {"description": "Коротко про квартиру", "street": "Зелена"}, 2),
    ({}, {"street": "Зелена", "floor": 5}, 2),
    ({}, {"street": "Зелена", "area": 60}, 2),
    ({"user_id": "7"}, {"street": "Зелена", "area": 73, "user_id": "7"}, 2),     # two studios of one agent
])
def test_one_description_on_one_floor_is_one_flat(conn, a, b, cards):
    assert _shown_together(conn, {"description": TEXT} | a, {"description": TEXT.upper()} | b) == cards


@pytest.mark.parametrize("data", [
    [1], None, "x", 5,
    {"quality": []}, {"household": {}}, {"schedule": None},
    {"rooms": [1.0]}, {"rooms": [True]}, {"rooms": [[1]]}, {"rooms": "12"}, {"districts": ["Галицький", {}]},
    {"price_max": float("nan")}, {"price_max": float("inf")}, {"price_max": True}, {"place_lat": "49.8"},
])
def test_preferences_out_of_range_are_refused(data):
    with pytest.raises(ValueError):
        Prefs.clean(data)


def test_preferences_are_put_in_order():
    prefs = Prefs.clean({"rooms": [2, 1, 2], "price_min": 20000, "price_max": 9000, "max_walk": 30})
    assert (prefs.rooms, prefs.price_min, prefs.price_max, prefs.max_walk) == ([1, 2], 9000, 20000, None)


def test_ranking_takes_rows_and_dicts_alike(conn, cfg):
    put(conn, title="Квартира для сім’ї", description="Євроремонт", area=40.0)
    rows, prefs = store.live_ads(conn), Prefs(rooms=[1], price_max=15000)
    assert match.rank(rows, prefs, cfg) == match.rank([dict(r) for r in rows], prefs, cfg)
    assert match.rank(rows, prefs, cfg)[0]["title"] == "Квартира для сім’ї"


@pytest.mark.parametrize("text, pets, kids", [
    ("Ціна 600 $. Без домашніх тварин.", False, True),
    ("Без дітей та домашніх тварин", False, False),
    ("Орендарів без тварин і дітей", False, False),
    ("Без дітей. Можна з песиками", True, False),
    ("Без тварин, можна з дітьми від 6 років", False, True),
    ("Без тваринок та малих дітей", False, True),
    ("Без шкідливих звичок, можна з тваринами й дітьми", True, True),
])
def test_children_and_pets_refused_in_the_text(text, pets, kids):
    owner, family = Prefs(rooms=[1], price_max=15000, pets=True), Prefs(rooms=[1], price_max=15000)
    family.set_household("family")
    ad = base_ad(description=text, pets=None, kids=None)
    assert (match.reject(ad, owner) is None, match.reject(ad, family) is None) == (pets, kids)
