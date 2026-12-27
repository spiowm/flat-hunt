"""A room is a flat with zero rooms, and zero is an answer, not a missing value."""


from flathunt import llm

from .test_bot import env, flats, person, saved_prefs  # noqa: F401
from .test_web import FILTERS, ask  # noqa: F401


def test_model_reads_that_utilities_are_in_the_price():
    data = {"utilities": "входить"}
    llm._grounded(data, "К.п. враховані в оплату")
    assert data["utilities"] == "входить"
