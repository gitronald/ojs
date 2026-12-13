"""One retry policy for transient HTTP failures.

The API client and the website report download both retry a request that fails
transiently: a rate limit, a gateway or server error, a timeout, or a refused
connection. The policy and its constants are defined here once.
"""

import logging
import time
from collections.abc import Callable
from typing import TypeVar

import httpx

__all__ = [
    "MAX_RETRIES",
    "MAX_RETRY_AFTER",
    "RETRY_DELAY",
    "RETRY_STATUSES",
    "retry_transient",
]

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Attempts in all, and the base delay in seconds: the wait grows by one
# RETRY_DELAY per attempt (2s, then 4s).
MAX_RETRIES = 3
RETRY_DELAY = 2

# HTTP statuses worth retrying: rate limiting and transient server/gateway
# failures (a restart or deploy mid-run). Anything else fails fast.
RETRY_STATUSES = (429, 500, 502, 503, 504)
# Upper bound on an honored `Retry-After`, so one header cannot stall a run.
MAX_RETRY_AFTER = 60


def _retry_after(response: httpx.Response) -> int | None:
    """The server's ``Retry-After`` delay in seconds, when given as an integer."""
    value = response.headers.get("Retry-After", "")
    return int(value) if value.isdigit() else None


def retry_transient(
    attempt: Callable[[], T], *, label: str | Callable[[], str] = ""
) -> T:
    """Run ``attempt``, retrying it on a transient ``httpx`` failure.

    An ``httpx.HTTPStatusError`` whose status is in :data:`RETRY_STATUSES` and
    any ``httpx.TransportError`` (a timeout, a refused connection) are retried,
    up to :data:`MAX_RETRIES` attempts in all, with a growing delay. An integer
    ``Retry-After`` header longer than that delay is honored, up to
    :data:`MAX_RETRY_AFTER` seconds.

    The last failure, and any other exception, propagates unchanged, so each
    caller wraps it in its own error. ``attempt`` is called again from the
    start, so it must be safe to repeat.

    ``label`` names what failed in the retry line, after the cause. A callable
    is read when a failure is logged, for an attempt of several steps. Keep
    credentials and tokens out of it: the line is logged as given.
    """
    for number in range(1, MAX_RETRIES + 1):
        last = number == MAX_RETRIES
        delay = RETRY_DELAY * number
        try:
            return attempt()
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if status not in RETRY_STATUSES or last:
                raise
            server_delay = min(_retry_after(e.response) or 0, MAX_RETRY_AFTER)
            delay = max(delay, server_delay)
            cause = f"HTTP {status}"
        except httpx.TransportError as e:
            if last:
                raise
            cause = e.__class__.__name__
        where = label() if callable(label) else label
        if where:
            cause = f"{cause} ({where})"
        logger.info(
            f"    Retry {number}/{MAX_RETRIES} after {cause}, waiting {delay}s..."
        )
        time.sleep(delay)
    raise RuntimeError("unreachable")
