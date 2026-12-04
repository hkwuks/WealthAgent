from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import hashlib
import json
import sqlite3
from threading import Barrier, Event

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api import factor_research
from backend.fund_quant.factors.research import ResearchService
from backend.fund_quant.factors.research_data import DailyMarket, EXCHANGE_TZ
from scripts.research.import_new_money_accounts import import_accounts


def bar(day, price, volume=300000):
    return dict(date=day, open=price, close=price, high=price, low=price, volume=volume)


@pytest.mark.parametrize("symbol", ["510300", "518880"])
def test_strategy_api_freezes_conditions_and_tracks_without_report(tmp_path, monkeypatch, symbol):
    days = ["2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07", "2025-01-08", "2025-01-09"]
    prices = [10, 10.1, 10.2, 10.3, 10.4, 10.5]
    market = DailyMarket({symbol: [bar(day, price) for day, price in zip(days, prices)]})
    now = [datetime.fromisoformat(days[0] + "T16:00:00").replace(tzinfo=EXCHANGE_TZ)]
    db = tmp_path / "research.sqlite3"

    def load(*args, **kwargs):
        return market

    def service():
        return ResearchService(db, loader=load, clock=lambda: now[0])

    monkeypatch.setattr(factor_research, "service", service)
    app = FastAPI()
    app.include_router(factor_research.router)
    api = "/factor-research"
    with TestClient(app) as client:
        def save_factor(label, formula):
            return client.post(f"{api}/factors", json={"label": label, "formula": formula}).json()["data"]

        price, volume = save_factor("价格", "close"), save_factor("成交量", "volume")

        def test(factor, op, threshold):
            return dict(factor_id=factor["id"], version=factor["version"], op=op, threshold=threshold)

        definition = dict(
            label="量价条件", template="conditions", parameters={"weights": {symbol: 1}},
            conditions={"buy": {"match": "all", "tests": [test(price, ">", 10.15), test(volume, ">=", 300000)]},
                        "sell": {"match": "any", "tests": [test(price, ">=", 10.4), test(volume, "<", 0)]}},
            settings={"initial": 5000, "minimum_fee": .1},
        )
        result = client.post(f"{api}/workbench/definitions", json=definition)
        assert result.status_code == 201, result.text
        saved = result.json()["data"]
        key = saved["id"]
        assert saved["version"] == 1
        start = {"strategy_id": key, "version": 1}
        created = client.post(f"{api}/tracks", json=start).json()["data"]
        track_id = created["id"]
        assert service().tracks("portfolio")[0]["symbols"] == [symbol]
        assert created["actual_cash"] == 0
        assert client.post(f"{api}/tracks", json=start).json()["data"]["id"] == track_id

        new_conditions = {"buy": {"match": "all", "tests": [test(price, ">", 100)]}}
        revised = client.post(f"{api}/workbench/definitions",
                              json={**definition, "id": key, "conditions": new_conditions}).json()["data"]
        assert revised["version"] == 2
        catalog = client.get(f"{api}/workbench").json()["data"]
        assert [entry["version"] for entry in catalog["saved_strategies"] if entry["id"] == key] == [2, 1]

        def advance(index):
            now[0] = datetime.fromisoformat(days[index] + "T16:00:00").replace(tzinfo=EXCHANGE_TZ)
            return client.post(f"{api}/tracks/{track_id}/run").json()["data"]

        queued = advance(2)
        assert not queued["results"]["conditions"]["fills"]
        assert queued["accounts"]["conditions"]["pending"]["signal"] == days[2]
        bought = advance(3)["results"]["conditions"]["fills"]
        assert len(bought) == 1 and bought[0]["signal"] == days[2] and bought[0]["day"] == days[3]
        sold = advance(5)
        assert [fill["side"] for fill in sold["results"]["conditions"]["fills"]] == ["buy", "sell"]
        assert sold["results"]["conditions"]["fills"][-1]["signal"] == days[4]
        assert not sold["results"]["conditions"]["positions"]
        assert sold["saved_strategy"]["version"] == 1
        assert advance(5)["accounts"] == sold["accounts"]
        assert client.post(f"{api}/tracks/{track_id}/stop").json()["data"]["status"] == "stopped"
        assert advance(5)["accounts"] == sold["accounts"]
        report = client.post(f"{api}/workbench/definitions/{key}/1/run",
                             json={"start": days[0], "end": days[-1]})
        assert report.status_code == 200, report.text
        assert report.json()["data"]["kind"] == "portfolio"


def test_import_resumes_two_budgets_and_keeps_source_and_cursor(tmp_path, monkeypatch):
    frozen = "2025-01-30"
    days = [frozen, "2025-01-31", "2025-02-03"]
    weights = {"510300": .6, "511010": .3, "518880": .1}
    symbols = tuple(weights)
    config = dict(strategy="new-money-rebalance-v1", frozen_on=frozen, actual_cash=0, cash_rate=0,
                  initial_per_account=50000, monthly_deposits=[1200, 3400],
                  rules=["proportional", "underweight", "threshold"], lot=100, threshold=.05, weights=weights,
                  costs={"commission": .0003, "minimum_fee": 1, "slippage": .0001})
    origin = tmp_path / "paper.sqlite"
    with closing(sqlite3.connect(origin)) as db:
        with db:
            db.execute("CREATE TABLE config (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("CREATE TABLE sessions (day TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("INSERT INTO config VALUES (1, ?)", (json.dumps(config),))
            for day in days:
                record = dict(day=day, observed=day != frozen,
                              bars={code: bar(day, 10 + index) for index, code in enumerate(symbols)})
                db.execute("INSERT INTO sessions VALUES (?, ?)", (day, json.dumps(record)))
    before = hashlib.sha256(origin.read_bytes()).digest()
    service = ResearchService(tmp_path / "app.sqlite")
    resumed = import_accounts(service, origin)
    assert len(resumed) == 2 and sum(len(track["accounts"]) for track in resumed) == 6
    assert all(t["after"] == frozen and t["last_day"] == days[-1] and t["actual_cash"] == 0 for t in resumed)
    assert all(r["deposits"] == 1 for track in resumed for r in track["results"].values())
    assert import_accounts(service, origin) == resumed
    assert len(service.tracks("portfolio")) == 2
    assert hashlib.sha256(origin.read_bytes()).digest() == before
    assert {r["sessions"] for t in resumed for r in t["results"].values()} == {2}

    next_day = "2025-02-04"
    market = DailyMarket({code: [bar(day, 10 + i) for day in [*days, next_day]]
                          for i, code in enumerate(symbols)})
    service.loader = lambda *a, **kw: market
    service.clock = lambda: datetime.fromisoformat(next_day + "T16:00:00").replace(tzinfo=EXCHANGE_TZ)
    updated = service.run(resumed[0]["id"])
    assert {r["deposits"] for r in updated["results"].values()} == {1}
    assert {r["sessions"] for r in updated["results"].values()} == {3}
    assert updated["last_day"] == next_day
    assert service.run(updated["id"])["results"] == updated["results"]

    gap_day, recovered_day = "2025-03-03", "2025-03-04"
    partial = {code: [bar(day, 10 + i) for day in [*days, next_day, gap_day, recovered_day]
                      if day != gap_day or code != "511010"]
               for i, code in enumerate(symbols)}
    service.loader = lambda *a, end, **kw: DailyMarket({
        code: [row for row in rows if row["date"] <= end.isoformat()] for code, rows in partial.items()
    })
    service.clock = lambda: datetime.fromisoformat(gap_day + "T16:00:00").replace(tzinfo=EXCHANGE_TZ)
    waiting = service.run(updated["id"])
    assert waiting["live_status"] == "waiting_for_data"
    assert waiting["last_day"] == next_day
    assert {r["deposits"] for r in waiting["results"].values()} == {1}

    service.clock = lambda: datetime.fromisoformat(recovered_day + "T16:00:00").replace(tzinfo=EXCHANGE_TZ)
    failed_id = resumed[1]["id"]
    assert service.tracks("all")[0]["id"] == failed_id
    original_run = service.run

    def run_with_one_failure(key, **options):
        if key == failed_id:
            raise RuntimeError("isolated account failure")
        return original_run(key, **options)

    monkeypatch.setattr(service, "run", run_with_one_failure)
    service.run_active()
    assert service.track(failed_id)["live_status"] == "update_failed"
    assert service.track(failed_id)["error"] == "isolated account failure"
    progressed = service.track(updated["id"])
    assert progressed["last_day"] == recovered_day
    assert progressed["live_status"] == "updated_with_gaps"
    assert gap_day in progressed["error"] and "511010" in progressed["error"]
    for result in progressed["results"].values():
        assert result["deposits"] == 2
        assert [(row["date"], row["deposit"]) for row in result["curve"][-2:]] == [
            (gap_day, 0), (recovered_day, config["monthly_deposits"][0])
        ]
        assert all(fill["day"] != gap_day for fill in result["fills"])
    assert original_run(updated["id"])["results"] == progressed["results"]

    next_day, stop_day = "2025-03-05", "2025-03-06"
    for i, code in enumerate(symbols):
        partial[code].extend(bar(day, 10 + i) for day in (next_day, stop_day))
    requests = []
    previous_loader = service.loader

    def record_load(*args, **options):
        requests.append(args)
        return previous_loader(*args, **options)

    service.loader = record_load
    service.clock = lambda: datetime.fromisoformat(next_day + "T16:00:00").replace(tzinfo=EXCHANGE_TZ)
    monkeypatch.setattr(service, "run", original_run)
    replay = service._replay_cash
    calculating = Barrier(2, timeout=3)

    def concurrent_replay(item):
        calculating.wait()
        return replay(item)

    monkeypatch.setattr(service, "_replay_cash", concurrent_replay)
    service.run_active()
    assert len(requests) == 1
    assert all(service.track(track["id"])["last_day"] == next_day for track in resumed)

    started, finish = Event(), Event()
    service.clock = lambda: datetime.fromisoformat(stop_day + "T16:00:00").replace(tzinfo=EXCHANGE_TZ)

    def held_replay(item):
        started.set()
        assert finish.wait(4)
        return replay(item)

    monkeypatch.setattr(service, "_replay_cash", held_replay)
    key = updated["id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        updating = pool.submit(service.run, key)
        try:
            assert started.wait(2)
            stopped = pool.submit(service.stop, key).result(timeout=2)
            assert stopped["status"] == "stopped" and "results" in stopped
        finally:
            finish.set()
        assert updating.result(timeout=2) == stopped
    assert service.track(key)["last_day"] == next_day


def test_cash_preset_applies_same_deposit_to_its_comparator(tmp_path):
    days = ["2025-01-30", "2025-01-31", "2025-02-03", "2025-02-04", "2025-02-05"]
    weights = {"510500": .6, "511010": .3, "518880": .1}
    market = DailyMarket({code: [bar(day, 10 + index) for day in days] for index, code in enumerate(weights)})
    service = ResearchService(tmp_path / "app.sqlite", loader=lambda *a, **kw: market)
    result = service.portfolio("cash_underweight", dict(start=days[1], end=days[-1], initial=50000,
                                                        parameters={"monthly_contribution": 1700, "weights": weights}))
    assert set(result["coverage"]) == set(weights)
    assert set(result["results"]) == {"cash_underweight", "cash_proportional"}
    assert {r["invested"] for r in result["results"].values()} == {51700}
    assert {r["deposits"] for r in result["results"].values()} == {1}
