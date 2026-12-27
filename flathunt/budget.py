"""A ledger of spending and of rare work.

The model is paid per description, so every call is recorded before it is
made and a daily ceiling holds even after a restart. The same ledger spaces
out full crawls of the sites.
"""
import uuid
from datetime import UTC, datetime, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_spend (
    uid     TEXT PRIMARY KEY,
    service TEXT,
    ts      TEXT
);
CREATE INDEX IF NOT EXISTS api_spend_lookup ON api_spend(service, ts);
"""


def _now():
    return datetime.now(UTC)


def spent(conn, service, since):
    return conn.execute(
        "SELECT count(*) n FROM api_spend WHERE service = ? AND ts >= ?",
        (service, since.isoformat(timespec="seconds"))).fetchone()["n"]


def left_today(conn, service, daily_cap):
    """What remains of the ceiling. The window slides: it is the last 24 hours."""
    return max(0, daily_cap - spent(conn, service, _now() - timedelta(days=1)))


def charge(conn, service, count=1):
    """Record the spend. This must happen BEFORE the request: a request that
    crashed halfway was still billed."""
    ts = _now().isoformat(timespec="seconds")
    conn.executemany("INSERT INTO api_spend (uid, service, ts) VALUES (?, ?, ?)",
                     [(uuid.uuid4().hex, service, ts) for _ in range(count)])
    conn.commit()


def due(conn, service, every_hours):
    """Whether the interval since the last entry has passed."""
    last = conn.execute("SELECT max(ts) ts FROM api_spend WHERE service = ?", (service,)).fetchone()["ts"]
    return last is None or _now() - datetime.fromisoformat(last) >= timedelta(hours=every_hours)


def prune(conn, keep_days=70):
    cutoff = (_now() - timedelta(days=keep_days)).isoformat(timespec="seconds")
    conn.execute("DELETE FROM api_spend WHERE ts < ?", (cutoff,))
    conn.commit()
