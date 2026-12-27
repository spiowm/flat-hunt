"""Checking that a listing still exists at its source.

LUN's index lags behind. It keeps showing OLX ads that OLX has already
removed, so three dead links reached the user: all three answered 410
Gone while LUN still listed them as available. The miss counter cannot
help here — from LUN's point of view the ad is present.

So the link is verified against its own source, and a card is never sent
without that check. One request per delivered card is nothing compared
to sending someone after a flat that no longer exists.
"""
from curl_cffi import requests as http

from . import dimria

# Status codes only. Searching the page for "this ad is no longer
# available" does not work: OLX loads the full UI translation dictionary
# into every page, so the phrase is present on live pages too. The first
# version of this check declared the best two-room flat dead because of it.
DEAD_CODES = {404, 410}


def check(url, timeout=20):
    """True: alive, False: removed, None: could not check.

    Unknown is treated as alive: better to show an extra card than to
    silently hide a good listing because of one network error.
    """
    if not url:
        return None
    try:
        r = http.get(url, impersonate="chrome", timeout=timeout, allow_redirects=False)
    except Exception:
        return None

    if r.status_code in DEAD_CODES:
        return False
    if r.status_code >= 400:
        return None
    return not (url.startswith(dimria.SITE) and dimria.archived(r.text))
