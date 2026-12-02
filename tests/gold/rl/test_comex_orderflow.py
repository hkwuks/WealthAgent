"""Regression tests with synthetic prices and hourly timestamps."""
import pandas as pd
import pytest

from backend.gold.ml.orderflow.hourly_features import align_xau_comex
from backend.gold.ml.rl.env_comex import ComexGoldEnv


@pytest.mark.parametrize("next_close", [95.0, 105.0])
def test_comex_long_and_short_have_opposite_pnl(next_close):
    prices = pd.DataFrame({"close": [90.0, 100.0, next_close]})
    positions = [(2, 1), (4, -1)]
    for action, direction in positions:
        env = ComexGoldEnv(prices, initial_capital=1000, margin_rate=0.10,
                           window_size=1, commission_pct=0, slippage_pct=0)
        _, _, _, opening = env.step(action)
        assert opening["pnl"] == 0
        _, _, done, settled = env.step(0)
        assert done
        assert settled["pnl"] == pytest.approx(direction * 10000 * (next_close / 100 - 1))
        assert settled["position"] == 0


def test_comex_environment_rejects_forward_return_as_feature():
    prices = pd.DataFrame({"close": [100.0, 101.0], "comex_return": [0.01, 0.0]})
    with pytest.raises(ValueError, match="comex_return"):
        ComexGoldEnv(prices, window_size=1, feature_cols=["comex_return"])


@pytest.mark.parametrize("xau_zone", [None, "Asia/Shanghai"])
def test_alignment_uses_utc_and_does_not_bridge_missing_hours(xau_zone):
    utc = pd.DatetimeIndex(["2025-01-06 14:00", "2025-01-06 15:00",
                            "2025-01-06 17:00", "2025-01-06 18:00"], tz="UTC")
    xau_index = utc.tz_convert(xau_zone)
    xau = pd.DataFrame({"quote_imbalance": [0.1, 0.2, 0.3, 0.4]}, index=xau_index)
    comex = pd.DataFrame({"close": [100.0, 102.0, 120.0, 108.0]},
                         index=utc.tz_convert("America/New_York"))

    aligned = align_xau_comex(xau.iloc[::-1], comex.iloc[::-1])

    assert aligned.index.equals(utc[[0, 2]])
    assert aligned["comex_return"].tolist() == pytest.approx([0.02, -0.10])
    assert aligned["quote_imbalance"].tolist() == pytest.approx([0.1, 0.3])
