"""Money helpers.

All money in this project is an *integer count of minor units* (cents/paise).
Floats never touch money.  Percentages are integer basis points (1% = 100 bps),
so "12.5%" is 1250 bps.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Sequence

BPS = 10_000


def percent_to_bps(percent: Decimal | int | str) -> int:
    """Convert a percentage (max 2 decimals) to integer basis points."""
    d = Decimal(str(percent)) * 100
    if d != d.to_integral_value():
        raise ValueError("percent supports at most 2 decimal places")
    return int(d)


def apply_bps(amount: int, bps: int) -> int:
    """amount * bps / 10000, rounded half up, in pure integer arithmetic.

    This is THE rounding rule of the engine (documented in docs/DESIGN.md).
    """
    return (amount * bps + BPS // 2) // BPS


def spread(total: int, weights: Sequence[int]) -> list[int]:
    """Split `total` across lines in proportion to `weights`, losing no cent.

    Largest-remainder method on exact integers:
      share_i = floor(total * w_i / W), then the leftover cents go to the lines
      with the largest remainder; ties go to the LAST line.

    Guarantees: sum(result) == total; 0 <= result[i] <= weights[i] when
    total <= sum(weights).  Example: spread(1000, [1000]*3) == [333, 333, 334].
    """
    if total < 0:
        raise ValueError("total must be >= 0")
    n = len(weights)
    if n == 0:
        if total:
            raise ValueError("cannot spread a non-zero total over no lines")
        return []
    if any(w < 0 for w in weights):
        raise ValueError("weights must be >= 0")
    w_sum = sum(weights)
    if w_sum == 0:
        if total:
            raise ValueError("cannot spread a non-zero total over zero weight")
        return [0] * n
    shares = [total * w // w_sum for w in weights]
    remainders = [total * w % w_sum for w in weights]
    leftover = total - sum(shares)
    # largest remainder first; ties -> higher index (last line) first
    order = sorted(range(n), key=lambda i: (remainders[i], i), reverse=True)
    for i in order[:leftover]:
        shares[i] += 1
    return shares
