import asyncio
import csv
from io import StringIO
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


@pytest.mark.parametrize(("handler", "request_type"), [
    (fund_quant.run_aurora_backtest, fund_quant.VectorizedBacktestRequest),
    (fund_quant.walk_forward_backtest, fund_quant.WalkForwardRequest),
    (fund_quant.run_backtest, fund_quant.BacktestRequest),
    (fund_quant.compare_backtests, fund_quant.BacktestRequest),
    (fund_quant.backtest_param_scan, fund_quant.ParamScanRequest),
])
def test_nav_based_workbench_rejects_listed_fund_before_running(monkeypatch, handler, request_type):
    from backend.api import funds
    from backend.fund_quant.data import storage

    monkeypatch.setattr(funds, "load_funds_from_file", AsyncMock(return_value=[
        {"fund_code": "518880", "market_type": "on_exchange", "trade_mode": "t0"},
        {"fund_code": "000001", "market_type": "off_exchange", "trade_mode": "t1"},
    ]))
    monkeypatch.setattr(storage, "get_nav_histories", lambda *args: pytest.fail("ETF loaded as NAV"))
    monkeypatch.setattr(fund_quant, "_run_fund_walk_forward", lambda *args: pytest.fail("ETF evaluated as NAV"))
    monkeypatch.setattr(fund_quant, "get_nav_history", lambda *args: pytest.fail("ETF loaded as NAV"))
    monkeypatch.setattr(fund_quant, "save_backtest_result", lambda *args: pytest.fail("ETF queued as NAV"))
    args = dict(fund_codes=["518880", "000001"], start_date="2024-01-01", end_date="2024-02-01",
                strategy_name="all_weather_aurora")
    with pytest.raises(HTTPException) as error:
        asyncio.run(handler(request_type(**args)))
    assert error.value.status_code == 400
    assert error.value.detail["fund_codes"] == ["518880"]
    assert "研究策略模拟与回测" in error.value.detail["message"]


def test_legacy_net_value_backtest_rejects_etf_outside_managed_funds(monkeypatch):
    from backend.api import funds
    monkeypatch.setattr(funds, "load_funds_from_file", AsyncMock(return_value=[]))
    req = fund_quant.BacktestRequest(fund_codes=["518880"], start_date="2024-01-01",
                                     end_date="2024-02-01", strategy_name="trend_following_aurora")
    with pytest.raises(HTTPException) as error:
        asyncio.run(fund_quant.run_backtest(req))
    assert error.value.detail["fund_codes"] == ["518880"]


def test_aurora_response_contains_after_fee_equal_weight_buy_and_hold(monkeypatch):
    from backend.api import funds
    from backend.fund_quant import adapter
    from backend.fund_quant.data import storage

    codes = ["000001", "000002"]
    monkeypatch.setattr(funds, "load_funds_from_file", AsyncMock(return_value=[
        {"fund_code": code, "market_type": "off_exchange", "trade_mode": "t1",
         "subscription_confirm_days": 1}
        for code in codes
    ]))
    monkeypatch.setattr(storage, "get_nav_histories", lambda *args: {
        code: [{"date": f"2024-01-0{index}", "nav": nav} for index, nav in enumerate(values, 1)]
        for code, values in zip(codes, [(1, 2, 4, 4), (1, 4, 4, 2)])
    })

    class SubscriptionCost:
        def calc(self, _signal, fill):
            return fill.price * fill.volume * .01

    monkeypatch.setattr(adapter, "FundCostModelAdapter", SubscriptionCost)
    req = fund_quant.VectorizedBacktestRequest(fund_codes=codes, start_date="2024-01-01",
                                               end_date="2024-01-04", initial_capital=1000,
                                               strategy_name="trend_following_aurora")
    result = asyncio.run(fund_quant.run_aurora_backtest(req))["data"]
    # Each sleeve starts with 500, buys at the confirmation day's NAV and holds those units.
    assert result["benchmark"]["total_return"] == pytest.approx(round(1.25 / 1.01 - 1, 4))
    assert result["benchmark"]["max_drawdown"] > 0


def test_backtest_csv_exports_dated_equity_and_preserves_zero(monkeypatch):
    monkeypatch.setattr(fund_quant, "get_backtest_result", lambda _: {"equity_curve": [
        {"bar": 0, "equity": 100}, {"date": "2024-01-02", "equity": 123.45},
        {"date": "2024-01-03", "equity": 0}, {"date": "2024-01-04", "total_value": 20},
    ]})
    response = asyncio.run(fund_quant.export_backtest("synthetic", "csv"))
    assert list(csv.reader(StringIO(response.body.decode()))) == [
        ["date", "total_value"], ["2024-01-02", "123.45"], ["2024-01-03", "0"], ["2024-01-04", "20"],
    ]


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
