import threading
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.gold.core.models import CloseOffset, GoldSignal, GoldTickData, OrderStatus, SignalDirection
from backend.gold.risk.order_manager import OrderManager
from backend.gold.trading.connectors.base import BrokerSessionChanged, ExecutionQuote, ExecutionQuoteUnavailable
from backend.gold.trading.connectors.ctp_adapter import CtpAdapter
from backend.gold.trading.connectors.ctp_client import CtpClient, _SHANGHAI_TIME
from backend.gold.trading.execution.executor import LiveExecutor


@pytest.mark.parametrize("response, expected", [(0, 42), (-2, -1), (-3, -1)])
def test_ctp_returns_reference_only_when_request_is_accepted(response, expected):
    client = CtpClient.__new__(CtpClient)
    client._td_logged_in = True
    client._closing = False
    client._generation = 1
    client._td_module = SimpleNamespace(CThostFtdcInputOrderField=SimpleNamespace)
    client._cfg = SimpleNamespace(broker_id="test", user_id="test")
    client._td_api = SimpleNamespace(GetTradingDay=lambda: '20261211', ReqOrderInsert=lambda field, ref: response)
    client._trading_day, client._front_id, client._session_id = '20261211', 4, 8
    client._order_ref_lock = threading.Lock()
    client._native_condition = threading.Condition(client._order_ref_lock)
    client._native_inflight = 0
    client._request_context = {'42': ('20261211', 4, 8)}
    assert client.send_order("au0000", SignalDirection.LONG, 500, 1, 42,
                             broker_session=((1, 4, 8), '20261211')) == expected


def test_estimated_fill_does_not_mark_exchange_order_filled():
    signal = GoldSignal(signal_id="s", strategy_id="a", strategy_name="test",
                        symbol="au0000", direction=SignalDirection.LONG, price=500, volume=1)
    manager = OrderManager(data_store=Mock())
    estimate = SimpleNamespace(model_dump=lambda: {"price": 500, "volume": 1})
    executor = LiveExecutor(SimpleNamespace(send_order=lambda **kwargs: 42), manager,
                            SimpleNamespace(simulate_fill=lambda *args: estimate))
    result = executor.execute(signal, 500, broker_session=((1, 4, 8), '20261211'), order_revision=0)
    assert result["ctp_status"] == "sent"
    assert result["order"]["status"] == OrderStatus.PENDING
    assert result["sim_trade"] is None


def test_failed_request_is_not_reported_as_submitted():
    signal = GoldSignal(signal_id="s", strategy_id="a", strategy_name="test",
                        symbol="au0000", direction=SignalDirection.LONG, price=500, volume=1)
    manager = OrderManager(data_store=Mock())
    sim = Mock()
    result = LiveExecutor(SimpleNamespace(send_order=lambda **kwargs: -1), manager, sim).execute(
        signal, 500, broker_session=((1, 4, 8), '20261211'), order_revision=0,
    )
    assert not result["executed"]
    assert result["order"]["status"] == OrderStatus.REJECTED
    assert result["ctp_status"] == "failed"
    assert result["reason"]
    sim.simulate_fill.assert_not_called()


@pytest.mark.parametrize("generation,broker_day,accepted", [
    (1, '20261211', True),
    (2, '20261211', False),
    (1, '20261214', False),
])
def test_native_submission_rechecks_the_risk_session(generation, broker_day, accepted):
    client = CtpClient.__new__(CtpClient)
    client._td_logged_in = True
    client._closing = False
    client._generation = generation
    client._td_module = SimpleNamespace(CThostFtdcInputOrderField=SimpleNamespace)
    client._cfg = SimpleNamespace(broker_id="test", user_id="test")
    send = Mock(return_value=0)
    client._td_api = SimpleNamespace(GetTradingDay=lambda: broker_day, ReqOrderInsert=send)
    client._trading_day, client._front_id, client._session_id = '20261211', 4, 8
    client._order_ref_lock = threading.Lock()
    client._native_condition = threading.Condition(client._order_ref_lock)
    client._native_inflight = 0
    order_identity = ('20261211', 4, 8)
    client._request_context = {'42': order_identity}

    def submit():
        return client.send_order("au0000", SignalDirection.LONG, 500, 1, 42,
                                 broker_session=((1, 4, 8), '20261211'))

    if accepted:
        assert submit() == 42
        send.assert_called_once()
    else:
        with pytest.raises(BrokerSessionChanged, match="重新核验风控"):
            submit()
        send.assert_not_called()


def test_au0_resolves_open_and_close_using_quotes_from_the_selected_month():
    adapter = CtpAdapter.__new__(CtpAdapter)
    client = adapter._client = CtpClient.__new__(CtpClient)
    client._main_contract = "au2702"
    client._order_ref_lock = threading.RLock()
    client._generation, client._market_epoch = 1, 0
    client._md_logged_in, client._closing = True, False
    client._execution_quotes = {}
    day = "20261211"
    now = datetime.now(_SHANGHAI_TIME)
    for symbol, price in [("au2702", 641.02), ("au2704", 646.0)]:
        tick = GoldTickData(symbol=symbol, datetime=now, last_price=price)
        client._record_execution_quote(tick, day, now.strftime("%H:%M:%S"), 1)
    signal = GoldSignal(signal_id="s", strategy_id="a", strategy_name="test", symbol="AU0",
                        direction=SignalDirection.LONG, price=600, volume=1, stop_loss=590)
    account = {"pending_close_orders": []}
    opened, quote = adapter.resolve_execution_signal(signal, [], day, account)
    assert (opened.signal_id, opened.symbol, opened.price, opened.stop_loss) == ("s", "au2702", 641.02, None)
    assert quote is not None and quote.symbol == opened.symbol
    assert (signal.symbol, signal.price, signal.stop_loss) == ("AU0", 600, 590)
    closing = signal.model_copy(update={"direction": SignalDirection.CLOSE_LONG})
    positions = [{"symbol": "AU2704", "direction": "long", "volume": 2, "hedge_flag": "1",
                  "position_date": "1", "close_frozen": 0}]
    closed, _ = adapter.resolve_execution_signal(closing, positions, day, account)
    assert (closed.symbol, closed.price) == ("au2704", 646)
    assert closed.close_offset == CloseOffset.TODAY
    with pytest.raises(ExecutionQuoteUnavailable, match="唯一"):
        adapter.resolve_execution_signal(
            closing, [*positions, {**positions[0], "symbol": "au2702"}], day, account,
        )
    with pytest.raises(ExecutionQuoteUnavailable, match="今仓 2 手"):
        adapter.resolve_execution_signal(closing.model_copy(update={"volume": 3}), positions, day, account)
    with pytest.raises(ExecutionQuoteUnavailable, match="失效"):
        adapter.resolve_execution_signal(signal, [], "20261214", account)
    client._market_epoch += 1
    with pytest.raises(ExecutionQuoteUnavailable, match="失效"):
        adapter.resolve_execution_signal(signal, [], day, account)


@pytest.mark.parametrize(("direction", "side", "date_flag", "offset", "native_side"), [
    (SignalDirection.CLOSE_LONG, "long", "1", "3", "1"),
    (SignalDirection.CLOSE_SHORT, "short", "2", "4", "0"),
])
def test_explicit_month_close_uses_checked_bucket_at_native_sdk(direction, side, date_flag, offset, native_side):
    from unittest.mock import Mock

    day = "20261211"
    adapter = CtpAdapter.__new__(CtpAdapter)
    client = adapter._client = CtpClient.__new__(CtpClient)
    client._td_logged_in, client._closing, client._generation = True, False, 1
    client._td_module = SimpleNamespace(CThostFtdcInputOrderField=SimpleNamespace)
    client._cfg = SimpleNamespace(broker_id="test", user_id="test")
    insert = Mock(return_value=0)
    client._td_api = SimpleNamespace(GetTradingDay=lambda: day, ReqOrderInsert=insert)
    client._trading_day, client._front_id, client._session_id = day, 4, 8
    client._order_ref_lock = threading.Lock()
    client._native_condition = threading.Condition(client._order_ref_lock)
    client._native_inflight = 0
    client._request_context = {"42": (day, 4, 8)}
    signal = GoldSignal(signal_id="close", strategy_id="test", strategy_name="test", symbol="au2702",
                        direction=direction, price=641.02, volume=1)
    positions = [dict(symbol=signal.symbol, direction=side, volume=1, position_date=date_flag,
                      hedge_flag="1", close_frozen=0)]
    account = {"pending_close_orders": []}
    resolved, quote = adapter.resolve_execution_signal(signal, positions, day, account)
    assert resolved.close_offset == offset and quote is None
    with pytest.raises(ExecutionQuoteUnavailable, match="平今或平昨"):
        client.send_order(signal.symbol, direction, signal.price, 1, 42, broker_session=((1, 4, 8), day))
    insert.assert_not_called()
    client.send_order(resolved.symbol, direction, resolved.price, 1, 42,
                      broker_session=((1, 4, 8), day), close_offset=resolved.close_offset.value)
    field, _ = insert.call_args.args
    assert (field.InstrumentID, field.CombOffsetFlag, field.Direction) == ("au2702", offset, native_side)
    with pytest.raises(ExecutionQuoteUnavailable, match="昨仓 0 手、今仓 0 手"):
        adapter.resolve_execution_signal(signal, [], day, account)


def test_close_uses_pending_remainder_without_counting_broker_freeze_twice():
    from backend.gold.trading.connectors.ctp_adapter import _pending_close_orders

    day = "20261211"
    adapter = CtpAdapter.__new__(CtpAdapter)
    positions = [dict(symbol="au2702", direction="long", volume=2, position_date=date_flag,
                      hedge_flag="1", close_frozen=frozen) for date_flag, frozen in [("1", 0), ("2", 1)]]
    signal = GoldSignal(signal_id="close", strategy_id="test", strategy_name="test", symbol="au2702",
                        direction=SignalDirection.CLOSE_LONG, price=641.02, volume=1)
    identity = dict(trading_day=day, front_id=4, session_id=8, ref="1")
    report = dict(**identity, symbol="AU2702", direction="sell", offset="4",
                  volume=2, traded=1, status="part_traded")
    local = dict(**identity, local_order={"symbol": "au2702", "direction": "close_long", "volume": 2,
                                         "close_offset": "4"})
    pending = _pending_close_orders([report], [local])
    assert len(pending) == 1 and pending[0]["volume"] == 1
    account = {"pending_close_orders": pending}
    assert adapter.resolve_execution_signal(signal, positions, day, account)[0].close_offset == CloseOffset.YESTERDAY

    unconfirmed = {**local, "ref": "2"}
    account = {"pending_close_orders": _pending_close_orders([report], [local, unconfirmed])}
    assert adapter.resolve_execution_signal(signal, positions, day, account)[0].close_offset == CloseOffset.TODAY
    account["pending_close_orders"].extend(_pending_close_orders([], [
        {**unconfirmed, "ref": "3", "local_order": {**local["local_order"], "close_offset": "3"}},
    ]))
    with pytest.raises(ExecutionQuoteUnavailable, match="昨仓 0 手、今仓 0 手"):
        adapter.resolve_execution_signal(signal, positions, day, account)


@pytest.mark.parametrize("symbol, offset, accepted", [("AU0", 5, False), ("au2702", -1, False), ("au2702", 5, True)])
def test_native_order_uses_resolved_contract_and_rejects_expired_quote(symbol, offset, accepted):
    client = CtpClient.__new__(CtpClient)
    client._td_logged_in, client._md_logged_in, client._closing = True, True, False
    client._generation, client._market_epoch = 1, 0
    client._td_module = SimpleNamespace(CThostFtdcInputOrderField=SimpleNamespace)
    client._cfg = SimpleNamespace(broker_id="test", user_id="test")
    day = "20261211"
    sent = Mock(return_value=0)
    client._td_api = SimpleNamespace(GetTradingDay=lambda: day, ReqOrderInsert=sent)
    client._trading_day, client._front_id, client._session_id = day, 4, 8
    client._order_ref_lock = threading.RLock()
    client._native_condition = threading.Condition(client._order_ref_lock)
    client._native_inflight = 0
    client._request_context = {"42": (day, 4, 8)}
    quote = ExecutionQuote("au2702", 641.02, day, time.monotonic() + offset, (1, 0))

    def submit():
        return client.send_order(symbol, SignalDirection.LONG, 641.02, 1, 42,
                                 broker_session=((1, 4, 8), day), quote=quote)

    if accepted:
        assert submit() == 42
        order = sent.call_args.args[0]
        assert (order.InstrumentID, order.LimitPrice) == ("au2702", 641.02)
    else:
        with pytest.raises(ExecutionQuoteUnavailable):
            submit()
        sent.assert_not_called()
