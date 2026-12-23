import pytest

from backend.core.strategy import TargetWeights
from backend.core.target_execution import AmbiguousBuyPriority
from backend.fund_quant.backtest.factor_execution import new_account, step
from backend.fund_quant.factors.research_data import DailyMarket
from backend.fund_quant.factors.research_evaluation import settings


def setup():
    rows = [{'date': '2025-01-02', 'open': 5, 'high': 5, 'low': 5, 'close': 5, 'volume': 100000},
            {'date': '2025-01-03', 'open': 5.1, 'high': 5.1, 'low': 5.1, 'close': 5.1, 'volume': 100000}]
    symbols = ('510300', '518880')
    market = DailyMarket({s: rows for s in symbols})
    config = settings({'symbols': list(symbols), 'initial': 1000, 'commission': 0,
                       'minimum_fee': 0, 'slippage': 0})
    config['reference_sizing'] = True
    return market, config


def test_explicit_priority_controls_cash_limited_purchase():
    market, config = setup()
    for first in ('510300', '518880'):
        account = new_account(1000)
        other = '518880' if first == '510300' else '510300'
        target = TargetWeights({'510300': .5, '518880': .5}, priority=(first, other))
        step(account, market, market.calendar[0], config, target)
        assert account['pending']['priority'] == (first, other)
        step(account, market, market.calendar[1], config, None)
        assert list(account['positions']) == [first]


def test_ambiguous_priority_fails_without_changing_account():
    from copy import deepcopy
    market, config = setup()
    account = new_account(1000)
    step(account, market, market.calendar[0], config, {'510300': .5, '518880': .5})
    before = deepcopy(account)
    with pytest.raises(AmbiguousBuyPriority):
        step(account, market, market.calendar[1], config, None)
    assert account == before


def test_priority_must_cover_each_positive_target_once():
    market, config = setup()
    account = new_account(1000)
    with pytest.raises(ValueError, match='priority'):
        step(account, market, market.calendar[0], config,
             TargetWeights({'510300': .5, '518880': .5}, priority=('510300',)))


def test_pending_priority_and_weights_survive_json_and_caller_mutation():
    import json
    market, config = setup()
    account = new_account(1000)
    weights = {'510300': .5, '518880': .5}
    step(account, market, market.calendar[0], config,
         TargetWeights(weights, priority=('518880', '510300')))
    weights['518880'] = 0
    account = json.loads(json.dumps(account))
    step(account, market, market.calendar[1], config, None)
    assert account['positions'] == {'518880': 100}


def test_direct_execution_rolls_back_completed_sales_before_ambiguity():
    from copy import deepcopy
    from backend.core.target_execution import trade_targets

    old = {'open': 10., 'dividend': 0., 'split': 1., 'volume': 100000}
    new = {'open': 5.1, 'dividend': 0., 'split': 1., 'volume': 100000}
    rows = {'159915': old, '510300': new, '518880': new}
    account = new_account(0)
    account['positions'] = {'159915': 100}
    account['marked'] = {'159915': 10.}
    account['pending'] = {'weights': {'510300': .5, '518880': .5}, 'signal': '2025-01-02', 'attempts': 0}
    before = deepcopy(account)
    with pytest.raises(AmbiguousBuyPriority):
        trade_targets(account, '2025-01-03', rows, {'159915': 10., '510300': 5., '518880': 5.},
                      {'reference_sizing': True, 'slippage': 0}, order_fee=lambda *args: 0,
                      venue_limit=lambda *args, **kwargs: False, lot_size=lambda symbol: 100)
    assert account == before


def test_ambiguity_accounts_for_minimum_commission():
    market, config = setup()
    config['minimum_fee'] = 10
    account = new_account(1020)
    step(account, market, market.calendar[0], config, {'510300': .5, '518880': .5})
    with pytest.raises(AmbiguousBuyPriority):
        step(account, market, market.calendar[1], config, None)


def test_unordered_targets_execute_when_all_buys_are_affordable():
    market, config = setup()
    account = new_account(1100)
    step(account, market, market.calendar[0], config, {'510300': .5, '518880': .5})
    step(account, market, market.calendar[1], config, None)
    assert account['positions'] == {'510300': 100, '518880': 100}
    assert account['cash'] == 80


def test_priority_is_preserved_when_blocked_target_retries():
    days = ('2025-01-02', '2025-01-03', '2025-01-06')
    def rows(volumes):
        return [dict(date=day, open=5, high=5, low=5, close=5, volume=volume)
                for day, volume in zip(days, volumes)]
    market = DailyMarket({'510300': rows((10000, 0, 10000)), '518880': rows((10000, 10000, 10000))})
    config = settings({'symbols': ['510300', '518880'], 'initial': 1000,
                       'commission': 0, 'minimum_fee': 0, 'slippage': 0})
    config['retry_targets'] = True
    account = new_account(1000)
    target = TargetWeights({'510300': .5, '518880': .5}, priority=('510300', '518880'))
    step(account, market, market.calendar[0], config, target)
    step(account, market, market.calendar[1], config, None)
    assert account['pending']['priority'] == ('510300', '518880')
    step(account, market, market.calendar[2], config, None)
    assert account['positions'] == {'510300': 100, '518880': 100}
    assert account['pending'] is None


def test_unexpected_error_after_first_fill_restores_account(monkeypatch):
    from copy import deepcopy
    from backend.fund_quant.backtest import factor_execution

    market, config = setup()
    account = new_account(1100)
    target = TargetWeights({'510300': .5, '518880': .5}, priority=('518880', '510300'))
    step(account, market, market.calendar[0], config, target)
    before = deepcopy(account)
    def fail_second(symbol, *args):
        if symbol == '510300':
            raise RuntimeError('fee source failed')
        return 0
    monkeypatch.setattr(factor_execution, 'order_fee', fail_second)
    with pytest.raises(RuntimeError, match='fee source'):
        step(account, market, market.calendar[1], config, None)
    assert account == before
