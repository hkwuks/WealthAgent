"""Compare listed free-cash-flow ETFs and keep longer index evidence separate."""
from __future__ import annotations

import argparse
from datetime import date
from decimal import Decimal
import json
from pathlib import Path

import pandas as pd

from event_study.dividend_bank import BASE, asset, simulate, sleeve, total_returns
from backend.fund_quant.backtest.research_inputs import COST


LISTED = "2025-02-27"
FIRST_ENTRY = "2025-02-28"
END = "2026-12-01"
ETF_SYMBOLS = ("510300", "515080", "512890", "159758", "159201", "159399")
ETF_WINDOWS = {"common": (FIRST_ENTRY, END), "2025": (FIRST_ENTRY, "2025-12-31"),
               "2026_ytd": ("2026-01-05", END)}
INDEX_WINDOWS = {"full_reported": ("2012-12-31", END), "before_announcement": ("2012-12-31", "2024-08-08"),
                 "announced_before_effective": ("2024-08-09", "2024-08-14"),
                 "pre_revision": ("2012-12-31", "2024-08-14"), "after_revision": ("2024-08-15", END),
                 "revision_before_etfs": ("2024-08-15", "2025-02-26"),
                 "exchange_broadcast_era": ("2024-12-23", END), "listed_close_overlap": (LISTED, END)}


def index_metrics(series, start, end):
    levels = series.loc[start:end]
    if len(levels) < 2 or (levels.index[0], levels.index[-1]) != (start, end) or levels.isna().any():
        raise ValueError(f"Incomplete index window {start} through {end}.")
    if not (levels > 0).all():
        raise ValueError("Index levels must be positive.")
    years = (date.fromisoformat(end) - date.fromisoformat(start)).days / 365.25
    ratio = levels.iloc[-1] / levels.iloc[0]
    return {"observations": len(levels), "first": float(levels.iloc[0]), "last": float(levels.iloc[-1]),
            "cumulative_return": float(ratio - 1), "annualized": float(ratio ** (1 / years) - 1) if years >= 1 else None,
            "max_drawdown": float((1 - levels / levels.cummax()).max())}


def run(inputs):
    raw = inputs["assets"]
    assets = {code: asset(entry) for code, entry in raw.items()}
    indices = {code: pd.Series(levels, dtype=float).sort_index() for code, levels in inputs["indices"].items()}
    price, total = indices["980092"], indices["480092"]
    if not price.index.equals(total.index) or price.iloc[0] != 1000 or total.iloc[0] != 1000:
        raise ValueError("CNI price and total-return series must share the same calendar and base.")
    sessions = [day for day in price.index if LISTED <= day <= END]
    for code in (*ETF_SYMBOLS, "511010", "518880"):
        if any(day not in assets[code][0] or assets[code][0][day]["volume"] <= 0 for day in sessions):
            raise ValueError(f"{code} lacks a tradable quote on a study session.")
    if any(min(assets[c][0]) != LISTED for c in ("159201", "159399")):
        raise ValueError("The free-cash-flow ETF series must start on the actual listing date.")
    fees = {"regular": COST, "double": {name: v * 2 for name, v in COST.items()}}
    etf_results = {}
    for name, (start, end) in ETF_WINDOWS.items():
        etf_results[name] = {}
        for fee, costs in fees.items():
            holds = {c: simulate(assets, sessions, {"default": {c: "1"}}, start, end, costs, "hold")
                     for c in ETF_SYMBOLS}
            mixes = {c: simulate(assets, sessions, {"default": allocation}, start, end, costs, "annual")
                     for c, allocation in {"base": BASE, **{c: sleeve(c) for c in ETF_SYMBOLS[1:]}}.items()}
            etf_results[name][fee] = {"buy_hold": holds, "20_percent_sleeve": mixes}

    benchmark = total_returns(assets["510300"]).reindex(price.index)
    index_reports = {name: {code: index_metrics(levels, start, end)
                            for code, levels in {**indices, "510300_market_total_return_proxy": benchmark}.items()}
                     for name, (start, end) in INDEX_WINDOWS.items()}
    year_ends = total.groupby(total.index.str[:4]).last()
    annual = (year_ends.pct_change().dropna() * 100).to_dict()
    article = inputs["issuer_480092_annual_percent"]
    annual_diffs = {year: round(annual[year] - v, 6) for year, v in article.items()}
    dividend_check = {
        c: {"count": len(raw[c]["dividends"]),
            "per_unit_cash": str(sum((Decimal(v) for _, _, v in raw[c]["dividends"]), Decimal(0))),
            "pay_dates_in_study": sum(FIRST_ENTRY <= pay <= END for _, pay, _ in raw[c]["dividends"])}
        for c in ("159201", "159399")
    }
    return {"etf_windows": ETF_WINDOWS, "etf_results": etf_results, "dividend_check": dividend_check,
            "index_windows": INDEX_WINDOWS, "index_only": index_reports, "480092_calendar_year_percent": annual,
            "480092_minus_issuer_pp": annual_diffs}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = run(json.loads(args.input.read_text(encoding="utf-8")))
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
