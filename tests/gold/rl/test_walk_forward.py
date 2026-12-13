"""测试RL Walk-Forward验证"""
from dataclasses import replace

import pytest
import numpy as np
import pandas as pd
from backend.gold.ml.rl.walk_forward import RLWalkForwardValidator, FoldResult


@pytest.fixture(autouse=True)
def isolated_model_directory(monkeypatch, tmp_path):
    monkeypatch.setattr("backend.gold.ml.rl.walk_forward._ensure_model_dir", lambda: str(tmp_path))


def _make_synthetic_df(n=500):
    """生成模拟K线DataFrame"""
    np.random.seed(42)
    closes = 4000 + np.cumsum(np.random.randn(n) * 10)
    df = pd.DataFrame({
        "date": pd.date_range("2024-01-01", periods=n, freq="D"),
        "open": closes * 0.999,
        "high": closes * 1.005,
        "low": closes * 0.995,
        "close": closes,
        "volume": np.random.randint(1000, 10000, n),
    })
    for col in ["rsi_14", "macd_diff", "atr_ratio", "bb_position", "volume_ma_ratio", "hv_ratio"]:
        df[col] = np.random.randn(n) * 0.1
    for col in ["tick_count", "buy_ratio", "vol_imbalance", "spread"]:
        df[col] = np.random.randn(n) * 0.1
    for col in ["DXY_change", "US10Y_change", "VIX_value", "gold_dxy_ratio"]:
        df[col] = np.random.randn(n) * 0.01
    return df


class TestRLWalkForwardValidator:
    def test_init(self):
        v = RLWalkForwardValidator(n_splits=3, train_ratio=0.7, embargo_days=10)
        assert v.n_splits == 3
        assert v.train_ratio == 0.7
        assert v.embargo_days == 10

    def test_insufficient_data(self):
        df = _make_synthetic_df(50)
        v = RLWalkForwardValidator(n_splits=3, train_ratio=0.7)
        result = v.validate(df)
        assert "error" in result

    def test_summary_before_validate(self):
        v = RLWalkForwardValidator(n_splits=3)
        s = v.summary()
        assert "error" in s

    def test_early_stop_reports_actual_window_and_is_excluded(self, monkeypatch):
        import backend.gold.ml.rl.walk_forward as module

        class FixedAgent:
            def __init__(self, **kwargs):
                pass

            def train_on_env(self, *args, **kwargs):
                return {"iterations": []}

            def save(self, *args, **kwargs):
                pass

            def get_action(self, *args, **kwargs):
                return 1, 0., 0.

        monkeypatch.setattr(module, "PPOAgent", FixedAgent)
        prices = [100.] * 151 + [200., 20., 50.] + [60.] * 66
        dates = pd.bdate_range("2024-01-01", periods=len(prices))
        df = pd.DataFrame({"date": dates, "open": prices, "high": prices, "low": prices,
                           "close": prices, "volume": [10000] * len(prices)})
        validator = RLWalkForwardValidator()
        stopped = validator._run_fold(0, df, 100, 120, 220, "test")

        assert stopped.termination_reason == "max_drawdown"
        assert not stopped.completed
        assert stopped.evaluation_start == str(dates[150].date())
        assert stopped.evaluation_end == str(dates[152].date())
        assert stopped.evaluated_bars == 2
        assert stopped.planned_evaluation_bars == 69
        assert stopped.ending_position == 2
        assert stopped.pending_order is False

        only_stopped = validator._aggregate([stopped])
        assert only_stopped["completed_splits"] == 0
        assert only_stopped["partial_splits"] == 1
        assert only_stopped["oos_avg_return_pct"] is None
        assert only_stopped["positive_return_ratio"] is None
        assert only_stopped["folds"][0]["equity_basis"] == "mark_to_market"
        assert only_stopped["folds"][0]["ending_position"] == 2
        assert only_stopped["folds"][0]["evaluation_end"] == str(dates[152].date())

        completed = replace(stopped, fold_index=1, completed=True, termination_reason="end_of_data",
                            oos_return_pct=7., oos_sharpe=1., oos_max_dd_pct=2.)
        mixed = validator._aggregate([stopped, completed])
        assert mixed["completed_splits"] == mixed["partial_splits"] == 1
        assert mixed["oos_avg_return_pct"] is None
        assert validator._aggregate([completed])["oos_avg_return_pct"] == 7.

    def test_complete_fold_records_prewarm_and_marked_position(self, monkeypatch):
        import backend.gold.ml.rl.walk_forward as module

        class FixedAgent:
            def __init__(self, **kwargs):
                pass

            def train_on_env(self, *args, **kwargs):
                return {"iterations": []}

            def save(self, *args, **kwargs):
                pass

            def get_action(self, *args, **kwargs):
                return 1, 0., 0.

        monkeypatch.setattr(module, "PPOAgent", FixedAgent)
        dates = pd.bdate_range("2024-01-01", periods=220)
        df = pd.DataFrame({"date": dates.strftime("%Y-%m-%d"), "close": [100.] * 220,
                           "volume": [10000] * 220})
        validator = RLWalkForwardValidator()
        complete = validator._run_fold(0, df, 100, 120, 220, "test")
        assert complete.completed
        assert complete.termination_reason == "end_of_data"
        assert complete.evaluation_start == str(dates[150].date())
        assert complete.evaluation_end == complete.planned_evaluation_end == str(dates[219].date())
        assert complete.evaluated_bars == complete.planned_evaluation_bars == 69
        assert complete.ending_position == 2
        result = validator._aggregate([complete])
        assert result["completed_splits"] == 1
        assert result["partial_splits"] == 0
        assert result["folds"][0]["equity_basis"] == "mark_to_market"

    def test_complete_fold_discloses_unfilled_order(self, monkeypatch):
        import backend.gold.ml.rl.walk_forward as module

        class LastOrderAgent:
            def __init__(self, **kwargs):
                self.calls = 0

            def train_on_env(self, *args, **kwargs):
                return {"iterations": []}

            def save(self, *args, **kwargs):
                pass

            def get_action(self, *args, **kwargs):
                self.calls += 1
                return (1 if self.calls == 69 else 0), 0., 0.

        monkeypatch.setattr(module, "PPOAgent", LastOrderAgent)
        dates = pd.bdate_range("2024-01-01", periods=220)
        df = pd.DataFrame({"date": dates, "close": [100.] * 220,
                           "volume": [10000] * 219 + [0]})
        fold = RLWalkForwardValidator()._run_fold(0, df, 100, 120, 220, "test")
        assert fold.completed
        assert fold.ending_position == 0
        assert fold.pending_order is True
        assert RLWalkForwardValidator._aggregate([fold])["folds"][0]["pending_order"] is True

    def test_fold_result_dataclass(self):
        fr = FoldResult(
            fold_index=0, train_start=0, train_end=100,
            test_start=200, test_end=300,
            train_bars=100, test_bars=100,
            oos_return_pct=5.0, oos_sharpe=1.5, oos_max_dd_pct=-10.0,
            oos_win_rate=60.0, oos_trades=10, oos_volatility=15.0,
            termination_reason="end_of_data", completed=True, evaluation_start="2024-01-01",
            evaluation_end="2024-04-09", planned_evaluation_end="2024-04-09", evaluated_bars=69,
            planned_evaluation_bars=69, ending_position=1, pending_order=False,
        )
        assert fr.fold_index == 0
        assert fr.oos_sharpe == 1.5
        assert fr.training_loss == []

    @pytest.mark.slow
    def test_validate_structure(self):
        df = _make_synthetic_df(500)
        v = RLWalkForwardValidator(
            n_splits=2, train_ratio=0.7, embargo_days=5,
            rl_train_kwargs={"n_iterations": 1, "n_steps": 64},
        )
        result = v.validate(df)
        assert "error" not in result, result.get("error", "")
        assert "n_splits" in result
        assert "oos_avg_sharpe" in result
        assert "folds" in result
        assert all("rlwf_fold_" not in fold["model_path"] for fold in result["folds"])

    @pytest.mark.slow
    def test_summary_after_validate(self):
        df = _make_synthetic_df(500)
        v = RLWalkForwardValidator(
            n_splits=2, train_ratio=0.7, embargo_days=5,
            rl_train_kwargs={"n_iterations": 1, "n_steps": 64},
        )
        v.validate(df)
        s = v.summary()
        assert "oos_avg_sharpe" in s
