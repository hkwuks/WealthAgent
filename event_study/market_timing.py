"""Separate overnight and intraday ETF returns and replay legal trade schedules."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal as D, ROUND_HALF_UP
import json
from pathlib import Path

import numpy as np

from backend.fund_quant.backtest.factor_execution import order_fee
from event_study.ashare_peer_factors import load_market
from backend.fund_quant.backtest.research_inputs import CAPITAL, COST, money


WINDOWS = {
    "full": ("2021-01-04", "2026-09-24"),
    "development": ("2021-01-04", "2023-12-29"),
    "validation": ("2024-01-02", "2026-09-24"),
    "2024": ("2024-01-02", "2024-12-31"),
    "2025": ("2025-01-02", "2025-12-31"),
    "2026": ("2026-01-05", "2026-09-24"),
}
T0 = {"518880", "513100"}
FRICTIONLESS = dict.fromkeys(COST, 0.0)
DOUBLE = {k: v * 2 for k, v in COST.items()}


def load_asset(raw):
    bars = {r["date"]: (D(r["open"]), D(r["close"]), float(r["volume"])) for r in raw["bars"]}
    if len(bars) != len(raw["bars"]) or any(min(o, c) <= 0 or v < 0 for o, c, v in bars.values()):
        raise ValueError("Invalid or duplicate ETF quote")
    distributions = defaultdict(list)
    for ex, pay, amount in raw["dividends"]:
        if not (ex <= pay and ex in bars and D(amount) > 0):
            raise ValueError(f"Invalid cash distribution on {ex}")
        distributions[ex].append((pay, D(amount)))
    splits = {d: D(s) for d, s in raw["splits"].items()}
    if any(v <= 0 or d in distributions for d, v in splits.items()):
        raise ValueError("Invalid share split")
    return bars, distributions, splits


def components(entry, days, start, end):
    bars, distributions, splits = entry
    night, intraday = [], []
    for prev, today in zip(days, days[1:]):
        if not (start <= today <= end and prev in bars and today in bars):
            continue
        opening, closing, _ = bars[today]
        old = bars[prev][1]
        shares = splits.get(today, D(1))
        income = sum((amount for _, amount in distributions[today]), D(0))
        night.append(float((opening * shares + income) / old))
        intraday.append(float((closing * shares + income) / (opening * shares + income)))
    n, d = np.log(night), np.log(intraday)
    return {"days": len(n), "night_log_bps": float(n.mean() * 10000),
            "day_log_bps": float(d.mean() * 10000), "night_compounded": float(np.expm1(n.sum())),
            "day_compounded": float(np.expm1(d.sum())), "hold_compounded": float(np.expm1((n + d).sum()))}


def fill_for(symbol, day, quote, cash, costs):
    price = quote * (1 + D(str(costs["slippage"])))
    units = (int(cash / price) // 100) * 100
    while units:
        gross = money(price * units)
        fee = D(str(order_fee(symbol, day, float(gross), False, costs)))
        if gross + fee <= cash:
            return units, gross + fee, fee
        units -= 100
    return 0, D(0), D(0)


def replay(symbol, entry, days, start, end, rule, costs):
    if rule.startswith("day") and symbol not in T0:
        raise ValueError("A same-day sale requires a T+0 asset")
    bars, distributions, splits = entry
    lo, hi = np.searchsorted(days, [start, end])
    if not (0 < lo < hi < len(days) and days[lo] == start and days[hi] == end):
        raise ValueError("Replay needs prior quote and exact calendar bounds")
    previous_day = next(d for d in reversed(days[:lo]) if d in bars)
    previous = bars[previous_day][1]
    cash = D(CAPITAL)
    due = {}
    units = 0
    counts = Counter()
    fees = D(0)
    peak = float(CAPITAL)
    max_dd = 0.
    weeks = [date.fromisoformat(day).isocalendar()[:2] for day in days]
    for i in range(lo, hi + 1):
        day = days[i]
        ratio = splits.get(day, D(1))
        if ratio != 1:
            units = int(units * ratio)
            previous /= ratio
        income = D(0)
        for pay, amount in distributions[day]:
            due[pay] = due.get(pay, D(0)) + amount * units
            income += amount
        for payday in list(due):
            if payday <= day:
                cash += due.pop(payday)
        reference = previous - income
        step = D(".001")
        upper = (reference * D("1.10")).quantize(step, rounding=ROUND_HALF_UP)
        lower = (reference * D(".90")).quantize(step, rounding=ROUND_HALF_UP)
        opening, closing, volume = bars.get(day, (reference, reference, 0))
        weekly_start = weeks[i] != weeks[i - 1]
        weekly_end = i < hi and weeks[i] != weeks[i + 1]
        weekly = rule.endswith("week")
        enter_open = (rule == "hold" and not counts["buy"]) or (rule.startswith("day") and (weekly_start or not weekly))
        enter_close = rule.startswith("night") and (weekly_end or not weekly)
        for clock, quote in (("open", opening), ("close", closing)):
            should_sell = units and (rule != "hold" or i == hi and clock == "close")
            if should_sell and volume > 0 and lower < quote <= upper:
                price = quote * (1 - D(str(costs["slippage"])))
                gross = money(price * units)
                fee = D(str(order_fee(symbol, day, float(gross), True, costs)))
                cash += gross - fee
                fees += fee
                units = 0
                counts["sell"] += 1
            elif should_sell:
                counts["sell_blocked"] += 1
            should_buy = enter_open if clock == "open" else enter_close
            if should_buy and not units and i < hi:
                if volume > 0 and lower <= quote < upper:
                    units, debit, fee = fill_for(symbol, day, quote, cash, costs)
                    if units:
                        cash -= debit
                        fees += fee
                        counts["buy"] += 1
                else:
                    counts["buy_blocked"] += 1
        equity = float(cash + sum(due.values()) + closing * units)
        peak = max(peak, equity)
        max_dd = max(max_dd, 1 - equity / peak)
        previous = closing
        assert cash >= 0
    return {"final": round(equity, 2), "max_drawdown": max_dd, "fees": float(fees),
            "unliquidated": units, "counts": dict(counts)}


def stock_components(market):
    adjusted_open = market["open"] * market["factor"]
    adjusted_close = market["close"] * market["factor"]
    with np.errstate(invalid="ignore", divide="ignore"):
        night = np.log(adjusted_open[1:] / adjusted_close[:-1])
        day = np.log(adjusted_close[1:] / adjusted_open[1:])
    active = (market["tradestatus"] == 1) & (market["isST"] == 0) & (market["volume"] > 0)
    valid = active[1:] & active[:-1] & np.isfinite(night) & np.isfinite(day)
    dates = market["days"][1:]
    out = {}
    for label, (start, end) in WINDOWS.items():
        sample = valid & ((dates >= start) & (dates <= end))[:, None]
        out[label] = {}
        for group in ("bank", "broker", "coal"):
            mask = sample & (market["peer"][:-1] == group)
            n, d = night[mask], day[mask]
            out[label][group] = {"stock_days": len(n), "night_log_bps": float(n.mean() * 10000),
                                 "day_log_bps": float(d.mean() * 10000)}
    return out


def analyse(raw, market):
    days = market["days"]
    output = {"etf": {}, "stocks": stock_components(market)}
    for symbol, series in raw.items():
        entry = load_asset(series)
        rules = ["hold", "night_daily", "night_week", *(["day_daily", "day_week"] if symbol in T0 else [])]
        output["etf"][symbol] = {}
        for label, (start, end) in WINDOWS.items():
            output["etf"][symbol][label] = {
                "decomposition": components(entry, days, start, end),
                **{fee: {rule: replay(symbol, entry, days, start, end, rule, cost) for rule in rules}
                   for fee, cost in (("base", COST), ("double", DOUBLE), ("gross", FRICTIONLESS))},
            }
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prices", type=Path)
    parser.add_argument("panel", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    market, _, _ = load_market(args.panel)
    data = json.loads(args.prices.read_text(encoding="utf-8"))
    args.output.write_text(json.dumps(analyse(data, market), allow_nan=False, indent=2), encoding="utf-8")
