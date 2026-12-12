import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from backend.core.execution_event_journal import ExecutionEventJournal
from backend.gold.trading.connectors.ctp_adapter import CtpAdapter
from backend.gold.trading.connectors.ctp_client import CtpClient, CtpQueryError


DAY = '20261211'
ORDER = SimpleNamespace(
    OrderRef='5', OrderStatus='0', VolumeTraded=1, LimitPrice=500.0,
    FrontID=4, SessionID=8, TradingDay=DAY, ExchangeID='SHFE',
    OrderSysID=' 123', InstrumentID='au0000',
)
TRADE = SimpleNamespace(
    OrderRef='5', InstrumentID='au0000', Direction='0', Volume=1, Price=500.0,
    TradeID='T1', TradingDay=DAY, ExchangeID='SHFE', OrderSysID=' 123',
)


def make_client(monkeypatch):
    from backend.gold.trading.connectors import ctp_client

    module = SimpleNamespace(CThostFtdcMdSpi=object, CThostFtdcTraderSpi=object,
                             CThostFtdcQryOrderField=SimpleNamespace,
                             CThostFtdcQryTradeField=SimpleNamespace)
    monkeypatch.setattr(ctp_client, '_get_ctp_modules', lambda mode: (module, module))
    monkeypatch.setattr(ctp_client, '_QUERY_INTERVAL_SECONDS', 0)
    client = CtpClient(SimpleNamespace(mode='simnow', broker_id='test', user_id='test'))
    client._td_logged_in = True
    client._trading_day, client._front_id, client._session_id = DAY, 4, 8
    return client


def test_recovery_deduplicates_push_and_query_and_restores_matched_trade(tmp_path, monkeypatch):
    async def run():
        client = make_client(monkeypatch)
        spi = client._TdSpiCls()
        adapter = CtpAdapter.__new__(CtpAdapter)
        adapter._client = client
        adapter._journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
        adapter._journal_tasks = set()
        adapter._journal_lock = asyncio.Lock()
        adapter._journal_failed = False
        adapter._notify = lambda msg: None
        client.event_callback = adapter._on_client_event
        adapter._journal.register_order(
            {'order_id': 'local-1', 'symbol': 'au0000', 'volume': 1, 'execution_direction': 'long'},
            DAY, 4, 8, '5',
        )
        spi.OnRtnOrder(ORDER)
        request_ids = []

        def rows(callback, row, request_id):
            request_ids.append(request_id)
            callback(None, None, request_id - 100, True)
            callback(row, None, request_id, False)
            callback(None, None, request_id, True)
            return 0

        client._td_api = SimpleNamespace(
            GetTradingDay=lambda: DAY,
            ReqQryOrder=lambda field, rid: rows(spi.OnRspQryOrder, ORDER, rid),
            ReqQryTrade=lambda field, rid: rows(spi.OnRspQryTrade, TRADE, rid),
        )
        result = await adapter.recover_reconciliation(DAY)
        assert result['broker_snapshot_complete'] is True
        assert result['coverage']['broker_snapshot']['events_received'] == 2
        assert len(set(request_ids)) == 2
        assert [row['status'] for row in result['trades']] == ['matched']
        assert len(adapter._journal.events()) == 2
        await adapter.recover_reconciliation(DAY)
        assert len(adapter._journal.events()) == 2

    asyncio.run(run())


@pytest.mark.parametrize('failure', ['error', 'timeout', 'other_day', 'disconnect'])
def test_recovery_does_not_commit_an_incomplete_snapshot(tmp_path, monkeypatch, failure):
    async def run():
        client = make_client(monkeypatch)
        spi = client._TdSpiCls()
        adapter = CtpAdapter.__new__(CtpAdapter)
        adapter._client = client
        adapter._journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
        adapter._journal_tasks = set()
        adapter._journal_lock = asyncio.Lock()
        adapter._journal_failed = False
        monkeypatch.setattr('backend.gold.trading.connectors.ctp_client._QUERY_TIMEOUT_SECONDS', 0.1)

        def orders(field, rid):
            spi.OnRspQryOrder(ORDER, None, rid, True)
            return 0

        def trades(field, rid):
            if failure == 'error':
                spi.OnRspError(SimpleNamespace(ErrorID=7), rid, True)
            elif failure == 'disconnect':
                spi.OnFrontDisconnected(1)
            elif failure == 'other_day':
                row = SimpleNamespace(**{**vars(TRADE), 'TradingDay': '20261210'})
                spi.OnRspQryTrade(row, None, rid, True)
            else:
                spi.OnRspQryTrade(TRADE, None, rid, False)
            return 0

        client._td_api = SimpleNamespace(GetTradingDay=lambda: DAY, ReqQryOrder=orders, ReqQryTrade=trades)
        with pytest.raises(CtpQueryError):
            await adapter.recover_reconciliation(DAY)
        assert adapter._journal.events() == []
        assert adapter._journal.reconciliation_history(30) == []

    asyncio.run(run())


def test_recovery_refuses_past_trading_day_before_querying(monkeypatch):
    async def run():
        client = make_client(monkeypatch)
        client._td_api = SimpleNamespace(GetTradingDay=lambda: DAY)
        with pytest.raises(CtpQueryError, match='当前交易日'):
            await client.query_execution_snapshot('20261210')

    asyncio.run(run())


def test_empty_responses_cannot_certify_the_day_if_broker_date_rolls_over(monkeypatch):
    async def run():
        client = make_client(monkeypatch)
        spi = client._TdSpiCls()
        dates = iter([DAY, DAY, '20261212'])

        def empty(callback, request_id):
            callback(None, None, request_id, True)
            return 0

        client._td_api = SimpleNamespace(
            GetTradingDay=lambda: next(dates),
            ReqQryOrder=lambda field, rid: empty(spi.OnRspQryOrder, rid),
            ReqQryTrade=lambda field, rid: empty(spi.OnRspQryTrade, rid),
        )
        with pytest.raises(CtpQueryError, match='当前交易日'):
            await client.query_execution_snapshot(DAY)

    asyncio.run(run())


def test_snapshot_write_rolls_back_if_a_later_row_cannot_be_encoded(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    order = {'type': 'order_status', 'ref': '5', 'trading_day': DAY}
    with pytest.raises(ValueError):
        journal.append_many([order, {'type': 'trade', 'price': float('nan')}])
    assert journal.events() == []


def test_cancelled_recovery_does_not_abort_a_snapshot_already_writing(tmp_path):
    async def run():
        adapter = CtpAdapter.__new__(CtpAdapter)
        journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
        adapter._journal = journal
        adapter._journal_tasks = set()
        adapter._journal_lock = asyncio.Lock()
        adapter._journal_failed = False
        events = [{'type': 'order_status', 'ref': '5', 'trading_day': DAY},
                  {'type': 'trade', 'trade_id': 'T1', 'trading_day': DAY}]

        async def snapshot(day):
            return events

        adapter._client = SimpleNamespace(query_execution_snapshot=snapshot)
        entered, release = threading.Event(), threading.Event()
        record_snapshot = journal.record_broker_snapshot

        def write(day, started_at, batch):
            entered.set()
            assert release.wait(3)
            return record_snapshot(day, started_at, batch)

        journal.record_broker_snapshot = write
        request = asyncio.create_task(adapter.recover_reconciliation(DAY))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        finally:
            release.set()
        result = await adapter.query_reconciliation(DAY)
        assert journal.events() == events
        assert not adapter._journal_failed
        assert result['coverage']['broker_snapshot']['events_received'] == 2

    asyncio.run(run())


def test_snapshot_and_normal_queries_share_the_session_rate_limit(monkeypatch):
    async def run():
        client = make_client(monkeypatch)
        monkeypatch.setattr('backend.gold.trading.connectors.ctp_client._QUERY_INTERVAL_SECONDS', 0.05)
        spi = client._TdSpiCls()
        sent = []
        order_open = asyncio.Event()

        def orders(field, rid):
            sent.append(('order', time.monotonic()))
            client._loop.call_soon_threadsafe(order_open.set)
            return 0

        def trades(field, rid):
            sent.append(('trade', time.monotonic()))
            spi.OnRspQryTrade(None, None, rid, True)
            return 0

        client._td_api = SimpleNamespace(GetTradingDay=lambda: DAY, ReqQryOrder=orders, ReqQryTrade=trades)
        snapshot = asyncio.create_task(client.query_execution_snapshot(DAY))
        await asyncio.wait_for(order_open.wait(), timeout=2)
        normal = asyncio.create_task(client.query_orders())
        await asyncio.sleep(0.06)
        assert [name for name, _ in sent] == ['order']
        spi.OnRspQryOrder(None, None, client._next_query_id, True)
        while len(sent) < 3:
            await asyncio.sleep(0.01)
            assert not normal.done()
        spi.OnRspQryOrder(None, None, client._next_query_id, True)
        assert await asyncio.wait_for(asyncio.gather(snapshot, normal), timeout=2) == [[], []]
        assert [name for name, _ in sent] == ['order', 'trade', 'order']
        assert sent[2][1] - sent[1][1] >= 0.045

    asyncio.run(asyncio.wait_for(run(), timeout=3))


def test_recovery_endpoint_reports_only_current_day_completion(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api import gold_trading

    async def recover(day):
        if day != DAY:
            raise CtpQueryError("柜台只支持补查当前交易日")
        return {'broker_snapshot_complete': True, 'events_received': 0, 'events_inserted': 0}

    async def get_adapter():
        return SimpleNamespace(recover_reconciliation=recover)

    monkeypatch.setattr(gold_trading, '_get_adapter', get_adapter)
    app = FastAPI()
    app.include_router(gold_trading.router)
    url = '/gold/trading/ctp/reconciliation/recover'
    with TestClient(app) as client:
        response = client.post(url, params={'trading_day': DAY})
        assert response.status_code == 200
        data = response.json()['data']
        assert data['broker_snapshot_complete'] is True
        assert data['recovery_complete'] is False
        assert data['exchange_corrections_connected'] is False
        assert client.post(url, params={'trading_day': '20261210'}).status_code == 503
        assert client.post(url, params={'trading_day': 'invalid'}).status_code == 422
