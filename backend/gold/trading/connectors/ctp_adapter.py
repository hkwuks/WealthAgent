"""
CTP 适配器 — 封装 CtpClient 为 TradingAdapter 接口

q 与直接使用 CtpClient 的代码完全兼容，
  但新代码应当走 TradingAdapter / create_adapter。
"""
import asyncio
from collections import Counter
from datetime import datetime, timezone
from math import isfinite

from backend.core.execution_event_journal import ExecutionEventJournal, ExecutionOrderConflict, is_final_order_status
from backend.gold.core.config import gold_settings
from backend.gold.trading.connectors.base import (
    BrokerSession, BrokerSessionChanged, ExecutionQuote, ExecutionQuoteUnavailable, TradingAdapter,
)
from backend.gold.trading.connectors.ctp_client import CtpClient, CtpQueryError, is_gold_month_contract
from backend.gold.trading.connectors.ctp_config import CtpConfig
from backend.gold.core.models import CloseOffset, GoldSignal, GoldTickData, SignalDirection


def open_ctp_execution_journal(config: CtpConfig) -> ExecutionEventJournal:
    return ExecutionEventJournal(
        gold_settings.gold_db_path, config.mode, f"{config.broker_id}:{config.user_id}",
    )


def _order_identity(row: dict) -> tuple:
    return (row.get('trading_day'), row.get('front_id'), row.get('session_id'), str(row.get('ref', '')).strip())


def _pending_open_orders(broker_orders: list[dict], local_orders: list[dict]) -> list[dict]:
    def opening(row: dict, volume: int, *, reported: bool) -> dict:
        price = row.get('price')
        if not row.get('symbol') or type(price) not in (int, float) or not isfinite(price) or price <= 0:
            raise CtpQueryError("未成交开仓委托的合约或价格无效，无法核验风控")
        return {'symbol': row['symbol'], 'volume': volume, 'price': price, 'broker_reported': reported}

    pending = []
    seen = set()
    for row in broker_orders:
        seen.add(_order_identity(row))
        if is_final_order_status(row.get('status')) or str(row.get('offset', '')).rstrip('\0') in {'1','2','3','4','5','6'}:
            continue
        total, traded = row.get('volume'), row.get('traded')
        if type(total) is not int or type(traded) is not int or not 0 <= traded <= total:
            raise CtpQueryError("未成交开仓委托的数量无效，无法核验风控")
        if total > traded:
            pending.append(opening(row, total - traded, reported=True))

    for row in local_orders:
        if _order_identity(row) in seen:
            continue
        order = row['local_order']
        if order.get('direction') in {'close_long', 'close_short'}:
            continue
        volume = order.get('volume')
        if type(volume) is not int or volume <= 0:
            raise CtpQueryError("本地待确认委托的数量无效，无法核验风控")
        pending.append(opening(order, volume, reported=False))
    return pending


def _pending_close_orders(broker_orders: list[dict], local_orders: list[dict]) -> list[dict]:
    seen = {_order_identity(row) for row in broker_orders}
    pending = []
    for row in broker_orders:
        offset = str(row.get("offset", "")).rstrip("\0")
        if offset == "0" or is_final_order_status(row.get("status")) or not is_gold_month_contract(row.get("symbol")):
            continue
        side = {"buy": "short", "sell": "long"}.get(row.get("direction"))
        total, traded = row.get("volume"), row.get("traded")
        if not side or type(total) is not int or type(traded) is not int or not 0 <= traded <= total:
            raise CtpQueryError("柜台未成交平仓委托的方向或数量无效")
        offset = CloseOffset.YESTERDAY if offset == "1" else offset
        if total > traded:
            pending.append(dict(symbol=row["symbol"], side=side, offset=offset, volume=total - traded, reported=True))
    for row in local_orders:
        order = row["local_order"]
        side = {"close_long": "long", "close_short": "short"}.get(order.get("direction"))
        if _order_identity(row) in seen or not side or not is_gold_month_contract(order.get("symbol")):
            continue
        volume = order.get("volume")
        if type(volume) is not int or volume <= 0:
            raise CtpQueryError("本地待确认平仓委托的数量无效")
        pending.append(dict(symbol=order["symbol"], side=side, offset=order.get("close_offset"),
                            volume=volume, reported=False))
    return pending


def _close_offset(contract: str, side: str, volume: int, positions: list[dict], pending: list[dict]) -> CloseOffset:
    holdings, frozen = Counter(), Counter()
    for row in positions:
        if str(row.get("symbol")).casefold() != contract.casefold() or row.get("direction") != side:
            continue
        if row.get("hedge_flag") not in {None, "1"} or row.get("volume") == 0:
            continue
        offset = {"1": CloseOffset.TODAY, "2": CloseOffset.YESTERDAY}.get(row.get("position_date"))
        held, locked = row.get("volume"), row.get("close_frozen")
        if row.get("hedge_flag") != "1" or offset is None or type(held) is not int or type(locked) is not int:
            raise ExecutionQuoteUnavailable("柜台持仓缺少可核验的投机今昨仓或冻结手数")
        if held < 0 or locked < 0:
            raise ExecutionQuoteUnavailable("柜台持仓或冻结手数无效")
        holdings[offset] += held
        frozen[offset] += locked

    reported, unconfirmed = Counter(), Counter()
    offsets = (CloseOffset.YESTERDAY, CloseOffset.TODAY)
    for row in pending:
        if row["symbol"].casefold() != contract.casefold() or row["side"] != side:
            continue
        reserve = reported if row["reported"] else unconfirmed
        for offset in offsets:
            if row["offset"] == offset or row["offset"] not in offsets:
                reserve[offset] += row["volume"]

    # 柜台委托和持仓冻结可能反映同一笔。只额外预留尚未查到的本地委托。
    available = {offset: max(0, holdings[offset] - max(frozen[offset], reported[offset]) - unconfirmed[offset])
                 for offset in offsets}
    for offset in offsets:
        if 0 < volume <= available[offset]:
            return offset
    yesterday, today = (available[offset] for offset in offsets)
    message = f"当前可平昨仓 {yesterday} 手、今仓 {today} 手"
    if 0 < volume <= yesterday + today:
        message += "，请按各自可平手数分别提交"
    raise ExecutionQuoteUnavailable(message)


class CtpAdapter(TradingAdapter):
    """CTP 适配器 — 包装 CtpClient"""

    def __init__(self, config: CtpConfig):
        super().__init__()
        self._client = CtpClient(config)
        self._name = config.mode
        self._config = config
        self._journal = None
        self._journal_tasks: set[asyncio.Task] = set()
        self._journal_lock = asyncio.Lock()
        self._journal_failed = False

        # 把 CtpClient 的回调透传到 TradingAdapter
        self._client.on_tick_callback = self._on_client_tick
        self._client.event_callback = self._on_client_event

    def _on_client_tick(self, tick: GoldTickData):
        """CTP client 来的 tick → 走 adapter 的统一回调"""
        self._on_tick(tick)

    def _on_client_event(self, msg: dict):
        if msg.get("type") in {"order_status", "order_rejected", "trade"}:
            # Provider error text can contain sensitive details; persist only its code.
            event = {key: value for key, value in msg.items() if key != "error"}
            if len(self._journal_tasks) >= 10000:
                self._journal_failed = True
            else:
                self._track_journal_write(asyncio.create_task(self._record_event(event)))
        self._notify(msg)

    def _track_journal_write(self, task: asyncio.Task):
        self._journal_tasks.add(task)
        task.add_done_callback(self._journal_done)

    async def _record_event(self, event: dict):
        async with self._journal_lock:
            await asyncio.to_thread(self._journal.append, event)

    def _journal_done(self, task: asyncio.Task):
        self._journal_tasks.discard(task)
        if task.cancelled() or task.exception() is not None:
            self._journal_failed = True

    async def _wait_for_journal_writes(self):
        # Let callbacks already scheduled on the event loop queue their writes.
        await asyncio.sleep(0)
        pending = tuple(self._journal_tasks)
        if pending:
            # Cancelling a reader must never cancel the independent journal writers.
            await asyncio.wait(pending)

    @property
    def client(self) -> CtpClient:
        """暴露底层 CtpClient（旧代码兼容需要）"""
        return self._client

    # ── TradingAdapter 接口 ───────────────────────────────

    @property
    def name(self) -> str:
        return self._name

    def get_main_contract(self) -> str:
        return self._client.get_main_contract()

    async def start(self):
        self._journal = await asyncio.to_thread(open_ctp_execution_journal, self._config)
        self._journal_failed = False
        self._client.on_tick_callback = self._on_client_tick
        self._client.event_callback = self._on_client_event
        await self._client.start()

    async def stop(self):
        try:
            await self._client.stop()
        finally:
            flush = asyncio.create_task(self._wait_for_journal_writes())
            try:
                await asyncio.shield(flush)
            except asyncio.CancelledError:
                await asyncio.shield(flush)
                raise

    def send_order(self, symbol: str, direction: SignalDirection,
                   price: float, volume: int, *, local_order: dict, broker_session: BrokerSession,
                   order_revision: int, quote: ExecutionQuote | None = None) -> int:
        if self._journal is None or self._journal_failed or self._journal_tasks:
            return -1
        self._client.require_broker_session(broker_session)
        if quote is not None:
            self._client.require_execution_quote(quote, symbol, price, broker_session[1])
        close_offset = local_order.get("close_offset")
        if direction in (SignalDirection.CLOSE_LONG, SignalDirection.CLOSE_SHORT) and close_offset not in set(CloseOffset):
            raise ExecutionQuoteUnavailable("平仓委托未经可平手数核验")
        identity = self._client.reserve_order()
        (_, front_id, session_id), trading_day = broker_session
        if identity is None or identity[:3] != (trading_day, front_id, session_id):
            raise BrokerSessionChanged("柜台会话已变化，请重新核验风控")
        day, front, session, ref = identity
        local_order = {**local_order, 'execution_direction': (
            'long' if direction in (SignalDirection.LONG, SignalDirection.CLOSE_SHORT) else 'short'
        )}
        try:
            self._journal.register_order(local_order, day, front, session, str(ref), expected_revision=order_revision)
        except ExecutionOrderConflict:
            raise
        except Exception:
            self._journal_failed = True
            return -1
        try:
            result = self._client.send_order(symbol, direction, price, volume, ref,
                                             broker_session=broker_session, quote=quote, close_offset=close_offset)
        except Exception as exc:
            try:
                refused = isinstance(exc, (BrokerSessionChanged, ExecutionQuoteUnavailable))
                state = 'failed' if refused else 'unknown'
                self._journal.mark_submission(local_order['order_id'], state)
            except Exception:
                self._journal_failed = True
            raise
        try:
            self._journal.mark_submission(local_order['order_id'], 'request_sent' if result > 0 else 'failed')
        except Exception:
            self._journal_failed = True
            raise
        return result

    def cancel_order(self, symbol: str, order_ref: int,
                     front_id: int = 0, session_id: int = 0) -> int:
        return self._client.cancel_order(symbol, order_ref, front_id, session_id)

    async def query_positions(self, symbol: str = "") -> list[dict]:
        return await self._client.query_positions(symbol)

    async def query_account(self) -> dict:
        return await self._client.query_account()

    async def query_orders(self, symbol: str = "") -> list[dict]:
        return await self._client.query_orders(symbol)

    async def _trading_session(self) -> BrokerSession:
        session = await asyncio.to_thread(self._client.get_broker_query_session)
        trading_day = session[1]
        if len(trading_day) != 8 or not trading_day.isascii() or not trading_day.isdigit():
            raise CtpQueryError("无法确认柜台交易日")
        return session

    async def _query_trading_snapshot(self, session: BrokerSession) -> tuple[list[dict], dict, list[dict]]:
        orders = await self.query_orders()
        positions = await self.query_positions()
        account = await self.query_account()
        if await self._trading_session() != session:
            raise CtpQueryError("查询期间柜台会话或交易日已变化，请重试")
        if not account:
            raise CtpQueryError("柜台未返回资金账户，无法进行风控")
        return positions, account, orders

    async def query_risk_state(self) -> tuple[BrokerSession, list[dict], dict]:
        if self._journal is None or self._journal_failed:
            raise CtpQueryError("柜台回报账本不可用，无法核验未成交委托")
        await self._wait_for_journal_writes()
        if self._journal_failed:
            raise CtpQueryError("柜台回报账本不可用，无法核验未成交委托")
        session = await self._trading_session()
        revision = await asyncio.to_thread(self._journal.order_revision)
        # 持仓读取期间到达的最终回报不能提前释放本次快照使用的本地预留。
        local_orders = await asyncio.to_thread(self._journal.pending_local_orders, session[1])
        positions, account, orders = await self._query_trading_snapshot(session)
        return session, positions, {
            **account, 'order_revision': revision, 'pending_open_orders': _pending_open_orders(orders, local_orders),
            'pending_close_orders': _pending_close_orders(orders, local_orders),
        }

    def resolve_execution_signal(self, signal: GoldSignal, positions: list[dict],
                                 trading_day: str, account: dict) -> tuple[GoldSignal, ExecutionQuote | None]:
        continuous = signal.symbol.strip().casefold() == "au0"
        if signal.direction in (SignalDirection.CLOSE_LONG, SignalDirection.CLOSE_SHORT):
            side = "long" if signal.direction == SignalDirection.CLOSE_LONG else "short"
            contract = signal.symbol
            if continuous:
                contracts = {row["symbol"].casefold() for row in positions
                             if row.get("direction") == side and is_gold_month_contract(row.get("symbol"))
                             and row.get("hedge_flag") in {None, "1"}
                             and type(row.get("volume")) is int and row["volume"] > 0}
                if len(contracts) != 1:
                    raise ExecutionQuoteUnavailable("AU0 平仓需要唯一匹配的月份持仓，请指定实际合约")
                contract = contracts.pop()
            if not is_gold_month_contract(contract):
                raise ExecutionQuoteUnavailable("无法核验非黄金月份合约的平仓持仓")
            offset = _close_offset(contract, side, signal.volume, positions, account["pending_close_orders"])
            signal = signal.model_copy(update={"close_offset": offset})
        elif not continuous:
            return signal, None
        else:
            contract = self.get_main_contract()
            if not is_gold_month_contract(contract):
                raise ExecutionQuoteUnavailable("尚未识别有效的黄金主力月份合约")

        if not continuous:
            return signal, None
        quote = self._client.get_execution_quote(contract, trading_day)
        prepared = signal.model_copy(update={
            "symbol": quote.symbol, "price": quote.price, "stop_loss": None, "take_profit": None,
        })
        return prepared, quote

    async def query_trading_state(self) -> dict:
        session = await self._trading_session()
        positions, account, orders = await self._query_trading_snapshot(session)
        status = self.get_status()
        if await self._trading_session() != session:
            raise CtpQueryError("查询期间柜台会话或交易日已变化，请重试")

        status["trading_day"] = session[1]
        return {"status": status, "account": account, "positions": positions, "orders": orders}

    async def query_reconciliation(self, trading_day: str) -> dict:
        if self._journal is None:
            raise CtpQueryError("柜台回报记录尚未启动")
        await self._wait_for_journal_writes()
        if self._journal_failed:
            raise CtpQueryError("柜台回报记录失败，无法确认对账完整性")
        return await asyncio.to_thread(self._journal.reconciliation, trading_day)

    async def recover_reconciliation(self, trading_day: str) -> dict:
        if self._journal is None:
            raise CtpQueryError("柜台回报记录尚未启动")
        started_at = datetime.now(timezone.utc).isoformat()
        events = await self._client.query_execution_snapshot(trading_day)
        inserted = await self._commit_recovery(self._journal.record_broker_snapshot, trading_day, started_at, events)
        reconciliation = await self.query_reconciliation(trading_day)
        return {
            **reconciliation,
            "broker_snapshot_complete": True,
            "events_received": len(events),
            "events_inserted": inserted,
        }

    async def check_settlement_statement(self, trading_day: str) -> dict:
        if self._journal is None:
            raise CtpQueryError("柜台回报记录尚未启动")
        checked_at = datetime.now(timezone.utc).isoformat()
        receipt = await self._client.query_settlement_statement(trading_day)
        if receipt is None:
            return {"status": "not_returned"}
        await self._commit_recovery(self._journal.record_settlement_receipt, trading_day, checked_at, receipt)
        return {"status": "received", "checked_at": checked_at, **receipt}

    async def _commit_recovery(self, write_record, *args):
        if len(self._journal_tasks) >= 10000:
            raise CtpQueryError("回报写入繁忙，请稍后重试补查")
        write = asyncio.create_task(self._record_recovery(write_record, *args))
        self._track_journal_write(write)
        try:
            return await asyncio.shield(write)
        except Exception as exc:
            raise CtpQueryError("柜台补查结果未能写入账本") from exc

    async def _record_recovery(self, write_record, *args):
        async with self._journal_lock:
            return await asyncio.to_thread(write_record, *args)

    def get_status(self) -> dict:
        s = self._client.get_status()
        s["adapter"] = self._name
        s["execution_journal"] = "failed" if self._journal_failed else (
            "pending" if self._journal_tasks else "ready" if self._journal is not None else "not_started"
        )
        return s
