from types import SimpleNamespace

from backend.core import BacktestConfig, BacktestEngine, Direction, FundNavPoint, Signal, Strategy
from backend.core.backtest import SimExecutionEngine, FuturesExecutionEngine, T1ExecutionEngine
from backend.api.gold_trading import _create_engine
from backend.api.fund_quant import VectorizedBacktestRequest, WalkForwardRequest, run_vectorized_backtest
from fastapi import HTTPException
import asyncio
import pytest
from backend.fund_quant.factors import research_data
from backend.gold.backtest.sensitivity import SensitivityAnalyzer
from backend.core.factor.expression import Expression
from backend.fund_quant.factors.research_evaluation import PreparedFactor
from backend.fund_quant.factors.research import ResearchService
from backend.fund_quant.backtest.portfolio_research import PortfolioPreset
from dataclasses import asdict
from datetime import datetime, date
from backend.gold.adapter import FuturesCostModel, GoldStrategyAdapter
from backend.gold.strategy.base import StrategyBase
from backend.fund_quant.data.collector import FundDataCollector
from backend.fund_quant.core.errors import DataCollectionError
import pandas as pd
import json


def test_gold_wrapper_applies_parameters_before_initialization():
    engine = _create_engine("mean_reversion", [], 1_000_000, {"boll_period": 10})
    engine.run()
    assert engine._strategy._old.boll_period == 10


def test_cash_executor_rejects_purchase_above_available_cash():
    engine = SimExecutionEngine()
    engine.set_capital(100)
    engine.submit(Signal(id="buy", strategy="test", symbol="TEST", direction=Direction.LONG,
                         price=100, volume=2))
    assert engine.on_bar(SimpleNamespace(symbol="TEST", close=100)) == []
    assert engine._capital == 100
    assert engine.get_position("TEST") is None


def test_cash_executor_reserves_fees_before_fill():
    engine = SimExecutionEngine()
    engine.set_capital(100)
    engine.set_cost_model(SimpleNamespace(calc=lambda signal, fill: 1))
    engine.submit(Signal(id="buy", strategy="test", symbol="TEST", direction=Direction.LONG,
                         price=100, volume=1))
    assert engine.on_bar(SimpleNamespace(symbol="TEST", close=100)) == []
    assert engine._capital == 100


def test_fund_engine_reserves_and_charges_fee_once():
    class BuyOnce(Strategy):
        name = "sample"
        def on_data(self, bar):
            if bar.date == date(2025, 1, 2):
                self.ctx.emit(Signal(id="buy", strategy=self.name, symbol="A", direction=Direction.LONG,
                                     price=1, volume=100))
    engine = BacktestEngine(BacktestConfig(initial_capital=100))
    execution = T1ExecutionEngine()
    engine.set_strategy(BuyOnce())
    engine.set_executor(execution)
    engine.set_cost_model(SimpleNamespace(calc=lambda signal, fill: 1))
    engine.set_data([FundNavPoint(fund_code="A", date=date(2025, 1, day), nav=1) for day in (2, 3)])
    report = engine.run()
    assert report.final_equity == pytest.approx(99)
    assert execution._capital >= -1e-8
    assert execution.get_trade_log()[0]["fee"] == 1


def test_futures_close_uses_trading_day_and_mixed_lot_fees():
    engine = FuturesExecutionEngine(slippage_per_lot=0, dynamic_slippage=False)
    engine.set_capital(1_000_000)
    def trade(identity, direction, day, volume):
        signal = Signal(id=identity, strategy="test", symbol="AU", direction=direction, price=100, volume=volume)
        engine.submit(signal)
        fills = engine.on_bar(SimpleNamespace(symbol="AU", close=100, volume=1000, extra={"trading_day": day}))
        return signal, fills[0]

    trade("old", Direction.LONG, "2025-01-02", 1)
    trade("new", Direction.LONG, "2025-01-03", 1)
    signal, fill = trade("close", Direction.CLOSE_LONG, "2025-01-03", 2)
    assert signal.extra["close_today_volume"] == 1
    assert FuturesCostModel(close_commission=10, close_today_commission=0).calc(signal, fill) == 10


def test_futures_night_close_requires_explicit_exchange_trading_day():
    engine = FuturesExecutionEngine(slippage_per_lot=0, dynamic_slippage=False)
    engine.set_capital(1_000_000)
    signal = Signal(id="open", strategy="test", symbol="AU", direction=Direction.LONG, price=100, volume=1)
    engine.submit(signal)
    with pytest.raises(ValueError, match="交易日"):
        engine.on_bar(SimpleNamespace(symbol="AU", close=100, volume=1000, datetime=datetime(2025, 1, 3, 21)))


def test_gold_strategy_reads_core_cash_and_marked_position():
    engine = FuturesExecutionEngine(slippage_per_lot=0, dynamic_slippage=False)
    engine.set_capital(100000)
    engine.submit(Signal(id="open", strategy="test", symbol="AU", direction=Direction.LONG, price=100, volume=1))
    engine.on_bar(SimpleNamespace(symbol="AU", close=100, volume=1000, extra={"trading_day": "2025-01-02"}))
    engine.on_bar(SimpleNamespace(symbol="AU", close=110, volume=1000))
    adapter = GoldStrategyAdapter()
    adapter.ctx = SimpleNamespace(execution=engine)
    position = adapter.get_position("AU")
    assert adapter.get_balance() == 92000
    assert position.margin == 8000
    assert position.unrealized_pnl == 10000


def test_gold_position_sizing_uses_actual_available_capital():
    class SizingStrategy(StrategyBase):
        default_params = {"position_size": 1, "target_vol_pct": .1}
        def on_init(self, context):
            pass
        def on_bar(self, bar):
            pass
    strategy = SizingStrategy()
    strategy.set_context(SimpleNamespace(get_balance=lambda: 100000))
    assert strategy.calc_position_size(price=100, atr_value=10, multiplier=1000) == 1


def test_gold_strategy_clears_position_after_rejected_order():
    engine = FuturesExecutionEngine(slippage_per_lot=0, dynamic_slippage=False)
    engine.set_capital(1)
    engine.submit(Signal(id="open", strategy="test", symbol="AU", direction=Direction.LONG, price=100, volume=1))
    bar = SimpleNamespace(symbol="AU", close=100, open=100, high=100, low=100, volume=1000,
                          datetime=datetime(2025, 1, 2, 10), timeframe="1m", extra={})
    assert engine.on_bar(bar) == []
    old = SimpleNamespace(_position=1, _entry_price=100, _signals=[])
    old.on_bar = lambda value: setattr(old, "observed_position", old._position)
    adapter = GoldStrategyAdapter()
    adapter.ctx = SimpleNamespace(execution=engine)
    adapter._old = old
    adapter.on_data(bar)
    assert old.observed_position == 0
    assert old._entry_price == 0


def test_vectorized_endpoint_fails_closed():
    req = VectorizedBacktestRequest(fund_codes=["510300"], start_date="2025-01-01", end_date="2025-12-31")
    with pytest.raises(HTTPException) as error:
        asyncio.run(run_vectorized_backtest(req))
    assert error.value.status_code == 410


def test_sensitivity_uses_shared_backtest_runner():
    calls = []
    def run(name, bars, capital, params):
        calls.append((name, capital, params))
        return {"report": {"performance": {"sharpe_ratio": params["period"], "total_return": 0.1,
                                             "win_rate": 0.5}, "risk": {"max_drawdown": 0.2}}}

    result = SensitivityAnalyzer(run, capital=50000).analyze("sample", {}, {"period": [10, 20]}, [])
    assert calls == [("sample", 50000, {"period": 10}), ("sample", 50000, {"period": 20})]
    assert [item["sharpe"] for item in result["sensitivity_data"]] == [10, 20]


def test_fund_rolling_validation_keeps_each_cross_section_together(monkeypatch):
    from backend.api import fund_quant
    from backend.fund_quant.data import storage
    days = ["2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07"]
    monkeypatch.setattr(fund_quant, "get_nav_history", lambda *args: [{"date": day, "nav": 1} for day in days])
    monkeypatch.setattr(storage, "get_index_history", lambda *args: [
        {"date": day, "close": value} for day, value in zip(days, [100, 100, 105, 110])])
    seen = []
    class Engine:
        def __init__(self, points):
            self.points = points
            seen.append([(str(point.date), point.fund_code) for point in points])
        def run(self, *, warmup_bars=0):
            curve = [{"bar": i, "equity": 100 + i} for i in range(len(self.points) + 1)]
            return SimpleNamespace(equity_curve=curve, total_return=(len(curve) - 1) / 100, total_trades=0)
    monkeypatch.setattr(fund_quant, "_build_fund_backtest_engine", lambda config, points: Engine(points))
    req = WalkForwardRequest(strategy_name="sample", fund_codes=["A", "B"], start_date=days[0],
                             end_date=days[-1], benchmark="csi300", validation={"train_window_days": 2,
                             "test_window_days": 2, "step_size_days": 2, "min_train_trades": 0})
    result = fund_quant._run_fund_walk_forward(req)
    assert {day for day, _ in seen[0]} == set(days[:2])
    assert {day for day, _ in seen[1]} == set(days[2:])
    assert len(seen[0]) == len(seen[1]) == 4
    assert result["windows"][0]["benchmark_return"] == pytest.approx(.1)
    assert result["windows"][0]["test_start"] == days[2]
    req.validation["min_train_trades"] = 1
    missing_trades = fund_quant._run_fund_walk_forward(req)
    assert missing_trades["summary"]["valid_windows"] == 0
    assert missing_trades["summary"]["avg_return"] is None
    monkeypatch.setattr(storage, "get_index_history", lambda *args: [{"date": days[0], "close": 100}])
    missing_benchmark = fund_quant._run_fund_walk_forward(req)
    assert missing_benchmark["windows"][0]["benchmark_return"] is None
    assert "缺少基准历史" in missing_benchmark["warning"]


def test_fund_rolling_validation_rejects_missing_cross_section(monkeypatch):
    from backend.api import fund_quant
    histories = {"A": [{"date": "2025-01-02", "nav": 1}, {"date": "2025-01-03", "nav": 1}],
                 "B": [{"date": "2025-01-02", "nav": 1}]}
    monkeypatch.setattr(fund_quant, "get_nav_history", lambda code, *args: histories[code])
    req = WalkForwardRequest(strategy_name="sample", fund_codes=["A", "B"], start_date="2025-01-01",
                             end_date="2025-01-04", validation={"train_window_days": 1, "test_window_days": 1})
    with pytest.raises(ValueError, match="截面不完整"):
        fund_quant._run_fund_walk_forward(req)


def test_dividend_source_reads_complete_paginated_events_without_sending_fund_code():
    from backend.fund_quant.data.dividend_source import fetch_dividends
    calls = []
    rows = {1: [["000000", "x", "2025-01-01", "2025-01-02", "0.1", "2025-01-03"],
                ["000001", "x", "2025-01-02", "2025-01-03", "0.2", "2025-01-06"]],
            2: [["000001", "x", "2025-02-03", "2025-02-04", "0.3", "2025-02-05"],
                ["000002", "x", "2025-02-03", "2025-02-04", "0.1", "2025-02-05"]]}
    def request(url, *, params, timeout):
        calls.append(params)
        number = int(params["page"])
        data = [] if params["year"] == "2024" else rows[number]
        total = 0 if params["year"] == "2024" else 2
        text = f"var pageinfo = [{total}, 2, {number}]; var jjfh_data={json.dumps(data)};var jjfh_jjgs=[];"
        return SimpleNamespace(text=text, raise_for_status=lambda: None)
    events = fetch_dividends("000001", "2025-01-01", "2025-12-31", requester=request)
    assert [(event["record_date"], event["date"], event["payment_date"]) for event in events] == [
        ("2025-01-02", "2025-01-03", "2025-01-06"), ("2025-02-03", "2025-02-04", "2025-02-05")]
    assert all("000001" not in str(call) for call in calls)


def test_dividend_provider_failure_is_not_reported_as_no_dividends(monkeypatch):
    collector = FundDataCollector()
    collector.MAX_RETRIES = 1
    collector._rate_limit = 0
    def failed(*args):
        raise ValueError("数据源格式无效")
    monkeypatch.setattr(collector, "_fetch_dividend_impl", failed)
    with pytest.raises(DataCollectionError, match="数据源格式无效"):
        asyncio.run(collector.fetch_dividend_history("000001", "2025-01-01", "2025-12-31"))
    with pytest.raises(DataCollectionError, match="六位数字"):
        asyncio.run(collector.fetch_dividend_history("invalid", "2025-01-01", "2025-12-31"))


def test_market_refresh_reconciles_corrected_and_missing_dates(tmp_path, monkeypatch):
    def bar(day, price):
        return dict(date=day, open=price, high=price, low=price, close=price, volume=1000)

    responses = iter([
        [bar("2025-01-02", 100), bar("2025-01-06", 100)],
        [bar("2025-01-02", 101), bar("2025-01-03", 100), bar("2025-01-06", 100)],
    ])
    monkeypatch.setattr(research_data, "fetch_bars", lambda symbol: next(responses))
    loader = research_data.MarketLoader(tmp_path)
    loader(["510001"], refresh=True)
    market = loader(["510001"], refresh=True)
    assert market.frames["510001"].loc["2025-01-02", "close"] == 101
    assert "2025-01-03" in market.frames["510001"].index
    assert [item["date"] for item in market.revisions["510001"]] == ["2025-01-02", "2025-01-03"]
    assert loader(["510001"]).revisions == market.revisions


def test_new_company_action_is_recorded_as_historical_revision(tmp_path, monkeypatch):
    rows = [dict(date=day, open=price, high=price, low=price, close=price, volume=1000)
            for day, price in [("2025-01-02", 10), ("2025-01-03", 5)]]
    monkeypatch.setattr(research_data, "fetch_bars", lambda symbol: rows)
    loader = research_data.MarketLoader(tmp_path)
    loader(["510001"], refresh=True)
    actions = tmp_path / "actions"
    actions.mkdir()
    (actions / "510001.json").write_text(json.dumps({"source": research_data.ETF_ACTION_SOURCE,
        "symbol": "510001", "rows": [{"date": "2025-01-03", "open": 5, "close": 5,
                                        "split": 2, "split_round_up": 0}]}), encoding="utf8")
    updated = loader(["510001"])
    assert updated.revisions["510001"][0]["date"] == "2025-01-03"
    assert updated.revisions["510001"][0]["after"]["split"] == 2
    assert loader(["510001"]).revisions == updated.revisions


def test_factor_prices_use_only_actions_available_by_observation_date():
    days = pd.bdate_range("2025-01-01", periods=25)
    rows = []
    for index, day in enumerate(days):
        price = 100 if index < 24 else 50
        rows.append(dict(date=str(day.date()), open=price, high=price, low=price, close=price,
                         volume=1000, split=2 if index == 24 else 1))
    market = research_data.DailyMarket({"510001": rows})
    before = market.factor_frame("510001", days[-2])
    after = market.factor_frame("510001", days[-1])
    assert before.iloc[0]["close"] == 100
    assert Expression("roc(close,1)").series(after).iloc[-1] == pytest.approx(0)
    assert Expression("close - lag(min(low,20),1)").series(after).iloc[-1] == pytest.approx(0)
    factor = PreparedFactor({"label": "price", "formula": "close", "direction": 1}, market, days[-1])
    assert factor.get(days[-2])["510001"] == 100
    assert factor.get(days[-1])["510001"] == 50


def test_delayed_market_revision_rebuilds_paper_and_preserves_original(tmp_path):
    def bar(day, close):
        return dict(date=day, open=10, high=10, low=close, close=close, volume=10000)

    original = [bar("2025-01-01", 10), bar("2025-01-02", 10)]
    revised = [bar("2025-01-01", 10), bar("2025-01-02", 9)]
    markets = [research_data.DailyMarket({"510001": original}),
               research_data.DailyMarket({"510001": revised}, revisions={"510001": [
                   {"sequence": 1, "date": "2025-01-02", "before": original[1], "after": revised[1]}
               ]})]
    now = datetime(2025, 1, 2, 16, tzinfo=research_data.EXCHANGE_TZ)
    service = ResearchService(tmp_path / "research.sqlite", loader=lambda *args, **kwargs: markets[0],
                              clock=lambda: now)
    rules = {"hold": asdict(PortfolioPreset("hold", {"510001": 1}, "once"))}
    config = dict(symbols=["510001"], initial=10000, commission=0, minimum_fee=0, slippage=0)
    track = service._start_portfolio("hold", rules, config, now, date(2025, 1, 1))
    first = service.run(track["id"])
    markets.pop(0)
    corrected = service.run(track["id"])
    assert corrected["results"]["hold"]["equity"] < first["results"]["hold"]["equity"]
    assert corrected["corrections"][0]["superseded"]["accounts"]["hold"] == first["accounts"]["hold"]
    assert len(service.run(track["id"])["corrections"]) == 1


def test_paper_month_end_waits_for_calendar_and_records_signal_at_close(tmp_path):
    def bar(day, price):
        return dict(date=day, open=price, high=price, low=price, close=price, volume=10000)

    market = research_data.DailyMarket({"510001": [bar("2025-01-29", 10), bar("2025-01-30", 10),
                                                     bar("2025-01-31", 10)]})
    now = datetime(2025, 1, 31, 16, tzinfo=research_data.EXCHANGE_TZ)
    def unavailable(day, **kwargs):
        raise ValueError("calendar unavailable")
    service = ResearchService(tmp_path / "research.sqlite", loader=lambda *args, **kwargs: market,
                              clock=lambda: now, calendar_loader=unavailable)
    rules = {"monthly": asdict(PortfolioPreset("monthly", {"510001": .5}, "month"))}
    config = dict(symbols=["510001"], initial=10000, commission=0, minimum_fee=0, slippage=0)
    track = service._start_portfolio("monthly", rules, config, now, date(2025, 1, 29))
    waiting = service.run(track["id"])
    assert waiting["live_status"] == "waiting_for_calendar"
    assert waiting["last_day"] is None
    service.calendar_loader = lambda day, **kwargs: {date(2025, 1, 30): date(2025, 1, 31),
                                                      date(2025, 1, 31): date(2025, 2, 3)}[day]
    updated = service.run(track["id"])
    assert updated["last_day"] == "2025-01-31"
    assert updated["accounts"]["monthly"]["pending"]["signal"] == "2025-01-31"


def test_revision_does_not_replace_ledger_when_calendar_is_unavailable(tmp_path):
    def bar(day, close):
        return dict(date=day, open=10, high=10, low=close, close=close, volume=10000)
    original = [bar("2025-01-01", 10), bar("2025-01-02", 10)]
    revised = [original[0], bar("2025-01-02", 9)]
    market = [research_data.DailyMarket({"510001": original})]
    now = datetime(2025, 1, 2, 16, tzinfo=research_data.EXCHANGE_TZ)
    service = ResearchService(tmp_path / "research.sqlite", loader=lambda *args, **kwargs: market[0],
                              clock=lambda: now, calendar_loader=lambda *args, **kwargs: date(2025, 1, 3))
    rules = {"monthly": asdict(PortfolioPreset("monthly", {"510001": 1}, "month"))}
    config = dict(symbols=["510001"], initial=10000, commission=0, minimum_fee=0, slippage=0)
    track = service._start_portfolio("monthly", rules, config, now, date(2025, 1, 1))
    first = service.run(track["id"])
    market[0] = research_data.DailyMarket({"510001": revised}, revisions={"510001": [
        {"sequence": 1, "date": "2025-01-02", "before": original[1], "after": revised[1]}]})
    def unavailable(*args, **kwargs):
        raise ValueError("calendar unavailable")
    service.calendar_loader = unavailable
    waiting = service.run(track["id"])
    assert waiting["live_status"] == "waiting_for_calendar"
    assert waiting["accounts"] == first["accounts"]
    assert not waiting.get("corrections")
