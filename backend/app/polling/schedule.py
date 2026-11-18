"""Next-poll interval (architecture §8). Pure apart from the injected random source."""

from __future__ import annotations

import random
from collections.abc import Callable

from app.diff.model import Availability

JITTER = 0.10


def next_interval_seconds(
    *,
    base: float,
    not_found_cap: float,
    availability: Availability,
    consecutive_not_found: int,
    rand: Callable[[], float] = random.random,
) -> float:
    interval = base
    if availability is Availability.NEVER_SEEN and consecutive_not_found >= 1:
        interval = min(base * 2 ** min(consecutive_not_found - 1, 32), not_found_cap)  # no float overflow
    return interval * (1 + JITTER * (2 * rand() - 1))


def retry_backoff_seconds(attempt: int, rand: Callable[[], float] = random.random) -> float:
    """2 s, 4 s, 8 s … with ±20 % jitter (architecture §7.1)."""
    return 2.0**attempt * (1 + 0.2 * (2 * rand() - 1))
