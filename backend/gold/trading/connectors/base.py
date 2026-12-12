"""
模拟交易适配器 — 统一接口，支持 SimNow / openctp TTS 无缝切换

使用方式:
    adapter = create_adapter("simnow")
    adapter = create_adapter("openctp")
    await adapter.start()
    adapter.send_order(...)
    await adapter.stop()
"""

import abc
import asyncio
from dataclasses import dataclass
from typing import Callable, Optional

from backend.gold.core.models import GoldSignal, GoldTickData, SignalDirection


BrokerSession = tuple[tuple[int, int, int], str]


class BrokerSessionChanged(RuntimeError):
    """The session checked by risk controls is no longer available."""


class ExecutionQuoteUnavailable(RuntimeError):
    """An executable contract or current quote could not be confirmed."""


@dataclass(frozen=True)
class ExecutionQuote:
    symbol: str
    price: float
    trading_day: str
    deadline: float
    feed: tuple[int, int]


class TradingAdapter(abc.ABC):
    """交易适配器抽象基类 — 所有模拟交易后端的统一接口"""

    def __init__(self):
        # 行情队列（asyncio 消费者从中取 tick）
        self.tick_queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
        # 事件回调（连接状态、订单、成交等通知）
        self.event_callback: Optional[Callable] = None
        # 行情回调挂钩（给 BarAssembler 用）
        self.on_tick_callback: Optional[Callable] = None

    # ── 行情 ──────────────────────────────────────────────

    @abc.abstractmethod
    def get_main_contract(self) -> str:
        """返回当前主力合约代码"""
        ...

    # ── 生命周期 ──────────────────────────────────────────

    @abc.abstractmethod
    async def start(self):
        """启动连接"""
        ...

    @abc.abstractmethod
    async def stop(self):
        """关闭连接"""
        ...

    # ── 下单 ──────────────────────────────────────────────

    @abc.abstractmethod
    def send_order(self, symbol: str, direction: SignalDirection,
                   price: float, volume: int, *, local_order: dict, broker_session: BrokerSession,
                   order_revision: int, quote: ExecutionQuote | None = None) -> int:
        """
        下单

        Returns:
            order_ref (正数=成功, -1=失败)
        """
        ...

    @abc.abstractmethod
    def cancel_order(self, symbol: str, order_ref: int,
                     front_id: int = 0, session_id: int = 0) -> int:
        """撤单"""
        ...

    # ── 查询 ──────────────────────────────────────────────

    @abc.abstractmethod
    async def query_positions(self, symbol: str = "") -> list[dict]:
        """查询持仓"""
        ...

    @abc.abstractmethod
    async def query_account(self) -> dict:
        """查询资金"""
        ...

    @abc.abstractmethod
    async def query_orders(self, symbol: str = "") -> list[dict]:
        """查询当日委托"""
        ...

    @abc.abstractmethod
    async def query_risk_state(self) -> tuple[BrokerSession, list[dict], dict]:
        """查询同一柜台会话的持仓和资金，并返回会话标识。"""
        ...

    @abc.abstractmethod
    def resolve_execution_signal(self, signal: GoldSignal, positions: list[dict],
                                 trading_day: str, account: dict) -> tuple[GoldSignal, ExecutionQuote | None]:
        """Resolve a signal to the instrument and price used by risk and submission."""
        ...

    @abc.abstractmethod
    async def query_trading_state(self) -> dict:
        """查询同一柜台会话的状态、持仓、资金及委托。"""
        ...

    @abc.abstractmethod
    async def query_reconciliation(self, trading_day: str) -> dict:
        """查询已记录的柜台回报与本地订单的匹配结果。"""
        ...

    @abc.abstractmethod
    async def recover_reconciliation(self, trading_day: str) -> dict:
        """Obtain and persist the broker's current trading day snapshot."""
        ...

    @abc.abstractmethod
    async def check_settlement_statement(self, trading_day: str) -> dict:
        """Check for a past daily broker statement and record its receipt."""
        ...

    # ── 状态 ──────────────────────────────────────────────

    @abc.abstractmethod
    def get_status(self) -> dict:
        """获取连接状态"""
        ...

    # ── 内部回调（子类在收到行情时调用） ──────────────────

    def _on_tick(self, tick: GoldTickData):
        """行情回调 — 入队列 + 回调"""
        try:
            self.tick_queue.put_nowait(tick)
        except asyncio.QueueFull:
            pass
        if self.on_tick_callback:
            try:
                self.on_tick_callback(tick)
            except Exception as e:
                import logging
                logging.getLogger(__name__).debug(f"tick callback error: {e}")

    def _notify(self, msg: dict):
        """事件通知 → 异步回调"""
        if self.event_callback:
            loop = asyncio.get_event_loop()
            loop.call_soon_threadsafe(self.event_callback, msg)

    # ── 属性 ──────────────────────────────────────────────

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """适配器名称: ctp / xtquant"""
        ...
