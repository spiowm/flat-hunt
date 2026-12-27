"""Selection rules measured on the live database: what is hidden from everybody, and what is not."""
from datetime import UTC, datetime, timedelta

from flathunt import risk, store

from .conftest import put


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
