import pytest
import yaml

from flathunt import lun, settings, store
from flathunt.prefs import Prefs


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    # Worker threads open their own connection, so the default path is moved too
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "test.db")
    c = store.connect()
    yield c
    c.close()


@pytest.fixture(autouse=True)
def rates(monkeypatch):
    """No test asks the bank for the rate."""
    monkeypatch.setattr(lun, "_rates", {"uah": 1.0, "usd": 45.0, "eur": 50.0})
    monkeypatch.setattr(lun, "_rates_until", float("inf"))


@pytest.fixture()
def cfg():
    """The shipped configuration without secrets and without waiting."""
    cfg = yaml.safe_load((settings.ROOT / "config.yaml").read_text(encoding="utf-8"))
    cfg["bot"] |= {"token": "42:TEST", "admin_id": "1", "webapp_url": "https://app.test"}
    cfg["geo"] |= {"min_interval": 0, "contact": "", "nominatim_url": "http://localhost.invalid"}
    cfg["llm"] |= {"gemini_key": "", "model": "test"}
    cfg["collector"]["delay"] = 0
    return cfg


@pytest.fixture()
def prefs():
    return Prefs(rooms=[1], price_min=7000, price_max=12000)


def base_ad(**over):
    return {"id": "olx:1", "source": "olx", "ext_id": "1", "price": 10000, "rooms": 1, "area": 30.0} | over


def put(conn, **over):
    ad = base_ad(**over)
    store.upsert(conn, ad)
    conn.commit()
    return ad["id"]
