"""The paid step: what is sent to the model, what is believed, what a failure costs."""
import json

import pytest

from flathunt import llm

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
