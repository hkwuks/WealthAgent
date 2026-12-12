import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.gold.core.models import GoldSignal, OrderStatus, SignalDirection
from backend.gold.risk.order_manager import OrderManager
from backend.gold.trading.connectors.base import BrokerSessionChanged
from backend.gold.trading.connectors.ctp_client import CtpClient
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
