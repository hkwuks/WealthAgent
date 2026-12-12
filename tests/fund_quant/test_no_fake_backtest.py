import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from backend.api import fund_quant


@pytest.mark.parametrize("available", [set(), {"A"}])
def test_backtest_rejects_missing_fund_nav_instead_of_generating_data(monkeypatch, available):
    monkeypatch.setattr(fund_quant, "get_nav_history", lambda code, *args: [{"date": "2024-01-01", "nav": 1}] if code in available else [])
    saved = []
    monkeypatch.setattr(fund_quant, "save_backtest_result", saved.append)
    with pytest.raises(ValueError, match="缺少所选基金的历史净值"):
        fund_quant._run_backtest_sync({"strategy_name": "all_weather_aurora", "fund_codes": ["A", "B"],
                                       "start_date": "2024-01-01", "end_date": "2024-01-02"})
    assert saved == []


def test_aurora_rejects_partial_fund_data(monkeypatch):
    from backend.fund_quant.data import storage
    monkeypatch.setattr(fund_quant, "validate_strategy_funds", lambda *args: [])
    monkeypatch.setattr(storage, "get_nav_histories", lambda *args: {"A": [{"date": "2024-01-01", "nav": 1}]})
    req = fund_quant.VectorizedBacktestRequest(fund_codes=["A", "B"], start_date="2024-01-01",
                                               end_date="2024-01-02", strategy_name="all_weather_aurora")
    with pytest.raises(HTTPException) as error:
        fund_quant._run_aurora_backtest(req, [])
    assert error.value.status_code == 400
    assert "B" in error.value.detail


@pytest.mark.parametrize("walk_forward", [False, True])
def test_nav_based_workbench_rejects_listed_fund_before_running(monkeypatch, walk_forward):
    from backend.api import funds
    from backend.fund_quant.data import storage

    monkeypatch.setattr(funds, "load_funds_from_file", AsyncMock(return_value=[
        {"fund_code": "518880", "market_type": "on_exchange", "trade_mode": "t0"},
        {"fund_code": "000001", "market_type": "off_exchange", "trade_mode": "t1"},
    ]))
    monkeypatch.setattr(storage, "get_nav_histories", lambda *args: pytest.fail("ETF loaded as NAV"))
    monkeypatch.setattr(fund_quant, "_run_fund_walk_forward", lambda *args: pytest.fail("ETF evaluated as NAV"))
    args = dict(fund_codes=["518880", "000001"], start_date="2024-01-01", end_date="2024-02-01",
                strategy_name="all_weather_aurora")
    with pytest.raises(HTTPException) as error:
        if walk_forward:
            asyncio.run(fund_quant.walk_forward_backtest(fund_quant.WalkForwardRequest(**args)))
        else:
            asyncio.run(fund_quant.run_aurora_backtest(fund_quant.VectorizedBacktestRequest(**args)))
    assert error.value.status_code == 400
    assert error.value.detail["fund_codes"] == ["518880"]
    assert "研究策略模拟与回测" in error.value.detail["message"]


def test_index_backtest_does_not_preload_future_tracking_error(monkeypatch):
    from backend.fund_quant.data import storage
    monkeypatch.setattr(fund_quant, "get_nav_history", lambda *args: [
        {"date": "2024-01-01", "nav": 1}, {"date": "2024-01-02", "nav": 1.1}])
    monkeypatch.setattr(storage, "get_fund_meta", lambda *args: pytest.fail("current metadata preload"))
    monkeypatch.setattr(storage, "get_nav_histories", lambda *args: pytest.fail("future tracking error preload"))
    monkeypatch.setattr(fund_quant, "_equal_weight_benchmark_return", lambda *args: None)
    saved = []
    monkeypatch.setattr(fund_quant, "save_backtest_result", saved.append)
    fund_quant._run_backtest_sync({"strategy_name": "index_selection_aurora", "fund_codes": ["A"],
                                  "start_date": "2024-01-01", "end_date": "2024-01-02"})
    assert any("跟踪误差" in warning for warning in saved[0].warnings)


def test_background_comparison_marks_the_requested_id_failed(monkeypatch):
    import asyncio
    saved = []
    def fail(_):
        raise ValueError("missing data")
    monkeypatch.setattr(fund_quant, "_run_backtest_sync", fail)
    monkeypatch.setattr(fund_quant, "save_backtest_result", saved.append)
    config = {"backtest_id": "comparison-id", "strategy_name": "all_weather_aurora",
              "fund_codes": ["A"], "start_date": "2024-01-01", "end_date": "2024-01-02"}
    assert asyncio.run(fund_quant._run_backtest_async(config)) == "comparison-id"
    assert saved[0].backtest_id == "comparison-id"
    assert saved[0].status == "failed"
