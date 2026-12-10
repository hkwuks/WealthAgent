import pandas as pd
import pytest

from backend.fund_quant.backtest.factor_execution import new_account
from backend.fund_quant.backtest.portfolio_research import PortfolioPreset, run_portfolio
from backend.fund_quant.backtest.strategy_conditions import freeze_conditions
from backend.fund_quant.factors.research_data import DailyMarket


def setup():
    days = pd.bdate_range('2025-01-28', '2025-02-06')
    rows = [dict(date=str(day.date()), open=10, high=10, low=10, close=10, volume=100000)
            for day in days]
    market = DailyMarket({'518880': rows})
    condition = {'factor_id': 'price', 'version': 1, 'op': '>', 'threshold': 5}
    rules = freeze_conditions({'buy': {'tests': [condition]}},
                              lambda key, version: {'id': key, 'label': key, 'formula': 'close', 'direction': 1})
    config = dict(initial=50000, commission=.00005, minimum_fee=.1, slippage=0)
    return market, rules, config


def test_daily_and_monthly_condition_use_distinct_decision_dates():
    market, conditions, config = setup()
    sessions = market.calendar
    daily = run_portfolio(market, config, PortfolioPreset('daily', {'518880': 1}, 'daily', conditions=conditions), sessions)
    monthly = run_portfolio(market, config, PortfolioPreset('monthly', {'518880': 1}, 'month', conditions=conditions), sessions)
    assert daily['fills'][0]['signal'] == '2025-01-28'
    assert monthly['fills'][0]['signal'] == '2025-01-31'
    assert monthly['fills'][0]['day'] == '2025-02-03'


def test_month_end_tracking_uses_next_calendar_session_when_market_ends():
    market, conditions, config = setup()
    sessions = [d for d in market.calendar if d <= pd.Timestamp('2025-01-31')]
    partial = DailyMarket({'518880': [{'date': str(d.date()), **market.bars['518880'][d]} for d in sessions]})
    next_sessions = {d: market.calendar[market.calendar.index(d) + 1] for d in sessions}
    preset = PortfolioPreset('monthly', {'518880': 1}, 'month', conditions=conditions)
    state = run_portfolio(partial, config, preset, sessions, account=new_account(50000),
                          frozen='2025-01-27', next_sessions=next_sessions)
    assert state['pending']['signal'] == '2025-01-31'
    run_portfolio(market, config, preset, [d for d in market.calendar if d > sessions[-1]],
                  account=state, frozen='2025-01-27')
    assert state['fills'][0]['day'] == '2025-02-03'



def test_condition_replay_uses_unified_engine(monkeypatch):
    from backend.core import BacktestEngine
    original = BacktestEngine.run_sessions
    calls = []
    def record(engine, *args, **kwargs):
        calls.append(True)
        return original(engine, *args, **kwargs)
    monkeypatch.setattr(BacktestEngine, 'run_sessions', record)
    market, conditions, config = setup()
    run_portfolio(market, config, PortfolioPreset('daily', {'518880': 1}, 'daily', conditions=conditions), market.calendar)
    assert calls == [True]



def test_unverified_old_condition_track_waits_without_replaying(tmp_path):
    import json
    from datetime import datetime
    from backend.fund_quant.factors.research import ResearchService
    from backend.fund_quant.factors.research_data import EXCHANGE_TZ
    now = datetime(2025, 2, 4, 16, tzinfo=EXCHANGE_TZ)
    service = ResearchService(tmp_path / 'research.sqlite', clock=lambda: now,
                              loader=lambda *a, **kw: (_ for _ in ()).throw(AssertionError('不应加载行情')))
    _, conditions, _ = setup()
    rule = {'label': 'old', 'weights': {'518880': 1}, 'period': 'month', 'conditions': conditions}
    item = service._portfolio_state('conditions', {'conditions': rule}, {'initial': 50000}, now,
                                    pd.Timestamp('2025-01-01').date())
    before = item['accounts']
    with service._connect(write=True) as con:
        con.execute('INSERT INTO tracks VALUES (?, ?)', (item['id'], service._json(item)))
    result = service.run(item['id'])
    assert result['live_status'] == 'waiting_for_schedule_review'
    with service._connect() as con:
        after = json.loads(con.execute('SELECT data FROM tracks WHERE id=?', (item['id'],)).fetchone()[0])
    assert after['accounts'] == before
