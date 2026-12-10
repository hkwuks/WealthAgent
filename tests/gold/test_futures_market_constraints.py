from datetime import datetime, timedelta
import pandas as pd
import pytest
from backend.core import Bar, Direction, Signal
from backend.core.backtest import FuturesExecutionEngine
from backend.core.signal import OrderStatus


def bar(day, price=100, volume=100, **extra):
    return Bar(symbol="AU0", exchange="SHFE", timeframe="1d", datetime=datetime(2024, 1, 1) + timedelta(days=day),
               open=price, high=price, low=price, close=price, volume=volume, extra=extra)


def order(engine, name, direction, volume):
    return engine.submit(Signal(id=name, strategy="test", symbol="AU0", direction=direction, price=100, volume=volume))


def executor():
    engine = FuturesExecutionEngine(multiplier=10, margin_rate=.08, slippage_per_lot=0, dynamic_slippage=False)
    engine.set_capital(100000)
    return engine


def test_suspended_or_zero_volume_does_not_fill_or_mark():
    engine = executor()
    order(engine, "entry", Direction.LONG, 1)
    engine.on_bar(bar(0))
    ticket = order(engine, "exit", Direction.CLOSE_LONG, 1)
    before = engine.portfolio_value
    assert engine.on_bar(bar(1, price=50, volume=0)) == []
    assert engine.on_bar(bar(2, price=60, volume=100, tradestatus=0)) == []
    assert engine.portfolio_value == before
    assert ticket.status == OrderStatus.ACCEPTED
    assert len(engine.on_bar(bar(3, price=100))) == 1


def test_suspended_bar_never_triggers_strategy_or_new_signal():
    from backend.core import BacktestConfig, BacktestEngine, Strategy
    class Observe(Strategy):
        def __init__(self):
            super().__init__(); self.seen = []
        def on_data(self, value):
            self.seen.append(value.close)
            if value.close == 500:
                self.ctx.emit(Signal(id="bad", strategy="test", symbol="AU0",
                                     direction=Direction.LONG, price=500, volume=1))
    strategy = Observe(); engine = BacktestEngine(BacktestConfig(initial_capital=100000))
    engine.set_strategy(strategy); engine.set_executor(executor())
    engine.set_data([bar(0, 100), bar(1, 500, volume=0), bar(2, 101)])
    engine.run()
    assert strategy.seen == [100, 101]
    assert engine._captured_signals == []


def test_price_limits_only_block_the_relevant_side():
    engine = executor()
    ticket = order(engine, "buy", Direction.LONG, 1)
    assert engine.on_bar(bar(0, price=110, limit_up=110, limit_down=90)) == []
    assert ticket.status == OrderStatus.ACCEPTED
    assert len(engine.on_bar(bar(1, price=100, limit_up=110, limit_down=90))) == 1
    order(engine, "sell", Direction.CLOSE_LONG, 1)
    assert engine.on_bar(bar(2, price=90, limit_up=110, limit_down=90)) == []
    assert len(engine.on_bar(bar(3, price=110, limit_up=110, limit_down=90))) == 1


def test_slippage_never_creates_a_fill_outside_price_limits():
    engine = FuturesExecutionEngine(multiplier=10, slippage_per_lot=2, dynamic_slippage=False)
    engine.set_capital(100000)
    ticket = order(engine, "buy", Direction.LONG, 1)
    assert engine.on_bar(bar(0, price=109.9, limit_up=110, limit_down=90)) == []
    assert ticket.status == OrderStatus.ACCEPTED


def test_multiple_orders_cannot_consume_more_than_bar_volume():
    engine = executor()
    first = order(engine, "a", Direction.LONG, 2)
    second = order(engine, "b", Direction.LONG, 2)
    fills = engine.on_bar(bar(0, volume=3))
    assert [fill.volume for fill in fills] == [2, 1]
    assert first.status == OrderStatus.FILLED and second.status == OrderStatus.PARTIAL
    assert [fill.volume for fill in engine.on_bar(bar(1, volume=3))] == [1]


def test_reversal_waits_for_partial_close_before_opening_opposite_side():
    engine = executor()
    order(engine, "entry", Direction.LONG, 2)
    engine.on_bar(bar(0))
    close = order(engine, "close", Direction.CLOSE_LONG, 2)
    reverse = order(engine, "reverse", Direction.SHORT, 2)
    assert [fill.volume for fill in engine.on_bar(bar(1, volume=1))] == [1]
    assert close.status == OrderStatus.PARTIAL and reverse.status == OrderStatus.ACCEPTED
    assert [fill.volume for fill in engine.on_bar(bar(2, volume=1))] == [1]
    assert close.status == OrderStatus.FILLED and reverse.status == OrderStatus.ACCEPTED
    assert [fill.volume for fill in engine.on_bar(bar(3, volume=2))] == [2]
    assert engine.get_position("AU0").direction == Direction.SHORT


def test_rl_retries_partial_order_and_keeps_original_fee_mapping():
    from backend.gold.ml.rl.env import GoldTradingEnv
    frame = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=5),
                          "close": [100.] * 5, "volume": [10, 10, 1, 10, 10]})
    env = GoldTradingEnv(frame, window_size=1, multiplier=10, commission_per_lot=2, slippage_per_lot=0)
    observed, _, _, first = env.step(1)
    assert first["position"] == 1
    assert observed[-1] == 1
    observed, _, _, second = env.step(0)
    assert second["position"] == 2
    assert second["action_deferred"] and observed[-1] == 0
    assert len(env.execution._fills) == 2
    assert sum(fill.commission for fill in env.execution._fills) == pytest.approx(4)


def test_rl_defers_decisions_on_suspended_observation_and_ignores_bad_price():
    from backend.gold.ml.rl.env import GoldTradingEnv
    frame = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=5),
                          "close": [100., 100., 999., 101., 101.], "volume": [10, 10, 0, 10, 10]})
    env = GoldTradingEnv(frame, window_size=1, multiplier=10, commission_per_lot=0, slippage_per_lot=0)
    observed, _, _, _ = env.step(0)
    assert observed[0] == pytest.approx(0)
    assert observed[-1] == 1
    _, _, _, info = env.step(1)
    assert info["action_deferred"] and info["position"] == 0
    _, _, _, info = env.step(1)
    assert info["position"] == 2


def test_futures_atr_excludes_suspended_bars():
    from backend.core import BacktestEngine
    bars = [bar(0, 100), bar(1, 500, volume=0), bar(2, 101), bar(3, 102)]
    atr = BacktestEngine._calc_futures_atr_series(bars)
    assert atr[2] == 0
    assert atr[3] == pytest.approx(1)


def test_slippage_atr_does_not_use_execution_bars_future_high():
    from backend.core import BacktestEngine
    before = [bar(i) for i in range(4)]
    after = [bar(i) for i in range(4)]
    after[2].high = 200
    original = BacktestEngine._calc_atr_series(before)
    changed = BacktestEngine._calc_atr_series(after)
    assert original[2] == changed[2]
    assert original[3] != changed[3]


def test_market_constraints_survive_gold_and_rl_conversions():
    from backend.gold.core.models import GoldBarData
    from backend.gold.backtest.runner import bars_to_core
    from backend.gold.ml.rl import bars_to_dataframe
    gold = GoldBarData(symbol="AU0", datetime=datetime(2024, 1, 1), open=100, high=100,
                       low=100, close=100, volume=10, tradestatus=0, limit_up=110, limit_down=90)
    core = bars_to_core([gold])[0]
    assert core.extra == {"tradestatus": 0, "limit_up": 110, "limit_down": 90}
    frame = bars_to_dataframe([gold])
    assert frame.loc[0, "tradestatus"] == 0
    assert frame.loc[0, "limit_up"] == 110


def test_rl_indicators_ignore_suspended_bar_before_reopening():
    from backend.gold.core.models import GoldBarData
    from backend.gold.ml.rl import bars_to_dataframe
    bars = [GoldBarData(symbol="AU0", datetime=datetime(2024, 1, 1) + timedelta(days=i),
                        open=100 if i != 25 else 999, high=100 if i != 25 else 999,
                        low=100 if i != 25 else 999, close=100 if i != 25 else 999,
                        volume=0 if i == 25 else 1000) for i in range(45)]
    all_rows = bars_to_dataframe(bars)
    valid_only = bars_to_dataframe([item for i, item in enumerate(bars) if i != 25])
    for column in ("rsi_14", "macd_diff", "atr_ratio", "bb_position", "volume_ma_ratio"):
        assert all_rows.loc[30, column] == pytest.approx(valid_only.loc[29, column])
