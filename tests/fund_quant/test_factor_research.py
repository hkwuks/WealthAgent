from datetime import datetime, timedelta

import pandas as pd
import pytest

from backend.fund_quant.factors.research_data import DailyMarket, EXCHANGE_TZ
from backend.fund_quant.factors.research import ResearchService
from backend.fund_quant.factors.research_evaluation import settings
from backend.fund_quant.factors.research_evaluation import PreparedFactor, run_window
from backend.fund_quant.backtest.factor_execution import new_account, order_fee, step


def market(change=False):
    base = pd.bdate_range("2025-01-01", periods=140)
    rows = {}
    for index, symbol in enumerate(("510300", "600036", "510500")):
        data = []
        for i, day in enumerate(base):
            close = 10 + ((index + 1) * i / 100) + (0.03 if i % 5 else 0)
            if change and i >= 100:
                close *= 1.05 if i % 2 else 0.95
            data.append(dict(date=day.strftime("%Y-%m-%d"), open=close, close=close,
                             high=close * 1.001, low=close * 0.999,
                             volume=100000 if i % 7 else 300000))
        rows[symbol] = data
    return DailyMarket(rows)


def test_save_test_and_paper_uses_frozen_version(tmp_path):
    dates = market().calendar
    now = [datetime.combine(dates[124], datetime.min.time(), EXCHANGE_TZ) + timedelta(hours=18)]
    service = ResearchService(tmp_path / "factors.sqlite", loader=lambda *a, **kw: market(),
                              clock=lambda: now[0])
    factor = service.save({"label": "可信信号", "formula": "close", "mode": "event", "threshold": 0})
    config = {"symbols": ["510300", "600036", "510500"], "start": dates[2].date().isoformat(),
              "end": dates[120].date().isoformat(), "horizon": 3, "top": 1}
    report = service.test(factor["id"], factor["version"], config)
    assert report["holdout"]["equity"] > 0
    assert report["search"]["fills"]
    assert all(t["signal"] < t["day"] for t in report["search"]["fills"])
    session = service.start(report["id"])
    assert session["actual_cash"] == 0 and not session["account"]["fills"]
    version2 = service.save({"id": factor["id"], "label": "修改", "formula": "-close",
                             "mode": "event", "threshold": 0})
    assert version2["version"] == 2
    now[0] += dates[125] - dates[124]
    first = service.run(session["id"])
    assert first["account"]["pending"] is not None and not first["account"]["fills"]
    now[0] += dates[126] - dates[125]
    restarted = ResearchService(tmp_path / "factors.sqlite", loader=lambda *a, **kw: market(),
                                clock=lambda: now[0])
    second = restarted.run(session["id"])
    assert second["factor"]["version"] == 1
    assert second["account"]["fills"]
    assert restarted.run(session["id"])["account"] == second["account"]
    restarted.stop(session["id"])
    assert restarted.run(session["id"])["status"] == "stopped"


def test_search_order_uses_only_search_window(tmp_path):
    settings = {"symbols": ["510300", "600036", "510500"], "start": "2025-01-01",
                "end": "2025-07-01", "horizon": 3, "top": 1}
    a = ResearchService(tmp_path / "a.sqlite", loader=lambda *a, **kw: market()).discover(settings)
    b = ResearchService(tmp_path / "b.sqlite", loader=lambda *a, **kw: market(True)).discover(settings)
    assert a["attempted"] > len(a["candidates"]) > 1
    assert [(r["formula"], r["score"]) for r in a["candidates"]] == [
        (r["formula"], r["score"]) for r in b["candidates"]]
    assert [r["holdout"]["equity"] for r in a["candidates"]] != [
        r["holdout"]["equity"] for r in b["candidates"]]


def test_disclosures_unavailable_before_publication():
    df = market().frames["510300"]
    rows = [{"date": day.date().isoformat(), "published": "2025-01-02T16:00:00+08:00",
             "pb": 2.0, **record.to_dict()} for day, record in df.iloc[:3].iterrows()]
    result = DailyMarket({"510300": rows})
    assert result.frames["510300"]["pb"].iloc[:2].isna().all()
    assert result.frames["510300"]["pb"].iloc[2] == pytest.approx(2.0)


def test_etf_execution_settles_lots_dividend_split_and_exit():
    def row(date, price, **fields):
        return dict(date=date, open=price, high=price, low=price, close=price, volume=100000, **fields)

    inputs = DailyMarket({"510300": [
        row("2024-01-02", 10), row("2024-01-03", 10),
        row("2024-01-04", 4.75, dividend=.50, split=2),
    ]})
    config = settings({"symbols": ["510300"], "initial": 5000})
    account = new_account(config["initial"])
    for day, next_weights in zip(inputs.calendar, ({"510300": 1}, {}, None)):
        step(account, inputs, day, config, next_weights)
    assert [f["quantity"] for f in account["fills"]] == [400, 800]
    assert [f["day"] for f in account["fills"]] == ["2024-01-03", "2024-01-04"]
    assert account["dividends"] == 200.00
    assert account["cash"] == pytest.approx(4989.22)
    assert account["positions"] == {}
    assert order_fee("600036", "2024-01-04", 4000, True, config) == 7.04


def test_blocked_exit_retries_without_filling_at_the_limit():
    inputs = DailyMarket({"510300": [
        dict(date=date, open=price, low=price, high=price, close=price, volume=10000, **extra)
        for date, price, extra in (
            ("2026-01-05", 10, {}), ("2026-01-06", 10, {}),
            ("2026-01-07", 9, {"limit_down": 9}), ("2026-01-08", 9, {"limit_down": 8.1}),
        )
    ]})
    config = settings({"symbols": ["510300"]})
    account = new_account(config["initial"])
    for day, weights in zip(inputs.calendar, ({"510300": 1}, {}, None, None)):
        step(account, inputs, day, config, weights)
    assert account["blocked"][0]["day"] == "2026-01-07"
    assert account["fills"][-1]["day"] == "2026-01-08"
    assert account["fills"][-1]["signal"] == "2026-01-06"


def test_single_asset_events_compare_to_non_trigger_dates():
    external = market()
    fields = external.frames["510300"]
    rows = [dict(date=day.date().isoformat(), **series.to_dict()) for day, series in fields.iterrows()]
    inputs = DailyMarket({"510300": rows})
    config = settings({"symbols": ["510300"], "horizon": 3})
    definition = dict(label="成交量事件", formula="volume", direction=1, mode="event", threshold=250000)
    report = run_window(inputs, config, inputs.calendar, PreparedFactor(definition, inputs))
    assert report["event_samples"] > 0
    assert report["control_samples"] > report["event_samples"]
    assert report["event_spread"] is not None


def test_api_lifecycle_with_standard_app_routes(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from backend.api import factor_research
    from backend.main import app

    svc = ResearchService(tmp_path / "api.sqlite", loader=lambda *a, **kw: market())
    monkeypatch.setattr(factor_research, "service", lambda: svc)
    prefix = "/api/fund-quant/factor-research"
    with TestClient(app, raise_server_exceptions=True) as client:
        assert client.get(prefix + "/catalog").json()["data"]["symbols"]
        reply = client.post(prefix + "/factors", json={"label": "危险表达式", "formula": "lag(close, -1)"})
        assert reply.status_code == 422
        bad = client.post(prefix + "/discover", json={"symbols": [["600036"]]})
        assert bad.status_code == 422
        reply = client.post(prefix + "/factors", json={"label": "用户量比", "formula": "volume / mean(lag(volume, 1), 20)"})
        assert reply.status_code == 201
        factor = reply.json()["data"]
        selection = {"symbols": ["510300", "600036", "510500"], "start": "2025-01-01", "end": "2025-07-01"}
        discovered = client.post(prefix + "/discover", json={**selection, "families": ["momentum", "reversion"]})
        assert discovered.status_code == 200
        assert len(discovered.json()["data"]["candidates"]) > 1
        reply = client.post(prefix + "/test", json={"factor_id": factor["id"], "version": factor["version"],
                                                     "settings": selection})
        assert reply.status_code == 200
        report = reply.json()["data"]
        assert report["status"] == "verified"
        account = client.post(prefix + "/tracks", json={"report_id": report["id"]})
        assert account.status_code == 201
        key = account.json()["data"]["id"]
        assert client.get(prefix + f"/tracks/{key}").json()["data"]["actual_cash"] == 0
        assert client.post(prefix + f"/tracks/{key}/stop", json={}).json()["data"]["status"] == "stopped"
