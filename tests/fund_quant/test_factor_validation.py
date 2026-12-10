import math
from datetime import date

import pandas as pd
import pytest

from backend.fund_quant.factors.research import ResearchService
from backend.fund_quant.factors.research_data import DailyMarket


DAYS = pd.bdate_range("2021-01-01", "2025-06-30")
CODES = ("510500", "512800")
BENCHMARK = "510300"
OPTIONS = dict(symbols=list(CODES), start="2021-01-01", end="2025-06-30",
               validation=True, benchmark_symbol=BENCHMARK, horizon=5)


def market_loader(*, change_holdout=False, benchmark_floor=None):
    def load(symbols, *, end=None):
        result = {}
        for name in symbols:
            j = (*CODES, BENCHMARK).index(name)
            rows = []
            for i, day in enumerate(DAYS):
                if end and day.date() > end:
                    break
                if name == BENCHMARK and benchmark_floor and day.date() < benchmark_floor:
                    continue
                close = 10 + i * .006 + math.sin(i / (5 + 8 * j) + j) * (.6 + j)
                if change_holdout and name == CODES[0] and day.year >= 2023:
                    close *= 1 + .4 * math.sin(i / 8)
                # This fixture tests temporal isolation under extreme synthetic price changes, not liquidity.
                rows.append(dict(date=day.date().isoformat(), open=close, close=close,
                                 high=close, low=close, volume=1_000_000_000_000 + 100 * i))
            result[name] = rows
        return DailyMarket(result)
    return load


def test_validation_freezes_search_before_the_annual_comparisons(tmp_path):
    first = ResearchService(tmp_path / "first.db", loader=market_loader())
    changed = ResearchService(tmp_path / "changed.db", loader=market_loader(change_holdout=True))
    before = first.discover({**OPTIONS, "families": ["momentum", "volatility"]})
    after = changed.discover({**OPTIONS, "families": ["momentum", "volatility"]})
    assert before["holdout_start"].startswith("2023-01")
    assert [(item["formula"], item["score"]) for item in before["candidates"]] == [
        (item["formula"], item["score"]) for item in after["candidates"]]
    assert len(before["candidates"]) > 1
    report = before["candidates"][0]["validation"]
    assert report["benchmark_symbol"] == BENCHMARK
    assert report["cost_multiplier"] == 2
    assert [row["start"][:4] for row in report["years"]] == ["2023", "2024", "2025"]
    assert all(row["eligible"] for row in report["years"])
    assert report["full"]["excess_buy_hold"] is not None
    assert report["full"]["stress"]["cost"] > report["full"]["cost"]
    assert report["full"]["stress"]["buy_hold_equity"] < report["full"]["buy_hold_equity"]
    changed_net = [item["validation"]["full"]["equity"] for item in after["candidates"]]
    assert changed_net != [item["validation"]["full"]["equity"] for item in before["candidates"]]


def test_saved_factor_validation_reports_missing_benchmark_without_fake_excess(tmp_path):
    svc = ResearchService(tmp_path / "missing.db", loader=market_loader(benchmark_floor=date(2024, 1, 1)))
    factor = svc.save({"label": "月动量", "formula": "roc(close,20)"})
    result = svc.test(factor["id"], factor["version"], OPTIONS)
    validation = svc.report(result["id"])["validation"]
    assert validation["full"]["buy_hold_equity"] is None
    assert validation["full"]["excess_buy_hold"] is None
    assert validation["full"]["stress"]["buy_hold_equity"] is None
    assert validation["years"][0]["benchmark_days"] == 0
    assert validation["years"][1]["buy_hold_equity"] > 0
    assert validation["full"]["excess_cash"] == result["holdout"]["excess_cash"]
    legacy = svc.test(factor["id"], factor["version"], {**OPTIONS, "validation": False})
    assert "validation" not in legacy
    assert legacy["holdout"]["start"] > result["holdout"]["start"]


def test_validation_rejects_non_etf_benchmark(tmp_path):
    svc = ResearchService(tmp_path / "invalid.db", loader=market_loader())
    with pytest.raises(ValueError, match="基准"):
        svc.discover({**OPTIONS, "benchmark_symbol": "600036"})
