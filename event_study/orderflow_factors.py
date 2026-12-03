"""Offline T+1 replay of four snapshot and trade-flow factors."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from decimal import Decimal
import json
from math import log
from pathlib import Path
from statistics import mean

import numpy as np

from backend.fund_quant.backtest.factor_execution import order_fee
from event_study.ashare_event_grid import bootstrap, describe
from event_study.market_timing import CAPITAL, COST, DOUBLE, fill_for
from backend.fund_quant.backtest.research_inputs import money


RULES = ("imbalance", "aggressive_buy", "depth", "tight_spread")
SIGNAL = 53_400_000  # 14:50 China market time
ENTRY = SIGNAL + 3_000
EXIT = 34_503_000  # 09:35:03 on the next exchange day
LOOKBACK = 600_000


def extract(folder, source):
    import duckdb

    con = duckdb.connect()
    by_day = defaultdict(lambda: defaultdict(dict))
    for shard in source["shards"]:
        if "error" not in shard:
            by_day[shard["day"]][shard["prefix"]][shard["kind"]] = str(folder / shard["file"])
    panel, audit = {}, {}
    top5 = {
        side: " + ".join(f"greatest({side}_price_{k}_x10000,0)*greatest({side}_volume_{k},0)"
                        for k in range(1, 6)) for side in ("bid", "ask")
    }
    for day, groups in sorted(by_day.items()):
        prefixes = sorted(p for p, files in groups.items() if {"trades", "snapshots"} == set(files))
        if not prefixes:
            continue
        for kind in ("trades", "snapshots"):
            con.execute(f"create or replace table {kind} as select * from "
                        "read_parquet(?, union_by_name=true, hive_partitioning=false)",
                        [[groups[p][kind] for p in prefixes]])
        day_audit = con.sql("""
            with t as (select ticker, sum(volume) as shares from trades group by ticker),
                 s as (select ticker, max(cumulative_volume) as shares from snapshots group by ticker)
            select count(*) filter (where t.ticker is not null and s.ticker is not null),
                   count(*) filter (where t.shares=s.shares),
                   count(*) filter (where s.shares>0 and abs(t.shares-s.shares)<=s.shares*.01),
                   count(*) filter (where t.ticker is not null and s.ticker is null),
                   count(*) filter (where s.ticker is not null and t.ticker is null),
                   (select count(*) from trades), (select count(*) from snapshots)
            from t full join s using (ticker)
        """).fetchone()
        audit[day] = dict(zip(("overlap", "equal_daily_volume", "within_one_pct", "trades_only", "snapshots_only",
                               "trades", "snapshots"), day_audit))
        rows = con.execute(f"""
            with book as (
                select ticker, exchange, time_ms,
                       bid_price_1_x10000 bid, ask_price_1_x10000 ask,
                       bid_volume_1 bid_qty, ask_volume_1 ask_qty,
                       ({top5['bid']} + {top5['ask']}) / 10000.0 depth
                from snapshots where time_ms >= ? and time_ms < ?
                    and ask_price_1_x10000 > bid_price_1_x10000 and bid_price_1_x10000 > 0
                    and bid_volume_1 > 0 and ask_volume_1 > 0
            ), factors as (
                select ticker, any_value(exchange) exchange,
                       median((bid_qty-ask_qty)*1.0/(bid_qty+ask_qty)) imbalance,
                       median(depth) depth,
                       median((bid-ask)*20000.0/(ask+bid)) tight_spread
                from book group by ticker having count(*) >= 8
            ), verified as (
                select t.ticker from (select ticker, sum(volume) as shares from trades group by ticker) t
                join (select ticker, max(cumulative_volume) as shares from snapshots group by ticker) s using(ticker)
                where s.shares>0 and abs(t.shares-s.shares)<=s.shares*.01
            ), flow as (
                select ticker, sum(price_x10000 * volume)/10000.0 turnover,
                       sum(case side when 'B' then volume else -volume end) filter (where time_s >= ?) * 1.0 /
                           nullif(sum(volume) filter (where time_s >= ?), 0) aggressive_buy
                from trades
                where (time_s between 34200 and 41399 or time_s >= 46800) and time_s < ?
                    and side in ('B','S') and volume > 0 and price_x10000 > 0
                group by ticker having count(*) filter (where time_s >= ?) >= 20
            )
            select ticker,exchange,imbalance,aggressive_buy,depth/(turnover*1.0),tight_spread,turnover
            from factors join flow using (ticker) join verified using(ticker) where turnover > 0 order by ticker
        """, [SIGNAL-60_000, SIGNAL, (SIGNAL-LOOKBACK)//1000, (SIGNAL-LOOKBACK)//1000,
              SIGNAL//1000, (SIGNAL-LOOKBACK)//1000]).fetchall()
        factors = {row[0]: dict(zip(("exchange", *RULES, "turnover"), row[1:])) for row in rows}
        quotes = defaultdict(lambda: {"buy": [], "sell": [], "close": None})
        for row in con.execute("""
            select ticker,time_ms,bid_price_1_x10000,ask_price_1_x10000,
                   bid_volume_1,ask_volume_1,prev_close_x10000,last_price_x10000
            from snapshots where (time_ms >= ? and time_ms < ?)
                or (time_ms >= ? and time_ms < ?) or (time_ms >= 54000000 and time_ms <= 54300000)
            order by ticker,time_ms,bid_price_1_x10000,ask_price_1_x10000
        """, [ENTRY, ENTRY+27_000, EXIT, EXIT+600_000]).fetchall():
            symbol, stamp, bid, ask, bid_qty, ask_qty, prev, last = row
            if stamp >= 54_000_000:
                if (last or 0) > 0 and (prev or 0) > 0:
                    quotes[symbol]["close"] = last
            elif all((bid, ask, bid_qty, ask_qty, prev)) and 0 < bid < ask and min(bid_qty, ask_qty, prev) > 0:
                quotes[symbol]["sell" if stamp < SIGNAL else "buy"].append([stamp, bid, ask, bid_qty, ask_qty, prev])
        panel[day] = {"factors": factors, "quotes": quotes, "prefixes": prefixes}
        audit[day]["factor_rows"] = len(factors)
    con.close()
    return {"pairs": source["calendar_pairs"], "panel": panel, "audit": audit}


def matching(panel, dates, rule, thresholds):
    low, high = thresholds
    by_day = {}
    for day in dates:
        candidates = panel[day]["factors"]
        ranked = sorted(candidates, key=lambda s: (-candidates[s][rule], s))
        matched = []
        for symbol in ranked:
            item = candidates[symbol]
            if item[rule] < high:
                break
            peers = [s for s in ranked if s != symbol and candidates[s]["exchange"] == item["exchange"]
                     and low <= candidates[s][rule] < high
                     and .5 <= candidates[s]["turnover"] / item["turnover"] <= 2]
            if peers:
                peer = min(peers, key=lambda s: (abs(log(candidates[s]["turnover"] / item["turnover"])), s))
                matched.append((symbol, peer))
        by_day[day] = matched
    return by_day


def trade(symbol, day, quotes, costs, *, cash=None, shares=None):
    sell = shares is not None
    for stamp, bid, ask, bid_qty, ask_qty, prev in quotes:
        raw, visible = (bid, bid_qty) if sell else (ask, ask_qty)
        move = raw / prev - 1
        if (sell and move <= -.0485) or (not sell and move >= .0485):
            continue
        capacity = (visible // 1000) * 100
        if sell:
            if capacity < shares:
                continue
        else:
            affordable, _, _ = fill_for(symbol, day, Decimal(raw) / 10000, Decimal(str(cash)), costs)
            shares = min(affordable, capacity)
            if not shares:
                continue
        slippage = Decimal(str(costs["slippage"]))
        price = Decimal(raw) / 10000 * (1 - slippage if sell else 1 + slippage)
        amount = float(money(price * shares))
        fee = order_fee(symbol, day, amount, sell, costs)
        mid = (bid + ask) / 20000
        return {"day": day, "time_ms": stamp, "quantity": shares, "price": float(price), "fee": fee,
                "cash_change": amount-fee if sell else -amount-fee, "midpoint": mid,
                "ref": prev, "spread_cost": abs(raw/10000-mid) * shares}
    return None


def replay(panel, dates, targets, after, costs):
    from backend.core import BacktestConfig, BacktestEngine

    cash, peak, maximum_drawdown = float(CAPITAL), float(CAPITAL), 0.
    units, symbol, mark, buy_day, closing_at_entry = 0, None, 0, None, None
    counts = Counter()
    fills, equity = [], cash
    def advance(day, proposed_symbol):
        nonlocal cash, peak, maximum_drawdown, units, symbol, mark, buy_day, closing_at_entry, equity
        book = panel[day]["quotes"]
        if units and day >= after[buy_day]:
            exit_fill = trade(symbol, day, book.get(symbol, {}).get("sell", []), costs, shares=units)
            if exit_fill is None:
                counts["sell_wait"] += 1
            else:
                if day != after[buy_day]:
                    counts["late_sell"] += 1
                if day == after[buy_day] and closing_at_entry and exit_fill["ref"] != closing_at_entry:
                    counts["unverified_ex_date"] += 1
                cash = round(cash + exit_fill["cash_change"], 2)
                fills.append(dict(exit_fill, side="sell", symbol=symbol))
                units = 0
        proposed = proposed_symbol()
        if not units and proposed is not None:
            symbol = proposed
            fill = trade(symbol, day, book.get(symbol, {}).get("buy", []), costs, cash=cash)
            if fill is None:
                counts["buy_blocked"] += 1
            else:
                units, buy_day = fill["quantity"], day
                closing_at_entry = book[symbol]["close"]
                mark = fill["midpoint"]
                cash = round(cash + fill["cash_change"], 2)
                fills.append(dict(fill, side="buy", symbol=symbol))
        if units:
            closing = book.get(symbol, {}).get("close")
            if closing:
                mark = closing / 10000
            else:
                counts["stale_mark"] += 1
        equity = cash + mark*units
        peak = max(peak, equity)
        maximum_drawdown = max(maximum_drawdown, 1-equity/peak)
        assert cash >= 0
    BacktestEngine(BacktestConfig(initial_capital=CAPITAL)).run_sessions(dates, advance, decide=targets.get)
    return {"final": round(equity, 2), "max_drawdown": maximum_drawdown,
            "unliquidated": units, "counts": dict(counts), "fills": fills}


def analyse(data, calendar):
    panel = dict(data["panel"])
    after = {d: follow for d, follow in data["pairs"] if d in panel and follow in panel}
    index = {d: i for i, d in enumerate(calendar)}
    if any(index[follow] != index[day]+1 for day, follow in after.items()):
        raise ValueError("Each holding window must begin and end on consecutive exchange sessions")
    # Coverage of a prefix is known from the archive manifest, independent of prices or fills.
    for day, follow in list(after.items()):
        covered = set(panel[day]["prefixes"]) & set(panel[follow]["prefixes"])
        if not covered:
            del after[day]
            continue
        panel[day] = {**panel[day], "factors": {s:r for s,r in panel[day]["factors"].items() if s[:2] in covered}}
    development = sorted(d for d in after if d.startswith("2026-04"))
    validation = sorted(d for d in after if d.startswith("2026-07"))
    if not development or not validation:
        raise ValueError("Both fixed monthly periods need paired exchange dates")
    result = {"development_dates": development, "validation_dates": validation, "rules": {}}
    for rule in RULES:
        values = [r[rule] for d in development for r in panel[d]["factors"].values()]
        thresholds = np.quantile(values, [.25, .75]).tolist()
        item = {"thresholds": thresholds}
        for name, dates in (("development", development), ("validation", validation)):
            matched = matching(panel, dates, rule, thresholds)
            replay_dates = sorted(d for d in panel if dates[0] <= d <= after[dates[-1]])
            picks = tuple({d: pairs[0][side] for d, pairs in matched.items() if pairs} for side in (0,1))
            item[name] = {"signals": sum(map(len, matched.values())), "signal_dates": sum(map(bool, matched.values()))}
            for label, costs in (("base", COST), ("double", DOUBLE)):
                first, peer = (replay(panel, replay_dates, p, after, costs) for p in picks)
                differences = defaultdict(list)
                verified_differences = defaultdict(list)
                mid_differences = defaultdict(list)
                matched_ex_dates = 0
                for day, pairs in matched.items():
                    for candidate, control in pairs:
                        a, b = (replay(panel, [day,after[day]], {day: code}, after, costs) for code in (candidate,control))
                        if len(a["fills"]) == len(b["fills"]) == 2:
                            difference = (a["final"]-b["final"])/CAPITAL
                            differences[day].append(difference)
                            mid = [(sell["midpoint"]-buy["midpoint"])*buy["quantity"] for buy,sell in
                                   (a["fills"], b["fills"])]
                            mid_differences[day].append((mid[0]-mid[1])/CAPITAL)
                            if a["counts"].get("unverified_ex_date") or b["counts"].get("unverified_ex_date"):
                                matched_ex_dates += 1
                            else:
                                verified_differences[day].append(difference)
                by_date = [(index[day], mean(diff)) for day, diff in differences.items()]
                ci, p = (bootstrap(by_date, index[dates[0]], index[dates[-1]], 5) if len(by_date) >= 10 else (None,None))
                item[name][label] = {"candidate": first, "comparison": peer,
                                     "difference": round(first["final"]-peer["final"],2),
                                     "complete_pairs": sum(map(len,differences.values())),
                                     "paired_by_date": {day: mean(values) for day, values in differences.items()},
                                     "pair_dates": len(differences), "date_weighted": describe([v for _,v in by_date]),
                                     "date_weighted_without_reference_changes":
                                         describe([mean(v) for v in verified_differences.values()]),
                                     "midpoint_date_weighted": describe([mean(v) for v in mid_differences.values()]),
                                     "ci": ci, "p": p, "unverified_ex_date_pairs": matched_ex_dates}
        result["rules"][rule] = item
    adjusted = 0.
    for i, row in enumerate(sorted((r["validation"]["base"] for r in result["rules"].values()),
                                   key=lambda r: r["p"] if r["p"] is not None else 1.)):
        adjusted = max(adjusted, min(1., (row["p"] if row["p"] is not None else 1.)*(len(RULES)-i)))
        row["holm"] = adjusted
    return result


if __name__ == "__main__":
    import csv

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("calendar", type=Path)
    args = parser.parse_args()
    with args.calendar.open(encoding="utf-8-sig", newline="") as handle:
        calendar = [row["day"] for row in csv.DictReader(handle)]
    source = json.loads((args.folder/"source.json").read_text(encoding="utf-8"))
    data = extract(args.folder, source)
    (args.folder/"panel.json").write_text(json.dumps(data, allow_nan=False), encoding="utf-8")
    result = analyse(data, calendar)
    (args.folder/"results.json").write_text(json.dumps(result, allow_nan=False, indent=2), encoding="utf-8")
