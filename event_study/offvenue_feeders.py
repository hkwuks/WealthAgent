"""Reproduce fee- and settlement-aware feeder fund comparisons from public inputs."""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_DOWN
import json
from pathlib import Path

import pandas as pd

from event_study.dividend_bank import asset as etf_asset, simulate as simulate_etf
from backend.fund_quant.backtest.research_inputs import CAPITAL, COST, money

LAST = "2026-12-01"
START = "2022-03-01"
ZERO = Decimal(0)
SHARES = Decimal(".01")
PAIRS = {
    "broad": ("460300", "006131", "510300"),
    "dividend": ("012643", "012644", "515080"),
    "lowvol": ("007466", "007467", "512890"),
}
ALLOC = ("0.60", "0.20", "0.20")


def parsed_fund(raw, calendar):
    nav = {stamp: Decimal(str(value)) for stamp, value in raw["nav"].items()}
    if not set(calendar).issubset(nav) or any(not v.is_finite() or v <= 0 for v in nav.values()):
        raise ValueError("The fund needs valid NAV on every shared trading day.")
    dividends = {}
    for ex, pay, amount in raw["dividends"]:
        amount = Decimal(amount)
        if ex in dividends or pay < ex or ex not in nav or amount <= 0:
            raise ValueError(f"Invalid distribution on {ex}.")
        dividends[ex] = (pay, amount)
    terms = [(start, Decimal(buy), [(end, Decimal(rate)) for end, rate in exits])
             for start, buy, exits in raw["terms"]]
    if not terms or [start for start, *_ in terms] != sorted({t[0] for t in terms}):
        raise ValueError("Missing, duplicate or unordered fee schedules.")
    for _, buy, exits in terms:
        bounds = [end for end, _ in exits[:-1]]
        if (not exits or exits[-1][0] is not None or sorted(set(bounds)) != bounds
                or not all(0 <= r < 1 for r in [buy, *(rate for _, rate in exits)])):
            raise ValueError("Invalid subscription or redemption schedule.")
    return nav, dividends, terms


def entry_fee(gross, rate):
    return money(gross - gross / (1 + rate))


def rate_for_day(terms, day):
    for start, buy, exits in reversed(terms):
        if start <= day:
            return buy, exits
    raise ValueError(f"Missing fees effective on {day}.")


def redeem(lots, units, nav, confirmed, terms):
    left = units
    fee = ZERO
    kept = []
    for bought, quantity in lots:
        if bought >= confirmed and left:
            raise ValueError("Cannot sell unconfirmed shares.")
        used = min(left, quantity)
        if used:
            age = (confirmed - bought).days
            rate = next(value for until, value in terms if until is None or age < until)
            fee += used * nav * rate
        if quantity > used:
            kept.append((bought, quantity - used))
        left -= used
    if left:
        raise ValueError("Redemption exceeds holdings.")
    gross = money(units * nav)
    fee = money(fee)
    return kept, gross, fee


def simulate(funds, calendar, weights, start, end, *, discount, lag, frequency,
             capital=CAPITAL, reinvest=False):
    date_objs = [date.fromisoformat(day) for day in calendar]
    start_index = calendar.index(start)
    end_index = calendar.index(end)
    positions = {code: [] for code in weights}
    cash = Decimal(capital)
    due = defaultdict(Decimal)
    buy_plan = {}
    ready = start_index
    curve, transactions = [], []
    prior_period = None
    unmet_cash = 0
    sale_wait = 0

    def advance(i, decide):
        nonlocal cash, buy_plan, ready, prior_period, unmet_cash, sale_wait
        stamp = calendar[i]
        # The prospectus allows NAV publication during the next day; use the last day known before today's cutoff.
        reference_day = calendar[i-2]
        cash += due.pop(i, ZERO)
        units = {s: sum((qty for _, qty in positions[s]), ZERO) for s in weights}
        equity_before = cash + sum(due.values()) + sum(units[s] * funds[s][0][reference_day] for s in weights)
        price = {s: funds[s][0][stamp] for s in weights}
        confirmed = date_objs[i+1]

        for s in weights:
            event = funds[s][1].get(stamp)
            if event is None or units[s] == 0:
                continue
            pay, per_unit = event
            distribution = money(units[s] * per_unit)
            if reinvest and i < end_index:
                added = money(distribution/price[s])
                positions[s].append((confirmed, added))
            else:
                payment_index = bisect_left(calendar, pay)
                if payment_index == i:
                    cash += distribution
                else:
                    due[payment_index] += distribution

        period = decide()
        decision = period != prior_period
        if decision:
            prior_period = period
        if (decision and i < end_index) or i == end_index:
            target = {s: equity_before*Decimal(w) if i < end_index else ZERO for s,w in weights.items()}
            buy_plan = {}
            ready = i
            for s in weights:
                ref = funds[s][0][reference_day]
                current = units[s]*ref
                delta = target[s]-current
                if delta > 0 and i < end_index:
                    buy_plan[s] = money(delta)
                    continue
                if i == end_index:
                    quantity = units[s]
                else:
                    quantity = (-delta/ref).quantize(SHARES, rounding=ROUND_DOWN)
                    if quantity < 1:
                        continue
                    if units[s]-quantity < 1:
                        quantity = units[s]
                if quantity == 0:
                    continue
                _, exits = rate_for_day(funds[s][2], stamp)
                positions[s], gross, fee = redeem(positions[s], quantity, price[s], confirmed, exits)
                due[i+lag] += gross-fee
                ready = i+lag
                transactions.append(dict(date=stamp, code=s, side="sell", gross=float(gross),
                                         fee=float(fee), confirm=calendar[i+1], available=calendar[i+lag]))
        if buy_plan and i < ready:
            sale_wait += 1
        if buy_plan and ready <= i < end_index:
            for s, desire in buy_plan.items():
                gross = min(desire, cash)
                if gross < desire:
                    unmet_cash += 1
                if gross < 1:
                    continue
                rate, _ = rate_for_day(funds[s][2], stamp)
                fee = entry_fee(gross, rate*discount)
                added = money((gross-fee)/price[s])
                if added:
                    positions[s].append((confirmed, added))
                    cash -= gross
                    transactions.append(dict(date=stamp, code=s, side="buy", gross=float(gross),
                                             fee=float(fee), confirm=calendar[i+1]))
            buy_plan = {}
        value = cash + sum(due.values()) + sum(price[s]*sum(qty for _,qty in lots)
                                                  for s,lots in positions.items())
        assert cash >= 0
        curve.append(float(money(value)))

    from backend.core import BacktestConfig, BacktestEngine

    def target_period(i):
        stamp = calendar[i]
        if frequency == "quarterly":
            return stamp[:4], (int(stamp[5:7]) - 1) // 3
        return stamp[:4] if frequency == "annual" else "hold"

    BacktestEngine(BacktestConfig(initial_capital=capital)).run_sessions(
        range(start_index, end_index + 1), advance, decide=target_period,
    )

    assert all(not h for h in positions.values())
    final = curve[-1]
    series = pd.Series([capital, *curve], dtype=float)
    peak = series.cummax()
    drawdown = float((1-series/peak).max())
    daily = series.pct_change().dropna()
    std = daily.std()
    years = (date_objs[end_index]-date_objs[start_index]).days/365.25
    return dict(final=final, max_drawdown=drawdown,
                sharpe=float(daily.mean()/std*252**.5) if std>0 else None,
                calmar=((final/capital)**(1/years)-1)/drawdown if years>0 and drawdown>0 else None,
                turnover=sum(t["gross"] for t in transactions)/capital,
                fees=round(sum(t["fee"] for t in transactions),2), wait_days=sale_wait,
                cash_constrained_buys=unmet_cash, trades=len(transactions),
                first=transactions[:3], last=transactions[-3:])


def run(inputs):
    etfs = {code: etf_asset(raw) for code, raw in inputs["etfs"].items()}
    etf_calendar = sorted(etfs["510300"][0])
    calendar = [day for day in etf_calendar if "2022-02-25" <= day <= LAST]
    if calendar[-1] != LAST:
        raise ValueError("The price panel does not reach the study end.")
    settlement = inputs["settlement_after_end"]
    if len(settlement) < 7 or settlement != sorted(set(settlement)) or settlement[0] <= LAST:
        raise ValueError("Seven later trading dates are required to model outstanding cash.")
    funds = {s:parsed_fund(raw, calendar) for s,raw in inputs["funds"].items()}
    calendar += settlement
    periods = {
        "common": (START,LAST), "2022": (START,"2022-12-30"),
        "2023": ("2023-01-03","2023-12-29"),
        "2024": ("2024-01-02","2024-12-31"), "2025": ("2025-01-02","2025-12-31"),
        "2026": ("2026-01-05",LAST),
    }
    scenarios = {
        "discounted": (Decimal(".10"),2,False),
        "full_fee": (Decimal("1"),2,False),
        "lag_3": (Decimal(".10"),3,False),
        "lag_7": (Decimal(".10"),7,False),
        "reinvest": (Decimal(".10"),2,True),
    }
    results = {"periods":periods,"hold":{},"portfolio":{}}
    for name,(start,end) in periods.items():
        results["hold"][name] = {}
        results["portfolio"][name] = {}
        for capital in (CAPITAL, 5_000) if name=="common" else (CAPITAL,):
            hold = results["hold"][name].setdefault(str(capital),{})
            groups = results["portfolio"][name].setdefault(str(capital),{})
            for variant, picked in enumerate(zip(*PAIRS.values())):
                label = ("A","C","ETF")[variant]
                for group,s in zip(PAIRS,picked):
                    if label=="ETF":
                        hold[f"{group}_{label}"] = {
                            key:simulate_etf(etfs,etf_calendar,{"default":{s:"1"}},start,end,COST,"hold",
                                             capital=capital, execution_at_close=close)
                            for key,close in (("base",False),("same_close",True))}
                    else:
                        hold[f"{group}_{label}"] = {key:simulate(
                            funds,calendar,{s:"1"},start,end,discount=d,lag=lag,
                            frequency="hold",capital=capital,reinvest=reinvest)
                            for key,(d,lag,reinvest) in scenarios.items() if lag==2}
                for cadence in ("annual","quarterly"):
                    weights = dict(zip(picked,ALLOC))
                    if label=="ETF":
                        groups[f"{cadence}_{label}"] = {"base":simulate_etf(
                            etfs,etf_calendar,{"default":weights},start,end,COST,cadence,capital=capital)}
                    else:
                        groups[f"{cadence}_{label}"] = {key:simulate(
                            funds,calendar,weights,start,end,discount=d,lag=lag,
                            frequency=cadence,capital=capital,reinvest=reinvest)
                            for key,(d,lag,reinvest) in scenarios.items()}
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = json.loads(args.inputs.read_text(encoding="utf-8"))
    args.output.write_text(json.dumps(run(data),allow_nan=False,indent=2),encoding="utf-8")
