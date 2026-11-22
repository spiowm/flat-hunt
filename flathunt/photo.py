"""Perceptual hash of the first photo.

The "price + area + street" key does not catch everything: an agency can
post the same flat with a different price, a rounded area and no address.
The photos stay the same.

The second benefit is a fraud signal: the same pictures in listings at
different addresses mean the photos were taken from somewhere, and the
flat may not exist at all.

The hash is a difference hash (dHash), 64 bits: shrink to 9x8 grayscale
and compare neighbouring pixels along each row. It survives recompression
and resizing, which is exactly what is needed.
"""
import io

import requests

HASH_SIZE = 8


def dhash(image):
    """64-bit difference hash as a hex string."""
    small = image.convert("L").resize((HASH_SIZE + 1, HASH_SIZE))
    pixels = list(small.getdata())
    bits = 0
    index = 0
    for row in range(HASH_SIZE):
        base = row * (HASH_SIZE + 1)
        for col in range(HASH_SIZE):
            if pixels[base + col] > pixels[base + col + 1]:
                bits |= 1 << index
            index += 1
    return f"{bits:016x}"


def hash_url(url, timeout=20):
    if not url:
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        r = requests.get(url, timeout=timeout)
        r.raise_for_status()
        return dhash(Image.open(io.BytesIO(r.content)))
    except Exception:
        return None


def distance(a, b):
    """How many bits differ. Up to 6 is practically the same photo."""
    if not a or not b:
        return 64
    return (int(a, 16) ^ int(b, 16)).bit_count()


SAME = 6


def fill_missing(conn, limit=60):
    """Compute hashes where they are still missing."""
    rows = conn.execute(
        """SELECT id, photo_url FROM ads
           WHERE photo_hash IS NULL AND photo_url IS NOT NULL
             AND rejected IS NULL LIMIT ?""",
        (limit,),
    ).fetchall()
    done = 0
    for row in rows:
        h = hash_url(row["photo_url"])
        if h:
            conn.execute("UPDATE ads SET photo_hash = ? WHERE id = ?", (h, row["id"]))
            done += 1
    conn.commit()
    return done


def group_by_photo(conn):
    """Find listings with identical photos.

    Returns (number of duplicates marked, number of suspected stolen photos).
    """
    rows = conn.execute(
        """SELECT id, photo_hash, street, price, first_seen, is_business, risk_flags
           FROM ads WHERE photo_hash IS NOT NULL"""
    ).fetchall()

    clusters = []
    for row in rows:
        for cluster in clusters:
            if distance(row["photo_hash"], cluster[0]["photo_hash"]) <= SAME:
                cluster.append(row)
                break
        else:
            clusters.append([row])

    dups = suspicious = 0
    from . import store

    def really_different(cluster):
        """Whether these are really different flats, not one address spelled differently.

        Normalisation merges "Крип'якевича" written with a different
        apostrophe. But "Шалом Алейхема" and "Шолома-Алейхема" are the same
        street, and normalisation cannot help there. The price saves it: when
        the photos match and the price is the same to the hryvnia, it is one
        listing posted twice. A photo thief, on the contrary, sets his own
        price, usually below the market.
        """
        prices = {c["price"] for c in cluster if c["price"]}
        if len(prices) == 1:
            return False

        norm = {n for n in (store._norm_street(c["street"]) for c in cluster) if n}
        if len(norm) < 2:
            return False
        for a in norm:
            for b in norm:
                if a == b:
                    continue
                if a in b or b in a or a[:5] == b[:5]:
                    return False
        return True

    for cluster in clusters:
        if len(cluster) < 2:
            continue
        cluster.sort(key=lambda r: (r["is_business"] or 0, r["first_seen"] or ""))
        canonical = cluster[0]

        if really_different(cluster):
            # The same photos at different addresses: the photos were taken from elsewhere
            for row in cluster:
                flags = row["risk_flags"]
                mark = "ті самі фото на іншій адресі"
                if mark not in (flags or ""):
                    conn.execute(
                        "UPDATE ads SET risk_flags = ?, risk_level = 'високий', score = max(0, score - 20) WHERE id = ?",
                        ("; ".join(filter(None, [flags, mark])), row["id"]),
                    )
                    suspicious += 1
            continue

        for row in cluster[1:]:
            conn.execute("UPDATE ads SET dup_of = ? WHERE id = ?", (canonical["id"], row["id"]))
            dups += 1

    conn.commit()
    _ = store
    return dups, suspicious
