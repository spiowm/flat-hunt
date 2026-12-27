"""Where the flat is: reading an address, finding its point, finding a place for a person."""

import pytest

from flathunt import geo


@pytest.mark.parametrize("raw,kind", [
    ("Плугова вулиця", "вулиця"), ("Природна вулиця", "вулиця"), ("Промислова", "вулиця"), ("провулок Тихий", "вулиця"),
    ("пл.", "площа"), ("площа Ринок", "площа"), ("пр.", "проспект"), ("пр-т", "проспект"), ("Свободи просп.", "проспект"),
])
def test_kind_is_a_word_and_not_a_beginning(raw, kind):
    """"Плугова" was a square, and ten flats on it had no address."""
    assert geo.kind_of(raw) == kind
