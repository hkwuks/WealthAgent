from copy import deepcopy

import pytest

from backend.fund_quant.factors.studies import free_cashflow_expanded as study


def test_listed_cash_dividend_stays_in_market_account_and_indices_are_separate(monkeypatch):
    days = ["2025-02-27", "2025-02-28", "2025-03-03", "2025-03-04"]
    monkeypatch.setattr(study, "END", days[-1])
    monkeypatch.setattr(study, "ETF_WINDOWS", {"test": (days[1], days[-1])})
    monkeypatch.setattr(study, "INDEX_WINDOWS", {"test": (days[0], days[-1])})
    raw = {"bars": [], "dividends": [], "splits": {}}
    for day in days:
        raw["bars"].append({"date": day, "open": "1", "close": "1", "high": "1", "low": "1", "volume": "1000000"})
    assets = {code: deepcopy(raw) for code in (*study.ETF_SYMBOLS, "511010", "518880")}
    for bar in assets["159399"]["bars"][-2:]:
        bar.update(open="0.99", high="0.99", low="0.99", close="0.99")
    assets["159399"]["dividends"] = [[days[2], days[3], "0.01"]]
    indices = {"980092": dict(zip(days, (1000, 1200, 900, 1100))),
               "480092": dict(zip(days, (1000, 1300, 1100, 1200)))}
    packet = {"assets": assets, "indices": indices, "issuer_480092_annual_percent": {}}
    result = study.run(packet)
    holdings = result["etf_results"]["test"]["regular"]["buy_hold"]
    assert holdings["159201"]["initial_day"] == days[1]
    assert holdings["159399"]["final"] == pytest.approx(holdings["159201"]["final"], abs=0.5)
    assert result["dividend_check"]["159399"] == {"count": 1, "per_unit_cash": "0.01", "pay_dates_in_study": 1}
    assert result["index_only"]["test"]["480092"]["cumulative_return"] == pytest.approx(.20)
    assert result["index_only"]["test"]["480092"]["annualized"] is None
    assert result["index_only"]["test"]["980092"]["max_drawdown"] == pytest.approx(.25)
    assets["159399"]["bars"].pop()
    with pytest.raises(ValueError, match="159399 lacks a tradable quote"):
        study.run(packet)
