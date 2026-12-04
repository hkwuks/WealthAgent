"""Resume a local zero-funded cash-flow research ledger in the application."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import sqlite3

from backend.fund_quant.backtest import cash_rebalance
from backend.fund_quant.factors.research import ResearchService
from backend.fund_quant.factors.research_data import DailyMarket


def _read_source(con):
    row = con.execute("SELECT payload FROM config WHERE id=1").fetchone()
    if row is None:
        raise ValueError("原账本缺少冻结规则")
    config = json.loads(row[0])
    if (not isinstance(config, dict) or config.get("strategy") != "new-money-rebalance-v1"
            or config.get("actual_cash") != 0 or config.get("cash_rate") != 0
            or config.get("lot") != cash_rebalance.LOT or config.get("rules") != list(cash_rebalance.RULES)):
        raise ValueError("原账本不是可接续的零投入版本")
    budgets, weights = config.get("monthly_deposits"), config.get("weights")
    if (not isinstance(budgets, list) or len(budgets) != 2
            or any(type(value) is not int or not 1 <= value <= 1_000_000 for value in budgets)
            or len(set(budgets)) != len(budgets)
            or not isinstance(weights, dict) or not weights):
        raise ValueError("原账本的两档入金或标的配置无效")
    frozen_on = date.fromisoformat(config["frozen_on"]).isoformat()
    history = []
    started = False
    for day, payload in con.execute("SELECT day, payload FROM sessions ORDER BY day"):
        record = json.loads(payload)
        if (day != date.fromisoformat(day).isoformat() or record.get("day") != day or day < frozen_on
                or type(record.get("observed")) is not bool
                or (started and not record["observed"])
                or not isinstance(record.get("bars"), dict) or record["bars"].keys() != weights.keys()
                or any(not isinstance(bar, dict) or bar.get("date") != day for bar in record["bars"].values())):
            raise ValueError(f"{day} 的原账本状态或行情无法核对")
        if not history and (day != frozen_on or record["observed"]):
            raise ValueError("原账本缺少建仓前的冻结日行情")
        started = record["observed"]
        history.append(record)
    return config, history


def import_accounts(service, origin):
    if not origin.is_file() or origin.resolve() == service.db.resolve():
        raise ValueError("请选择原有本地零投入账本")
    with closing(sqlite3.connect(origin.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        con.execute("BEGIN")
        config, history = _read_source(con)

    weights = config["weights"]
    observed = {record["day"] for record in history if record["observed"]}
    if observed:
        market = DailyMarket({s: [record["bars"][s] for record in history] for s in weights})
        days = [day for day in market.calendar if day.date().isoformat() in observed]

    def verify(budget, modes, item):
        if item["after"] != config["frozen_on"] or item["last_day"] != max(observed, default=None):
            raise ValueError("冻结日或观察游标未对齐")
        for mode, preset in modes.items():
            account = item["results"][preset]
            if not observed:
                if (account["equity"] != config["initial_per_account"] or account["positions"]
                        or account["deposits"] or account["fills"]):
                    raise ValueError("待观察账户的初始状态未对齐")
                continue
            expected = cash_rebalance.replay(
                market, days, budget, mode, config["costs"], weights=weights,
                initial=config["initial_per_account"], threshold=config["threshold"], liquidate=False,
            )
            shares = {s: account["positions"].get(s, 0) for s in weights}
            fields = ("sessions", "deposits", "equity", "profit", "fees", "slippage",
                      "available_cash", "dividend_receivables", "drawdown_pct", "latest_fills")
            if (shares != expected["holdings"] or len(account["fills"]) != expected["transactions"]
                    or any(account[field] != expected[field] for field in fields)):
                raise ValueError(f"{budget} 元档 {mode} 的持仓或观察记录未对齐")

    return service.import_cash_accounts(config, history, verify)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--database", type=Path)
    args = parser.parse_args()
    result = import_accounts(ResearchService(args.database), args.source)
    print(json.dumps([{"id": item["id"], "label": item["label"], "frozen_on": item["after"],
                       "last_day": item["last_day"], "accounts": len(item["accounts"]),
                       "actual_cash": item["actual_cash"]} for item in result], ensure_ascii=False))


if __name__ == "__main__":
    main()
