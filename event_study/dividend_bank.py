"""Compare dividend ETF benchmarks and point-in-time bank signals using public inputs."""
from __future__ import annotations

import argparse
from datetime import date
from decimal import Decimal, ROUND_CEILING
import json
from pathlib import Path

import pandas as pd
from scipy.stats import spearmanr

from backend.fund_quant.backtest.portfolio_research import PRESETS
from backend.fund_quant.backtest.research_inputs import CAPITAL, COST, account_step, money, order_fee, quote_rows

BASE = {symbol: str(weight) for symbol, weight in PRESETS["stock_bond_gold"].weights.items()}
STYLES = ["510880", "515080", "512890", "515450", "159758", "159201"]
BENCHMARK, BANK = "510300", "512800"
LAST = "2026-12-01"
VALIDATION = "2024-01-01"
SIGNALS = ["relative_63", "slope_change_63", "credit_tightening_63"]


def asset(raw):
    bars = quote_rows(raw["bars"])
    dividends = {}
    for ex, pay, value in raw["dividends"]:
        amount = Decimal(value)
        if amount <= 0 or ex > pay or ex not in bars:
            raise ValueError(f"Invalid distribution {ex}, {pay}, {value}")
        dividends.setdefault(ex, []).append((pay, amount))
    splits = {day: Decimal(ratio) for day, ratio in raw["splits"].items()}
    if any(day not in bars or value <= 0 or day in dividends for day, value in splits.items()):
        raise ValueError("Invalid or concurrent split and cash distribution")
    return bars, dividends, splits


def sleeve(symbol):
    return {**BASE, BENCHMARK: "0.40", symbol: "0.20"}


def simulate(assets, calendar, weights, start, end, costs, frequency="annual", *, capital=CAPITAL,
             execution_at_close=False, split_round_up=()):
    # Each weight map specifies the complete account. Missing quotes defer orders.
    symbols = list(dict.fromkeys(s for target in weights.values() for s in target))
    account = dict(holdings={}, cash=str(capital), due={}, pending=[], fees="0",
                   peak=str(capital), drawdown="0", equity=str(capital))
    marks, fills, curve = {}, [], []
    target = None
    target_period = None
    needs_trade = False
    stale_days = 0
    blocked_days = 0
    limit_rejections = 0
    for day in calendar:
        if day > end:
            break
        if day < start:
            for s in symbols:
                if day in assets[s][0]:
                    marks[s] = assets[s][0][day]["close"]
            continue

        if frequency == "quarterly":
            period = day[:4], (int(day[5:7])-1)//3
        else:
            period = day[:7] if frequency == "monthly" else day[:4] if frequency == "annual" else ""
        if target is None or target_period != period:
            target = {s: weights.get(day[:7], weights["default"]).get(s, "0") for s in symbols}
            target_period = period
            needs_trade = True

        raw = {s: assets[s][0].get(day) for s in symbols}
        actions = {s: assets[s][1].get(day, ()) for s in symbols}
        holdings = account["holdings"]
        for s in symbols:
            split = assets[s][2].get(day)
            if split is not None and s in marks:
                marks[s] /= split
                if holdings.get(s):
                    units = holdings[s] * split
                    if s in split_round_up:
                        units = units.to_integral_value(rounding=ROUND_CEILING)
                    if units != int(units):
                        raise ValueError(f"Non-integer split conversion for {s} on {day}")
                    holdings[s] = int(units)
        if set(marks) != set(symbols):
            for s, row in raw.items():
                if row:
                    marks[s] = row["close"]
            continue

        needed = [s for s in symbols if Decimal(target[s]) or holdings.get(s)]
        tradable = all(raw[s] and raw[s]["volume"] > 0 for s in needed)
        if day == end:
            # ETF units bought at the terminal open cannot be sold at that close.
            account["pending"] = []
            needs_trade = False
        pending = account["pending"]
        if not tradable:
            account["pending"] = []
            stale_days += 1
        rows = {s: raw[s] or {"close": marks[s] - sum(v for _, v in actions[s])} for s in symbols}
        if execution_at_close:
            rows = {s: {**row, "open": row["close"]} for s, row in rows.items()}
        created = account_step(account, target, day, rows, marks, actions, needs_trade and tradable, cost=costs)
        fills.extend(dict(fill, day=day) for fill in created)
        if tradable:
            needs_trade = False
            limit_rejections += len(account["pending"])
        else:
            account["pending"] = pending
        blocked_days += bool(account["pending"] or needs_trade)
        marks.update((s, row["close"]) for s, row in rows.items())
        curve.append((day, float(account["equity"])))

    if not curve or curve[-1][0] != end or not fills:
        raise ValueError(f"No concluded study between {start} and {end}")
    # Apply the final simulated sale at that observed close, with the same fees.
    terminal = Decimal(account["cash"]) + sum(Decimal(x) for x in account["due"].values())
    terminal_fees = Decimal(0)
    slip_rate = Decimal(str(costs["slippage"]))
    for symbol, units in account["holdings"].items():
        row = assets[symbol][0].get(end)
        if not row or row["volume"] <= 0:
            raise ValueError(f"No terminal trading quote for {symbol} on {end}")
        price = row["close"] * (1-slip_rate)
        gross = money(units * price)
        fee = Decimal(str(order_fee(symbol, end, float(gross), True, costs)))
        terminal_fees += fee
        terminal += gross - fee
        fills.append(dict(symbol=symbol, side="sell", units=units, price=str(price),
                          gross=str(gross), fee=str(fee), day=end))
    terminal = float(money(terminal))
    drawdown = max(float(account["drawdown"]), 1 - terminal / float(account["peak"]))
    returns = pd.Series([capital, *[value for _, value in curve[:-1]], terminal]).pct_change().dropna()
    volatility = returns.std(ddof=1)
    years = (date.fromisoformat(end) - date.fromisoformat(fills[0]["day"])).days / 365.25
    max_participation = max(float(fill["units"] / assets[fill["symbol"]][0][fill["day"]]["volume"])
                            for fill in fills)
    assert Decimal(account["cash"]) >= 0 and drawdown >= 0
    return {"initial_day": fills[0]["day"], "end": end, "days": len(curve),
            "final": terminal, "max_drawdown": drawdown, "fills": len(fills),
            "fee": float(Decimal(account["fees"]) + terminal_fees),
            "turnover": sum(float(fill["gross"]) for fill in fills) / capital,
            "sharpe": float(returns.mean() / volatility * 252**.5) if volatility > 0 else None,
            "calmar": ((terminal / capital)**(1 / years) - 1) / drawdown if years > 0 and drawdown > 0 else None,
            "max_daily_volume_participation": max_participation,
            "limit_rejections": limit_rejections, "blocked_days": blocked_days, "stale_days": stale_days}


def total_returns(entry):
    bars, dividends, splits = entry
    close = pd.Series({d: float(row["close"]) for d, row in bars.items()}, dtype=float)
    income = pd.Series({d: float(sum(v for _, v in values)) for d, values in dividends.items()}, dtype=float)
    ratio = pd.Series({d: float(v) for d, v in splits.items()}, dtype=float)
    return ((close * ratio.reindex(close.index).fillna(1)
             + income.reindex(close.index).fillna(0)) / close.shift(1)).fillna(1).cumprod()


def month_ends(panel):
    complete = panel.loc[panel.index < LAST[:7]]
    return complete.groupby(complete.index.str[:7]).tail(1)


def disclosed_positions(reports, day):
    usable = [filing for filing in reports if filing["published"] < day]
    return max(usable, key=lambda filing: filing["period"]) if usable else None


def bank_attribution(monthly, reports, stocks):
    rows = []
    for left, right in zip(monthly.index, monthly.index[1:]):
        low = disclosed_positions(reports["512890"], left)
        plain = disclosed_positions(reports["515080"], left)
        if not low or not plain:
            continue
        weights = [sum(f["banks"].values()) for f in (low, plain)]
        returns = monthly.loc[right] / monthly.loc[left] - 1
        bank, ordinary = returns[BANK], returns["515080"]
        effect = (weights[0]-weights[1])*(bank-ordinary)
        selection = 0
        coverage = [0., 0.]
        for i, filing in enumerate((low, plain)):
            selection_i = 0.
            for symbol, weight in filing["banks"].items():
                stock = stocks.get(symbol, {})
                if left in stock and right in stock:
                    selection_i += weight * (stock[right]/stock[left] - 1 - bank)
                    coverage[i] += weight
            selection += selection_i if i == 0 else -selection_i
        delta = returns["512890"]-ordinary
        rows.append(dict(month=right[:7], weights=weights, allocation=effect,
                         selection=selection, covered=coverage, excess=float(delta),
                         remainder=float(delta-effect-selection)))
    return rows


def score_signals(daily, rates):
    features = pd.DataFrame(index=daily.index)
    features["relative_63"] = (daily[BANK]/daily[BENCHMARK]).pct_change(63)
    rates = rates.reindex(daily.index).ffill(limit=5).shift(1)
    features["slope_change_63"] = rates["slope"].diff(63)
    features["credit_tightening_63"] = -rates["credit"].diff(63)
    inputs = features[SIGNALS]
    votes = inputs.gt(0).astype(int) - inputs.lt(0).astype(int)
    features["equal_vote"] = votes.sum(axis=1).where(inputs.notna().all(axis=1))

    monthly = month_ends(daily).pct_change()
    forecasts = features.reindex(monthly.index).shift(1)
    target = {
        "bank_minus_broad": monthly[BANK]-monthly[BENCHMARK],
        "lowvol_minus_dividend": monthly["512890"]-monthly["515080"],
    }
    scores = {}
    for key in forecasts:
        scores[key] = {}
        for name, returns in target.items():
            data = pd.concat({"x": forecasts[key], "y": returns}, axis=1).dropna()
            groups = {"development":data.loc[: "2023-12-31"],
                      "validation":data.loc[VALIDATION:]}
            groups.update((str(y),data.loc[str(y)+"-01-01":str(y)+"-12-31"]) for y in (2024,2025,2026))
            scores[key][name] = {}
            for label, sample in groups.items():
                x,y = sample["x"],sample["y"]
                high, low = y[x>0], y[x<=0]
                corr = (float(spearmanr(x.to_numpy(dtype=float), y.to_numpy(dtype=float)).statistic)
                        if x.nunique() > 1 and y.nunique() > 1 else None)
                scores[key][name][label] = dict(n=len(sample), rho=corr, positive=len(high),
                                              diff=float(high.mean()-low.mean()) if len(high) and len(low) else None,
                                              hit=float((x.gt(0)==y.gt(0)).mean()) if len(y) else None)
    return scores, features


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    inputs = json.loads(options.inputs.read_text(encoding="utf-8"))
    assets = {symbol: asset(raw) for symbol, raw in inputs["assets"].items()}
    calendar = sorted(assets[BENCHMARK][0])
    base_costs = COST
    double_costs = {key: value*2 for key, value in COST.items()}
    results = {"funds":{}, "portfolio":{}, "windows":{}}
    common = "2025-02-28"
    for name, start, end, universe in [
        ("common", common, LAST, [BENCHMARK, *STYLES]),
        ("2025_partial", common, "2025-12-31", [BENCHMARK, *STYLES]),
        ("2026_ytd", "2026-01-05", LAST, [BENCHMARK, *STYLES]),
        ("2019_vintage", "2019-12-30", LAST, [BENCHMARK,"512890","510880","515080"]),
        ("2021_vintage", "2021-12-29", LAST, [BENCHMARK,"512890","510880","515080","515450","159758"]),
    ]:
        results["windows"][name] = [start, end]
        for cost_name, cost in (("base", base_costs), ("double", double_costs)):
            period = results["funds"].setdefault(name,{})
            period[cost_name] = {s: simulate(assets, calendar, {"default":{s:"1"}}, start, end, cost, "hold")
                                 for s in universe}
            period = results["portfolio"].setdefault(name,{})
            period[cost_name] = {"60_30_10":simulate(assets,calendar,{"default":BASE},start,end,cost)}
            period[cost_name].update((s,simulate(assets,calendar,{"default":sleeve(s)},start,end,cost))
                                     for s in universe if s != BENCHMARK)

    daily = pd.concat({s:total_returns(assets[s]) for s in (BENCHMARK,BANK,"512890","515080")},
                      axis=1).sort_index().ffill(limit=2).dropna()
    results["attribution"] = bank_attribution(month_ends(daily), inputs["reports"], inputs["bank_stock_closes"])
    rates = pd.DataFrame.from_dict(inputs["rates"], orient="index").sort_index()
    results["signals"], features = score_signals(daily, rates)
    monthly_features = month_ends(features)
    monthly_features.index = pd.PeriodIndex(monthly_features.index, freq="M") + 1
    results["signal_portfolio"] = {}
    for label, start, end in (("validation", "2024-01-02", LAST),
                              ("2024", "2024-01-02", "2024-12-31"),
                              ("2025", "2025-01-02", "2025-12-31"),
                              ("2026", "2026-01-05", LAST)):
        results["signal_portfolio"][label] = {}
        for key, costs in (("base", base_costs), ("double", double_costs)):
            strategies = {"fixed_lowvol":{"default":sleeve("512890")},
                          "fixed_dividend":{"default":sleeve("515080")}}
            for s in [*SIGNALS, "equal_vote"]:
                observed = monthly_features[s].dropna()
                assert all(str(period) in observed.index.astype(str) for period in pd.period_range(start,end,freq="M"))
                strategies[s] = {"default":sleeve("515080"),
                                 **{str(period):sleeve("512890" if value>0 else "515080")
                                    for period,value in observed.items()}}
            results["signal_portfolio"][label][key] = {
                name:simulate(assets,calendar,weights,start,end,costs,"monthly")
                for name,weights in strategies.items()}
    options.output.write_text(json.dumps(results, allow_nan=False, indent=2), encoding="utf-8")


if __name__=="__main__":
    main()
