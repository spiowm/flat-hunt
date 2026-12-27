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
import time
from concurrent.futures import ThreadPoolExecutor

import requests

HASH_SIZE = 8
# Half a megabyte of a blank picture unpacks into half a gigabyte of memory
MAX_PIXELS = 60_000_000


def dhash(image):
    """64-bit difference hash as a hex string, None for a blank picture:
    all the "no photo" placeholders would be one stolen photo."""
    pixels = image.convert("L").resize((HASH_SIZE + 1, HASH_SIZE)).tobytes()
    bits = 0
    index = 0
    for row in range(HASH_SIZE):
        base = row * (HASH_SIZE + 1)
        for col in range(HASH_SIZE):
            if pixels[base + col] > pixels[base + col + 1]:
                bits |= 1 << index
            index += 1
    return f"{bits:016x}" if bits else None


def hash_url(url, timeout=20):
    if not url:
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        # Nine by eight pixels are left of the picture anyway
        r = requests.get(url.replace("s=1000x1000", "s=200x200"), timeout=timeout)
        r.raise_for_status()
        # Reads only the header. The picture is a stranger's, and rare formats are where Pillow gets broken
        image = Image.open(io.BytesIO(r.content), formats=("JPEG", "PNG", "WEBP"))
        return dhash(image) if image.width * image.height <= MAX_PIXELS else None
    except Exception:
        return None


def distance(a, b):
    """How many bits differ. Up to 6 is practically the same photo."""
    if not a or not b:
        return 64
    return (int(a, 16) ^ int(b, 16)).bit_count()


SAME = 6
# Pictures of the others come from a CDN. This one serves them from the same
# server that refuses requests in a row, so they are taken one by one
SLOW, SLOW_PER_PASS, SLOW_DELAY = "relviv:", 20, 1.0


def fill_missing(conn, limit=60):
    """Compute hashes where they are still missing, a few pictures at a time."""
    rows = conn.execute(
        """SELECT id, photo_url FROM ads
           WHERE photo_hash IS NULL AND photo_url IS NOT NULL AND dup_of IS NULL
             AND unfit IS NULL AND ifnull(misses, 0) < 2 ORDER BY created_time DESC LIMIT ?""",
        (limit,)).fetchall()
    slow = [r for r in rows if r["id"].startswith(SLOW)][:SLOW_PER_PASS]
    rows = [r for r in rows if not r["id"].startswith(SLOW)]
    with ThreadPoolExecutor(6) as pool:
        hashes = list(pool.map(hash_url, [r["photo_url"] for r in rows]))
    for row in slow:
        hashes.append(hash_url(row["photo_url"]))
        time.sleep(SLOW_DELAY)
    found = [(h, r["id"]) for h, r in zip(hashes, rows + slow, strict=True) if h]
    conn.executemany("UPDATE ads SET photo_hash = ? WHERE id = ?", found)
    conn.commit()
    return len(found)
