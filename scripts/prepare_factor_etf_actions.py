"""Publish company actions from the verified ETF research inputs."""
from __future__ import annotations

import argparse
from datetime import date
from decimal import Decimal
import json
from pathlib import Path

from backend.fund_quant.factors.research_data import (
    ETF_ACTION_SOURCE, PROJECT, _atomic_cache, asset_type,
)


def prepare(inputs, market: Path):
    results = {}
    for path in inputs:
        research = json.loads(path.read_text(encoding="utf-8"))
        for symbol, asset in (research.get("assets") or research["etfs"]).items():
            if asset_type(symbol) != "etf":
                raise ValueError(f"非 ETF 证券：{symbol}")
            prices = {row["date"]: row for row in asset["bars"]}
            actions = {}
            for ex, pay, value in asset["dividends"]:
                amount = Decimal(value)
                if (ex in actions or date.fromisoformat(pay).isoformat() != pay or pay < ex
                        or not amount.is_finite() or amount <= 0):
                    raise ValueError(f"分红记录无效：{symbol} {ex}")
                actions[ex] = {"dividend": float(amount), "dividend_pay_date": pay}
            for day, value in asset["splits"].items():
                ratio = Decimal(value)
                if day in actions or not ratio.is_finite() or ratio <= 0:
                    raise ValueError(f"拆并记录无效：{symbol} {day}")
                # The SSE notice specifies upward rounding for this specific 510500 split.
                round_up = (symbol, day, ratio) == ("510500", "2022-08-29", Decimal("1.14539"))
                if ratio != ratio.to_integral_value() and not round_up:
                    raise ValueError(f"拆并取整口径未核验：{symbol} {day}")
                actions[day] = {"split": float(ratio), "split_round_up": int(round_up)}
            for day, action in actions.items():
                price = prices.get(day)
                if date.fromisoformat(day).isoformat() != day or not price or float(price["volume"]) <= 0:
                    raise ValueError(f"企业行为缺原始除权报价：{symbol} {day}")
                action.update({key: float(price[key]) for key in ("open", "close")}, date=day)
            if symbol in results and results[symbol] != actions:
                raise ValueError(f"ETF 企业行为来源不一致：{symbol}")
            results[symbol] = actions

    directory = market / "actions"
    directory.mkdir(parents=True, exist_ok=True)
    for symbol, actions in results.items():
        if actions:
            _atomic_cache(directory / f"{symbol}.json", {"source": ETF_ACTION_SOURCE, "symbol": symbol,
                          "rows": [actions[day] for day in sorted(actions)]})
    return {symbol: len(actions) for symbol, actions in results.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path)
    parser.add_argument("--market", type=Path, default=PROJECT / "data" / "factor_research" / "market")
    args = parser.parse_args()
    print(prepare(args.inputs, args.market))
