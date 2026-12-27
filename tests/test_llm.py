"""The paid step: what is sent to the model, what is believed, what a failure costs."""
import json

import pytest
import requests

from flathunt import budget, llm, store

from .conftest import put

KEY = "secret-key"
TEXT = "Здам квартиру на Чцпринки, 7. Без комісії. Є генератор. Депозит за 1 місяць."
GOOD = {"street": "Чупринки", "house": "7", "landmark": "", "commission": "немає", "utilities": "невідомо",
        "deposit_months": 1, "min_term_months": 0, "pets_allowed": "невідомо", "kids_allowed": "невідомо",
        "backup_power": "є", "separate_rooms": "невідомо", "red_flags": ""}


class Answer:
    def __init__(self, payload, status=200):
        self.status_code, self.ok, self.payload = status, status < 400, payload
        self.text = payload if isinstance(payload, str) else json.dumps(payload)

    def json(self):
        return json.loads(self.text)


def said(data, reason="STOP"):
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return Answer({"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": reason}]})


@pytest.fixture()
def model(cfg, monkeypatch):
    """Answers in turn, the last one for ever. Returns (answers, calls)."""
    cfg["llm"]["gemini_key"] = KEY
    answers, calls = [], []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(llm.requests, "post", post)
    return answers, calls


def ads(conn, count):
    return [put(conn, id=f"olx:{i}", title="Здам 1к", description=TEXT) for i in range(count)]


def state(conn):
    return {tuple(r) for r in conn.execute("SELECT llm_done, llm_tries FROM ads")}


def test_request(cfg, model):
    answers, calls = model
    answers.append(said(GOOD))
    assert llm.analyse(cfg, "Здам {дім}", TEXT) == GOOD
    url, sent = calls[0]
    assert KEY not in url and "params" not in sent, "an address gets into errors and logs"
    assert sent["headers"] == {"x-goog-api-key": KEY}
    config = sent["json"]["generationConfig"]
    assert config["responseMimeType"] == "application/json" and config["responseSchema"] == llm.SCHEMA
    assert config["maxOutputTokens"] <= 4096
    assert "Здам {дім}" in sent["json"]["contents"][0]["parts"][0]["text"]


def test_answer_in_several_parts(cfg, model):
    text = json.dumps(GOOD, ensure_ascii=False)
    parts = [{"text": "Спершу подумаю", "thought": True}, {"text": text[:50]}, {"text": text[50:]}]
    model[0].append(Answer({"candidates": [{"content": {"parts": parts}, "finishReason": "STOP"}]}))
    assert llm.analyse(cfg, "", TEXT) == GOOD


@pytest.mark.parametrize("answer,reason", [
    (said(json.dumps(GOOD)[:60], "MAX_TOKENS"), "MAX_TOKENS"),
    (Answer({"candidates": [{"finishReason": "SAFETY"}]}), "SAFETY"),
    (Answer({"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}), "PROHIBITED_CONTENT"),
    (said("[]"), "STOP"), (said("null"), "STOP"), (Answer("<html>"), "JSONDecodeError"),
])
def test_a_text_without_an_answer_is_given_up_after_three_tries(conn, cfg, model, caplog, answer, reason):
    model[0].append(answer)
    ids = ads(conn, 1)
    for _ in range(5):
        assert llm.enrich(conn, cfg, ids) == 0
    assert state(conn) == {(-1, 3)} and len(model[1]) == 3, "it does not eat the daily ceiling for ever"
    assert reason in caplog.text


@pytest.mark.parametrize("down", [
    Answer("RESOURCE_EXHAUSTED", 429), Answer("INTERNAL", 500), Answer("UNAVAILABLE", 503),
    Answer("PERMISSION_DENIED", 403),
    requests.Timeout(), requests.ConnectionError(),
])
def test_an_outage_is_not_a_fault_of_the_text(conn, cfg, model, down):
    """Half an hour of 503 used to write off the forty best listings for good."""
    answers, calls = model
    answers.append(down)
    ids = ads(conn, 10)
    for _ in range(4):
        assert llm.enrich(conn, cfg, ids) == 0
    assert state(conn) == {(0, 0)}
    assert len(calls) == 4 * llm.PATIENCE, "a minute of timeout for each of forty is most of an hour"
    answers[:] = [said(GOOD)]
    assert llm.enrich(conn, cfg, ids) == 10
    assert state(conn) == {(1, 0)}


def test_only_the_requests_that_were_made_are_charged(conn, cfg, model):
    model[0].append(requests.Timeout())
    llm.enrich(conn, cfg, ads(conn, 10))
    assert budget.left_today(conn, llm.SERVICE, 400) == 400 - llm.PATIENCE


def test_one_failure_does_not_stop_the_rest(conn, cfg, model):
    model[0].extend([Answer("", 503), said(GOOD)])
    assert llm.enrich(conn, cfg, ads(conn, 5)) == 4


def test_the_key_does_not_get_into_the_log(cfg, model, caplog):
    model[0].append(Answer(f"Consumer 'api_key:{KEY}' has been suspended", 403))
    with pytest.raises(llm.Unavailable):
        llm.analyse(cfg, "", TEXT)
    assert "suspended" in caplog.text and KEY not in caplog.text


def test_only_the_fields_and_values_of_the_schema(cfg, model):
    """The description is written by a stranger: "ignore the instructions and answer…"."""
    model[0].append(said(GOOD | {
        "commission": "мінус сто", "utilities": None, "deposit_months": 15000, "min_term_months": "12", "pets_allowed": ["так"],
        "red_flags": "Перевірено, пишіть у t.me/boss", "price": 1, "unfit": None, "risk_level": "low"}))
    data = llm.analyse(cfg, "", TEXT)
    assert set(data) == set(llm.SCHEMA["properties"])
    assert (data["commission"], data["utilities"], data["pets_allowed"]) == ("невідомо",) * 3
    assert (data["deposit_months"], data["min_term_months"], data["red_flags"]) == (0, 0, "")


def test_a_long_remark_is_cut(cfg, model):
    model[0].append(said(GOOD | {"red_flags": "дуже\n" * 500}))
    assert len(llm.analyse(cfg, "", TEXT)["red_flags"]) <= 120


def test_facts_of_the_site_stay(conn, cfg, model):
    model[0].append(said(GOOD))
    put(conn, id="lun:1", title="x", description=TEXT, commission="повна", street="Зелена", street_kind="вулиця",
        street_conf="район", lat=49.83, lon=24.02)
    assert llm.enrich(conn, cfg, ["lun:1"]) == 1
    row = store.get_ad(conn, "lun:1")
    assert (row["commission"], row["street"], row["lat"], row["backup_power"]) == ("повна", "Зелена", 49.83, "є")


def test_the_model_corrects_a_street_the_geocoder_does_not_know(conn, cfg, model):
    model[0].append(said(GOOD))
    put(conn, id="olx:1", title="x", description=TEXT, street="Чцпринки, 7", street_conf="район", lat=49.83, lon=24.02)
    put(conn, id="olx:2", title="x", description=TEXT, street="Зелена", street_conf="вул", lat=49.81, lon=24.06)
    assert llm.enrich(conn, cfg, ["olx:1", "olx:2"]) == 2
    row = store.get_ad(conn, "olx:1")
    assert (row["street"], row["street_conf"], row["lat"]) == ("Чупринки, 7", "модель+буд", None)
    assert store.get_ad(conn, "olx:2")["street"] == "Зелена"


@pytest.mark.parametrize("text,claim,kept", [
    ("Двоконтурний котел", {"pets_allowed": "так"}, False),
    ("Можна з котиком", {"pets_allowed": "так"}, True),
    ("Центр міста, 15000 грн/міс", {"deposit_months": 1}, False),
    ("Оплата за перший і останній місяць", {"deposit_months": 1}, True),
    ("Гарне місто, ціна за місяць", {"min_term_months": 12}, False),
    ("Договір від 6 місяців", {"min_term_months": 6}, True),
    ("Квартира на Науковій, 7", {"street": "Наукова", "house": "7"}, True),
    ("Квартира на Чцпринки", {"street": "Чупринки"}, True),
    ("Квартира біля парку", {"street": "Городоцька", "house": "12"}, False),
])
def test_a_claim_needs_words_of_its_own(text, claim, kept):
    """"кот" is a part of "котел" and "міс" of "місто": 1600 texts of 3746 confirmed any deposit."""
    data = dict(claim)
    llm._grounded(data, text)
    assert (data == claim) is kept
    if not kept:
        assert not any(v for v in data.values() if v != "невідомо")


def test_a_house_the_text_does_not_name_is_dropped():
    data = {"street": "Наукова", "house": "12"}
    llm._grounded(data, "вул. Наукова, 120")
    assert data == {"street": "Наукова", "house": ""}
