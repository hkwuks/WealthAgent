"""
实盘执行器 — 信号 → 风控 → TradingAdapter 下单 → 成交跟踪

流程:
  GoldSignal → RiskCheck → OrderManager.create_from_signal
    → TradingAdapter.send_order → 等待回报 → OrderManager.fill
"""
import time
from typing import Optional

from backend.core.execution_event_journal import ExecutionOrderConflict
from backend.gold.core.models import (
    GoldSignal, GoldOrder, GoldTrade, OrderStatus,
)
from backend.gold.risk.order_manager import OrderManager
from backend.gold.trading.connectors.base import (
    BrokerSession, BrokerSessionChanged, ExecutionQuote, ExecutionQuoteUnavailable, TradingAdapter,
)
from backend.gold.trading.execution.sim_account import InternalSimAccount
from loguru import logger


class LiveExecutor:
    """实盘执行器"""

    def __init__(self, adapter: TradingAdapter,
                 order_manager: OrderManager,
                 sim_account: InternalSimAccount = None):
        self.adapter = adapter
        self.om = order_manager
        self.sim = sim_account or InternalSimAccount()

    def execute(self, signal: GoldSignal, market_price: float = 0, *, broker_session: BrokerSession,
                order_revision: int, quote: ExecutionQuote | None = None) -> dict:
        """
        执行信号

        1. 创建订单
        2. 发送到交易后端（CTP / QMT）
        3. 运行内部模拟
        4. 返回执行结果

        Args:
            signal: 已通过风控的信号
            market_price: 当前市场价（用于内部模拟）
            broker_session: 提供风控持仓与资金的柜台会话
            order_revision: 风控读取的本柜台账户委托版本

        Returns:
            执行结果 dict
        """
        order = self.om.create_from_signal(signal)

        if order.status == OrderStatus.REJECTED:
            return {"order": order.model_dump(), "executed": False, "reason": "风控拒绝"}

        # 发送到交易后端
        order.status = OrderStatus.PENDING
        local_order = order.model_dump(mode="json")
        if signal.close_offset is not None:
            local_order["close_offset"] = signal.close_offset.value
        try:
            ref = self.adapter.send_order(
                symbol=signal.symbol,
                direction=signal.direction,
                price=signal.price,
                volume=signal.volume,
                local_order=local_order,
                broker_session=broker_session,
                order_revision=order_revision,
                quote=quote,
            )
        except (BrokerSessionChanged, ExecutionOrderConflict, ExecutionQuoteUnavailable) as exc:
            order.status = OrderStatus.REJECTED
            return {"order": order.model_dump(), "executed": False, "reason": str(exc), "ctp_status": "failed"}
        except Exception:
            return {
                "order": order.model_dump(), "executed": False,
                "reason": "委托结果未知，请先核对柜台，避免重复下单",
                "ctp_ref": None, "ctp_status": "unknown", "sim_trade": None,
            }

        executed = ref > 0
        ctp_status = "sent" if executed else "failed"
        if not executed:
            order.status = OrderStatus.REJECTED

        # 内部模拟
        sim_trade = None

        return {
            "order": order.model_dump(),
            "executed": executed,
            "reason": None if executed else "交易接口未接受委托，请检查连接和交易时段",
            "ctp_ref": ref,
            "ctp_status": ctp_status,
            "sim_trade": sim_trade.model_dump() if sim_trade else None,
        }
