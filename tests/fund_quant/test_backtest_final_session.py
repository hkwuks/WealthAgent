import pandas as pd

from backend.fund_quant.backtest.portfolio_research import PortfolioPreset, run_portfolio
from backend.fund_quant.factors.research_data import DailyMarket
from backend.fund_quant.factors.research_evaluation import settings


def _market():
    days = pd.bdate_range('2018-01-01', periods=360)
    i = next(i for i in range(270, 350) if days[i].month != days[i + 1].month)
    rows = []
    for j, day in enumerate(days):
        price = 100. if j < i else 150.
        rows.append({'date': str(day.date()), 'open': price, 'high': price, 'low': price,
                     'close': price, 'volume': 10000000})
    rows[i]['open'] = rows[i]['low'] = 100.
    return days, i, DailyMarket({'518880': rows})


def test_final_session_settles_previous_close_order():
    days, i, market = _market()
    cfg = settings({'symbols': ['518880'], 'initial': 500000, 'commission': 0.,
                    'minimum_fee': 0., 'slippage': 0.})
    rule = PortfolioPreset('half', {'518880': .5}, 'month')
    short = run_portfolio(market, cfg, rule, list(days[i:i + 2]))
    long = run_portfolio(market, cfg, rule, list(days[i:i + 3]))
    assert short['fills'] == [f for f in long['fills'] if f['day'] <= str(days[i + 1].date())]
    assert short['fills'][-1]['signal'] == str(days[i].date())
    assert short['fills'][-1]['side'] == 'sell'
    assert short['pending'] is None


def test_final_close_is_not_queued_for_history_but_paper_can_resume():
    days, i, market = _market()
    cfg = settings({'symbols': ['518880'], 'initial': 500000, 'commission': 0.,
                    'minimum_fee': 0., 'slippage': 0.})
    rule = PortfolioPreset('half', {'518880': .5}, 'month')
    sessions = list(days[i - 1:i + 1])
    historical = run_portfolio(market, cfg, rule, sessions)
    paper = run_portfolio(market, cfg, rule, sessions, frozen=str(days[i - 2].date()))
    assert historical['pending'] is None
    assert paper['pending']['signal'] == str(days[i].date())
