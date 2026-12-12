import asyncio
import threading
import time
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from backend.api import fund_quant
from backend.gold.core.models import OrderStatus, SignalDirection
from backend.gold.trading.execution.executor import LiveExecutor
from backend.gold.trading.connectors.ctp_client import CtpClient, _ORDER_STATUS_MAP
from backend.core.aligned_nav import align_nav_histories


def test_benchmark_needs_two_common_dates(monkeypatch):
    rows = {'A': [{'date': '2024-01-01', 'nav': 100}, {'date': '2024-01-02', 'nav': 110}],
            'B': [{'date': '2024-01-02', 'nav': 100}, {'date': '2024-01-03', 'nav': 110}]}
    monkeypatch.setattr(fund_quant, 'get_nav_history', lambda code, *_: rows[code])
    assert fund_quant._equal_weight_benchmark_return(['A', 'B'], '2024-01-01', '2024-01-03') is None


def test_common_nav_dates_not_same_length_tails():
    histories = {'A': [('2024-01-01', 1), ('2024-01-02', 2), ('2024-01-04', 4)],
                 'B': [('2024-01-01', 10), ('2024-01-03', 30), ('2024-01-04', 40)]}
    assert align_nav_histories(histories, ['A', 'B'], min_points=2) == {'A': [1, 4], 'B': [10, 40]}
    assert align_nav_histories(histories, ['A', 'B'], min_points=3) == {}
    assert align_nav_histories(histories, ['A', 'B'], through='2024-01-03', min_points=2) == {}


def test_risk_parity_rebalance_receives_date_aligned_histories(monkeypatch):
    from backend.fund_quant.adapter import AuroraRiskParity
    days = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(25)]
    strategy = AuroraRiskParity()
    strategy._hist = {'A': [(day, i + 1) for i, day in enumerate(days)],
                      'B': [(day, (i + 1) * 10) for i, day in enumerate(days) if i != 10]}
    received = {}
    def compute(series, codes):
        received.update(series)
        return {}
    monkeypatch.setattr(strategy, '_compute_weights', compute)
    strategy._rebalance(days[-1])
    assert len(received['A']) == len(received['B']) == 24
    assert received['B'] == [value * 10 for value in received['A']]


def test_all_weather_signal_uses_selected_pool():
    result = fund_quant._all_weather_current_signal(['000001', '000002'], {}, 10000)
    assert set(result['weights']) <= {'000001', '000002'}
    assert '资产类别' in result['reason']
    known = fund_quant._all_weather_current_signal(['510300', '518880'], {}, 10000)
    assert set(known['weights']) == {'510300', '518880'}


def test_freshness_does_not_hide_oldest_fund():
    today = date.today()
    rows = {'A': [{'date': (today - timedelta(days=500)).isoformat(), 'nav': 1}],
            'B': [{'date': today.isoformat(), 'nav': 1}]}
    assert fund_quant._data_freshness(rows) < 0.5


def test_attribution_refuses_missing_real_inputs():
    result = asyncio.run(fund_quant.attribution_brinson('000001', '2026-01-01', '2026-06-30'))
    assert result['success'] is False
    assert '不足' in result['message']


def test_monthly_returns_compound_returns_and_update_statistics(monkeypatch):
    navs = [{'date': (date(2026, 1, 2) + timedelta(days=i)).isoformat(), 'nav': 100.0}
            for i in range(30)]
    navs.extend([
        {'date': '2026-02-02', 'nav': 110.0},
        {'date': '2026-02-03', 'nav': 99.0},
        {'date': '2026-03-02', 'nav': 108.9},
        {'date': '2026-03-03', 'nav': 119.79},
        {'date': '2026-04-01', 'nav': 100.06},
        {'date': '2026-04-02', 'nav': 119.79},
    ])
    monkeypatch.setattr(fund_quant, 'get_nav_history', lambda _: navs)

    result = asyncio.run(fund_quant.monthly_returns('000001'))['data']

    assert result['matrix'] == [
        {'year': 2026, 'month': 1, 'return': 0.0},
        {'year': 2026, 'month': 2, 'return': -1.0},
        {'year': 2026, 'month': 3, 'return': 21.0},
        {'year': 2026, 'month': 4, 'return': 0.0},
    ]
    assert result['stats'] == {
        'positive_months': 3, 'total_months': 4,
        'avg_positive': 7.0, 'avg_negative': -1.0,
        'max_positive': 21.0, 'max_negative': -1.0,
    }


def test_executor_does_not_repeat_references_or_claim_estimate_as_fill():
    class Order:
        status = OrderStatus.ACCEPTED
        def model_dump(self, **kwargs): return {}
    class Manager:
        def create_from_signal(self, signal): return Order()
    class Adapter:
        def __init__(self): self.refs = []
        def send_order(self, **kwargs):
            self.refs.append(len(self.refs) + 1)
            return self.refs[-1]
    adapter = Adapter()
    signal = SimpleNamespace(symbol='au0000', direction=SignalDirection.LONG, price=500, volume=1, close_offset=None)
    for _ in range(2):
        result = LiveExecutor(adapter, Manager()).execute(
            signal, 500, broker_session=((1, 4, 8), '20261211'), order_revision=0,
        )
        assert result['sim_trade'] is None
    assert len(set(adapter.refs)) == 2


def test_client_allocates_unique_refs_for_separate_submissions():
    client = CtpClient.__new__(CtpClient)
    client._td_logged_in = True
    client._closing = False
    client._generation = 1
    client._td_module = SimpleNamespace(CThostFtdcInputOrderField=SimpleNamespace)
    client._cfg = SimpleNamespace(broker_id='test', user_id='test')
    client._td_api = SimpleNamespace(GetTradingDay=lambda: '20261211', ReqOrderInsert=lambda field, ref: 0)
    client._order_ref_lock = threading.Lock()
    client._native_condition = threading.Condition(client._order_ref_lock)
    client._native_inflight = 0
    client._next_order_ref = 41
    client._trading_day, client._front_id, client._session_id = '20261211', 4, 8
    client._request_context = {}
    for expected in (41, 42):
        identity = client.reserve_order()
        assert identity[-1] == expected
        assert client.send_order('au0000', SignalDirection.LONG, 500, 1, identity[-1],
                                 broker_session=((1, 4, 8), '20261211')) == expected


def test_login_seeds_order_reference_from_broker():
    client = CtpClient.__new__(CtpClient)
    client._td_module = SimpleNamespace(CThostFtdcTraderSpi=object)
    client._closing = False
    client._generation = 1
    client._order_ref_lock = threading.Lock()
    client._next_order_ref = 1
    spi = client._make_td_spi_class()()
    spi.OnRspUserLogin(SimpleNamespace(FrontID=1, SessionID=2, MaxOrderRef='42', TradingDay='20261211'),
                       SimpleNamespace(ErrorID=0), 1, True)
    assert client._next_order_ref == 43
    spi.OnRspUserLogin(SimpleNamespace(FrontID=1, SessionID=2, MaxOrderRef='bad', TradingDay='20261211'),
                       SimpleNamespace(ErrorID=0), 1, True)
    assert client._td_logged_in is False


def test_ctp_queue_and_cancel_statuses_are_not_confused():
    assert _ORDER_STATUS_MAP['3'] == 'not_traded'
    assert _ORDER_STATUS_MAP['2'] == 'part_traded_not_queueing'
    assert _ORDER_STATUS_MAP['4'] == 'not_traded_not_queueing'
    assert _ORDER_STATUS_MAP['5'] == 'canceled'
    assert _ORDER_STATUS_MAP['a'] == 'unknown'


def test_stale_fund_blocks_data_dependent_allocation(monkeypatch):
    from backend.fund_quant.data import storage
    today = date.today()
    rows = {'A': [{'date': (today - timedelta(days=529-i)).isoformat(), 'nav': 1 + i / 100} for i in range(30)],
            'B': [{'date': (today - timedelta(days=29-i)).isoformat(), 'nav': 1 + i / 100} for i in range(30)]}
    monkeypatch.setattr(storage, 'get_nav_histories', lambda codes: rows)
    fund_quant._alloc_cache.clear()
    request = fund_quant.StrategyAllocationRequest(fund_codes=['A', 'B'], capital=10000, params={})
    result = asyncio.run(fund_quant.strategy_allocation_current(request))
    rotation = next(x for x in result['data']['strategies'] if x['strategy'] == 'etf_rotation_aurora')
    assert rotation['direction'] == 'hold'
    assert '未更新' in rotation['reason']


def test_parameter_scan_does_not_block_event_loop(monkeypatch):
    from backend.fund_quant.backtest.param_scanner import ParameterScanner, ScanResult
    monkeypatch.setattr(ParameterScanner, 'single_param', lambda *args: (time.sleep(.2) or ScanResult('single_param', [], [], 0)))
    request = fund_quant.ParamScanRequest(strategy_name='all_weather_aurora', fund_codes=['000001'],
                                         start_date='2020-01-01', end_date='2020-12-31',
                                         param_name='x', param_values=[1])
    async def check():
        completed = asyncio.Event()
        async def ticker():
            await asyncio.sleep(.01)
            completed.set()
        timer = asyncio.create_task(ticker())
        scan = asyncio.create_task(fund_quant.backtest_param_scan(request))
        await asyncio.sleep(.06)
        assert completed.is_set() and not scan.done()
        await timer
        await scan
    asyncio.run(check())


def test_parameter_scan_rejects_unbounded_grid():
    from fastapi import HTTPException
    request = fund_quant.ParamScanRequest(strategy_name='all_weather_aurora', fund_codes=['000001'],
                                         start_date='2020-01-01', end_date='2020-12-31',
                                         mode='grid_search', param_grid={'x': list(range(201))})
    with pytest.raises(HTTPException, match='200'):
        asyncio.run(fund_quant.backtest_param_scan(request))


def test_quote_sessions_verify_tls():
    from backend.market_data import StockPriceAPI, IndexPriceAPI, BondIndexAPI
    async def check():
        for cls in (StockPriceAPI, IndexPriceAPI, BondIndexAPI):
            api = cls()
            try:
                session = await api._ensure_session()
                assert session.connector._ssl is True
            finally:
                await api._close_session()
    asyncio.run(check())
