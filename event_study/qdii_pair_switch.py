"""Replay monthly 513100/513300 substitution on dated public NAV and quotes."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from datetime import date
from decimal import Decimal as D, ROUND_HALF_UP
import json
from pathlib import Path

from backend.fund_quant.backtest.factor_execution import order_fee
from event_study.qdii_premium import END, SPLIT, WINDOWS as PREMIUM_WINDOWS, at, from_csv, series, share_scale
from backend.fund_quant.backtest.research_inputs import COST, LOT, money


SYMBOLS = ("513100", "513300")
WINDOWS = {**PREMIUM_WINDOWS, **{str(y): (f"{y}-01-01", f"{y}-12-31") for y in range(2021, 2024)}}
RULES = {
    "fixed_513100": ("513100", False, False),
    "fixed_513300": ("513300", False, False),
    "new_513100": ("513100", True, False),
    "new_513300": ("513300", True, False),
    "rotate": ("513100", True, True),
}


def load_bars(path, volume_field, multiplier):
    rows = from_csv(path)
    bars = {r["date"]: {"open": D(r["open"]), "close": D(r["close"]),
                         "volume": int(float(r[volume_field])) * multiplier} for r in rows}
    if list(bars) != sorted({r["date"] for r in rows}) or len(bars) != len(rows):
        raise ValueError(f"Duplicate or unordered bars in {path}")
    if any(min(b["open"], b["close"]) <= 0 or b["volume"] < 0 for b in bars.values()):
        raise ValueError(f"Invalid bars in {path}")
    return bars


def dated_pair(days, bars, navs, ndx, fx, wait=2):
    nav_days = sorted(set(navs["513100"][0]) & set(navs["513300"][0]))
    first_day = days[0]
    calendar = sorted(set(days) | {d for d in fx[0] if d < first_day})
    available = {}
    for anchor in nav_days:
        index = bisect_right(calendar, anchor) + wait - 1
        if index < len(calendar):
            available[calendar[index]] = anchor
    released = (sorted(available), available)
    signals = {}
    for day in days:
        if any(day not in bars[s] or bars[s][day]["volume"] <= 0 for s in SYMBOLS):
            continue
        deadline, anchor = at(released, day, strict=True)
        if anchor is None or (date.fromisoformat(day) - date.fromisoformat(anchor)).days > 12:
            continue
        ndx_day, current_ndx = at(ndx, day, strict=True)
        fx_day, current_fx = at(fx, day)
        anchor_ndx_day, anchor_ndx = at(ndx, anchor)
        _, anchor_fx = at(fx, anchor)
        if not all((current_ndx, current_fx, anchor_ndx, anchor_fx)) or ndx_day < anchor_ndx_day:
            continue
        movement = current_ndx / anchor_ndx * current_fx / anchor_fx
        fair = {s: navs[s][1][anchor] * movement for s in SYMBOLS}
        fair["513100"] *= share_scale(day) / share_scale(anchor)
        premium = {s: float(bars[s][day]["close"]) / fair[s] - 1 for s in SYMBOLS}
        signals[day] = {"nav_date": anchor, "deadline": deadline, "ndx_date": ndx_day,
                        "fx_date": fx_day, "fair": fair, "premium": premium,
                        "spread": premium["513100"] - premium["513300"]}
        assert anchor < deadline < day and ndx_day < day and fx_day <= day
    return signals


def choose(anchor, signal, absolute=.02, relative=.01):
    peer = SYMBOLS[1 - SYMBOLS.index(anchor)]
    if signal is not None:
        premium = signal["premium"]
        if premium[anchor] >= absolute and premium[anchor] - premium[peer] >= relative:
            return peer
    return anchor


def tradeable(bar, prior, sell=False):
    if bar is None or not prior or bar["volume"] <= 0:
        return False
    boundary = D(".90") if sell else D("1.10")
    limit = (prior * boundary).quantize(D(".001"), rounding=ROUND_HALF_UP)
    return bar["open"] > limit if sell else bar["open"] < limit


def settled_price(symbol, day, units, price, costs, sell=False):
    slip = D(str(costs["slippage"]))
    gross = money(units * price * (1 - slip if sell else 1 + slip))
    fee = D(str(order_fee(symbol, day, float(gross), sell, costs)))
    return (gross - fee if sell else gross + fee), fee


def replay(days, bars, signals, window, rule, costs=COST, budget=D("704.22"), relative=.01):
    from backend.core import BacktestConfig, BacktestEngine

    base, dynamic, rotate = RULES[rule]
    cash = prior_equity = paid = fees = D(0)
    units = dict.fromkeys(SYMBOLS, 0)
    marks, months = {}, {}
    peak = growth = 1.
    drawdown = 0.
    volume_shares = []
    last = max(d for d in days if d <= window[1])
    current = base
    def advance(i, observation):
        nonlocal cash, prior_equity, paid, fees, peak, growth, drawdown, current
        day = days[i]
        rows = {s: bars[s].get(day) for s in SYMBOLS}
        if day == SPLIT:
            units["513100"] *= 5
            if "513100" in marks:
                marks["513100"] /= 5
        if day < window[0]:
            marks.update((s, row["close"]) for s, row in rows.items() if row and row["volume"] > 0)
            return
        if i == 0 or set(marks) != set(SYMBOLS):
            raise ValueError(f"Both funds need prior marks for {window}")
        month = day[:7]
        dep = D(0)
        if month not in months:
            dep = budget
            paid += dep
            cash += dep
            signal = observation()
            anchor = current if rotate else base
            chosen = choose(anchor, signal, relative=relative)
            months[month] = {"funding": day, "signal_day": days[i - 1] if signal else None,
                             "premium": signal["premium"] if signal else None, "intended": chosen,
                             "executed": None, "blocked": [], "swapped": False}
        record = months[month]
        target = record["intended"]
        sale = current if rotate and target != current and units[current] else None
        if record["executed"] is None and day < last:
            if not tradeable(rows[target], marks[target]) or (sale and not tradeable(rows[sale], marks[sale], True)):
                record["blocked"].append(day)
            else:
                proceeds, sell_fee = (settled_price(sale, day, units[sale], rows[sale]["open"], costs, True)
                                      if sale else (D(0), D(0)))
                price = rows[target]["open"]
                count = int((cash + proceeds) / price / LOT) * LOT
                while count > 0:
                    purchase, buy_fee = settled_price(target, day, count, price, costs)
                    if purchase <= cash + proceeds:
                        break
                    count -= LOT
                if count:
                    if sale:
                        volume_shares.append(units[sale] / rows[sale]["volume"])
                        units[sale] = 0
                    cash += proceeds - purchase
                    units[target] += count
                    fees += buy_fee + sell_fee
                    current = target
                    record.update(executed=day, units=count, opening=float(price), switched_from=sale,
                                  swapped=target != base, fees=float(buy_fee + sell_fee))
                    volume_shares.append(count / rows[target]["volume"])
        marks.update((s, row["close"]) for s, row in rows.items() if row and row["volume"] > 0)
        equity = cash + sum(money(q * marks[s]) for s, q in units.items())
        if day == last:
            exits = [settled_price(s, day, q, marks[s], costs, True) for s, q in units.items() if q]
            equity = cash + sum(value for value, _ in exits)
            fees += sum(fee for _, fee in exits)
        assert cash >= 0 and equity > 0
        growth *= float(equity / (prior_equity + dep))
        peak = max(peak, growth)
        drawdown = max(drawdown, 1 - growth / peak)
        prior_equity = equity
    BacktestEngine(BacktestConfig(initial_capital=float(budget))).run_sessions(
        range(bisect_right(days, last)), advance,
        decide=lambda i: signals.get(days[i - 1]) if dynamic and i else None,
    )
    if not months:
        raise ValueError(f"No monthly funding events in {window}")
    return {"paid": float(paid), "final": float(prior_equity), "max_drawdown": drawdown,
            "time_weighted_return": growth - 1, "commission": float(fees), "cash": float(cash),
            "blocked_days": sum(len(m["blocked"]) for m in months.values()),
            "max_daily_volume_share": max(volume_shares, default=0),
            "switches": sum(bool(m.get("switched_from")) for m in months.values()),
            "peer_buys": sum(m["swapped"] for m in months.values()), "months": months}


def analyse(previous, pair):
    bars = {"513100": load_bars(previous / "market.csv", "volume_lots", 100),
            "513300": load_bars(pair / "market.csv", "volume", 1)}
    days = sorted(set(bars["513100"]) | set(bars["513300"]))
    if days[-1] != END or set(bars["513300"]) - set(bars["513100"]) != {SPLIT}:
        raise ValueError("Unexpected end date or unmatched 513300 sessions")
    navs = {"513100": series(previous, "nav"), "513300": series(pair, "nav")}
    ndx, fx = series(previous, "ndx"), series(previous, "fx")
    signals = dated_pair(days, bars, navs, ndx, fx)
    lagged = dated_pair(days, bars, navs, ndx, fx, wait=3)
    cases = {}
    for label, select, costs, budget, relative in (
        ("base", signals, COST, D("704.22"), .01),
        ("double", signals, {k: 2 * v for k, v in COST.items()}, D("704.22"), .01),
        ("extra_day", lagged, COST, D("704.22"), .01),
        ("spread_2pt", signals, COST, D("704.22"), .02),
        ("monthly_5000", signals, COST, D(5000), .01),
    ):
        cases[label] = {}
        for key, window in WINDOWS.items():
            if label not in ("base", "double") and key not in ("full", "validation"):
                continue
            result = {name: replay(days, bars, select, window, name, costs, budget, relative) for name in RULES}
            for account in result.values():
                account["difference"] = {s: round(account["final"] - result[f"fixed_{s}"]["final"], 2)
                                         for s in SYMBOLS}
            cases[label][key] = result
    return {"coverage": {"first": days[0], "last": days[-1], "sessions": len(days),
                          "signals": len(signals), "extra_day_signals": len(lagged)},
            "cases": cases, "signals": signals}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous", type=Path)
    parser.add_argument("pair", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(analyse(args.previous, args.pair), indent=2, allow_nan=False), encoding="utf-8")
