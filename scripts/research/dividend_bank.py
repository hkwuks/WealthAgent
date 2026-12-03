"""离线运行 dividend_bank 研究。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import pandas as pd
from backend.fund_quant.backtest.research_inputs import COST
from backend.fund_quant.factors.studies.dividend_bank import BANK, BASE, BENCHMARK, LAST, SIGNALS, STYLES, asset, bank_attribution, month_ends, score_signals, simulate, sleeve, total_returns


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
