"""回测引擎 — BacktestEngine + ExecutionEngine + CostModel + SlippageModel"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime, time
from math import isfinite
from typing import TYPE_CHECKING, Any, Callable, Iterable
from zoneinfo import ZoneInfo

from .signal import Direction, Order, OrderStatus, Fill, Position, Signal
from .strategy import Strategy, StrategyContext
from .event import Event, EventType, EventBus
from .data import FundCashDistribution, FundNavPoint

if TYPE_CHECKING:
    from .event import EventBus, EventType
    from .data import Bar
    from .strategy import Strategy, StrategyContext
    from .config import BacktestConfig


def _valid_position_order(signal: Signal, position: Position | None, volume: float) -> bool:
    if not isfinite(volume) or volume <= 0:
        return False
    if signal.direction in (Direction.LONG, Direction.SHORT):
        return position is None or position.direction == signal.direction
    if signal.direction in (Direction.CLOSE_LONG, Direction.CLOSE_SHORT):
        expected = Direction.LONG if signal.direction == Direction.CLOSE_LONG else Direction.SHORT
        return position is not None and position.direction == expected and volume <= position.volume
    return False


def futures_target_signals(symbol: str, current: float, target: float, price: float,
                           strategy: str, sequence: int) -> list[Signal]:
    """Translate an observed position and target into minimal futures orders."""
    signals = []
    if current and (target * current <= 0 or abs(target) < abs(current)):
        volume = abs(current) if target * current <= 0 else abs(current) - abs(target)
        direction = Direction.CLOSE_LONG if current > 0 else Direction.CLOSE_SHORT
        signals.append(Signal(id=f"{sequence}_close", strategy=strategy, symbol=symbol,
                              direction=direction, price=price, volume=volume))
    if target and (target * current <= 0 or abs(target) > abs(current)):
        volume = abs(target) if target * current <= 0 else abs(target) - abs(current)
        direction = Direction.LONG if target > 0 else Direction.SHORT
        signals.append(Signal(id=f"{sequence}_open", strategy=strategy, symbol=symbol,
                              direction=direction, price=price, volume=volume))
    return signals


def futures_risk_verdicts(execution, risk_pipeline, risk_ctx, signal):
    risk_ctx.extra.update(execution.risk_snapshot())
    risk_ctx.portfolio_value = execution.portfolio_value
    risk_ctx.peak_value = max(risk_ctx.peak_value, risk_ctx.portfolio_value)
    risk_ctx.extra["daily_pnl"] = risk_ctx.portfolio_value - risk_ctx.extra["day_start_equity"]
    consecutive = 0
    for trade in reversed(execution.get_net_closed_trades()):
        if trade["net_pnl"] >= 0:
            break
        consecutive += 1
    risk_ctx.extra["consecutive_losses"] = consecutive
    risk_ctx.daily_signal_count += 1
    return risk_pipeline.run_signal(signal, risk_ctx)


# ═══════════════════════════════════════════
# 滑点模型
# ═══════════════════════════════════════════

class SlippageModel(ABC):
    @abstractmethod
    def apply(self, signal: Signal, bar: Bar) -> tuple[float, float]:
        """返回 (成交价, 滑点成本)"""
        ...


class NoSlippage(SlippageModel):
    def apply(self, signal: Signal, bar: Bar) -> tuple[float, float]:
        return bar.close, 0.0


class PercentageSlippage(SlippageModel):
    def __init__(self, pct: float = 0.001):
        self.pct = pct

    def apply(self, signal: Signal, bar: Bar) -> tuple[float, float]:
        if signal.direction in (Direction.LONG, Direction.CLOSE_SHORT):
            price = bar.close * (1 + self.pct)
        else:
            price = bar.close * (1 - self.pct)
        return price, abs(price - bar.close)


# ═══════════════════════════════════════════
# 成本模型
# ═══════════════════════════════════════════

class CostModel(ABC):
    @abstractmethod
    def calc(self, signal: Signal, fill: Fill) -> float:
        """返回交易成本"""
        ...


class NoCost(CostModel):
    def calc(self, signal: Signal, fill: Fill) -> float:
        return 0.0


# ═══════════════════════════════════════════
# 执行引擎
# ═══════════════════════════════════════════

class ExecutionEngine(ABC):
    """执行引擎 — 订单生命周期管理 + 持仓追踪"""

    @abstractmethod
    def submit(self, signal: Signal) -> Order: ...
    @abstractmethod
    def cancel(self, order_id: str) -> bool: ...
    @abstractmethod
    def get_order(self, order_id: str) -> Order | None: ...
    @abstractmethod
    def get_position(self, symbol: str) -> Position | None: ...
    @abstractmethod
    def positions(self) -> list[Position]: ...
    @abstractmethod
    def on_bar(self, bar: Bar) -> list[Fill]:
        """处理待成交订单，返回本根 bar 产生的成交"""
        ...


class SimExecutionEngine(ExecutionEngine):
    """回测执行引擎 — bar close 成交 + 滑点模型"""

    def __init__(self, slippage: SlippageModel | None = None,
                 fill_ratio: float = 1.0):
        if not 0 < fill_ratio <= 1:
            raise ValueError("成交比例必须大于 0 且不超过 1")
        self._slippage = slippage or NoSlippage()
        self._fill_ratio = fill_ratio
        self._orders: dict[str, Order] = {}
        self._pending: dict[str, Signal] = {}
        self._positions: dict[str, Position] = {}
        self._fills: list[Fill] = []
        self._capital = 0.0
        self._current_prices: dict[str, float] = {}
        self._cost_model = None

    def set_capital(self, capital: float):
        self._capital = capital

    def set_cost_model(self, cost_model):
        self._cost_model = cost_model

    def deduct_cost(self, cost: float):
        self._capital -= cost

    @property
    def portfolio_value(self) -> float:
        return self._capital + sum(
            (1 if pos.direction == Direction.LONG else -1) * pos.volume
            * self._current_prices.get(symbol, pos.avg_price)
            for symbol, pos in self._positions.items()
        )

    def submit(self, signal: Signal) -> Order:
        oid = f"o_{signal.id}"
        order = Order(
            id=oid, signal_id=signal.id, symbol=signal.symbol,
            direction=signal.direction, price=signal.price,
            volume=signal.volume, status=OrderStatus.ACCEPTED,
        )
        self._orders[oid] = order
        self._pending[oid] = signal
        return order

    def cancel(self, order_id: str) -> bool:
        if order_id in self._pending:
            self._orders[order_id].status = OrderStatus.CANCELLED
            del self._pending[order_id]
            return True
        return False

    def get_order(self, order_id: str) -> Order | None:
        return self._orders.get(order_id)

    def get_position(self, symbol: str) -> Position | None:
        return self._positions.get(symbol)

    def positions(self) -> list[Position]:
        return list(self._positions.values())

    def on_bar(self, bar: Bar) -> list[Fill]:
        self._current_prices[bar.symbol] = bar.close
        fills: list[Fill] = []
        for oid, signal in list(self._pending.items()):
            if signal.symbol != bar.symbol:
                continue
            if signal.created_at is not None and bar.datetime <= signal.created_at:
                continue
            order = self._orders[oid]
            outstanding = order.volume - order.filled_volume
            if not _valid_position_order(signal, self._positions.get(signal.symbol), outstanding):
                order.status = OrderStatus.REJECTED
                del self._pending[oid]
                continue
            vol = outstanding * self._fill_ratio
            if outstanding - vol < 0.01:
                vol = outstanding
            if vol <= 0:
                order.status = OrderStatus.REJECTED
                del self._pending[oid]
                continue

            price, slippage = self._slippage.apply(signal, bar)
            fee = (self._cost_model.calc(signal, Fill(order_id=oid, price=round(price, 4), volume=vol))
                   if self._cost_model and signal.direction == Direction.LONG else 0)
            if signal.direction == Direction.LONG and round(price, 4) * vol + fee > self._capital + 1e-9:
                order.status = OrderStatus.REJECTED
                del self._pending[oid]
                continue
            slippage *= vol / signal.volume
            fill = Fill(
                order_id=oid, price=round(price, 4), volume=vol,
                slippage=round(slippage, 4),
            )
            order.filled_volume = round(order.filled_volume + vol, 10)
            order.status = OrderStatus.FILLED if order.filled_volume >= order.volume else OrderStatus.PARTIAL
            fills.append(fill)
            self._fills.append(fill)

            # Cash and marked positions use the same fill price.
            cash_flow = fill.price * fill.volume
            self._capital += -cash_flow if signal.direction in (Direction.LONG, Direction.CLOSE_SHORT) else cash_flow
            self._apply_fill(signal, fill)
            if order.status == OrderStatus.FILLED:
                del self._pending[oid]

        return fills

    def _apply_fill(self, signal: Signal, fill: Fill):
        pos = self._positions.get(signal.symbol)
        direction = signal.direction

        # 平仓方向 → 减少对应持仓
        if direction in (Direction.CLOSE_LONG, Direction.CLOSE_SHORT):
            close_dir = Direction.LONG if direction == Direction.CLOSE_LONG else Direction.SHORT
            if pos and pos.direction == close_dir and pos.volume > 0:
                pnl = (fill.price - pos.avg_price) * fill.volume
                pos.realized_pnl += pnl if direction == Direction.CLOSE_LONG else -pnl
                pos.volume -= fill.volume
                if pos.volume <= 0:
                    self._positions.pop(signal.symbol, None)
            return

        # 开仓方向
        if direction in (Direction.LONG, Direction.SHORT):
            if pos is None:
                self._positions[signal.symbol] = Position(
                    symbol=signal.symbol, direction=direction,
                    volume=fill.volume, avg_price=fill.price,
                )
            else:
                # 加仓
                total = pos.avg_price * pos.volume + fill.price * fill.volume
                pos.volume += fill.volume
                pos.avg_price = total / pos.volume


@dataclass(frozen=True)
class FundLot:
    confirmed_date: str | None
    volume: float
    price: float


def slice_fund_lots(lots: list[FundLot], offset: float, volume: float) -> list[FundLot]:
    """Take a share range in confirmation order, skipping already reserved shares."""
    selected = []
    for lot in lots:
        skipped = min(offset, lot.volume)
        offset -= skipped
        quantity = min(volume, lot.volume - skipped)
        if quantity > 1e-9:
            selected.append(FundLot(lot.confirmed_date, quantity, lot.price))
        volume -= quantity
        if volume <= 1e-9:
            break
    return selected


@dataclass(frozen=True)
class PricedFundOrder:
    pricing_date: str
    confirm_session: int
    arrival_session: int
    price: float
    volume: float
    fee: float
    partial: bool

    @property
    def amount(self) -> float:
        return self.price * self.volume


class T1ExecutionEngine(ExecutionEngine):
    """T+1 确认执行引擎（基金）— 持仓成本平均 + 持有天数跟踪 + 交易日志 + 权益追踪"""
    handles_cost = True

    def __init__(self, confirmation_delay: int = 1,
                 confirmation_delays: dict[str, dict[str, int]] | None = None,
                 cost_model: CostModel | None = None):
        self._cost_model = cost_model
        self._delay = confirmation_delay
        self._confirmation_delays = confirmation_delays or {}
        self._orders: dict[str, Order] = {}
        self._pending: dict[str, tuple[Signal, int, str | None]] = {}  # signal -> matching bars waited + submit date
        self._positions: dict[str, Position] = {}
        self._all_fills: list[Fill] = []
        self._entry_bars: dict[str, int] = {}  # compatibility for trade logs
        self._entry_dates: dict[str, Any] = {}
        self._trade_log: list[dict] = []
        self._bar_index: int = 0
        self._capital: float = 0.0
        self._current_date: Any = None
        self._current_prices: dict[str, float] = {}
        self._session_numbers: dict[str, int] = {}
        self._redemption_receivables: dict[int, float] = {}
        self._priced: dict[str, PricedFundOrder] = {}
        self._fund_lots: dict[str, list[FundLot]] = {}
        self._distribution_actions: list[tuple[str, int, FundCashDistribution]] = []
        self._distribution_entitlements: dict[str, float] = {}
        self._unpaid_dividends: dict[str, float] = {}
        self.dividend_log: list[dict] = []
        self.fund_distributions: list[FundCashDistribution] = []

    def set_capital(self, capital: float):
        self._capital = capital

    def set_cost_model(self, cost_model):
        self._cost_model = cost_model

    def deduct_cost(self, cost: float):
        """从可用资金中扣除交易成本（申购/赎回/管理费）"""
        self._capital -= cost

    @property
    def available_cash(self) -> float:
        reserved = sum(priced.amount + priced.fee for oid, priced in self._priced.items()
                       if self._pending[oid][0].direction in (Direction.LONG, Direction.SHORT))
        return max(0.0, self._capital - reserved)

    def projected_portfolio(self) -> dict:
        prices = self._current_prices
        cash = self.available_cash
        positions = {p.symbol: p.volume * prices.get(p.symbol, p.avg_price) for p in self._positions.values()}
        for oid, (signal, _, _) in self._pending.items():
            priced = self._priced.get(oid)
            mark = prices.get(signal.symbol, signal.price)
            if signal.direction == Direction.LONG:
                value = priced.volume * mark if priced else signal.extra.get("cash_budget", mark * signal.volume)
                positions[signal.symbol] = positions.get(signal.symbol, 0.0) + value
                if priced is None:
                    cash -= value
            elif priced and signal.direction == Direction.CLOSE_LONG:
                positions[signal.symbol] = positions.get(signal.symbol, 0.0) - priced.volume * mark
        return {"total_value": self.portfolio_value, "cash": cash, "prices": prices, "positions": positions}

    @property
    def portfolio_value(self) -> float:
        """总权益包括待到账赎回资金，只有可用现金可以买入。"""
        total = self._capital + sum(self._redemption_receivables.values()) + sum(self._unpaid_dividends.values())
        for sym, pos in self._positions.items():
            price = self._current_prices.get(sym, pos.avg_price)
            total += pos.volume * price
        for oid, priced in self._priced.items():
            signal = self._pending[oid][0]
            mark = self._current_prices.get(signal.symbol, priced.price)
            if signal.direction in (Direction.CLOSE_LONG, Direction.CLOSE_SHORT):
                total += (priced.price - mark) * priced.volume - priced.fee
            else:
                total += (mark - priced.price) * priced.volume - priced.fee
        return total

    def submit(self, signal: Signal) -> Order:
        oid = f"o_{signal.id}"
        order = Order(id=oid, signal_id=signal.id, symbol=signal.symbol,
                      direction=signal.direction, price=signal.price,
                      volume=signal.volume, status=OrderStatus.ACCEPTED)
        self._orders[oid] = order
        self._pending[oid] = (signal, 0, signal.extra.get("submit_date"))
        return order

    def cancel(self, order_id: str) -> bool:
        if order_id in self._pending and order_id not in self._priced:
            self._orders[order_id].status = OrderStatus.CANCELLED
            del self._pending[order_id]
            return True
        return False

    def get_order(self, order_id: str) -> Order | None:
        return self._orders.get(order_id)

    def get_position(self, symbol: str) -> Position | None:
        return self._positions.get(symbol)

    def positions(self) -> list[Position]:
        return list(self._positions.values())

    def get_holding_days(self, fund_code: str) -> int:
        """返回指定基金当前持仓的自然日持有期，用于赎回费率计算。"""
        entry_date = self._entry_dates.get(fund_code)
        if entry_date is None or self._current_date is None:
            return 0
        return max((self._current_date - entry_date).days, 0)

    def get_trade_log(self) -> list[dict]:
        """返回详细交易日志"""
        return list(self._trade_log)

    def set_fund_distributions(self, events: Iterable[FundCashDistribution]) -> None:
        self.fund_distributions = list(dict.fromkeys(events))
        actions = []
        for event in self.fund_distributions:
            actions.extend(((event.record_date, 0, event), (event.ex_date, 1, event)))
            if event.payment_date:
                actions.append((event.payment_date, 2, event))
        self._distribution_actions = sorted(actions, key=lambda item: (item[0], item[1], item[2].key))

    def _eligible_fund_shares(self, symbol: str) -> float:
        position = self._positions.get(symbol)
        shares = position.volume if position and position.direction == Direction.LONG else 0.0
        # These orders were priced before the rights date, even if confirmation is pending.
        for oid, priced in self._priced.items():
            signal = self._pending[oid][0]
            if signal.symbol == symbol:
                if signal.direction == Direction.LONG:
                    shares += priced.volume
                elif signal.direction == Direction.CLOSE_LONG:
                    shares -= priced.volume
        return max(0.0, shares)

    def _advance_distributions(self, previous: str, today: str) -> None:
        for stamp, action, event in self._distribution_actions:
            if stamp > today:
                break
            if stamp <= previous:
                continue
            key = event.key
            if action == 0:
                amount = round(self._eligible_fund_shares(event.symbol) * event.per_share, 2)
                if amount:
                    self._distribution_entitlements[key] = amount
            elif action == 1:
                amount = self._distribution_entitlements.pop(key, 0.0)
                if amount:
                    self._unpaid_dividends[key] = amount
                    self.dividend_log.append({
                        "symbol": event.symbol, "date": event.ex_date, "payment_date": event.payment_date,
                        "amount": amount,
                    })
            else:
                self._capital += self._unpaid_dividends.pop(key, 0.0)

    def advance_session(self, bar_date: str) -> int:
        if bar_date not in self._session_numbers:
            session_number = len(self._session_numbers)
            previous = next(reversed(self._session_numbers), "")
            self._advance_distributions(previous, bar_date)
            self._session_numbers[bar_date] = session_number
            self._capital += self._redemption_receivables.pop(session_number, 0.0)
        return self._session_numbers[bar_date]

    def mark_bar(self, bar: Bar) -> tuple[str, float, str, int]:
        sym = getattr(bar, "symbol", getattr(bar, "fund_code", ""))
        price = getattr(bar, "close", getattr(bar, "nav", 0))
        bar_date = str(getattr(bar, "date", getattr(bar, "datetime", "")))
        session_number = self.advance_session(bar_date)
        current_date = getattr(bar, "date", None)
        if current_date is not None:
            self._current_date = current_date
        if isfinite(price) and price > 0:
            self._current_prices[sym] = price
        return sym, price, bar_date, session_number

    def _price_order(self, oid: str, signal: Signal, price: float, stamp: str, session: int) -> PricedFundOrder | None:
        closing = signal.direction in (Direction.CLOSE_LONG, Direction.CLOSE_SHORT)
        if not closing and signal.direction not in (Direction.LONG, Direction.SHORT):
            return None
        timing = self._confirmation_delays.get(signal.symbol, {})
        confirm_key = "redemption_confirm_days" if closing else "subscription_confirm_days"
        # Product delays count from the effective application day. The generic delay
        # counts from signal submission, one observed session before pricing.
        due = session + timing.get(confirm_key, max(self._delay - 1, 0))
        arrival = max(due, session + timing.get("cash_arrival_days", 0)) if closing else due
        fee = 0.0
        signal.extra["pricing_date"] = stamp
        if closing:
            position = self._positions.get(signal.symbol)
            direction = Direction.LONG if signal.direction == Direction.CLOSE_LONG else Direction.SHORT
            if position is None or position.direction != direction:
                return None
            reserved = sum(priced.volume for key, priced in self._priced.items()
                           if self._pending[key][0].symbol == signal.symbol
                           and self._pending[key][0].direction == signal.direction)
            volume = min(signal.volume, position.volume - reserved)
            if volume > 0:
                pricing_date = date.fromisoformat(stamp[:10])
                lots = slice_fund_lots(self._lots_for(position), reserved, volume)
                redemption_lots = [{
                    "volume": lot.volume,
                    "confirmed_date": lot.confirmed_date,
                    "holding_days": max(0, (pricing_date - date.fromisoformat(lot.confirmed_date)).days)
                    if lot.confirmed_date else 0,
                } for lot in lots]
                signal.extra["redemption_lots"] = redemption_lots
                signal.extra["holding_days"] = min((lot["holding_days"] for lot in redemption_lots), default=0)
            if self._cost_model and volume > 0:
                fee = self._cost_model.calc(signal, Fill(order_id=oid, price=price, volume=volume))
            partial = volume + 1e-9 < signal.volume
        else:
            budget = signal.extra.get("cash_budget")
            available = self.available_cash
            limit = min(available, budget) if budget is not None else available
            volume = limit / price if budget is not None else min(signal.volume, limit / price)
            if self._cost_model and volume > 0:
                for _ in range(8):
                    fee = self._cost_model.calc(signal, Fill(order_id=oid, price=price, volume=volume))
                    total = volume * price + fee
                    if total <= limit + 1e-9:
                        break
                    volume *= limit / total
                if volume * price + fee > limit + 1e-9:
                    return None
            partial = limit + 1e-9 < budget if budget is not None else volume + 1e-9 < signal.volume
        if not isfinite(volume) or volume <= 1e-9:
            return None
        return PricedFundOrder(stamp, due, arrival, price, volume, fee, partial)

    def _confirm(self, oid: str, priced: PricedFundOrder) -> Fill | None:
        signal, _, _ = self._pending.pop(oid)
        del self._priced[oid]
        order = self._orders[oid]
        fill = Fill(order_id=oid, price=priced.price, volume=priced.volume, commission=priced.fee)
        previous_trades = len(self._trade_log)
        if not self._apply_fill(signal, fill, priced):
            order.status = OrderStatus.REJECTED
            return None
        if len(self._trade_log) > previous_trades:
            self._trade_log[-1].update(
                fee=priced.fee, pricing_date=priced.pricing_date,
                date=self._current_date.isoformat() if self._current_date else priced.pricing_date,
            )
            if "redemption_lots" in signal.extra:
                self._trade_log[-1]["redemption_lots"] = signal.extra["redemption_lots"]
        order.filled_volume = priced.volume
        order.status = OrderStatus.PARTIAL if priced.partial else OrderStatus.FILLED
        self._all_fills.append(fill)
        return fill

    def on_bar(self, bar: Bar) -> list[Fill]:
        sym, price, stamp, session = self.mark_bar(bar)
        fills = []
        for oid, priced in list(self._priced.items()):
            if priced.confirm_session <= session:
                fill = self._confirm(oid, priced)
                if fill:
                    fills.append(fill)
        if isfinite(price) and price > 0:
            for oid, (signal, waited, submit_date) in list(self._pending.items()):
                if oid in self._priced or sym != signal.symbol:
                    continue
                if submit_date is None:
                    self._pending[oid] = (signal, waited, stamp)
                    continue
                if stamp <= submit_date:
                    continue
                priced = self._price_order(oid, signal, price, stamp, session)
                if priced is None:
                    self._orders[oid].status = OrderStatus.REJECTED
                    del self._pending[oid]
                    continue
                self._priced[oid] = priced
                if priced.confirm_session <= session:
                    fill = self._confirm(oid, priced)
                    if fill:
                        fills.append(fill)
        self._bar_index += 1
        return fills

    def _lots_for(self, position: Position) -> list[FundLot]:
        return self._fund_lots.get(position.symbol) or [FundLot(None, position.volume, position.avg_price)]

    def _apply_fill(self, signal: Signal, fill: Fill, priced: PricedFundOrder) -> bool:
        fill_price = fill.price
        pos = self._positions.get(signal.symbol)

        # 平仓方向
        if signal.direction in (Direction.CLOSE_LONG, Direction.CLOSE_SHORT):
            close_dir = Direction.LONG if signal.direction == Direction.CLOSE_LONG else Direction.SHORT
            if pos and pos.direction == close_dir and pos.volume > 0:
                proceeds = fill_price * fill.volume
                net_proceeds = proceeds - fill.commission
                if priced.arrival_session < len(self._session_numbers):
                    self._capital += net_proceeds
                else:
                    pending = self._redemption_receivables.get(priced.arrival_session, 0.0)
                    self._redemption_receivables[priced.arrival_session] = pending + net_proceeds
                lots = self._lots_for(pos)
                redeemed = slice_fund_lots(lots, 0, fill.volume)
                remaining = slice_fund_lots(lots, fill.volume, pos.volume - fill.volume)
                realized = proceeds - sum(lot.price * lot.volume for lot in redeemed)
                pos.realized_pnl += realized if signal.direction == Direction.CLOSE_LONG else -realized
                pos.volume = sum(lot.volume for lot in remaining)
                if remaining:
                    self._fund_lots[signal.symbol] = remaining
                    pos.avg_price = sum(lot.volume * lot.price for lot in remaining) / pos.volume
                    if remaining[0].confirmed_date:
                        self._entry_dates[signal.symbol] = date.fromisoformat(remaining[0].confirmed_date)
                self._trade_log.append({
                    "action": "sell", "symbol": signal.symbol,
                    "bar": self._bar_index, "price": fill_price,
                    "volume": fill.volume, "holding_bars": signal.extra.get("holding_days", 0),
                })
                if not remaining:
                    self._positions.pop(signal.symbol, None)
                    self._entry_bars.pop(signal.symbol, None)
                    self._entry_dates.pop(signal.symbol, None)
                    self._fund_lots.pop(signal.symbol, None)
                return True
            return False

        # 开仓方向
        if signal.direction in (Direction.LONG, Direction.SHORT):
            # 买入 → 减少可用资金
            investment = fill_price * fill.volume + fill.commission
            if investment > self._capital + 1e-9:
                return False
            self._capital -= investment
            confirmed_date = self._current_date.isoformat() if self._current_date else priced.pricing_date[:10]
            lots = self._lots_for(pos) if pos else []
            self._fund_lots[signal.symbol] = [*lots, FundLot(confirmed_date, fill.volume, fill_price)]
            if pos is None:
                self._positions[signal.symbol] = Position(
                    symbol=signal.symbol, direction=signal.direction,
                    volume=fill.volume, avg_price=fill_price,
                )
                self._entry_bars[signal.symbol] = self._bar_index
                self._entry_dates[signal.symbol] = date.fromisoformat(confirmed_date)
                self._trade_log.append({
                    "action": "buy", "symbol": signal.symbol,
                    "bar": self._bar_index, "price": fill_price,
                    "volume": fill.volume,
                })
            else:
                # 成本平均法（多次买入合并）
                total = pos.avg_price * pos.volume + fill_price * fill.volume
                pos.volume += fill.volume
                pos.avg_price = total / pos.volume
                self._trade_log.append({
                    "action": "add", "symbol": signal.symbol,
                    "bar": self._bar_index, "price": fill_price,
                    "volume": fill.volume,
                })

        return True


class FuturesExecutionEngine(ExecutionEngine):
    """期货执行引擎 — 保证金计算 + 平今区分 + ATR动态滑点 + 延迟成交 + 部分成交

    统一处理黄金期货的保证金和成交。
    滑点嵌入成交价，手续费留给 cost_model。
    """

    def __init__(self, multiplier: int = 1000, margin_rate: float = 0.08,
                 fill_ratio: float = 1.0, execution_delay: int = 0,
                 close_today_commission: float = 0.0,
                 slippage_per_lot: float = 20.0,
                 dynamic_slippage: bool = True,
                 slippage_atr_ratio: float = 0.5):
        if not 0 < fill_ratio <= 1:
            raise ValueError("成交比例必须大于 0 且不超过 1")
        self._multiplier = multiplier
        self._margin_rate = margin_rate
        self._fill_ratio = fill_ratio
        self._execution_delay = execution_delay
        self._close_today_commission = close_today_commission
        self._fixed_slippage = slippage_per_lot
        self._dynamic_slippage = dynamic_slippage
        self._slippage_atr_ratio = slippage_atr_ratio

        self._orders: dict[str, Order] = {}
        self._pending: list[dict] = []  # [{remaining, signal, order_id}]
        self._positions: dict[str, Position] = {}
        self._fills: list[Fill] = []
        self._capital: float = 0.0       # 可用资金（不含保证金）
        self._cost_model = None
        self._bar_index: int = 0
        self._open_bars: dict[str, int] = {}   # symbol -> bar_index opened
        self._open_lots: dict[str, list[list]] = {}
        self._current_prices: dict[str, float] = {}
        self._current_atr: float = 0.0
        self._trades: list[dict] = []
        self._settled_fills: set[int] = set()
        self._fill_ids: set[int] = set()
        self.blocked: list[dict] = []
        self.execution_warnings: set[str] = set()

    def set_capital(self, capital: float):
        self._capital = capital

    def set_cost_model(self, cost_model):
        self._cost_model = cost_model

    @property
    def available_cash(self):
        return self._capital

    def set_atr(self, atr: float):
        self._current_atr = atr

    def deduct_cost(self, cost: float):
        """从可用资金中扣除交易成本（BacktestEngine 在 cost_model.calc() 后调用）"""
        self._capital -= cost

    def settle_fill_cost(self, fill: Fill, cost: float):
        if id(fill) in self._settled_fills or not isfinite(cost) or cost < 0:
            raise ValueError("成交费用无效或已经结算")
        if id(fill) not in self._fill_ids:
            raise ValueError("成交不属于当前执行器")
        fill.commission = cost
        self._capital -= cost
        self._settled_fills.add(id(fill))

    def submit(self, signal: Signal) -> Order:
        oid = f"o_{signal.id}"
        order = Order(id=oid, signal_id=signal.id, symbol=signal.symbol,
                      direction=signal.direction, price=signal.price,
                      volume=signal.volume, status=OrderStatus.ACCEPTED)
        self._orders[oid] = order
        self._pending.append({
            "remaining": self._execution_delay,
            "signal": signal, "order_id": oid,
        })
        return order

    def cancel(self, order_id: str) -> bool:
        for i, entry in enumerate(self._pending):
            if entry["order_id"] == order_id:
                self._orders[order_id].status = OrderStatus.CANCELLED
                self._pending.pop(i)
                return True
        return False

    def get_order(self, order_id: str) -> Order | None:
        return self._orders.get(order_id)

    def has_pending(self, symbol):
        return any(entry["signal"].symbol == symbol for entry in self._pending)

    def get_position(self, symbol: str) -> Position | None:
        return self._positions.get(symbol)

    def positions(self) -> list[Position]:
        return list(self._positions.values())

    def get_trades(self) -> list[dict]:
        return list(self._trades)

    def risk_snapshot(self) -> dict:
        positions = [{"symbol": p.symbol, "volume": p.volume} for p in self.positions()]
        margin = sum(self.position_metrics(p.symbol)[0] for p in self.positions())
        for entry in self._pending:
            signal = entry["signal"]
            if signal.direction not in (Direction.LONG, Direction.SHORT):
                continue
            order = self._orders[entry["order_id"]]
            volume = order.volume - order.filled_volume
            positions.append({"symbol": signal.symbol, "volume": volume})
            price = signal.price
            if not isinstance(price, (int, float)) or not isfinite(price) or price <= 0:
                price = float("inf")
            price = max(price, self._current_prices.get(signal.symbol, 0))
            margin += price * self._multiplier * self._margin_rate * volume
        return {"positions": positions, "account": {"margin": margin, "balance": self.portfolio_value},
                "multiplier": self._multiplier, "margin_rate": self._margin_rate}

    def get_net_closed_trades(self) -> list[dict]:
        if len(self._trades) != len(self._fills) or any(id(fill) not in self._settled_fills for fill in self._fills):
            raise ValueError("成交费用尚未完整结算")
        inventory = {}
        closed = []
        for trade, fill in zip(self._trades, self._fills):
            symbol = trade["symbol"]
            volume, fees = inventory.get(symbol, (0.0, 0.0))
            if trade["type"] == "open":
                inventory[symbol] = (volume + fill.volume, fees + fill.commission)
            else:
                if volume < fill.volume - 1e-9:
                    raise ValueError("平仓数量超过已核对持仓")
                allocated = fees * fill.volume / volume
                remaining = volume - fill.volume
                inventory[symbol] = (remaining, fees - allocated) if remaining > 1e-9 else (0.0, 0.0)
                closed.append({**trade, "commission": fill.commission,
                               "entry_commission": allocated,
                               "net_pnl": trade["pnl"] - fill.commission - allocated})
        return closed

    def position_metrics(self, symbol):
        pos = self._positions[symbol]
        price = self._current_prices.get(symbol, pos.avg_price)
        margin = pos.avg_price * self._multiplier * pos.volume * self._margin_rate
        direction = 1 if pos.direction == Direction.LONG else -1
        return margin, direction * (price - pos.avg_price) * self._multiplier * pos.volume

    @property
    def portfolio_value(self) -> float:
        """总权益 = 可用资金 + 保证金总额 + 未实现盈亏"""
        return self._capital + sum(sum(self.position_metrics(symbol)) for symbol in self._positions)

    def _calc_slippage_per_lot(self) -> float:
        """单手滑点成本（元/手）"""
        if self._dynamic_slippage and self._current_atr > 0:
            return self._slippage_atr_ratio * self._current_atr * self._multiplier
        return self._fixed_slippage

    @staticmethod
    def _trading_day(bar):
        supplied = getattr(bar, "extra", {}).get("trading_day")
        if supplied is not None:
            supplied = date.fromisoformat(supplied) if isinstance(supplied, str) else supplied
            if type(supplied) is not date:
                raise ValueError("期货交易日必须是日期")
            return supplied
        stamp = getattr(bar, "datetime", None)
        if isinstance(stamp, datetime) and stamp.tzinfo is not None:
            stamp = stamp.astimezone(ZoneInfo("Asia/Shanghai"))
        timeframe = getattr(bar, "timeframe", "")
        if isinstance(stamp, datetime) and (timeframe in ("d", "1d", "day") or
                                            time(8, 45) <= stamp.time() <= time(15, 30)):
            return stamp.date()
        raise ValueError("期货行情缺少交易所交易日，夜盘必须提供 trading_day")

    @staticmethod
    def market_available(bar: Bar) -> bool:
        volume = getattr(bar, "volume", None)
        status = getattr(bar, "extra", {}).get("tradestatus")
        return status != 0 and isinstance(volume, (int, float)) and isfinite(volume) and volume > 0

    def mark_bar(self, bar: Bar) -> bool:
        status = getattr(bar, "extra", {}).get("tradestatus")
        if status is None:
            self.execution_warnings.add("交易状态未提供")
        if status not in (None, 0, 1):
            raise ValueError("期货交易状态无效")
        if not self.market_available(bar):
            if status != 0:
                self.execution_warnings.add("成交量缺失或为零，未模拟成交")
            return False
        if not isinstance(bar.close, (int, float)) or not isfinite(bar.close) or bar.close <= 0:
            raise ValueError("期货收盘价无效")
        self._current_prices[bar.symbol] = bar.close
        return True

    def on_bar(self, bar: Bar) -> list[Fill]:
        tradeable = self.mark_bar(bar)
        import random

        fills: list[Fill] = []
        remaining: list[dict] = []
        if not tradeable:
            for entry in self._pending:
                if entry["signal"].symbol == bar.symbol:
                    self.blocked.append({"order_id": entry["order_id"], "reason": "suspended_or_no_volume"})
                    self.execution_warnings.add("未成交委托按跨行情柱保留，实际有效期需核验")
            self._bar_index += 1
            return fills
        available_volume = int(bar.volume)
        self.execution_warnings.add("总成交量只作为粗略上限，无法证明盘口可成交")
        limits = getattr(bar, "extra", {})
        upper, lower = limits.get("limit_up"), limits.get("limit_down")
        if upper is None or lower is None:
            self.execution_warnings.add("涨跌停价格未提供，无法核验价格边界")
        for edge in (upper, lower):
            if edge is not None and (not isinstance(edge, (int, float)) or not isfinite(edge) or edge <= 0):
                raise ValueError("期货涨跌停价格无效")
        if upper is not None and lower is not None and lower >= upper:
            raise ValueError("期货涨跌停价格顺序无效")

        for entry in self._pending:
            if entry["signal"].symbol != bar.symbol:
                remaining.append(entry)
                continue
            if entry["remaining"] > 0:
                entry["remaining"] -= 1
                remaining.append(entry)
                continue

            signal = entry["signal"]
            oid = entry["order_id"]
            order = self._orders[oid]
            outstanding = order.volume - order.filled_volume
            if not _valid_position_order(signal, self._positions.get(signal.symbol), outstanding):
                waiting_for_close = signal.direction in (Direction.LONG, Direction.SHORT) and any(
                    pending["signal"].symbol == signal.symbol and pending["signal"].direction in
                    (Direction.CLOSE_LONG, Direction.CLOSE_SHORT) for pending in remaining)
                if waiting_for_close:
                    self.blocked.append({"order_id": oid, "reason": "waiting_for_close"})
                    remaining.append(entry)
                    continue
                order.status = OrderStatus.REJECTED
                continue

            # 部分成交
            effective_vol = min(outstanding, available_volume)
            if effective_vol < 1:
                self.blocked.append({"order_id": oid, "reason": "bar_volume_exhausted"})
                self.execution_warnings.add("未成交委托按跨行情柱保留，实际有效期需核验")
                remaining.append(entry)
                continue
            if self._fill_ratio < 1.0:
                if random.random() > self._fill_ratio:
                    effective_vol = min(effective_vol, max(1, int(outstanding * random.uniform(0.1, 0.9))))

            if effective_vol < 0.5:
                order.status = OrderStatus.REJECTED
                continue

            trading_day = self._trading_day(bar)

            # 滑点计算 + 成交价
            slip_per_lot = self._calc_slippage_per_lot()
            slip_total = slip_per_lot * effective_vol
            slip_price_adj = slip_total / (self._multiplier * effective_vol) if effective_vol > 0 else 0

            if signal.direction in (Direction.LONG, Direction.CLOSE_SHORT):
                fill_price = bar.close + slip_price_adj
            else:
                fill_price = bar.close - slip_price_adj
            buying = signal.direction in (Direction.LONG, Direction.CLOSE_SHORT)
            if ((upper is not None and (fill_price > upper or buying and bar.close >= upper)) or
                    (lower is not None and (fill_price < lower or not buying and bar.close <= lower))):
                self.blocked.append({"order_id": oid, "reason": "price_limit"})
                self.execution_warnings.add("未成交委托按跨行情柱保留，实际有效期需核验")
                remaining.append(entry)
                continue

            # 开仓：检查保证金 + 滑点成本
            if signal.direction in (Direction.LONG, Direction.SHORT):
                notional = fill_price * self._multiplier * effective_vol
                margin = notional * self._margin_rate
                fee = (self._cost_model.calc(signal, Fill(order_id=oid, price=round(fill_price, 4), volume=effective_vol))
                       if self._cost_model else 0)
                # ponytail: 预估总成本 = 保证金 + 滑点，手续费之后由 deduct_cost 补充扣除
                if margin + slip_total + fee > self._capital:
                    order.status = OrderStatus.REJECTED
                    continue

                self._capital -= margin  # 占用保证金

                pos = self._positions.get(signal.symbol)
                if pos:
                    total = pos.avg_price * pos.volume + fill_price * effective_vol
                    pos.volume += effective_vol
                    pos.avg_price = total / pos.volume
                else:
                    self._positions[signal.symbol] = Position(
                        symbol=signal.symbol, direction=signal.direction,
                        volume=effective_vol, avg_price=fill_price,
                    )
                self._open_bars.setdefault(signal.symbol, self._bar_index)
                self._open_lots.setdefault(signal.symbol, []).append([trading_day, effective_vol])

                self._trades.append({
                    "type": "open", "symbol": signal.symbol,
                    "price": fill_price, "volume": effective_vol,
                    "slippage": round(slip_total, 2),
                    "bar": self._bar_index,
                })

            # 平仓：释放保证金 + 计算盈亏
            else:
                pos = self._positions.get(signal.symbol)
                if not pos or pos.volume < 0.5:
                    order.status = OrderStatus.REJECTED
                    continue

                effective_vol = min(effective_vol, pos.volume)
                remaining_volume = effective_vol
                today_volume = 0.0
                lots = self._open_lots[signal.symbol]
                # A logical close is split into older and same-day lots in FIFO order.
                while remaining_volume > 1e-9:
                    lot_day, lot_volume = lots[0]
                    matched = min(remaining_volume, lot_volume)
                    today_volume += matched if lot_day == trading_day else 0
                    remaining_volume -= matched
                    lots[0][1] -= matched
                    if lots[0][1] <= 1e-9:
                        lots.pop(0)
                is_close_today = today_volume == effective_vol
                signal.extra["is_close_today"] = is_close_today
                signal.extra["close_today_volume"] = today_volume
                open_bar = self._open_bars.get(signal.symbol, self._bar_index)

                # PnL = (平仓价 - 开仓价) × 乘数 × 手数
                if pos.direction == Direction.LONG:
                    pnl = (fill_price - pos.avg_price) * self._multiplier * effective_vol
                else:
                    pnl = (pos.avg_price - fill_price) * self._multiplier * effective_vol

                # Release the margin reserved at entry; price changes already flow through PnL.
                margin_released = pos.avg_price * self._multiplier * effective_vol * self._margin_rate
                self._capital += margin_released + pnl

                # 减去持仓
                pos.volume -= effective_vol
                if pos.volume <= 0:
                    self._positions.pop(signal.symbol, None)
                    self._open_bars.pop(signal.symbol, None)
                    self._open_lots.pop(signal.symbol, None)

                self._trades.append({
                    "type": "close", "symbol": signal.symbol,
                    "price": fill_price, "volume": effective_vol,
                    "pnl": round(pnl, 2),
                    "slippage": round(slip_total, 2),
                    "is_close_today": is_close_today,
                    "close_today_volume": today_volume,
                    "holding_bars": self._bar_index - open_bar,
                    "bar": self._bar_index,
                })

            fill = Fill(order_id=oid, price=round(fill_price, 4),
                        volume=effective_vol, slippage=round(slip_total, 4))
            order.filled_volume += effective_vol
            order.status = OrderStatus.FILLED if order.filled_volume >= order.volume else OrderStatus.PARTIAL
            if order.status == OrderStatus.PARTIAL:
                self.execution_warnings.add("未成交委托按跨行情柱保留，实际有效期需核验")
                remaining.append(entry)
            fills.append(fill)
            self._fills.append(fill)
            self._fill_ids.add(id(fill))
            available_volume -= effective_vol

        self._pending = remaining
        self._bar_index += 1
        return fills


# ═══════════════════════════════════════════
# 回测引擎
# ═══════════════════════════════════════════

@dataclass
class BacktestReport:
    """回测报告（Phase 1 简易版）"""
    total_return: float = 0.0
    total_trades: int = 0
    final_equity: float = 0.0
    equity_curve: list[dict] = field(default_factory=list)
    trades: list[dict] = field(default_factory=list)


class BacktestEngine:
    """回测引擎内核 — EventBus 驱动的事件循环"""

    def __init__(self, config: BacktestConfig):
        self.config = config
        self._event_bus: EventBus | None = None
        self._strategy: Strategy | None = None
        self._data: Any = None  # DataFeed — Phase 1 先接受 list[Bar]
        self._execution: ExecutionEngine | None = None
        self._cost_model: CostModel | None = None
        self._risk: Any = None  # RiskPipeline — Phase 1 暂不严格依赖

    def set_event_bus(self, bus: EventBus):
        self._event_bus = bus

    def set_strategy(self, strategy: Strategy):
        self._strategy = strategy

    def set_data(self, data: Any):
        self._data = data

    def set_executor(self, execution: ExecutionEngine):
        self._execution = execution

    def set_cost_model(self, cost_model: CostModel):
        self._cost_model = cost_model

    def set_risk(self, risk: Any):
        self._risk = risk

    def run_sessions(self, sessions, execute, *, decide=None):
        """Drive target-weight strategies against a market-specific execution adapter."""
        if decide is None:
            if self._strategy is None:
                raise RuntimeError("Strategy not set")
            self._strategy.on_init(StrategyContext(self._event_bus or EventBus()))
            decide = self._strategy.on_session
        for session in sessions:
            execute(session, lambda: decide(session))

    @staticmethod
    def advance_session(execute, submit, weights):
        """Settle and mark a session before making its target executable."""
        execute()
        targets = weights() if callable(weights) else weights
        if targets is not None:
            submit(targets)

    def run(self, *, warmup_bars: int = 0) -> BacktestReport:
        """事件循环 — 预热阶段只更新指标，不执行交易。"""
        from .risk import RiskPipeline, RiskLevel, RiskContext, mark_fund_risk, fund_signal_verdicts

        bus = self._event_bus or EventBus()
        strategy = self._strategy
        execution = self._execution
        cost_model = self._cost_model or NoCost()
        risk_pipeline = self._risk  # Optional[RiskPipeline]
        bars = self._data or []
        if bars and all(isinstance(bar, FundNavPoint) for bar in bars):
            bars = sorted(bars, key=lambda bar: bar.date)
        if not strategy:
            raise RuntimeError("Strategy not set")
        if type(warmup_bars) is not int or not 0 <= warmup_bars <= len(bars):
            raise ValueError("预热 bar 数无效")

        # ATR 序列（OHLC 数据可用时计算）
        atr_values = (self._calc_futures_atr_series(bars) if isinstance(execution, FuturesExecutionEngine)
                      else self._calc_atr_series(bars)) if bars and hasattr(bars[0], 'high') else None

        # 期货引擎初始化
        if hasattr(execution, 'set_capital'):
            execution.set_capital(self.config.initial_capital)
        if hasattr(execution, 'set_cost_model'):
            execution.set_cost_model(cost_model)

        ctx = StrategyContext(bus)
        # 策略可通过 ctx.execution 访问持仓等信息（配置策略调仓需要）
        ctx.execution = execution
        strategy.on_init(ctx)

        _signals_published: list[Signal] = []
        _all_signals: list[Signal] = []  # ponytail: accumulate all signals across bars
        current_bar = None

        def _capture(event: Event):
            if current_bar is not None and hasattr(current_bar, "datetime"):
                event.payload.created_at = current_bar.datetime
            _signals_published.append(event.payload)
            _all_signals.append(event.payload)  # also accumulate globally

        # ponytail: subscribe by value string to avoid circular import on EventType
        bus._subscribers["signal.generated"].append(_capture)

        # 所有待成交订单的信号映射（跨 bar 积累，T+1 撮合需要）
        _pending_signal_map: dict[str, Signal] = {}

        risk_ctx = RiskContext(portfolio_value=self.config.initial_capital, peak_value=self.config.initial_capital)
        risk_ctx.extra["initial_capital"] = self.config.initial_capital
        risk_ctx.extra["day_start_equity"] = self.config.initial_capital
        equity = self.config.initial_capital
        report = BacktestReport()
        report.equity_curve.append({"bar": 0, "equity": equity})

        def _bar_date(value: Any) -> str:
            return str(getattr(value, "date", getattr(value, "datetime", "")))

        def _risk_portfolio():
            if isinstance(execution, T1ExecutionEngine):
                return execution.projected_portfolio()
            prices = getattr(execution, "_current_prices", {})
            portfolio = {
                "total_value": execution.portfolio_value,
                "cash": getattr(execution, "_capital", 0.0),
                "prices": prices,
                "positions": {p.symbol: p.volume * prices.get(p.symbol, p.avg_price)
                              for p in execution.positions() if p.volume > 0},
            }
            return portfolio

        def _submit_signals(bar):
            for signal in _signals_published:
                if risk_pipeline:
                    if isinstance(execution, FuturesExecutionEngine):
                        signal_results = futures_risk_verdicts(execution, risk_pipeline, risk_ctx, signal)
                    elif isinstance(execution, T1ExecutionEngine):
                        signal_results = fund_signal_verdicts(risk_pipeline, risk_ctx, signal)
                    else:
                        risk_ctx.daily_signal_count += 1
                        signal_results = risk_pipeline.run_signal(signal, risk_ctx)
                    if any(r.level == RiskLevel.REJECT for r in signal_results):
                        bus.publish(Event(EventType.SIGNAL_RISK_REJECT, signal, source="risk"))
                        continue
                    bus.publish(Event(EventType.SIGNAL_RISK_PASS, signal, source="risk"))
                signal.extra.setdefault("submit_date", _bar_date(bar))
                if hasattr(execution, 'get_holding_days'):
                    signal.extra["holding_days"] = execution.get_holding_days(signal.symbol)
                order = execution.submit(signal) if execution else None
                if order:
                    _pending_signal_map[order.id] = signal
                    if risk_pipeline:
                        risk_pipeline.signal_submitted(signal, risk_ctx)
                    portfolio = risk_ctx.extra.get("portfolio")
                    if portfolio and signal.direction == Direction.LONG:
                        value = (signal.price or portfolio["prices"].get(signal.symbol, 0)) * signal.volume
                        portfolio["cash"] -= value
                        portfolio["positions"][signal.symbol] = portfolio["positions"].get(signal.symbol, 0) + value
            _signals_published.clear()


        first_seen = {}
        for item in bars:
            if isinstance(item, FundNavPoint):
                first_seen.setdefault(item.fund_code, _bar_date(item))
        if 0 < warmup_bars < len(bars) and _bar_date(bars[warmup_bars - 1]) == _bar_date(bars[warmup_bars]):
            raise ValueError("预热与测试不能分割同一交易日")
        session_symbols = set()
        for i, bar in enumerate(bars):
            current_bar = bar
            if i == 0 or _bar_date(bars[i - 1]) != _bar_date(bar):
                session_symbols.clear()
            if isinstance(bar, FundNavPoint):
                session_symbols.add(bar.fund_code)
            is_day_end = i == len(bars) - 1 or _bar_date(bars[i + 1]) != _bar_date(bar)
            if i < warmup_bars:
                if not isinstance(execution, FuturesExecutionEngine) or execution.mark_bar(bar):
                    strategy.on_warmup_data(bar)
                if is_day_end:
                    report.equity_curve.append({"bar": i + 1, "equity": self.config.initial_capital,
                                                "date": _bar_date(bar)})
                continue
            if i == 0 or _bar_date(bars[i - 1]) != _bar_date(bar):
                risk_ctx.daily_signal_count = 0
                risk_ctx.extra["day_start_equity"] = report.equity_curve[-1]["equity"]
            tradeable = True
            if isinstance(execution, T1ExecutionEngine):
                execution.mark_bar(bar)
                mark_fund_risk(risk_ctx, execution.portfolio_value, final=False)
            if isinstance(execution, FuturesExecutionEngine):
                tradeable = execution.mark_bar(bar)
                risk_ctx.peak_value = max(risk_ctx.peak_value, execution.portfolio_value)
            # 设置 ATR（期货引擎动态滑点用）
            if hasattr(execution, 'set_atr') and atr_values:
                execution.set_atr(atr_values[i] if i < len(atr_values) else 0.0)
                risk_ctx.extra["atr_value"] = atr_values[i]
                risk_ctx.extra["current_price"] = bar.close

            # 更新策略可读的组合总权益（配置策略用于目标金额计算）
            if hasattr(execution, 'portfolio_value'):
                ctx.portfolio_value = execution.portfolio_value

            # 发布 BAR_RECEIVED
            bus.publish(Event(EventType.BAR_RECEIVED, bar, source="engine"))

            # 组合级风控（每日一次）
            risk_ctx.extra["as_of_date"] = getattr(bar, "date", getattr(bar, "datetime", None))
            if hasattr(execution, "portfolio_value"):
                risk_ctx.extra["portfolio"] = _risk_portfolio()
            if risk_pipeline:
                # 使用期货引擎的总权益（如有）
                if hasattr(execution, 'portfolio_value'):
                    risk_ctx.portfolio_value = execution.portfolio_value
                else:
                    risk_ctx.portfolio_value = equity
                risk_ctx.positions = [p.symbol for p in (execution.positions() if execution else [])]
                portfolio_results = risk_pipeline.run_portfolio(risk_ctx)
                reject = any(r.level == RiskLevel.REJECT for r in portfolio_results)
                if reject and not isinstance(execution, T1ExecutionEngine):
                    blocked_equity = execution.portfolio_value if hasattr(execution, "portfolio_value") else equity
                    if is_day_end:
                        report.equity_curve.append({
                            "bar": i + 1, "equity": round(blocked_equity, 2),
                            "close": getattr(bar, "close", getattr(bar, "nav", 0)),
                            "date": _bar_date(bar), "risk_blocked": True,
                        })
                    continue

            # Strategy 处理数据
            if tradeable:
                strategy.on_data(bar)
                _submit_signals(bar)

            # ExecutionEngine 撮合
            if execution:
                fills = execution.on_bar(bar)
                for fill in fills:
                    # 从跨 bar 映射中找对应的 signal
                    orig_signal = _pending_signal_map.get(fill.order_id)
                    if orig_signal:
                        if hasattr(execution, 'get_holding_days') and not isinstance(execution, T1ExecutionEngine):
                            orig_signal.extra["holding_days"] = execution.get_holding_days(orig_signal.symbol)
                        handles_cost = getattr(execution, "handles_cost", False)
                        cost = fill.commission if handles_cost else cost_model.calc(orig_signal, fill)
                        fill.commission = cost
                        # 通知执行引擎扣除交易成本（有 deduct_cost 的引擎才扣）
                        if not handles_cost and hasattr(execution, 'settle_fill_cost'):
                            execution.settle_fill_cost(fill, cost)
                        elif not handles_cost and hasattr(execution, 'deduct_cost'):
                            execution.deduct_cost(cost)
                        strategy.on_fill(fill.order_id, fill)
                        report.total_trades += 1
                        bus.publish(Event(EventType.ORDER_FILLED, fill, source="execution"))

            if is_day_end:
                if isinstance(execution, T1ExecutionEngine):
                    mark_fund_risk(risk_ctx, execution.portfolio_value)
                if hasattr(execution, "portfolio_value"):
                    ctx.portfolio_value = execution.portfolio_value
                    risk_ctx.portfolio_value = execution.portfolio_value
                    risk_ctx.positions = [p.symbol for p in execution.positions()]
                    risk_ctx.extra["portfolio"] = _risk_portfolio()
                expected = {symbol for symbol, first in first_seen.items() if first <= _bar_date(bar)}
                if tradeable and (not strategy.requires_complete_session or session_symbols == expected):
                    strategy.on_session_end(_bar_date(bar))
                    _submit_signals(bar)

            # 记录权益曲线
            if hasattr(execution, 'portfolio_value'):
                # 期货/内部算权益的引擎
                equity_ts = execution.portfolio_value
            else:
                equity_ts = report.equity_curve[-1]["equity"]
                bar_price = getattr(bar, "close", getattr(bar, "nav", 0))
                if execution and execution.positions():
                    for pos in execution.positions():
                        if pos.volume > 0:
                            mk_val = pos.volume * bar_price
                            cost_val = pos.volume * pos.avg_price
                            pos.unrealized_pnl = round(mk_val - cost_val, 4)
                            equity_ts += pos.unrealized_pnl

            if is_day_end:
                report.equity_curve.append({
                    "bar": i + 1, "equity": round(equity_ts, 2),
                    "close": getattr(bar, "close", getattr(bar, "nav", 0)),
                    "date": _bar_date(bar),
                })

        report.final_equity = report.equity_curve[-1]["equity"]
        report.total_return = (report.final_equity / self.config.initial_capital) - 1
        self._captured_signals = _all_signals
        bus.publish(Event(EventType.ENGINE_STOP, {"reason": "completed"}, source="engine"))
        return report

    @staticmethod
    def _calc_futures_atr_series(bars, period: int = 14) -> list[float] | None:
        valid = [FuturesExecutionEngine.market_available(bar) for bar in bars]
        compact = [bar for bar, usable in zip(bars, valid) if usable]
        values = BacktestEngine._calc_atr_series(compact, period)
        if values is None:
            return [0.0] * len(bars)
        iterator = iter(values)
        last = 0.0
        result = []
        for usable in valid:
            if usable:
                last = next(iterator)
            result.append(last)
        return result

    @staticmethod
    def _calc_atr_series(bars, period: int = 14) -> list[float] | None:
        """计算 ATR 序列 — 从 bars 提取 OHLC，每根 bar 的 ATR = 前 period 根 TR 均值

        需要 bars[0] 有 .high/.low/.close 属性，否则返回 None。
        """
        if not bars:
            return None
        for attr in ('high', 'low', 'close'):
            if not hasattr(bars[0], attr):
                return None
        trs = []
        for i in range(1, len(bars)):
            h = float(bars[i].high)
            l = float(bars[i].low)
            pc = float(bars[i - 1].close)
            tr = max(h - l, abs(h - pc), abs(l - pc))
            trs.append(tr)
        if not trs:
            return None
        atr_values = [0.0] * len(bars)
        for i in range(1, len(bars)):
            window = trs[max(0, i - period - 1):i - 1]
            atr_values[i] = sum(window) / len(window) if window else 0.0
        return atr_values


def demo():
    """端到端回测自检"""
    from .data import Bar
    from .config import BacktestConfig
    from .strategy import Strategy, StrategyRegistry
    from datetime import datetime

    bus = EventBus()
    cfg = BacktestConfig(initial_capital=100_000)

    # 一个简单策略：close > 100 做多
    @StrategyRegistry.register("demo_backtest")
    class DemoStrategy(Strategy):
        def on_data(self, data):
            if data.close > 100:
                self.ctx.emit(Signal(
                    id="", strategy="demo_backtest", symbol=data.symbol,
                    direction=Direction.LONG, price=data.close, volume=1,
                    reason=f"close={data.close} > 100",
                ))

    # 构造 10 根 bar
    bars = [Bar(symbol="TEST", exchange="DEMO", timeframe="1d",
                datetime=datetime(2026, 7, i + 1),
                open=float(100 + i), high=float(101 + i),
                low=float(99 + i), close=float(100 + i),
                volume=1000) for i in range(10)]

    engine = BacktestEngine(cfg)
    engine.set_event_bus(bus)
    engine.set_strategy(DemoStrategy())
    engine.set_executor(SimExecutionEngine())
    engine.set_data(bars)
    report = engine.run()

    assert report.total_trades > 0, f"expected trades, got {report.total_trades}"
    assert report.total_return != 0 or report.total_trades > 0
    assert len(report.equity_curve) == len(bars) + 1  # 初始 + 每根 bar

    print(f"[backtest] ✅ SimExecutionEngine 通过 — {report.total_trades} 笔交易, "
          f"return={report.total_return:.2%}, equity={report.final_equity:.0f}")

    # ── FuturesExecutionEngine 自检 ──
    cfg2 = BacktestConfig(initial_capital=200_000)
    bus2 = EventBus()

    @StrategyRegistry.register("demo_futures")
    class DemoFuturesStrategy(Strategy):
        def on_data(self, data):
            if data.close > 100:
                self.ctx.emit(Signal(
                    id="", strategy="demo_futures", symbol=data.symbol,
                    direction=Direction.LONG, price=data.close, volume=1,
                ))
            elif data.close < 104:
                self.ctx.emit(Signal(
                    id="", strategy="demo_futures", symbol=data.symbol,
                    direction=Direction.CLOSE_LONG, price=data.close, volume=1,
                ))

    engine2 = BacktestEngine(cfg2)
    engine2.set_event_bus(bus2)
    engine2.set_strategy(DemoFuturesStrategy())
    engine2.set_executor(FuturesExecutionEngine(
        multiplier=1000, margin_rate=0.08, execution_delay=0,
        slippage_per_lot=20.0, dynamic_slippage=True, slippage_atr_ratio=0.5,
    ))
    engine2.set_data(bars)
    report2 = engine2.run()

    assert report2.total_trades > 0, f"期货引擎无交易，got {report2.total_trades}"
    # 期货用 portfolio_value 算权益，曲线长度应正确
    assert len(report2.equity_curve) == len(bars) + 1
    print(f"[backtest] ✅ FuturesExecutionEngine 通过 — {report2.total_trades} 笔交易, "
          f"return={report2.total_return:.2%}, equity={report2.final_equity:.0f}")

    # ── T1ExecutionEngine 自检（含持仓天数跟踪 + 交易日志） ──
    cfg3 = BacktestConfig(initial_capital=100_000)
    bus3 = EventBus()

    @StrategyRegistry.register("demo_t1")
    class DemoT1Strategy(Strategy):
        def on_data(self, data):
            nav = getattr(data, "nav", getattr(data, "close", 0))
            code = getattr(data, "fund_code", getattr(data, "symbol", ""))
            if nav > 1.1 and not hasattr(self, "_bought"):
                self._bought = True
                self.ctx.emit(Signal(
                    id="", strategy="demo_t1", symbol=code,
                    direction=Direction.LONG, price=nav, volume=10000,
                ))

    from .data import FundNavPoint
    navs = [FundNavPoint(fund_code="000001", date=datetime(2026, 7, i + 1).date(),
                          nav=round(1.0 + i * 0.02, 4)) for i in range(15)]

    engine3 = BacktestEngine(cfg3)
    engine3.set_event_bus(bus3)
    engine3.set_strategy(DemoT1Strategy())
    engine3.set_executor(T1ExecutionEngine(confirmation_delay=1))
    engine3.set_data(navs)
    report3 = engine3.run()

    assert report3.total_trades > 0, f"T+1引擎无交易"
    t1_exec = engine3._execution
    if hasattr(t1_exec, 'get_trade_log'):
        trade_log = t1_exec.get_trade_log()
        assert len(trade_log) > 0, "交易日志应为空"
        buy_entries = [t for t in trade_log if t["action"] in ("buy", "add")]
        assert len(buy_entries) > 0, "应有买入记录"
    print(f"[backtest] ✅ T1ExecutionEngine 通过 — {report3.total_trades} 笔交易, "
          f"return={report3.total_return:.2%}, equity={report3.final_equity:.0f}")

    print("[backtest] ✅ 所有执行引擎通过自检")


if __name__ == "__main__":
    demo()
