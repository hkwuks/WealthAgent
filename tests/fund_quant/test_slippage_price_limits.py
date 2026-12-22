import pytest

from backend.core.target_execution import trade_targets
from backend.fund_quant.backtest.factor_execution import _venue_limit, new_account, order_fee, queue_targets


@pytest.mark.parametrize('sell,quote', [(True, 9.01), (False, 10.99)])
@pytest.mark.parametrize('source', ['explicit', 'derived', 'estimated'])
def test_slippage_cannot_cross_price_limits(sell, quote, source):
    account = new_account(5000)
    if sell:
        account['cash'] = 0
        account['positions']['518880'] = 100
    queue_targets(account, '2024-01-01', {'518880': 0 if sell else 1})
    row = {'open': quote, 'close': quote, 'volume': 10000, 'dividend': 0., 'split': 1.}
    if source != 'estimated':
        prefix = '' if source == 'explicit' else 'derived_'
        row.update({prefix + 'limit_down': 9., prefix + 'limit_up': 11.})
    config = {'slippage': .01, 'commission': 0., 'minimum_fee': 0., 'retry_targets': True,
              'dated_etf_limits': True}
    retry = trade_targets(account, '2024-01-02', {'518880': row}, {'518880': 10.}, config,
                          order_fee=order_fee, venue_limit=_venue_limit, lot_size=lambda _: 100)
    assert not account['fills']
    assert account['blocked'][-1]['reason'] == 'price_limit_or_guard'
    assert retry == {'518880'}


def test_slippage_inside_limits_still_executes():
    account = new_account(1000)
    account['cash'] = 0
    account['positions']['518880'] = 100
    queue_targets(account, '2024-01-01', {'518880': 0})
    row = {'open': 10., 'close': 10., 'volume': 10000, 'dividend': 0., 'split': 1.,
           'limit_down': 9., 'limit_up': 11.}
    config = {'slippage': .01, 'commission': 0., 'minimum_fee': 0.}
    trade_targets(account, '2024-01-02', {'518880': row}, {'518880': 10.}, config,
                  order_fee=order_fee, venue_limit=_venue_limit, lot_size=lambda _: 100)
    assert account['fills'][0]['price'] == pytest.approx(9.9)
