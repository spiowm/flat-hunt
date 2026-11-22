"""Retries for network requests.

Dropped connections do happen: on the first evening of running, one pass
lost a whole search config for ten minutes because of `Connection reset
by peer`. In a search where good flats are taken within hours, ten
minutes of blindness is a real loss, and the failure itself is transient.
"""
import time

# Network failures that pass on their own: reset, timeout, temporary refusal
TRANSIENT = ("connection reset", "recv failure", "timed out", "timeout",
             "connection aborted", "temporarily unavailable", "502", "503", "504",
             "eof occurred", "connection refused")

DELAYS = (2, 6, 15)


def is_transient(exc):
    text = str(exc).lower()
    return any(marker in text for marker in TRANSIENT)


def with_retry(call, attempts=3, on_retry=None):
    """Call call(), retrying only on transient failures.

    Permanent errors (404, changed markup) are raised immediately:
    a retry will not fix them, it will only hide the problem.
    """
    last = None
    for attempt in range(attempts):
        try:
            return call()
        except Exception as exc:
            last = exc
            if not is_transient(exc) or attempt == attempts - 1:
                raise
            delay = DELAYS[min(attempt, len(DELAYS) - 1)]
            if on_retry:
                on_retry(attempt + 1, delay, exc)
            time.sleep(delay)
    raise last
