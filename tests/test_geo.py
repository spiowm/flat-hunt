"""Where the flat is: reading an address, finding its point, finding a place for a person."""

import pytest

from flathunt import geo


def street(title, description=""):
    return geo.extract_street(title, description)[:2]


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


@pytest.mark.parametrize("raw,kind", [
    ("Плугова вулиця", "вулиця"), ("Природна вулиця", "вулиця"), ("Промислова", "вулиця"), ("провулок Тихий", "вулиця"),
    ("пл.", "площа"), ("площа Ринок", "площа"), ("пр.", "проспект"), ("пр-т", "проспект"), ("Свободи просп.", "проспект"),
])
def test_kind_is_a_word_and_not_a_beginning(raw, kind):
    """"Плугова" was a square, and ten flats on it had no address."""
    assert geo.kind_of(raw) == kind
