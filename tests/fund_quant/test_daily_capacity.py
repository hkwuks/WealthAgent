from copy import deepcopy
from dataclasses import asdict
from datetime import datetime

import pandas as pd
import pytest

from backend.fund_quant.backtest.factor_execution import new_account, step
from backend.fund_quant.factors.research_data import DailyMarket
from backend.fund_quant.factors.research_data import EXCHANGE_TZ
from backend.fund_quant.factors.research import ResearchService
from backend.fund_quant.factors.research_evaluation import settings
from backend.fund_quant.backtest.portfolio_research import resolve


def market(volume):
    days = ["2025-01-02", "2025-01-03"]
    return DailyMarket({"159937": [dict(date=day, open=10, high=10, low=10, close=10, volume=v)
                                   for day, v in zip(days, [100000, volume])]})


def test_daily_volume_overrun_stops_and_restores_pending_account():
    data = market(1000)
    config = settings({"symbols": ["159937"], "initial": 50000, "minimum_fee": .1})
    account = new_account(config["initial"])
    step(account, data, pd.Timestamp("2025-01-02"), config, {"159937": 1})
    previous = deepcopy(account)
    with pytest.raises(ValueError, match="成交量"):
        step(account, data, pd.Timestamp("2025-01-03"), config, None)
    assert account == previous


def test_fill_equal_to_daily_volume_passes_without_claiming_open_liquidity():
    data = market(5000)
    config = settings({"symbols": ["159937"], "initial": 50000, "minimum_fee": 0, "commission": 0, "slippage": 0})
    account = new_account(config["initial"])
    step(account, data, pd.Timestamp("2025-01-02"), config, {"159937": 1})
    step(account, data, pd.Timestamp("2025-01-03"), config, None)
    assert account["fills"][0]["quantity"] == 5000


def test_overrun_restores_prior_asset_fills_and_cash():
    days = ["2025-01-02", "2025-01-03"]
    def bars(second_volume):
        return [dict(date=day, open=10, high=10, low=10, close=10, volume=volume)
                for day, volume in zip(days, [100000, second_volume])]
    data = DailyMarket({"518880": bars(100000), "159937": bars(100)})
    config = settings({"symbols": ["518880", "159937"], "initial": 50000})
    account = new_account(config["initial"])
    step(account, data, pd.Timestamp(days[0]), config, {"518880": .5, "159937": .5})
    before = deepcopy(account)
    with pytest.raises(ValueError, match="159937"):
        step(account, data, pd.Timestamp(days[1]), config, None)
    assert account == before


def test_paper_tracking_preserves_ledger_until_liquidity_data_changes(tmp_path):
    current = [market(1000)]
    now = datetime(2025, 1, 3, 16, tzinfo=EXCHANGE_TZ)
    service = ResearchService(tmp_path / "tracking.sqlite", loader=lambda *a, **kw: current[0], clock=lambda: now)
    config = settings({"symbols": ["159937"], "initial": 50000, "minimum_fee": .1})
    rule = asdict(resolve("hold_gold", {"weights": {"159937": 1}}))
    track = service._portfolio_state("hold_gold", {"hold_gold": rule}, config, now, now.date())
    account = track["accounts"]["hold_gold"]
    step(account, current[0], pd.Timestamp("2025-01-02"), config, {"159937": 1})
    track["after"] = "2025-01-02"
    with service._connect(write=True) as conn:
        conn.execute("INSERT INTO tracks VALUES (?, ?)", (track["id"], service._json(track)))
    before = service.track(track["id"])["accounts"]["hold_gold"]
    blocked = service.run(track["id"])
    assert blocked["live_status"] == "waiting_for_liquidity"
    assert blocked["accounts"]["hold_gold"] == before
    current[0] = market(100000)
    recovered = service.run(track["id"])
    assert recovered["live_status"] == "updated"
    assert len(recovered["accounts"]["hold_gold"]["fills"]) == 1
