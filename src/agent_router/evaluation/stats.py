"""Counting, with how much a count says.

Nothing here knows what a case is. A share of a few cases says little, and
the interval is what a threshold is held against, never the share itself: 9
of 10 is not "90 %", it is somewhere between 60 % and 98 %.

Shares are handed on in basis points (hundredths of a per cent), whole
numbers, so that a report is the same document on every machine. A lower end
is rounded down and an upper end up: a rounding never makes a result look
better than it is.
"""

from __future__ import annotations

from collections.abc import Sequence
from math import ceil, comb, floor, sqrt

#: The two-sided 95 % point of the normal distribution.
Z95 = 1.959963984540054
BASIS = 10_000


def wilson(hits: int, of: int) -> tuple[int, int]:
    """The 95 % score interval of a share, in basis points. Nothing counted: anything.

    Wilson's interval and not the textbook one: with a handful of cases, or a
    share near all or none, the textbook interval is narrower than what is
    known and can leave the range of a share altogether.
    """
    if not 0 <= hits <= of:
        raise ValueError("a share is some of what was counted")
    if of == 0:
        return 0, BASIS
    share = hits / of
    spread = Z95 * Z95 / of
    centre = (share + spread / 2) / (1 + spread)
    half = Z95 * sqrt(share * (1 - share) / of + spread / (4 * of)) / (1 + spread)
    low = 0 if hits == 0 else max(0, floor((centre - half) * BASIS + 1e-9))
    high = BASIS if hits == of else min(BASIS, ceil((centre + half) * BASIS - 1e-9))
    return low, high


def enough(percent: int) -> int:
    """How many cases, every one of them passed, put the lower end at ``percent`` or above.

    The least a sample can be for a threshold to be reachable at all. With a
    single failure it takes more.
    """
    if not 0 <= percent <= 100:
        raise ValueError("a percentage")
    if percent == 100:
        raise ValueError("no number of cases shows that every case passes")
    count = 1
    while wilson(count, count)[0] < percent * 100:
        count += 1
    return count


def sign_test(worse: int, better: int) -> int:
    """How surprising a split between two arms is if neither is better, in basis points.

    For the cases two arms were both asked and decided differently: ``worse``
    went against the later arm and ``better`` for it. The exact two-sided
    probability of a split at least this uneven when each case is a coin
    (McNemar's exact test). Cases the arms agree on say nothing about which
    is better and are not counted. Rounded up.
    """
    if worse < 0 or better < 0:
        raise ValueError("counts")
    total = worse + better
    if total == 0:
        return BASIS
    tail = sum(comb(total, k) for k in range(min(worse, better) + 1))
    # In whole numbers: a probability that is above nothing is never rounded to nothing.
    return min(BASIS, -(-(2 * tail * BASIS) // (1 << total)))


def quantile(values: Sequence[int], percent: int) -> int | None:
    """The value that ``percent`` of the values are at or below (nearest rank). None of none."""
    if not 0 < percent <= 100:
        raise ValueError("a percentage above zero")
    if not values:
        return None
    ordered = sorted(values)
    # In whole numbers: 14 % of 50 values is the seventh, which a fraction makes the eighth.
    return ordered[max(0, -(-(percent * len(ordered)) // 100) - 1)]
