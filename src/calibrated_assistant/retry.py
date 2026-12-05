"""Small retry helper with exponential backoff, jitter and Retry-After support.

LEARNING NOTE: networks fail in boring ways (timeouts, 429 "slow down", 503). A good
program retries *safe* operations a few times, waits longer each time, and gives up
loudly instead of looping forever. We never retry an operation that stores something
(like submitting probabilities) because a retry could store it twice.
"""
from __future__ import annotations

import logging
import random
import time
from typing import Callable, TypeVar

T = TypeVar("T")
log = logging.getLogger(__name__)


class RetryableError(Exception):
    """Raise this inside the function to say 'this failure is worth retrying'."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def with_retries(fn: Callable[[], T], *, retries: int, backoff: float = 1.0, max_sleep: float = 30.0,
                 sleep: Callable[[float], None] = time.sleep, what: str = "operation") -> T:
    """Call fn(); on RetryableError wait and try again, at most `retries` extra times."""
    attempt = 0
    while True:
        try:
            return fn()
        except RetryableError as e:
            if attempt >= retries or getattr(e, "no_retry", False):
                raise
            delay = e.retry_after if e.retry_after is not None else backoff * (2 ** attempt)
            delay = min(max_sleep, delay) + random.uniform(0, 0.25 * backoff)
            log.warning("%s failed (%s); retry %d/%d in %.1fs", what, e, attempt + 1, retries, delay)
            sleep(delay)
            attempt += 1
