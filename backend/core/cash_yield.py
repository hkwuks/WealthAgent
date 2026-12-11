"""Bounds for income reported over intervals rather than individual days."""

from datetime import date
from decimal import Decimal, ROUND_DOWN


def reported_yield_bounds(start, end, amount_per_100_units, units, *, held_from, held_through):
    """Bound daily-cent-truncated income when only an interval total is reported.

    The caller must establish that units stayed fixed throughout the inclusive
    interval, each day's income was nonnegative, and the reported interval
    amount is exact. This does not infer daily yields or book cash.
    """
    dates = (start, end, held_from, held_through)
    if (any(type(value) is not date for value in dates) or end < start
            or held_from > start or held_through < end or held_through < held_from
            or type(units) is not int or units < 0
            or not isinstance(amount_per_100_units, Decimal)
            or not amount_per_100_units.is_finite() or amount_per_100_units < 0):
        raise ValueError("收益区间、固定持有期间或非负收益无效")
    days = (end - start).days + 1
    upper = (amount_per_100_units * units / Decimal(100)).quantize(Decimal('0.01'), rounding=ROUND_DOWN)
    lower = max(Decimal('0.00'), upper - Decimal('0.01') * (days - 1))
    return lower, upper
