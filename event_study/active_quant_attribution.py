"""Diagnose an active fund's return exposures with public, investable proxies."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import ttest_ind

from backend.fund_quant.backtest.factor_attribution import FactorAttribution
from event_study.dividend_bank import asset, total_returns
from event_study.offvenue_feeders import parsed_fund


END = "2026-12-01"
HOLDOUT = "2024-01-01"
MODELS = {
    "broad": ["market", "size"],
    "bank": ["market", "size", "bank"],
    "style": ["market", "size", "dividend", "lowvol"],
    "joint": ["market", "size", "bank", "dividend", "lowvol"],
}


def panel(active, benchmarks, lowvol):
    calendar = pd.Index([d for d in active["calendar"] if d <= END])
    nav, dividends, _ = parsed_fund(active["funds"]["001917"], calendar)
    nav = pd.Series({d: float(v) for d, v in nav.items()}).sort_index().reindex(calendar)
    income = pd.Series({d: float(v) for d, (_, v) in dividends.items()}, dtype=float)
    levels = {"fund": ((nav + income.reindex(calendar).fillna(0)) / nav.shift()).fillna(1).cumprod()}
    assets = {**benchmarks["assets"], **active["etfs"]}
    for name, code in {"large": "510300", "mid": "510500", "bank": "512800",
                       "dividend": "510880", "lowvol": lowvol}.items():
        levels[name] = total_returns(asset(assets[code]))
    start = max(level.index[0] for level in levels.values())
    combined = pd.DataFrame(levels).reindex(calendar[calendar >= start])
    missing = combined.isna().stack()
    allowed = {("2021-10-22", "lowvol")} if lowvol == "512890" else set()
    if set(missing[missing].index) - allowed or combined.empty:
        raise ValueError("Public proxies are missing one or more common trading days.")
    combined.index = pd.to_datetime(combined.index)
    return combined


def spreads(returns):
    return pd.DataFrame({"market": returns["large"], "size": returns["mid"] - returns["large"],
                         "bank": returns["bank"] - returns["large"],
                         "dividend": returns["dividend"] - returns["large"],
                         "lowvol": returns["lowvol"] - returns["dividend"]})


def model_results(returns, periods):
    factors = spreads(returns)
    train = factors.index < HOLDOUT
    if min(int(train.sum()), int((~train).sum())) < 20:
        raise ValueError("Both chronological partitions need at least 20 observations.")
    fund = returns["fund"]
    out = {}
    for name, columns in MODELS.items():
        reg = FactorAttribution()
        predictor = factors[columns]
        train_fit, holdout_fit = [reg.run(fund[m].to_numpy(),
                                         {key: predictor.loc[m, key].to_numpy() for key in columns})
                                  for m in (train, ~train)]
        held = fund[~train]
        predicted = predictor.loc[~train] @ pd.Series(train_fit.betas) + train_fit.alpha / 252
        error = held - predicted
        recorded = [{**asdict(fit), "alpha": fit.alpha * periods / 252,
                     "alpha_significant": bool(fit.alpha_significant)} for fit in (train_fit, holdout_fit)]
        out[name] = {"train": recorded[0], "holdout_diagnostic": recorded[1],
                     "oos_r2": float(1 - (error.pow(2).sum() / (held - held.mean()).pow(2).sum())),
                     "oos_mean_residual_ann": float(error.mean() * periods),
                     "annualization": periods}
    return out


def quarterly_excess(returns, betas, alpha_daily, start, end):
    rows = returns.loc[start:end]
    terms = spreads(rows).mul(pd.Series(betas), axis=1)
    residual = rows["fund"] - terms.sum(axis=1) - alpha_daily
    market_size = terms["market"] + terms["size"] - rows["mid"]
    return {"sessions": len(rows), "fund": float((1 + rows["fund"]).prod() - 1),
            "mid": float((1 + rows["mid"]).prod() - 1), "broad": float(market_size.sum()),
            **{k: float(terms[k].sum()) for k in ("bank", "dividend", "lowvol")},
            "intercept": alpha_daily * len(rows), "residual": float(residual.sum()),
            "arithmetic_excess": float((rows["fund"] - rows["mid"]).sum())}


def bank_signal(levels):
    signal = (levels["bank"] / levels["large"]).pct_change(63)
    relative = levels[["fund", "mid"]]
    results = []
    for month, days in relative.groupby(relative.index.to_period("M")):
        if not pd.Period("2024-01", "M") <= month < pd.Period(END, "M"):
            continue
        prior = levels.index[levels.index.get_loc(days.index[0]) - 1]
        period_return = days.iloc[-1] / days.iloc[0] - 1
        results.append({"month": str(month), "signal_day": prior.date().isoformat(),
                        "start": days.index[0].date().isoformat(), "end": days.index[-1].date().isoformat(),
                        "signal": float(signal[prior]), "excess": float(period_return["fund"] - period_return["mid"])})
    groups = {"strong": [r["excess"] for r in results if r["signal"] > 0],
              "weak": [r["excess"] for r in results if r["signal"] <= 0]}
    p = float(ttest_ind(*groups.values(), equal_var=False).pvalue)
    return {"groups": {k: {"n": len(v), "mean": float(np.mean(v)), "positive": sum(x > 0 for x in v)}
                       for k, v in groups.items()}, "welch_p_descriptive": p, "months": results}


def run(active, benchmarks):
    result = {}
    for lowvol in ("512890", "515450"):
        levels = panel(active, benchmarks, lowvol)
        daily = levels.pct_change(fill_method=None)
        daily_gaps = [d.date().isoformat() for d in daily.index[1:] if daily.loc[d].isna().any()]
        daily = daily.dropna()
        # Keep one common timestamp per week, even when a symbol is suspended that day.
        closed = levels.index.to_period("W-FRI").end_time.normalize() <= pd.Timestamp(END)
        weekly = levels[closed].groupby(pd.Grouper(freq="W-FRI")).tail(1).pct_change(fill_method=None).dropna()
        daily_models = model_results(daily, 252)
        joint = daily_models["joint"]["train"]
        result[lowvol] = {"start": daily.index[0].date().isoformat(), "end": END, "daily_gaps": daily_gaps,
                          "daily": daily_models, "weekly": model_results(weekly, 52),
                          "2026_q3": quarterly_excess(daily, joint["betas"], joint["alpha"] / 252,
                                                      "2026-07-01", "2026-09-30")}
        if lowvol == "512890":
            result[lowvol]["bank_signal"] = bank_signal(levels)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("active", type=Path)
    parser.add_argument("benchmarks", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = run(json.loads(args.active.read_text(encoding="utf-8")),
                 json.loads(args.benchmarks.read_text(encoding="utf-8")))
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
