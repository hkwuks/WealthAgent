from copy import deepcopy
from dataclasses import asdict
from datetime import datetime

import pandas as pd
import pytest

from backend.core.target_execution import trade_targets
from backend.fund_quant.backtest.factor_execution import new_account, queue_targets, step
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


def test_distinct_intraday_windows_do_not_share_volume_budgets():
    account = new_account(1000)
    row = {'open': 10., 'close': 10., 'volume': 100, 'dividend': 0., 'split': 1.}
    config = {'slippage': 0}
    kwargs = {'order_fee': lambda *args: 0, 'venue_limit': lambda *args, **kwargs: False,
              'lot_size': lambda _: 100}
    queue_targets(account, '2025-01-02T09:35:00', {'518880': 1})
    trade_targets(account, '2025-01-02', {'518880': row}, {}, config,
                  liquidity_window='2025-01-02T09:36:00', **kwargs)
    queue_targets(account, '2025-01-02T09:37:00', {'518880': 0})
    with pytest.raises(ValueError, match='成交量'):
        trade_targets(account, '2025-01-02', {'518880': row}, {}, config,
                      liquidity_window='2025-01-02T09:36:00', **kwargs)
    trade_targets(account, '2025-01-02', {'518880': row}, {}, config,
                  liquidity_window='2025-01-02T09:38:00', **kwargs)
    assert [fill['quantity'] for fill in account['fills']] == [100, 100]
    assert account['cash'] == 1000


def test_intraday_window_rejects_unclassified_prior_same_day_fills():
    account = new_account(1000)
    account['fills'].append({'day': '2025-01-02', 'symbol': '518880', 'quantity': 100})
    queue_targets(account, '2025-01-02T09:35:00', {'518880': 1})
    row = {'open': 10., 'close': 10., 'volume': 1000, 'dividend': 0., 'split': 1.}
    with pytest.raises(ValueError, match='混合'):
        trade_targets(account, '2025-01-02', {'518880': row}, {}, {'slippage': 0},
                      liquidity_window='2025-01-02T09:36:00', order_fee=lambda *args: 0,
                      venue_limit=lambda *args, **kwargs: False, lot_size=lambda _: 100)


def test_unclassified_volume_is_rejected_before_other_asset_is_mutated():
    account = new_account(1000)
    account['fills'].append({'day': '2025-01-02', 'symbol': '159937', 'quantity': 100})
    queue_targets(account, '2025-01-02T09:35:00', {'518880': .5, '159937': .5})
    before = deepcopy(account)
    row = {'open': 5., 'close': 5., 'volume': 1000, 'dividend': 0., 'split': 1.}
    with pytest.raises(ValueError, match='混合'):
        trade_targets(account, '2025-01-02', {'518880': row, '159937': row}, {}, {'slippage': 0},
                      liquidity_window='2025-01-02T09:36:00', order_fee=lambda *args: 0,
                      venue_limit=lambda *args, **kwargs: False, lot_size=lambda _: 100)
    assert account == before


def test_overrun_restores_prior_asset_fills_and_cash():
    from backend.core.strategy import TargetWeights
    days = ["2025-01-02", "2025-01-03"]
    def bars(second_volume):
        return [dict(date=day, open=10, high=10, low=10, close=10, volume=volume)
                for day, volume in zip(days, [100000, second_volume])]
    data = DailyMarket({"518880": bars(100000), "159937": bars(100)})
    config = settings({"symbols": ["518880", "159937"], "initial": 50000})
    account = new_account(config["initial"])
    step(account, data, pd.Timestamp(days[0]), config,
         TargetWeights({"518880": .5, "159937": .5}, priority=("518880", "159937")))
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


def test_paper_tracking_marks_ambiguous_priority_without_changing_ledger(tmp_path, monkeypatch):
    from backend.core.target_execution import AmbiguousBuyPriority

    current = market(100000)
    now = datetime(2025, 1, 3, 16, tzinfo=EXCHANGE_TZ)
    service = ResearchService(tmp_path / 'tracking.sqlite', loader=lambda *a, **kw: current, clock=lambda: now)
    config = settings({'symbols': ['159937'], 'initial': 50000, 'minimum_fee': .1})
    rule = asdict(resolve('hold_gold', {'weights': {'159937': 1}}))
    track = service._portfolio_state('hold_gold', {'hold_gold': rule}, config, now, now.date())
    track['after'] = '2025-01-02'
    with service._connect(write=True) as conn:
        conn.execute('INSERT INTO tracks VALUES (?, ?)', (track['id'], service._json(track)))
    before = service.track(track['id'])['accounts']['hold_gold']

    def fail(*args):
        raise AmbiguousBuyPriority('priority required')

    monkeypatch.setattr(service, '_run_portfolio_track', fail)
    blocked = service.run(track['id'])
    assert blocked['live_status'] == 'waiting_for_priority'
    assert blocked['accounts']['hold_gold'] == before
