"""Durable, idempotent storage for execution-provider events.

Events are facts from a provider, not inferred fills or portfolio state.  The
scope keeps different provider environments and accounts separate.
"""

import hashlib
import json
import math
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone


_FINAL_ORDER_STATUSES = {'all_traded', 'part_traded_not_queueing', 'not_traded_not_queueing', 'canceled'}


class ExecutionOrderConflict(RuntimeError):
    """The journal refused admission before a broker submission."""


def is_final_order_status(status: str) -> bool:
    return status in _FINAL_ORDER_STATUSES


class ExecutionEventJournal:
    def __init__(self, db_path: str, provider: str, account: str):
        if not provider or not account:
            raise ValueError('provider and account are required')
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self._scope = hashlib.sha256(
            json.dumps([provider, account], ensure_ascii=False).encode('utf-8')
        ).hexdigest()
        with self._connect() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS execution_provider_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                event_type TEXT NOT NULL,
                trading_day TEXT,
                exchange_id TEXT,
                order_sys_id TEXT,
                payload TEXT NOT NULL,
                recorded_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(scope, fingerprint)
            )''')
            conn.execute('''CREATE INDEX IF NOT EXISTS idx_execution_events_order
                ON execution_provider_events(scope, event_type, trading_day, exchange_id, order_sys_id)''')
            conn.execute('''CREATE INDEX IF NOT EXISTS idx_execution_events_day
                ON execution_provider_events(scope, trading_day, id)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS execution_order_links (
                scope TEXT NOT NULL,
                trading_day TEXT NOT NULL,
                front_id INTEGER NOT NULL,
                session_id INTEGER NOT NULL,
                ref TEXT NOT NULL,
                order_id TEXT NOT NULL,
                local_order TEXT NOT NULL,
                submission_state TEXT NOT NULL DEFAULT 'prepared',
                PRIMARY KEY(scope, trading_day, front_id, session_id, ref),
                UNIQUE(scope, order_id)
            )''')
            conn.execute('''CREATE TABLE IF NOT EXISTS execution_broker_snapshots (
                scope TEXT NOT NULL,
                trading_day TEXT NOT NULL,
                started_at TEXT NOT NULL,
                events_received INTEGER NOT NULL,
                events_inserted INTEGER NOT NULL,
                PRIMARY KEY(scope, trading_day)
            )''')
            conn.execute('''CREATE TABLE IF NOT EXISTS execution_settlement_receipts (
                scope TEXT NOT NULL,
                trading_day TEXT NOT NULL,
                checked_at TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                content_bytes INTEGER NOT NULL,
                fragment_count INTEGER NOT NULL,
                PRIMARY KEY(scope, trading_day)
            )''')

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=5)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def append(self, event: dict) -> bool:
        return bool(self.append_many([event]))

    def append_many(self, events: list[dict]) -> int:
        with self._connect() as conn:
            return self._insert_events(conn, events)

    def record_broker_snapshot(self, trading_day: str, started_at: str, events: list[dict]) -> int:
        """Record the query and its events together, including a complete empty response."""
        self._validate_day(trading_day)
        started_at = self._utc_timestamp(started_at)
        if any(event.get('trading_day') != trading_day or event.get('type') not in {'order_status', 'trade'}
               for event in events):
            raise ValueError('snapshot contains a different trading day or unsupported row')
        with self._connect() as conn:
            inserted = self._insert_events(conn, events)
            conn.execute('''INSERT INTO execution_broker_snapshots
                    (scope, trading_day, started_at, events_received, events_inserted)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(scope, trading_day) DO UPDATE SET
                    started_at=excluded.started_at,
                    events_received=excluded.events_received,
                    events_inserted=excluded.events_inserted
                WHERE excluded.started_at >= execution_broker_snapshots.started_at''',
                (self._scope, trading_day, started_at, len(events), inserted))
            return inserted

    def record_settlement_receipt(self, trading_day: str, checked_at: str, receipt: dict):
        """Persist the receipt without treating the opaque statement as an execution event."""
        self._validate_day(trading_day)
        checked_at = self._utc_timestamp(checked_at)
        with self._connect() as conn:
            conn.execute('''INSERT INTO execution_settlement_receipts
                    (scope, trading_day, checked_at, content_sha256, content_bytes, fragment_count)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope, trading_day) DO UPDATE SET
                    checked_at=excluded.checked_at, content_sha256=excluded.content_sha256,
                    content_bytes=excluded.content_bytes, fragment_count=excluded.fragment_count
                WHERE excluded.checked_at >= execution_settlement_receipts.checked_at''',
                (self._scope, trading_day, checked_at, receipt['content_sha256'],
                 receipt['content_bytes'], receipt['fragment_count']))

    @staticmethod
    def _utc_timestamp(value: str) -> str:
        timestamp = datetime.fromisoformat(value)
        if timestamp.tzinfo is None:
            raise ValueError('timestamp must specify a timezone')
        return timestamp.astimezone(timezone.utc).isoformat()

    def _insert_events(self, conn: sqlite3.Connection, events: list[dict]) -> int:
        cursor = conn.executemany(
            '''INSERT OR IGNORE INTO execution_provider_events
               (scope, fingerprint, event_type, trading_day, exchange_id, order_sys_id, payload)
               VALUES (?, ?, ?, ?, ?, ?, ?)''',
            (self._event_values(event) for event in events),
        )
        return cursor.rowcount

    def _event_values(self, event: dict) -> tuple:
        if event.get('type') not in {'order_status', 'order_rejected', 'trade'}:
            raise ValueError('unsupported execution event')
        payload = json.dumps(event, sort_keys=True, ensure_ascii=False,
                             separators=(',', ':'), allow_nan=False)
        fingerprint = hashlib.sha256(payload.encode('utf-8')).hexdigest()
        return (self._scope, fingerprint, event['type'], event.get('trading_day'),
                event.get('exchange_id'), event.get('order_sys_id'), payload)

    def events(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT payload FROM execution_provider_events WHERE scope = ? ORDER BY id', (self._scope,)
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def _order_revision(self, conn: sqlite3.Connection) -> int:
        return conn.execute(
            'SELECT COALESCE(MAX(rowid), 0) FROM execution_order_links WHERE scope = ?',
            (self._scope,),
        ).fetchone()[0]

    def order_revision(self) -> int:
        with self._connect() as conn:
            return self._order_revision(conn)

    def register_order(self, order: dict, trading_day: str, front_id: int, session_id: int, ref: str, *,
                       expected_revision: int | None = None):
        if not order.get('order_id') or not trading_day or not ref or not front_id or not session_id:
            raise ValueError('complete local and provider order identities are required')
        payload = json.dumps(order, sort_keys=True, ensure_ascii=False, allow_nan=False)
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            signal_id = order.get('signal_id')
            if signal_id and conn.execute('''SELECT 1 FROM execution_order_links
                    WHERE scope = ? AND json_extract(local_order, '$.signal_id') = ?
                    AND submission_state != 'failed' LIMIT 1''', (self._scope, signal_id)).fetchone():
                raise ExecutionOrderConflict('同一信号已有委托，请先核对柜台')
            if expected_revision is not None and self._order_revision(conn) != expected_revision:
                raise ExecutionOrderConflict('委托记录已变化，请重新核验风控')
            conn.execute('''INSERT INTO execution_order_links
                (scope, trading_day, front_id, session_id, ref, order_id, local_order)
                VALUES (?, ?, ?, ?, ?, ?, ?)''',
                (self._scope, trading_day, front_id, session_id, str(ref), order['order_id'], payload))

    def pending_local_orders(self, trading_day: str) -> list[dict]:
        return [
            {**row, 'trading_day': trading_day} for row in self.local_orders(trading_day)
            if row['submission_state'] != 'failed'
            and not any(event['type'] == 'order_rejected' or is_final_order_status(event.get('status'))
                        for event in row['provider_events'])
        ]

    def local_order(self, trading_day: str, front_id: int, session_id: int, ref: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute('''SELECT local_order FROM execution_order_links
                WHERE scope = ? AND trading_day = ? AND front_id = ? AND session_id = ? AND ref = ?''',
                (self._scope, trading_day, front_id, session_id, str(ref))).fetchone()
        return json.loads(row[0]) if row else None

    def mark_submission(self, order_id: str, state: str):
        if state not in {'request_sent', 'failed', 'unknown'}:
            raise ValueError('invalid submission state')
        with self._connect() as conn:
            cursor = conn.execute('''UPDATE execution_order_links SET submission_state = ?
                WHERE scope = ? AND order_id = ? AND submission_state = 'prepared' ''',
                (state, self._scope, order_id))
            if cursor.rowcount != 1:
                raise ValueError('local order is absent or already finalized')

    def local_orders(self, trading_day: str) -> list[dict]:
        return self.reconciliation(trading_day)['orders']

    def reconcile_trades(self, trading_day: str) -> list[dict]:
        return self.reconciliation(trading_day)['trades']

    @staticmethod
    def _validate_day(trading_day: str):
        if len(trading_day) != 8 or not trading_day.isdigit():
            raise ValueError('trading_day must be YYYYMMDD')

    def reconciliation_history(self, limit: int) -> list[dict]:
        """List days with local activity or a completed broker query."""
        with self._connect() as conn:
            days = conn.execute('''SELECT trading_day FROM (
                    SELECT trading_day FROM execution_order_links WHERE scope = ?
                    UNION SELECT trading_day FROM execution_provider_events WHERE scope = ?
                    UNION SELECT trading_day FROM execution_broker_snapshots WHERE scope = ?
                UNION SELECT trading_day FROM execution_settlement_receipts WHERE scope = ?
                ) WHERE length(trading_day) = 8 AND trading_day NOT GLOB '*[^0-9]*'
                ORDER BY trading_day DESC LIMIT ?''', (self._scope, self._scope, self._scope, self._scope, limit)).fetchall()
        return [{'trading_day': day, **self.reconciliation(day)['coverage']} for (day,) in days]

    def reconciliation(self, trading_day: str) -> dict:
        self._validate_day(trading_day)
        with self._connect() as conn:
            conn.execute('BEGIN')
            link_rows = conn.execute('''SELECT front_id, session_id, ref, local_order, submission_state
                FROM execution_order_links WHERE scope = ? AND trading_day = ? ORDER BY rowid''',
                (self._scope, trading_day)).fetchall()
            event_rows = conn.execute('''SELECT payload FROM execution_provider_events
                WHERE scope = ? AND trading_day = ? ORDER BY id''', (self._scope, trading_day)).fetchall()
            snapshot_row = conn.execute('''SELECT started_at, events_received, events_inserted
                FROM execution_broker_snapshots WHERE scope = ? AND trading_day = ?''',
                (self._scope, trading_day)).fetchone()
            settlement_row = conn.execute('''SELECT checked_at, content_sha256, content_bytes, fragment_count
                FROM execution_settlement_receipts WHERE scope = ? AND trading_day = ?''',
                (self._scope, trading_day)).fetchone()
        local_orders = [{'front_id': front, 'session_id': session, 'ref': ref,
                         'local_order': json.loads(payload), 'submission_state': state}
                        for front, session, ref, payload, state in link_rows]
        links = {(front, session, ref): json.loads(payload)
                 for front, session, ref, payload, _ in link_rows}
        orders = {}
        order_events = {}
        trade_variants = {}
        for (payload,) in event_rows:
            event = json.loads(payload)
            if event['type'] == 'order_status':
                key = (event.get('exchange_id'), event.get('order_sys_id'))
                identity = (event.get('front_id'), event.get('session_id'), str(event.get('ref', '')))
                orders.setdefault(key, set()).add(identity)
                order_events.setdefault(identity, []).append(event)
            elif event['type'] == 'order_rejected':
                identity = (event.get('front_id'), event.get('session_id'), str(event.get('ref', '')))
                order_events.setdefault(identity, []).append(event)
            elif event['type'] == 'trade':
                # 补查可为历史上未采集开平标志的同一笔回报补齐字段。
                fields = json.dumps({key: value for key, value in event.items() if key != 'offset'}, sort_keys=True)
                trade_variants.setdefault(fields, {})[event.get('offset') or None] = event
        trades = []
        for variants in trade_variants.values():
            if len(variants) > 1:
                variants.pop(None, None)
            trades.extend(variants.values())
        counts = {}
        for trade in trades:
            key = (trade.get('exchange_id'), trade.get('trade_id'), trade.get('direction'))
            counts[key] = counts.get(key, 0) + 1
        results = []
        for trade in trades:
            exchange, system_id = trade.get('exchange_id'), trade.get('order_sys_id')
            trade_id, direction = trade.get('trade_id'), trade.get('direction')
            volume, price = trade.get('volume'), trade.get('price')
            valid = (bool(exchange and system_id and system_id.strip() and trade_id and trade.get('symbol')) and
                     direction in {'long', 'short'} and type(volume) is int and volume > 0 and
                     type(price) in (int, float) and math.isfinite(price) and price > 0)
            identities = orders.get((exchange, system_id), set())
            identity = next(iter(identities)) if len(identities) == 1 else None
            local = links.get(identity)
            expected_offset = (local or {}).get('close_offset')
            actual_offset = trade.get('offset')
            broker_offsets = {event['offset'] for event in order_events.get(identity, ())
                              if event.get('offset') and event.get('order_sys_id') == system_id
                              and event.get('exchange_id') == exchange}
            if not valid:
                status = 'incomplete'
            elif counts[(exchange, trade_id, direction)] > 1:
                status = 'conflict'
            elif local is None:
                status = 'unmatched'
            elif local.get('symbol') != trade['symbol']:
                status = 'conflict'
            elif local.get('execution_direction') not in {'long', 'short'}:
                status = 'incomplete'
            elif local['execution_direction'] != direction:
                status = 'conflict'
            elif expected_offset and (broker_offsets - {expected_offset}
                                      or actual_offset and actual_offset != expected_offset):
                status = 'conflict'
            elif expected_offset and not actual_offset:
                status = 'incomplete'
            elif local.get('direction') in {'long', 'short'} and actual_offset not in {None, '0'}:
                status = 'conflict'
            elif type(local.get('volume')) is not int or local['volume'] <= 0:
                status = 'incomplete'
            else:
                status = 'matched'
            results.append({'event': trade, 'status': status,
                            'local_order': local if status == 'matched' else None})
        volumes = {}
        for row in results:
            if row['status'] == 'matched':
                order_id = row['local_order']['order_id']
                volumes[order_id] = volumes.get(order_id, 0) + row['event']['volume']
        for row in results:
            if row['status'] == 'matched' and volumes[row['local_order']['order_id']] > row['local_order']['volume']:
                row['status'] = 'conflict'
                row['local_order'] = None
        for order in local_orders:
            identity = (order['front_id'], order['session_id'], order['ref'])
            order['provider_events'] = order_events.get(identity, [])
        coverage = _summarize_coverage(local_orders, results, snapshot_row, settlement_row, bool(event_rows))
        return {'orders': local_orders, 'trades': results, 'coverage': coverage}


def _summarize_coverage(orders: list[dict], trades: list[dict], snapshot_row, settlement_row, has_events: bool) -> dict:
    confirmed_lots = {}
    trade_counts = dict.fromkeys(('matched', 'unmatched', 'conflict', 'incomplete'), 0)
    for trade in trades:
        trade_counts[trade['status']] += 1
        if trade['status'] == 'matched':
            order_id = trade['local_order']['order_id']
            confirmed_lots[order_id] = confirmed_lots.get(order_id, 0) + trade['event']['volume']

    awaiting_final = 0
    missing_reported_fills = 0
    for order in orders:
        events = order['provider_events']
        confirmed = confirmed_lots.get(order['local_order']['order_id'], 0)
        final = any(event['type'] == 'order_rejected' or is_final_order_status(event.get('status'))
                    for event in events)
        local_volume = order['local_order'].get('volume')
        has_volume = type(local_volume) is int and local_volume > 0
        fully_matched = has_volume and confirmed == local_volume
        if not final and not fully_matched and (order['submission_state'] != 'failed' or events):
            awaiting_final += 1
        reported = max((event['traded_volume'] for event in events
                        if type(event.get('traded_volume')) is int), default=0)
        if has_volume and any(event.get('status') == 'all_traded' for event in events):
            reported = max(reported, local_volume)
        if reported > confirmed:
            missing_reported_fills += 1

    snapshot = None
    if snapshot_row is not None:
        started_at, received, inserted = snapshot_row
        snapshot = {'started_at': started_at, 'events_received': received, 'events_inserted': inserted}
    settlement = None
    if settlement_row is not None:
        checked_at, digest, size, fragments = settlement_row
        settlement = {
            'checked_at': checked_at, 'content_sha256': digest,
            'content_bytes': size, 'fragment_count': fragments,
        }
    problematic_trades = trade_counts['conflict'] + trade_counts['incomplete']
    if awaiting_final or missing_reported_fills or problematic_trades or trade_counts['unmatched']:
        status = 'needs_review'
    elif snapshot is not None:
        status = 'snapshot_recorded'
    else:
        status = 'no_snapshot' if orders or has_events or settlement else 'not_observed'
    return {
        'status': status, 'broker_snapshot': snapshot,
        'settlement_statement': settlement,
        'orders_awaiting_final_report': awaiting_final,
        'orders_missing_reported_fills': missing_reported_fills,
        'trades_unmatched': trade_counts['unmatched'],
        'trades_conflicting_or_incomplete': problematic_trades,
    }
