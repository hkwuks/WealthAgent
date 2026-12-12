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
        """Commit a complete snapshot atomically using the live event identity."""
        with self._connect() as conn:
            conn.executemany(
                '''INSERT OR IGNORE INTO execution_provider_events
                   (scope, fingerprint, event_type, trading_day, exchange_id, order_sys_id, payload)
                   VALUES (?, ?, ?, ?, ?, ?, ?)''',
                (self._event_values(event) for event in events),
            )
            return conn.total_changes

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

    def register_order(self, order: dict, trading_day: str, front_id: int, session_id: int, ref: str):
        if not order.get('order_id') or not trading_day or not ref or not front_id or not session_id:
            raise ValueError('complete local and provider order identities are required')
        payload = json.dumps(order, sort_keys=True, ensure_ascii=False, allow_nan=False)
        with self._connect() as conn:
            conn.execute('''INSERT INTO execution_order_links
                (scope, trading_day, front_id, session_id, ref, order_id, local_order)
                VALUES (?, ?, ?, ?, ?, ?, ?)''',
                (self._scope, trading_day, front_id, session_id, str(ref), order['order_id'], payload))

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

    def reconciliation(self, trading_day: str) -> dict:
        if len(trading_day) != 8 or not trading_day.isdigit():
            raise ValueError('trading_day must be YYYYMMDD')
        with self._connect() as conn:
            conn.execute('BEGIN')
            link_rows = conn.execute('''SELECT front_id, session_id, ref, local_order, submission_state
                FROM execution_order_links WHERE scope = ? AND trading_day = ? ORDER BY rowid''',
                (self._scope, trading_day)).fetchall()
            event_rows = conn.execute('''SELECT payload FROM execution_provider_events
                WHERE scope = ? AND trading_day = ? ORDER BY id''', (self._scope, trading_day)).fetchall()
        local_orders = [{'front_id': front, 'session_id': session, 'ref': ref,
                         'local_order': json.loads(payload), 'submission_state': state}
                        for front, session, ref, payload, state in link_rows]
        links = {(front, session, ref): json.loads(payload)
                 for front, session, ref, payload, _ in link_rows}
        orders = {}
        order_events = {}
        trades = []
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
                trades.append(event)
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
            local = links.get(next(iter(identities))) if len(identities) == 1 else None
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
        return {'orders': local_orders, 'trades': results}
