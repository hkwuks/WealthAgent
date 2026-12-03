"""Publish daily execution fields from a verified FREE_DATA_v0 CSV export."""
from __future__ import annotations

import argparse
from bisect import bisect_left
import csv
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
import gzip
from pathlib import Path
import re

from backend.fund_quant.factors.research_data import (
    BAR_FIELDS, EXECUTION_SOURCE, PROJECT, _atomic_cache, _normalize,
)


TICK = Decimal("0.01")
MAINBOARD = re.compile(r"(?:600|601|603|605|000|001|002|003)[0-9]{3}")


def prepare(quotes: Path, calendar: Path, market: Path, symbols=None):
    with calendar.open(encoding="utf-8-sig", newline="") as file:
        dates = [row["day"] for row in csv.DictReader(file)]
    if not dates or dates != sorted(set(dates)):
        raise ValueError("交易日历为空、未排序或有重复日期")
    day_index = {day: i for i, day in enumerate(dates)}
    grouped = defaultdict(list)
    listing = {}
    open_quotes = gzip.open if quotes.suffix == ".gz" else Path.open
    with open_quotes(quotes, "rt", encoding="utf-8-sig", newline="") as file:
        for raw in csv.DictReader(file):
            symbol, day = raw["symbol"], raw["day"]
            if not MAINBOARD.fullmatch(symbol) or (symbols is not None and symbol not in symbols):
                continue
            if day < raw["list_date"] or (raw["delist_date"] and day > raw["delist_date"]):
                continue
            listing_day = listing.setdefault(symbol, bisect_left(dates, raw["list_date"]))
            if not all(raw[key] for key in (*BAR_FIELDS, "preclose")):
                continue
            preclose = Decimal(raw["preclose"])
            status, is_st = int(raw["tradestatus"]), int(raw["isST"])
            row = {"date": day, **{key: float(raw[key]) for key in BAR_FIELDS},
                   "preclose": float(preclose), "tradestatus": status, "is_st": is_st}
            if status not in (0, 1) or is_st not in (0, 1) or (status == 1) != (row["volume"] > 0):
                continue
            if raw["amount"]:
                amount = float(raw["amount"])
                if amount >= 0:
                    row["amount"] = amount
            # shortcut: relisting and delisting-arrangement exceptions need a dated exchange status feed.
            if status == 1 and day_index[day] - listing_day >= 5 and preclose.is_finite() and preclose > 0:
                ratio = Decimal(".05") if is_st and day < "2026-07-06" else Decimal(".10")
                upper = (preclose * (1 + ratio)).quantize(TICK, ROUND_HALF_UP)
                lower = (preclose * (1 - ratio)).quantize(TICK, ROUND_HALF_UP)
                row["derived_limit_up"] = float(max(upper, preclose + TICK))
                row["derived_limit_down"] = float(max(TICK, min(lower, preclose - TICK)))
            grouped[symbol].append(row)

    if not grouped or (symbols is not None and set(grouped) != set(symbols)):
        raise ValueError("公开快照未覆盖指定的全部证券")
    for rows in grouped.values():
        rows.sort(key=lambda row: row["date"])
        _normalize(rows)
    directory = market / "execution"
    directory.mkdir(parents=True, exist_ok=True)
    for symbol, rows in grouped.items():
        _atomic_cache(directory / f"{symbol}.json", {"source": EXECUTION_SOURCE, "symbol": symbol, "rows": rows})
    return sum(map(len, grouped.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("quotes", type=Path)
    parser.add_argument("calendar", type=Path)
    parser.add_argument("--market", type=Path, default=PROJECT / "data" / "factor_research" / "market")
    parser.add_argument("--symbols", nargs="+")
    args = parser.parse_args()
    print(prepare(args.quotes, args.calendar, args.market, args.symbols))
