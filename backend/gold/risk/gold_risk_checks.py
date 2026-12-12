"""黄金领域风控检查；状态由统一风控上下文提供。"""
from __future__ import annotations

from datetime import date
from typing import Optional

from backend.core import RiskCheck, RiskContext, RiskVerdict, RiskLevel, Signal, Direction
from math import isfinite

try:
    from backend.gold.data.storage import GoldDataStore
    from backend.gold.core.config import GoldSettings
except ImportError:
    GoldDataStore = None
    GoldSettings = None


def _no_opening(signal):
    return signal is None or signal.direction in (Direction.CLOSE_LONG, Direction.CLOSE_SHORT)


class GoldDrawdownCheck(RiskCheck):
    """根据历史权益峰值计算回撤。"""
    name = "gold_drawdown"

    def __init__(self, drawdown_limit: float = 0.15,
                 data_store: Optional["GoldDataStore"] = None,
                 config: Optional["GoldSettings"] = None):
        self._limit = drawdown_limit
        self._store = data_store
        self._config = config or (GoldSettings() if GoldSettings else None)

    def check(self, ctx: RiskContext, signal: Signal | None = None) -> RiskVerdict:
        if _no_opening(signal):
            return RiskVerdict(passed=True, check_name=self.name)
        initial = ctx.extra.get("initial_capital", self._config.backtest_capital if self._config else ctx.portfolio_value)
        current = ctx.portfolio_value
        if current <= 0 or initial <= 0:
            return RiskVerdict(passed=False, level=RiskLevel.REJECT, reason="权益或初始资金无效", check_name=self.name)
        peak = max(ctx.peak_value, initial)
        drawdown = (peak - current) / peak
        if drawdown > self._limit:
            return RiskVerdict(passed=False, level=RiskLevel.REJECT,
                               reason=f"回撤 {drawdown:.1%} > 限值 {self._limit:.0%}",
                               check_name=self.name)
        return RiskVerdict(passed=True, check_name=self.name)


class GoldDailyLossCheck(RiskCheck):
    """依据上下文中的当日盈亏限制新开仓。"""
    name = "gold_daily_loss"

    def __init__(self, max_loss_pct: float = 0.03,
                 capital: float = 1_000_000,
                 data_store: Optional["GoldDataStore"] = None,
                 config: Optional["GoldSettings"] = None):
        self._max_loss = max_loss_pct * capital
        self._max_loss_pct = max_loss_pct
        self._store = data_store
        self._config = config or (GoldSettings() if GoldSettings else None)
        if self._config:
            self._max_loss = self._config.max_daily_loss_pct * self._config.backtest_capital

    def check(self, ctx: RiskContext, signal: Signal | None = None) -> RiskVerdict:
        if _no_opening(signal):
            return RiskVerdict(passed=True, check_name=self.name)
        total_pnl = ctx.extra.get("daily_pnl", 0.0)
        limit = self._max_loss_pct * ctx.extra["initial_capital"] if "initial_capital" in ctx.extra else self._max_loss
        if total_pnl < -limit:
            return RiskVerdict(passed=False, level=RiskLevel.REJECT,
                               reason=f"日内亏损 ¥{abs(total_pnl):.0f} > 限值 ¥{limit:.0f}",
                               check_name=self.name)
        return RiskVerdict(passed=True, check_name=self.name)


class GoldConsecutiveLossCheck(RiskCheck):
    """连续亏损熔断 — 跟踪连亏次数

    独特模式：有状态 RiskCheck，外部通过 ctx.extra 传入连亏次数。
    """
    name = "gold_consecutive_loss"

    def __init__(self, max_losses: int = 5):
        self._max = max_losses
        self._consecutive: int = 0

    def check(self, ctx: RiskContext, signal: Signal | None = None) -> RiskVerdict:
        if _no_opening(signal):
            return RiskVerdict(passed=True, check_name=self.name)
        consecutive = ctx.extra.get("consecutive_losses", self._consecutive)
        if consecutive >= self._max:
            return RiskVerdict(passed=False, level=RiskLevel.REJECT,
                               reason=f"连续 {consecutive} 笔亏损, 触发熔断 {self._max}",
                               check_name=self.name)
        return RiskVerdict(passed=True, check_name=self.name)

    def record_result(self, pnl: float):
        if pnl < 0:
            self._consecutive += 1
        else:
            self._consecutive = 0


class GoldVarCheck(RiskCheck):
    """VaR(95%) 检查 — 15% 年化波动假设"""
    name = "gold_var_95"

    def __init__(self, var_limit: float = 0.10):
        self._limit = var_limit

    def check(self, ctx: RiskContext, signal: Signal | None = None) -> RiskVerdict:
        if _no_opening(signal):
            return RiskVerdict(passed=True, check_name=self.name)
        import math
        daily_vol = 0.15 / math.sqrt(252)
        var_95 = 1.645 * daily_vol * ctx.portfolio_value
        var_pct = var_95 / (ctx.extra.get("initial_capital", ctx.portfolio_value) or 1)
        if var_pct > self._limit:
            return RiskVerdict(passed=False, level=RiskLevel.REJECT,
                               reason=f"VaR(95%)={var_pct:.1%} > 限值 {self._limit:.0%}",
                               check_name=self.name)
        return RiskVerdict(passed=True, check_name=self.name)


class AtrVolatilityCheck(RiskCheck):
    """ATR 波动率检查 — 黄金期货特有

    ATR / 价格 > 10% 拒绝，> 5% 警告。
    独特模式：通过 ctx.extra 传入 ATR 值，完全由外部数据驱动。
    """
    name = "atr_volatility"

    def __init__(self, reject_ratio: float = 0.10, warn_ratio: float = 0.05):
        self._reject = reject_ratio
        self._warn = warn_ratio

    def check(self, ctx: RiskContext, signal: Signal | None = None) -> RiskVerdict:
        if _no_opening(signal):
            return RiskVerdict(passed=True, check_name=self.name)
        atr = ctx.extra.get("atr_value")
        price = ctx.extra.get("current_price")
        if atr is None or not price:
            return RiskVerdict(passed=True, check_name=self.name)
        ratio = atr / price
        if ratio > self._reject:
            return RiskVerdict(passed=False, level=RiskLevel.REJECT,
                               reason=f"ATR/Price={ratio:.1%} > 拒绝阈值 {self._reject:.0%}",
                               check_name=self.name)
        if ratio > self._warn:
            return RiskVerdict(passed=True, level=RiskLevel.WARNING,
                               reason=f"ATR/Price={ratio:.1%} 接近警告阈值 {self._warn:.0%}",
                               check_name=self.name)
        return RiskVerdict(passed=True, check_name=self.name)


class GoldPositionLimitCheck(RiskCheck):
    """持仓限制 — 同品种手数上限 + 保证金占比

    期货特有：需要保证金比例和手数计算。
    """
    name = "gold_position_limit"

    def __init__(self, max_lots: int = 10, max_margin_ratio: float = 0.3):
        self._max_lots = max_lots
        self._max_margin = max_margin_ratio

    def check(self, ctx: RiskContext, signal: Signal | None = None) -> RiskVerdict:
        if signal is None:
            return RiskVerdict(passed=True, check_name=self.name)
        if signal.direction in (Direction.CLOSE_LONG, Direction.CLOSE_SHORT):
            return RiskVerdict(passed=True, check_name=self.name)
        if signal.direction not in (Direction.LONG, Direction.SHORT):
            return RiskVerdict(passed=False, level=RiskLevel.REJECT, reason="未知开仓方向", check_name=self.name)
        if any(not isinstance(v, (int, float)) or not isfinite(v) or v <= 0 for v in (signal.price, signal.volume)):
            return RiskVerdict(passed=False, level=RiskLevel.REJECT, reason="开仓价格或数量无效", check_name=self.name)
        positions = ctx.extra.get("positions", [])
        # 同品种手数
        prefix = signal.symbol.rstrip("0123456789").casefold()
        same = [p for p in positions
                if p.get("symbol", "").rstrip("0123456789").casefold() == prefix]
        account = ctx.extra.get("account", {})
        pending = [order for order in account.get("pending_open_orders", [])
                   if order["symbol"].rstrip("0123456789").casefold() == prefix]
        total = sum(p.get("volume", 0) for p in same) + sum(order["volume"] for order in pending)
        projected = total + signal.volume
        if projected > self._max_lots:
            return RiskVerdict(passed=False, level=RiskLevel.REJECT,
                               reason=f"{prefix} 预计持仓 {projected} 手 > 上限 {self._max_lots}",
                               check_name=self.name)
        # 保证金占比
        margin = account.get("margin")
        balance = account.get("balance")
        frozen_margin = account.get("frozen_margin", 0)
        multiplier = ctx.extra.get("multiplier")
        rate = ctx.extra.get("margin_rate")
        values = (margin, balance, multiplier, rate, signal.price, signal.volume, frozen_margin)
        if any(not isinstance(v, (int, float)) or not isfinite(v) for v in values) or balance <= 0 or multiplier <= 0 or rate <= 0 or signal.price <= 0 or signal.volume <= 0 or min(margin, frozen_margin) < 0:
            return RiskVerdict(passed=False, level=RiskLevel.REJECT, reason="缺少有效持仓或保证金数据", check_name=self.name)
        visible = sum(o["volume"] * o["price"] for o in pending if o["broker_reported"])
        local = sum(o["volume"] * o["price"] for o in pending if not o["broker_reported"])
        reserved = max(frozen_margin, visible * multiplier * rate) + local * multiplier * rate
        margin_ratio = (margin + reserved + signal.price * signal.volume * multiplier * rate) / balance
        if margin_ratio > self._max_margin:
            return RiskVerdict(passed=False, level=RiskLevel.REJECT,
                               reason=f"保证金占比 {margin_ratio:.0%} > {self._max_margin:.0%}",
                               check_name=self.name)
        return RiskVerdict(passed=True, check_name=self.name)
