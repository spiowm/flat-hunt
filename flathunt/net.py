"""Retries for network requests.

Dropped connections do happen: on the first evening of running, one pass
lost a whole search config for ten minutes because of `Connection reset
by peer`. In a search where good flats are taken within hours, ten
minutes of blindness is a real loss, and the failure itself is transient.
"""
import time

from curl_cffi.requests.exceptions import RequestException

DELAYS = (2, 6)
LONGEST = 60           # seconds; a site that asks to wait longer has refused


def is_transient(exc):
    """No answer, half of an answer, or the site itself says it is in trouble.

    Told by the code and not by the message: the words differ between versions
    of curl, and "Could not connect to server" was not on the list.
    """
    if not isinstance(exc, RequestException):
        return False
    status = exc.response.status_code if exc.response is not None else 0
    return exc.code != 0 or status >= 500


def _asked_to_wait(exc):
    """Seconds from Retry-After, 0 without it."""
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    value = headers.get("Retry-After") or ""
    return int(value) if value.isdigit() else 0


def with_retry(call):
    """Call call(), retrying only on transient failures.

    Permanent errors (403, 404, changed markup) are raised immediately:
    a retry will not fix them, it will only hide the problem.
    """
    for delay in DELAYS:
        try:
            return call()
        except Exception as exc:
            asked = _asked_to_wait(exc)
            if asked > LONGEST or not (asked or is_transient(exc)):
                raise
            time.sleep(max(delay, asked))
    return call()
