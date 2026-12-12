from datetime import date, timedelta

import pytest

from backend.core.backtest import T1ExecutionEngine
from backend.core.data import FundNavPoint
from backend.core.event import EventBus, EventType
from backend.core.risk import RiskContext
from backend.core.signal import Direction, Position, Signal
from backend.core.strategy import StrategyContext
from backend.fund_quant.adapter import AuroraEtfRotation
from backend.fund_quant.risk.risk_checks import CashReserveCheck, CooldownCheck, FundPositionLimitCheck


def sig(symbol="A", direction=Direction.LONG, volume=1, price=10):
    return Signal(id="x", strategy="test", symbol=symbol, direction=direction, price=price, volume=volume, confidence=1, extra={"submit_date": "2025-01-02"})


def test_t1_sell_cannot_exceed_actual_position_or_fill_without_holding():
    engine = T1ExecutionEngine()
    engine.set_capital(0)
    engine._positions["A"] = Position(symbol="A", direction=Direction.LONG, volume=1, avg_price=10)
    engine.submit(sig(direction=Direction.CLOSE_LONG, volume=10))
    fills = engine.on_bar(FundNavPoint(fund_code="A", date=date(2025, 1, 3), nav=10))
    assert fills[0].volume == 1
    assert engine._capital == 10
    engine.submit(sig(direction=Direction.CLOSE_LONG))
    assert engine.on_bar(FundNavPoint(fund_code="A", date=date(2025, 1, 6), nav=10)) == []
    assert engine._capital == 10


def test_redemption_net_cash_counts_as_equity_until_configured_trading_day():
    class RedemptionFee:
        def calc(self, signal, fill):
            return 1 if signal.direction == Direction.CLOSE_LONG else 0

    engine = T1ExecutionEngine(confirmation_delays={
        "A": {"redemption_confirm_days": 1, "cash_arrival_days": 3},
    }, cost_model=RedemptionFee())
    engine._positions["A"] = Position(symbol="A", direction=Direction.LONG, volume=1, avg_price=10)
    engine.on_bar(FundNavPoint(fund_code="A", date=date(2025, 1, 2), nav=10))
    sale = sig(direction=Direction.CLOSE_LONG)
    sale.id = "sell"
    early_purchase = sig(symbol="B")
    early_purchase.id = "early-buy"
    engine.submit(sale)
    engine.submit(early_purchase)

    friday = date(2025, 1, 3)
    assert engine.on_bar(FundNavPoint(fund_code="A", date=friday, nav=10)) == []
    assert engine.on_bar(FundNavPoint(fund_code="B", date=friday, nav=10)) == []
    assert engine._capital == 0
    assert engine.portfolio_value == 9

    monday = date(2025, 1, 6)
    fills = engine.on_bar(FundNavPoint(fund_code="A", date=monday, nav=14))
    assert len(fills) == 1 and fills[0].price == 10
    assert engine._capital == 0
    assert engine.portfolio_value == 9

    tuesday = date(2025, 1, 7)
    engine.on_bar(FundNavPoint(fund_code="B", date=tuesday, nav=10))
    assert engine.available_cash == 0
    purchase = sig(symbol="B", price=9)
    purchase.id = "buy-after-arrival"
    purchase.extra["submit_date"] = tuesday.isoformat()
    engine.submit(purchase)
    wednesday = date(2025, 1, 8)
    assert len(engine.on_bar(FundNavPoint(fund_code="B", date=wednesday, nav=9))) == 1
    assert engine._capital == 0
    assert engine.portfolio_value == 9


def test_subscription_locks_the_same_nav_at_different_confirmation_speeds():
    for delay in (1, 2):
        engine = T1ExecutionEngine(confirmation_delays={"A": {"subscription_confirm_days": delay}})
        engine.set_capital(100)
        engine.submit(sig(volume=8))
        assert engine.on_bar(FundNavPoint(fund_code="A", date=date(2025, 1, 3), nav=10)) == []
        assert engine.available_cash == 20
        assert engine.portfolio_value == 100
        other = sig(symbol="B", volume=3)
        other.id = "other"
        engine.submit(other)
        fills = engine.on_bar(FundNavPoint(fund_code="B", date=date(2025, 1, 6), nav=10))
        assert any(fill.volume == 2 for fill in fills)
        fills += engine.on_bar(FundNavPoint(fund_code="A", date=date(2025, 1, 6), nav=14))
        fills += engine.on_bar(FundNavPoint(fund_code="A", date=date(2025, 1, 7), nav=15))
        fill = next(fill for fill in fills if fill.order_id == "o_x")
        assert fill.price == 10
        assert engine.get_trade_log()[-1 if delay == 2 else 0]["pricing_date"] == "2025-01-03"


def test_fund_drawdown_blocks_increasing_risk_and_allows_liquidation():
    from backend.core import BacktestConfig, BacktestEngine
    from backend.core.risk import DailyLossCheck, MaxDrawdownCheck, RiskPipeline
    from backend.core.strategy import Strategy

    class ExerciseRisk(Strategy):
        def on_data(self, bar):
            if bar.date.day == 2:
                self.ctx.emit(sig(volume=80))
            elif bar.date.day == 6:
                self.ctx.emit(sig(volume=10, price=bar.nav))
                self.ctx.emit(sig(direction=Direction.CLOSE_LONG, volume=20, price=bar.nav))

    engine = BacktestEngine(BacktestConfig(initial_capital=1000))
    execution = T1ExecutionEngine()
    engine.set_executor(execution)
    engine.set_strategy(ExerciseRisk())
    pipeline = RiskPipeline()
    pipeline.add(MaxDrawdownCheck(drawdown_limit=.20))
    pipeline.add(DailyLossCheck(limit=.05))
    engine.set_risk(pipeline)
    engine.set_data([FundNavPoint(fund_code="A", date=date(2025, 1, day), nav=nav) for day, nav in
                     [(2, 10), (3, 10), (6, 5), (7, 5)]])
    report = engine.run()
    assert report.total_trades == 2
    assert [entry["action"] for entry in execution.get_trade_log()] == ["buy", "sell"]
    assert execution.get_position("A").volume == 60


def test_rotation_waits_for_full_cross_section_independent_of_input_order():
    def run(order):
        strategy = AuroraEtfRotation()
        strategy.params.update(etf_pool={"A": "a", "B": "b"}, momentum_days=5, rebalance_days=1, top_n=1, buy_threshold=0)
        strategy._hist = {x: [((date(2024, 12, 23) + timedelta(days=i)).isoformat(), 1) for i in range(10)] for x in ("A", "B")}
        strategy._cur_date = "2025-01-01"
        strategy._day_count = strategy._last_rebalance_day = 10
        bus = EventBus()
        ctx = StrategyContext(bus)
        ctx.execution = T1ExecutionEngine()
        ctx.execution.set_capital(1000)
        ctx.portfolio_value = 1000
        strategy.on_init(ctx)
        out = []
        bus.subscribe(EventType.SIGNAL_GENERATED, lambda event: out.append(event.payload.symbol))
        for symbol in order:
            strategy.on_data(FundNavPoint(fund_code=symbol, date=date(2025, 1, 3), nav={"A": 1.01, "B": 1.10}[symbol]))
        strategy.on_session_end(date(2025, 1, 3))
        return out
    assert run(["A", "B"]) == run(["B", "A"]) == ["B"]


def test_single_fund_limit_checks_proposed_position_not_total_exposure():
    check = FundPositionLimitCheck(.3)
    ctx = RiskContext(extra={"portfolio": {"total_value": 100, "cash": 60, "positions": {"A": 20, "B": 20}}})
    assert check.check(ctx, sig(symbol="C", volume=1, price=10)).passed
    assert not check.check(ctx, sig(symbol="A", volume=2, price=10)).passed


def test_cash_reserve_checks_after_proposed_purchase():
    check = CashReserveCheck(.05)
    ctx = RiskContext(extra={"portfolio": {"total_value": 100, "cash": 10, "positions": {}}})
    assert not check.check(ctx, sig(volume=1, price=9)).passed


def test_rejected_signal_does_not_start_cooldown():
    check = CooldownCheck(cooldown_days=5)
    ctx = RiskContext(extra={"as_of_date": date(2025, 1, 2)})
    signal = sig()
    assert check.check(ctx, signal).passed
    assert check.check(ctx, signal).passed
    check.on_signal_submitted(ctx, signal)
    assert not check.check(ctx, signal).passed


def test_backtest_and_paper_call_session_end_after_cross_section():
    from backend.core import BacktestConfig, BacktestEngine
    from backend.core.strategy import Strategy
    class AtClose(Strategy):
        def __init__(self):
            super().__init__()
            self.prices = {}
            self.samples = []
        def on_data(self, point):
            self.prices[point.fund_code] = point.nav
        def on_session_end(self, day):
            self.samples.append((str(day), dict(self.prices)))
    points = [FundNavPoint(fund_code=code, date=day, nav=nav)
              for day in (date(2025, 1, 2), date(2025, 1, 3))
              for code, nav in (("A", 1), ("B", 2))]
    strategy = AtClose()
    engine = BacktestEngine(BacktestConfig(initial_capital=100))
    engine.set_strategy(strategy)
    engine.set_executor(T1ExecutionEngine())
    engine.set_data(points)
    engine.run()
    assert strategy.samples == [("2025-01-02", {"A": 1, "B": 2}), ("2025-01-03", {"A": 1, "B": 2})]


def test_liquidity_uses_requested_redemption_not_whole_position():
    from backend.fund_quant.risk.risk_checks import LiquidityCheck
    check = LiquidityCheck(.2)
    ctx = RiskContext(extra={"portfolio": {"total_value": 100, "cash": 50,
                                        "positions": {"A": 50}, "prices": {"A": 1}}})
    assert check.check(ctx, sig(direction=Direction.CLOSE_LONG, volume=1, price=0)).passed
    assert not check.check(ctx, sig(direction=Direction.CLOSE_LONG, volume=30, price=0)).passed


def test_unpriced_buy_cannot_bypass_position_limit():
    check = FundPositionLimitCheck(.3)
    ctx = RiskContext(extra={"portfolio": {"total_value": 100, "cash": 100,
                                        "positions": {}, "prices": {"A": 10}}})
    assert not check.check(ctx, sig(volume=10, price=0)).passed


def test_backtest_rotation_is_order_independent_and_does_not_rebuy_after_fill():
    from backend.core import BacktestConfig, BacktestEngine
    def run(order):
        strategy = AuroraEtfRotation()
        strategy.params.update(etf_pool={"A": "a", "B": "b"}, momentum_days=5, rebalance_days=1, top_n=1, buy_threshold=0)
        strategy._hist = {x: [((date(2024, 12, 23) + timedelta(days=i)).isoformat(), 1) for i in range(10)] for x in ("A", "B")}
        strategy._cur_date = "2025-01-01"
        strategy._day_count = strategy._last_rebalance_day = 10
        points = [FundNavPoint(fund_code=symbol, date=day, nav={"A": 1.01, "B": 1.10}[symbol])
                  for day in (date(2025, 1, 3), date(2025, 1, 6)) for symbol in order]
        execution = T1ExecutionEngine()
        execution.set_capital(1000)
        engine = BacktestEngine(BacktestConfig(initial_capital=1000))
        engine.set_strategy(strategy)
        engine.set_executor(execution)
        engine.set_data(points)
        report = engine.run()
        return [trade["symbol"] for trade in execution.get_trade_log()], report.total_trades, len(execution._pending)
    assert run(["A", "B"]) == run(["B", "A"]) == (["B"], 1, 0)


def test_backtest_risk_reserves_existing_pending_buys_across_bars():
    from backend.core import BacktestConfig, BacktestEngine
    from backend.core.risk import RiskPipeline
    from backend.core.strategy import Strategy
    class Buys(Strategy):
        def on_data(self, point):
            if point.date == date(2025, 1, 2):
                self.ctx.emit(sig(symbol=point.fund_code, volume=60 if point.fund_code == "A" else 36, price=1))
    points = [FundNavPoint(fund_code=code, date=day, nav=1)
              for day in (date(2025, 1, 2), date(2025, 1, 3)) for code in ("A", "B")]
    execution = T1ExecutionEngine()
    execution.set_capital(100)
    risk = RiskPipeline()
    risk.add(CashReserveCheck(.05))
    engine = BacktestEngine(BacktestConfig(initial_capital=100))
    engine.set_strategy(Buys())
    engine.set_executor(execution)
    engine.set_risk(risk)
    engine.set_data(points)
    engine.run()
    assert [trade["symbol"] for trade in execution.get_trade_log()] == ["A"]


def test_backtest_does_not_decide_with_incomplete_cross_section():
    from backend.core import BacktestConfig, BacktestEngine
    from backend.core.strategy import Strategy
    class FullSession(Strategy):
        requires_complete_session = True
        def __init__(self):
            super().__init__()
            self.decisions = []
        def on_data(self, point):
            pass
        def on_session_end(self, day):
            self.decisions.append(str(day))
    strategy = FullSession()
    points = [FundNavPoint(fund_code=code, date=date(2025, 1, 1), nav=1) for code in ("A", "B")] + [
              FundNavPoint(fund_code="A", date=date(2025, 1, 2), nav=1),
              FundNavPoint(fund_code="A", date=date(2025, 1, 3), nav=1),
              FundNavPoint(fund_code="B", date=date(2025, 1, 3), nav=1)]
    engine = BacktestEngine(BacktestConfig(initial_capital=100))
    engine.set_strategy(strategy)
    engine.set_executor(T1ExecutionEngine())
    engine.set_data(list(reversed(points)))
    engine.run()
    assert strategy.decisions == ["2025-01-01", "2025-01-03"]
