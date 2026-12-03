from decimal import Decimal as D

import pytest

from backend.fund_quant.factors.studies.qdii_premium import choose_buy, dated_premium, replay


def test_premium_uses_passed_notice_deadline_and_excludes_same_ny_date():
    days = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
    quotes = {day: {"close": D("1.20")} for day in days}
    nav = (days[:2], dict(zip(days[:2], [1.0, 50.0])))
    ndx = (days, dict(zip(days, [100, 100, 110, 1_000])))
    fx = (days, {day: 7 for day in days})

    out = dated_premium(quotes, nav, ndx, fx)

    assert "2024-01-04" not in out
    signal = out["2024-01-05"]
    assert signal["nav_date"] == "2024-01-02"
    assert signal["nasdaq_date"] == signal["publication_deadline"] == "2024-01-04"
    assert signal["premium"] == pytest.approx(1.2 / 1.1 - 1)


def test_premium_waits_at_most_three_signals_and_skips_limit_up_open():
    dates = [f"2026-01-{i:02d}" for i in range(1, 8)]
    market = {day: {"close": D("1.00"), "open": D("1.02")} for day in dates}
    signals = {day: {"premium": .05} for day in dates}

    assert choose_buy(dates, market, signals, set(), 1, 6, "premium") == 4
    assert choose_buy(dates, market, signals, set(), 1, 6, "premium_one") == 2
    market[dates[4]]["open"] = D("1.10")
    assert choose_buy(dates, market, signals, set(), 1, 6, "premium") == 5


def test_replay_applies_split_even_when_there_is_no_quote_on_ex_date():
    dates = ["2021-12-30", "2021-12-31", "2022-01-14", "2022-01-17"]
    market = {
        day: {"open": price, "close": price}
        for day, price in zip(dates, [D(5), D(5), D(1), D(1)])
    }
    costs = {"commission": 0, "minimum_fee": 0, "slippage": 0}

    account = replay(dates, market, {}, set(), (dates[1], dates[-1]), "fixed", costs, D(500))

    assert account["units"] == 1000
    assert account["final"] == 1000
    assert account["max_drawdown"] == 0
