from datetime import date

import pandas as pd
import pytest

from backend.core.factor.expression import Expression, ExpressionFactor
from backend.core.factor.mining import CombinatorialSearch, FormulaSearch


class Feed:
    def __init__(self, volumes):
        self.frame = pd.DataFrame(
            {"volume": volumes},
            index=pd.date_range("2025-01-01", periods=len(volumes)),
        )

    def factor_frame(self, symbol, as_of):
        return self.frame.loc[:pd.Timestamp(as_of)]


def test_volume_ratio_excludes_signal_bar_and_future():
    factor = ExpressionFactor("volume", "量比", "volume / mean(lag(volume, 1), 2)")
    for future in (0, 1000):
        value = factor.compute(["A"], date(2025, 1, 3), 20, Feed([10, 20, 30, future]))
        assert value == {"A": 2.0}


@pytest.mark.parametrize("formula", ["lead(close, 1)", "lag(close, -1)", "close.__class__",
                                     "mean(close, 9999)", "abs(close, 2)", "open[0]", "1.0e999"])
def test_formula_rejects_unbounded_or_unsafe_operations(formula):
    with pytest.raises(ValueError):
        Expression(formula)


def test_derived_candidates_can_be_instantiated():
    from backend.core.factor.factor import Factor
    from backend.core.factor.models import FactorMeta

    class Sample(Factor):
        meta = FactorMeta("sample", "测试", "technical", "fund", "", 1)

        def compute(self, symbols, as_of, lookback, data):
            return {"A": 2.0, "B": -3.0}

    combo = CombinatorialSearch()._build_combo_factor(Sample, Sample, "+")
    assert combo().compute([], date.today(), 2, None) == {"A": 4.0, "B": -6.0}
    formula = FormulaSearch()._crossover(Sample, Sample)
    assert formula().compute([], date.today(), 2, None) == {"A": 2.0, "B": -3.0}
