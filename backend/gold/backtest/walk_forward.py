"""
黄金滚动验证使用核心引擎；CPCV 在核心实现完成前不可用。
"""

import numpy as np

from backend.gold.core.models import GoldBarData
from backend.gold.strategy.base import StrategyBase
from backend.gold.backtest.engine import Backtester
from backend.gold.core.config import GoldSettings


class WalkForwardValidator:
    """Walk-Forward 回测验证 — 带 Purging + Embargo 的滚动窗口。

    时间线:
      |---- Train ----|--Embargo--|--Purge--|--Test--|
                       ↑ 去掉尾部    ↑ 去掉头部
    """

    def __init__(
        self,
        train_window: int = 252,
        test_window: int = 20,
        embargo_days: int = 20,
        purge_days: int = 1,
        capital: float = 1_000_000,
        config: GoldSettings = None,
    ):
        self.train_window = train_window
        self.test_window = test_window
        self.embargo_days = embargo_days
        self.purge_days = purge_days
        self.capital = capital
        self.config = config or GoldSettings()

    def validate(
        self,
        strategy_cls: type[StrategyBase],
        bars: list[GoldBarData],
        params: dict = None,
    ) -> dict:
        """Run fixed-parameter rolling windows through the core validator."""
        from backend.core.validation import WalkForwardValidator as CoreValidator
        from backend.gold.backtest.runner import bars_to_core

        if len(bars) < self.train_window + self.test_window:
            return {"error": "数据不足，无法执行滚动验证"}
        core_bars = bars_to_core(bars)
        backtester = Backtester(config=self.config)
        validator = CoreValidator(train_window=self.train_window, test_window=self.test_window,
                                  purge_days=self.purge_days, embargo_days=self.embargo_days)
        try:
            result = validator.run(core_bars,
                lambda segment: backtester.create_engine(strategy_cls(), segment, self.capital, params),
                warmup_bars=max(60, self.embargo_days * 2))
        except (ValueError, NotImplementedError) as error:
            return {"error": str(error)}
        if not result["windows"]:
            return {"error": "无有效窗口"}
        windows = [{"train_bars": w["train_bars"], "test_bars": w["test_bars"],
                    "total_return_pct": w["test_return"] * 100, "sharpe_ratio": None,
                    "max_drawdown_pct": None, "win_rate": None, "trade_count": w["test_trades"],
                    "trades": [], "signals": []} for w in result["windows"]]
        output = self._aggregate(windows)
        output["warning"] = "固定参数滚动验证；没有进行样本内参数选择"
        return output

    @staticmethod
    def _aggregate(windows: list[dict]) -> dict:
        returns = [w.get("total_return_pct") or 0 for w in windows]
        sharpes = [w["sharpe_ratio"] for w in windows if w.get("sharpe_ratio") is not None]

        # 稀疏窗口保护 — 窗口/交易太少时聚合指标不可靠
        total_trades = sum(w.get("trade_count", 0) for w in windows)
        n_tested = sum(1 for w in windows if (w.get("trade_count") or 0) > 0)
        avg_trades_per_window = total_trades / len(windows) if windows else 0.0
        insufficient = len(windows) < 5 or total_trades < 10
        reason_parts = []
        if len(windows) < 5:
            reason_parts.append(f"窗口数 {len(windows)} < 5")
        if total_trades < 10:
            reason_parts.append(f"总交易数 {total_trades} < 10")
        insufficiency_reason = "; ".join(reason_parts) if reason_parts else ""

        result = {
            "method": "walk_forward",
            "n_windows": len(windows),
            "avg_return_pct": round(np.mean(returns), 2),
            "std_return_pct": round(np.std(returns), 2),
            "min_return_pct": round(min(returns), 2),
            "max_return_pct": round(max(returns), 2),
            "avg_sharpe": round(np.mean(sharpes), 2) if sharpes else None,
            "std_sharpe": round(np.std(sharpes), 2) if sharpes else None,
            "positive_window_ratio": round(
                sum(1 for r in returns if r > 0) / len(returns) * 100, 1
            ),
            "total_trades": total_trades,
            "windows": windows,
            "aggregated_equity_pct": None,
            # 稀疏数据元数据
            "insufficient": insufficient,
            "insufficiency_reason": insufficiency_reason,
            "avg_trades_per_window": round(avg_trades_per_window, 2),
            "windows_with_trades": n_tested,
        }
        # 不统计超额但需报告的不确定性: 平均每窗口交易数太少 → 均值/比率不可信
        if insufficient:
            result["statistical_warning"] = (
                "样本不足: " + (insufficiency_reason or "窗口样本过少")
            )
        return result


class CPCVValidator:
    """CPCV is unavailable until the core implementation prevents leakage."""

    def __init__(self, n_groups=6, k_test=2, embargo_days=20, purge_days=1, capital=1_000_000, config=None):
        self.n_groups = n_groups
        self.k_test = k_test

    def validate(self, strategy_cls, bars, params=None):
        from backend.core.validation import CPCVValidator as CoreValidator
        return {"error": CoreValidator.unavailable_reason}
