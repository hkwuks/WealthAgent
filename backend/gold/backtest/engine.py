import numpy as np

from backend.gold.core.models import (
    GoldBarData,
)
from backend.gold.strategy.base import StrategyBase
from backend.gold.core.config import GoldSettings


class Backtester:
    """事件驱动回测引擎"""

    def __init__(self, config: GoldSettings = None):
        self.config = config or GoldSettings()

    def run(self, strategy: StrategyBase, bars: list[GoldBarData],
            capital: float = None, params: dict = None,
            method: str = "simple") -> dict:
        """
        运行回测。

        Args:
            method: "simple" — 一次性回测（默认，有 look-ahead 风险）
                    "walk_forward" — 滚动窗口回测（Purging+Embargo，ML策略推荐）
                    自动: ML 策略默认走 walk_forward，其他走 simple
        """
        strategy_name = getattr(strategy, 'strategy_name', '')
        is_ml = strategy_name in ('ml_predictor',)
        effective_method = method if method != 'auto' else ('walk_forward' if is_ml else 'simple')
        capital = capital or self.config.backtest_capital

        if effective_method == 'walk_forward':
            return self._run_walk_forward(strategy.__class__, bars, capital, params)

        from backend.gold.backtest.runner import bars_to_core, run_gold_engine
        core_bars = bars_to_core(bars)
        engine = self.create_engine(strategy, core_bars, capital, params)
        return {"strategy": strategy_name, **run_gold_engine(engine, core_bars, strategy_name, capital,
                                                               risk_free_rate=self.config.risk_free_rate)}

    def create_engine(self, strategy, core_bars, capital, params=None):
        from backend.core import BacktestConfig, BacktestEngine, EventBus, RiskPipeline
        from backend.gold.adapter import GoldDomainAdapter, GoldStrategyAdapter

        params = dict(params or {})
        execution_config = {"fill_ratio": params.pop("fill_ratio", 1.0),
                            "execution_delay": params.pop("execution_delay", 1),
                            "multiplier": self.config.au_multiplier, "margin_rate": self.config.au_margin_rate,
                            "slippage_per_lot": self.config.backtest_slippage_per_lot}
        commission = strategy.commission_per_lot
        cost_config = {"open_commission": commission if commission is not None else self.config.backtest_commission_per_lot,
                       "close_commission": commission if commission is not None else self.config.backtest_commission_per_lot,
                       "close_today_commission": self.config.backtest_close_commission_per_lot}
        strategy.set_context(None)
        strategy._signals = []
        wrapper = GoldStrategyAdapter()
        wrapper.name = getattr(strategy, "strategy_name", "")
        wrapper._old = strategy
        wrapper.params = params
        adapter = GoldDomainAdapter()
        engine = BacktestEngine(BacktestConfig(initial_capital=capital, timeframe="1d"))
        engine.set_event_bus(EventBus())
        engine.set_strategy(wrapper)
        engine.set_executor(adapter.create_executor(execution_config))
        engine.set_cost_model(adapter.create_cost_model(cost_config))
        risk = RiskPipeline()
        for check in adapter.default_risk_checks():
            risk.add(check)
        engine.set_risk(risk)
        engine.set_data(core_bars)
        return engine

    def _run_walk_forward(self, strategy_cls: type[StrategyBase],
                          bars: list[GoldBarData], capital: float,
                          params: dict = None) -> dict:
        from backend.gold.backtest.walk_forward import WalkForwardValidator

        result = WalkForwardValidator(capital=capital, config=self.config).validate(strategy_cls, bars, params=params)
        return {"strategy": strategy_cls.__name__, "walk_forward": result,
                **({"error": result["error"]} if "error" in result else {})}

    @staticmethod
    def _calc_atr_series(bars: list[GoldBarData], period: int = 14) -> list[float]:
        """计算 ATR 序列，用于动态滑点"""
        if len(bars) < 2:
            return [0.0] * len(bars)

        trs = []
        for i in range(1, len(bars)):
            h, l, pc = bars[i].high, bars[i].low, bars[i-1].close
            tr = max(h - l, abs(h - pc), abs(l - pc))
            trs.append(tr)

        atr_values = [0.0] * len(bars)
        for i in range(len(bars)):
            if i == 0:
                continue
            window = trs[max(0, i - period):i]
            atr_values[i] = sum(window) / len(window) if window else 0.0
        return atr_values
