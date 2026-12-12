import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from backend.core.execution_event_journal import ExecutionEventJournal
from backend.gold.trading.connectors.ctp_adapter import CtpAdapter
from backend.gold.trading.connectors.ctp_client import CtpClient, CtpQueryError


DAY = '20261211'
CURRENT_DAY = '20261214'


def make_adapter(tmp_path, monkeypatch):
    module = SimpleNamespace(CThostFtdcMdSpi=object, CThostFtdcTraderSpi=object,
                             CThostFtdcQrySettlementInfoField=SimpleNamespace)
    from backend.gold.trading.connectors import ctp_client
    monkeypatch.setattr(ctp_client, '_get_ctp_modules', lambda mode: (module, module))
    monkeypatch.setattr(ctp_client, '_QUERY_INTERVAL_SECONDS', 0)
    monkeypatch.setattr(ctp_client, '_QUERY_TIMEOUT_SECONDS', 0.1)
    cfg = SimpleNamespace(mode='simnow', broker_id='test-broker', user_id='test-account')
    client = CtpClient(cfg)
    client._td_logged_in = True
    client._trading_day, client._front_id, client._session_id = CURRENT_DAY, 4, 8
    client._td_api = SimpleNamespace(GetTradingDay=lambda: CURRENT_DAY)
    adapter = CtpAdapter.__new__(CtpAdapter)
    adapter._client = client
    adapter._journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'test-account')
    adapter._journal_tasks = set()
    adapter._journal_lock = asyncio.Lock()
    adapter._journal_failed = False
    return adapter, client._TdSpiCls()


def fragment(seq, content, **overrides):
    return SimpleNamespace(**{
        'TradingDay': DAY, 'SettlementID': 9, 'BrokerID': 'test-broker',
        'AccountID': 'test-account', 'CurrencyID': 'CNY',
        'InvestorID': 'test-account', 'SequenceNo': seq, 'Content': content,
        **overrides,
    })


def test_receives_ordered_statement_fragments_and_keeps_only_receipt(tmp_path, monkeypatch):
    async def run():
        adapter, spi = make_adapter(tmp_path, monkeypatch)
        # Split a multibyte GBK character across two callback fragments.
        body = '结算单：test-private-content'.encode('gbk')
        first, second = fragment(1, body[:1]), fragment(2, body[1:])

        def query(field, request_id):
            assert (field.BrokerID, field.InvestorID, field.TradingDay) == ('test-broker', 'test-account', DAY)
            spi.OnRspQrySettlementInfo(fragment(1, b'wrong request'), None, request_id + 1, True)
            spi.OnRspQrySettlementInfo(second, None, request_id, False)
            spi.OnRspQrySettlementInfo(first, None, request_id, False)
            spi.OnRspQrySettlementInfo(first, None, request_id, False)
            spi.OnRspQrySettlementInfo(None, None, request_id, True)
            return 0

        adapter._client._td_api.ReqQrySettlementInfo = query
        result = await adapter.check_settlement_statement(DAY)
        assert result['status'] == 'received'
        assert result['fragment_count'] == 2
        assert result['content_sha256'] == hashlib.sha256(body).hexdigest()
        assert result['content_bytes'] == len(body)
        reopened = ExecutionEventJournal(adapter._journal.db_path, 'simnow', 'test-account')
        assert reopened.reconciliation_history(1)[0]['settlement_statement']['content_sha256'] == result['content_sha256']
        assert reopened.reconciliation(DAY)['coverage']['status'] == 'no_snapshot'
        assert reopened.events() == []
        assert b'test-private-content' not in (tmp_path / 'events.db').read_bytes()

    asyncio.run(run())


@pytest.mark.parametrize('problem', ['missing_packet', 'wrong_day', 'wrong_account', 'wrong_broker',
                                     'mixed_statement', 'mixed_currency', 'conflict', 'empty_fragment',
                                     'error', 'no_end', 'disconnect', 'changed_session'])
def test_invalid_statement_is_never_recorded(tmp_path, monkeypatch, problem):
    async def run():
        adapter, spi = make_adapter(tmp_path, monkeypatch)

        def query(field, rid):
            spi.OnRspQrySettlementInfo(fragment(1, b'first'), None, rid, False)
            variants = {
                'missing_packet': fragment(3, b'third'),
                'wrong_day': fragment(2, b'second', TradingDay='20261210'),
                'wrong_account': fragment(2, b'second', InvestorID='different'),
                'wrong_broker': fragment(2, b'second', BrokerID='different'),
                'mixed_statement': fragment(2, b'second', SettlementID=10),
                'mixed_currency': fragment(2, b'second', CurrencyID='USD'),
                'conflict': fragment(1, b'new first'),
                'empty_fragment': fragment(2, b''),
            }
            if problem == 'error':
                spi.OnRspError(SimpleNamespace(ErrorID=7), rid, True)
            elif problem == 'disconnect':
                spi.OnFrontDisconnected(1)
            elif problem == 'changed_session':
                adapter._client._session_id += 1
                spi.OnRspQrySettlementInfo(fragment(2, b'second'), None, rid, True)
            elif problem != 'no_end':
                spi.OnRspQrySettlementInfo(variants[problem], None, rid, True)
            return 0

        adapter._client._td_api.ReqQrySettlementInfo = query
        with pytest.raises(CtpQueryError):
            await adapter.check_settlement_statement(DAY)
        assert adapter._journal.reconciliation_history(1) == []
        assert not adapter._journal_failed

    asyncio.run(run())


def test_empty_result_distinct_from_unsupported_and_does_not_erase_receipt(tmp_path, monkeypatch):
    async def run():
        adapter, spi = make_adapter(tmp_path, monkeypatch)
        api = adapter._client._td_api
        with pytest.raises(CtpQueryError, match='SDK'):
            await adapter.check_settlement_statement(DAY)

        def query(field, rid):
            spi.OnRspQrySettlementInfo(fragment(0, 'synthetic'), None, rid, True)
            return 0

        api.ReqQrySettlementInfo = query
        prior = await adapter.check_settlement_statement(DAY)

        def empty(field, rid):
            spi.OnRspQrySettlementInfo(None, None, rid, True)
            return 0

        api.ReqQrySettlementInfo = empty
        assert await adapter.check_settlement_statement(DAY) == {'status': 'not_returned'}
        assert adapter._journal.reconciliation(DAY)['coverage']['settlement_statement']['content_sha256'] == prior['content_sha256']

    asyncio.run(run())


def test_current_and_future_dates_do_not_send_settlement_queries(tmp_path, monkeypatch):
    async def run():
        adapter, _ = make_adapter(tmp_path, monkeypatch)
        submitted = []
        adapter._client._td_api.ReqQrySettlementInfo = lambda *args: submitted.append(args)
        for day in (CURRENT_DAY, '20261215'):
            with pytest.raises(CtpQueryError, match='当前交易日之前'):
                await adapter.check_settlement_statement(day)
        assert not submitted

    asyncio.run(run())


def test_statement_check_route_is_read_only_at_broker_and_labels_recovery(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api import gold_trading

    async def check(day):
        assert day == DAY
        return {'status': 'not_returned'}

    async def get_adapter():
        return SimpleNamespace(check_settlement_statement=check)

    monkeypatch.setattr(gold_trading, '_get_adapter', get_adapter)
    app = FastAPI()
    app.include_router(gold_trading.router)
    with TestClient(app) as client:
        route = '/gold/trading/ctp/reconciliation/settlement/check'
        result = client.post(route, params={'trading_day': DAY})
        assert result.status_code == 200
        data = result.json()['data']
        assert data['status'] == 'not_returned'
        assert data['trading_day'] == DAY
        assert data['recovery_complete'] is False
        assert client.post(route, params={'trading_day': '20260230'}).status_code == 422
