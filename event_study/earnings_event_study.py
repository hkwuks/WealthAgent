"""Replay publicly dated earnings forecasts and same-sector stock responses."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import json
from pathlib import Path

import numpy as np

from event_study.ashare_event_grid import bootstrap, describe
from event_study.ashare_peer_factors import load_market, simulate, PERIODS
from backend.fund_quant.backtest.research_inputs import CAPITAL, COST


HOLD = 3
RULES = ("issuer", "crowded", "peer")
DOUBLE = {key: value * 2 for key, value in COST.items()}


def after_disclosure(days, date):
    """The public archive gives a date, so skip the labelled session itself."""
    return bisect_right(days, date)


def build_events(market, notices):
    days, codes = market["days"], market["codes"]
    code_index = {code: i for i, code in enumerate(codes)}
    amounts = market["amount"]
    turnover = market["turnover60"]
    groups = market["peer"]
    active = (market["tradestatus"] == 1) & (market["volume"] > 0)
    index = defaultdict(list)
    for row in notices:
        if row["symbol"] in code_index:
            index[after_disclosure(days, row["date"])].append(row)
    records, omitted = [], Counter()

    for t, announcements in sorted(index.items()):
        if t < 60 or t + 10 >= len(days):
            omitted["out_of_window"] += len(announcements)
            continue
        company_rows = defaultdict(list)
        for row in announcements:
            company_rows[row["symbol"]].append(row)
        own = set(company_rows)
        for code, rows in sorted(company_rows.items()):
            if len({row["side"] for row in rows}) != 1:
                omitted["conflicting_same_day"] += len(rows)
                continue
            i = code_index[code]
            group = groups[t - 1, i]
            previous = market["preclose"][t, i]
            trade_price = market["open"][t, i]
            if not isinstance(group, str):
                omitted["missing_issuer_industry"] += 1
                continue
            if not active[t, i] or market["isST"][t, i] != 0 or not previous > 0 or not trade_price > 0:
                omitted["issuer_not_observable"] += 1
                continue
            eligible = sorted((j for j, symbol in enumerate(codes) if symbol not in own
                               and isinstance(groups[t - 1, j], str)
                               and active[t - 1, j] and market["isST"][t - 1, j] == 0
                               and turnover[t - 1, j] > 0),
                              key=lambda j: (-turnover[t - 1, j], codes[j]))
            peers = [codes[j] for j in eligible if groups[t - 1, j] == group][:3]
            other = [codes[j] for j in eligible if groups[t - 1, j] != group][:3]
            if len(peers) != 3 or len(other) != 3:
                omitted["missing_control_basket"] += 1
                continue
            history = amounts[t - 20:t, i]
            valid = (history > 0) & active[t - 20:t, i]
            old_median = np.median(history[valid]) if valid.sum() >= 16 else None
            ratio = float(amounts[t, i] / old_median) if old_median and amounts[t, i] > 0 else None
            row = min(rows, key=lambda row: (row["date"], row["period"]))
            records.append({
                "date": row["date"], "day": days[t], "entry": t, "symbol": code,
                "side": row["side"], "sector": group, "peers": peers, "other": other,
                "period": row["period"], "opening_gap": float(trade_price / previous - 1),
                "intraday": float(market["close"][t, i] / trade_price - 1),
                "day_return": float(market["close"][t, i] / previous - 1),
                "volume_ratio": ratio,
            })
    return records, dict(omitted)


def orders(row, rule):
    if rule == "issuer":
        return row["entry"], [row["symbol"]], row["peers"]
    if rule == "crowded":
        return row["entry"] + 1, [row["symbol"]], row["peers"]
    return row["entry"], row["peers"], row["other"]


def paired_returns(market, candidates, rule, rate):
    days = market["days"]
    return_rows = []
    for row in candidates:
        t, own, control = orders(row, rule)
        reports = [simulate(market, {t: alloc, t + HOLD: []}, days[t], days[t + HOLD + 6], rate)
                   for alloc in (own, control)]
        a, b = reports
        did_fill = [0 < x["counts"].get("bought", 0) == x["counts"].get("sold", 0) for x in reports]
        return_rows.append({"symbol": row["symbol"], "t": t, "day": days[t], "sector": row["sector"],
                            "both_filled": all(did_fill), "buy_blocks": sum(x["counts"].get("buy_blocked", 0) for x in reports),
                            "sell_blocks": sum(x["counts"].get("sell_blocked", 0) for x in reports),
                            "return": a["final"] / CAPITAL - 1, "relative": (a["final"] - b["final"]) / CAPITAL,
                            "drawdown": a["max_drawdown"]})
    return return_rows


def portfolio(market, candidates, rule, start, end, rate):
    days = market["days"]
    lo, hi = np.searchsorted(days, [start, end])
    chosen_until = lo
    actual, benchmark = {}, {}
    for row in candidates:
        t, own, control = orders(row, rule)
        if t < chosen_until or t + HOLD + 6 > hi:
            continue
        actual[t], benchmark[t] = own, control
        actual[t+HOLD], benchmark[t+HOLD] = [], []
        chosen_until = t + HOLD
    accounts = [simulate(market, a, start, end, rate) for a in (actual, benchmark)]
    return {"trade_windows": sum(bool(x) for x in actual.values()), "candidate": accounts[0], "comparison": accounts[1],
            "difference": round(accounts[0]["final"] - accounts[1]["final"], 2)}


def analyse(market, notices):
    records, excluded = build_events(market, notices)
    out = {"events": records, "excluded": excluded, "trading_days": len(market["days"]), "periods": {}}
    for period, (start, end) in PERIODS.items():
        days = market["days"]
        lo, hi = np.searchsorted(days, [start, end])
        rows = [r for r in records if lo <= r["entry"] and r["entry"] + 10 <= hi]
        positive = [r for r in rows if r["side"] == 1]
        negative = [r for r in rows if r["side"] == -1]
        with_volume = [r for r in positive if r["volume_ratio"] is not None]
        crowded = [r for r in with_volume if r["volume_ratio"] >= 2]
        calm = [r for r in with_volume if r["volume_ratio"] < 2]
        result = {"reaction": {side: {k: describe([r[k] for r in group])
                                     for k in ("opening_gap", "intraday", "day_return")}
                               for side, group in (("positive", positive), ("negative", negative))}, "rules": {}}
        result["crowding_control"] = describe([r["relative"] for r in paired_returns(market, calm, "crowded", COST)
                                               if r["both_filled"]])
        result["negative_peers"] = describe([r["relative"] for r in paired_returns(market, negative, "peer", COST)
                                            if r["both_filled"]])
        for rule in RULES:
            candidates = crowded if rule == "crowded" else positive
            paired = paired_returns(market, candidates, rule, COST)
            doubles = paired_returns(market, candidates, rule, DOUBLE)
            matched = [(r["t"], r["relative"]) for r in paired if r["both_filled"]]
            distinct = len({t for t, _ in matched})
            ci, p = bootstrap(matched, lo, hi, 20) if period == "validation" and distinct > 1 else (None, None)
            result["rules"][rule] = {
                "signals": len(candidates), "pairs": len(matched), "dates": distinct,
                "relative": describe([v for _, v in matched]), "ci": ci, "p": p,
                "double_relative": describe([r["relative"] for r in doubles if r["both_filled"]]),
                "buy_blocks": sum(r["buy_blocks"] for r in paired),
                "sell_blocks": sum(r["sell_blocks"] for r in paired),
                "portfolio": portfolio(market, candidates, rule, start, end, COST),
                "portfolio_double": portfolio(market, candidates, rule, start, end, DOUBLE),
            }
        out["periods"][period] = result
    validation = out["periods"]["validation"]["rules"]
    adjusted = 0.0
    for i, rule in enumerate(sorted(validation, key=lambda k: validation[k]["p"] if validation[k]["p"] is not None else 1.0)):
        test = validation[rule]
        p = test["p"] if test["p"] is not None else 1.0
        adjusted = max(adjusted, min(1.0, p * (len(validation)-i)))
        test["holm"] = adjusted
        test["passes"] = bool(test["pairs"] >= 200 and test["dates"] >= 60 and adjusted < .05
                              and test["ci"][0] > 0 and test["double_relative"]["mean"] > 0
                              and test["portfolio"]["difference"] > 0 and test["portfolio_double"]["difference"] > 0
                              and all(out["periods"][year]["rules"][rule]["portfolio"]["difference"] > 0
                                      for year in ("2024", "2025")))
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("announcements", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    market, _, _ = load_market(args.panel)
    events = json.loads(args.announcements.read_text(encoding="utf-8"))
    result = analyse(market, events)
    early = [{**row, "date": row["sse_added"][:10]} if row.get("sse_added") else row for row in events]
    changed = sum(after_disclosure(market["days"], a["date"]) != after_disclosure(market["days"], b["date"])
                  for a, b in zip(events, early))
    if changed:
        result["earlier_sse_catalog_sensitivity"] = {
            "shifted": changed, "validation": analyse(market, early)["periods"]["validation"],
        }
    args.output.write_text(json.dumps(result, allow_nan=False, indent=2), encoding="utf-8")
