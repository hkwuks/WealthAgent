"""Saved factor conditions for close-to-next-open portfolio decisions."""

from __future__ import annotations

from math import isfinite
from operator import ge, gt, le, lt

from backend.core import BacktestConfig, BacktestEngine
from backend.core.strategy import TargetWeights
from ..factors.research_evaluation import PreparedFactor
from .factor_execution import new_account, step


COMPARISONS = {">": gt, ">=": ge, "<": lt, "<=": le}


def freeze_conditions(raw, resolve_factor):
    if not isinstance(raw, dict) or raw.keys() - {"buy", "sell"}:
        raise ValueError("请分别配置买入和卖出条件")
    frozen = {}
    for side in ("buy", "sell"):
        group = raw.get(side, {})
        if not isinstance(group, dict) or group.keys() - {"match", "tests"}:
            raise ValueError("条件组格式无效")
        combine, tests = group.get("match", "all"), group.get("tests", [])
        if combine not in ("all", "any") or not isinstance(tests, list) or len(tests) > 8:
            raise ValueError("每组最多八条条件，请选择全部成立或任一成立")
        clauses = []
        for test in tests:
            if not isinstance(test, dict) or test.keys() != {"factor_id", "version", "op", "threshold"}:
                raise ValueError("每条条件需要因子、版本、比较方式及阈值")
            factor_id, version, op, threshold = (test[k] for k in ("factor_id", "version", "op", "threshold"))
            if (not isinstance(factor_id, str) or not factor_id or type(version) is not int or version < 0
                    or not isinstance(op, str) or op not in COMPARISONS
                    or type(threshold) not in (int, float) or not -1e12 <= threshold <= 1e12):
                raise ValueError("因子版本、比较方式或阈值无效")
            clauses.append({**test, "factor": resolve_factor(factor_id, version)})
        frozen[side] = {"match": combine, "tests": clauses}
    if not frozen["buy"]["tests"]:
        raise ValueError("至少需要一条买入条件")
    return frozen


def _key(test):
    return test["factor_id"], test["version"]


def _matches(group, values, symbol):
    tests = group["tests"]
    if not tests:
        return False
    return (all if group["match"] == "all" else any)(
        COMPARISONS[test["op"]](values[_key(test)][symbol], test["threshold"]) for test in tests
    )


def run_conditions(market, config, preset, days, *, account=None, frozen=None, next_sessions=None):
    account = account if account is not None else new_account(config["initial"])
    if not days:
        return account
    tests = [test for group in preset.conditions.values() for test in group["tests"]]
    factors = {_key(test): test["factor"] for test in tests}
    prepared = {key: PreparedFactor(factor, market, days[-1]) for key, factor in factors.items()}
    config = {**config, "reference_sizing": True, "dated_etf_limits": True,
              "liquidation_at": False}

    session_index = {day: index for index, day in enumerate(market.calendar)}

    def decide(day):
        values = {key: factor.get(day) for key, factor in prepared.items()}
        targets, missing = {}, []
        for symbol, weight in preset.weights.items():
            if not weight:
                continue
            if any(symbol not in daily or not isfinite(daily[symbol]) for daily in values.values()):
                missing.append(symbol)
                continue
            held = account["positions"].get(symbol, 0)
            if _matches(preset.conditions["sell"], values, symbol):
                if held:
                    targets[symbol] = 0.0
            elif not held and _matches(preset.conditions["buy"], values, symbol):
                targets[symbol] = weight
        account["missing_signals"] = missing
        return TargetWeights(targets, tuple(s for s in market.symbols if s not in targets)) if targets else None

    def execute(day, compute):
        is_historical_end = frozen is None and day == days[-1]
        if preset.period == "daily":
            eligible = True
        else:
            index = session_index[day]
            following = (next_sessions[day] if next_sessions is not None else
                         market.calendar[index + 1] if index + 1 < len(market.calendar) else None)
            if following is None:
                eligible = False
            elif preset.period == "month":
                eligible = (day.year, day.month) != (following.year, following.month)
            elif preset.period == "quarter":
                eligible = (day.year, (day.month - 1) // 3) != (following.year, (following.month - 1) // 3)
            elif preset.period == "year":
                eligible = day.year != following.year
            else:
                raise ValueError("条件策略的判断周期无效")
        step(account, market, day, config, compute if not is_historical_end and eligible else None)
    BacktestEngine(BacktestConfig(initial_capital=config["initial"])).run_sessions(days, execute, decide=decide)
    return account
