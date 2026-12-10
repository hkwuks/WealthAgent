import numpy as np
import pytest

from backend.fund_quant.factors.studies.market_timing import FRICTIONLESS, load_asset, replay as replay_etf
from backend.fund_quant.factors.studies.minute_timing import limit_path, replay as replay_stock


def test_reseal_needs_ordered_minutes_and_recorded_trades():
    minutes = np.array([600, 601, 602])
    prices = np.array([11., 10.8, 11.])
    assert limit_path(minutes, prices, prices, prices, np.ones(3), 11.) == "resealed"
    assert limit_path(minutes, prices, prices, prices, np.array([1, 1, 0]), 11.) == "opened_unconfirmed"
    lower = np.array([10.8, 10.8, 10.8])
    assert limit_path(minutes, lower, prices, prices, np.ones(3), 11.) == "ambiguous_touch"


def test_etf_same_day_rule_requires_an_eligible_product():
    days = ["2026-01-02", "2026-01-05", "2026-01-06"]
    raw = {"bars": [{"date": day, "open": "1.00", "close": "1.01", "volume": 10000}
                    for day in days], "dividends": [], "splits": {}}
    entry = load_asset(raw)
    with pytest.raises(ValueError, match=r"T\+0"):
        replay_etf("510300", entry, days, days[1], days[-1], "day_daily", FRICTIONLESS)
    gold = replay_etf("518880", entry, days, days[1], days[-1], "day_daily", FRICTIONLESS)
    assert gold["counts"]["buy"] == gold["counts"]["sell"] == 1
    assert gold["final"] == 50500
    shenzhen_gold = replay_etf("159937", entry, days, days[1], days[-1], "day_daily", FRICTIONLESS)
    assert shenzhen_gold["counts"]["buy"] == shenzhen_gold["counts"]["sell"] == 1


def test_stock_minute_entry_exits_at_the_following_open():
    days = ["2026-01-05", "2026-01-06", "2026-01-07"]
    prices = np.array([[10.], [10.5], [10.]])
    ok = np.ones((3, 1), dtype=bool)
    market = {"days": days, "codes": ["600036"], "open": prices, "close": prices,
              "execution_factor": np.ones_like(prices), "sellable": ok, "close_sellable": ok}

    result = replay_stock(market, [(0, 0, 10., 1)], 0, 2, FRICTIONLESS)
    assert result["counts"]["bought"] == result["counts"]["sold"] == 1
    assert 52300 < result["final"] < 52500
