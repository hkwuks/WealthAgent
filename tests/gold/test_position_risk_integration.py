from datetime import datetime, timedelta
from backend.core import BacktestConfig, BacktestEngine, Bar, Direction, EventBus, RiskPipeline, Signal, Strategy
from backend.core.backtest import FuturesExecutionEngine
from backend.core.event import EventType
from backend.core.risk import RiskContext, RiskLevel
from backend.gold.risk.gold_risk_checks import GoldPositionLimitCheck


def test_position_risk_includes_new_order_and_never_blocks_closing():
    check = GoldPositionLimitCheck(max_lots=10, max_margin_ratio=.3)
    ctx = RiskContext(portfolio_value=100000, extra={"positions": [{"symbol": "AU0", "volume": 9}],
        "account": {"margin": 9000, "balance": 100000}, "multiplier": 1000, "margin_rate": .08})
    def signal(direction, volume):
        return Signal(id="a", strategy="test", symbol="AU0", direction=direction, price=100, volume=volume)
    assert check.check(ctx, signal(Direction.LONG, 2)).level == RiskLevel.REJECT
    assert check.check(ctx, signal(Direction.LONG, 1)).passed
    assert check.check(ctx, signal(Direction.CLOSE_LONG, 9)).passed
    ctx.extra["account"]["margin"] = 29000
    assert check.check(ctx, signal(Direction.LONG, 1)).level == RiskLevel.REJECT
    assert check.check(ctx, signal(Direction.CLOSE_LONG, 9)).passed


def test_engine_risk_counts_pending_orders_and_lets_existing_position_close():
    class Actions(Strategy):
        def __init__(self):
            super().__init__(); self.n = 0
        def on_data(self, bar):
            self.n += 1
            actions = {1: [(Direction.LONG, 6), (Direction.LONG, 5)],
                       2: [(Direction.LONG, 5), (Direction.CLOSE_LONG, 6)]}
            for direction, volume in actions.get(self.n, []):
                self.ctx.emit(Signal(id="", strategy="test", symbol="AU0", direction=direction,
                                     price=bar.close, volume=volume))
    start = datetime(2024, 1, 1)
    bars = [Bar(symbol="AU0", exchange="SHFE", timeframe="1d", datetime=start + timedelta(days=i),
                open=100, high=100, low=100, close=100, volume=1000) for i in range(4)]
    engine = BacktestEngine(BacktestConfig(initial_capital=1000000))
    execution = FuturesExecutionEngine(multiplier=10, margin_rate=.08, execution_delay=0,
                                       slippage_per_lot=0, dynamic_slippage=False)
    risk = RiskPipeline(); risk.add(GoldPositionLimitCheck(max_lots=10, max_margin_ratio=1))
    bus = EventBus(); rejected = []
    bus.subscribe(EventType.SIGNAL_RISK_REJECT, lambda event: rejected.append(event.payload))
    engine.set_event_bus(bus); engine.set_strategy(Actions()); engine.set_executor(execution)
    engine.set_risk(risk); engine.set_data(bars)
    engine.run()
    assert len(rejected) == 2
    assert [(trade["type"], trade["volume"]) for trade in execution.get_trades()] == [("open", 6), ("close", 6)]


def test_futures_margin_check_uses_current_observed_price():
    class Actions(Strategy):
        def __init__(self):
            super().__init__(); self.n = 0
        def on_data(self, bar):
            self.n += 1
            if self.n in (1, 3):
                self.ctx.emit(Signal(id="", strategy="test", symbol="AU0", direction=Direction.LONG,
                                     price=bar.close, volume=9 if self.n == 1 else 1))
    prices = [100, 100, 50, 50]
    start = datetime(2024, 1, 1)
    bars = [Bar(symbol="AU0", exchange="SHFE", timeframe="1d", datetime=start + timedelta(days=i),
                open=p, high=p, low=p, close=p, volume=1000) for i, p in enumerate(prices)]
    engine = BacktestEngine(BacktestConfig(initial_capital=1000000))
    execution = FuturesExecutionEngine(multiplier=1000, margin_rate=.08, execution_delay=0,
                                       slippage_per_lot=0, dynamic_slippage=False)
    risk = RiskPipeline(); risk.add(GoldPositionLimitCheck(max_lots=10, max_margin_ratio=.1))
    bus = EventBus(); rejected = []
    bus.subscribe(EventType.SIGNAL_RISK_REJECT, lambda event: rejected.append(event.payload))
    engine.set_event_bus(bus); engine.set_strategy(Actions()); engine.set_executor(execution)
    engine.set_risk(risk); engine.set_data(bars)
    engine.run()
    assert len(rejected) == 1
    assert execution.get_position("AU0").volume == 9


def test_default_gold_risk_limits_allow_exit_when_limits_are_exceeded():
    from types import SimpleNamespace
    from backend.core.risk import SignalFrequencyCheck
    from backend.gold.risk.gold_risk_checks import (GoldDrawdownCheck, GoldDailyLossCheck,
        GoldConsecutiveLossCheck, GoldVarCheck, AtrVolatilityCheck)
    cfg = SimpleNamespace(backtest_capital=1000, max_daily_loss_pct=.03)
    checks = [GoldDrawdownCheck(data_store=object(), config=cfg),
              GoldDailyLossCheck(data_store=object(), config=cfg), GoldConsecutiveLossCheck(),
              GoldVarCheck(var_limit=.001), AtrVolatilityCheck(),
              SignalFrequencyCheck(max_per_day=1), GoldPositionLimitCheck()]
    ctx = RiskContext(portfolio_value=500, daily_signal_count=10, extra={"initial_capital": 1000,
        "daily_pnl": -400, "consecutive_losses": 5, "atr_value": 20, "current_price": 100,
        "positions": [{"symbol": "AU0", "volume": 10}],
        "account": {"margin": 900, "balance": 500}, "multiplier": 1000, "margin_rate": .08})
    closing = Signal(id="exit", strategy="test", symbol="AU0", direction=Direction.CLOSE_LONG, price=100, volume=10)
    opening = Signal(id="entry", strategy="test", symbol="AU0", direction=Direction.LONG, price=100, volume=1)
    assert all(check.check(ctx, closing).passed for check in checks)
    assert any(check.check(ctx, opening).level == RiskLevel.REJECT for check in checks)
    assert all(check.check(ctx, None).passed for check in checks)


def test_signal_frequency_allows_the_configured_number_of_orders():
    from backend.core.risk import SignalFrequencyCheck
    check = SignalFrequencyCheck(max_per_day=10)
    signal = Signal(id="entry", strategy="test", symbol="AU0", direction=Direction.LONG, price=100, volume=1)
    assert check.check(RiskContext(daily_signal_count=10), signal).passed
    assert check.check(RiskContext(daily_signal_count=11), signal).level == RiskLevel.REJECT


def test_drawdown_blocks_addition_but_not_closing_in_engine():
    from types import SimpleNamespace
    from backend.gold.risk.gold_risk_checks import GoldDrawdownCheck
    class Actions(Strategy):
        def __init__(self):
            super().__init__(); self.n = 0
        def on_data(self, bar):
            self.n += 1
            actions = {1: [(Direction.LONG, 6)], 2: [(Direction.LONG, 1), (Direction.CLOSE_LONG, 6)]}
            for direction, volume in actions.get(self.n, []):
                self.ctx.emit(Signal(id="", strategy="test", symbol="AU0", direction=direction,
                                     price=bar.close, volume=volume))
    start = datetime(2024, 1, 1)
    bars = [Bar(symbol="AU0", exchange="SHFE", timeframe="1d", datetime=start + timedelta(days=i),
                open=p, high=p, low=p, close=p, volume=1000) for i, p in enumerate((100, 50, 50))]
    risk = RiskPipeline()
    risk.add(GoldDrawdownCheck(data_store=object(), config=SimpleNamespace(backtest_capital=1000000)))
    risk.add(GoldPositionLimitCheck(max_lots=10, max_margin_ratio=1))
    bus = EventBus(); rejected = []
    bus.subscribe(EventType.SIGNAL_RISK_REJECT, lambda event: rejected.append(event.payload))
    execution = FuturesExecutionEngine(multiplier=1000, margin_rate=.08, execution_delay=0,
                                       slippage_per_lot=0, dynamic_slippage=False)
    engine = BacktestEngine(BacktestConfig(initial_capital=1000000))
    engine.set_event_bus(bus); engine.set_strategy(Actions()); engine.set_executor(execution)
    engine.set_risk(risk); engine.set_data(bars)
    engine.run()
    assert [signal.direction for signal in rejected] == [Direction.LONG]
    assert execution.get_position("AU0") is None


def test_rl_training_uses_same_margin_risk_limit_as_backtest():
    import pandas as pd
    from backend.gold.ml.rl.env import GoldTradingEnv
    data = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=4), "close": [100.] * 4, "volume": [1000] * 4})
    env = GoldTradingEnv(data, window_size=1, initial_capital=100000, multiplier=1000,
                         margin_rate=.08, commission_per_lot=0, slippage_per_lot=0)
    _, _, _, info = env.step(4)
    assert info["position"] == 0
    assert info["risk_rejections"]
    class OpenTen(Strategy):
        def on_data(self, bar):
            self.ctx.emit(Signal(id="", strategy="test", symbol="AU0", direction=Direction.LONG,
                                 price=bar.close, volume=10))
    bar = Bar(symbol="AU0", exchange="SHFE", timeframe="1d", datetime=datetime(2024, 1, 1),
              open=100, high=100, low=100, close=100, volume=1000)
    execution = FuturesExecutionEngine(multiplier=1000, margin_rate=.08, execution_delay=0,
                                       slippage_per_lot=0, dynamic_slippage=False)
    risk = RiskPipeline(); risk.add(GoldPositionLimitCheck(max_lots=10, max_margin_ratio=.3))
    engine = BacktestEngine(BacktestConfig(initial_capital=100000))
    engine.set_strategy(OpenTen()); engine.set_executor(execution); engine.set_risk(risk); engine.set_data([bar])
    engine.run()
    assert execution.get_position("AU0") is None


def test_drawdown_uses_equity_peak_not_starting_capital():
    from types import SimpleNamespace
    from backend.gold.risk.gold_risk_checks import GoldDrawdownCheck
    check = GoldDrawdownCheck(data_store=object(), config=SimpleNamespace(backtest_capital=1000000))
    ctx = RiskContext(portfolio_value=1100000, peak_value=1500000, extra={"initial_capital": 1000000})
    signal = Signal(id="entry", strategy="test", symbol="AU0", direction=Direction.LONG, price=100, volume=1)
    assert check.check(ctx, signal).level == RiskLevel.REJECT
    ctx.portfolio_value = 0
    assert check.check(ctx, signal).level == RiskLevel.REJECT


def test_engine_preserves_equity_peak_on_days_without_signals():
    from types import SimpleNamespace
    from backend.gold.risk.gold_risk_checks import GoldDrawdownCheck
    class Actions(Strategy):
        def __init__(self):
            super().__init__(); self.n = 0
        def on_data(self, bar):
            self.n += 1
            if self.n in (1, 3):
                self.ctx.emit(Signal(id="", strategy="test", symbol="AU0", direction=Direction.LONG,
                                     price=bar.close, volume=2 if self.n == 1 else 1))
    start = datetime(2024, 1, 1)
    bars = [Bar(symbol="AU0", exchange="SHFE", timeframe="1d", datetime=start + timedelta(days=i),
                open=p, high=p, low=p, close=p, volume=1000) for i, p in enumerate((100, 300, 120))]
    risk = RiskPipeline()
    risk.add(GoldDrawdownCheck(data_store=object(), config=SimpleNamespace(backtest_capital=1000000)))
    bus = EventBus(); rejected = []
    bus.subscribe(EventType.SIGNAL_RISK_REJECT, lambda event: rejected.append(event.payload))
    execution = FuturesExecutionEngine(multiplier=1000, margin_rate=.08, execution_delay=0,
                                       slippage_per_lot=0, dynamic_slippage=False)
    engine = BacktestEngine(BacktestConfig(initial_capital=1000000))
    engine.set_event_bus(bus); engine.set_strategy(Actions()); engine.set_executor(execution)
    engine.set_risk(risk); engine.set_data(bars)
    engine.run()
    assert len(rejected) == 1


def test_daily_loss_risk_uses_current_mark_to_market_in_engine():
    from types import SimpleNamespace
    from backend.gold.risk.gold_risk_checks import GoldDailyLossCheck
    class Actions(Strategy):
        def __init__(self):
            super().__init__(); self.n = 0
        def on_data(self, bar):
            self.n += 1
            actions = {1: [(Direction.LONG, 6)], 2: [(Direction.LONG, 1), (Direction.CLOSE_LONG, 6)]}
            for direction, volume in actions.get(self.n, []):
                self.ctx.emit(Signal(id="", strategy="test", symbol="AU0", direction=direction,
                                     price=bar.close, volume=volume))
    start = datetime(2024, 1, 1)
    bars = [Bar(symbol="AU0", exchange="SHFE", timeframe="1d", datetime=start + timedelta(days=i),
                open=p, high=p, low=p, close=p, volume=1000) for i, p in enumerate((100, 50, 50))]
    risk = RiskPipeline()
    risk.add(GoldDailyLossCheck(data_store=object(), config=SimpleNamespace(backtest_capital=1000000, max_daily_loss_pct=.03)))
    bus = EventBus(); rejected = []
    bus.subscribe(EventType.SIGNAL_RISK_REJECT, lambda event: rejected.append(event.payload))
    execution = FuturesExecutionEngine(multiplier=1000, margin_rate=.08, execution_delay=0,
                                       slippage_per_lot=0, dynamic_slippage=False)
    engine = BacktestEngine(BacktestConfig(initial_capital=1000000))
    engine.set_event_bus(bus); engine.set_strategy(Actions()); engine.set_executor(execution)
    engine.set_risk(risk); engine.set_data(bars)
    engine.run()
    assert [signal.direction for signal in rejected] == [Direction.LONG]
    assert execution.get_position("AU0") is None


def test_rl_consecutive_losses_block_new_entries_using_settled_net_trades():
    import pandas as pd
    from backend.gold.ml.rl.env import GoldTradingEnv
    closes = [100., 100.] + [value for _ in range(6) for value in (100., 99.)]
    data = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=len(closes)), "close": closes, "volume": [1000] * len(closes)})
    env = GoldTradingEnv(data, window_size=1, initial_capital=100000, multiplier=10,
                         margin_rate=.08, commission_per_lot=0, slippage_per_lot=0)
    for _ in range(5):
        env.step(1); env.step(0)
    _, _, _, info = env.step(1)
    assert info["position"] == 0
    assert any(item["check"] == "gold_consecutive_loss" for item in info["risk_rejections"])
