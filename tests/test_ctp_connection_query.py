import asyncio
import threading
from types import SimpleNamespace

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
    engine.adapter = SimpleNamespace(query_positions=fail)
    with pytest.raises(CtpQueryError, match="超时"):
        asyncio.run(engine._query_positions())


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
    result = asyncio.run(gold_trading._check_risk_with_ctp(SimpleNamespace()))
    assert not result.passed
    assert "未连接" in result.reason


def test_buy_to_close_is_reported_as_buy():
    client = make_client()
    client._order_request_id = 1
    order = SimpleNamespace(OrderRef="1", InstrumentID="au0000", Direction="0",
                            CombOffsetFlag="1", LimitPrice=500, VolumeTotalOriginal=1,
                            VolumeTraded=0, OrderStatus="3", InsertDate="20261211",
                            InsertTime="10:00:00")
    client._make_td_spi_class()().OnRspQryOrder(order, SimpleNamespace(ErrorID=0), 1, True)
    assert client._order_result[0]["direction"] == "buy"
