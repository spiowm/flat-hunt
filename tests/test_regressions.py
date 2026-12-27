"""Tests for the bug classes that actually happened.

Every case here is a regression that reached production and cost either
a missed flat or a wrong recommendation. They are written against the
failure, not against the happy path.
"""
from datetime import UTC, datetime, timedelta

import pytest

from flathunt import alive, dedup, dimria, geo, layout, llm, lun, match, olx, risk, store
from flathunt.bot import cards
from flathunt.prefs import FRIENDS, Prefs

from .conftest import base_ad, put

# --------------------------------------------------------------------------
# The collector used to wipe enrichment it knows nothing about
# --------------------------------------------------------------------------

def test_collector_pass_does_not_erase_enrichment(conn):
    store.upsert(conn, base_ad(street="Менцинського, 3", street_conf="модель+буд", phone="380670000000"))
    conn.commit()
    # a fresh collector object knows none of that
    store.upsert(conn, base_ad(street=None, street_conf=None, phone=None))
    conn.commit()

    row = conn.execute("SELECT * FROM ads WHERE id = 'olx:1'").fetchone()
    assert row["street"] == "Менцинського, 3"
    assert row["phone"] == "380670000000"


def test_clearable_fields_still_reset(conn):
    store.upsert(conn, base_ad(unfit="text: подобово", risk_level="high", dup_of="olx:9"))
    conn.commit()
    store.upsert(conn, base_ad(unfit=None, risk_level=None))
    conn.commit()

    row = conn.execute("SELECT * FROM ads WHERE id = 'olx:1'").fetchone()
    assert row["unfit"] is None, "a lifted rejection must be written"
    assert row["risk_level"] is None
    assert row["dup_of"] == "olx:9", "dup_of is decided elsewhere and must survive"


# --------------------------------------------------------------------------
# Disappearance detection wiped a whole new source
# --------------------------------------------------------------------------

def misses(conn):
    return {r["id"]: r["misses"] or 0 for r in conn.execute("SELECT id, misses FROM ads")}


def test_missing_counter_is_scoped_to_source(conn):
    put(conn, id="olx:1")
    put(conn, id="lun:1", source="rieltor.ua")
    # an OLX pass that saw only its own ad must not blame the LUN one
    for _ in range(3):
        store.mark_missing(conn, "olx", 1, ["olx:1"])
    assert misses(conn)["lun:1"] == 0


def test_missing_counter_is_scoped_to_the_room_count(conn):
    """One crawl covers one room count, so it proves nothing about the others."""
    put(conn, id="lun:a", rooms=1)
    put(conn, id="lun:b", rooms=2)
    for _ in range(3):
        store.mark_missing(conn, "lun", 1, ["lun:a"])
    assert misses(conn) == {"lun:a": 0, "lun:b": 0}


def test_ad_absent_twice_is_marked_gone(conn):
    put(conn, id="olx:1")
    put(conn, id="olx:2")
    for _ in range(2):
        store.mark_missing(conn, "olx", 1, ["olx:1"])
    assert misses(conn)["olx:1"] == 0
    assert misses(conn)["olx:2"] >= store.MISS_LIMIT


def test_returning_ad_clears_the_miss(conn):
    put(conn, id="olx:2")
    store.mark_missing(conn, "olx", 1, ["olx:1"])
    store.mark_missing(conn, "olx", 1, ["olx:2"])
    assert misses(conn)["olx:2"] == 0


def test_empty_crawl_counts_nothing(conn):
    put(conn, id="olx:1")
    for _ in range(3):
        store.mark_missing(conn, "olx", 1, [])
    assert misses(conn)["olx:1"] == 0


@pytest.mark.parametrize("complete,expected", [(False, 0), (True, store.MISS_LIMIT)])
def test_partial_pass_must_not_declare_the_rest_gone(conn, cfg, monkeypatch, complete, expected):
    """A shallow crawl sees the first page and is no reason to hide the rest.

    Two shallow passes were enough for everything that did not fit on the
    first pages to cross the threshold and vanish for fifty minutes every hour.
    """
    from flathunt import pipeline
    from flathunt.found import Found
    for i in range(10):
        put(conn, id=f"lun:{i}", source="rieltor.ua")

    class Source:
        @staticmethod
        def collect(rooms, cfg, conn, deep):
            return Found([base_ad(id="lun:0", source="rieltor.ua")] if rooms == 1 else [], complete)

    monkeypatch.setattr(pipeline, "SOURCES", {"lun": Source})
    for _ in range(2):
        pipeline.crawl(conn, cfg)
    assert misses(conn) == {"lun:0": 0} | {f"lun:{i}": expected for i in range(1, 10)}


# --------------------------------------------------------------------------
# Deduplication used to throw away what the copy knew
# --------------------------------------------------------------------------

def test_canonical_inherits_missing_fields_from_duplicate(conn):
    put(conn, id="olx:1", url="https://x/1", street="Зелена", street_conf="вул", lat=49.8, lon=24.0)
    put(conn, id="lun:1", source="olx.ua", url="https://x/1", phone="380670000000",
        photo_rooms="кухня, санвузол")
    dedup.sweep(conn)
    can = store.get_ad(conn, "olx:1")
    assert can["phone"] == "380670000000"
    assert can["photo_rooms"] == "кухня, санвузол"


def test_exact_coordinates_replace_a_street_level_guess(conn):
    put(conn, id="olx:1", url="https://x/1", street="Зелена", street_conf="вул", lat=49.80, lon=24.00)
    put(conn, id="lun:1", source="olx.ua", url="https://x/1", street="Зелена, 5",
        street_conf="вул+буд", lat=49.845, lon=24.016)
    dedup.sweep(conn)
    can = store.get_ad(conn, "olx:1")
    assert can["street_conf"] == "вул+буд"
    assert can["lat"] == pytest.approx(49.845)


def test_owner_listing_wins_over_agency_copy(conn):
    put(conn, id="olx:1", is_business=1, street="Зелена", floor=2)
    put(conn, id="olx:2", is_business=0, street="Зелена", floor=2)
    dedup.sweep(conn)
    assert store.get_ad(conn, "olx:2")["dup_of"] is None, "the owner listing must stay canonical"
    assert store.get_ad(conn, "olx:1")["dup_of"] == "olx:2"


def test_two_copies_never_hide_each_other(conn):
    """Three independent passes used to point copies at one another, and the
    flat disappeared from the lists completely."""
    put(conn, id="olx:1", url="https://x/1", street="Зелена", floor=2, photo_hash="ffff0000ffff0000")
    put(conn, id="lun:1", source="olx.ua", url="https://x/1", is_business=0, photo_hash="ffff0000ffff0000")
    put(conn, id="dimria:1", source="dimria", url="https://y/1", street="Зелена", floor=2)
    for _ in range(3):
        dedup.sweep(conn)
        assert len(store.live_ads(conn)) == 1


def test_stolen_photos_are_hidden(conn):
    """The level was once written in Ukrainian while the filter looked for the
    English word, so listings with stolen photos were sent out as usual."""
    young = (datetime.now(UTC) - timedelta(days=200)).isoformat()
    put(conn, id="olx:1", area=65, floor=6, price=27000, user_created=young, photo_hash="ffff0000ffff0000")
    put(conn, id="olx:2", area=90, floor=4, price=23400, user_created=young, photo_hash="ffff0000ffff0000")
    assert dedup.sweep(conn) == (0, 2)
    assert store.live_ads(conn) == []


def test_agencies_describing_one_flat_differently_are_not_thieves(conn):
    """A full crawl marked forty listings as stolen, and every one was the same
    flat with another street, area or number of rooms."""
    put(conn, id="olx:1", street="Пасічна", rooms=1, area=57, floor=2, price=35930, photo_hash="c0f0ff69253ffec3")
    put(conn, id="lun:1", street="Рудакі, 5", rooms=2, area=57, floor=2, price=35811, photo_hash="c4f0ffe9253ffec3")
    assert dedup.sweep(conn) == (1, 0)


def test_one_photo_for_a_whole_building_is_only_a_remark(conn):
    old = "2017-11-11T00:00:00+00:00"
    put(conn, id="olx:1", area=47, floor=3, price=31478, user_created=old, photo_hash="ffff0000ffff0000")
    put(conn, id="olx:2", area=40, floor=2, price=31478, user_created=old, photo_hash="ffff0000ffff0000")
    dedup.sweep(conn)
    assert {a["risk_level"] for a in store.live_ads(conn)} == {"medium"}


# --------------------------------------------------------------------------
# Hard conditions
# --------------------------------------------------------------------------

def test_price_outside_the_current_band_is_rejected(prefs):
    assert match.reject(base_ad(price=14000), prefs) == "over budget"
    assert match.reject(base_ad(price=5000), prefs) == "under budget"


def test_other_room_count_is_rejected(prefs):
    assert match.reject(base_ad(rooms=3), prefs) == "rooms"


def test_fresh_seller_account_is_unfit_for_everybody(cfg):
    ad = base_ad(user_created=datetime.now(UTC).isoformat())
    assert "account" in (match.unfit(ad, cfg) or "")


def test_district_point_never_triggers_a_distance_rejection(prefs):
    prefs.max_walk = 40
    assert match.reject(base_ad(street_conf="район"), prefs, walk=120) is None
    assert match.reject(base_ad(street_conf="вул+буд"), prefs, walk=120) == "too far"


# --------------------------------------------------------------------------
# Street parsing
# --------------------------------------------------------------------------

@pytest.mark.parametrize("declined,nominative", [
    ("Садовій", "Садова"), ("Замарстинівській", "Замарстинівська"),
    ("Личаківській", "Личаківська"), ("Пороховій", "Порохова"),
])
def test_locative_street_is_converted_back(declined, nominative):
    assert geo.undecline(declined) == nominative


def test_nominative_street_is_left_alone():
    assert geo.undecline("Наливайка") is None


def test_street_type_is_preserved():
    _, _, _, kind = geo.extract_street("Оренда 1 кім на пр. Шевченка. Центр", "")
    assert kind == "проспект", "avenue and street are different places"


def test_stored_address_is_used_when_the_regex_fails():
    assert geo._split_stored("Менцинського, 3") == ("Менцинського", "3")


# --------------------------------------------------------------------------
# LUN parsing
# --------------------------------------------------------------------------

def test_lun_address_accepts_only_its_own_format():
    assert lun._street({"header": "Варшавська вул., 201-А"}) == ("Варшавська, 201-А", "вул+буд")
    # a title from another site must never land in the street column
    assert lun._street({"header": "Вільна 2 кімнатна квартира у центрі"}) == (None, None)


def test_lun_price_is_converted_to_hryvnia(monkeypatch):
    monkeypatch.setattr(lun, "_rates", {"uah": 1.0, "usd": 40.0})
    assert lun._price_uah({"price": 500, "currency": "usd"}) == 20000
    assert lun._price_uah({"price": 15000, "currency": "uah"}) == 15000


def test_lun_commission_is_read_from_the_rate():
    assert lun._commission({"withoutCommission": True}) == "немає"
    assert lun._commission({"commissionRate": 100, "commissionType": "%"}) == "повна"
    assert lun._commission({"commissionRate": 50, "commissionType": "%"}) == "половина"


def test_lun_commission_given_as_a_sum(monkeypatch):
    """The unit is a percent, hryvnias or dollars, and "100 $" really means 100 %."""
    monkeypatch.setattr(lun, "_rates", {"uah": 1.0, "usd": 40.0})
    card = {"price": 20000, "currency": "uah"}
    assert lun._commission(card | {"commissionRate": 20000, "commissionType": "грн"}) == "повна"
    assert lun._commission(card | {"commissionRate": 250, "commissionType": "$"}) == "половина"
    assert lun._commission(card | {"commissionRate": 100, "commissionType": "$"}) == "повна"


def test_lun_point_of_an_olx_listing_is_not_an_address(monkeypatch):
    """For cards taken from OLX the point is the district centre: 545 of 893
    shared it with other flats, and walking minutes were counted from it."""
    monkeypatch.setattr(lun, "_rates", {"uah": 1.0})
    card = {"id": 1, "location": [24.0, 49.8], "header": "Затишна квартира", "price": 10000,
            "roomCount": 1, "site": {"displayName": "olx.ua"},
            "geoEntities": [{"type": "street", "name": "вулиця Зелена"}, {"type": "district", "name": "Галицький"}]}
    ad = lun.normalize(card)
    assert (ad["lat"], ad["street"], ad["street_conf"]) == (None, "Зелена", "вул")
    card["geoEntities"].append({"type": "house", "name": "5"})
    ad = lun.normalize(card)
    assert (ad["lat"], ad["street"], ad["street_conf"]) == (49.8, "Зелена, 5", "вул+буд")


# --------------------------------------------------------------------------
# Model claims must be grounded in the text
# --------------------------------------------------------------------------

def test_unsupported_claims_are_dropped():
    data = {"commission": "немає", "utilities": "входить", "backup_power": "є"}
    llm._grounded(data, "Затишна квартира в центрі, поруч парк.")
    assert data["commission"] == "невідомо"
    assert data["utilities"] == "невідомо"
    assert data["backup_power"] == "невідомо"


def test_supported_claims_survive():
    data = {"commission": "немає", "utilities": "окремо", "backup_power": "є"}
    llm._grounded(data, "Без комісії. Комунальні окремо за лічильником. Є генератор.")
    assert data == {"commission": "немає", "utilities": "окремо", "backup_power": "є"}


def test_owner_listing_justifies_no_commission():
    data = {"commission": "немає"}
    llm._grounded(data, "Здається квартира в центрі.", is_business=0)
    assert data["commission"] == "немає", "an owner charges no agency fee by definition"


def test_owner_exception_does_not_skip_the_other_checks():
    """The check returned right after the commission, and an invented
    generator stayed in the card."""
    data = {"commission": "немає", "utilities": "входить", "backup_power": "є"}
    llm._grounded(data, "Здається квартира в центрі.", is_business=0)
    assert data == {"commission": "немає", "utilities": "невідомо", "backup_power": "невідомо"}


# --------------------------------------------------------------------------
# Liveness check
# --------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status, text=""):
        self.status_code = status
        self.text = text


def test_removed_listing_is_detected(monkeypatch):
    monkeypatch.setattr(alive.http, "get", lambda *a, **k: FakeResponse(410))
    assert alive.check("https://x/1") is False


def test_live_page_is_not_killed_by_ui_translations(monkeypatch):
    """OLX ships its whole translation dictionary into every page, so the
    phrase about a removed listing appears on live pages too."""
    body = 'listing.removed":"Оголошення більше не доступне"'
    monkeypatch.setattr(alive.http, "get", lambda *a, **k: FakeResponse(200, body))
    assert alive.check("https://x/1") is True


def test_network_failure_keeps_the_listing(monkeypatch):

    def boom(*a, **k):
        raise RuntimeError("connection reset")
    monkeypatch.setattr(alive.http, "get", boom)
    assert alive.check("https://x/1") is None, "unknown must not hide a good listing"


def test_booking_alone_is_not_a_prepayment_demand():
    flags = risk.flags({"title": "", "description": "Вільна, готова до бронювання та перегляду."})
    assert "просить передоплату" not in flags


# --------------------------------------------------------------------------
# DIM.RIA: every field below was mapped wrong before the API was ever called
# --------------------------------------------------------------------------

# A trimmed real listing, captured from the live site
RIA_ITEM = {
    "realty_id": 34701240,
    "beautiful_url": "realty-dolgosrochnaya-arenda-kvartira-lvov-galitskiy-sheptitskih-ulitsa-34701240.html",
    "street_name_uk": "вул. Шептицьких",
    "building_number_str": "",
    "building_number_for_map": 40,
    "is_show_building_no": 1,
    "latitude": 49.8370255, "longitude": 24.00674488, "radius_location": 0,
    "price": 18000, "price_total": 18000, "currency_type_id": 3,
    "priceArr": {"1": "401", "2": "343", "3": "18 000"},
    "rooms_count": 2, "total_square_meters": 52, "floor": 1, "floors_count": 3,
    "description_uk": "Оренда 2 кім.квартири по вул.Шептицьких, дві ізольовані кімнати.",
    "publishing_date": "2026-08-20 13:09:44", "photos_count": 8,
    "main_photo": "dom/photo/34120/3412076/341207652/341207652.jpg",
    "city_name_uk": "Львів", "district_name_uk": "Галицький", "user_id": 17369909,
}

def test_ria_house_number_comes_from_the_map_field():
    """building_number_str is empty even where the number is known."""
    assert dimria._street(RIA_ITEM) == ("Шептицьких, 40", "вул+буд")


def test_ria_street_type_prefix_is_stripped():
    """"вул. Шептицьких" in the address field would break deduplication with LUN."""
    street, _ = dimria._street({"street_name_uk": "просп. Шевченка"})
    assert street == "Шевченка"


def test_ria_price_is_read_in_hryvnia():
    """priceUAH, which the previous code relied on, does not exist in the API."""
    assert dimria._price_uah(RIA_ITEM) == 18000
    # In a dollar listing price is in dollars, and the hryvnia value is in priceArr
    assert dimria._price_uah({"price": 450, "currency_type_id": 1,
                              "priceArr": {"1": "450", "3": "19 000"}}) == 19000


def test_ria_blurred_coordinates_are_refused():
    """A non-zero radius is not a building address but a blur."""
    ad = dimria.normalize(RIA_ITEM)
    assert (ad["lat"], ad["lon"], ad["street"]) == (49.8370255, 24.00674488, "Шептицьких, 40")
    # The API and the catalogue page name the same field differently
    for blurred in ({"radius_location": 500}, {"isRadiusLocation": True}, {"is_show_building_no": 0}):
        ad = dimria.normalize(RIA_ITEM | blurred)
        assert (ad["lat"], ad["lon"], ad["street"]) == (None, None, "Шептицьких"), blurred


def test_ria_photo_url_is_built_from_the_slug():
    """The main_photo path leads to a 415: the CDN wants the listing slug."""
    item = RIA_ITEM | {"photos": [{"id": 2, "ordering": 1}, {"id": 341207652, "is_main": 1, "ordering": 5}]}
    assert dimria._photos(item)[0] == ("https://cdn.riastatic.com/photosnew/dom/photo/"
                   "dolgosrochnaya-arenda-kvartira-lvov-galitskiy-sheptitskih-ulitsa"
                   "__341207652fl.jpg")


def test_ria_listing_normalizes_into_the_common_schema():
    ad = dimria.normalize(RIA_ITEM)
    assert ad["id"] == "dimria:34701240"
    assert ad["url"].startswith("https://dom.ria.com/uk/realty-")
    assert ad["price"] == 18000 and ad["rooms"] == 2
    assert ad["street"] == "Шептицьких, 40"
    assert ad["is_business"] == 0, "no agency_id means the owner"


def test_ria_publishing_date_is_parseable():
    """The date comes without a T, and risk.age_days must accept it."""
    ad = dimria.normalize(RIA_ITEM)
    assert risk.age_days(ad["created_time"]) is not None


# --------------------------------------------------------------------------
# A source that knows the exact building must not be overruled by a regex
# --------------------------------------------------------------------------

def test_source_coordinates_survive_text_extraction(conn, cfg, monkeypatch):
    """LUN gives the building point; the regex on the description dragged it kilometres away."""
    called = []
    monkeypatch.setattr(geo, "geocode", lambda *a, **k: called.append(a) or (49.0, 24.9))

    ad = base_ad(street="Кульпарківська", street_conf="вул",
                 lat=49.81252, lon=23.98302, coords_from_source=True,
                 title="Оренда на Стуса", description="поруч вул. Патона")
    geo.locate(conn, ad, cfg)

    assert (ad["lat"], ad["lon"]) == (49.81252, 23.98302)
    assert ad["street"] == "Кульпарківська"
    assert called == [], "no geocoding when the point is known"


def test_source_point_without_address_keeps_the_point(conn, cfg, monkeypatch):
    """A LUN card from another site has coordinates, but a title instead of
    an address. The name from the text is used as a label, the point stays put."""
    ad = base_ad(street=None, street_conf=None, lat=49.81929, lon=24.04196,
                 coords_from_source=True, title="Квартира на вул. Стуса, 5",
                 description="")
    geo.locate(conn, ad, cfg)

    assert (ad["lat"], ad["lon"]) == (49.81929, 24.04196)
    assert ad["street"] == "Стуса, 5"
    assert ad["street_conf"] == "вул"


def test_olx_still_geocodes_from_text(conn, cfg, monkeypatch):
    """Without source coordinates everything stays as before."""
    monkeypatch.setattr(geo, "geocode", lambda *a, **k: (49.8431, 24.0149))
    ad = base_ad(title="Оренда на вул. Зеленій, 12", description="")
    geo.locate(conn, ad, cfg)
    assert ad["lat"] == 49.8431 and ad["street_conf"] == "вул+буд"


def test_both_coordinate_sources_declare_themselves():
    """The flag is set exactly by the collectors that give the building point."""
    ria = dimria.normalize(RIA_ITEM)
    assert ria["coords_from_source"] is True
    card = {"id": 1, "location": [24.0, 49.8], "header": "Варшавська вул., 201-А",
            "price": 10000, "currency": "uah", "roomCount": 1}
    assert lun.normalize(card)["coords_from_source"] is True


# --------------------------------------------------------------------------
# Isolated rooms: the whole point of a three-room flat shared with brothers
# --------------------------------------------------------------------------

def test_olx_planning_field_is_actually_read():
    """The key is called layout. The code looked for flat_planning and planning,
    which OLX does not have, so the column was empty across the whole database."""
    raw = {"id": 1, "params": [{"key": "layout", "value": {"key": "separate", "label": "Роздільна"}},
                               {"key": "total_area", "value": {"key": "95", "label": "95 м²"}},
                               {"key": "repair", "value": {"key": "2", "label": "Євроремонт"}}]}
    ad = olx.normalize(raw)
    assert ad["layout"] == "Роздільна" and ad["area"] == 95
    assert ad["renovation"] == "Євроремонт", "the key is repair, not flat_renovation"


def test_planning_field_decides_before_anything_else(cfg):
    assert layout.status(base_ad(rooms=3, area=90, layout="Суміжна, прохідна"), cfg) == "ні"
    assert layout.status(base_ad(rooms=3, area=50, layout="Роздільна"), cfg) == "так"


def test_open_plan_is_not_separate_rooms(cfg):
    """"Вільне планування" (open plan) is an empty shell without walls, not ready rooms."""
    assert layout.status(base_ad(rooms=3, area=90, layout="Вільне планування"), cfg) == "ні"


def test_model_verdict_is_used_when_the_field_is_empty(cfg):
    ad = base_ad(rooms=3, area=90, layout=None, separate_rooms="ні")
    assert layout.status(ad, cfg) == "ні"


def test_small_three_room_is_guessed_walkthrough(cfg):
    """Under 65 m² 57-60% are walk-through, from 65 m² 79-88% are separate."""
    assert layout.status(base_ad(rooms=3, area=54, layout=None), cfg) == "мабуть ні"
    assert layout.status(base_ad(rooms=3, area=80, layout=None), cfg) is None


def test_area_guess_is_not_applied_to_two_room(cfg):
    """For two-room flats there is no dependency between area and layout."""
    assert layout.status(base_ad(rooms=2, area=40, layout=None), cfg) is None


FRIENDS_OF_THREE = Prefs(rooms=[3], price_max=30000, household=FRIENDS, people=3, separate=True)


def test_guess_and_fact_are_scored_differently(cfg):
    def points(**over):
        ad = base_ad(rooms=3, price=25000, **over)
        ad["layout_status"] = layout.status(ad, cfg)
        return match.score(ad, FRIENDS_OF_THREE, cfg)

    fact = points(area=90, layout="Суміжна, прохідна")
    guess = points(area=54)
    clean = points(area=90, layout="Роздільна")
    assert clean > guess > fact


def test_walkthrough_is_rejected_only_on_request(cfg):
    """A walk-through flat is a flaw for friends and nothing at all for a couple:
    rejecting it for everybody already lost the flat closest to St. Anne's."""
    ad = base_ad(rooms=3, area=90, price=25000, layout="Суміжна, прохідна")
    ad["layout_status"] = layout.status(ad, cfg)
    assert match.reject(ad, FRIENDS_OF_THREE) == "walk-through rooms"
    assert match.reject(ad, Prefs(rooms=[3], price_max=30000)) is None


def test_card_names_the_layout():
    ad = base_ad(rooms=3, area=90, price=25000, street="Зелена, 5", layout_status="ні")
    text = cards.card(ad, FRIENDS_OF_THREE)
    assert "3-кімнатна" in text.splitlines()[0] and "кімнати прохідні" in text


def test_abbreviated_title_in_street_name():
    """"вул.Кн.Ольги" gave the name "Кн": the regex stopped at the dot,
    and such a card was already sent out."""
    assert geo.extract_street("Оренда по вул.Кн.Ольги-Л. Кобилиці", "")[0] == "Княгині Ольги"
    assert geo.extract_street("вул. Св.Юра, 5", "")[:2] == ("Святого Юра", "5")


def test_hyphenated_street_survives_the_initial_trim():
    """Only the initial must be cut, not the second part of the name."""
    assert geo.extract_street("вул. Шолом-Алейхема, 12", "")[0] == "Шолом-Алейхема"


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._p


def test_geocoder_hit_in_a_suburban_village_is_refused(conn, cfg, monkeypatch):
    """"вулиця Святого Теодора" was found in Malechkovychi, 10.7 km away.
    The city box let it through: a 19 by 19 km rectangle fits villages."""
    monkeypatch.setattr(geo.requests, "get", lambda *a, **k: _Resp(
        [{"lat": "49.7561871", "lon": "23.9522207", "display_name": "вулиця Святого Теодора, Малечковичі, Львівський район"}]))
    assert geo.geocode(conn, "Святого Теодора", None, cfg) is None


def test_a_central_address_still_geocodes(conn, cfg, monkeypatch):
    monkeypatch.setattr(geo.requests, "get", lambda *a, **k: _Resp(
        [{"lat": "49.8472788", "lon": "24.0265686",
          "display_name": "площа Святого Теодора, Львів"}]))
    assert geo.geocode(conn, "Теодора", None, cfg) == (49.8472788, 24.0265686)


def test_lun_photo_categories_are_translated():
    """LUN returns photo categories in English; the card showed them raw:
    "stairout, hallway, equipment". An unknown category is better not shown."""
    card = {"images": [{"category": c} for c in
                       ("stairout", "hallway", "corridor", "layout", "room", "equipment", "kitchen", "xyz")]}
    assert lun.photo_rooms(card) == ["під'їзд", "коридор", "план", "кімната", "техніка", "кухня"]


# --------------------------------------------------------------------------
# Words taken out of their sentence
# --------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("Кімнати ізольовані. Санвузол суміжний з ванною", layout.YES),
    ("Закрита непрохідна територія, 2 ізольовані кімнати", layout.YES),
    ("Дві кімнати, cанвузол: суміжний, балкон", None),
    ("Вигоди суміжні (ванна)", None),
    ("Кімнати суміжно-ізольовані", None),
    ("Санвузол суміжний. Кімнати прохідні", layout.NO),
    ("Кімнати суміжні, санвузол роздільний", layout.NO),
    ("Кімнати прохідні, вигоди роздільні", layout.NO),
])
def test_an_adjoining_bathroom_is_not_a_walk_through_room(text, expected):
    """Every second flat marked as walk-through was marked for its bathroom."""
    assert layout.status(base_ad(rooms=2, description=text)) == expected


@pytest.mark.parametrize("who,text,welcome", [
    ("couple", "Здається для однієї особи або пари, без тварин", True),
    ("couple", "Тільки для однієї особи, без тварин", False),
    ("family", "Підійде для пари або сімʼї з дітьми", True),
    ("family", "Для пари або однієї людини", False),
    ("solo", "Для сімейної пари або однієї людини", True),
    ("solo", "Тільки сім'ям", False),
    ("friends", "Для пари, двох студентів або подруг", True),
    ("friends", "Чудово для сімейної пари", False),
])
def test_those_named_in_the_same_sentence_are_not_refused(cfg, who, text, welcome):
    prefs = Prefs(rooms=[1], price_max=15000)
    prefs.set_household(who)
    assert (match.reject(base_ad(description=text), prefs) is None) == welcome


def test_a_price_that_rose_again_is_no_longer_a_discount(conn):
    put(conn, price=16000)
    for day, price in ((1, 15000), (5, 13000)):
        conn.execute("INSERT INTO price_history VALUES ('olx:1', ?, ?)", (price, f"2026-12-0{day}T10:00:00+00:00"))
    store.refresh_market_signals(conn)
    assert store.get_ad(conn, "olx:1")["price_drop"]
    conn.execute("INSERT INTO price_history VALUES ('olx:1', 16000, '2026-12-10T10:00:00+00:00')")
    store.refresh_market_signals(conn)
    assert store.get_ad(conn, "olx:1")["price_drop"] is None


def test_a_flat_of_one_isolated_room_is_still_a_flat(cfg):
    assert match.unfit(base_ad(description="Квартира складається з однієї ізольованої кімнати та кухні"), cfg) is None
    assert match.unfit(base_ad(description="Оренда ізольованої кімнати 15 м² в квартирі"), cfg)


@pytest.mark.parametrize("ad,named", [
    ({"is_business": 0}, False), ({"is_business": 1}, True), ({"is_business": 1, "commission": "немає"}, False),
    ({"is_business": 0, "commission": "половина"}, True),
])
def test_the_card_names_the_fee_only_when_it_is_in_the_sum(cfg, ad, named):
    """An owner who said nothing about a fee was shown "with utilities and the fee"."""
    ad = base_ad(**ad)
    ad["cost"] = match.real_cost(ad, cfg)
    text = cards.card(ad, Prefs(rooms=[1], price_max=15000))
    assert "з комуналкою" in text and ("й комісією" in text) == named
