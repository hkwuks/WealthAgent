import pytest

from backend.core.target_execution import AmbiguousBuyPriority
from backend.fund_quant.backtest.factor_execution import new_account, step
from backend.fund_quant.factors.research_data import DailyMarket
from backend.fund_quant.factors.research_evaluation import settings


def test_market_dictionary_order_does_not_change_cash_limited_fills():
    rows = [{'date': '2025-01-02', 'open': 5, 'high': 5, 'low': 5, 'close': 5, 'volume': 100000},
            {'date': '2025-01-03', 'open': 5.1, 'high': 5.1, 'low': 5.1, 'close': 5.1, 'volume': 100000}]
    cfg = settings({'symbols': ['510300', '518880'], 'initial': 1000, 'commission': 0,
                    'minimum_fee': 0, 'slippage': 0})
    cfg['reference_sizing'] = True

    def execute(symbols):
        market = DailyMarket({symbol: rows for symbol in symbols})
        account = new_account(1000)
        step(account, market, market.calendar[0], cfg, {'510300': .5, '518880': .5})
        with pytest.raises(AmbiguousBuyPriority):
            step(account, market, market.calendar[1], cfg, None)
        return account['positions'], account['cash']

    assert execute(['510300', '518880']) == execute(['518880', '510300'])
