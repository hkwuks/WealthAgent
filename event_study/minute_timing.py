"""Dated intraday stock signals, T+1 execution and matched peer controls."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict, deque
from decimal import Decimal as D
import json
from pathlib import Path
from statistics import median

import numpy as np

from backend.fund_quant.backtest.factor_execution import order_fee
from event_study.ashare_event_grid import bootstrap, describe
from event_study.ashare_peer_factors import load_market
from event_study.market_timing import CAPITAL, COST, DOUBLE, fill_for, money


WINDOWS = {
    "development": ("2021-01-04", "2023-12-29"),
    "validation": ("2024-01-02", "2026-08-06"),
    "2024": ("2024-01-02", "2024-12-31"),
    "2025": ("2025-01-02", "2025-12-31"),
    "2026": ("2026-01-05", "2026-08-06"),
}
RULES = ("open_follow", "open_reversal", "morning_lowvol", "afternoon_flow", "late_reversal", "reseal")
CLOCK = {"open_follow": "buy_open", "open_reversal": "buy_open", "morning_lowvol": "buy_noon",
         "afternoon_flow": "buy_pm", "late_reversal": "buy_late"}


def limit_path(minutes, low, high, close, volume, ceiling):
    valid = volume > 0
    at = lambda price: price >= ceiling - 0.0002
    if not np.any(valid & at(high)):
        return "untouched"
    sealed = np.flatnonzero(valid & at(low) & at(close))
    if not len(sealed):
        return "ambiguous_touch"
    opened = np.flatnonzero(valid & ~at(low) & (minutes > minutes[sealed[0]]))
    if not len(opened):
        return "stayed_sealed" if at(close[-1]) else "opened_unconfirmed"
    later = sealed[minutes[sealed] > minutes[opened[0]]]
    if len(later) and at(close[-1]):
        return "resealed"
    return "opened_unconfirmed"


def signals(rows, market):
    days = list(market["days"])
    by_day = defaultdict(list)
    lookup = {day: i for i, day in enumerate(days)}
    code_index = {c: i for i, c in enumerate(market["codes"])}
    previous = defaultdict(lambda: deque(maxlen=20))
    for row in sorted(rows, key=lambda x: (x["day"], x["symbol"])):
        t = lookup[row["day"]]
        j = code_index[row["symbol"]]
        history = previous[j]
        rank = market["turnover60"][t-1, j]
        group = market["peer"][t-1, j]
        flags = {
            "open_follow": row["opening_move"] >= .01,
            "open_reversal": row["opening_move"] <= -.01,
            "late_reversal": row["late_move"] <= -.01,
            "reseal": row["path"] == "resealed",
            "morning_lowvol": False,
            "afternoon_flow": False,
        }
        ready = len(history) == 20 and history[0][0] >= t - 30
        if ready:
            flags["morning_lowvol"] = row["morning_range"] <= .75 * median(r[1] for r in history)
            flags["afternoon_flow"] = (row["pm_move"] >= .005
                                       and row["pm_turnover"] >= 1.5 * median(r[2] for r in history))
        history.append((t, row["morning_range"], row["pm_turnover"]))
        if isinstance(group, str) and np.isfinite(rank) and rank > 0:
            by_day[t].append((j, row, flags, group, rank, ready))
    return by_day


def scheduled(market, by_day, rule):
    output = []
    for t, group in by_day.items():
        for j, row, flags, sector, amount, _ in group:
            if not flags[rule]:
                continue
            peers = [(abs(np.log(b/amount)), k, ref) for k, ref, f, g, b, ready in group
                     if k != j and g == sector and not f[rule]
                     and (ready or rule not in ("morning_lowvol", "afternoon_flow"))]
            if not peers:
                continue
            _, k, control = min(peers, key=lambda x: (x[0], x[1]))
            if rule == "reseal":
                buy = t + 1
                if buy >= len(market["days"]):
                    continue
                candidate = (buy, j, market["open"][buy,j] if market["buyable"][buy,j] else None, 3)
                comparison = (buy, k, market["open"][buy,k] if market["buyable"][buy,k] else None, 3)
            else:
                candidate = (t, j, row[CLOCK[rule]], 1)
                comparison = (t, k, control[CLOCK[rule]], 1)
            output.append((candidate, comparison))
    return output


def replay(market, trade_orders, lo, hi, costs):
    from backend.core import BacktestConfig, BacktestEngine

    days, names = market["days"], market["codes"]
    factor = market["execution_factor"]
    cash, fees = D(CAPITAL), D(0)
    position = None
    counts = Counter()
    peak, drawdown = float(CAPITAL), 0.
    orders = defaultdict(list)
    for order in trade_orders:
        orders[order[0]].append(order)
    value = float(CAPITAL)

    def advance(t, proposed_orders):
        nonlocal cash, fees, position, peak, drawdown, value
        day = days[t]
        if position:
            j, units, anchor, mark, due = position
            if t >= due and market["sellable"][t,j]:
                price = market["open"][t,j]
            elif t == hi and market["close_sellable"][t,j]:
                price = market["close"][t,j]
            else:
                price = None
                if t >= due:
                    counts["exit_blocked"] += 1
            if price:
                debit = money(D(str(price * factor[t,j] / anchor * units)) * (1 - D(str(costs["slippage"]))))
                fee = D(str(order_fee(names[j], day, float(debit), True, costs)))
                cash += debit - fee
                fees += fee
                counts["sold"] += 1
                position = None
        if not position and t < hi:
            for _, j, price, hold in proposed_orders():
                if price is None or not np.isfinite(price) or price <= 0:
                    counts["buy_blocked"] += 1
                    continue
                units, debit, fee = fill_for(names[j], day, D(str(price)), cash, costs)
                if units:
                    cash -= debit
                    fees += fee
                    counts["bought"] += 1
                    position = (j, units, factor[t,j], float(price*units), t+hold)
                    break
        value = float(cash)
        if position:
            j, units, anchor, mark, due = position
            close = market["close"][t,j]
            if np.isfinite(close) and close > 0:
                mark = units * close * factor[t,j] / anchor
            elif market["delisted"][j] < day:
                mark = 0.
            position = (j, units, anchor, mark, due)
            value += mark
        peak = max(peak, value)
        drawdown = max(drawdown, 1 - value/peak)
        assert cash >= 0
    BacktestEngine(BacktestConfig(initial_capital=CAPITAL)).run_sessions(
        range(lo, hi + 1), advance, decide=orders.__getitem__,
    )
    return {"final": round(value,2), "max_drawdown": drawdown, "fees": float(fees),
            "counts": dict(counts), "unliquidated": position is not None}


def comparisons(market, candidates, lo, hi, cost):
    paired = []
    for first, control in candidates:
        t = first[0]
        end = t + first[3] + 6
        runs = [replay(market, [order], t, end, cost) for order in (first, control)]
        if all(run["counts"].get("sold",0) == 1 for run in runs):
            paired.append((t, (runs[0]["final"]-runs[1]["final"])/CAPITAL))
    # Use the first symbol in a fixed order when simultaneous signals compete for one account.
    kept, occupied = [], -1
    for a, b in candidates:
        if a[0] >= occupied:
            occupied = a[0] + a[3]
            kept.append((a,b))
    base, control = [replay(market, [x[i] for x in kept], lo, hi, cost) for i in (0,1)]
    result = {"pair_returns": describe([v for _,v in paired]), "distinct_dates": len({t for t,_ in paired}),
              "candidate": base, "comparison": control, "windows": len(kept),
              "difference": round(base["final"]-control["final"],2)}
    return result, paired


def analyse(rows, market):
    by_day = signals(rows, market)
    setups = {rule: scheduled(market, by_day, rule) for rule in RULES}
    output = {}
    for span, (start, end) in WINDOWS.items():
        lo, hi = np.searchsorted(market["days"], [start,end])
        output[span] = {}
        for rule, setups_all in setups.items():
            ready = [(first, control) for first, control in setups_all
                     if lo <= first[0] and first[0]+first[3]+6 <= hi]
            base, pair = comparisons(market, ready, lo, hi, COST)
            double, _ = comparisons(market, ready, lo, hi, DOUBLE)
            ci, p = bootstrap(pair,lo,hi,20) if span == "validation" and base["distinct_dates"] >= 12 else (None,None)
            output[span][rule] = {"alerts":len(ready),"base":base,"double":double,"ci":ci,"p":p}
    validation = output["validation"]
    adjusted = 0.
    for i, key in enumerate(sorted(validation, key=lambda k: validation[k]["p"] if validation[k]["p"] is not None else 1.)):
        item = validation[key]
        p = item["p"] if item["p"] is not None else 1.
        adjusted = max(adjusted,min(1.,p*(len(validation)-i)))
        item["holm"] = adjusted
        ret = item["base"]["pair_returns"]
        item["passes"] = bool(ret and ret["n"] >= 200 and item["base"]["distinct_dates"] >= 60
                              and adjusted < .05 and item["ci"][0] > 0
                              and item["double"]["difference"] > 0 and item["base"]["difference"] > 0
                              and all(output[y][key]["base"]["difference"] > 0 for y in ("2024","2025")))
    return {"periods":output,"paths":{y:dict(Counter(r["path"] for r in rows if r["day"].startswith(y)))
                                      for y in sorted({r["day"][:4] for r in rows})}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel",type=Path)
    parser.add_argument("features",type=Path)
    parser.add_argument("--output",type=Path,required=True)
    args = parser.parse_args()
    market,_,_ = load_market(args.panel)
    rows=json.loads(args.features.read_text(encoding="utf-8"))
    args.output.write_text(json.dumps(analyse(rows,market),allow_nan=False,indent=2),encoding="utf-8")
