from datetime import date
from decimal import Decimal

import pytest

from backend.core.cash_yield import reported_yield_bounds


def bounds(start, end, amount, units):
    return reported_yield_bounds(start, end, amount, units, held_from=start, held_through=end)


def test_one_day_exact_for_fixed_units():
    assert bounds(date(2025, 1, 3), date(2025, 1, 3), Decimal('0.3412'), 10) == (Decimal('0.03'), Decimal('0.03'))


def test_weekend_aggregate_bounds_daily_truncation():
    # Two possible daily allocations of 0.01 yuan: (0.01, 0) and (0.005, 0.005).
    assert bounds(date(2025, 1, 4), date(2025, 1, 5), Decimal('0.01'), 100) == (Decimal('0.00'), Decimal('0.01'))


def test_long_interval_cannot_have_negative_return_bound():
    assert bounds(date(2025, 1, 1), date(2025, 1, 10), Decimal('0.001'), 100) == (Decimal('0.00'), Decimal('0.00'))


def test_rejects_partial_holding_period():
    with pytest.raises(ValueError):
        reported_yield_bounds(date(2025, 1, 4), date(2025, 1, 5), Decimal('0.01'), 100,
                              held_from=date(2025, 1, 5), held_through=date(2025, 1, 5))


@pytest.mark.parametrize('start,end,amount,units', [
    (date(2025, 1, 2), date(2025, 1, 1), Decimal('1'), 1),
    (date(2025, 1, 1), date(2025, 1, 1), Decimal('-1'), 1),
    (date(2025, 1, 1), date(2025, 1, 1), Decimal('NaN'), 1),
    (date(2025, 1, 1), date(2025, 1, 1), Decimal('1'), -1),
    (date(2025, 1, 1), date(2025, 1, 1), Decimal('1'), 1.5),
])
def test_rejects_unverifiable_inputs(start, end, amount, units):
    with pytest.raises(ValueError):
        bounds(start, end, amount, units)
