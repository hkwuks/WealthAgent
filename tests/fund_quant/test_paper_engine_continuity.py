import asyncio
from datetime import date

import pytest

from backend.core.risk import RiskPipeline
from backend.core.signal import Direction, Signal
from backend.core.strategy import Strategy, StrategyRegistry
from backend.fund_quant.paper.paper_engine import FundPaperEngine


class TwoDayStrategy(Strategy):
    def __init__(self):
        super().__init__()
        self.days = 0

    def on_data(self, point):
        if point.fund_code == "B":
            self.days += 1
            if self.days == 2:
                self.ctx.emit(Signal(id="", strategy="test", symbol="B", direction=Direction.LONG,
                                     price=point.nav, volume=10, confidence=1))


def test_fifo_fees_follow_confirmed_lots_and_reserved_shares(monkeypatch):
    from backend.core import FundNavPoint, T1ExecutionEngine
    from backend.fund_quant.adapter import FundCostModelAdapter
    from backend.fund_quant.data import storage

    monkeypatch.setattr(storage, "get_fund_meta", lambda _: {"fund_type": "stock"})
    executor = T1ExecutionEngine(
        confirmation_delays={"A": {"subscription_confirm_days": 1, "redemption_confirm_days": 1}},
        cost_model=FundCostModelAdapter(),
    )
    executor.set_capital(10_000)

    def order(name, direction, volume, submitted):
        executor.submit(Signal(name, "test", "A", direction, 1, volume, extra={"submit_date": submitted}))

    def mark(day):
        return executor.on_bar(FundNavPoint("A", date.fromisoformat(day), 1))

    order("old", Direction.LONG, 1000, "2025-01-01")
    mark("2025-01-02")
    mark("2025-01-03")
    order("recent", Direction.LONG, 1000, "2025-01-31")
    mark("2025-02-03")
    mark("2025-02-04")
    order("redeem-one", Direction.CLOSE_LONG, 1100, "2025-02-05")
    order("redeem-two", Direction.CLOSE_LONG, 900, "2025-02-05")
    assert not mark("2025-02-06")
    fills = mark("2025-02-07")
    assert [fill.commission for fill in fills] == pytest.approx([6.5, 13.5])
    oldest, newest = executor.get_trade_log()[-2:]
    assert [lot["holding_days"] for lot in oldest["redemption_lots"]] == [34, 2]
    assert newest["redemption_lots"] == [{"confirmed_date": "2025-02-04", "volume": 900, "holding_days": 2}]
    assert not executor.positions()


def test_paper_nav_replay_keeps_historical_fee_schedule(tmp_path, monkeypatch):
    from backend.core import Fill
    from backend.fund_quant.adapter import FundCostModelAdapter
    from backend.fund_quant.backtest.cost_model import FundCostModel
    from backend.fund_quant.core.models import CostModelConfig
    from backend.fund_quant.data import storage

    class BuyA(Strategy):
        def on_data(self, bar):
            if bar.date == date(2025, 1, 2) and bar.fund_code == "A":
                self.ctx.emit(Signal("buy", "test", "A", Direction.LONG, bar.nav, 100))

    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: BuyA))
    monkeypatch.setattr(storage, "get_fund_meta", lambda _: {"fund_type": "stock", "subscription_fee_tiers_json": "0.99"})
    fees = CostModelConfig(subscription_fee_tiers={"stock": [("2024-01-01", .01), ("2025-01-05", .02)]})
    engine = FundPaperEngine(str(tmp_path))
    engine.set_risk_pipeline(RiskPipeline())
    adapter = FundCostModelAdapter(FundCostModel(fees))
    engine.set_cost_model(adapter)
    probe = Signal("probe", "test", "A", Direction.LONG, 1, 100)
    assert adapter.calc(probe, Fill("probe", 1, 100)) == pytest.approx(9.9)
    session = engine.start("test", ["A", "B"], 1000)
    days = ["2025-01-02", "2025-01-03", "2025-01-06"]
    nav = {code: [{"date": day, "nav": 1} for day in days] for code in ("A", "B")}
    for day in days:
        original = engine.daily_run(session.session_id, nav, date.fromisoformat(day))
    assert original.trade_log[0]["fee"] == pytest.approx(.10)
    assert original.execution_state["fund_lots"]["A"][0]["confirmed_date"] == "2025-01-03"
    assert original.nav_audit_from() == "2025-01-02"

    restarted = FundPaperEngine(str(tmp_path))
    restarted.set_risk_pipeline(RiskPipeline())
    restarted.set_cost_model(FundCostModelAdapter(FundCostModel(CostModelConfig(
        subscription_fee_tiers={"stock": .04},
    ))))
    nav["B"][-1]["nav"] = 1.1
    replayed = restarted.daily_run(session.session_id, nav, date.fromisoformat(days[-1]))
    assert replayed.trade_log == original.trade_log
    assert replayed.cash == original.cash
    assert replayed.nav_corrections[0]["changes"] == [
        {"date": "2025-01-06", "symbol": "B", "previous": 1, "revised": 1.1},
    ]

    replayed.nav_fee_inputs = {}
    replayed.execution_state.pop("fund_lots")
    restarted._save_session(replayed)
    nav["A"][1]["nav"] = 2
    for rows in nav.values():
        rows.append({"date": "2025-01-07", "nav": 1})
    legacy = restarted.daily_run(session.session_id, nav, date(2025, 1, 7))
    assert legacy.trade_log == original.trade_log
    assert legacy.nav_audit_from() == "2025-01-07"
    assert legacy.execution_state["fund_lots"]["A"] == [
        {"confirmed_date": "2025-01-03", "price": 1, "volume": 100},
    ]


def test_paper_api_advances_partial_nav_and_replays_late_prices(tmp_path, monkeypatch):
    from backend.api import fund_quant
    from backend.fund_quant.data import storage

    class BuyBoth(Strategy):
        def on_data(self, bar):
            if bar.date in (date(2025, 1, 2), date(2025, 1, 6)):
                self.ctx.emit(Signal(f"buy-{bar.fund_code}-{bar.date}", "test", bar.fund_code,
                                     Direction.LONG, bar.nav, 1))

    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: BuyBoth))
    monkeypatch.setattr(storage, "get_fund_meta", lambda _: None)
    engine = FundPaperEngine(str(tmp_path))
    engine.set_risk_pipeline(RiskPipeline())
    monkeypatch.setattr(fund_quant, "fund_paper_engine", engine)
    session = engine.start("test", ["A", "B"], 1000, confirmation_delays={
        "A": {"subscription_confirm_days": 1},
        "B": {"subscription_confirm_days": 0},
    })
    session.created_at = "2025-01-02T00:00:00"
    engine._save_session(session)
    nav = {
        "A": [{"date": day, "nav": 10} for day in ("2025-01-02", "2025-01-03", "2025-01-06", "2025-01-08")],
        "B": [{"date": day, "nav": 10} for day in ("2025-01-02", "2025-01-08")],
    }
    monkeypatch.setattr(storage, "get_nav_history", lambda code: nav[code])
    req = fund_quant.PaperTradeRunRequest(paper_trade_id=session.session_id)

    def step():
        return asyncio.run(fund_quant.paper_trade_run(req))["data"]

    step()
    step()
    assert "等待其余基金净值" in step()["message"]
    partial = engine.get_status(session.session_id)
    assert partial.equity_curve[-1]["missing_nav"] == ["B"]
    assert [(row["symbol"], row["date"]) for row in partial.trade_log] == [("A", "2025-01-06")]
    assert not partial.last_decisions
    step()
    nav["B"].extend([{"date": "2025-01-03", "nav": 11}, {"date": "2025-01-06", "nav": 12}])
    assert "更正" in step()["message"]
    corrected = engine.get_status(session.session_id)
    assert [(row["symbol"], row["date"]) for row in corrected.trade_log] == [
        ("B", "2025-01-03"), ("A", "2025-01-06"), ("B", "2025-01-08"),
    ]
    assert corrected.equity_curve[-2]["missing_nav"] == []
    assert corrected.nav_corrections[0]["previous"]["trade_log"][0]["date"] == "2025-01-06"
    assert corrected.nav_corrections[0]["affected_from"] == "2025-01-03"
    assert corrected.nav_corrections[0]["changes"][0]["previous"] is None
    step()
    assert len(engine.get_status(session.session_id).nav_corrections) == 1


def test_paper_api_freezes_parameters_and_uses_them_in_strategy(tmp_path, monkeypatch):
    from backend.api import fund_quant
    from backend.fund_quant.data import storage

    class ConfigureBuy(Strategy):
        default_params = {"shares": 1, "enabled": True}
        def on_data(self, bar):
            if self.params["enabled"]:
                self.ctx.emit(Signal("buy", "test", bar.fund_code, Direction.LONG, bar.nav, self.params["shares"]))

    async def load_funds(codes, *, require_managed=False):
        return []

    monkeypatch.setattr(fund_quant, "_load_nav_backtest_funds", load_funds)
    monkeypatch.setattr(fund_quant, "validate_strategy_funds", lambda *_: [])
    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: ConfigureBuy))
    monkeypatch.setattr(storage, "get_fund_meta", lambda _: None)
    engine = FundPaperEngine(str(tmp_path))
    engine.set_risk_pipeline(RiskPipeline())
    monkeypatch.setattr(fund_quant, "fund_paper_engine", engine)
    req = fund_quant.PaperTradeStartRequest.model_validate({
        "strategy_name": "test", "fund_codes": ["A"], "params": {"shares": 7},
    })
    session_id = asyncio.run(fund_quant.paper_trade_start(req))["data"]["paper_trade_id"]
    req.params["shares"] = 10
    nav = {"A": [{"date": "2025-01-02", "nav": 10}]}
    engine.daily_run(session_id, nav, date(2025, 1, 2))
    status = asyncio.run(fund_quant.paper_trade_status(session_id))["data"]
    assert status["params"] == {"shares": 7, "enabled": True}
    assert status["pending_orders"][0]["signal"]["volume"] == 7


def test_same_allocation_policy_in_backtest_and_paper(tmp_path, monkeypatch):
    from datetime import timedelta
    from backend.api import fund_quant
    from backend.core import FundNavPoint
    from backend.fund_quant.data import storage

    monkeypatch.setattr(storage, "get_fund_meta", lambda _: None)
    monkeypatch.setattr(fund_quant, "get_cash_distributions", lambda _: {})
    codes = ["A", "B", "C"]
    days = [date(2025, 1, 2) + timedelta(days=i) for i in range(24)]
    params = {"mode": "fixed", "asset_template": {
        code: {"asset_class": cls, "fixed_weight": weight}
        for code, cls, weight in zip(codes, ["equity", "bond_long", "gold"], [.45, .35, .20])
    }}
    points = [FundNavPoint(code, day, 10) for day in days for code in codes]
    engine = fund_quant._build_fund_backtest_engine(
        {"strategy_name": "all_weather_aurora", "initial_capital": 10000, "params": params}, points,
    )
    backtest = engine.run()
    paper = FundPaperEngine(str(tmp_path))
    account = paper.start("all_weather_aurora", codes, 10000, params=params)
    for day in days:
        nav = {code: [{"date": day.isoformat(), "nav": 10}] for code in codes}
        account = paper.daily_run(account.session_id, nav, day)
    assert backtest.total_trades == 3
    assert account.positions.keys() == set(codes)
    assert account.equity_curve[-1]["equity"] == backtest.equity_curve[-1]["equity"]
    assert [row["fee"] for row in account.trade_log] == [
        row["fee"] for row in engine._execution.get_trade_log()
    ]


def test_paper_replays_entire_missing_first_day_after_account_start(tmp_path, monkeypatch):
    from backend.api import fund_quant
    from backend.core.backtest import NoCost
    from backend.fund_quant.data import storage

    class BuyOnOpeningDate(Strategy):
        def on_data(self, bar):
            if bar.date == date(2025, 1, 2):
                self.ctx.emit(Signal("buy", "test", bar.fund_code, Direction.LONG, bar.nav, 10))

    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: BuyOnOpeningDate))
    monkeypatch.setattr(fund_quant, "get_cash_distributions", lambda _: {})
    paper = FundPaperEngine(str(tmp_path))
    paper.set_cost_model(NoCost())
    paper.set_risk_pipeline(RiskPipeline())
    monkeypatch.setattr(fund_quant, "fund_paper_engine", paper)
    nav = [{"date": "2025-01-03", "nav": 10}]
    monkeypatch.setattr(storage, "get_nav_history", lambda _: nav)
    account = paper.start("test", ["A"], 1000, confirmation_delays={})
    account.created_at = "2025-01-02T10:00:00"
    paper._save_session(account)
    req = fund_quant.PaperTradeRunRequest(paper_trade_id=account.session_id)
    asyncio.run(fund_quant.paper_trade_run(req))
    nav[:0] = [{"date": "2024-12-31", "nav": 10}, {"date": "2025-01-02", "nav": 10}]
    assert "更正" in asyncio.run(fund_quant.paper_trade_run(req))["data"]["message"]
    account = paper.get_status(account.session_id)
    assert sorted(account.nav_observations) == ["2025-01-02", "2025-01-03"]
    assert account.trade_log[0]["date"] == "2025-01-03"
    assert account.nav_corrections[0]["previous"]["trade_log"] == []


def test_frozen_product_rate_uses_first_known_date_for_delayed_nav(monkeypatch):
    from backend.core import Fill
    from backend.fund_quant.adapter import FundCostModelAdapter
    from backend.fund_quant.data import storage

    product = {"fund_type": "stock", "subscription_fee_tiers_json": "0", "updated_at": "2025-01-05 10:00:00"}
    monkeypatch.setattr(storage, "get_fund_meta", lambda _: product)
    adapter = FundCostModelAdapter()
    frozen = FundCostModelAdapter.from_snapshot(adapter.snapshot(["A"]))
    product["subscription_fee_tiers_json"] = "0.02"
    signal = Signal("buy", "test", "A", Direction.LONG, 10, 1000, extra={"pricing_date": "2025-01-06"})
    fill = Fill("buy", 10, 1000)
    assert frozen.calc(signal, fill) == 0
    signal.extra["pricing_date"] = "2025-01-03"
    assert frozen.calc(signal, fill) == 15


@pytest.mark.parametrize("params", [
    {"rebalance_threshold": "bad"}, {"rebalance_threshold": -0.1}, {"mode": "unknown"},
    {"asset_template": {"A": "bad"}}, {"lookback_days": 0},
])
def test_paper_rejects_invalid_params_before_account_creation(tmp_path, monkeypatch, params):
    from fastapi import HTTPException
    from backend.api import fund_quant

    async def load_funds(*args, **kwargs):
        return [{"fund_code": "A", "market_type": "off_exchange", "trade_mode": "t1"}]

    monkeypatch.setattr(fund_quant, "_load_nav_backtest_funds", load_funds)
    monkeypatch.setattr(fund_quant, "fund_paper_engine", FundPaperEngine(str(tmp_path)))
    with pytest.raises(HTTPException) as failure:
        asyncio.run(fund_quant.paper_trade_start(fund_quant.PaperTradeStartRequest(
            strategy_name="all_weather_aurora", fund_codes=["A"], params=params,
        )))
    assert failure.value.status_code == 400
    assert not list(tmp_path.glob("*.json"))


def test_public_dividends_replay_and_release_cash_on_payment_date(tmp_path, monkeypatch):
    from backend.api import fund_quant
    from backend.core import FundNavPoint
    from backend.core.backtest import NoCost
    from backend.fund_quant.backtest.buy_and_hold import run_equal_weight_buy_and_hold
    from backend.fund_quant.backtest.dividend import fund_distribution_events
    from backend.fund_quant.data import storage

    class BuyOnce(Strategy):
        def on_data(self, bar):
            if bar.date == date(2025, 1, 2):
                self.ctx.emit(Signal("buy", "test", bar.fund_code, Direction.LONG, bar.nav, 100))

    monkeypatch.setattr(storage, "_get_db_path", lambda: str(tmp_path / "fixture.db"))
    storage.init_db()
    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: BuyOnce))
    event = {"date": "2025-01-07", "record_date": "2025-01-06", "payment_date": "2025-01-08",
             "dividend_per_share": 1.0, "fund_code": "000001"}

    async def fetch_dividends(*args):
        return [event]

    monkeypatch.setattr(fund_quant.fund_data_collector, "fetch_dividend_history", fetch_dividends)
    paper = FundPaperEngine(str(tmp_path))
    paper.set_cost_model(NoCost())
    paper.set_risk_pipeline(RiskPipeline())
    monkeypatch.setattr(fund_quant, "fund_paper_engine", paper)
    nav = [{"date": day, "nav": price} for day, price in [
        ("2025-01-02", 10), ("2025-01-03", 10), ("2025-01-06", 10), ("2025-01-07", 9),
    ]]
    monkeypatch.setattr(storage, "get_nav_history", lambda _: nav)
    delays = {"000001": {"subscription_confirm_days": 2}}
    account = paper.start("test", ["000001"], 1000, confirmation_delays=delays)
    account.created_at = "2025-01-02T10:00:00"
    paper._save_session(account)
    req = fund_quant.PaperTradeRunRequest(paper_trade_id=account.session_id)
    for _ in nav:
        asyncio.run(fund_quant.paper_trade_run(req))
    assert paper.get_status(account.session_id).equity_curve[-1]["equity"] == 900
    collection = asyncio.run(fund_quant.trigger_collection(fund_quant.DataCollectRequest(
        fund_codes=["000001"], years=5, dividends_only=True,
    )))
    assert collection["data"][0]["dividend_status"] == "ok"
    nav.append({"date": "2025-01-08", "nav": 9})
    replay = fund_quant.PaperTradeRunRequest(paper_trade_id=account.session_id, replay_only=True)
    asyncio.run(fund_quant.paper_trade_run(replay))
    status = asyncio.run(fund_quant.paper_trade_status(account.session_id))["data"]
    assert status["last_run_date"] == "2025-01-07"
    assert status["trade_log"][0]["pricing_date"] == "2025-01-03"
    assert status["trade_log"][0]["date"] == "2025-01-07"
    assert status["equity_curve"][-1]["equity"] == 1000
    assert status["cash"] == 0
    assert status["pending_dividends"] == 100
    assert status["dividend_log"][0]["amount"] == 100
    assert len(status["nav_corrections"]) == 1

    asyncio.run(fund_quant.paper_trade_run(req))
    asyncio.run(fund_quant.paper_trade_run(req))
    status = asyncio.run(fund_quant.paper_trade_status(account.session_id))["data"]
    assert status["cash"] == 100 and status["pending_dividends"] == 0
    assert len(status["dividend_log"]) == 1 and len(status["nav_corrections"]) == 1

    points = [FundNavPoint("000001", date.fromisoformat(row["date"]), row["nav"]) for row in nav]
    benchmark = run_equal_weight_buy_and_hold(
        ["000001"], points, 1000, delays, NoCost(),
        distributions=fund_distribution_events(storage.get_cash_distributions(["000001"])),
    )
    assert benchmark.equity_curve[-1]["equity"] == status["equity_curve"][-1]["equity"]


def test_restarts_preserve_strategy_and_execute_pending_on_correct_fund(tmp_path, monkeypatch):
    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: TwoDayStrategy))
    def engine():
        e = FundPaperEngine(str(tmp_path))
        e.set_risk_pipeline(RiskPipeline())
        return e
    e = engine()
    session = e.start("test", ["A", "B"], 1000)
    nav = {"A": [{"date": "2025-01-02", "nav": 10}, {"date": "2025-01-03", "nav": 10},
                  {"date": "2025-01-06", "nav": 10}],
           "B": [{"date": "2025-01-02", "nav": 2}, {"date": "2025-01-03", "nav": 3},
                  {"date": "2025-01-06", "nav": 4}]}
    e.daily_run(session.session_id, nav, date(2025, 1, 2))
    pending = engine().daily_run(session.session_id, nav, date(2025, 1, 3))
    assert len(pending.pending_orders) == 1
    assert not pending.positions
    filled = engine().daily_run(session.session_id, nav, date(2025, 1, 6))
    assert not filled.pending_orders
    assert filled.positions["B"]["shares"] == 10
    assert filled.positions["B"]["avg_price"] == 4
    assert filled.cash < 960
    assert engine().daily_run(session.session_id, nav, date(2025, 1, 6)).cash == filled.cash


def test_no_new_session_from_stale_nav(tmp_path, monkeypatch):
    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: TwoDayStrategy))
    e = FundPaperEngine(str(tmp_path))
    session = e.start("test", ["A", "B"], 1000)
    nav = {"A": [{"date": "2025-01-02", "nav": 10}], "B": [{"date": "2025-01-02", "nav": 2}]}
    result = e.daily_run(session.session_id, nav, date(2025, 1, 3))
    assert result.last_run_date is None


def test_concurrent_same_day_is_processed_once(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: TwoDayStrategy))
    e = FundPaperEngine(str(tmp_path))
    session = e.start("test", ["A", "B"], 1000)
    nav = {"A": [{"date": "2025-01-02", "nav": 10}], "B": [{"date": "2025-01-02", "nav": 2}]}
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: e.daily_run(session.session_id, nav, date(2025, 1, 2)), range(4)))
    saved = e.get_status(session.session_id)
    assert len(saved.equity_curve) == 1
    assert saved.strategy_state["days"] == 1


def test_api_advances_next_complete_session_after_creation(tmp_path, monkeypatch):
    import asyncio
    from backend.api import fund_quant
    from backend.fund_quant.data import storage
    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: TwoDayStrategy))
    e = FundPaperEngine(str(tmp_path))
    e.set_risk_pipeline(RiskPipeline())
    session = e.start("test", ["A", "B"], 1000, confirmation_delays={
        "A": {"subscription_confirm_days": 0}, "B": {"subscription_confirm_days": 0},
    })
    session.created_at = "2025-01-03T09:00:00"
    e._save_session(session)
    nav = {"A": [{"date": "2025-01-02", "nav": 10}, {"date": "2025-01-03", "nav": 10},
                  {"date": "2025-01-06", "nav": 10}, {"date": "2025-01-07", "nav": 10}],
           "B": [{"date": "2025-01-02", "nav": 2}, {"date": "2025-01-03", "nav": 3},
                  {"date": "2025-01-06", "nav": 4}, {"date": "2025-01-07", "nav": 5}]}
    monkeypatch.setattr(fund_quant, "fund_paper_engine", e)
    monkeypatch.setattr(storage, "get_nav_history", lambda code: nav[code])
    req = fund_quant.PaperTradeRunRequest(paper_trade_id=session.session_id)
    assert asyncio.run(fund_quant.paper_trade_run(req))["data"]["message"] == "已运行"
    assert e.get_status(session.session_id).last_run_date == "2025-01-03"
    asyncio.run(fund_quant.paper_trade_run(req))
    status = asyncio.run(fund_quant.paper_trade_status(session.session_id))["data"]
    assert status["last_run_date"] == "2025-01-06"
    assert len(status["pending_orders"]) == 1
    asyncio.run(fund_quant.paper_trade_run(req))
    assert e.get_status(session.session_id).positions["B"]["avg_price"] == 5


def test_redemption_survives_restart_and_nav_correction_preserves_original_book(tmp_path, monkeypatch):
    import asyncio
    from backend.api import fund_quant
    from backend.core.backtest import NoCost
    from backend.fund_quant.data import storage

    class SellOnce(Strategy):
        def on_data(self, bar):
            if bar.date == date(2025, 1, 2):
                self.ctx.emit(Signal("", "test", bar.fund_code, Direction.CLOSE_LONG, bar.nav, 1))

    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: SellOnce))
    def make_engine():
        engine = FundPaperEngine(str(tmp_path))
        engine.set_risk_pipeline(RiskPipeline())
        engine.set_cost_model(NoCost())
        return engine

    code = "000002"
    engine = make_engine()
    initial = engine.start("test", [code], 100, confirmation_delays={
        code: {"redemption_confirm_days": 2, "cash_arrival_days": 3},
    })
    initial.cash = 0
    initial.positions = {code: {"shares": 1, "avg_price": 10, "entry_date": "2024-12-10"}}
    engine._save_session(initial)
    days = [2, 3, 6, 7, 8]
    history = [{"date": date(2025, 1, day).isoformat(), "nav": nav}
               for day, nav in zip(days, [10, 10, 13, 14, 15])]
    for day in days:
        session = make_engine().daily_run(initial.session_id, {code: history}, date(2025, 1, day))
        if day < 7:
            assert session.positions[code]["shares"] == 1
            assert not session.trade_log
        if day < 8:
            assert session.cash_available == 0
    assert session.cash_available == 10
    assert session.trade_log[0]["pricing_date"] == "2025-01-03"
    assert session.trade_log[0]["date"] == "2025-01-07"

    stale_history = [row.copy() for row in history]
    history[1]["nav"] = 12
    restarted = make_engine()
    monkeypatch.setattr(fund_quant, "fund_paper_engine", restarted)
    monkeypatch.setattr(storage, "get_nav_history", lambda _: history)
    req = fund_quant.PaperTradeRunRequest(paper_trade_id=initial.session_id)
    assert "更正" in asyncio.run(fund_quant.paper_trade_run(req))["data"]["message"]
    corrected = restarted.get_status(initial.session_id)
    assert corrected.cash_available == 12 and corrected.trade_log[0]["price"] == 12
    assert len(corrected.nav_corrections) == 1
    assert corrected.nav_corrections[0]["previous"]["trade_log"][0]["price"] == 10
    assert corrected.nav_corrections[0]["previous"]["cash"] == 10
    asyncio.run(fund_quant.paper_trade_run(req))
    assert len(restarted.get_status(initial.session_id).nav_corrections) == 1
    stale_attempt = restarted.daily_run(initial.session_id, {code: stale_history}, date(2025, 1, 8),
                                        expected_progress=("2025-01-08", 0))
    assert stale_attempt.cash_available == 12
    assert len(stale_attempt.nav_corrections) == 1


def test_nav_paper_route_rejects_listed_etfs_at_creation_and_run(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    import pytest
    from fastapi import HTTPException
    from backend.api import fund_quant, funds

    code = "518880"
    engine = FundPaperEngine(str(tmp_path))
    old = engine.start("etf_rotation_aurora", [code], 1000)
    monkeypatch.setattr(fund_quant, "fund_paper_engine", engine)
    monkeypatch.setattr(funds, "load_funds_from_file", AsyncMock(return_value=[
        {"fund_code": code, "market_type": "on_exchange", "trade_mode": "t0"}
    ]))
    cases = [
        (fund_quant.paper_trade_start, fund_quant.PaperTradeStartRequest(
            strategy_name="etf_rotation_aurora", fund_codes=[code],
        )),
        (fund_quant.paper_trade_run, fund_quant.PaperTradeRunRequest(paper_trade_id=old.session_id)),
    ]
    for handler, request in cases:
        with pytest.raises(HTTPException) as error:
            asyncio.run(handler(request))
        assert error.value.status_code == 400
    assert engine.get_status(old.session_id).equity_curve == []


def test_cooldown_is_isolated_by_account_and_uses_trading_day(tmp_path, monkeypatch):
    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: TwoDayStrategy))
    e = FundPaperEngine(str(tmp_path))
    first = e.start("test", ["A", "B"], 1000)
    second = e.start("test", ["A", "B"], 1000)
    nav = {"A": [{"date": "2025-01-02", "nav": 10}, {"date": "2025-01-03", "nav": 10}],
           "B": [{"date": "2025-01-02", "nav": 2}, {"date": "2025-01-03", "nav": 3}]}
    for account in (first, second):
        e.daily_run(account.session_id, nav, date(2025, 1, 2))
        result = e.daily_run(account.session_id, nav, date(2025, 1, 3))
        assert len(result.pending_orders) == 1
        assert result.risk_state["cooldown"]["B"] == ["2025-01-03T00:00:00"]


def test_builtin_rotation_generates_and_fills_after_history_accumulates(tmp_path):
    from datetime import timedelta
    import backend.fund_quant.adapter  # register actual strategies
    e = FundPaperEngine(str(tmp_path))
    codes = ["510300", "518880"]
    session = e.start("etf_rotation_aurora", codes, 50000, {"momentum_days": 5, "rebalance_days": 1,
                      "etf_pool": {"510300": "a", "518880": "b"}, "max_single_weight": .2})
    first = date(2025, 1, 1)
    for i in range(20):
        day = first + timedelta(days=i)
        nav = {code: [{"date": day.isoformat(), "nav": 1 + i * (.01 if code == "510300" else .005)}]
               for code in codes}
        session = e.daily_run(session.session_id, nav, day)
    assert len(session.strategy_state["_hist"]["510300"]) == 20
    assert session.positions
    assert session.trade_log
    assert session.cash < session.initial_capital


def test_purchase_reserves_fee_and_never_makes_cash_negative(tmp_path, monkeypatch):
    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: TwoDayStrategy))
    e = FundPaperEngine(str(tmp_path))
    e.set_risk_pipeline(RiskPipeline())
    class TenPercentFee:
        def calc(self, signal, fill):
            return fill.price * fill.volume * .1
    e.set_cost_model(TenPercentFee())
    session = e.start("test", ["A", "B"], 30)
    nav = {"A": [{"date": "2025-01-02", "nav": 1}, {"date": "2025-01-03", "nav": 1}, {"date": "2025-01-06", "nav": 1}],
           "B": [{"date": "2025-01-02", "nav": 2}, {"date": "2025-01-03", "nav": 3}, {"date": "2025-01-06", "nav": 4}]}
    e.daily_run(session.session_id, nav, date(2025, 1, 2))
    e.daily_run(session.session_id, nav, date(2025, 1, 3))
    result = e.daily_run(session.session_id, nav, date(2025, 1, 6))
    assert result.cash >= -1e-8
    assert result.positions["B"]["shares"] < 7.5


def test_multiple_same_day_buys_share_cash_and_fee_budget(tmp_path, monkeypatch):
    class BuyBoth(Strategy):
        def on_data(self, point):
            self.ctx.emit(Signal(id="", strategy="both", symbol=point.fund_code,
                                 direction=Direction.LONG, price=point.nav, volume=10, confidence=1))
    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: BuyBoth))
    e = FundPaperEngine(str(tmp_path))
    e.set_risk_pipeline(RiskPipeline())
    class Fee:
        def calc(self, signal, fill):
            return fill.price * fill.volume * .1
    e.set_cost_model(Fee())
    session = e.start("test", ["A", "B"], 30)
    nav = {code: [{"date": "2025-01-02", "nav": 2}, {"date": "2025-01-03", "nav": 2}]
           for code in ("A", "B")}
    e.daily_run(session.session_id, nav, date(2025, 1, 2))
    result = e.daily_run(session.session_id, nav, date(2025, 1, 3))
    assert result.cash >= -1e-8
    assert set(result.positions) == {"A", "B"}
    assert sum(item["shares"] * 2 * 1.1 for item in result.positions.values()) <= 30 + 1e-8


def test_minimum_holding_period_survives_restart(tmp_path, monkeypatch):
    from backend.fund_quant.risk.risk_checks import MinHoldingCheck
    class BuyThenSell(Strategy):
        def on_data(self, point):
            held = self.ctx.execution.get_position(point.fund_code)
            self.ctx.emit(Signal(id="", strategy="test", symbol=point.fund_code,
                                 direction=Direction.CLOSE_LONG if held else Direction.LONG,
                                 price=point.nav, volume=5, confidence=1))
    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: BuyThenSell))
    e = FundPaperEngine(str(tmp_path))
    pipeline = RiskPipeline()
    pipeline.add(MinHoldingCheck(min_days=7))
    e.set_risk_pipeline(pipeline)
    session = e.start("test", ["A"], 1000)
    nav = {"A": [{"date": "2025-01-02", "nav": 2}, {"date": "2025-01-03", "nav": 2}]}
    e.daily_run(session.session_id, nav, date(2025, 1, 2))
    result = e.daily_run(session.session_id, nav, date(2025, 1, 3))
    assert result.positions["A"]["entry_date"] == "2025-01-03"
    assert not result.pending_orders
    assert result.last_decisions[0]["status"] == "rejected"
    assert "最低" in result.last_decisions[0]["reason"]


def test_rejected_large_buy_does_not_cooldown_next_valid_buy(tmp_path, monkeypatch):
    class VaryingBuy(Strategy):
        def on_data(self, point):
            self.ctx.emit(Signal(id="", strategy="test", symbol=point.fund_code, direction=Direction.LONG,
                                 price=point.nav, volume=80 if point.date.day == 2 else 20, confidence=1))
    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: VaryingBuy))
    e = FundPaperEngine(str(tmp_path))
    session = e.start("test", ["A"], 100)
    nav = {"A": [{"date": "2025-01-02", "nav": 1}, {"date": "2025-01-03", "nav": 1}]}
    first = e.daily_run(session.session_id, nav, date(2025, 1, 2))
    assert first.last_decisions[0]["status"] == "rejected"
    assert "单基金" in first.last_decisions[0]["reason"]
    second = e.daily_run(session.session_id, nav, date(2025, 1, 3))
    assert second.last_decisions[0]["status"] == "pending"
    assert len(second.pending_orders) == 1


def test_multiple_buys_reserve_cash_across_signals(tmp_path, monkeypatch):
    from backend.fund_quant.risk.risk_checks import CashReserveCheck
    class Buys(Strategy):
        def on_data(self, point):
            volume = 60 if point.fund_code == "A" else 36
            self.ctx.emit(Signal(id="", strategy="test", symbol=point.fund_code, direction=Direction.LONG,
                                 price=1, volume=volume, confidence=1))
    monkeypatch.setattr(StrategyRegistry, "get", classmethod(lambda cls, name: Buys))
    e = FundPaperEngine(str(tmp_path))
    pipeline = RiskPipeline()
    pipeline.add(CashReserveCheck(.05))
    e.set_risk_pipeline(pipeline)
    session = e.start("test", ["A", "B"], 100)
    nav = {code: [{"date": "2025-01-02", "nav": 1}] for code in ("A", "B")}
    result = e.daily_run(session.session_id, nav, date(2025, 1, 2))
    assert [row["status"] for row in result.last_decisions] == ["pending", "rejected"]
    assert "现金" in result.last_decisions[1]["reason"]
    assert len(result.pending_orders) == 1


def test_atomic_save_retries_transient_replace_failure(tmp_path, monkeypatch):
    import os
    from backend.fund_quant.paper import paper_engine
    e = FundPaperEngine(str(tmp_path))
    session = e.start("test", ["A"], 100)
    original_replace = os.replace
    attempts = []
    def replace_once_busy(src, dst):
        attempts.append(1)
        if len(attempts) == 1:
            raise PermissionError("temporarily busy")
        return original_replace(src, dst)
    monkeypatch.setattr(paper_engine.os, "replace", replace_once_busy)
    session.cash = 80
    e._save_session(session)
    assert len(attempts) == 2
    assert e.get_status(session.session_id).cash == 80


def test_atomic_save_failure_preserves_existing_account(tmp_path, monkeypatch):
    import pytest
    from backend.fund_quant.paper import paper_engine
    e = FundPaperEngine(str(tmp_path))
    session = e.start("test", ["A"], 100)
    def denied(src, dst):
        raise PermissionError("busy")
    monkeypatch.setattr(paper_engine.os, "replace", denied)
    session.cash = 80
    with pytest.raises(PermissionError):
        e._save_session(session)
    assert e.get_status(session.session_id).cash == 100
    assert len(list(tmp_path.iterdir())) == 1
