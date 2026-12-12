import asyncio
import threading
from types import SimpleNamespace

import pytest

from backend.gold.core.models import SignalDirection
from backend.gold.trading.connectors.base import BrokerSessionChanged
from backend.gold.trading.connectors.ctp_client import CtpClient, CtpQueryError


def make_client():
    client = CtpClient.__new__(CtpClient)
    client._cfg = SimpleNamespace(mode='simnow', broker_id='test', user_id='test')
    client._td_module = SimpleNamespace(CThostFtdcInputOrderField=SimpleNamespace,
                                        CThostFtdcTraderSpi=object)
    client._running = True
    client._closing = False
    client._generation = 1
    client._lifecycle_lock = asyncio.Lock()
    client._td_logged_in = client._td_connected = True
    client._md_connected = client._md_logged_in = False
    client._trading_day, client._front_id, client._session_id = '20261211', 4, 8
    client._order_ref_lock = threading.RLock()
    client._native_condition = threading.Condition(client._order_ref_lock)
    client._native_inflight = 0
    client._next_query_at = 0.0
    client._next_query_id = 2
    client._snapshot_query = None
    client._next_order_ref = 6
    client._request_context = {'5': ('20261211', 4, 8)}
    client._order_done = threading.Event()
    client._position_done = threading.Event()
    client._account_done = threading.Event()
    client._md_api = None
    client._notify = lambda _: None
    return client


def test_stop_waits_for_submission_without_blocking_event_loop():
    async def run():
        client = make_client()
        entered, finish, released = threading.Event(), threading.Event(), threading.Event()

        def submit(*_):
            entered.set()
            assert finish.wait(3)
            return 0

        client._td_api = SimpleNamespace(GetTradingDay=lambda: '20261211',
                                         ReqOrderInsert=submit, Release=released.set)
        submit_task = asyncio.create_task(asyncio.to_thread(
            client.send_order, 'au0000', SignalDirection.LONG, 500, 1, 5,
            broker_session=((1, 4, 8), '20261211')))
        assert await asyncio.to_thread(entered.wait, 1)
        stop_task = asyncio.create_task(client.stop())
        await asyncio.sleep(0.05)
        try:
            assert not released.is_set()
            assert not stop_task.done()
            assert client.reserve_order() is None
        finally:
            finish.set()
            results = await asyncio.gather(submit_task, stop_task, return_exceptions=True)
        assert isinstance(results[0], RuntimeError)
        assert released.is_set()
        assert client._td_api is None
        assert client.reserve_order() is None
    asyncio.run(run())


def test_late_login_response_cannot_reopen_closed_session():
    client = make_client()
    client._closing = True
    client._running = False
    client._td_logged_in = False
    client._make_td_spi_class()().OnRspUserLogin(
        SimpleNamespace(FrontID=4, SessionID=8, MaxOrderRef='5', TradingDay='20261211'),
        SimpleNamespace(ErrorID=0), 1, True,
    )
    assert not client._td_logged_in
    assert client.reserve_order() is None


def test_callbacks_from_an_old_connection_cannot_change_a_restarted_session():
    client = make_client()
    client._generation = 1
    client._cfg.needs_auth = False
    client._td_module.CThostFtdcReqUserLoginField = SimpleNamespace
    calls = []
    events = []
    client._notify = events.append
    client._td_api = SimpleNamespace(ReqUserLogin=lambda *_: calls.append('login'))
    old_spi = client._make_td_spi_class()()
    client._generation = 2
    client._td_logged_in = True
    old_spi.OnFrontDisconnected(1)
    old_spi.OnFrontConnected()
    assert client._td_logged_in
    assert calls == []
    client._td_logged_in = False
    old_spi.OnRspUserLogin(SimpleNamespace(FrontID=4, SessionID=8, MaxOrderRef='5', TradingDay='20261211'),
                           SimpleNamespace(ErrorID=0), 1, True)
    assert not client._td_logged_in
    trade = SimpleNamespace(OrderRef='5', InstrumentID='au0000', Direction='0', Volume=1,
                            Price=500.0, TradeID='T1', TradingDay='20261211',
                            ExchangeID='SHFE', OrderSysID=' 123')
    old_spi.OnRtnTrade(trade)
    assert events == []
    new_spi = client._make_td_spi_class()()
    new_spi.OnRspUserLogin(SimpleNamespace(FrontID=4, SessionID=8, MaxOrderRef='5', TradingDay='20261211'),
                           SimpleNamespace(ErrorID=0), 1, True)
    assert client._td_logged_in
    new_spi.OnRtnTrade(trade)
    assert events[0]['type'] == 'trade'


def test_native_request_does_not_hold_lock_needed_by_disconnect_callback():
    client = make_client()
    spi = client._make_td_spi_class()()
    callback_done = threading.Event()
    observed = []

    def submit(*_):
        def disconnect():
            spi.OnFrontDisconnected(1)
            callback_done.set()
        thread = threading.Thread(target=disconnect)
        thread.start()
        observed.append(callback_done.wait(0.3))
        return 0

    client._td_api = SimpleNamespace(GetTradingDay=lambda: '20261211', ReqOrderInsert=submit)
    try:
        client.send_order('au0000', SignalDirection.LONG, 500, 1, 5, broker_session=((1, 4, 8), '20261211'))
    except RuntimeError:
        pass
    assert callback_done.wait(1)
    assert observed == [True]


def test_stop_waits_for_inflight_query_and_marks_it_failed():
    async def run():
        client = make_client()
        client._order_query_lock = asyncio.Lock()
        client._order_result = []
        client._order_request_id = 0
        client._td_module.CThostFtdcQryOrderField = SimpleNamespace
        entered, finish, released = threading.Event(), threading.Event(), threading.Event()

        def query(*_):
            entered.set()
            assert finish.wait(3)
            return 0

        client._td_api = SimpleNamespace(ReqQryOrder=query, Release=released.set)
        query_task = asyncio.create_task(client.query_orders())
        assert await asyncio.to_thread(entered.wait, 1)
        stop_task = asyncio.create_task(client.stop())
        await asyncio.sleep(0.05)
        try:
            assert not released.is_set()
            assert not stop_task.done()
        finally:
            finish.set()
            results = await asyncio.gather(query_task, stop_task, return_exceptions=True)
        assert released.is_set()
        assert isinstance(results[0], RuntimeError)
    asyncio.run(run())


def test_cancelled_stop_finishes_resource_release_before_returning():
    async def run():
        client = make_client()
        entered, finish = threading.Event(), threading.Event()

        def release():
            entered.set()
            assert finish.wait(3)

        client._td_api = SimpleNamespace(Release=release)
        stop_task = asyncio.create_task(client.stop())
        assert await asyncio.to_thread(entered.wait, 1)
        stop_task.cancel()
        await asyncio.sleep(0.05)
        try:
            assert not stop_task.done()
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await stop_task
        assert client._td_api is None
    asyncio.run(run())


@pytest.mark.parametrize('cancel_start', [False, True])
def test_stop_or_cancellation_waits_for_initialization(cancel_start):
    async def run():
        client = make_client()
        client._running = False
        client._cfg.is_valid = lambda: (True, '')
        entered, finish, released = threading.Event(), threading.Event(), threading.Event()
        client._td_api = None
        client._start_monitor = lambda: None

        def initialize():
            entered.set()
            assert finish.wait(3)
            client._td_api = SimpleNamespace(Release=released.set)

        client._init_sync = initialize
        start_task = asyncio.create_task(client.start())
        assert await asyncio.to_thread(entered.wait, 1)
        if cancel_start:
            start_task.cancel()
            stop_task = None
        else:
            stop_task = asyncio.create_task(client.stop())
        await asyncio.sleep(0.05)
        try:
            assert not released.is_set()
            assert not start_task.done()
        finally:
            finish.set()
        results = await asyncio.gather(*([start_task, stop_task] if stop_task else [start_task]),
                                       return_exceptions=True)
        if cancel_start:
            assert isinstance(results[0], asyncio.CancelledError)
        assert released.is_set()
        assert client._td_api is None
        assert not client._running
    asyncio.run(run())


def test_release_can_wait_for_disconnect_callback_without_deadlock():
    async def run():
        client = make_client()
        completed = threading.Event()
        spi = client._make_td_spi_class()()

        def release():
            def disconnect():
                spi.OnFrontDisconnected(1)
                completed.set()
            thread = threading.Thread(target=disconnect)
            thread.start()
            assert completed.wait(1)
            thread.join()

        client._td_api = SimpleNamespace(Release=release)
        await asyncio.wait_for(client.stop(), timeout=2)
        assert completed.is_set()
    asyncio.run(run())


def test_cancellation_during_initialization_does_not_abandon_stop():
    async def run():
        client = make_client()
        client._running = False
        client._cfg.is_valid = lambda: (True, '')
        client._td_api = None
        client._start_monitor = lambda: None
        entered, finish, released = threading.Event(), threading.Event(), threading.Event()

        def initialize():
            entered.set()
            assert finish.wait(3)
            client._td_api = SimpleNamespace(Release=released.set)

        client._init_sync = initialize
        start_task = asyncio.create_task(client.start())
        assert await asyncio.to_thread(entered.wait, 1)
        stop_task = asyncio.create_task(client.stop())
        await asyncio.sleep(0.05)
        stop_task.cancel()
        await asyncio.sleep(0.05)
        try:
            assert not stop_task.done()
        finally:
            finish.set()
        results = await asyncio.gather(start_task, stop_task, return_exceptions=True)
        assert isinstance(results[1], asyncio.CancelledError)
        assert released.is_set()
        assert client._td_api is None
    asyncio.run(run())


def test_stop_waits_for_inflight_cancel_request():
    async def run():
        client = make_client()
        client._td_module.CThostFtdcInputOrderActionField = SimpleNamespace
        entered, finish, released = threading.Event(), threading.Event(), threading.Event()

        def cancel(*_):
            entered.set()
            assert finish.wait(3)
            return 0

        client._td_api = SimpleNamespace(ReqOrderAction=cancel, Release=released.set)
        cancel_task = asyncio.create_task(asyncio.to_thread(client.cancel_order, 'au0000', 5, 4, 8))
        assert await asyncio.to_thread(entered.wait, 1)
        stop_task = asyncio.create_task(client.stop())
        await asyncio.sleep(0.05)
        try:
            assert not released.is_set()
        finally:
            finish.set()
            results = await asyncio.gather(cancel_task, stop_task, return_exceptions=True)
        assert isinstance(results[0], RuntimeError)
        assert released.is_set()
    asyncio.run(run())


def test_new_order_cancel_and_query_are_refused_during_stop():
    async def run():
        client = make_client()
        client._td_module.CThostFtdcInputOrderActionField = SimpleNamespace
        client._order_query_lock = asyncio.Lock()
        entered, finish = threading.Event(), threading.Event()
        calls = []

        def release():
            entered.set()
            assert finish.wait(3)

        client._td_api = SimpleNamespace(Release=release,
                                         ReqOrderInsert=lambda *_: calls.append('order'),
                                         ReqOrderAction=lambda *_: calls.append('cancel'))
        stop_task = asyncio.create_task(client.stop())
        assert await asyncio.to_thread(entered.wait, 1)
        try:
            with pytest.raises(BrokerSessionChanged):
                client.send_order('au0000', SignalDirection.LONG, 500, 1, 5,
                                  broker_session=((1, 4, 8), '20261211'))
            assert client.cancel_order('au0000', 5, 4, 8) == -1
            with pytest.raises(CtpQueryError):
                await client.query_orders()
            assert calls == []
        finally:
            finish.set()
            await stop_task
    asyncio.run(run())


def test_late_connection_callbacks_do_not_send_login_requests():
    client = make_client()
    client._closing = True
    calls = []
    client._cfg.needs_auth = False
    client._md_module = SimpleNamespace(CThostFtdcMdSpi=object)
    client._md_api = SimpleNamespace(ReqUserLogin=lambda *_: calls.append('md'))
    client._td_api = SimpleNamespace(ReqUserLogin=lambda *_: calls.append('td'))
    client._make_md_spi_class()().OnFrontConnected()
    client._make_td_spi_class()().OnFrontConnected()
    assert calls == []


def test_current_connection_callbacks_can_send_login_requests():
    client = make_client()
    client._cfg.needs_auth = False
    client._cfg.password = 'test'
    client._md_module = SimpleNamespace(CThostFtdcMdSpi=object, CThostFtdcReqUserLoginField=SimpleNamespace)
    client._td_module.CThostFtdcReqUserLoginField = SimpleNamespace
    calls = []
    client._md_api = SimpleNamespace(ReqUserLogin=lambda *_: calls.append('md'))
    client._td_api = SimpleNamespace(ReqUserLogin=lambda *_: calls.append('td'))
    client._make_md_spi_class()().OnFrontConnected()
    client._make_td_spi_class()().OnFrontConnected()
    assert calls == ['md', 'td']
    assert client._native_inflight == 0


def test_initialization_failure_releases_created_handles():
    async def run():
        client = make_client()
        client._running = False
        client._cfg.is_valid = lambda: (True, '')
        released = threading.Event()
        client._td_api = None

        def initialize():
            client._td_api = SimpleNamespace(Release=released.set)
            raise RuntimeError('initialization failed')

        client._init_sync = initialize
        with pytest.raises(RuntimeError, match='initialization failed'):
            await client.start()
        assert released.is_set()
        assert client._td_api is None
        assert not client._running
        assert client._closing
    asyncio.run(run())


def test_release_failure_does_not_skip_other_handle():
    async def run():
        client = make_client()
        released = threading.Event()

        def fail():
            raise RuntimeError('md release failed')

        client._md_api = SimpleNamespace(Release=fail)
        client._td_api = SimpleNamespace(Release=released.set)
        with pytest.raises(RuntimeError, match='md release failed'):
            await client.stop()
        assert released.is_set()
        assert client._md_api is client._td_api is None
        assert client._closing
    asyncio.run(run())
