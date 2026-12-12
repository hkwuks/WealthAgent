import pytest

from backend.core.execution_event_journal import ExecutionEventJournal


DAY = '20261211'
NEXT_DAY = '20261214'


def events(day=DAY):
    order = {'type': 'order_status', 'trading_day': day, 'exchange_id': 'SHFE',
             'order_sys_id': ' 123', 'front_id': 4, 'session_id': 8, 'ref': '5',
             'status': 'all_traded', 'traded_volume': 1}
    trade = {'type': 'trade', 'trading_day': day, 'exchange_id': 'SHFE',
             'order_sys_id': ' 123', 'trade_id': 'T1', 'direction': 'long',
             'symbol': 'au0000', 'volume': 1, 'price': 500.0}
    return order, trade


def register(journal, day, order_id='local-1'):
    journal.register_order({'order_id': order_id, 'symbol': 'au0000', 'volume': 1,
                            'execution_direction': 'long'}, day, 4, 8, '5')
    journal.mark_submission(order_id, 'request_sent')


def test_reported_fill_gap_resolves_when_matching_trade_arrives(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    register(journal, DAY)
    order, trade = events()
    journal.append(order)
    summary = journal.reconciliation(DAY)['coverage']
    assert summary['broker_snapshot'] is None
    assert summary['orders_awaiting_final_report'] == 0
    assert summary['orders_missing_reported_fills'] == 1
    assert summary['status'] == 'needs_review'

    journal.record_broker_snapshot(DAY, '2026-12-11T10:00:00+00:00', [order, trade])
    reopened = ExecutionEventJournal(journal.db_path, 'simnow', 'account-a')
    summary = reopened.reconciliation(DAY)['coverage']
    assert summary['broker_snapshot']['events_received'] == 2
    assert summary['orders_missing_reported_fills'] == 0
    assert summary['status'] == 'snapshot_recorded'
    assert len(reopened.events()) == 2


def test_history_lists_only_observed_days_and_isolates_accounts(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    register(journal, DAY)
    journal.record_broker_snapshot(NEXT_DAY, '2026-12-14T10:00:00+00:00', [])
    history = journal.reconciliation_history(30)
    assert [row['trading_day'] for row in history] == [NEXT_DAY, DAY]
    assert history[0]['status'] == 'snapshot_recorded'
    assert history[0]['broker_snapshot']['events_received'] == 0
    assert history[1]['status'] == 'needs_review'
    assert history[1]['orders_awaiting_final_report'] == 1
    assert journal.reconciliation('20261212')['coverage']['status'] == 'not_observed'
    assert journal.reconciliation_history(1) == history[:1]
    assert ExecutionEventJournal(journal.db_path, 'openctp', 'account-a').reconciliation_history(30) == []
    assert ExecutionEventJournal(journal.db_path, 'simnow', 'account-b').reconciliation_history(30) == []


def test_snapshot_receipt_is_rolled_back_with_invalid_rows_and_preserves_latest(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    order, trade = events()
    with pytest.raises(ValueError):
        journal.record_broker_snapshot(DAY, '2026-12-11T10:00:00+00:00',
                                       [order, {**trade, 'price': float('nan')}])
    assert journal.reconciliation_history(30) == []
    assert journal.events() == []

    journal.record_broker_snapshot(DAY, '2026-12-11T10:00:00+00:00', [order, trade])
    journal.record_broker_snapshot(DAY, '2026-12-11T09:00:00+00:00', [order])
    summary = journal.reconciliation(DAY)['coverage']
    assert summary['broker_snapshot']['started_at'] == '2026-12-11T10:00:00+00:00'
    assert summary['broker_snapshot']['events_received'] == 2
    assert summary['trades_unmatched'] == 1
    assert summary['status'] == 'needs_review'


def test_new_local_order_can_raise_a_gap_after_an_empty_snapshot(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    journal.record_broker_snapshot(DAY, '2026-12-11T10:00:00+00:00', [])
    assert journal.reconciliation_history(1)[0]['status'] == 'snapshot_recorded'
    register(journal, DAY)
    summary = journal.reconciliation_history(1)[0]
    assert summary['status'] == 'needs_review'
    assert summary['orders_awaiting_final_report'] == 1
    assert summary['broker_snapshot']['events_received'] == 0


def test_all_traded_still_needs_a_real_fill_when_reported_volume_is_missing(tmp_path):
    journal = ExecutionEventJournal(str(tmp_path / 'events.db'), 'simnow', 'account-a')
    register(journal, DAY)
    order, trade = events()
    del order['traded_volume']
    journal.append(order)
    assert journal.reconciliation(DAY)['coverage']['orders_missing_reported_fills'] == 1
    journal.append(trade)
    assert journal.reconciliation(DAY)['coverage']['orders_missing_reported_fills'] == 0


def test_history_api_reads_scoped_ledger_without_initializing_sdk(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api import gold_trading
    from backend.gold.core.config import gold_settings

    monkeypatch.setattr(gold_settings, 'gold_db_path', str(tmp_path / 'events.db'))
    monkeypatch.setattr(gold_settings, 'simnow_user_id', 'test-account')
    monkeypatch.setattr(gold_settings, 'trading_mode', 'simnow')
    monkeypatch.setattr(gold_settings, 'ctp_enabled', False)

    async def unexpected_adapter():
        pytest.fail('history must remain available when the SDK is offline')

    monkeypatch.setattr(gold_trading, '_get_adapter', unexpected_adapter)
    journal = ExecutionEventJournal(gold_settings.gold_db_path, 'simnow', '9999:test-account')
    register(journal, DAY)
    other = ExecutionEventJournal(gold_settings.gold_db_path, 'openctp', '9999:test-account')
    other.record_broker_snapshot(NEXT_DAY, '2026-12-14T10:00:00+00:00', [])
    app = FastAPI()
    app.include_router(gold_trading.router)
    with TestClient(app) as client:
        response = client.get('/gold/trading/ctp/reconciliation/history')
        assert response.status_code == 200
        assert [row['trading_day'] for row in response.json()['data']['days']] == [DAY]
        assert 'test-account' not in response.text
