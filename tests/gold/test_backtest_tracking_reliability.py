from datetime import datetime
from types import SimpleNamespace

import pytest

from backend.fund_quant.backtest import portfolio_research as portfolios
from backend.fund_quant.factors.research import ResearchService
from backend.gold.adapter import GoldStrategyAdapter


@pytest.mark.parametrize("symbol", ["518800", "159934", "159937", "518850", "518860"])
def test_gold_benchmarks_use_the_selected_product(symbol):
    preset = portfolios.resolve("vol_gold", {"weights": {symbol: 1}})
    rules = ResearchService._declared_rules("vol_gold", preset, None)
    assert rules["hold_gold"].weights == {symbol: 1}
    assert rules["fixed_gold"].weights == {symbol: pytest.approx(.80335896)}


def test_other_asset_can_still_compare_with_gold():
    preset = portfolios.resolve("full_300", {})
    rules = ResearchService._declared_rules("full_300", preset, ["hold_gold"])
    assert rules["hold_gold"].weights == {"518880": 1}


def test_gold_adapter_uses_bar_time_for_generated_signal(monkeypatch):
    stamp = datetime(2023, 4, 5, 15, 0)
    signal = SimpleNamespace(signal_id="x", symbol="AU0", direction="long", price=100,
                             volume=1, stop_loss=None, take_profit=None, confidence=1, reason="test")
    old = SimpleNamespace(_signals=[], on_bar=lambda bar: old._signals.append(signal))
    captured = []
    strategy = GoldStrategyAdapter()
    strategy._old = old
    strategy.ctx = SimpleNamespace(emit=captured.append)
    monkeypatch.setattr("backend.gold.adapter._bar_to_goldbar", lambda bar: bar)
    strategy.on_data(SimpleNamespace(symbol="AU0", datetime=stamp))
    assert captured[0].created_at == stamp


@pytest.mark.parametrize("name", ["trend_gold", "trend_vol_gold"])
def test_trend_presets_follow_selected_gold_etf(name):
    preset = portfolios.resolve(name, {"weights": {"518800": 1}})
    assert preset.trend_symbol == "518800"
    assert preset.risk_symbols == ("518800",)
    rules = ResearchService._declared_rules(name, preset, None)
    assert all(set(rule.weights) == {"518800"} for rule in rules.values())


def test_gold_sma_uses_only_prices_available_on_decision_day():
    from backend.fund_quant.factors.research_data import DailyMarket
    import pandas as pd

    dates = pd.bdate_range("2024-01-01", periods=230)
    prices = list(range(100, 320)) + [40] * 10
    market = DailyMarket({"518880": [dict(date=str(day.date()), open=price, high=price,
                                            low=price, close=price, volume=100000)
                                   for day, price in zip(dates, prices)]})
    strategy = portfolios.SessionTargetWeights()
    strategy.configure(portfolios.resolve("trend_gold"), market)
    assert strategy.targets(dates[219], initial=True) == {"518880": 1}
    assert strategy.targets(dates[229], initial=True) == {"518880": 0}


def test_stale_historical_signal_never_executes(monkeypatch):
    import asyncio
    from datetime import timedelta
    from backend.api import gold_trading as api

    start = datetime(2024, 1, 1)
    bars = [SimpleNamespace(datetime=start + timedelta(days=i), close=500) for i in range(60)]

    async def get_bars(**kwargs):
        return bars

    async def execute(*args):
        raise AssertionError("stale signals must not execute")

    monkeypatch.setattr(api.gateway, "get_bars", get_bars)
    monkeypatch.setattr(api, "_get_domain_adapter", lambda: SimpleNamespace(
        get_available_strategies=lambda: {"trend_following": object}))
    monkeypatch.setattr(api, "_aurora_backtest", lambda *args: {
        "signals": [{"created_at": bars[-2].datetime.isoformat(), "direction": "long"}]})
    monkeypatch.setattr(api, "_execute_signal_to_ctp", execute)
    result = asyncio.run(api.generate_signal("trend_following", "AU0", True))
    assert result["data"]["signal"] is None


def test_walk_forward_never_reports_unknown_metrics_as_zero(monkeypatch):
    import asyncio
    from backend.api import gold_trading as api
    from backend.core.validation import WalkForwardValidator

    async def get_bars(**kwargs):
        return [SimpleNamespace(datetime=datetime(2024, 1, 1))]

    monkeypatch.setattr(api.gateway, "get_bars", get_bars)
    monkeypatch.setattr(api, "_bars_to_core", lambda bars: bars)
    monkeypatch.setattr(WalkForwardValidator, "run", lambda *args: {
        "windows": [{"test_return": .1}], "positive_window_ratio": 100})
    req = api.BacktestRequest(strategy_name="trend_following", method="walk_forward")
    result = asyncio.run(api.run_backtest(req))["data"]
    assert result["report"]["performance"]["total_return"] is None
    assert result["report"]["performance"]["sharpe_ratio"] is None
    assert result["report"]["risk"]["max_drawdown"] is None
    assert result["report"]["cost"]["total_commission"] is None
    assert result["walk_forward"]["positive_window_ratio"] == 100


def test_walk_forward_rejects_empty_windows(monkeypatch):
    import asyncio
    from fastapi import HTTPException
    from backend.api import gold_trading as api
    from backend.core.validation import WalkForwardValidator

    async def get_bars(**kwargs):
        return [SimpleNamespace(datetime=datetime(2024, 1, 1))]

    monkeypatch.setattr(api.gateway, "get_bars", get_bars)
    monkeypatch.setattr(api, "_bars_to_core", lambda bars: bars)
    monkeypatch.setattr(WalkForwardValidator, "run", lambda *args: {"windows": []})
    req = api.BacktestRequest(strategy_name="trend_following", method="walk_forward")
    with pytest.raises(HTTPException) as error:
        asyncio.run(api.run_backtest(req))
    assert error.value.status_code == 400


def test_report_exposes_cost_stress_and_gold_symbols(tmp_path):
    from backend.fund_quant.factors.research_data import DailyMarket
    import pandas as pd

    dates = pd.bdate_range("2025-01-01", periods=8)
    market = DailyMarket({"518800": [dict(date=str(day.date()), open=10, high=10,
                                            low=10, close=10, volume=100000)
                                   for day in dates]})
    service = ResearchService(tmp_path / "research.sqlite3", loader=lambda *args, **kwargs: market)
    report = service.portfolio("hold_gold", {"start": str(dates[0].date()),
                                "end": str(dates[-1].date()), "minimum_fee": .25,
                                "parameters": {"weights": {"518800": 1}}})
    base = report["results"]["hold_gold"]["cost"]
    one_half = report["stress_15"]["hold_gold"]["cost"]
    double = report["stress"]["hold_gold"]["cost"]
    assert base < one_half < double
    assert service.workbench_reports()[0]["symbols"] == ["518800"]


def test_walk_forward_includes_first_test_day_and_excludes_warmup_trades():
    from backend.core.validation import WalkForwardValidator

    class Engine:
        def __init__(self, bars):
            self.bars = bars

        def run(self, *, warmup_bars=0):
            equity = [100.0]
            for bar in self.bars:
                equity.append(equity[-1] * (1.2 if bar == 3 else 1))
            return SimpleNamespace(total_return=equity[-1] / equity[0] - 1, total_trades=len(self.bars) - warmup_bars,
                                   equity_curve=[{"bar": i, "equity": x} for i, x in enumerate(equity)])

    result = WalkForwardValidator(train_window=3, test_window=2, purge_days=0).run(
        list(range(5)), Engine, warmup_bars=2)
    assert result["windows"][0]["test_return"] == pytest.approx(.2)
    assert result["windows"][0]["test_trades"] == 2
    assert result["total_test_trades"] == 2
    assert result["windows"][0]["warmup_trading"] is False


def test_cpcv_refuses_to_publish_leaky_results():
    from backend.core.validation import CPCVValidator
    with pytest.raises(NotImplementedError, match="未来数据泄漏"):
        CPCVValidator().run(list(range(300)), lambda bars: pytest.fail("must not run"))


@pytest.mark.parametrize("name", ["hold_gold", "trend_gold", "trend_vol_gold", "breakout", "momentum"])
def test_gold_paper_chunked_replay_matches_continuous_account(name):
    import math
    import pandas as pd
    from backend.fund_quant.backtest.factor_execution import new_account
    from backend.fund_quant.factors.research_data import DailyMarket
    from backend.fund_quant.factors.research_evaluation import settings
    from backend.fund_quant.backtest.strategy_conditions import freeze_conditions

    def conditional(symbol, label, buy, sell):
        expressions = {"break_buy": "close - lag(max(high,55),1)",
                       "break_sell": "close - lag(min(low,20),1)",
                       "momentum": "0.2*roc(close,63)+0.3*roc(close,126)+0.5*roc(close,252)"}
        def test(key, op):
            return {"factor_id": key, "version": 1, "op": op, "threshold": 0}
        def factor(key, version):
            return {"id": key, "label": key, "formula": expressions[key], "direction": 1}
        rules = freeze_conditions({"buy": {"tests": [test(*buy)]}, "sell": {"tests": [test(*sell)]}}, factor)
        return portfolios.PortfolioPreset(label, {symbol: 1}, "month", conditions=rules)

    dates = pd.bdate_range("2023-01-01", periods=360)
    prices = [10 + i * .01 + 2 * math.sin(i / 13) for i in range(len(dates))]
    market = DailyMarket({"518880": [dict(date=str(day.date()), open=price, high=price * 1.01,
                                             low=price * .99, close=price, volume=100000)
                                    for day, price in zip(dates, prices)]})
    config = settings({"symbols": ["518880"], "initial": 100000, "minimum_fee": .25})
    if name == "breakout":
        preset = conditional("518880", name, ("break_buy", ">="), ("break_sell", "<="))
    elif name == "momentum":
        preset = conditional("518880", name, ("momentum", ">"), ("momentum", "<="))
    else:
        preset = portfolios.resolve(name)
    days = list(dates[260:])
    frozen = str(dates[259].date())
    full = portfolios.run_portfolio(market, config, preset, days, frozen=frozen)
    resumed = new_account(100000)
    for begin in range(0, len(days), 7):
        chunk = days[begin:begin + 7]
        rows = [dict(date=str(day.date()), open=price, high=price * 1.01,
                     low=price * .99, close=price, volume=100000)
                for day, price in zip(dates, prices) if day <= chunk[-1]]
        snapshot = DailyMarket({"518880": rows})
        portfolios.run_portfolio(snapshot, config, preset, chunk, account=resumed, frozen=frozen)
    assert resumed["cash"] == full["cash"]
    assert resumed["positions"] == full["positions"]
    assert resumed["fills"] == full["fills"]
    assert resumed["curve"] == full["curve"]


def test_unbacktested_optimizer_and_out_of_sample_only_pbo_refuse_fake_results():
    from backend.core.validation import ParamOptimizer, calculate_pbo
    with pytest.raises(NotImplementedError, match="真实回测"):
        ParamOptimizer().optimize(None, [1, 2], {"x": [1, 2]})
    with pytest.raises(NotImplementedError, match="样本内"):
        calculate_pbo([[1, 2], [2, 1]])


def test_etf_next_open_fee_slippage_and_equity_match_hand_calculation():
    import pandas as pd
    from backend.fund_quant.backtest.factor_execution import metrics, new_account, queue_targets, step
    from backend.fund_quant.factors.research_data import DailyMarket
    from backend.fund_quant.factors.research_evaluation import settings

    market = DailyMarket({"518880": [
        dict(date="2025-01-02", open=10, high=10, low=10, close=10, volume=100000),
        dict(date="2025-01-03", open=10, high=10.2, low=10, close=10.2, volume=100000),
    ]})
    config = settings({"symbols": ["518880"], "initial": 10000, "commission": .001,
                       "minimum_fee": .25, "slippage": .001})
    config.update(reference_sizing=True, dated_etf_limits=True, liquidation_at=False)
    account = new_account(10000)
    queue_targets(account, "2025-01-02", {"518880": 1})
    step(account, market, pd.Timestamp("2025-01-03"), config, None)
    assert account["positions"] == {"518880": 900}
    assert account["cash"] == pytest.approx(981.99)
    assert metrics(account)["equity"] == pytest.approx(10161.99)
    assert metrics(account)["cost"] == pytest.approx(18.01)
    assert account["fills"][0]["signal"] == "2025-01-02"
    assert account["fills"][0]["day"] == "2025-01-03"


@pytest.mark.parametrize("open_direction, close_direction, exit_price", [
    ("long", "close_long", 110), ("short", "close_short", 90),
])
def test_futures_equity_and_partial_close_release_original_margin(open_direction, close_direction, exit_price):
    from backend.core.backtest import FuturesExecutionEngine
    from backend.core.signal import Direction, Signal

    execution = FuturesExecutionEngine(multiplier=1000, margin_rate=.08, slippage_per_lot=0,
                                       dynamic_slippage=False)
    execution.set_capital(100000)
    def send(identity, direction, price, volume):
        execution.submit(Signal(id=identity, strategy="test", symbol="AU", direction=Direction(direction),
                                price=price, volume=volume))
        execution.on_bar(SimpleNamespace(symbol="AU", close=price, volume=1000, extra={"trading_day": "2025-01-02"}))

    send("open", open_direction, 100, 2)
    execution.on_bar(SimpleNamespace(symbol="AU", close=exit_price, volume=1000))
    assert execution.portfolio_value == pytest.approx(120000)
    send("close1", close_direction, exit_price, 1)
    assert execution.portfolio_value == pytest.approx(120000)
    send("close2", close_direction, exit_price, 1)
    assert execution.portfolio_value == pytest.approx(120000)


def test_native_gold_strategy_signal_contains_decision_bar_time():
    from datetime import timedelta
    from backend.api.gold_trading import _aurora_backtest
    from backend.gold.core.models import GoldBarData

    start = datetime(2025, 1, 1)
    bars = [GoldBarData(symbol="AU0", period="d", datetime=start + timedelta(days=i),
                       open=100 + i, high=101 + i, low=99 + i, close=100 + i, volume=1000)
            for i in range(12)]
    result = _aurora_backtest("trend_following", bars, 1000000,
                              {"ma_periods": [2, 3, 4], "donchian_entry": 3})
    assert result["signals"]
    assert result["signals"][0]["created_at"] == bars[3].datetime.isoformat()


def test_engine_warmup_primes_strategy_without_orders_or_positions():
    from datetime import timedelta
    from backend.core import BacktestEngine, BacktestConfig, EventBus, Bar, Strategy, Signal, Direction
    from backend.core.backtest import FuturesExecutionEngine

    class BuyEveryBar(Strategy):
        def __init__(self):
            super().__init__()
            self.warmup = []
        def on_warmup_data(self, bar):
            self.warmup.append(bar.datetime)
        def on_data(self, bar):
            self.ctx.emit(Signal(id="", strategy="x", symbol="AU", direction=Direction.LONG,
                                 price=bar.close, volume=1))

    start = datetime(2024, 1, 1)
    bars = [Bar(symbol="AU", exchange="SHFE", timeframe="1d", datetime=start + timedelta(days=i),
                open=100, high=101, low=99, close=100, volume=1000) for i in range(4)]
    strategy = BuyEveryBar()
    execution = FuturesExecutionEngine(multiplier=1000, margin_rate=.08, execution_delay=1,
                                       slippage_per_lot=0, dynamic_slippage=False)
    engine = BacktestEngine(BacktestConfig(initial_capital=100000))
    engine.set_event_bus(EventBus()); engine.set_strategy(strategy); engine.set_executor(execution); engine.set_data(bars)
    report = engine.run(warmup_bars=2)
    assert len(strategy.warmup) == 2
    assert report.equity_curve[2]["equity"] == 100000
    assert all(signal.created_at >= bars[2].datetime for signal in engine._captured_signals)
    assert report.total_trades == 1


def test_walk_forward_uses_immediately_prior_bars_without_warmup_trades():
    from datetime import timedelta
    from backend.core import BacktestEngine, BacktestConfig, EventBus, Bar, Strategy, Signal, Direction
    from backend.core.backtest import FuturesExecutionEngine
    from backend.core.validation import WalkForwardValidator

    class StatefulStrategy(Strategy):
        def __init__(self):
            super().__init__(); self.warmup_days = []
        def on_warmup_data(self, bar):
            self.warmup_days.append(bar.datetime)
        def on_data(self, bar):
            self.ctx.emit(Signal(id="", strategy="x", symbol="AU", direction=Direction.LONG,
                                 price=bar.close, volume=1))
    start = datetime(2024, 1, 1)
    bars = [Bar(symbol="AU", exchange="SHFE", timeframe="1d", datetime=start + timedelta(days=i),
                open=100, high=101, low=99, close=100, volume=1000) for i in range(16)]
    engines = []
    def factory(data):
        engine = BacktestEngine(BacktestConfig(initial_capital=100000))
        engine.set_event_bus(EventBus()); engine.set_strategy(StatefulStrategy()); engine.set_data(data)
        engine.set_executor(FuturesExecutionEngine(multiplier=1000, margin_rate=.08, execution_delay=1,
                                                   slippage_per_lot=0, dynamic_slippage=False))
        engines.append(engine)
        return engine
    result = WalkForwardValidator(train_window=10, test_window=5, purge_days=1, embargo_days=2).run(
        bars, factory, warmup_bars=3)
    assert engines[1]._strategy.warmup_days == [bars[i].datetime for i in (8, 9, 10)]
    assert all(signal.created_at >= bars[11].datetime for signal in engines[1]._captured_signals)
    assert result["windows"][0]["test_trades"] == 4
    assert result["windows"][0]["warmup_trading"] is False



def test_gold_mean_reversion_indicator_warmup_never_creates_positions():
    from datetime import timedelta
    from backend.core import BacktestEngine, BacktestConfig, EventBus, Bar
    from backend.core.backtest import FuturesExecutionEngine
    from backend.gold.adapter import _make_wrapper

    strategy = _make_wrapper("mean_reversion")()
    start = datetime(2024, 1, 1)
    prices = [100] * 25 + [70, 70, 70]
    bars = [Bar(symbol="AU", exchange="SHFE", timeframe="1d", datetime=start + timedelta(days=i),
                open=price, high=price + 1, low=price - 1, close=price, volume=1000)
            for i, price in enumerate(prices)]
    before_live = []
    on_data = strategy.on_data
    def observe(bar):
        before_live.append(strategy._old._position)
        on_data(bar)
    strategy.on_data = observe
    engine = BacktestEngine(BacktestConfig(initial_capital=1000000))
    engine.set_event_bus(EventBus()); engine.set_strategy(strategy); engine.set_data(bars)
    engine.set_executor(FuturesExecutionEngine(execution_delay=1, slippage_per_lot=0, dynamic_slippage=False))
    engine.run(warmup_bars=27)
    assert before_live == [0]
    assert all(signal.created_at >= bars[27].datetime for signal in engine._captured_signals)


def test_unsupported_strategy_warmup_fails_closed():
    from datetime import timedelta
    from backend.core import BacktestEngine, BacktestConfig, Bar, Strategy
    class Unsupported(Strategy):
        def on_data(self, bar):
            pass
    start = datetime(2024, 1, 1)
    bars = [Bar(symbol="AU", exchange="SHFE", timeframe="1d", datetime=start + timedelta(days=i),
                open=100, high=101, low=99, close=100, volume=1000) for i in range(2)]
    engine = BacktestEngine(BacktestConfig(initial_capital=100000))
    engine.set_strategy(Unsupported()); engine.set_data(bars)
    with pytest.raises(NotImplementedError, match="无交易预热"):
        engine.run(warmup_bars=1)


def test_historical_and_paper_share_mark_to_market_equity():
    import pandas as pd
    from backend.fund_quant.backtest.portfolio_research import run_portfolio, summary
    from backend.fund_quant.factors.research_data import DailyMarket
    from backend.fund_quant.factors.research_evaluation import settings

    market = DailyMarket({"518880": [
        dict(date="2025-01-02", open=10, high=10, low=10, close=10, volume=100000),
        dict(date="2025-01-03", open=10, high=10, low=10, close=10, volume=100000),
        dict(date="2025-01-06", open=10, high=11, low=10, close=11, volume=100000),
    ]})
    days = [pd.Timestamp("2025-01-03"), pd.Timestamp("2025-01-06")]
    config = settings({"symbols": ["518880"], "initial": 10000, "commission": .001,
                       "minimum_fee": .25, "slippage": .001})
    rule = portfolios.resolve("hold_gold")
    historical = summary(run_portfolio(market, config, rule, days))
    paper = summary(run_portfolio(market, config, rule, days, frozen="2025-01-02"))
    assert historical["equity"] == paper["equity"]
    assert historical["cost"] == paper["cost"]
    assert historical["positions"] == paper["positions"]


def test_cash_contribution_backtest_and_paper_do_not_force_terminal_sale():
    import pandas as pd
    from backend.fund_quant.backtest.portfolio_research import run_portfolio, summary
    from backend.fund_quant.factors.research_data import DailyMarket
    from backend.fund_quant.factors.research_evaluation import settings

    dates = pd.bdate_range("2025-01-02", "2025-03-07")
    symbols = ("510300", "511010", "518880")
    market = DailyMarket({symbol: [dict(date=str(day.date()), open=10, high=10, low=10,
                                        close=10, volume=100000) for day in dates]
                          for symbol in symbols})
    config = settings({"symbols": list(symbols), "initial": 100000, "minimum_fee": .25})
    days = list(dates[1:])
    rule = portfolios.resolve("cash_proportional")
    history = summary(run_portfolio(market, config, rule, days))
    paper = summary(run_portfolio(market, config, rule, days, frozen=str(dates[0].date())))
    assert history["equity"] == paper["equity"]
    assert history["positions"] == paper["positions"]
    assert history["cost"] == paper["cost"]


@pytest.mark.parametrize("engine_type", ["sim", "futures"])
def test_execution_never_fills_a_symbol_using_another_symbols_price(engine_type):
    from backend.core.backtest import FuturesExecutionEngine, SimExecutionEngine
    from backend.core.signal import Signal, Direction
    engine = (SimExecutionEngine() if engine_type == "sim" else
              FuturesExecutionEngine(slippage_per_lot=0, dynamic_slippage=False))
    engine.set_capital(1000000)
    order = engine.submit(Signal(id="x", strategy="test", symbol="AU", direction=Direction.LONG,
                                 price=100, volume=1))
    assert engine.on_bar(SimpleNamespace(symbol="OTHER", close=50)) == []
    assert engine.get_order(order.id).filled_volume == 0
    fills = engine.on_bar(SimpleNamespace(symbol="AU", close=100, volume=1000, extra={"trading_day": "2025-01-02"}))
    assert len(fills) == 1 and fills[0].price == 100


def test_sim_execution_partial_close_realizes_correct_gain():
    from backend.core.backtest import SimExecutionEngine
    from backend.core.signal import Signal, Direction
    engine = SimExecutionEngine()
    engine.set_capital(1000000)
    def order(name, direction, price, volume):
        engine.submit(Signal(id=name, strategy="test", symbol="AU", direction=direction, price=price, volume=volume))
        engine.on_bar(SimpleNamespace(symbol="AU", close=price))
    order("open", Direction.LONG, 100, 2)
    order("close", Direction.CLOSE_LONG, 110, 1)
    pos = engine.get_position("AU")
    assert pos.volume == 1
    assert pos.realized_pnl == pytest.approx(10)


@pytest.mark.parametrize("engine_type", ["sim", "futures"])
def test_execution_rejects_wrong_direction_and_overselling(engine_type):
    from backend.core.backtest import FuturesExecutionEngine, SimExecutionEngine
    from backend.core.signal import Signal, Direction, OrderStatus
    engine = (SimExecutionEngine() if engine_type == "sim" else
              FuturesExecutionEngine(slippage_per_lot=0, dynamic_slippage=False))
    engine.set_capital(1000000)
    def attempt(identity, direction, volume):
        order = engine.submit(Signal(id=identity, strategy="test", symbol="AU", direction=direction,
                                     price=100, volume=volume))
        fills = engine.on_bar(SimpleNamespace(symbol="AU", close=100, volume=1000, extra={"trading_day": "2025-01-02"}))
        return order, fills
    order, fills = attempt("missing", Direction.CLOSE_LONG, 1)
    assert order.status == OrderStatus.REJECTED and fills == []
    _, fills = attempt("open", Direction.LONG, 1)
    assert len(fills) == 1
    for identity, direction, volume in [("opposite", Direction.SHORT, 1),
                                         ("wrong_close", Direction.CLOSE_SHORT, 1),
                                         ("oversell", Direction.CLOSE_LONG, 2)]:
        order, fills = attempt(identity, direction, volume)
        assert order.status == OrderStatus.REJECTED and fills == []
    assert engine.get_position("AU").volume == 1


def test_sim_partial_fills_accumulate_until_order_completes():
    from backend.core.backtest import SimExecutionEngine
    from backend.core.signal import Signal, Direction, OrderStatus
    engine = SimExecutionEngine(fill_ratio=.5)
    engine.set_capital(1000000)
    order = engine.submit(Signal(id="p", strategy="test", symbol="AU", direction=Direction.LONG,
                                 price=100, volume=2))
    first = engine.on_bar(SimpleNamespace(symbol="AU", close=100))
    assert first[0].volume == pytest.approx(1)
    assert order.status == OrderStatus.PARTIAL and order.filled_volume == pytest.approx(1)
    for _ in range(20):
        engine.on_bar(SimpleNamespace(symbol="AU", close=100))
        if order.status == OrderStatus.FILLED:
            break
    assert order.status == OrderStatus.FILLED
    assert order.filled_volume == pytest.approx(2)
    assert engine.get_position("AU").volume == pytest.approx(2)


def test_futures_partial_fills_do_not_report_full_order(monkeypatch):
    import random
    from backend.core.backtest import FuturesExecutionEngine
    from backend.core.signal import Signal, Direction, OrderStatus
    monkeypatch.setattr(random, "random", lambda: .9)
    monkeypatch.setattr(random, "uniform", lambda a, b: .5)
    engine = FuturesExecutionEngine(fill_ratio=.5, slippage_per_lot=0, dynamic_slippage=False)
    engine.set_capital(1000000)
    order = engine.submit(Signal(id="p", strategy="test", symbol="AU", direction=Direction.LONG,
                                 price=100, volume=4))
    first = engine.on_bar(SimpleNamespace(symbol="AU", close=100, volume=1000, extra={"trading_day": "2025-01-02"}))
    assert first[0].volume == 2
    assert order.status == OrderStatus.PARTIAL and order.filled_volume == 2
    engine.on_bar(SimpleNamespace(symbol="AU", close=100, volume=1000, extra={"trading_day": "2025-01-02"}))
    engine.on_bar(SimpleNamespace(symbol="AU", close=100, volume=1000, extra={"trading_day": "2025-01-02"}))
    assert order.status == OrderStatus.FILLED and order.filled_volume == 4
    assert engine.get_position("AU").volume == 4


@pytest.mark.parametrize("ratio", [0, -1, 1.1])
def test_execution_rejects_invalid_fill_ratio(ratio):
    from backend.core.backtest import FuturesExecutionEngine, SimExecutionEngine
    for cls in (FuturesExecutionEngine, SimExecutionEngine):
        with pytest.raises(ValueError, match="成交比例"):
            cls(fill_ratio=ratio)


def test_generic_backtest_uses_next_bar_and_does_not_repeat_unrealized_gain():
    from datetime import timedelta
    from backend.core import BacktestEngine, BacktestConfig, EventBus, Bar, Strategy, Signal, Direction
    from backend.core.backtest import SimExecutionEngine

    class BuyAndClose(Strategy):
        def __init__(self):
            super().__init__(); self.count = 0
        def on_data(self, bar):
            direction = {0: Direction.LONG, 3: Direction.CLOSE_LONG}.get(self.count)
            self.count += 1
            if direction:
                self.ctx.emit(Signal(id="", strategy="test", symbol="AU", direction=direction,
                                     price=bar.close, volume=2))
    start = datetime(2024, 1, 1)
    bars = [Bar(symbol="AU", exchange="TEST", timeframe="1d", datetime=start + timedelta(days=i),
                open=price, high=price, low=price, close=price, volume=1000)
            for i, price in enumerate([100, 110, 120, 130, 140])]
    engine = BacktestEngine(BacktestConfig(initial_capital=10000))
    engine.set_event_bus(EventBus()); engine.set_strategy(BuyAndClose()); engine.set_data(bars)
    execution = SimExecutionEngine(); engine.set_executor(execution)
    report = engine.run()
    assert [fill.price for fill in execution._fills] == [110, 140]
    assert [point["equity"] for point in report.equity_curve] == pytest.approx([10000,10000,10000,10020,10040,10060])
    assert report.final_equity == pytest.approx(10060)


def test_real_gold_strategy_walk_forward_has_no_warmup_fills():
    from datetime import timedelta
    from backend.api.gold_trading import _create_engine
    from backend.core import Bar
    from backend.core.validation import WalkForwardValidator

    start = datetime(2024, 1, 1)
    bars = [Bar(symbol="AU0", exchange="SHFE", timeframe="1d", datetime=start + timedelta(days=i),
                open=100 + i, high=101 + i, low=99 + i, close=100 + i, volume=1000) for i in range(40)]
    engines = []
    def factory(data):
        engine = _create_engine("trend_following", data, 1000000,
                                {"ma_periods": [2, 3, 4], "donchian_entry": 3})
        engines.append(engine)
        return engine
    result = WalkForwardValidator(train_window=20, test_window=5, purge_days=1, embargo_days=2).run(
        bars, factory, warmup_bars=8)
    assert result["n_windows"] > 0
    for window, test_engine in zip(result["windows"], engines[1::2]):
        assert not window["warmup_trading"]
        assert all(signal.created_at >= test_engine._data[window["warmup_bars"]].datetime
                   for signal in test_engine._captured_signals)
        assert window["test_trades"] == len(test_engine._execution._fills)


def test_cpcv_api_fails_before_fetching_market_data(monkeypatch):
    import asyncio
    from fastapi import HTTPException
    from backend.api import gold_trading as api
    async def forbidden(*args, **kwargs):
        pytest.fail("unavailable CPCV must not fetch market data")
    monkeypatch.setattr(api.gateway, "get_bars", forbidden)
    with pytest.raises(HTTPException) as error:
        asyncio.run(api.cpcv_backtest("trend_following", 6, .25, 1000000, 60))
    assert error.value.status_code == 503
    assert "未来数据泄漏" in error.value.detail
