from datetime import datetime, timedelta
from types import SimpleNamespace
from backend.core import Bar
from backend.gold.adapter import RLStrategy
import numpy as np
import pandas as pd
import pytest


def test_rl_signal_waits_until_session_end_and_uses_actual_position():
    signals = []
    execution = SimpleNamespace(has_pending=lambda symbol: False, get_position=lambda symbol: None)
    strategy = RLStrategy()
    strategy.ctx = SimpleNamespace(execution=execution, emit=signals.append, portfolio_value=1000000)
    strategy._ready = True
    strategy._trainer = object()
    strategy._model_predict = lambda: 2
    start = datetime(2024, 1, 1)
    for i in range(31):
        bar = Bar(symbol="AU0", exchange="SHFE", timeframe="1d", datetime=start + timedelta(days=i),
                  open=100, high=101, low=99, close=100, volume=1000)
        strategy.on_data(bar)
    assert signals == []
    strategy.on_session_end(bar.datetime.date())
    assert len(signals) == 1
    assert signals[0].volume == 2
    # A rejected order must not make the strategy believe it holds a position.
    strategy.on_session_end(bar.datetime.date())
    assert len(signals) == 2
    execution.has_pending = lambda symbol: True
    strategy.on_session_end(bar.datetime.date())
    assert len(signals) == 2


def test_rl_signal_fills_on_later_bar_in_unified_engine():
    from backend.core import BacktestEngine, BacktestConfig, Strategy
    from backend.core.backtest import FuturesExecutionEngine
    strategy = RLStrategy()
    def initialize(ctx):
        Strategy.on_init(strategy, ctx)
        strategy._ready = True
        strategy._trainer = object()
    strategy.on_init = initialize
    strategy._model_predict = lambda: 1
    prices = [100] * 31 + [110, 120]
    start = datetime(2024, 1, 1)
    bars = [Bar(symbol="AU0", exchange="SHFE", timeframe="1d", datetime=start + timedelta(days=i),
                open=p, high=p, low=p, close=p, volume=1000) for i, p in enumerate(prices)]
    executor = FuturesExecutionEngine(execution_delay=0, slippage_per_lot=0, dynamic_slippage=False)
    engine = BacktestEngine(BacktestConfig(initial_capital=1000000))
    engine.set_strategy(strategy); engine.set_data(bars); engine.set_executor(executor)
    engine.run()
    assert engine._captured_signals[0].created_at == bars[30].datetime
    assert executor.get_position("AU0").avg_price == 110


def test_rl_training_matches_unified_engine_fills_and_equity():
    from backend.core import BacktestEngine, BacktestConfig, Strategy, Signal, Direction
    from backend.core.backtest import FuturesExecutionEngine
    from backend.gold.adapter import FuturesCostModel
    from backend.gold.ml.rl.env import GoldTradingEnv
    prices = [100., 101., 103., 102.]
    dates = pd.date_range("2024-01-01", periods=4)
    data = pd.DataFrame({"date": dates, "close": prices, "volume": [1000] * len(dates)})
    env = GoldTradingEnv(data, window_size=1, multiplier=10, commission_per_lot=2,
                         slippage_per_lot=1)
    env.step(1)
    env.step(0)
    class Fixed(Strategy):
        def __init__(self):
            super().__init__(); self.index = -1
        def on_data(self, bar):
            self.index += 1; self.bar = bar
        def on_session_end(self, date):
            if self.index in (1, 2):
                direction = Direction.LONG if self.index == 1 else Direction.CLOSE_LONG
                self.ctx.emit(Signal(id=str(self.index), strategy="fixed", symbol="AU0",
                                     direction=direction, price=self.bar.close, volume=2))
    bars = [Bar(symbol="AU0", exchange="SHFE", timeframe="1d", datetime=d.to_pydatetime(),
                open=p, high=p, low=p, close=p, volume=1000) for d, p in zip(dates, prices)]
    executor = FuturesExecutionEngine(multiplier=10, execution_delay=0, slippage_per_lot=1,
                                      dynamic_slippage=False)
    engine = BacktestEngine(BacktestConfig(initial_capital=1000000))
    engine.set_strategy(Fixed()); engine.set_data(bars); engine.set_executor(executor)
    engine.set_cost_model(FuturesCostModel(open_commission=2, close_commission=2, close_today_commission=2))
    report = engine.run()
    assert env.equity_curve[1:] == pytest.approx([x["equity"] for x in report.equity_curve[-2:]])
    assert [(f.price, f.volume) for f in env.execution._fills] == [(f.price, f.volume) for f in executor._fills]


def test_rl_training_rejected_order_does_not_create_position():
    from backend.gold.ml.rl.env import GoldTradingEnv
    data = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=4), "close": [100.] * 4, "volume": [1000] * 4})
    env = GoldTradingEnv(data, window_size=1, multiplier=1000, initial_capital=1,
                         commission_per_lot=2, slippage_per_lot=1)
    _, _, _, info = env.step(1)
    assert info["position"] == 0
    assert info["equity"] == pytest.approx(1)


def test_win_rate_counts_both_entry_and_exit_fees():
    from backend.gold.ml.rl.env import GoldTradingEnv
    data = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=4),
                         "close": [100., 100., 100., 100.2], "volume": [1000] * 4})
    env = GoldTradingEnv(data, window_size=1, multiplier=10, commission_per_lot=2, slippage_per_lot=0)
    env.step(1); env.step(0)
    assert env.execution.get_net_closed_trades()[0]["net_pnl"] == pytest.approx(-4)
    assert env.get_metrics()["win_rate_pct"] == 0
    from backend.gold.backtest.runner import run_gold_engine
    bars = [SimpleNamespace(datetime=d.to_pydatetime(), close=p) for d, p in zip(data.date, data.close)]
    report = SimpleNamespace(equity_curve=[{"equity": value} for value in env.equity_curve])
    engine = SimpleNamespace(run=lambda: report, _execution=env.execution, _captured_signals=[])
    result = run_gold_engine(engine, bars, "fixed", env.initial_capital)
    assert result["report"]["performance"]["win_rate"] == 0


def test_partial_closes_allocate_open_fee_once():
    from backend.gold.ml.rl.env import GoldTradingEnv
    data = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=5),
                         "close": [100., 100., 100., 101., 102.], "volume": [1000] * 5})
    env = GoldTradingEnv(data, window_size=1, multiplier=10, commission_per_lot=2, slippage_per_lot=0)
    env.step(2); env.step(1); env.step(0)
    trades = env.execution.get_net_closed_trades()
    assert [trade["net_pnl"] for trade in trades] == pytest.approx([12, 32])
    assert sum(trade["net_pnl"] for trade in trades) == pytest.approx(env.cumulative_pnl)


def test_win_rate_is_unknown_without_any_closed_trades():
    from backend.gold.ml.rl.env import GoldTradingEnv
    from backend.gold.backtest.runner import run_gold_engine
    data = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=4), "close": [100.] * 4, "volume": [1000] * 4})
    env = GoldTradingEnv(data, window_size=1)
    env.step(0)
    bars = [SimpleNamespace(datetime=d.to_pydatetime(), close=p) for d, p in zip(data.date, data.close)]
    report = SimpleNamespace(equity_curve=[{"equity": value} for value in env.equity_curve])
    engine = SimpleNamespace(run=lambda: report, _execution=env.execution, _captured_signals=[])
    assert env.get_metrics()["win_rate_pct"] is None
    assert run_gold_engine(engine, bars, "fixed", env.initial_capital)["report"]["performance"]["win_rate"] is None


def test_unsettled_or_repeated_fees_fail_closed():
    from backend.core import Signal, Direction
    from backend.core.backtest import FuturesExecutionEngine
    executor = FuturesExecutionEngine(multiplier=10, slippage_per_lot=0, dynamic_slippage=False)
    executor.set_capital(10000)
    executor.submit(Signal(id="buy", strategy="test", symbol="AU0", direction=Direction.LONG, price=100, volume=2))
    bar = Bar(symbol="AU0", exchange="SHFE", timeframe="1d", datetime=datetime(2024, 1, 1),
              open=100, high=100, low=100, close=100, volume=1000)
    fill = executor.on_bar(bar)[0]
    with pytest.raises(ValueError, match="未完整结算"):
        executor.get_net_closed_trades()
    executor.settle_fill_cost(fill, 1)
    with pytest.raises(ValueError, match="已经结算"):
        executor.settle_fill_cost(fill, 1)


def test_rl_predict_uses_current_engine_position(monkeypatch):
    from backend.gold.ml import rl
    from backend.core import Direction
    data = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=33), "close": [100.] * 33, "volume": [1000] * 33})
    monkeypatch.setattr(rl, "bars_to_dataframe", lambda bars: data)
    seen = []
    agent = SimpleNamespace(get_action=lambda obs, deterministic: (seen.append(obs.copy()) or 0, 0., 0.),
                            reset_history=lambda: None)
    strategy = RLStrategy()
    strategy._bars = [SimpleNamespace(symbol="AU0")] * 33
    strategy._trainer = SimpleNamespace(config={}, agent=agent)
    position = SimpleNamespace(volume=2, direction=Direction.SHORT)
    strategy.ctx = SimpleNamespace(execution=SimpleNamespace(get_position=lambda symbol: position), portfolio_value=1000000)
    strategy._model_predict()
    assert len(seen) == 1
    assert seen[0][16:19].tolist() == [0., 1., 0.]


def test_training_and_strategy_match_partial_resize_and_reversal():
    from backend.core import BacktestEngine, BacktestConfig, Strategy
    from backend.core.backtest import FuturesExecutionEngine
    from backend.gold.adapter import FuturesCostModel
    from backend.gold.ml.rl.env import GoldTradingEnv
    dates = pd.date_range("2024-01-01", periods=35)
    prices = [100.] * 31 + [102., 104., 103., 101.]
    data = pd.DataFrame({"date": dates, "close": prices, "volume": [1000] * len(dates)})
    env = GoldTradingEnv(data, multiplier=10, commission_per_lot=2, slippage_per_lot=1)
    for action in (1, 2, 7, 0):
        env.step(action)
    strategy = RLStrategy()
    def initialize(ctx):
        Strategy.on_init(strategy, ctx)
        strategy._ready = True; strategy._trainer = object()
    strategy.on_init = initialize
    targets = iter((2, 4, -2, 0, 0))
    strategy._model_predict = lambda: next(targets)
    bars = [Bar(symbol="AU0", exchange="SHFE", timeframe="1d", datetime=d.to_pydatetime(),
                open=p, high=p, low=p, close=p, volume=1000) for d, p in zip(dates, prices)]
    execution = FuturesExecutionEngine(multiplier=10, execution_delay=0, slippage_per_lot=1, dynamic_slippage=False)
    engine = BacktestEngine(BacktestConfig(initial_capital=1000000))
    engine.set_strategy(strategy); engine.set_data(bars); engine.set_executor(execution)
    engine.set_cost_model(FuturesCostModel(open_commission=2, close_commission=2, close_today_commission=2))
    report = engine.run()
    assert env.equity_curve[1:] == pytest.approx([x["equity"] for x in report.equity_curve[-4:]])
    assert [(f.price, f.volume) for f in env.execution._fills] == [(f.price, f.volume) for f in execution._fills]


@pytest.mark.parametrize("model_type", ["mlp", "lstm"])
def test_signal_replay_is_deterministic_and_isolated(monkeypatch, model_type):
    from backend.gold.ml import rl
    from backend.gold.ml.rl.agent import PPOAgent
    data = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=45), "close": np.linspace(100, 102, 45), "volume": [1000] * 45})
    monkeypatch.setattr(rl, "bars_to_dataframe", lambda bars: data)
    trainer = rl.RLTrainer()
    trainer.agent = PPOAgent(obs_dim=30, n_actions=12, hidden_dim=16,
                             model_type=model_type, history_len=3, device="cpu")
    first = trainer.generate_signal([object()] * len(data))
    second = trainer.generate_signal([object()] * len(data))
    assert first == second
    probs = first["signal"]
    assert probs["long_prob"] + probs["short_prob"] + probs["hold_prob"] == pytest.approx(1, abs=.0002)


def test_signal_replay_observes_latest_close(monkeypatch):
    from backend.gold.ml import rl
    from backend.gold.ml.rl.agent import PPOAgent
    data = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=34), "close": [100.] * 33 + [110.], "volume": [1000] * 34})
    monkeypatch.setattr(rl, "bars_to_dataframe", lambda bars: data)
    trainer = rl.RLTrainer()
    trainer.agent = PPOAgent(obs_dim=30, n_actions=12, hidden_dim=16, device="cpu")
    seen = []
    original = trainer.agent.get_action
    def observe(obs, deterministic=False):
        seen.append(obs.copy())
        return original(obs, deterministic)
    trainer.agent.get_action = observe
    trainer.generate_signal([object()] * len(data))
    assert seen[-1][0] == pytest.approx(.1)
