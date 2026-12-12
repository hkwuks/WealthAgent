import asyncio
import threading
from types import SimpleNamespace
import pytest

from backend.core.execution_event_journal import ExecutionEventJournal
from backend.gold.core.models import SignalDirection
from backend.gold.trading.connectors.base import BrokerSessionChanged
from backend.gold.trading.connectors.ctp_adapter import CtpAdapter
from backend.gold.trading.connectors.ctp_client import CtpClient


BROKER_SESSION = ((1, 4, 8), '20261211')


def test_signal_retry_and_stale_order_snapshot_are_rejected_atomically(tmp_path):
    from backend.core.execution_event_journal import ExecutionOrderConflict

    path = str(tmp_path / 'events.db')
    first = ExecutionEventJournal(path, 'simnow', 'account-a')
    second = ExecutionEventJournal(path, 'simnow', 'account-a')
    revision = first.order_revision()
    first.register_order({'order_id': 'a', 'signal_id': 'signal-a'}, '20261211', 4, 8, '1',
                         expected_revision=revision)
    with pytest.raises(ExecutionOrderConflict, match='同一信号'):
        second.register_order({'order_id': 'retry', 'signal_id': 'signal-a'}, '20261211', 4, 8, '2',
                              expected_revision=second.order_revision())
    with pytest.raises(ExecutionOrderConflict, match='重新核验'):
        second.register_order({'order_id': 'b', 'signal_id': 'signal-b'}, '20261211', 4, 8, '3',
                              expected_revision=revision)
    first.mark_submission('a', 'failed')
    second.register_order({'order_id': 'retry', 'signal_id': 'signal-a'}, '20261211', 4, 8, '4',
                          expected_revision=second.order_revision())
    second.mark_submission('retry', 'unknown')
    with pytest.raises(ExecutionOrderConflict, match='同一信号'):
        first.register_order({'order_id': 'again', 'signal_id': 'signal-a'}, '20261212', 4, 9, '1',
                             expected_revision=first.order_revision())


def active_client(send_order, ref=5):
    return SimpleNamespace(require_broker_session=lambda _: None,
                           reserve_order=lambda: ('20261211', 4, 8, ref),
                           send_order=send_order)


def test_events_survive_restart_and_are_isolated_by_account(tmp_path):
    db = str(tmp_path / 'events.db')
    first = ExecutionEventJournal(db, 'simnow', 'account-a')
    event = {'type': 'trade', 'trading_day': '20261211', 'exchange_id': 'SHFE',
             'order_sys_id': ' 123', 'trade_id': 'T1', 'direction': 'long',
             'ref': '5', 'symbol': 'au0000', 'volume': 1, 'price': 500.0}
    assert first.append(event)
    assert not first.append(event)
    assert ExecutionEventJournal(db, 'simnow', 'account-a').events() == [event]
    assert ExecutionEventJournal(db, 'simnow', 'account-b').events() == []
    assert ExecutionEventJournal(db, 'openctp', 'account-a').events() == []


def test_conflicting_trade_revisions_are_preserved(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    event = {'type': 'trade', 'trading_day': '20261211', 'exchange_id': 'SHFE',
             'order_sys_id': ' 123', 'trade_id': 'T1', 'direction': 'long',
             'ref': '5', 'symbol': 'au0000', 'volume': 1, 'price': 500.0}
    assert journal.append(event)
    corrected = {**event, 'price': 501.0}
    assert journal.append(corrected)
    assert journal.events() == [event, corrected]


def test_trade_links_only_through_exact_exchange_order_identity(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    order = {'order_id': 'local-1', 'symbol': 'au0000', 'volume': 1, 'execution_direction': 'long'}
    journal.register_order(order, '20261211', 4, 8, '5')
    trade = {'type': 'trade', 'trading_day': '20261211', 'exchange_id': 'SHFE',
             'order_sys_id': ' 123', 'trade_id': 'T1', 'direction': 'long',
             'ref': '5', 'symbol': 'au0000', 'volume': 1, 'price': 500.0}
    journal.append(trade)
    assert journal.reconcile_trades('20261211')[0]['status'] == 'unmatched'
    broker_order = {'type': 'order_status', 'trading_day': '20261211', 'exchange_id': 'SHFE',
                    'order_sys_id': ' 123', 'front_id': 4, 'session_id': 8, 'ref': '5',
                    'status': 'all_traded', 'traded_volume': 1, 'price': 500.0, 'symbol': 'au0000'}
    journal.append(broker_order)
    assert journal.reconcile_trades('20261211')[0]['local_order'] == order
    journal.append({**trade, 'order_sys_id': '123', 'trade_id': 'T2'})
    assert journal.reconcile_trades('20261211')[1]['status'] == 'unmatched'
    journal.append({**trade, 'trading_day': '20261212', 'trade_id': 'T3'})
    assert journal.reconcile_trades('20261212')[0]['status'] == 'unmatched'
    assert ExecutionEventJournal(journal.db_path, 'openctp', 'account-a').reconcile_trades('20261211') == []


def test_ambiguous_exchange_identity_is_not_matched(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    for ref in ('1', '2'):
        journal.register_order({'order_id': f'local-{ref}', 'symbol': 'au0000', 'volume': 1}, '20261211', 4, 8, ref)
        journal.append({'type': 'order_status', 'trading_day': '20261211', 'exchange_id': 'SHFE',
                        'order_sys_id': 'same', 'front_id': 4, 'session_id': 8, 'ref': ref})
    trade = {'type': 'trade', 'trading_day': '20261211', 'exchange_id': 'SHFE', 'order_sys_id': 'same',
             'trade_id': 'T1', 'direction': 'long', 'volume': 1, 'price': 500, 'symbol': 'au0000'}
    journal.append(trade)
    assert journal.reconcile_trades('20261211')[0]['status'] == 'unmatched'


def test_reconciliation_keeps_conflicting_fills_unconfirmed(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    order = {'order_id': 'local-1', 'symbol': 'au0000', 'volume': 1, 'execution_direction': 'long'}
    journal.register_order(order, '20261211', 4, 8, '5')
    journal.append({'type': 'order_status', 'trading_day': '20261211', 'exchange_id': 'SHFE',
                    'order_sys_id': ' 123', 'front_id': 4, 'session_id': 8, 'ref': '5'})
    trade = {'type': 'trade', 'trading_day': '20261211', 'exchange_id': 'SHFE',
             'order_sys_id': ' 123', 'trade_id': 'T1', 'direction': 'long',
             'ref': '5', 'symbol': 'au0000', 'volume': 1, 'price': 500.0}
    journal.append(trade)
    assert journal.reconcile_trades('20261211')[0]['status'] == 'matched'
    journal.append({**trade, 'price': 501.0})
    rows = journal.reconcile_trades('20261211')
    assert len(rows) == 2
    assert all(row['status'] == 'conflict' and row['local_order'] is None for row in rows)


def test_multiple_fills_cannot_exceed_local_order_volume(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    journal.register_order({'order_id': 'local-1', 'symbol': 'au0000', 'volume': 1,
                            'execution_direction': 'long'}, '20261211', 4, 8, '5')
    journal.append({'type': 'order_status', 'trading_day': '20261211', 'exchange_id': 'SHFE',
                    'order_sys_id': ' 123', 'front_id': 4, 'session_id': 8, 'ref': '5'})
    trade = {'type': 'trade', 'trading_day': '20261211', 'exchange_id': 'SHFE',
             'order_sys_id': ' 123', 'trade_id': 'T1', 'direction': 'long',
             'ref': '5', 'symbol': 'au0000', 'volume': 1, 'price': 500.0}
    journal.append(trade)
    journal.append({**trade, 'trade_id': 'T2'})
    assert all(row['status'] == 'conflict' for row in journal.reconcile_trades('20261211'))


def test_trade_direction_must_match_the_local_execution_side(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    journal.register_order({'order_id': 'local-1', 'symbol': 'au0000', 'volume': 1,
                            'execution_direction': 'long'}, '20261211', 4, 8, '5')
    journal.append({'type': 'order_status', 'trading_day': '20261211', 'exchange_id': 'SHFE',
                    'order_sys_id': ' 123', 'front_id': 4, 'session_id': 8, 'ref': '5'})
    journal.append({'type': 'trade', 'trading_day': '20261211', 'exchange_id': 'SHFE',
                    'order_sys_id': ' 123', 'trade_id': 'T1', 'direction': 'short',
                    'ref': '5', 'symbol': 'au0000', 'volume': 1, 'price': 500.0})
    assert journal.reconcile_trades('20261211')[0]['status'] == 'conflict'


@pytest.mark.parametrize(("expected", "offset", "status"), [
    ("3", "3", "matched"), ("3", "4", "conflict"), ("3", None, "incomplete"), ("4", "1", "matched"),
])
def test_close_fill_checks_offset_without_double_counting_legacy_replay(tmp_path, expected, offset, status):
    from backend.gold.trading.connectors.ctp_client import _order_event, _trade_event

    journal = ExecutionEventJournal(str(tmp_path / "events.db"), "simnow", "account-a")
    day = "20261211"
    journal.register_order({"order_id": "local", "symbol": "au2702", "volume": 1,
                            "execution_direction": "short", "direction": "close_long", "close_offset": expected},
                           day, 4, 8, "5")
    ids = dict(OrderRef="5", InstrumentID="au2702", ExchangeID="SHFE", OrderSysID=" 123", TradingDay=day)
    report = _order_event(SimpleNamespace(**ids, OrderStatus="0", VolumeTraded=1, LimitPrice=640.0,
                                          FrontID=4, SessionID=8, CombOffsetFlag=expected))
    trade = SimpleNamespace(**ids, Direction="1", Volume=1, Price=640.0, TradeID="T1")
    journal.append_many([report, _trade_event(trade)])
    assert journal.reconcile_trades(day)[0]["status"] == "incomplete"
    if offset is not None:
        trade.OffsetFlag = offset
        assert journal.append(_trade_event(trade))
        assert not journal.append(_trade_event(trade))
    rows = journal.reconcile_trades(day)
    assert [row["status"] for row in rows] == [status]


def test_ctp_trade_callback_exposes_exchange_identity():
    client = CtpClient.__new__(CtpClient)
    client._generation = 1
    client._order_ref_lock = threading.RLock()
    client._td_module = SimpleNamespace(CThostFtdcTraderSpi=object)
    events = []
    client._notify = events.append
    trade = SimpleNamespace(OrderRef='5', InstrumentID='au0000', Direction='0',
                            Volume=1, Price=500.0, TradeID='T1', TradingDay='20261211',
                            ExchangeID='SHFE', OrderSysID=' 123')
    client._make_td_spi_class()().OnRtnTrade(trade)
    assert events[0]['exchange_id'] == 'SHFE'
    assert events[0]['order_sys_id'] == ' 123'
    assert events[0]['trading_day'] == '20261211'
    trade.Direction = '?'
    client._make_td_spi_class()().OnRtnTrade(trade)
    assert events[1]['direction'] == 'unknown'


def test_async_rejection_retains_the_original_submission_identity():
    client = CtpClient.__new__(CtpClient)
    client._generation = 1
    client._order_ref_lock = threading.RLock()
    client._td_module = SimpleNamespace(CThostFtdcTraderSpi=object)
    client._request_context = {'5': ('20261211', 4, 8)}
    events = []
    client._notify = events.append
    spi = client._make_td_spi_class()()
    spi.OnErrRtnOrderInsert(SimpleNamespace(OrderRef='5'), SimpleNamespace(ErrorID=7, ErrorMsg='rejected'))
    assert events[0]['type'] == 'order_rejected'
    assert (events[0]['trading_day'], events[0]['front_id'], events[0]['session_id']) == ('20261211', 4, 8)
    assert events[0]['error_code'] == 7


def test_ctp_order_callback_exposes_session_and_exchange_identity():
    client = CtpClient.__new__(CtpClient)
    client._generation = 1
    client._order_ref_lock = threading.RLock()
    client._td_module = SimpleNamespace(CThostFtdcTraderSpi=object)
    events = []
    client._notify = events.append
    order = SimpleNamespace(OrderRef='5', OrderStatus='3', VolumeTraded=0, LimitPrice=500.0,
                            FrontID=4, SessionID=8, TradingDay='20261211', ExchangeID='SHFE',
                            OrderSysID=' 123', InstrumentID='au0000')
    client._make_td_spi_class()().OnRtnOrder(order)
    assert (events[0]['front_id'], events[0]['session_id'], events[0]['ref']) == (4, 8, '5')
    assert events[0]['order_sys_id'] == ' 123'


def test_ctp_subscribes_to_current_day_private_event_replay(monkeypatch):
    client = CtpClient.__new__(CtpClient)
    topics = []
    api = SimpleNamespace(RegisterSpi=lambda *_: None, RegisterFront=lambda *_: None,
                          SubscribePrivateTopic=topics.append, SubscribePublicTopic=lambda *_: None,
                          Init=lambda: None)
    factory = SimpleNamespace(CreateFtdcMdApi=lambda *_: api, CreateFtdcTraderApi=lambda *_: api)
    client._md_module = SimpleNamespace(CThostFtdcMdApi=factory)
    client._td_module = SimpleNamespace(CThostFtdcTraderApi=factory, THOST_TERT_RESTART=1,
                                        THOST_TERT_QUICK=2)
    client._MdSpiCls = client._TdSpiCls = lambda: None
    client._cfg = SimpleNamespace(md_address='test', td_address='test')
    monkeypatch.setattr('backend.gold.trading.connectors.ctp_client.os.makedirs', lambda *a, **k: None)
    client._init_sync()
    assert topics == [1]


def test_adapter_persists_callbacks_and_surfaces_storage_failure(tmp_path):
    async def run():
        adapter = CtpAdapter.__new__(CtpAdapter)
        adapter._journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
        adapter._journal_tasks = set()
        adapter._journal_lock = asyncio.Lock()
        adapter._journal_failed = False
        adapter._client = active_client(lambda *args, **kwargs: 42, ref=42)
        adapter._notify = lambda msg: None
        event = {'type': 'trade', 'trading_day': '20261211', 'exchange_id': 'SHFE',
                 'order_sys_id': ' 123', 'trade_id': 'T1', 'direction': 'long',
                 'ref': '5', 'symbol': 'au0000', 'volume': 1, 'price': 500.0}
        adapter._on_client_event(event)
        assert adapter.send_order('au0000', SignalDirection.LONG, 500, 1,
                                  local_order={'order_id': 'a'}, broker_session=BROKER_SESSION, order_revision=0) == -1
        await asyncio.gather(*adapter._journal_tasks)
        await asyncio.sleep(0)
        assert adapter._journal.events() == [event]
        assert adapter.send_order('au0000', SignalDirection.LONG, 500, 1,
                                  local_order={'order_id': 'a'}, broker_session=BROKER_SESSION, order_revision=0) == 42

        def fail(_):
            raise OSError('storage unavailable')
        adapter._journal.append = fail
        adapter._on_client_event(event)
        await asyncio.gather(*adapter._journal_tasks, return_exceptions=True)
        await asyncio.sleep(0)
        assert adapter._journal_failed
        assert adapter.send_order('au0000', SignalDirection.LONG, 500, 1,
                                  local_order={'order_id': 'b'}, broker_session=BROKER_SESSION, order_revision=1) == -1
    asyncio.run(run())


def test_rejection_journal_omits_broker_error_text(tmp_path):
    async def run():
        adapter = CtpAdapter.__new__(CtpAdapter)
        adapter._journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
        adapter._journal_tasks = set()
        adapter._journal_lock = asyncio.Lock()
        adapter._journal_failed = False
        adapter._notify = lambda msg: None
        adapter._on_client_event({'type': 'order_rejected', 'ref': '5', 'error_code': 7,
                                  'error': 'sensitive account details'})
        await asyncio.gather(*adapter._journal_tasks)
        assert adapter._journal.events() == [{'type': 'order_rejected', 'ref': '5', 'error_code': 7}]
    asyncio.run(run())


def test_overloaded_journal_blocks_submissions():
    adapter = CtpAdapter.__new__(CtpAdapter)
    adapter._journal = object()
    adapter._journal_tasks = set(range(10000))
    adapter._journal_failed = False
    adapter._notify = lambda msg: None
    adapter._on_client_event({'type': 'trade'})
    assert adapter._journal_failed
    assert adapter.send_order('au0000', SignalDirection.LONG, 500, 1,
                              local_order={}, broker_session=BROKER_SESSION, order_revision=0) == -1


def test_stop_waits_for_pending_broker_events(tmp_path):
    async def run():
        adapter = CtpAdapter.__new__(CtpAdapter)
        adapter._journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
        adapter._journal_tasks = set()
        adapter._journal_lock = asyncio.Lock()
        adapter._journal_failed = False
        adapter._notify = lambda msg: None

        async def stop():
            pass

        adapter._client = SimpleNamespace(stop=stop)
        adapter._on_client_event({'type': 'order_rejected', 'ref': '5', 'error_code': 7})
        await adapter.stop()
        assert adapter._journal.events() == [{'type': 'order_rejected', 'ref': '5', 'error_code': 7}]
    asyncio.run(run())


@pytest.mark.parametrize('operation', ['query', 'stop'])
def test_cancelled_waiter_does_not_discard_broker_events(tmp_path, operation):
    async def run():
        db_path = str(tmp_path / 'events.db')
        journal = ExecutionEventJournal(db_path, 'simnow', 'account-a')
        adapter = CtpAdapter.__new__(CtpAdapter)
        adapter._journal = journal
        adapter._journal_tasks = set()
        adapter._journal_lock = asyncio.Lock()
        adapter._journal_failed = False
        adapter._notify = lambda msg: None

        async def stop_client():
            pass

        adapter._client = SimpleNamespace(stop=stop_client)
        append = journal.append
        first_write_started = threading.Event()
        release_first_write = threading.Event()

        def append_after_gate(event):
            if event['trade_id'] == 'T1':
                first_write_started.set()
                assert release_first_write.wait(5), 'test did not release the first write'
            return append(event)

        journal.append = append_after_gate
        for trade_id in ('T1', 'T2'):
            adapter._on_client_event({
                'type': 'trade', 'trading_day': '20261211', 'trade_id': trade_id,
                'exchange_id': 'SHFE', 'order_sys_id': '123', 'direction': 'long',
                'symbol': 'au0000', 'volume': 1, 'price': 500.0,
            })
        writers = tuple(adapter._journal_tasks)
        waiter = None
        writers_finished_at_stop = False
        try:
            assert await asyncio.to_thread(first_write_started.wait, 2)
            operation_coro = adapter.stop() if operation == 'stop' else adapter.query_reconciliation('20261211')
            waiter = asyncio.create_task(operation_coro)
            for _ in range(4):
                await asyncio.sleep(0)
            assert not waiter.done()
            waiter.cancel()
            if operation == 'query':
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(waiter, timeout=2)
            else:
                await asyncio.sleep(0)
                assert not waiter.done()
            assert all(not writer.cancelling() for writer in writers)
        finally:
            release_first_write.set()
            if waiter is not None:
                await asyncio.gather(waiter, return_exceptions=True)
                writers_finished_at_stop = all(writer.done() for writer in writers)
            await asyncio.gather(*writers, return_exceptions=True)

        if operation == 'stop':
            assert writers_finished_at_stop
        reopened = ExecutionEventJournal(db_path, 'simnow', 'account-a')
        assert [event['trade_id'] for event in reopened.events()] == ['T1', 'T2']
        assert not adapter._journal_failed
        result = await adapter.query_reconciliation('20261211')
        assert [trade['event']['trade_id'] for trade in result['trades']] == ['T1', 'T2']

    asyncio.run(run())


def test_local_order_is_persisted_before_broker_submission(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    adapter = CtpAdapter.__new__(CtpAdapter)
    adapter._journal = journal
    adapter._journal_tasks = set()
    adapter._journal_failed = False
    order = {'order_id': 'local-1', 'symbol': 'au0000'}
    persisted = {**order, 'execution_direction': 'long'}

    def send(*args, broker_session, quote, close_offset):
        assert broker_session == BROKER_SESSION
        assert journal.local_order('20261211', 4, 8, '5') == persisted
        assert journal.local_orders('20261211')[0]['submission_state'] == 'prepared'
        return 5

    adapter._client = active_client(send)
    assert adapter.send_order('au0000', SignalDirection.LONG, 500, 1,
                              local_order=order, broker_session=BROKER_SESSION, order_revision=0) == 5
    assert journal.local_orders('20261211')[0]['submission_state'] == 'request_sent'


@pytest.mark.parametrize(('direction', 'side'), [
    (SignalDirection.LONG, 'long'), (SignalDirection.CLOSE_SHORT, 'long'),
    (SignalDirection.SHORT, 'short'), (SignalDirection.CLOSE_LONG, 'short'),
])
def test_open_and_close_orders_record_execution_side(tmp_path, direction, side):
    adapter = CtpAdapter.__new__(CtpAdapter)
    adapter._journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    adapter._journal_tasks = set()
    adapter._journal_failed = False
    adapter._client = active_client(lambda *args, **kwargs: 5)
    local = {'order_id': 'local-1'}
    if direction in {SignalDirection.CLOSE_SHORT, SignalDirection.CLOSE_LONG}:
        local['close_offset'] = '3'
    assert adapter.send_order('au2702', direction, 500, 1,
                              local_order=local, broker_session=BROKER_SESSION, order_revision=0) == 5
    assert adapter._journal.local_order('20261211', 4, 8, '5')['execution_direction'] == side


def test_registration_failure_blocks_broker_submission(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    adapter = CtpAdapter.__new__(CtpAdapter)
    adapter._journal = journal
    adapter._journal_tasks = set()
    adapter._journal_failed = False
    sent = []
    adapter._client = active_client(lambda *args, **kwargs: sent.append(args))
    assert adapter.send_order('au0000', SignalDirection.LONG, 500, 1,
                              local_order={}, broker_session=BROKER_SESSION, order_revision=0) == -1
    assert sent == []


def test_session_change_after_reservation_blocks_submission():
    client = CtpClient.__new__(CtpClient)
    client._td_logged_in = True
    client._closing = False
    client._generation = 1
    client._td_module = SimpleNamespace(CThostFtdcInputOrderField=SimpleNamespace)
    client._cfg = SimpleNamespace(broker_id='test', user_id='test')
    client._trading_day, client._front_id, client._session_id = '20261211', 4, 9
    client._order_ref_lock = threading.Lock()
    client._native_condition = threading.Condition(client._order_ref_lock)
    client._native_inflight = 0
    sent = []
    client._td_api = SimpleNamespace(ReqOrderInsert=lambda *args: sent.append(args))
    with pytest.raises(BrokerSessionChanged):
        client.send_order('au0000', SignalDirection.LONG, 500, 1, 5, broker_session=BROKER_SESSION)
    assert sent == []


def test_submission_exception_is_reported_as_unknown():
    from unittest.mock import Mock
    from backend.gold.core.models import GoldSignal
    from backend.gold.risk.order_manager import OrderManager
    from backend.gold.trading.execution.executor import LiveExecutor

    def fail(**kwargs):
        raise RuntimeError('connection interrupted')

    signal = GoldSignal(signal_id='s', strategy_id='a', strategy_name='test',
                        symbol='au0000', direction=SignalDirection.LONG, price=500, volume=1)
    result = LiveExecutor(SimpleNamespace(send_order=fail), OrderManager(data_store=Mock())).execute(
        signal, broker_session=BROKER_SESSION, order_revision=0,
    )
    assert not result['executed']
    assert result['ctp_status'] == 'unknown'
    assert '核对' in result['reason']


@pytest.mark.parametrize('error_type, state', [(OSError, 'unknown'), (BrokerSessionChanged, 'failed')])
def test_interrupted_broker_submission_state_survives_restart(tmp_path, error_type, state):
    path = str(tmp_path / 'events.db')
    adapter = CtpAdapter.__new__(CtpAdapter)
    adapter._journal = ExecutionEventJournal(path, 'simnow', 'account-a')
    adapter._journal_tasks = set()
    adapter._journal_failed = False

    def fail(*args, **kwargs):
        raise error_type('connection interrupted')

    adapter._client = active_client(fail)
    with pytest.raises(error_type):
        adapter.send_order('au0000', SignalDirection.LONG, 500, 1,
                           local_order={'order_id': 'local-1'}, broker_session=BROKER_SESSION, order_revision=0)
    assert ExecutionEventJournal(path, 'simnow', 'account-a').local_orders('20261211')[0]['submission_state'] == state


def test_reconciliation_api_uses_actual_callbacks_and_reports_limits(tmp_path, monkeypatch):
    from backend.api import gold_trading

    async def run():
        adapter = CtpAdapter.__new__(CtpAdapter)
        adapter._journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
        adapter._journal_tasks = set()
        adapter._journal_lock = asyncio.Lock()
        adapter._journal_failed = False
        adapter._notify = lambda msg: None
        order = {'order_id': 'local-1', 'symbol': 'au0000', 'volume': 1, 'execution_direction': 'long'}
        adapter._journal.register_order(order, '20261211', 4, 8, '5')
        adapter._on_client_event({'type': 'trade', 'trading_day': '20261211', 'exchange_id': 'SHFE',
                                  'order_sys_id': ' 123', 'trade_id': 'T1', 'direction': 'long',
                                  'ref': '5', 'symbol': 'au0000', 'volume': 1, 'price': 500.0})
        adapter._on_client_event({'type': 'order_status', 'trading_day': '20261211', 'exchange_id': 'SHFE',
                                  'order_sys_id': ' 123', 'front_id': 4, 'session_id': 8, 'ref': '5'})

        async def get_adapter():
            return adapter

        monkeypatch.setattr(gold_trading, '_get_adapter', get_adapter)
        result = await gold_trading.get_ctp_reconciliation('20261211')
        assert result['data']['trades'][0]['local_order'] == order
        assert result['data']['orders'][0]['submission_state'] == 'prepared'
        assert result['data']['orders'][0]['provider_events'][0]['order_sys_id'] == ' 123'
        assert result['data']['recovery_complete'] is False
        assert result['data']['exchange_corrections_connected'] is False
    asyncio.run(run())
