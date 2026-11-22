"""Shared state in MongoDB.

SQLite stays the working store: fast, local, no network. Mongo holds a
shared copy so that the collector on the VPS and any local run see the
same thing. Above all, the "already sent" mark must not get lost, so the
same flat is never received twice.

If Mongo is unreachable, sync is silently skipped: the collector must
not crash because of it.
"""
import contextlib
import os
from pathlib import Path

from . import store

DB_NAME = "flat_hunt"


def load_env_uri():
    """Get the URI from the environment, reading .env directly if needed.

    Without this, any call that bypasses cli.load_config (which is exactly
    what local analysis scripts do) silently ended up without a connection.
    """
    uri = os.environ.get("MONGODB_URI")
    if uri:
        return uri
    env = Path(__file__).resolve().parent.parent / ".env"
    if not env.exists():
        return None
    for line in env.read_text(encoding="utf-8").splitlines():
        key, _, value = line.strip().partition("=")
        if key.strip() == "MONGODB_URI":
            return value.strip().strip('"').strip("'") or None
    return None


def configured():
    """Whether sync was requested at all."""
    return bool(load_env_uri())


LAST_ERROR = {"message": None}


def client(uri=None):
    uri = uri or load_env_uri()
    if not uri:
        LAST_ERROR["message"] = "MONGODB_URI is empty"
        return None
    try:
        from pymongo import MongoClient
    except ImportError:
        LAST_ERROR["message"] = "pymongo package is not installed"
        return None
    try:
        cli = MongoClient(uri, serverSelectionTimeoutMS=8000, connectTimeoutMS=8000)
        cli.admin.command("ping")
        LAST_ERROR["message"] = None
        return cli
    except Exception as exc:
        # A silent None here cost hours of guessing: the user saw "Mongo is
        # unreachable" with no hint whether it was the address, the password
        # or the Atlas firewall.
        LAST_ERROR["message"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        return None


def diagnose(uri=None):
    """What exactly is wrong with the connection. Prints nothing secret."""
    import re as _re

    raw = uri or load_env_uri()
    out = []
    if not raw:
        return ["MONGODB_URI is not set or empty"]

    out.append(f"string length: {len(raw)}")
    if raw != raw.strip():
        out.append("WARNING: leading or trailing whitespace")
    if raw[0] in "\"'" or raw[-1] in "\"'":
        out.append("WARNING: the string is quoted, Coolify passes the quotes as part of the value")
    if not raw.startswith(("mongodb://", "mongodb+srv://")):
        out.append(f"WARNING: does not start with a mongodb scheme but with {raw[:12]!r}")
    if "$" in raw:
        out.append("WARNING: the string contains $, docker compose treats it as a variable, "
                   "in the compose file it must be doubled as $$")
    if raw.count("@") != 1:
        out.append(f"WARNING: found {raw.count('@')} @ characters, there must be exactly one; "
                   "special characters in the password must be percent-encoded")
    host = _re.sub(r"^mongodb(\+srv)?://[^@]*@", "", raw).split("/")[0].split("?")[0]
    out.append(f"host: {host}")
    if "&" in raw and "?" not in raw:
        out.append("WARNING: & without ?, the string looks truncated")

    client(raw)
    out.append("connection result: " + (LAST_ERROR["message"] or "ok"))
    return out


def push(conn, cli):
    """Push local state to Mongo."""
    from pymongo import UpdateOne

    db = cli[DB_NAME]
    ads = [dict(r) for r in conn.execute("SELECT * FROM ads")]
    if ads:
        db.ads.bulk_write(
            [UpdateOne({"_id": a["id"]}, {"$set": {**a, "_id": a["id"]}}, upsert=True) for a in ads],
            ordered=False,
        )
    geo = [dict(r) for r in conn.execute("SELECT * FROM geocache")]
    if geo:
        db.geocache.bulk_write(
            [UpdateOne({"_id": g["q"]}, {"$set": {**g, "_id": g["q"]}}, upsert=True) for g in geo],
            ordered=False,
        )

    # External API quota spending. There is one DIM.RIA key for all machines,
    # so a local run and the VPS must see each other's spending; otherwise
    # each thinks it has the full allowance, together they exceed it twice
    # over, and the key gets blocked.
    spend = [dict(r) for r in conn.execute("SELECT * FROM api_spend")]
    if spend:
        db.api_spend.bulk_write(
            [UpdateOne({"_id": x["uid"]}, {"$set": {**x, "_id": x["uid"]}}, upsert=True)
             for x in spend],
            ordered=False,
        )

    # This table, not the ads.notified column, decides whether a card
    # goes out again. Delivery is per recipient, so the key is the
    # listing and chat_id pair.
    sent = [dict(r) for r in conn.execute("SELECT * FROM notifications")]
    if sent:
        db.notifications.bulk_write(
            [UpdateOne({"_id": f"{n['ad_id']}|{n['chat_id']}"},
                       {"$set": {**n, "_id": f"{n['ad_id']}|{n['chat_id']}"}}, upsert=True)
             for n in sent],
            ordered=False,
        )
    return len(ads), len(geo)


def pull(conn, cli):
    """Pull from Mongo what is missing locally.

    Delivery marks are merged: if a card has already gone to someone
    from any machine, it will not go a second time.
    """
    db = cli[DB_NAME]
    merged_ads = merged_geo = 0

    # The main thing to pull: which card has already gone to whom. Without
    # it a second run on another machine sends everything again.
    have_sent = {
        (r["ad_id"], r["chat_id"])
        for r in conn.execute("SELECT ad_id, chat_id FROM notifications")
    }
    for doc in db.notifications.find({}, {"ad_id": 1, "chat_id": 1, "ts": 1}):
        pair = (doc.get("ad_id"), doc.get("chat_id"))
        if pair[0] and pair[1] and pair not in have_sent:
            store.mark_sent(conn, pair[0], pair[1])
            merged_ads += 1

    # Other machines' quota spending, otherwise the second machine starts the month from zero
    have_spend = {r["uid"] for r in conn.execute("SELECT uid FROM api_spend")}
    fresh = [(d["_id"], d.get("service"), d.get("ts"))
             for d in db.api_spend.find({}, {"service": 1, "ts": 1})
             if d["_id"] not in have_spend and d.get("ts")]
    if fresh:
        conn.executemany(
            "INSERT OR IGNORE INTO api_spend (uid, service, ts) VALUES (?, ?, ?)", fresh)
        conn.commit()

    # Listings must be pulled too, otherwise a fresh container after a
    # deploy starts with an empty database: it scrapes again, runs the model
    # over a hundred descriptions again and answers "nothing found" for a few
    # minutes. Listings already present locally are left alone, the collector
    # updates them itself.
    known = {r["id"] for r in conn.execute("SELECT id FROM ads")}
    cols = store.columns(conn)
    restored = 0
    for doc in db.ads.find():
        ad_id = doc.get("id") or doc.get("_id")
        if not ad_id or ad_id in known:
            continue
        payload = {k: v for k, v in doc.items()
                   if k in cols and k not in ("first_seen", "last_seen")}
        payload["id"] = ad_id
        if not payload.get("source"):
            payload["source"] = "olx"
        if not payload.get("ext_id"):
            payload["ext_id"] = str(ad_id).split(":")[-1]
        with contextlib.suppress(Exception):
            store.upsert(conn, payload)
            restored += 1
    if restored:
        conn.commit()
    merged_ads += restored

    have = {r["q"] for r in conn.execute("SELECT q FROM geocache")}
    for doc in db.geocache.find():
        q = doc.get("q") or doc.get("_id")
        if q not in have:
            store.geocache_put(conn, q, doc.get("lat"), doc.get("lon"), doc.get("display"))
            merged_geo += 1

    conn.commit()
    return merged_ads, merged_geo


def full_ads(cli):
    """All listings from Mongo, for local analysis scripts."""
    return list(cli[DB_NAME].ads.find())
