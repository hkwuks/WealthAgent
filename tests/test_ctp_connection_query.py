import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from backend.gold.trading.connectors.ctp_client import CtpClient, CtpQueryError


def make_client():
    client = CtpClient.__new__(CtpClient)
    client._td_module = SimpleNamespace(CThostFtdcTraderSpi=object, CThostFtdcQryOrderField=SimpleNamespace)
    client._cfg = SimpleNamespace(broker_id="test", user_id="test")
    client._td_logged_in = True
    client._td_connected = True
    client._closing = False
    client._generation = 1
    client._order_ref_lock = threading.Lock()
    client._native_condition = threading.Condition(client._order_ref_lock)
    client._native_inflight = 0
    client._notify = lambda event: None
    client._order_result = []
    client._order_done = threading.Event()
    client._order_query_lock = asyncio.Lock()
    client._next_query_at = 0.0
    client._next_query_id = 2
    client._snapshot_query = None
    client._order_request_id = 0
    client._order_query_error = None
    client._position_done = threading.Event()
    client._account_done = threading.Event()
    client._position_request_id = 0
    client._account_request_id = 0
    client._td_module.CThostFtdcQryInvestorPositionField = SimpleNamespace
    client._td_module.CThostFtdcQryTradingAccountField = SimpleNamespace
    return client


def test_disconnect_revokes_trading_login():
    client = make_client()
    client._make_td_spi_class()().OnFrontDisconnected(1)
    assert not client._td_connected
    assert not client._td_logged_in


def test_disconnected_query_is_not_an_empty_success():
    client = make_client()
    client._td_logged_in = False
    with pytest.raises(CtpQueryError, match="未登录"):
        asyncio.run(client.query_orders())


def test_request_rejection_is_not_an_empty_success():
    client = make_client()
    client._td_api = SimpleNamespace(ReqQryOrder=lambda field, request_id: -2)
    with pytest.raises(CtpQueryError, match="-2"):
        asyncio.run(client.query_orders())


def test_stale_response_cannot_finish_new_query():
    client = make_client()
    client._order_request_id = 8
    spi = client._make_td_spi_class()()
    spi.OnRspQryOrder(None, SimpleNamespace(ErrorID=0), 7, True)
    assert not client._order_done.is_set()
    spi.OnRspQryOrder(None, SimpleNamespace(ErrorID=4, ErrorMsg="error"), 8, True)
    assert client._order_done.is_set()
    assert client._order_query_error is not None


def test_timeout_is_not_an_empty_success(monkeypatch):
    client = make_client()
    requests = []
    client._td_api = SimpleNamespace(ReqQryOrder=lambda field, request_id: requests.append(request_id) or 0)

    async def timeout(function, *args):
        if function == client._order_done.wait:
            return False
        return function(*args)

    monkeypatch.setattr(asyncio, "to_thread", timeout)
    with pytest.raises(CtpQueryError, match="超时"):
        asyncio.run(client.query_orders())
    assert len(requests) == 1


def test_completed_empty_query_is_empty_success():
    client = make_client()
    spi = client._make_td_spi_class()()

    def request(field, request_id):
        spi.OnRspQryOrder(None, SimpleNamespace(ErrorID=0), request_id, True)
        return 0

    client._td_api = SimpleNamespace(ReqQryOrder=request)
    assert asyncio.run(client.query_orders()) == []


def test_orders_endpoint_returns_service_unavailable(monkeypatch):
    from fastapi import HTTPException
    from backend.api import gold_trading

    async def failed_query():
        raise CtpQueryError("查询委托超时")

    async def get_adapter():
        return SimpleNamespace(query_orders=failed_query)

    monkeypatch.setattr(gold_trading, "_get_adapter", get_adapter)
    with pytest.raises(HTTPException) as error:
        asyncio.run(gold_trading.get_ctp_orders())
    assert error.value.status_code == 503


@pytest.mark.parametrize('switch_first', [False, True])
def test_mode_switch_waits_for_the_adapter_lifecycle_lock(monkeypatch, switch_first):
    from backend.api import gold_trading
    from backend.gold.core.config import gold_settings
    from backend.gold.trading import connectors

    monkeypatch.setattr(gold_settings, 'ctp_enabled', True)
    monkeypatch.setattr(gold_settings, 'trading_mode', 'simnow')
    monkeypatch.setattr(gold_trading, '_adapter', None)
    monkeypatch.setattr(gold_trading, '_adapter_mode', None)
    monkeypatch.setattr(gold_trading, '_adapter_start_error', None)
    old = SimpleNamespace(name='simnow', start=AsyncMock(), stop=AsyncMock())
    new = SimpleNamespace(name='openctp', start=AsyncMock(), stop=AsyncMock())
    factory = Mock(side_effect={'simnow': old, 'openctp': new}.__getitem__)
    monkeypatch.setattr(connectors, 'create_adapter', factory)

    async def run():
        lock = asyncio.Lock()
        monkeypatch.setattr(gold_trading, '_adapter_lock', lock)
        async with lock:
            if switch_first:
                switching = asyncio.create_task(gold_trading.set_trading_mode('openctp'))
                await asyncio.sleep(0)
                queued = asyncio.create_task(gold_trading._get_adapter())
            else:
                queued = asyncio.create_task(gold_trading._get_adapter())
                await asyncio.sleep(0)
                switching = asyncio.create_task(gold_trading.set_trading_mode('openctp'))
            await asyncio.sleep(0)
            acknowledged_while_locked = switching.done()

        assert await queued is (new if switch_first else old)
        assert (await switching)['data']['mode'] == 'openctp'
        assert not acknowledged_while_locked
        if switch_first:
            old.start.assert_not_awaited()
        else:
            old.stop.assert_awaited_once()
            assert gold_trading._adapter is None
        assert await gold_trading._get_adapter() is new

    asyncio.run(run())


@pytest.mark.parametrize('error, message', [
    (ModuleNotFoundError('private SDK path'), '模拟柜台 SDK 缺失或无法加载'),
    (RuntimeError('private startup detail'), '模拟柜台启动失败'),
])
def test_startup_failure_preserves_runtime_mode_and_reports_safe_reason(monkeypatch, error, message):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api import gold_trading
    from backend.gold.core.config import gold_settings
    from backend.gold.trading import connectors

    monkeypatch.setenv('GOLD_TRADING_MODE', 'simnow')
    monkeypatch.setenv('GOLD_CTP_ENABLED', 'true')
    monkeypatch.setattr(gold_settings, 'trading_mode', 'simnow')
    monkeypatch.setattr(gold_settings, 'ctp_enabled', True)
    monkeypatch.setattr(gold_trading, '_adapter', None)
    monkeypatch.setattr(gold_trading, '_adapter_mode', None)
    monkeypatch.setattr(gold_trading, '_adapter_start_error', None)
    monkeypatch.setattr(gold_trading, '_adapter_lock', asyncio.Lock())
    candidate = SimpleNamespace(
        name='openctp', start=AsyncMock(side_effect=[error, error, None]), stop=AsyncMock(),
        query_trading_state=AsyncMock(return_value={
            'status': {'md_logged_in': True}, 'account': {'balance': 100},
            'positions': [], 'orders': [],
        }),
    )
    monkeypatch.setattr(connectors, 'create_adapter', Mock(return_value=candidate))
    app = FastAPI()
    app.include_router(gold_trading.router)

    with TestClient(app) as http:
        assert http.post('/gold/trading/mode', params={'mode': 'openctp'}).status_code == 200
        data = http.get('/gold/trading/ctp/data').json()['data']
        status = http.get('/gold/trading/ctp/status').json()['data']
        assert gold_trading._adapter is None
        recovered = http.get('/gold/trading/ctp/data').json()['data']

    for payload in (data, status):
        assert payload['enabled'] is True
        assert payload['mode'] == 'openctp'
        assert payload['connected'] is False
        assert payload['message'] == message
    assert data['status'] is None
    assert recovered['mode'] == 'openctp'
    assert recovered['connected'] is True
    assert recovered['account'] == {'balance': 100}
    assert 'message' not in recovered


@pytest.mark.parametrize('change', ['session', 'day', None])
def test_ctp_data_only_returns_one_broker_session(monkeypatch, change):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api import gold_trading
    from backend.gold.trading.connectors.ctp_adapter import CtpAdapter

    client = make_client()
    client._front_id, client._session_id = 1, 7
    broker_day = '20261211'
    client._td_api = SimpleNamespace(GetTradingDay=lambda: broker_day)
    client.get_status = lambda: {'md_logged_in': True, 'trading_day': '20261211'}
    adapter = CtpAdapter.__new__(CtpAdapter)
    adapter._client = client
    adapter._name = 'simnow'
    adapter._journal = None
    adapter._journal_failed = False
    adapter._journal_tasks = set()
    change_pending = change is not None

    async def positions(symbol=''):
        nonlocal change_pending
        result = [{'symbol': 'AU_TEST', 'volume': client._session_id}]
        if change_pending and change == 'session':
            client._session_id += 1
            change_pending = False
        return result

    async def account():
        return {'balance': 1000}

    async def orders(symbol=''):
        nonlocal broker_day, change_pending
        if change_pending and change == 'day':
            broker_day = '20261214'
            change_pending = False
        return []

    async def get_adapter():
        return adapter

    monkeypatch.setattr(client, 'query_positions', positions)
    monkeypatch.setattr(client, 'query_account', account)
    monkeypatch.setattr(client, 'query_orders', orders)
    monkeypatch.setattr(gold_trading, '_get_adapter', get_adapter)
    app = FastAPI()
    app.include_router(gold_trading.router)
    with TestClient(app) as http:
        route = '/gold/trading/ctp/data'
        if change is not None:
            response = http.get(route)
            assert response.status_code == 503
            assert '会话' in response.json()['detail']
        response = http.get(route)

    assert response.status_code == 200
    data = response.json()['data']
    assert data['connected'] is True
    assert data['status']['trading_day'] == broker_day
    assert data['status']['adapter'] == 'simnow'
    assert data['positions'] == [{'symbol': 'AU_TEST', 'volume': 8 if change == 'session' else 7}]
    assert data['account'] == {'balance': 1000}
    assert data['orders'] == []


@pytest.mark.parametrize("kind", ["positions", "account"])
def test_disconnected_risk_queries_fail_closed(kind):
    client = make_client()
    client._td_logged_in = False
    with pytest.raises(CtpQueryError, match="未登录"):
        asyncio.run(getattr(client, f"query_{kind}")())


def test_auto_trade_does_not_turn_query_failure_into_empty_positions():
    from backend.gold.trading.auto_trade import AutoTradeEngine

    async def fail():
        raise CtpQueryError("查询持仓超时")

    engine = AutoTradeEngine.__new__(AutoTradeEngine)
    engine.adapter = SimpleNamespace(query_risk_state=fail)
    with pytest.raises(CtpQueryError, match="超时"):
        asyncio.run(engine._query_risk_state())


@pytest.mark.parametrize("raw, expected", [("2", "long"), ("3", "short")])
def test_position_uses_position_direction_codes_and_never_fakes_price(raw, expected):
    client = make_client()
    spi = client._make_td_spi_class()()
    position = SimpleNamespace(InstrumentID="au0000", PosiDirection=raw, Position=1,
                               OpenCost=500000, PositionProfit=0, UseMargin=100, YdPosition=0)

    def request(field, request_id):
        spi.OnRspQryInvestorPosition(position, SimpleNamespace(ErrorID=0), request_id, True)
        return 0

    client._td_api = SimpleNamespace(ReqQryInvestorPosition=request)
    result = asyncio.run(client.query_positions())
    assert result[0]["direction"] == expected
    assert result[0]["avg_price"] is None


def test_missing_account_fails_risk_query():
    client = make_client()
    spi = client._make_td_spi_class()()

    def request(field, request_id):
        spi.OnRspQryTradingAccount(None, SimpleNamespace(ErrorID=0), request_id, True)
        return 0

    client._td_api = SimpleNamespace(ReqQryTradingAccount=request)
    with pytest.raises(CtpQueryError, match="未返回资金账户"):
        asyncio.run(client.query_account())


def test_risk_rejects_if_broker_is_not_available(monkeypatch):
    from backend.api import gold_trading

    async def no_adapter():
        return None

    monkeypatch.setattr(gold_trading, "_get_adapter", no_adapter)
    result, binding = asyncio.run(gold_trading._check_risk_with_ctp(SimpleNamespace()))
    assert not result.passed
    assert binding is None
    assert "未连接" in result.reason


def test_gold_risk_does_not_consume_positions_and_funds_from_different_sessions(monkeypatch):
    from fastapi import HTTPException
    from backend.api import gold_trading

    adapter = SimpleNamespace(
        query_positions=AsyncMock(return_value=[{"session": 7}]),
        query_account=AsyncMock(return_value={"session": 8, "balance": 1000}),
        query_risk_state=AsyncMock(side_effect=CtpQueryError("柜台会话已变化")),
    )
    checker = Mock(return_value=SimpleNamespace(check=Mock(return_value=SimpleNamespace(passed=True))))
    monkeypatch.setattr(gold_trading, "_get_adapter", AsyncMock(return_value=adapter))
    monkeypatch.setattr(gold_trading, "RiskChecker", checker)
    with pytest.raises(HTTPException) as error:
        asyncio.run(gold_trading._check_risk_with_ctp(SimpleNamespace()))
    assert error.value.status_code == 503
    checker.assert_not_called()


def test_risk_snapshot_counts_partial_and_local_open_orders_once(tmp_path):
    from backend.core.execution_event_journal import ExecutionEventJournal
    from backend.gold.trading.connectors.ctp_adapter import CtpAdapter

    day = '20261211'
    session = ((1, 4, 8), day)
    adapter = CtpAdapter.__new__(CtpAdapter)
    adapter._journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'synthetic')
    adapter._journal_failed = False
    adapter._journal_tasks = set()
    for ref in ('1', '4'):
        adapter._journal.register_order(
            {'order_id': ref, 'signal_id': ref, 'symbol': 'au2612', 'direction': 'long', 'price': 500, 'volume': 3},
            day, 4, 8, ref,
        )
    orders = [
        {'ref': ref, 'trading_day': day, 'front_id': 4, 'session_id': 8, 'symbol': 'au2612',
         'price': 500, 'volume': 3, 'traded': 1, 'offset': offset, 'status': status, 'direction': 'sell'}
        for ref, offset, status in [
            ('1', '0', 'part_traded'), ('2', '1', 'not_traded'), ('3', '0', 'canceled'),
        ]
    ]
    adapter._client = SimpleNamespace(get_broker_query_session=lambda: session,
                                      query_positions=AsyncMock(return_value=[]),
                                      query_account=AsyncMock(return_value={'balance': 1000}),
                                      query_orders=AsyncMock(return_value=orders))

    _, _, account = asyncio.run(adapter.query_risk_state())
    assert account['order_revision'] == adapter._journal.order_revision()
    assert [(order['volume'], order['broker_reported']) for order in account['pending_open_orders']] == [
        (2, True), (3, False),
    ]
    assert [(order['volume'], order['offset']) for order in account['pending_close_orders']] == [(2, '4')]


def test_risk_snapshot_does_not_release_a_local_close_during_position_query():
    from backend.gold.core.models import GoldSignal, SignalDirection
    from backend.gold.trading.connectors.base import ExecutionQuoteUnavailable
    from backend.gold.trading.connectors.ctp_adapter import CtpAdapter

    day = "20261211"
    stale_position = {"symbol": "au2702", "direction": "long", "volume": 1,
                      "hedge_flag": "1", "position_date": "1", "close_frozen": 0}
    local = [{"trading_day": day, "front_id": 4, "session_id": 8, "ref": "1",
              "local_order": {"symbol": "au2702", "direction": "close_long", "volume": 1, "close_offset": "3"}}]

    async def query_positions(_symbol):
        local.clear()  # The fill callback reaches the journal after this position snapshot.
        return [stale_position]

    adapter = CtpAdapter.__new__(CtpAdapter)
    adapter._journal = SimpleNamespace(order_revision=lambda: 1, pending_local_orders=lambda _: list(local))
    adapter._journal_tasks = set()
    adapter._journal_failed = False
    adapter._client = SimpleNamespace(
        get_broker_query_session=lambda: ((1, 4, 8), day),
        query_positions=query_positions,
        query_account=AsyncMock(return_value={"balance": 1000}),
        query_orders=AsyncMock(return_value=[]),
    )
    _, positions, account = asyncio.run(adapter.query_risk_state())
    assert local == []
    signal = GoldSignal(signal_id="new-close", strategy_id="test", strategy_name="test", symbol="au2702",
                        direction=SignalDirection.CLOSE_LONG, price=640, volume=1)
    with pytest.raises(ExecutionQuoteUnavailable, match="今仓 0 手"):
        adapter.resolve_execution_signal(signal, positions, day, account)


@pytest.mark.parametrize('switch,passed', [(True, True), (False, True), (False, False)])
def test_signal_dispatch_uses_the_checked_adapter_and_session(monkeypatch, switch, passed):
    from backend.api import gold_trading
    from backend.gold.trading.execution import executor, sim_account
    from backend.gold.risk import order_manager

    signal = SimpleNamespace(signal_id="synthetic", price=500)
    resolved = SimpleNamespace(signal_id="synthetic", symbol="au2702", price=510)
    quote = object()
    positions, account = [], {"balance": 1000, "order_revision": 7}
    session = ((1, 4, 8), "20261211")
    old = SimpleNamespace(
        name="simnow", query_positions=AsyncMock(return_value=positions), query_account=AsyncMock(return_value=account),
        query_risk_state=AsyncMock(return_value=(session, positions, account)),
        resolve_execution_signal=Mock(return_value=(resolved, quote)),
    )
    new = SimpleNamespace(name="openctp")

    def verify_risk(checked_signal, **_kwargs):
        assert checked_signal is resolved
        if switch:
            gold_trading._adapter = new
        return SimpleNamespace(passed=passed, reason="已拒绝")

    dispatch = Mock(return_value=SimpleNamespace(execute=Mock(return_value={"executed": True})))
    monkeypatch.setattr(gold_trading, "_adapter", old)
    monkeypatch.setattr(gold_trading, "_adapter_lock", asyncio.Lock())
    monkeypatch.setattr(gold_trading, "_get_adapter", AsyncMock(side_effect=[old, new]))
    monkeypatch.setattr(gold_trading, "GoldDataStore", Mock(return_value=SimpleNamespace(get_signals=lambda **_: [signal])))
    monkeypatch.setattr(gold_trading, "RiskChecker", Mock(return_value=SimpleNamespace(check=verify_risk)))
    monkeypatch.setattr(executor, "LiveExecutor", dispatch)
    monkeypatch.setattr(sim_account, "InternalSimAccount", Mock())
    monkeypatch.setattr(order_manager, "OrderManager", Mock())

    result = asyncio.run(gold_trading.execute_signal(signal.signal_id))["data"]
    assert result["executed"] is (passed and not switch)
    if switch:
        assert "会话" in result["reason"]
        dispatch.assert_not_called()
    elif passed:
        assert dispatch.call_args.args[0] is old
        dispatch.return_value.execute.assert_called_once_with(
            resolved, market_price=510, broker_session=session, order_revision=7, quote=quote,
        )
        assert (result["symbol"], result["price"]) == ("au2702", 510)
    else:
        dispatch.assert_not_called()


def test_buy_to_close_is_reported_as_buy():
    client = make_client()
    client._order_request_id = 1
    order = SimpleNamespace(OrderRef="1", InstrumentID="au0000", Direction="0",
                            CombOffsetFlag="1", LimitPrice=500, VolumeTotalOriginal=1,
                            VolumeTraded=0, OrderStatus="3", InsertDate="20261211",
                            InsertTime="10:00:00")
    client._make_td_spi_class()().OnRspQryOrder(order, SimpleNamespace(ErrorID=0), 1, True)
    assert client._order_result[0]["direction"] == "buy"
