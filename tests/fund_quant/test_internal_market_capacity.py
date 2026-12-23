import pytest

from backend.fund_quant.backtest.factor_execution import new_account, step
from backend.fund_quant.factors.research_data import DailyMarket
from backend.fund_quant.factors.research_evaluation import settings


def test_internal_research_can_execute_more_assets_without_weakening_default_limit():
    names = [f'51{number:04d}' for number in range(13)]
    rows = [{'date': d, 'open': .5, 'high': .5, 'low': .5, 'close': .5, 'volume': 100000}
            for d in ('2025-01-02', '2025-01-03')]
    raw = {name: rows for name in names}
    with pytest.raises(ValueError):
        DailyMarket(raw)
    with pytest.raises(ValueError):
        settings({'symbols': names})
    with pytest.raises(ValueError):
        settings({'symbols': names, 'max_symbols': None})
    market = DailyMarket(raw, max_symbols=None)
    cfg = settings({'symbols': names, 'initial': 1300, 'minimum_fee': 0,
                    'commission': 0, 'slippage': 0}, max_symbols=None)
    account = new_account(1300)
    step(account, market, market.calendar[0], cfg, {name: 1 / 13 for name in names})
    step(account, market, market.calendar[1], cfg, None)
    assert len(account['positions']) == 13
