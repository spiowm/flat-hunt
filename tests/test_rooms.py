"""A room is a flat with zero rooms, and zero is an answer, not a missing value."""

import pytest

from flathunt import llm, room
from flathunt.prefs import ROOM

from .conftest import base_ad
from .test_bot import env, flats, person, saved_prefs  # noqa: F401
from .test_web import FILTERS, ask  # noqa: F401


def a_room(**over):
    return base_ad(**({"rooms": ROOM, "price": 6000, "area": None} | over))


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
