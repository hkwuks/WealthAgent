from decimal import Decimal as D

import pytest

from backend.fund_quant.factors.studies.qdii_pair_switch import SYMBOLS, choose, dated_pair, replay


def quote(price):
    return {"open": D(price), "close": D(price), "volume": 10_000_000}


def test_dated_pair_uses_old_shared_nav_and_normalizes_split():
    days = ["2022-01-10", "2022-01-11", "2022-01-12", "2022-01-13", "2022-01-14"]
    bars = {s: {d: quote("1") for d in days} for s in SYMBOLS}
    del bars["513100"]["2022-01-13"]
    ndx = days, dict(zip(days, [100, 100, 100, 100, 800]))
    fx = days, {d: 7 for d in days}
    nav = {"513100": (days[:2], {days[0]: 5, days[1]: 7}), "513300": (days[:1], {days[0]: 1})}

    result = dated_pair(days, bars, nav, ndx, fx)

    assert "2022-01-12" not in result
    assert result["2022-01-14"]["nav_date"] == "2022-01-10"
    assert result["2022-01-14"]["ndx_date"] == "2022-01-13"
    assert result["2022-01-14"]["spread"] == pytest.approx(0)
    assert result["2022-01-14"]["fair"] == {s: 1 for s in SYMBOLS}


@pytest.mark.parametrize("anchor,premiums,expected", [
    ("513100", (.05, .03), "513300"), ("513300", (.03, .05), "513100"),
    ("513100", (.019, -.10), "513100"), ("513300", (.05, .052), "513300"),
])
def test_signed_premium_choice(anchor, premiums, expected):
    assert choose(anchor, {"premium": dict(zip(SYMBOLS, premiums))}) == expected


def test_rotation_waits_for_blocked_purchase_and_keeps_prior_day_decision():
    days = ["2020-12-31", "2021-01-04", "2021-01-29", "2021-02-01", "2021-02-02", "2021-02-03"]
    bars = {s: {d: quote("1") for d in days} for s in SYMBOLS}
    bars["513300"]["2021-02-01"] = quote("1.10")
    signals = {"2021-01-29": {"premium": {"513100": .05, "513300": 0}},
               "2021-02-01": {"premium": {"513100": 0, "513300": .05}}}
    costs = {"commission": 0, "minimum_fee": 5, "slippage": 0}

    result = replay(days, bars, signals, (days[1], days[-1]), "rotate", costs, D(500))
    month = result["months"]["2021-02"]

    assert month["blocked"] == ["2021-02-01"]
    assert month["executed"] == "2021-02-02"
    assert month["signal_day"] == "2021-01-29"
    assert month["switched_from"] == "513100" and month["intended"] == "513300"
    assert month["fees"] == 10 and result["commission"] == 20 and result["final"] == 980
