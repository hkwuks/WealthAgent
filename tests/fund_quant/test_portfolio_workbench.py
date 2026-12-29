from datetime import datetime
import json

from fastapi.testclient import TestClient
import pandas as pd
import pytest

from backend.api import factor_research
from backend.core import BacktestEngine, StrategyRegistry
from backend.fund_quant.backtest.factor_execution import new_account
from backend.fund_quant.backtest.portfolio_research import PortfolioPreset, run_portfolio, summary
from backend.fund_quant.factors.research import ResearchService
from backend.fund_quant.factors.research_data import DailyMarket, EXCHANGE_TZ, MarketLoader
from backend.fund_quant.factors.research_methods import ResearchMethods


def prices(symbols, last="2025-03-10"):
    dates = pd.bdate_range("2024-09-01", last)
    return DailyMarket({symbol: [
        dict(date=day.date().isoformat(), open=price, close=price, high=price, low=price, volume=100000)
        for i, day in enumerate(dates)
        for price in [round(1 + .001 * i + .004 * (i % 2), 3)]
    ] for symbol in symbols})


def test_target_replay_preserves_cash_and_retries_next_valid_open(monkeypatch):
    market = prices(["510300", "518880"])
    start = pd.Timestamp("2025-01-02")
    prior = market.frames["510300"].at[pd.Timestamp("2025-01-01"), "close"]
    market.bars["510300"][start]["limit_up"] = market.bars["510300"][start]["open"]
    buy_day = pd.Timestamp("2025-01-03")
    assert buy_day in market.calendar
    config = dict(initial=50000, commission=.0003, minimum_fee=5, slippage=.0001)
    sessions = [day for day in market.calendar if start <= day <= pd.Timestamp("2025-01-06")]
    calls = []
    run = BacktestEngine.run_sessions

    def record(self, days, execute, **kwargs):
        calls.append(type(self))
        return run(self, days, execute, **kwargs)

    monkeypatch.setattr(BacktestEngine, "run_sessions", record)
    rule = PortfolioPreset("targets", {"510300": .50, "518880": .40}, "once")
    out = summary(run_portfolio(market, config, rule, sessions))
    assert calls == [BacktestEngine]
    assert StrategyRegistry.get("session_target_weights").name == "session_target_weights"
    assert out["blocked"] == [dict(day="2025-01-02", signal="2025-01-01", symbol="510300",
                                   reason="price_limit_or_guard")]
    assert {row["symbol"]: row["day"] for row in out["fills"]} == {"510300": "2025-01-03", "518880": "2025-01-02"}
    gold_trade = next(row for row in out["fills"] if row["symbol"] == "518880")
    assert gold_trade["quantity"] == int(50000 * .4 / prior / 100) * 100
    assert gold_trade["cost"] == round(max(5, gold_trade["amount"] * .0003), 2)
    assert all(row["cash"] >= 0 for row in out["curve"])


def test_paper_and_history_use_same_month_boundary_without_duplicate_orders():
    market = prices(["510300"])
    rule = PortfolioPreset("half", {"510300": .5}, "month")
    config = dict(initial=50000, commission=.0003, minimum_fee=5, slippage=.0001)
    sessions = [day for day in market.calendar if "2025-01-29" <= day.date().isoformat() <= "2025-02-04"]
    asof = "2025-01-28"
    full = run_portfolio(market, config, rule, sessions, frozen=asof)
    cut = sessions.index(pd.Timestamp("2025-01-31")) + 1
    partial = prices(["510300"], "2025-01-31")
    following = {day: market.calendar[market.calendar.index(day) + 1] for day in sessions[:cut]}
    state = run_portfolio(partial, config, rule, sessions[:cut], account=new_account(50000), frozen=asof,
                          next_sessions=following)
    assert state["pending"]["signal"] == "2025-01-31"
    run_portfolio(market, config, rule, sessions[cut:], account=state, frozen=asof)
    assert state == full
    run_portfolio(market, config, rule, [], account=state, frozen=asof)
    assert state == full


def test_workbench_api_reopens_report_and_freezes_paper(tmp_path, monkeypatch):
    from backend.main import app

    now = [datetime(2025, 3, 4, 16, tzinfo=EXCHANGE_TZ)]
    service = ResearchService(tmp_path / "test.sqlite", loader=lambda s, **kwargs: prices(s),
                              clock=lambda: now[0], methods=ResearchMethods(tmp_path),
                              calendar_loader=lambda day, **kwargs: (pd.Timestamp(day) + pd.offsets.BDay()).date())
    monkeypatch.setattr(factor_research, "service", lambda: service)
    client = TestClient(app)
    prefix = "/api/fund-quant/factor-research"
    catalog = client.get(prefix + "/workbench").json()["data"]
    assert "vol_gold" in [row["id"] for row in catalog["strategies"]]
    assert next(row for row in catalog["methods"] if row["id"] == "passive_queue")["missing"]
    payload = {"start": "2025-01-02", "end": "2025-03-03"}
    invalid = client.post(prefix + "/workbench/strategies/half_300",
                          json={**payload, "parameters": {"weights": {"510300": 1.1}}})
    assert invalid.status_code == 422
    missing = client.post(prefix + "/workbench/methods/passive_queue", json={})
    assert missing.status_code == 422 and "排队" in missing.json()["detail"]
    report = client.post(prefix + "/workbench/strategies/half_300", json=payload).json()["data"]
    key = report["id"]
    assert client.get(prefix + f"/reports/{key}").json()["data"] == report
    assert report["stress"]["half_300"]["cost"] > report["results"]["half_300"]["cost"]
    track = client.post(prefix + "/tracks", json={"report_id": key}).json()["data"]
    assert not client.get(prefix + "/tracks").json()["data"]
    assert track["actual_cash"] == 0 and track["rules"]["half_300"]["weights"] == {"510300": .5}
    now[0] = datetime(2025, 3, 7, 16, tzinfo=EXCHANGE_TZ)
    path = prefix + f"/tracks/{track['id']}/run"
    first = client.post(path).json()["data"]
    assert first["last_day"] == "2025-03-07"
    assert first["results"]["half_300"]["fills"][0]["signal"] == "2025-03-04"
    snapshot = first["results"]["half_300"]
    assert "annual_return" not in snapshot
    assert 0 < snapshot["current_weights_pct"]["510300"] < 100
    assert first == client.post(path).json()["data"]


def test_monthly_volatility_requires_complete_history_and_ignores_future():
    market = prices(["510500"])
    rule = PortfolioPreset("volatility", {"510500": 1}, "month", 60)
    config = dict(initial=50000, commission=.0003, minimum_fee=5, slippage=.0001)
    limit = pd.Timestamp("2025-02-05")
    days = [day for day in market.calendar if pd.Timestamp("2025-01-02") <= day <= limit]
    first = summary(run_portfolio(market, config, rule, days))
    alternate = prices(["510500"])
    alternate.frames["510500"].loc[alternate.frames["510500"].index > limit, "close"] *= 10
    second = summary(run_portfolio(alternate, config, rule, days))
    assert first == second
    assert first["fills"]
    oldest = market.calendar[:40]
    assert not summary(run_portfolio(market, config, rule, oldest))["fills"]


def test_510500_older_exchange_conversion_is_used_without_vendor_action_table(tmp_path):
    def row(day, op, close):
        return dict(date=day, open=op, close=close, low=min(op, close), high=max(op, close), volume=10000)

    bars = [row("2015-04-10", 2.24, 2.24), row("2015-04-15", 8, 8)]
    (tmp_path / "510500.json").write_text(json.dumps(dict(source="public", rows=bars)), encoding="utf-8")
    loaded = MarketLoader(tmp_path)(["510500"])
    stamp = pd.Timestamp("2015-04-15")
    assert loaded.bars["510500"][stamp]["split"] == pytest.approx(.28032483)
    assert loaded.open_return("510500", pd.Timestamp("2015-04-10"), stamp) < .1
    assert loaded.source["510500"].endswith("dated_exchange_action")

@pytest.mark.parametrize("old_weight", [1.0, .5])
@pytest.mark.parametrize("sale_block", ["limit_down", "missing_bar"])
def test_blocked_sale_keeps_unfunded_purchase_until_sale_succeeds(old_weight, sale_block):
    from backend.fund_quant.backtest.factor_execution import queue_targets, step
    from backend.fund_quant.factors.research_evaluation import settings

    dates = ["2025-01-29", "2025-01-30", "2025-01-31", "2025-02-03", "2025-02-04"]
    rows = [dict(date=d, open=10., high=10., low=10., close=10., volume=1000000.) for d in dates]
    market = DailyMarket({"159937": rows, "518880": rows})
    config = settings({"symbols": ["159937", "518880"], "initial": 10000,
                       "commission": .00005, "minimum_fee": .1, "slippage": 0})
    config.update(retry_targets=True, reference_sizing=True, dated_etf_limits=True, liquidation_at=False)
    account = new_account(config["initial"])
    queue_targets(account, "2025-01-29", {"159937": 0., "518880": old_weight})
    step(account, market, pd.Timestamp("2025-01-30"), config, None)
    step(account, market, pd.Timestamp("2025-01-31"), config, {"159937": 1., "518880": 0.})
    if sale_block == "missing_bar":
        market.bars["518880"].pop(pd.Timestamp("2025-02-03"))
    else:
        market.bars["518880"][pd.Timestamp("2025-02-03")]["limit_down"] = 10.
    step(account, market, pd.Timestamp("2025-02-03"), config, None)
    assert set(account["pending"]["sales"]) == {"159937", "518880"}
    step(account, market, pd.Timestamp("2025-02-04"), config, None)
    assert account["positions"].get("518880", 0) == 0
    assert account["positions"].get("159937", 0) >= 900
    assert account["pending"] is None
    assert account["cash"] >= 0


def test_cash_shortage_without_blocked_sale_does_not_retry_forever():
    from backend.fund_quant.backtest.factor_execution import queue_targets, step
    from backend.fund_quant.factors.research_evaluation import settings

    dates = ["2025-01-29", "2025-01-30"]
    rows = [dict(date=d, open=10., high=10., low=10., close=10., volume=1000000.) for d in dates]
    market = DailyMarket({"159937": rows})
    config = settings({"symbols": ["159937"], "initial": 1000, "minimum_fee": 5, "slippage": 0})
    config.update(retry_targets=True, reference_sizing=True, dated_etf_limits=True, liquidation_at=False)
    account = new_account(config["initial"])
    queue_targets(account, "2025-01-29", {"159937": 1.})
    step(account, market, pd.Timestamp("2025-01-30"), config, None)
    assert account["pending"] is None
    assert account["positions"] == {}
    assert account["blocked"][0]["reason"] == "cash_or_lot"


def test_portfolio_snapshot_annualizes_flow_adjusted_returns_without_mutating_account():
    from copy import deepcopy
    from backend.fund_quant.factors.research import ResearchService
    from backend.fund_quant.backtest.factor_execution import new_account

    account = new_account(1000)
    account["curve"] = [{"equity": 2100}] * 252
    account["cash_summary"] = {"invested": 2000, "net_return": .05}
    original = deepcopy(account)
    snapshot = ResearchService._portfolio_track({
        "strategy": "cash", "accounts": {"cash": account},
        "rules": {"cash": {"label": "monthly", "cash_mode": "proportional"}},
    })
    assert snapshot["results"]["cash"]["annual_return"] == pytest.approx(.05)
    assert account == original


def test_empty_fund_pool_never_counts_unrelated_signals(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from backend.api import fund_quant, funds
    from backend.fund_quant.portfolio.tracker import portfolio_tracker

    monkeypatch.setattr(portfolio_tracker, "get_status", lambda: {"positions": {}})
    monkeypatch.setattr(portfolio_tracker, "get_extended_status", lambda _: {})
    read_signals = Mock(return_value=[{"fund_code": "000001", "direction": "buy"}])
    monkeypatch.setattr(fund_quant, "get_signals", read_signals)
    monkeypatch.setattr(funds, "load_funds_from_file", AsyncMock(return_value=[]))
    assert asyncio.run(fund_quant.portfolio_status())["data"]["signal_count"] == {"buy": 0, "sell": 0, "hold": 0}
    read_signals.assert_not_called()
