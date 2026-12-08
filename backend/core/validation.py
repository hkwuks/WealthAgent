"""验证层 — WalkForwardValidator + CPCVValidator + ParamOptimizer"""
from __future__ import annotations

import itertools
import random
from dataclasses import dataclass, field
from typing import Any


@dataclass
class WalkForwardReport:
    train_metrics: list[dict] = field(default_factory=list)
    test_metrics: list[dict] = field(default_factory=list)
    avg_test_return: float = 0.0
    avg_test_sharpe: float = 0.0
    stability: float = 0.0  # 各窗口收益的一致性（低波动 = 高稳定性）


@dataclass
class CPCVReport:
    """Combinatorial Purged Cross-Validation 报告"""
    folds: list[dict] = field(default_factory=list)
    avg_return: float = 0.0
    avg_sharpe: float = 0.0
    std_sharpe: float = 0.0


@dataclass
class ParamTrial:
    params: dict
    metric: float  # 优化目标值


@dataclass
class OptimizationReport:
    best_params: dict = field(default_factory=dict)
    best_score: float = 0.0
    trials: list[ParamTrial] = field(default_factory=list)


class WalkForwardValidator:
    """Walk-Forward 分析 — 带 Purging + Embargo

    >>> v = WalkForwardValidator(train_window=5, test_window=2, embargo_days=1, purge_days=0)
    >>> windows = list(v._split(list(range(20))))
    >>> len(windows)
    4
    >>> all(len(w["train"]) == 4 for w in windows)
    True
    >>> all(len(w["test"]) == 2 for w in windows)
    True
    """

    def __init__(self, train_window: int = 252, test_window: int = 20,
                 purge_days: int = 1, embargo_days: int = 0, step_size: int | None = None,
                 expanding: bool = False, complete_only: bool = False):
        if train_window <= 0 or test_window <= 0 or (step_size is not None and step_size <= 0):
            raise ValueError("训练、测试和步长必须大于零")
        if purge_days < 0 or embargo_days < 0:
            raise ValueError("隔离和清洗长度不能为负数")
        self.train_window = train_window
        self.test_window = test_window
        self.purge_days = purge_days
        self.embargo_days = embargo_days
        self.step_size = step_size if step_size is not None else test_window
        self.expanding = expanding
        self.complete_only = complete_only

    def _split(self, data: list) -> list[dict]:
        """生成训练/测试窗口（基础分割，含 Embargo）"""
        windows = []
        step = self.step_size
        for i in range(self.train_window, len(data), step):
            train_end = i - self.embargo_days
            if train_end <= 0:
                continue
            test_start = i + self.purge_days
            test_end = min(test_start + self.test_window, len(data))
            if test_end <= test_start:
                continue
            if self.complete_only and test_end - test_start < self.test_window:
                continue
            windows.append({
                "train": data[0 if self.expanding else i - self.train_window:train_end],
                "test": data[test_start:test_end],
                "test_start": test_start,
            })
        return windows

    def validate(self, strategy_cls, bars: list, params: dict | None = None) -> WalkForwardReport:
        """执行 Walk-Forward 验证（基础 — 只返回窗口元数据分割）"""
        windows = self._split(bars)
        report = WalkForwardReport()

        for w in windows:
            report.train_metrics.append({
                "train_size": len(w["train"]),
                "train_start": str(w["train"][0]) if w["train"] else "",
            })
            report.test_metrics.append({
                "test_size": len(w["test"]),
                "test_start": str(w["test"][0]) if w["test"] else "",
            })

        return report

    def run(self, bars: list, engine_factory, warmup_bars: int = 60) -> dict:
        """完整 Walk-Forward 回测执行

        Args:
            bars: 全量 K 线数据
            engine_factory: callable(bar_slice) -> BacktestEngine（已配置策略+执行引擎）
            warmup_bars: 测试阶段前端附加的预热 bar 数（用于 MA/R 等指标计算）

        Returns:
            {windows, 聚合指标}
        """
        import numpy as np
        windows = self._split(bars)
        grouped = bool(bars and isinstance(bars[0], (list, tuple)))
        def flatten(items):
            return [bar for session in items for bar in session] if grouped else items

        results = []
        for w in windows:
            train_bars = flatten(w["train"])
            test_bars = flatten(w["test"])

            # 训练阶段
            train_engine = engine_factory(train_bars)
            train_report = train_engine.run()

            # 测试阶段（前端附加预热数据）
            test_start = w["test_start"]
            warmup = flatten(bars[max(0, test_start - warmup_bars):test_start])
            combined = warmup + test_bars
            test_engine = engine_factory(combined)
            test_report = test_engine.run(warmup_bars=len(warmup))

            warmup_len = len(warmup)
            test_equity = [e for e in test_report.equity_curve if e["bar"] > warmup_len]

            baseline = next((e["equity"] for e in test_report.equity_curve if e["bar"] == warmup_len), None)
            if baseline is None or baseline <= 0 or not test_equity:
                raise ValueError("测试期缺少有效的期初或期末权益，无法计算收益")
            test_return = test_equity[-1]["equity"] / baseline - 1

            window_result = {
                "train_bars": len(train_bars),
                "test_bars": len(test_bars),
                "warmup_bars": len(warmup),
                "train_return": train_report.total_return,
                "test_return": test_return,
                "train_trades": train_report.total_trades,
                "test_trades": test_report.total_trades,
                "warmup_trading": False,
                "train_equity": train_report.equity_curve,
                "test_equity": test_equity,
            }
            if grouped:
                window_result["test_start"] = str(w["test"][0][0].date)
                window_result["test_end"] = str(w["test"][-1][0].date)
                window_result["benchmark_anchor"] = str(bars[w["test_start"] - 1][0].date)
            results.append(window_result)

        # 聚合
        test_returns = [r["test_return"] for r in results]
        n = len(test_returns)
        return {
            "method": "walk_forward",
            "warning": None,
            "n_windows": n,
            "avg_test_return": round(float(np.mean(test_returns)), 4) if test_returns else 0,
            "std_test_return": round(float(np.std(test_returns)), 4) if n > 1 else 0,
            "positive_window_ratio": round(sum(1 for r in test_returns if r > 0) / n * 100, 1) if n else 0,
            "total_test_trades": sum(r["test_trades"] for r in results),
            "windows": results,
        }


class CPCVValidator:
    """Combinatorial Purged Cross-Validation

    >>> c = CPCVValidator(n_splits=4, test_size=0.25)
    >>> folds = list(c._split(list(range(100))))
    >>> len(folds)
    4
    >>> all(len(f["test"]) > 0 for f in folds)
    True
    """

    unavailable_reason = "CPCV 暂不可用：原实现存在未来数据泄漏，且不能计算有效 PBO"

    def __init__(self, n_splits: int = 6, test_size: float = 0.2,
                 purge_days: int = 1, embargo_days: int = 0):
        self.n_splits = n_splits
        self.test_size = test_size
        self.purge_days = purge_days
        self.embargo_days = embargo_days

    def _split(self, data: list) -> list[dict]:
        """生成 CPCV 折"""
        n = len(data)
        test_n = max(1, int(n * self.test_size))
        folds = []
        for i in range(self.n_splits):
            test_start = i * test_n
            if test_start >= n:
                break
            test_end = min(test_start + test_n, n)
            folds.append({
                "train": data[:test_start] + data[test_end:],
                "test": data[test_start:test_end],
            })
        return folds

    def validate(self, strategy_cls, bars: list, params: dict | None = None) -> CPCVReport:
        folds = self._split(bars)
        report = CPCVReport()
        for f in folds:
            report.folds.append({
                "train_size": len(f["train"]),
                "test_size": len(f["test"]),
            })
        return report

    def run(self, bars: list, engine_factory, warmup_bars: int = 60) -> dict:
        """Reject invalid CPCV results until temporal isolation and PBO are implemented."""
        raise NotImplementedError(self.unavailable_reason)


class ParamOptimizer:
    """参数优化器 — 网格搜索 + 回测执行"""

    def __init__(self, validator: WalkForwardValidator | None = None):
        self._validator = validator

    def _grid(self, param_grid: dict) -> list[dict]:
        """生成参数网格"""
        keys = param_grid.keys()
        values = param_grid.values()
        for combo in itertools.product(*values):
            yield dict(zip(keys, combo))

    def optimize(self, strategy_cls, bars: list, param_grid: dict,
                 metric_fn: callable | None = None) -> OptimizationReport:
        """Reject parameter selection based only on window lengths."""
        raise NotImplementedError("参数优化需运行真实回测，请使用 optimize_run 并单独验证样本外")

    def optimize_run(self, bars: list, engine_factory,
                     param_grid: dict, metric_fn: callable | None = None) -> dict:
        """网格搜索最优参数 — 执行实际回测

        Args:
            bars: 全量数据
            engine_factory: callable(bar_slice, params) -> BacktestEngine
            param_grid: {param_name: [value1, value2, ...]}
            metric_fn: callable(BacktestReport) -> float, 默认取 total_return

        Returns:
            {best_params, best_score, trials}
        """
        import numpy as np

        trials = []
        for params in self._grid(param_grid):
            engine = engine_factory(bars, params)
            report = engine.run()
            score = metric_fn(report) if metric_fn else report.total_return

            trials.append({
                "params": params,
                "score": round(float(score), 6),
                "total_return": report.total_return,
                "total_trades": report.total_trades,
                "equity_curve": report.equity_curve,
            })

        scores = [t["score"] for t in trials]
        best_idx = int(np.argmax(scores)) if scores else -1

        return {
            "best_params": trials[best_idx]["params"] if best_idx >= 0 else {},
            "best_score": trials[best_idx]["score"] if best_idx >= 0 else 0,
            "n_trials": len(trials),
            "avg_score": round(float(np.mean(scores)), 6) if scores else 0,
            "trials": trials,
        }


# ── PBO 过拟合概率 ──

def calculate_pbo(path_rank_matrix: list[list[float]]) -> dict:
    """PBO requires in-sample selection and corresponding out-of-sample ranks."""
    raise NotImplementedError("缺少样本内选择结果，不能仅凭样本外收益矩阵计算 PBO")


def demo():
    """验证层自检"""
    data = list(range(100))

    # WalkForward
    v = WalkForwardValidator(train_window=20, test_window=5)
    wf_report = v.validate(None, data)
    assert len(wf_report.train_metrics) > 0
    print(f"[validation] ✅ WF: {len(wf_report.train_metrics)} windows")

    # CPCV
    c = CPCVValidator(n_splits=5, test_size=0.2)
    cv_report = c.validate(None, data)
    assert len(cv_report.folds) > 0
    print(f"[validation] ✅ CPCV: {len(cv_report.folds)} folds")

    # ParamOptimizer
    opt = ParamOptimizer(v)
    grid = {"threshold": [0.01, 0.02, 0.05], "window": [10, 20]}
    from backend.core import BacktestEngine, BacktestConfig, EventBus, Bar, Strategy, StrategyRegistry, Signal, Direction, SimExecutionEngine
    from datetime import datetime, timedelta
    start = datetime(2026, 1, 1)
    bars = [Bar(symbol="TEST", exchange="DEMO", timeframe="1d",
                datetime=start + timedelta(days=i), open=float(100+i%20), high=float(101+i%20),
                low=float(99+i%20), close=float(100+i%20), volume=1000) for i in range(100)]

    @StrategyRegistry.register("demo_cpcv")
    class C(Strategy):
        def on_data(self, data):
            if data.close > 110:
                self.ctx.emit(Signal(id="", strategy="demo_cpcv", symbol=data.symbol,
                                     direction=Direction.LONG, price=data.close, volume=1))

    def mk_engine(bs):
        cfg = BacktestConfig(initial_capital=100000)
        e = BacktestEngine(cfg)
        e.set_event_bus(EventBus())
        e.set_strategy(C())
        e.set_executor(SimExecutionEngine())
        e.set_data(bs)
        return e

    # ── ParamOptimizer.optimize_run 端到端自检 ──
    def mk_param_engine(bs, params):
        inst = C()
        inst.params = params
        cfg = BacktestConfig(initial_capital=100000)
        e = BacktestEngine(cfg)
        e.set_event_bus(EventBus())
        e.set_strategy(inst)
        e.set_executor(SimExecutionEngine())
        e.set_data(bs)
        return e

    opt_run = opt.optimize_run(bars, mk_param_engine, {"dummy": [1, 2]})
    assert opt_run["n_trials"] == 2
    print(f"[validation] ✅ ParamOptimizer.optimize_run: {opt_run['n_trials']} trials, "
          f"best_score={opt_run['best_score']:.4f}")

    print("[validation] ✅ 验证层通过")


if __name__ == "__main__":
    demo()
