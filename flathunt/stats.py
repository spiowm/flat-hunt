"""What is going on: for the owner of the bot, in the chat and in the console."""
from datetime import UTC, datetime, timedelta


def _since(days):
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")


def report(conn):
    def one(sql, *args):
        return conn.execute(sql, args).fetchone()[0] or 0

    week = _since(7)
    states = dict(conn.execute("SELECT state, count(*) FROM users GROUP BY state").fetchall())
    did = dict(conn.execute(
        "SELECT action, count(*) FROM events WHERE ts >= ? GROUP BY action", (week,)).fetchall())
    came = one("SELECT count(DISTINCT chat_id) FROM events WHERE action = 'start' AND ts >= ?", week)
    done = one("SELECT count(DISTINCT chat_id) FROM events WHERE action = 'onboarded' AND ts >= ?", week)

    lines = [
        "<b>Люди</b>",
        f"усього {sum(states.values())}: активні {states.get('active', 0)}, пауза {states.get('paused', 0)}, "
        f"не закінчили {states.get('new', 0)}, заблокували {states.get('blocked', 0)}",
        f"за тиждень прийшли {came}, пройшли питання {done}",
        "",
        "<b>За тиждень</b>",
        f"надіслано {did.get('push', 0)}, збережено {did.get('like', 0)}, сховано {did.get('hide', 0)}",
        f"скарги: здано {did.get('rented', 0)}, шахраї {did.get('scam', 0)}; знайшли житло {did.get('found_home', 0)}",
        "",
        "<b>Оголошення</b>",
        f"живих {one('SELECT count(*) FROM ads WHERE ifnull(misses, 0) < 2 AND unfit IS NULL AND dup_of IS NULL')}, "
        f"з них з точною адресою "
        + str(one("SELECT count(*) FROM ads WHERE ifnull(misses, 0) < 2 AND unfit IS NULL AND dup_of IS NULL "
                  "AND street_conf IN ('вул+буд', 'модель+буд')")),
        "",
        "<b>Джерела, останній збір</b>",
    ]
    for r in conn.execute(
            """SELECT source, max(ts) ts, sum(fetched) fetched, sum(new_ads) fresh,
                      sum(note LIKE '%error%') errors
               FROM runs WHERE ts >= ? GROUP BY source""", (_since(1),)):
        failed = f", помилок {r['errors']}" if r["errors"] else ""
        lines.append(f"{r['source']}: {r['ts'][11:16]} UTC, нових за добу {r['fresh']}{failed}")
    model = one("SELECT count(*) FROM api_spend WHERE service = 'gemini' AND ts >= ?", _since(30))
    lines += ["", f"Описів через модель за 30 днів: {model}"]
    return "\n".join(lines)
