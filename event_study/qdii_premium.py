"""Replay a dated 513100 premium proxy against fixed-date monthly purchases."""
from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
import csv
from decimal import Decimal as D, ROUND_HALF_UP
import json
from math import isclose, log
from pathlib import Path
from statistics import mean

from backend.fund_quant.backtest.factor_execution import order_fee
from backend.fund_quant.factors.research_evaluation import block_pvalue
from backend.fund_quant.backtest.research_inputs import COST, money


SYMBOL, SPLIT = "513100", "2022-01-13"
START, END = "2021-01-01", "2026-11-30"
WINDOWS = {
    "full": (START, END),
    "development": (START, "2023-12-31"),
    "validation": ("2024-01-01", END),
    "2024": ("2024-01-01", "2024-12-31"),
    "2025": ("2025-01-01", "2025-12-31"),
    "2026": ("2026-01-01", END),
}


def from_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        return list(csv.DictReader(source))


def series(folder, name):
    rows = from_csv(folder / f"{name}.csv")
    data = {r["date"]: float(r["value"]) for r in rows}
    if len(data) != len(rows) or any(not 0 < value < float("inf") for value in data.values()):
        raise ValueError(f"Invalid dates or values in {name}")
    return sorted(data), data


def at(source, date, *, strict=False):
    days, values = source
    locate = bisect_left if strict else bisect_right
    index = locate(days, date) - 1
    if index >= 0:
        return days[index], values[days[index]]
    return "", None


def share_scale(date):
    return 5 if date < SPLIT else 1


def dated_premium(market, nav, ndx, fx, *, wait=2, use_fx=True):
    nav_days, nav_values = nav
    first_quote = min(market)
    # The contract counts Shanghai working days. Before the first quote use the FX calendar.
    working_days = set(market) | {d for d in fx[0] if d < first_quote}
    if first_quote < SPLIT < max(market):
        working_days.add(SPLIT)  # The ETF was suspended, while the Shanghai exchange was open.
    working_days = sorted(working_days)
    releases = {}
    for day in nav_days:
        index = bisect_right(working_days, day) + wait - 1
        if index < len(working_days):
            releases[working_days[index]] = day
    release_days = sorted(releases)
    result = {}
    for d, bar in market.items():
        deadline, anchor = at((release_days, releases), d, strict=True)
        index_day, now_index = at(ndx, d, strict=True)
        fx_day, now_fx = at(fx, d)
        if anchor is None or now_fx is None or now_index is None:
            continue
        # The fund's valuation day includes that day's US session. A Chinese close cannot.
        anchor_index_day, anchor_index = at(ndx, anchor)
        anchor_fx_day, anchor_fx = at(fx, anchor)
        if not anchor_index or not anchor_fx or index_day < anchor_index_day:
            continue
        fair = nav_values[anchor] / share_scale(anchor) * now_index / anchor_index
        if use_fx:
            fair *= now_fx / anchor_fx
        result[d] = {
            "signal_date": d, "nav_date": anchor, "publication_deadline": deadline,
            "nasdaq_date": index_day, "fixing_date": fx_day, "anchor_nasdaq_date": anchor_index_day,
            "anchor_fixing_date": anchor_fx_day, "fair": fair,
            "premium": float(bar["close"]) / share_scale(d) / fair - 1,
        }
        assert anchor < deadline < d and index_day < d and fx_day <= d
    return result


def warning_days(days, notices):
    effective = set()
    for notice in notices:
        index = bisect_right(days, notice["date"])
        if index < len(days):
            effective.add(days[index])
    return effective


def choose_buy(dates, market, signals, warnings, index, last, rule):
    if rule == "warning" and dates[index] in warnings:
        index = min(index + 1, last)
    if rule == "fixed_one":
        index = min(index + 1, last)
    if rule.startswith("premium"):
        limit = min(index + (1 if rule == "premium_one" else 3), last)
        while index < limit:
            signal = signals.get(dates[index - 1])
            if signal is None or signal["premium"] < .02:
                break
            index += 1
    while index <= last:
        day, prev = dates[index], dates[index - 1]
        reference = market[prev]["close"] / share_scale(prev) * share_scale(day)
        cap = (reference * D("1.10")).quantize(D(".001"), rounding=ROUND_HALF_UP)
        if market[day]["open"] < cap:
            return index
        index += 1
    return None


def place_order(day, raw_price, budget, costs):
    price = raw_price * (1 + D(str(costs["slippage"])))
    units = int(budget / price / 100) * 100
    while units:
        debit = money(price * units)
        fee = D(str(order_fee(SYMBOL, day, float(debit), False, costs)))
        if debit + fee <= budget:
            return units, debit + fee
        units -= 100
    return 0, D(0)


def replay(dates, market, signals, warnings, window, rule, costs, budget):
    from backend.core import BacktestConfig, BacktestEngine

    start, end = window
    last = bisect_right(dates, end) - 1
    months = {}
    for i in range(bisect_left(dates, start), last + 1):
        months.setdefault(dates[i][:7], i)
    if not months or min(months.values()) == 0:
        raise ValueError(f"Window needs a prior market quote: {window}")
    fundings, fills, ledger = {}, {}, {}
    for month, i in months.items():
        scheduled = dates[i]
        fundings[scheduled] = budget
        j = choose_buy(dates, market, signals, warnings, i, last, rule)
        signal = signals.get(dates[i - 1])
        if j is None or dates[j][:7] != month:
            ledger[month] = {"scheduled": scheduled, "executed": None, "signal": signal}
            continue
        day = dates[j]
        units, spent = place_order(day, market[day]["open"], budget, costs)
        fills[day] = (units, spent)
        ledger[month] = {"scheduled": scheduled, "executed": day, "signal": signal,
                         "opening": float(market[day]["open"]), "delay": j - i,
                         "units": units, "spent": float(spent)}
    peak = growth = 1.0
    drawdown = 0.0
    cash = equity = D(0)
    units = 0
    def advance(i, order):
        nonlocal cash, equity, units, growth, peak, drawdown
        day = dates[i]
        if dates[i - 1] < SPLIT <= day:
            units *= 5
        deposit = fundings.get(day, D(0))
        cash += deposit
        acquired, spent = order()
        cash -= spent
        units += acquired
        value = cash + money(units * market[day]["close"])
        if i == last and units:
            exit_price = market[day]["close"] * (1 - D(str(costs["slippage"])))
            notional = money(units * exit_price)
            value = cash + notional - D(str(order_fee(SYMBOL, day, float(notional), True, costs)))
        growth *= float(value / (equity + deposit))
        peak = max(peak, growth)
        drawdown = max(drawdown, 1 - growth / peak)
        equity = value
        assert cash >= 0
    BacktestEngine(BacktestConfig(initial_capital=float(sum(fundings.values())))).run_sessions(
        range(min(months.values()), last + 1), advance,
        decide=lambda i: fills.get(dates[i], (0, D(0))),
    )
    return {"paid_in": float(sum(fundings.values())), "final": float(equity), "end": dates[last],
            "tw_return": growth - 1, "max_drawdown": drawdown, "units": units, "months": ledger}


def attribute(g1, g2, ndx, fx):
    changes = {}
    for month, base in g1["months"].items():
        other = g2["months"][month]
        a, b = base["executed"], other["executed"]
        if a == b or not a or not b:
            continue
        # Explicit NY date < Shanghai buy date and fixing known by the regular open.
        _, idx_a = at(ndx, a, strict=True)
        _, idx_b = at(ndx, b, strict=True)
        _, fx_a = at(fx, a)
        _, fx_b = at(fx, b)
        market_move = 1e4 * log(other["opening"] / share_scale(b) / (base["opening"] / share_scale(a)))
        index_move = 1e4 * log(idx_b / idx_a)
        fx_move = 1e4 * log(fx_b / fx_a)
        residual = market_move - index_move - fx_move
        changes[month] = {"scheduled_buy": a, "later_buy": b, "total_bps": market_move,
                          "ndx_bps": index_move, "fx_bps": fx_move, "residual_bps": residual}
        assert isclose(sum((index_move, fx_move, residual)), market_move, abs_tol=1e-8)
    values = [changes.get(m, {}).get("total_bps", 0) for m in g1["months"]]
    return {"affected": len(changes), "cheaper": sum(v["total_bps"] < 0 for v in changes.values()),
            "average_bps": {key: mean(r[key] for r in changes.values()) for key in
                            ("total_bps", "ndx_bps", "fx_bps", "residual_bps")} if changes else {},
            "p": block_pvalue(values), "details": changes}


def analyse(folder):
    quotes = from_csv(folder / "market.csv")
    market = {r["date"]: {v: D(r[v]) for v in ("open", "close")} for r in quotes}
    dates = list(market)
    if dates != sorted(set(r["date"] for r in quotes)) or dates[-1] != END:
        raise ValueError("Unexpected coverage or duplicate market dates")
    if any(min(row.values()) <= 0 for row in market.values()):
        raise ValueError("Invalid fund market price")
    nav, ndx, fx = (series(folder, name) for name in ("nav", "ndx", "fx"))
    primary = dated_premium(market, nav, ndx, fx)
    lagged = dated_premium(market, nav, ndx, fx, wait=3)
    no_fx = dated_premium(market, nav, ndx, fx, use_fx=False)
    warnings = warning_days(dates, from_csv(folder / "warnings.csv"))
    result = {"coverage": {"market": len(market), "nav": len(nav[0]), "nasdaq": len(ndx[0]),
                           "fx": len(fx[0]), "signals": len(primary), "first": min(primary),
                           "last": max(primary)},
              "periods": {}, "sensitivity": {}, "signals": primary}
    methods = ("fixed", "fixed_one", "warning", "premium", "premium_one")
    costs_twice = {k: v * 2 for k, v in COST.items()}
    # 71 monthly deposits. 704.22 * 71 = 49,999.62, retaining the small rounding difference.
    budget = D("704.22")
    for label, window in WINDOWS.items():
        result["periods"][label] = {}
        for name, costs in (("base", COST), ("double", costs_twice)):
            accounts = {rule: replay(dates, market, primary, warnings, window, rule, costs, budget)
                        for rule in methods}
            base = accounts["fixed"]
            for rule, account in accounts.items():
                account["difference"] = round(account["final"] - base["final"], 2)
                account["attribution"] = attribute(base, account, ndx, fx)
            result["periods"][label][name] = accounts
    window = WINDOWS["validation"]
    base = result["periods"]["validation"]["base"]["fixed"]
    for name, signal in (("extra_day", lagged), ("ignore_fx", no_fx)):
        acct = replay(dates, market, signal, warnings, window, "premium", COST, budget)
        result["sensitivity"][name] = {
            "difference": round(acct["final"] - base["final"], 2),
            "drawdown": acct["max_drawdown"], "attribution": attribute(base, acct, ndx, fx),
        }
    # Replicate the original warning experiment at its original cost and contribution.
    old_cost = {"commission": .0005, "minimum_fee": 0, "slippage": 0}
    a, b = (replay(dates, market, primary, warnings, WINDOWS["full"], rule, old_cost, D(1000))
            for rule in ("fixed", "warning"))
    result["prior_replay"] = {"fixed": a["final"], "warning": b["final"],
                              "attribution": attribute(a, b, ndx, fx)}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(analyse(args.folder), allow_nan=False, indent=2), encoding="utf-8")
