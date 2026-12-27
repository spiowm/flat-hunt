"""Rules checked against a full crawl of Lviv: 3447 listings on 27 December 2026.

The examples are real titles and numbers. Each rule was read against every
listing it touched, and the ones that hid good flats were changed.
"""
from datetime import UTC, datetime, timedelta

import pytest

from flathunt import dimria, geo, llm, match, pipeline, risk, store
from flathunt.bot import screens
from flathunt.market import Market, versus
from flathunt.prefs import FAMILY, FRIENDS, SOLO, Prefs

from .conftest import base_ad, put


def years_ago(n):
    return (datetime.now(UTC) - timedelta(days=365 * n + 5)).isoformat()


@pytest.mark.parametrize("ad", [
    {"title": "Здам в оренду комірку на вул. Шевченка 19", "price": 1500},
    {"title": "Найкраща комора в ЖК «Семицвіт»", "price": 4500},
    {"title": "Оренда 1к квартири(підселення) по вул. Наукова", "price": 6000},
    {"title": "Оренда кімнати для хлопця в 3 кімн квартирі", "price": 6000},
    {"title": "оренда 1 кім (гуртожиток)", "price": 13500},
    {"title": "Бережанська вул., 18", "description": "Квартира на подобову здачу", "price": 2000},
])
def test_what_is_not_a_flat_is_hidden_from_everybody(cfg, ad):
    assert match.unfit(base_ad(**ad), cfg)


@pytest.mark.parametrize("title", [
    "Оренда 1кім+кухня студіо НОВОБУД вул.Зелена гардероб комора",
    "Довгострокова оренда 1 кімната квартира.Центр",
    "Оренда сучасної 1к з паркомісцем. Варшавська",
    "Оренда квартири 1 кімнати. Недорого",
])
def test_ordinary_flats_with_similar_words_stay(cfg, title):
    assert match.unfit(base_ad(title=title, price=20000), cfg) is None


def test_old_listing_is_bait_unless_an_established_owner_renews_it(cfg):
    old = {"days_listed": 600}
    assert match.unfit(base_ad(is_business=1, **old), cfg)
    assert match.unfit(base_ad(is_business=0, **old), cfg), "nothing is known about the account"
    assert match.unfit(base_ad(is_business=0, user_created=years_ago(5), **old), cfg) is None


def test_low_price_alone_is_a_find_and_not_a_warning():
    """The median is set by new buildings, so 92 honest old flats were marked."""
    cheap = {"price": 11000, "area": 50, "photos": 5, "user_created": years_ago(3)}
    assert risk.flags(base_ad(**cheap), 500) == [risk.CHEAP]
    assert risk.level([risk.CHEAP]) == "low"
    assert risk.level([risk.CHEAP, "акаунту 2 міс."]) == "medium"
    assert risk.level(["акаунту лише 5 дн."]) == "high"


def test_copy_on_lun_does_not_escape_the_account_check(conn, cfg):
    """The original was hidden for its new account, and the copy was shown."""
    today = datetime.now(UTC).isoformat()
    put(conn, id="olx:1", url="https://www.olx.ua/d/uk/obyavlenie/x-ID1.html", user_id="7", user_created=today)
    put(conn, id="lun:1", source="olx.ua", url="https://www.olx.ua/d/uk/obyavlenie/x-ID1.html?utm=lun")
    pipeline.judge(conn, cfg)
    assert store.live_ads(conn) == []


def test_unreal_price_does_not_top_the_list(cfg):
    """4500 for two rooms on Svobody avenue was the price of New Year's Eve."""
    bargain = base_ad(price=4500, area=45, photos=5)
    bargain["risk_flags"] = "; ".join(risk.flags(bargain, 480))
    bargain["risk_level"] = risk.level([bargain["risk_flags"]])
    assert bargain["risk_level"] == "medium"
    prefs = Prefs(rooms=[1], price_max=20000)
    assert match.score(bargain, prefs, cfg) < match.score(base_ad(price=15000, photos=5), prefs, cfg)


def test_another_flag_never_lowers_the_risk(conn):
    put(conn, id="olx:1", risk_flags="акаунту 2 дн.", risk_level="high")
    risk.mark(conn, store.get_ad(conn, "olx:1"), "ще щось", "medium")
    assert store.get_ad(conn, "olx:1")["risk_level"] == "high"


def test_point_outside_the_city_is_not_trusted(conn, cfg):
    """DIM.RIA put a flat on Lychakivska thirty kilometres away from Lviv."""
    pipeline.save(conn, [base_ad(street="Личаківська", lat=50.1051, lon=24.3454, coords_from_source=True)], cfg)
    ad = store.get_ad(conn, "olx:1")
    assert (ad["street"], ad["lat"]) == ("Личаківська", None)


def test_neighbourhood_is_replaced_by_the_district_around_it(conn):
    assert dimria.normalize({"realty_id": 1, "district_name_uk": "Сихів"})["district"] is None
    for i in range(6):
        put(conn, id=f"lun:{i}", lat=49.80 + i / 1000, lon=24.05, district="Сихівський", street_conf="вул+буд")
        put(conn, id=f"lun:9{i}", lat=49.86 + i / 1000, lon=24.02, district="Шевченківський", street_conf="вул+буд")
    put(conn, id="dimria:1", lat=49.801, lon=24.051, street_conf="вул")
    put(conn, id="dimria:2", lat=49.86, lon=24.02, street_conf="район")
    pipeline.name_districts(conn)
    assert store.get_ad(conn, "dimria:1")["district"] == "Сихівський"
    assert store.get_ad(conn, "dimria:2")["district"] is None, "a district centre is not evidence"


def test_model_does_not_invent_the_absence_of_a_generator():
    data = {"backup_power": "немає"}
    llm._grounded(data, "Вартість: 34 000 грн на місяць + комунальні послуги")
    assert data["backup_power"] == "невідомо"


@pytest.mark.parametrize("household,text,why", [
    (FRIENDS, "Шукаємо сімейну пару, для пари", "couple or single person only"),
    (SOLO, "Тільки для сім'ї", "families only"),
    (FAMILY, "Здається для однієї особи", "single occupant only"),
])
def test_landlord_wants_somebody_else(household, text, why):
    prefs = Prefs(rooms=[1], price_max=20000, household=household)
    assert match.reject(base_ad(description=text), prefs) == why


def test_silence_about_a_condition_never_rejects():
    picky = Prefs(rooms=[1], price_max=20000, pets=True, no_fee=True, power=True)
    assert match.reject(base_ad(), picky) is None
    assert match.reject(base_ad(pets="ні"), picky) == "no pets"
    assert match.reject(base_ad(commission="повна"), picky) == "agency fee"


def test_friends_split_the_cost_and_a_family_does_not(cfg):
    ad = base_ad(price=24000, rooms=3, commission="повна", utilities="окремо")
    whole = 24000 + 3000 + 2000
    assert match.real_cost(ad, cfg, Prefs(household=FAMILY, people=4).payers) == whole
    assert match.real_cost(ad, cfg, Prefs(household=FRIENDS, people=3).payers) == pytest.approx(whole / 3, abs=50)


def test_estimate_filters_softer_than_a_route(cfg):
    """A flat half an hour away by the estimate may be twenty five minutes by the route."""
    prefs = Prefs(rooms=[1], price_max=20000, place_lat=49.8355, place_lon=24.0149, max_walk=30)
    lat = 49.8355 + 0.0172                                 # about 1.9 km to the north
    ad = base_ad(lat=lat, lon=24.0149, street_conf="вул+буд")
    assert geo.estimate_walk(lat, 24.0149, 49.8355, 24.0149) > 30
    assert match.rank([ad], prefs, cfg)
    assert not match.rank([ad], prefs, cfg, {"olx:1": 33}), "the route is exact, so is the limit"


def test_budget_buttons_follow_the_market():
    prefs = Prefs(rooms=[1])
    assert screens.budget_presets(prefs, {(1, None): 26000}) == [13000, 17000, 21000, 26000, 31000, 39000]
    assert screens.budget_presets(prefs, {}) == screens.budget_presets(prefs)


def test_comparison_with_the_district_and_with_the_city():
    prices = Market(per_m2={(1, "Галицький"): 500, (1, None): 625})
    ad = base_ad(price=15000, area=40, district="Галицький")
    assert versus(ad, prices) == (-25, True, 20000)
    assert versus(ad | {"district": "Сихівський"}, prices) == (-40, False, 25000)
    assert versus(ad | {"rooms": 2}, prices) is None
    assert versus(ad | {"area": 24}, prices) == (25, True, 12000), "a small flat is compared with small ones"
