"""Replies to Telegram button presses.

The buttons send plain text, not callback_query: simpler and more
reliable, because there is no few-second window to answer the query in.
Polling is built into the collector loop, no separate process is needed.
"""
from . import alive, notify, store

OFFSET_KEY = "telegram_offset"

# Button labels have changed, and the Telegram keyboard is persistent:
# the phone keeps the old one until a message with the new one arrives.
# So every variant is accepted, both current and former.
TITLES = {
    "r1": "Однокімнатні — найкраще зараз",
    "r2": "Двокімнатні — найкраще зараз",
    "r3": "Трикімнатні — найкраще зараз",
}

ALIASES = {
    "r1": ("🔎 1-кімнатні", "1-кімнатні", "🔎 однокімнатні", "однокімнатні", "/odna"),
    "r2": ("🔎 2-кімнатні", "2-кімнатні", "🔎 двокімнатні", "двокімнатні", "/dvi"),
    "r3": ("🔎 3-кімнатні", "3-кімнатні", "🔎 трикімнатні", "трикімнатні", "/try"),
}

BUTTONS = {alias: (key, TITLES[key])
           for key, aliases in ALIASES.items() for alias in aliases}


def _offset(conn):
    row = conn.execute("SELECT lat FROM geocache WHERE q = ?", (OFFSET_KEY,)).fetchone()
    return int(row["lat"]) if row and row["lat"] else 0


def _save_offset(conn, value):
    store.geocache_put(conn, OFFSET_KEY, float(value), None, "telegram update offset")
    conn.commit()


def top_for(conn, cfg, search_key, recipient, limit=8):
    """Best listings for one search config, respecting the recipient's filters."""
    params = [search_key]
    sql = f"""SELECT * FROM ads
             WHERE search_key = ? AND rejected IS NULL AND dup_of IS NULL
               AND {store.gone_clause('ads')}
               AND ifnull(risk_level,'') != 'high'"""
    cap = (recipient or {}).get("max_walk_min")
    if cap:
        sql += " AND (walk_min IS NULL OR walk_min <= ?)"
        params.append(cap)
    sql += " ORDER BY score DESC, walk_min IS NULL, walk_min LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def listen_forever(cfg, recipients, stop=None):
    """A separate thread for the buttons.

    Polling inside the collection loop would mean waiting up to ten
    minutes for a reply, which is unacceptable for a button. This uses
    Telegram long polling: the request hangs for up to twenty-five seconds
    and returns as soon as something arrives, so the reply comes within
    seconds and uses almost no traffic.
    """
    import time

    from . import store as _store

    conn = _store.connect()
    while stop is None or not stop.is_set():
        try:
            poll(cfg, conn, recipients, timeout=25)
        except Exception:
            time.sleep(5)


def poll(cfg, conn, recipients, timeout=0):
    """Read new messages and answer the known buttons."""
    token = cfg["notify"].get("telegram_token")
    if not token:
        return 0

    import requests

    known = {str(r["chat_id"]): r for r in recipients}
    try:
        r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates",
                         params={"offset": _offset(conn) + 1, "timeout": timeout},
                         timeout=timeout + 10)
        updates = r.json().get("result", []) if r.ok else []
    except Exception:
        return 0

    answered = 0
    last = 0
    for upd in updates:
        last = max(last, upd.get("update_id", 0))
        msg = upd.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or "")
        text = (msg.get("text") or "").strip().lower()
        if chat_id not in known:
            continue          # strangers get no reply
        target = BUTTONS.get(text)
        if not target:
            continue
        key, title = target
        rows = top_for(conn, cfg, key, known[chat_id])
        # The list must not lead to removed listings either
        rows, _ = alive.prune(conn, rows, store.mark_gone)
        # An empty database right after start and an empty result are
        # different things, and the reply must not confuse them.
        total = conn.execute("SELECT count(*) FROM ads WHERE search_key = ?", (key,)).fetchone()[0]
        notify.send(cfg, notify.digest(rows, title, warming=(total == 0)), chat_id, keyboard=True)
        answered += 1

    if last:
        _save_offset(conn, last)
    return answered
