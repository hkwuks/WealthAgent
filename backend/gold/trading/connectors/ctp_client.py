"""
CTP 客户端 — 封装 CTP 行情/交易 API，桥接到 asyncio

线程模型:
  CTP API → 原生线程 → call_soon_threadsafe → asyncio → 系统队列

双模块支持:
  simnow  → 标准 ctp 模块 (v6.7.7)
  openctp → openctp_ctp 模块 (v6.7.11, TTS 兼容)
"""
import asyncio
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, time as wall_time, timedelta, timezone
from math import isfinite
from typing import Callable, Optional

from loguru import logger

from backend.gold.core.models import CloseOffset, GoldTickData, SignalDirection, OrderStatus
from backend.gold.trading.connectors.base import (
    BrokerSession, BrokerSessionChanged, ExecutionQuote, ExecutionQuoteUnavailable,
)
from backend.gold.trading.connectors.ctp_config import CtpConfig
from backend.gold.trading.connectors.ctp_settlement import settlement_fragment, settlement_receipt


# ── 交易方向/开平映射（CTP → 系统） ────────────────────────────

_THOST_OPT_LONG = "0"      # THOST_FTDC_OPT_Long
_THOST_OPT_SHORT = "1"     # THOST_FTDC_OPT_Short
_POSITION_DIRECTIONS = {"2": "long", "3": "short"}
_QUERY_INTERVAL_SECONDS = 1.0
_QUERY_TIMEOUT_SECONDS = 5.0
_EXECUTION_QUOTE_SECONDS = 15
_SHANGHAI_TIME = timezone(timedelta(hours=8))
_GOLD_MONTH = re.compile(r"au[0-9]{2}(?:0[1-9]|1[0-2])", re.IGNORECASE | re.ASCII)
_THOST_F_OPEN = "0"        # THOST_FTDC_F_Open


def is_gold_month_contract(symbol: str) -> bool:
    return isinstance(symbol, str) and _GOLD_MONTH.fullmatch(symbol) is not None

# 订单状态映射
_ORDER_STATUS_MAP = {
    "0": "all_traded",     # 全部成交
    "1": "part_traded",    # 部分成交，剩余仍在队列
    "2": "part_traded_not_queueing",  # 部分成交，不在队列
    "3": "not_traded",     # 未成交，仍在队列
    "4": "not_traded_not_queueing",  # 未成交，不在队列
    "5": "canceled",       # 已撤销
    "a": "unknown",        # 未知
    "b": "not_touched",    # 条件单未触发
    "c": "touched",        # 条件单已触发
}


def _execution_offset(exchange: str, flag: str) -> str:
    offset = flag.rstrip("\0")
    # 上期所和上期能源通用平仓指令等同平昨。
    return CloseOffset.YESTERDAY.value if exchange in {"SHFE", "INE"} and offset == "1" else offset


def _order_event(order) -> dict:
    offset = _execution_offset(order.ExchangeID, getattr(order, "CombOffsetFlag", ""))
    return {
        "type": "order_status", "ref": order.OrderRef,
        "status": _ORDER_STATUS_MAP.get(order.OrderStatus, "unknown"),
        "traded_volume": order.VolumeTraded, "price": order.LimitPrice,
        "front_id": order.FrontID, "session_id": order.SessionID,
        "trading_day": order.TradingDay, "exchange_id": order.ExchangeID,
        "order_sys_id": order.OrderSysID, "symbol": order.InstrumentID,
        **({"offset": offset} if offset else {}),
    }


def _trade_event(trade) -> dict:
    offset = _execution_offset(trade.ExchangeID, getattr(trade, "OffsetFlag", ""))
    return {
        "type": "trade", "ref": trade.OrderRef, "symbol": trade.InstrumentID,
        "direction": {"0": "long", "1": "short"}.get(trade.Direction, "unknown"),
        "volume": trade.Volume, "price": trade.Price, "trade_id": trade.TradeID,
        "trading_day": trade.TradingDay, "exchange_id": trade.ExchangeID,
        "order_sys_id": trade.OrderSysID,
        **({"offset": offset} if offset else {}),
    }


_QUERY_ROW_BUILDERS = {"order": _order_event, "trade": _trade_event, "settlement": settlement_fragment}


# ── 模块选择 ──────────────────────────────────────────────────

def _setup_locale():
    """openctp_ctp/openctp_tts 的 C++ DSO 需要 zh_CN.GB18030

    尝试多种中文 locale，都不存在时保留当前 locale，
    避免 C++ 层 locale::facet 崩溃。
    """
    import locale
    candidates = ['zh_CN.GB18030', 'zh_CN.UTF-8', 'zh_CN']
    # 尝试从 LOCPATH 或临时目录加载自定义 locale
    for locpath in [os.environ.get('LOCPATH', ''), '/tmp/locale']:
        if locpath and os.path.isdir(locpath):
            for name in candidates:
                full = os.path.join(locpath, name)
                if os.path.isdir(full) or os.path.isfile(full + '/LC_CTYPE'):
                    os.environ['LOCPATH'] = locpath
                    break
    for name in candidates:
        try:
            locale.setlocale(locale.LC_ALL, name)
            os.environ['LANG'] = name
            os.environ['LC_ALL'] = name
            return
        except locale.Error:
            continue
    logger.warning("无中文 locale 可用，CTP 中文消息可能显示异常")


def _get_ctp_modules(mode: str):
    """
    根据 trading_mode 返回对应的 CTP 模块元组 (md_module, td_module)

    simnow → 标准 ctp 模块 (v6.7.7)
    openctp → openctp_tts 模块 (v6.7.2, TTS 协议)
    """
    if mode == "openctp":
        _setup_locale()
        import openctp_tts
        logger.info("[CTP] 使用 openctp_tts 模块 (TTS 协议)")
        return openctp_tts.mdapi, openctp_tts.tdapi
    else:
        import ctp as m
        return m, m


# ── 客户端类 ──────────────────────────────────────────────────

class CtpQueryError(RuntimeError):
    """柜台查询失败；不能将失败解释为没有委托。"""


class CtpRequestUnavailable(CtpQueryError):
    """原生请求尚未发送，连接或会话已不可用。"""


@dataclass
class _SnapshotQuery:
    request_id: int
    kind: str
    future: asyncio.Future
    rows: list[dict] = field(default_factory=list)


class CtpClient:
    """
    CTP 客户端 — 行情订阅 + 交易下单

    使用方式:
        client = CtpClient(config, loop)
        await client.start()
        # ... 使用 ...
        await client.stop()
    """

    def __init__(self, config: CtpConfig, loop: asyncio.AbstractEventLoop = None):
        self._cfg = config
        self._loop = loop or asyncio.get_event_loop()

        # 按模式选择 CTP 模块（标准 ctp vs openctp_tts）
        self._md_module, self._td_module = _get_ctp_modules(config.mode)

        # 动态创建 SPI 类（基类因模块而异）
        self._MdSpiCls = self._make_md_spi_class()
        self._TdSpiCls = self._make_td_spi_class()

        # CTP API 实例
        self._md_api = None
        self._td_api = None

        # SPI 实例（必须保持引用，防止 GC）
        self._md_spi = None
        self._td_spi = None

        # 状态
        self._running = False
        self._closing = False
        self._lifecycle_lock = asyncio.Lock()
        self._generation = 0
        self._md_connected = False
        self._td_connected = False
        self._md_logged_in = False
        self._market_epoch = 0
        self._execution_quotes: dict[str, ExecutionQuote] = {}
        self._td_logged_in = False
        self._front_id = 0
        self._session_id = 0
        self._trading_day = ""
        self._order_ref_lock = threading.RLock()
        self._native_condition = threading.Condition(self._order_ref_lock)
        self._native_inflight = 0
        self._next_order_ref = 1
        self._request_context: dict[str, tuple[str, int, int]] = {}

        # 异步队列
        self.tick_queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self.event_callback: Optional[Callable] = None

        # 查询同步（CTP 查询是异步回调，用 Event 同步）
        self._position_result: list = []
        self._position_done: threading.Event = threading.Event()
        self._account_result: dict = {}
        self._account_done: threading.Event = threading.Event()
        self._order_result: list = []
        self._order_done: threading.Event = threading.Event()
        self._order_query_lock = asyncio.Lock()
        self._next_query_at = 0.0
        self._next_query_id = 2
        self._snapshot_query: _SnapshotQuery | None = None
        self._order_request_id = 0
        self._order_query_error = None
        self._position_request_id = 0
        self._account_request_id = 0
        self._position_query_error = None
        self._account_query_error = None

        # 行情回调挂钩（给 BarAssembler 用）
        self.on_tick_callback: Optional[Callable] = None

        # 主力合约检测
        self._open_interest_map: dict[str, float] = {}
        self._main_contract: str = ""

    def _make_md_spi_class(self):
        """创建行情 SPI 类，基类取自 self._md_module"""
        client = self  # captured for callbacks

        class CtpMdSpi(client._md_module.CThostFtdcMdSpi):
            def __init__(self):
                super().__init__()
                self._generation = client._generation

            def OnFrontConnected(self):
                try:
                    with client._native_request('md', expected_generation=self._generation) as api:
                        client._md_connected = True
                        client._notify({"type": "md_connected", "ok": True})
                        field = client._md_module.CThostFtdcReqUserLoginField()
                        field.BrokerID = client._cfg.broker_id
                        field.UserID = client._cfg.user_id
                        field.Password = client._cfg.password
                        api.ReqUserLogin(field, 1)
                except CtpRequestUnavailable:
                    return

            def OnFrontDisconnected(self, nReason):
                with client._order_ref_lock:
                    if self._generation != client._generation:
                        return
                    client._md_connected = False
                    client._md_logged_in = False
                    client._market_epoch += 1
                    client._notify({"type": "md_connected", "ok": False})
                logger.warning(f"[CTP Md] 行情前置断开 reason={nReason}")

            def OnRspUserLogin(self, pRspUserLogin, pRspInfo, nRequestID, bIsLast):
                if pRspInfo.ErrorID == 0:
                    with client._order_ref_lock:
                        if client._closing or client._md_api is None or self._generation != client._generation:
                            return
                        client._md_logged_in = True
                    client._subscribe_symbols(self._generation)
                else:
                    logger.error(f"[CTP Md] 行情登录失败: {pRspInfo.ErrorID} {pRspInfo.ErrorMsg}")

            def OnRtnDepthMarketData(self, pData):
                if self._generation != client._generation:
                    return
                tick = GoldTickData(
                    symbol=pData.InstrumentID,
                    exchange="SHFE",
                    datetime=datetime.now(),
                    last_price=pData.LastPrice if pData.LastPrice < 1e8 else 0,
                    last_volume=pData.Volume,
                    open_interest=pData.OpenInterest,
                )
                client._record_execution_quote(tick, getattr(pData, "TradingDay", ""),
                                               getattr(pData, "UpdateTime", ""), self._generation)
                client._on_tick(tick)

        return CtpMdSpi

    def _make_td_spi_class(self):
        """创建交易 SPI 类，基类取自 self._td_module"""
        client = self

        class CtpTraderSpi(client._td_module.CThostFtdcTraderSpi):
            def __init__(self):
                super().__init__()
                self._authenticated = False
                self._generation = client._generation

            def OnFrontConnected(self):
                with client._order_ref_lock:
                    if client._closing or self._generation != client._generation:
                        return
                    client._td_connected = True
                    client._notify({"type": "td_connected", "ok": True})
                logger.info("[CTP Trader] 交易前置连接成功")
                if client._cfg.needs_auth:
                    self._authenticate()
                else:
                    logger.info("[CTP Trader] 无需认证，直接登录")
                    self._login()

            def OnFrontDisconnected(self, nReason):
                with client._order_ref_lock:
                    if self._generation != client._generation:
                        return
                    client._td_connected = False
                    client._td_logged_in = False
                    client._order_query_error = "交易连接已断开"
                    client._order_done.set()
                    client._position_query_error = "交易连接已断开"
                    client._account_query_error = "交易连接已断开"
                    client._position_done.set()
                    client._account_done.set()
                    client._notify({"type": "td_connected", "ok": False})
                    client._interrupt_snapshot("交易连接已断开")
                logger.warning(f"[CTP Trader] 交易前置断开 reason={nReason}")

            def OnRspAuthenticate(self, pRspAuthenticate, pRspInfo, nRequestID, bIsLast):
                if client._closing or self._generation != client._generation:
                    return
                if pRspInfo.ErrorID == 0:
                    logger.info("[CTP Trader] 认证成功")
                    self._authenticated = True
                    self._login()
                else:
                    logger.warning(f"[CTP Trader] 认证失败 ({pRspInfo.ErrorID}:{pRspInfo.ErrorMsg}), 不登录")

            def OnRspUserLogin(self, pRspUserLogin, pRspInfo, nRequestID, bIsLast):
                if self._generation != client._generation:
                    return
                if pRspInfo.ErrorID == 0:
                    try:
                        next_ref = int(pRspUserLogin.MaxOrderRef or 0) + 1
                        trading_day = str(pRspUserLogin.TradingDay).strip()
                        if len(trading_day) != 8 or not trading_day.isdigit():
                            raise ValueError("invalid trading day")
                    except (AttributeError, TypeError, ValueError):
                        logger.error("[CTP Trader] 柜台委托编号无效，停止下单")
                        client._td_logged_in = False
                        return
                    with client._order_ref_lock:
                        if client._closing or self._generation != client._generation:
                            return
                        client._front_id = pRspUserLogin.FrontID
                        client._session_id = pRspUserLogin.SessionID
                        client._trading_day = trading_day
                        client._next_order_ref = max(client._next_order_ref, next_ref)
                        client._td_logged_in = True
                    logger.info(f"[CTP Trader] 交易登录成功 front_id={pRspUserLogin.FrontID} session_id={pRspUserLogin.SessionID}")
                else:
                    logger.error(f"[CTP Trader] 交易登录失败: {pRspInfo.ErrorID} {pRspInfo.ErrorMsg}")

            def OnRspOrderInsert(self, pInputOrder, pRspInfo, nRequestID, bIsLast):
                if self._generation != client._generation:
                    return
                ref = pInputOrder.OrderRef
                if pRspInfo.ErrorID != 0:
                    logger.warning(f"[CTP] 下单失败 ref={ref}: {pRspInfo.ErrorMsg}")
                    self._record_rejection(pInputOrder, pRspInfo)
                else:
                    logger.info(f"[CTP] 委托请求已响应，等待报单回报 ref={ref}")

            def OnErrRtnOrderInsert(self, pInputOrder, pRspInfo):
                if self._generation != client._generation:
                    return
                self._record_rejection(pInputOrder, pRspInfo)

            def _record_rejection(self, pInputOrder, pRspInfo):
                ref = pInputOrder.OrderRef
                event = {"type": "order_rejected", "ref": ref,
                         "error_code": pRspInfo.ErrorID, "error": pRspInfo.ErrorMsg}
                identity = client._request_context.get(str(ref))
                if identity is not None:
                    event.update(trading_day=identity[0], front_id=identity[1], session_id=identity[2])
                with client._order_ref_lock:
                    if self._generation == client._generation:
                        client._notify(event)

            def OnRtnOrder(self, pOrder):
                if self._generation != client._generation:
                    return
                ref = pOrder.OrderRef
                status = _ORDER_STATUS_MAP.get(pOrder.OrderStatus, "unknown")
                logger.info(f"[CTP] 订单状态 ref={ref} status={status} traded={pOrder.VolumeTraded}")
                event = _order_event(pOrder)
                with client._order_ref_lock:
                    if self._generation == client._generation:
                        client._notify(event)

            def OnRtnTrade(self, pTrade):
                if self._generation != client._generation:
                    return
                ref = pTrade.OrderRef
                logger.info(f"[CTP] 成交 ref={ref} {pTrade.InstrumentID} {pTrade.Direction} {pTrade.Volume}手 @{pTrade.Price}")
                event = _trade_event(pTrade)
                with client._order_ref_lock:
                    if self._generation == client._generation:
                        client._notify(event)

            def OnRspQryInvestorPosition(self, pPosition, pRspInfo, nRequestID, bIsLast):
                if self._generation != client._generation:
                    return
                if nRequestID != client._position_request_id:
                    return
                if pRspInfo and pRspInfo.ErrorID:
                    client._position_query_error = f"柜台查询持仓错误 {pRspInfo.ErrorID}"
                if pPosition:
                    direction = _POSITION_DIRECTIONS.get(pPosition.PosiDirection)
                    if direction is None:
                        client._position_query_error = "柜台返回无法识别的持仓方向"
                        if bIsLast:
                            client._position_done.set()
                        return
                    client._position_result.append({
                        "symbol": pPosition.InstrumentID,
                        "direction": direction,
                        "volume": pPosition.Position,
                        # 没有合约乘数时无法计算均价，不能把每手成本当作价格。
                        "avg_price": None,
                        "pnl": pPosition.PositionProfit,
                        "margin": pPosition.UseMargin,
                        "yd_volume": pPosition.YdPosition,
                        "position_date": getattr(pPosition, "PositionDate", None),
                        "hedge_flag": getattr(pPosition, "HedgeFlag", None),
                        "close_frozen": getattr(pPosition, "ShortFrozen" if direction == "long" else "LongFrozen", None),
                    })
                if bIsLast:
                    client._position_done.set()

            def OnRspQryTradingAccount(self, pAccount, pRspInfo, nRequestID, bIsLast):
                if self._generation != client._generation:
                    return
                if nRequestID != client._account_request_id:
                    return
                if pRspInfo and pRspInfo.ErrorID:
                    client._account_query_error = f"柜台查询资金错误 {pRspInfo.ErrorID}"
                if pAccount:
                    client._account_result = {
                        "balance": pAccount.Balance,
                        "available": pAccount.Available,
                        "margin": pAccount.CurrMargin,
                        "pnl": pAccount.PositionProfit,
                        "close_pnl": pAccount.CloseProfit,
                        "frozen_margin": pAccount.FrozenMargin,
                        "frozen_commission": pAccount.FrozenCommission,
                    }
                if bIsLast:
                    client._account_done.set()

            def OnRspQryOrder(self, pOrder, pRspInfo, nRequestID, bIsLast):
                if self._generation != client._generation:
                    return
                if client._collect_snapshot("order", pOrder, pRspInfo, nRequestID, bIsLast):
                    return
                if nRequestID != client._order_request_id:
                    return
                if pRspInfo and pRspInfo.ErrorID:
                    client._order_query_error = f"柜台查询错误 {pRspInfo.ErrorID}"
                if pOrder:
                    client._order_result.append({
                        "ref": pOrder.OrderRef,
                        "symbol": pOrder.InstrumentID,
                        "direction": "buy" if pOrder.Direction == _THOST_OPT_LONG else "sell",
                        "price": pOrder.LimitPrice,
                        "volume": pOrder.VolumeTotalOriginal,
                        "traded": pOrder.VolumeTraded,
                        "offset": getattr(pOrder, 'CombOffsetFlag', ''),
                        "front_id": getattr(pOrder, 'FrontID', None),
                        "session_id": getattr(pOrder, 'SessionID', None),
                        "trading_day": getattr(pOrder, 'TradingDay', None),
                        "status": _ORDER_STATUS_MAP.get(pOrder.OrderStatus, "unknown"),
                        "insert_time": f"{pOrder.InsertDate} {pOrder.InsertTime}",
                    })
                if bIsLast:
                    client._order_done.set()

            def OnRspQryTrade(self, pTrade, pRspInfo, nRequestID, bIsLast):
                if self._generation == client._generation:
                    client._collect_snapshot("trade", pTrade, pRspInfo, nRequestID, bIsLast)

            def OnRspQrySettlementInfo(self, pSettlementInfo, pRspInfo, nRequestID, bIsLast):
                if self._generation == client._generation:
                    client._collect_snapshot("settlement", pSettlementInfo, pRspInfo, nRequestID, bIsLast)

            def OnRspError(self, pRspInfo, nRequestID, bIsLast):
                if self._generation == client._generation and pRspInfo and pRspInfo.ErrorID:
                    client._collect_snapshot(None, None, pRspInfo, nRequestID, bIsLast)

            def _authenticate(self):
                try:
                    with client._native_request('td', expected_generation=self._generation) as api:
                        field = client._td_module.CThostFtdcReqAuthenticateField()
                        field.BrokerID = client._cfg.broker_id
                        field.UserID = client._cfg.user_id
                        field.AppID = client._cfg.app_id
                        field.AuthCode = client._cfg.auth_code
                        api.ReqAuthenticate(field, 1)
                except CtpRequestUnavailable:
                    return
                except Exception as e:
                    logger.warning(f"[CTP Trader] 认证失败 ({e}), 不登录")

            def _login(self):
                try:
                    with client._native_request('td', expected_generation=self._generation) as api:
                        field = client._td_module.CThostFtdcReqUserLoginField()
                        field.BrokerID = client._cfg.broker_id
                        field.UserID = client._cfg.user_id
                        field.Password = client._cfg.password
                        api.ReqUserLogin(field, 2)
                except CtpRequestUnavailable:
                    return

        return CtpTraderSpi

    # ── 主力合约检测 ──────────────────────────────────────────

    def get_main_contract(self) -> str:
        if not self._main_contract and self._open_interest_map:
            self._main_contract = max(self._open_interest_map, key=self._open_interest_map.get)
        return self._main_contract

    def _update_open_interest(self, symbol: str, oi: float):
        if oi > 0:
            old_main = self._main_contract
            self._open_interest_map[symbol] = oi
            new_main = max(self._open_interest_map, key=self._open_interest_map.get)
            if new_main != old_main and old_main:
                logger.info(f"[CTP] 主力合约切换: {old_main} → {new_main} (OI: {self._open_interest_map})")
            self._main_contract = new_main

    def _record_execution_quote(self, tick: GoldTickData, trading_day: str, update_time: str,
                                generation: int) -> None:
        if not is_gold_month_contract(tick.symbol) or not isfinite(tick.last_price) or tick.last_price <= 0:
            return
        try:
            changed = wall_time.fromisoformat(update_time)
        except (TypeError, ValueError):
            return
        now = datetime.now(_SHANGHAI_TIME)
        delta = (now.hour - changed.hour) * 3600 + (now.minute - changed.minute) * 60 + now.second - changed.second
        age = (delta + 43200) % 86400 - 43200
        if (not -1 <= age < _EXECUTION_QUOTE_SECONDS or not isinstance(trading_day, str)
                or not re.fullmatch(r"[0-9]{8}", trading_day)):
            return
        with self._order_ref_lock:
            if generation != self._generation or not self._md_logged_in or self._closing:
                return
            deadline = time.monotonic() + _EXECUTION_QUOTE_SECONDS - max(age, 0)
            self._execution_quotes[tick.symbol.casefold()] = ExecutionQuote(
                tick.symbol, tick.last_price, trading_day, deadline, (generation, self._market_epoch),
            )

    def get_execution_quote(self, symbol: str, trading_day: str) -> ExecutionQuote:
        with self._order_ref_lock:
            quote = self._execution_quotes.get(symbol.casefold())
        if quote is None:
            raise ExecutionQuoteUnavailable("没有可核验的月份合约报价")
        self.require_execution_quote(quote, symbol, quote.price, trading_day)
        return quote

    def require_execution_quote(self, quote: ExecutionQuote, symbol: str, price: float,
                                trading_day: str) -> None:
        with self._order_ref_lock:
            if (self._closing or not self._md_logged_in or quote.feed != (self._generation, self._market_epoch)
                    or quote.trading_day != trading_day or time.monotonic() >= quote.deadline
                    or quote.symbol.casefold() != symbol.casefold() or quote.price != price):
                raise ExecutionQuoteUnavailable("月份合约报价已失效，请重新生成委托")

    # ── 生命周期 ──────────────────────────────────────────────

    async def start(self):
        async with self._lifecycle_lock:
            if self._running:
                logger.warning("[CTP] 已在运行")
                return

            valid, msg = self._cfg.is_valid()
            if not valid:
                logger.warning(f"[CTP] {msg}")
                return

            self._closing = False
            self._running = True
            with self._order_ref_lock:
                self._generation += 1
            self._position_result = []
            self._account_result = {}
            self._order_result = []

            init_task = asyncio.create_task(asyncio.to_thread(self._init_sync))
            try:
                await asyncio.shield(init_task)
            except asyncio.CancelledError:
                self._closing = True
                self._running = False
                try:
                    await init_task
                finally:
                    await asyncio.to_thread(self._release_sync)
                raise
            except Exception:
                self._closing = True
                self._running = False
                await asyncio.to_thread(self._release_sync)
                raise

            if not self._closing:
                self._start_monitor()
                logger.info("[CTP] 初始化完成（后台线程连接中）")

    def _init_sync(self):
        """CTP API 同步初始化（在线程池中运行）"""
        from pathlib import Path
        flow_dir = str(Path(__file__).parent.parent.parent.parent.parent / "data" / "backend" / "gold" / "ctp_flow")
        os.makedirs(flow_dir, exist_ok=True)

        self._md_api = self._md_module.CThostFtdcMdApi.CreateFtdcMdApi(
            os.path.join(flow_dir, "md").encode("utf-8").decode("utf-8")
        )
        self._md_spi = self._MdSpiCls()
        self._md_api.RegisterSpi(self._md_spi)
        self._md_api.RegisterFront(self._cfg.md_address)
        self._md_api.Init()

        self._td_api = self._td_module.CThostFtdcTraderApi.CreateFtdcTraderApi(
            os.path.join(flow_dir, "td").encode("utf-8").decode("utf-8")
        )
        self._td_spi = self._TdSpiCls()
        self._td_api.RegisterSpi(self._td_spi)
        self._td_api.RegisterFront(self._cfg.td_address)
        self._td_api.SubscribePrivateTopic(self._td_module.THOST_TERT_RESTART)  # type: ignore
        self._td_api.SubscribePublicTopic(self._td_module.THOST_TERT_QUICK)   # type: ignore
        self._td_api.Init()

    async def stop(self):
        """关闭 CTP 连接"""
        self._closing = True
        stop_task = asyncio.create_task(self._stop_locked())
        try:
            await asyncio.shield(stop_task)
        except asyncio.CancelledError:
            await stop_task
            raise

    async def _stop_locked(self):
        async with self._lifecycle_lock:
            self._running = False
            self._md_connected = self._td_connected = False
            self._md_logged_in = self._td_logged_in = False
            self._order_query_error = "交易连接已关闭"
            self._position_query_error = "交易连接已关闭"
            self._account_query_error = "交易连接已关闭"
            self._order_done.set()
            self._position_done.set()
            self._account_done.set()
            self._interrupt_snapshot("交易连接已关闭")
            await asyncio.to_thread(self._release_sync)
            logger.info("[CTP] 已关闭")

    def _release_sync(self):
        # Wait for in-flight native requests; never hold the lock during Release,
        # which can itself wait for a callback needing this lock.
        with self._native_condition:
            while self._native_inflight:
                self._native_condition.wait()
            md_api, td_api = self._md_api, self._td_api
            self._md_api = self._td_api = None
            self._md_connected = self._td_connected = False
            self._md_logged_in = self._td_logged_in = False
        # openctp_tts 的 Release() 会 segfault，只置空引用。
        try:
            if self._cfg.mode != "openctp":
                try:
                    if md_api:
                        md_api.Release()
                finally:
                    if td_api:
                        td_api.Release()
        finally:
            with self._order_ref_lock:
                self._generation += 1

    @contextmanager
    def _native_request(self, kind: str, *, require_login: bool = False,
                        expected_session: tuple[str, int, int] = None, ref: int = None,
                        expected_generation: int = None):
        with self._native_condition:
            api = self._td_api if kind == 'td' else self._md_api
            if self._closing or api is None or (require_login and not self._td_logged_in):
                raise CtpRequestUnavailable("交易连接已关闭或未登录")
            if expected_generation is not None and expected_generation != self._generation:
                raise CtpRequestUnavailable("连接已更新")
            if expected_session is not None and (
                expected_session != (self._trading_day, self._front_id, self._session_id)
                or self._request_context.get(str(ref)) != expected_session
            ):
                raise CtpRequestUnavailable("交易会话已变化")
            self._native_inflight += 1
        try:
            yield api
        finally:
            with self._native_condition:
                self._native_inflight -= 1
                self._native_condition.notify_all()

    def _submit_query(self, method: str, field, request_id: int) -> int:
        with self._native_request('td', require_login=True) as api:
            request = getattr(api, method, None)
            if not callable(request):
                raise CtpQueryError("当前柜台 SDK 未提供该查询")
            self._next_query_at = time.monotonic() + _QUERY_INTERVAL_SECONDS
            try:
                return request(field, request_id)
            except NotImplementedError as exc:
                raise CtpQueryError("当前柜台 SDK 未实现该查询") from exc

    async def _dispatch_query(self, method: str, query, request_id: int) -> int:
        delay = self._next_query_at - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        return await asyncio.to_thread(self._submit_query, method, query, request_id)

    def _allocate_query_id(self) -> int:
        self._next_query_id += 1
        return self._next_query_id

    def _collect_snapshot(self, kind, row, info, request_id: int, last: bool) -> bool:
        """Copy the SDK row on its callback thread before handing it off."""
        pending = self._snapshot_query
        if pending is None or pending.request_id != request_id:
            return False
        if kind is not None and kind != pending.kind:
            return False
        error = f"柜台补查失败（{info.ErrorID}）" if info and info.ErrorID else None
        event = None
        if row is not None and error is None:
            try:
                event = _QUERY_ROW_BUILDERS[kind](row)
            except (AttributeError, TypeError, ValueError):
                error = "柜台补查返回了无法解析的回报"
        self._loop.call_soon_threadsafe(self._receive_snapshot, request_id, event, error, last)
        return True

    def _receive_snapshot(self, request_id: int, event: dict | None, error: str | None, last: bool):
        pending = self._snapshot_query
        if pending is None or pending.request_id != request_id or pending.future.done():
            return
        if event is not None:
            pending.rows.append(event)
        if last or error:
            pending.future.set_result((pending.rows, error))

    def _interrupt_snapshot(self, error: str):
        pending = self._snapshot_query
        if pending is not None:
            self._loop.call_soon_threadsafe(self._receive_snapshot, pending.request_id, None, error, True)

    def get_broker_query_session(self) -> BrokerSession:
        """Identify the broker session and trading day for grouped queries."""
        with self._native_request('td', require_login=True) as api:
            with self._order_ref_lock:
                identity = self._generation, self._front_id, self._session_id
            broker_day = str(api.GetTradingDay()).strip()
            with self._order_ref_lock:
                if (self._closing or not self._td_logged_in or
                        identity != (self._generation, self._front_id, self._session_id)):
                    raise CtpQueryError("补查期间交易会话已变化")
            return identity, broker_day

    def require_broker_session(self, broker_session: BrokerSession) -> None:
        try:
            current = self.get_broker_query_session()
        except CtpQueryError as exc:
            raise BrokerSessionChanged("柜台会话已变化，请重新核验风控") from exc
        if current != broker_session:
            raise BrokerSessionChanged("柜台会话已变化，请重新核验风控")

    def _snapshot_session(self, trading_day: str) -> tuple:
        identity, broker_day = self.get_broker_query_session()
        if trading_day != broker_day:
            raise CtpQueryError("柜台只支持补查当前交易日")
        return identity

    async def query_execution_snapshot(self, trading_day: str) -> list[dict]:
        """Fetch the current session's full order and trade responses."""
        async with self._order_query_lock:
            session = await asyncio.to_thread(self._snapshot_session, trading_day)
            orders = await self._fetch_snapshot_rows("order", "Order")
            if await asyncio.to_thread(self._snapshot_session, trading_day) != session:
                raise CtpQueryError("补查期间交易会话已变化")
            trades = await self._fetch_snapshot_rows("trade", "Trade")
            if await asyncio.to_thread(self._snapshot_session, trading_day) != session:
                raise CtpQueryError("补查期间交易会话已变化")
            events = orders + trades
            if any(event["trading_day"] != trading_day for event in events):
                raise CtpQueryError("柜台补查返回了不同交易日的回报")
            return events

    async def query_settlement_statement(self, trading_day: str) -> dict | None:
        """Check a past daily broker statement and return its receipt only."""
        async with self._order_query_lock:
            session = await asyncio.to_thread(self.get_broker_query_session)
            broker_day = session[1]
            try:
                if len(trading_day) != 8 or len(broker_day) != 8:
                    raise ValueError
                requested = datetime.strptime(trading_day, "%Y%m%d").date()
                current = datetime.strptime(broker_day, "%Y%m%d").date()
            except ValueError as exc:
                raise CtpQueryError("无法确认结算单查询的交易日期") from exc
            if requested >= current:
                raise CtpQueryError("只支持核验柜台当前交易日之前的日结算单")
            fragments = await self._fetch_snapshot_rows("settlement", "SettlementInfo", trading_day=trading_day)
            if await asyncio.to_thread(self.get_broker_query_session) != session:
                raise CtpQueryError("查询期间柜台交易日或会话发生变化")
            try:
                return settlement_receipt(fragments, trading_day, self._cfg.broker_id, self._cfg.user_id)
            except ValueError as exc:
                raise CtpQueryError(str(exc)) from exc

    async def _fetch_snapshot_rows(self, kind: str, sdk_suffix: str, *, trading_day: str | None = None) -> list[dict]:
        field_factory = getattr(self._td_module, f"CThostFtdcQry{sdk_suffix}Field", None)
        if not callable(field_factory):
            raise CtpQueryError("当前柜台 SDK 未提供该查询")
        query = field_factory()
        query.BrokerID = self._cfg.broker_id
        query.InvestorID = self._cfg.user_id
        if trading_day is not None:
            query.TradingDay = trading_day
        pending = _SnapshotQuery(self._allocate_query_id(), kind, self._loop.create_future())
        self._snapshot_query = pending
        try:
            result = await self._dispatch_query(f"ReqQry{sdk_suffix}", query, pending.request_id)
            if result != 0:
                raise CtpQueryError(f"柜台未接受补查请求（{result}）")
            rows, error = await asyncio.wait_for(pending.future, _QUERY_TIMEOUT_SECONDS)
            if error:
                raise CtpQueryError(error)
            return rows
        except TimeoutError as exc:
            raise CtpQueryError("柜台补查超时，响应不完整") from exc
        finally:
            self._snapshot_query = None

    # ── 下单 ───────────────────────────────────────────────────

    def reserve_order(self) -> tuple[str, int, int, int] | None:
        if self._closing:
            return None
        with self._order_ref_lock:
            if self._closing or not self._td_logged_in or not self._trading_day or not self._front_id or not self._session_id:
                return None
            ref = self._next_order_ref
            self._next_order_ref += 1
            identity = self._trading_day, self._front_id, self._session_id
            self._request_context[str(ref)] = identity
            return *identity, ref

    def send_order(self, symbol: str, direction: SignalDirection,
                   price: float, volume: int,
                   order_ref: int, *, broker_session: BrokerSession, quote: ExecutionQuote | None = None,
                   close_offset: str | None = None) -> int:
        if symbol.strip().casefold() == "au0":
            raise ExecutionQuoteUnavailable("AU0 必须先解析为带有效报价的月份合约")
        if self._closing or not self._td_logged_in:
            raise BrokerSessionChanged("柜台会话已变化，请重新核验风控")
        ref = order_ref
        (generation, front_id, session_id), trading_day = broker_session
        expected_session = trading_day, front_id, session_id

        field = self._td_module.CThostFtdcInputOrderField()
        field.BrokerID = self._cfg.broker_id
        field.InvestorID = self._cfg.user_id
        field.InstrumentID = symbol
        field.LimitPrice = price
        field.VolumeTotalOriginal = volume
        field.OrderRef = str(ref)
        field.UserID = self._cfg.user_id

        if direction in (SignalDirection.LONG, SignalDirection.SHORT):
            field.CombOffsetFlag = _THOST_F_OPEN
        elif close_offset in set(CloseOffset):
            field.CombOffsetFlag = close_offset
        else:
            raise ExecutionQuoteUnavailable("平仓委托缺少经核验的平今或平昨标志")

        if direction in (SignalDirection.LONG, SignalDirection.CLOSE_SHORT):
            field.Direction = _THOST_OPT_LONG
        else:
            field.Direction = _THOST_OPT_SHORT

        field.OrderPriceType = "2"  # 限价
        field.CombHedgeFlag = "1"  # 投机
        field.ContingentCondition = "1"  # 立即
        field.ForceCloseReason = "0"
        field.IsAutoSuspend = 0
        field.TimeCondition = "3"  # 当日有效
        field.VolumeCondition = "1"
        field.MinVolume = 1

        try:
            with self._native_request('td', require_login=True, expected_session=expected_session, ref=ref,
                                      expected_generation=generation) as api:
                self.require_broker_session(broker_session)
                if quote is not None:
                    self.require_execution_quote(quote, symbol, price, trading_day)
                result = api.ReqOrderInsert(field, ref)
                with self._order_ref_lock:
                    if (self._closing or not self._td_logged_in or expected_session !=
                            (self._trading_day, self._front_id, self._session_id)
                            or generation != self._generation):
                        raise RuntimeError("交易会话变化，委托结果未知")
        except CtpRequestUnavailable as exc:
            raise BrokerSessionChanged("柜台会话已变化，请重新核验风控") from exc
        if result == 0:
            logger.info(f"[CTP] 委托请求已提交: {symbol} {direction.value} {volume}手 @{price} ref={ref}")
        else:
            logger.error(f"[CTP] 下单失败: result={result}")

        return ref if result == 0 else -1

    def cancel_order(self, symbol: str, order_ref: int,
                     front_id: int = 0, session_id: int = 0) -> int:
        field = self._td_module.CThostFtdcInputOrderActionField()
        field.BrokerID = self._cfg.broker_id
        field.InvestorID = self._cfg.user_id
        field.InstrumentID = symbol
        field.OrderRef = str(order_ref)
        field.FrontID = front_id or self._front_id
        field.SessionID = session_id or self._session_id
        field.ActionFlag = "0"  # 删除
        try:
            with self._native_request('td', require_login=True) as api:
                result = api.ReqOrderAction(field, 1)
                with self._order_ref_lock:
                    if self._closing or not self._td_logged_in:
                        raise RuntimeError("交易会话变化，撤单结果未知")
                return result
        except CtpRequestUnavailable:
            return -1

    # ── 查询 ───────────────────────────────────────────────────

    async def query_positions(self, symbol: str = "") -> list[dict]:
        if self._closing or not self._td_logged_in:
            raise CtpQueryError("交易柜台未登录")
        async with self._order_query_lock:
            if self._closing or not self._td_logged_in:
                raise CtpQueryError("交易柜台未登录")
            self._position_result = []
            self._position_query_error = None
            self._position_done.clear()
            self._position_request_id = self._allocate_query_id()
            field = self._td_module.CThostFtdcQryInvestorPositionField()
            field.BrokerID = self._cfg.broker_id
            field.InvestorID = self._cfg.user_id
            if symbol:
                field.InstrumentID = symbol
            result = await self._dispatch_query('ReqQryInvestorPosition', field, self._position_request_id)
            if result != 0:
                raise CtpQueryError(f"柜台未接受持仓查询: {result}")
            if not await asyncio.to_thread(self._position_done.wait, 5.0):
                raise CtpQueryError("查询持仓超时")
            if self._position_query_error:
                raise CtpQueryError(self._position_query_error)
            return list(self._position_result)

    async def query_account(self) -> dict:
        if self._closing or not self._td_logged_in:
            raise CtpQueryError("交易柜台未登录")
        async with self._order_query_lock:
            if self._closing or not self._td_logged_in:
                raise CtpQueryError("交易柜台未登录")
            self._account_result = {}
            self._account_query_error = None
            self._account_done.clear()
            self._account_request_id = self._allocate_query_id()
            field = self._td_module.CThostFtdcQryTradingAccountField()
            field.BrokerID = self._cfg.broker_id
            field.InvestorID = self._cfg.user_id
            result = await self._dispatch_query('ReqQryTradingAccount', field, self._account_request_id)
            if result != 0:
                raise CtpQueryError(f"柜台未接受资金查询: {result}")
            if not await asyncio.to_thread(self._account_done.wait, 5.0):
                raise CtpQueryError("查询资金超时")
            if self._account_query_error:
                raise CtpQueryError(self._account_query_error)
            if not self._account_result:
                raise CtpQueryError("柜台未返回资金账户")
            return dict(self._account_result)

    async def query_orders(self, symbol: str = "") -> list[dict]:
        async with self._order_query_lock:
            if self._closing or not self._td_logged_in:
                raise CtpQueryError("交易柜台未登录")
            self._order_result = []
            self._order_query_error = None
            self._order_done.clear()
            self._order_request_id = self._allocate_query_id()
            field = self._td_module.CThostFtdcQryOrderField()
            field.BrokerID = self._cfg.broker_id
            field.InvestorID = self._cfg.user_id
            if symbol:
                field.InstrumentID = symbol
            result = await self._dispatch_query('ReqQryOrder', field, self._order_request_id)
            if result != 0:
                raise CtpQueryError(f"柜台未接受委托查询: {result}")
            done = await asyncio.to_thread(self._order_done.wait, 5.0)
            if not done:
                raise CtpQueryError("查询委托超时")
            if self._order_query_error:
                raise CtpQueryError(self._order_query_error)
            return list(self._order_result)

    # ── 状态 ───────────────────────────────────────────────────

    def get_status(self) -> dict:
        return {
            "running": self._running,
            "md_connected": self._md_connected and not self._closing,
            "td_connected": self._td_connected and not self._closing,
            "md_logged_in": self._md_logged_in and not self._closing,
            "td_logged_in": self._td_logged_in and not self._closing,
            "trading_day": self._trading_day if self._td_logged_in and not self._closing else None,
            "symbols": self._cfg.symbols,
            "main_contract": self.get_main_contract(),
            "open_interest": dict(self._open_interest_map),
        }

    # ── 内部 ───────────────────────────────────────────────────

    def _on_tick(self, tick: GoldTickData):
        self._update_open_interest(tick.symbol, tick.open_interest)
        try:
            self.tick_queue.put_nowait(tick)
        except asyncio.QueueFull:
            pass
        if self.on_tick_callback:
            try:
                self.on_tick_callback(tick)
            except Exception as e:
                logger.debug(f"[CTP] tick callback error: {e}")

    def _notify(self, msg: dict):
        if self.event_callback:
            self._loop.call_soon_threadsafe(self.event_callback, msg)
        else:
            logger.debug(f"[CTP] event (no callback): {msg.get('type')}")

    def _subscribe_symbols(self, generation: int):
        try:
            with self._native_request('md', expected_generation=generation) as api:
                ret = api.SubscribeMarketData(self._cfg.symbols)
        except CtpRequestUnavailable:
            return
        logger.info(f"[CTP] 订阅行情: {self._cfg.symbols} ret={ret}")

    def _start_monitor(self):
        def _monitor():
            while self._running:
                time.sleep(30)
                if not self._md_connected and self._running:
                    logger.warning("[CTP] 行情断开，等待自动重连...")
                if not self._td_connected and self._running:
                    logger.warning("[CTP] 交易断开，等待自动重连...")
        t = threading.Thread(target=_monitor, daemon=True, name="ctp-monitor")
        t.start()
