"""Registered, close-to-next-open allocation rules for the research workbench."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from math import isfinite, sqrt
from statistics import pstdev, stdev

import pandas as pd

from backend.core import BacktestConfig, BacktestEngine, Strategy, StrategyRegistry
from backend.core.strategy import TargetWeights
from ..factors.research_data import asset_type, validate_symbols
from . import cash_rebalance
from .strategy_conditions import run_conditions
from .factor_execution import metrics, new_account, queue_targets, step


@dataclass(frozen=True)
class PortfolioPreset:
    label: str
    weights: dict[str, float]
    period: str = "year"
    volatility_days: int = 0
    target_volatility: float = .10
    trend_symbol: str | None = None
    trend_days: int = 252
    trend_basis: str = "momentum"
    risk_symbols: tuple[str, ...] = ()
    benchmark: str = ""
    volatility_ddof: int = 1
    monthly_contribution: int = 0
    cash_mode: str = ""
    cash_threshold: float = .05
    conditions: dict | None = None


GOLD_ETFS = frozenset({"518880", "518800", "159934", "159937", "518850", "518860"})

PRESETS = {
    "hold_300": PortfolioPreset("沪深 300 买入持有", {"510300": 1}, "once"),
    "hold_500": PortfolioPreset("中证 500 买入持有", {"510500": 1}, "once"),
    "hold_gold": PortfolioPreset("黄金 ETF 买入持有", {"518880": 1}, "once"),
    "full_300": PortfolioPreset("沪深 300 · 月度满仓对照", {"510300": 1}, "month"),
    "full_500": PortfolioPreset("中证 500 · 月度满仓对照", {"510500": 1}, "month"),
    "half_300": PortfolioPreset("沪深 300 固定半仓", {"510300": .5}, "month", benchmark="full_300"),
    "half_500": PortfolioPreset("中证 500 固定半仓", {"510500": .5}, "month", benchmark="full_500"),
    "fixed_gold": PortfolioPreset("黄金 ETF 固定 80.34%", {"518880": .80335896}, "month", benchmark="hold_gold"),
    "vol_300": PortfolioPreset("沪深 300 · 10% 目标波动", {"510300": 1}, "month", 60, benchmark="full_300"),
    "vol_500": PortfolioPreset("中证 500 · 10% 目标波动", {"510500": 1}, "month", 60, benchmark="full_500"),
    "vol_gold": PortfolioPreset("黄金 ETF · 10% 目标波动", {"518880": 1}, "month", 63,
                                benchmark="hold_gold", volatility_ddof=0),
    "trend_gold": PortfolioPreset("黄金 ETF · 200 日均线趋势（月度）", {"518880": 1}, "month",
                                  trend_symbol="518880", trend_days=200, trend_basis="sma",
                                  risk_symbols=("518880",), benchmark="hold_gold"),
    "trend_vol_gold": PortfolioPreset("黄金 ETF · 均线趋势与目标波动（月度）", {"518880": 1}, "month", 63,
                                      trend_symbol="518880", trend_days=200, trend_basis="sma",
                                      risk_symbols=("518880",), benchmark="hold_gold", volatility_ddof=0),
    "stock_bond_gold": PortfolioPreset("股债金 · 年度 60/30/10",
                                       {"510300": .6, "511010": .3, "518880": .1}, benchmark="hold_300"),
    "cash_proportional": PortfolioPreset("月投 · 固定比例买入", {"510300": .6, "511010": .3, "518880": .1},
                                         "month", monthly_contribution=1000, cash_mode="proportional"),
    "cash_underweight": PortfolioPreset("月投 · 新钱补低配", {"510300": .6, "511010": .3, "518880": .1},
                                       "month", benchmark="cash_proportional", monthly_contribution=1000,
                                       cash_mode="underweight"),
    "cash_threshold": PortfolioPreset("月投 · 补低配后按阈值卖出", {"510300": .6, "511010": .3, "518880": .1},
                                     "month", benchmark="cash_underweight", monthly_contribution=1000,
                                     cash_mode="threshold"),
    "stock_bond_gold_quarterly": PortfolioPreset("股债金 · 季度 60/30/10",
                                                 {"510300": .6, "511010": .3, "518880": .1}, "quarter",
                                                 benchmark="stock_bond_gold"),
    "dividend": PortfolioPreset("股债金 · 普通红利替换",
                                {"510300": .4, "510880": .2, "511010": .3, "518880": .1},
                                benchmark="stock_bond_gold"),
    "dividend_low_vol": PortfolioPreset("股债金 · 红利低波替换",
                                       {"510300": .4, "512890": .2, "511010": .3, "518880": .1},
                                       benchmark="stock_bond_gold"),
    "dividend_low_vol_trend": PortfolioPreset("股债金 · 红利低波与趋势过滤",
                                             {"510300": .4, "512890": .2, "511010": .3, "518880": .1},
                                             trend_symbol="510300", risk_symbols=("510300", "512890"),
                                             benchmark="stock_bond_gold"),
}


@StrategyRegistry.register("session_target_weights")
class SessionTargetWeights(Strategy):
    """Apply portfolio rules to a dated total-return panel."""

    name = "session_target_weights"
    strategy_type = "research"

    def on_data(self, data):
        raise TypeError("需要完整交易日截面")

    def configure(self, preset, market):
        self.preset = preset
        self.calendar = market.calendar
        self.days = {day: i for i, day in enumerate(self.calendar)}
        self.trend = None
        keys = set(preset.weights)
        if preset.trend_symbol:
            keys.add(preset.trend_symbol)
        returns = {}
        for symbol in sorted(keys):
            frame = market.frames[symbol]
            returns[symbol] = (frame["close"] * frame["split"] + frame["dividend"]) / frame["close"].shift() - 1
        self.returns = pd.DataFrame(returns)

    def targets(self, day, *, initial=False, full=False):
        preset = self.preset
        targets = dict(preset.weights)
        if preset.volatility_days:
            aligned = self.returns[list(targets)].loc[:day].tail(preset.volatility_days)
            if len(aligned) < preset.volatility_days or aligned.isna().any().any():
                return None
            estimator = stdev if preset.volatility_ddof else pstdev
            realized = estimator(aligned.mul(pd.Series(targets)).sum(axis=1)) * sqrt(252)
            scale = min(1, preset.target_volatility / realized) if realized > 0 else 1
            targets = {symbol: weight * scale for symbol, weight in targets.items()}
        if not preset.trend_symbol:
            return targets
        history = self.returns[preset.trend_symbol].loc[:day].tail(preset.trend_days)
        if len(history) < preset.trend_days or history.isna().any():
            return None
        if preset.trend_basis == "sma":
            index = (history + 1).cumprod()
            positive = bool(index.iloc[-1] > index.mean())
        else:
            positive = bool((history + 1).prod() > 1)
        changed = self.trend != positive
        self.trend = positive
        if not positive:
            targets.update({symbol: 0 for symbol in preset.risk_symbols})
        if initial or full:
            return targets
        if changed:
            return TargetWeights(targets, tuple(symbol for symbol in targets if symbol not in preset.risk_symbols))
        return None

    def on_session(self, session):
        day, following = session
        first = self.days[day] == self.first_index
        if first and not self.seeded:
            return self.targets(day, initial=True)
        if following is None:
            return None
        period = self.preset.period
        if period == "once":
            return None
        year_end = day.year != following.year
        month_end = (day.year, day.month) != (following.year, following.month)
        quarter_end = (day.month - 1) // 3 != (following.month - 1) // 3
        if year_end or (month_end and (period == "month" or self.preset.trend_symbol)) or (
                period == "quarter" and quarter_end):
            return self.targets(day, full=year_end or bool(self.preset.volatility_days))
        return None


def catalog():
    return [{"id": key, **asdict(preset)} for key, preset in PRESETS.items()]


def resolve(name, overrides=None):
    if name == "conditions":
        if not overrides or not overrides.get("conditions"):
            raise ValueError("请配置因子买卖条件")
        preset = PortfolioPreset("因子条件策略", {}, "month")
    elif name in PRESETS:
        preset = PRESETS[name]
    else:
        raise ValueError("策略预设不存在")
    raw = {**asdict(preset), **(overrides or {})}
    weights = raw["weights"]
    if name in ("trend_gold", "trend_vol_gold") and isinstance(weights, dict):
        symbols = [symbol for symbol, weight in weights.items() if weight]
        if len(symbols) == 1 and symbols[0] in GOLD_ETFS:
            raw["trend_symbol"] = symbols[0]
            raw["risk_symbols"] = (symbols[0],)
    if not isinstance(weights, dict):
        raise ValueError("目标仓位必须是证券代码到权重的映射")
    validate_symbols(weights)
    if any(type(weight) not in (float, int) or not isfinite(weight) or not 0 <= weight <= 1
           for weight in weights.values()) or not 0 < sum(weights.values()) <= 1 + 1e-10:
        raise ValueError("目标仓位合计应大于 0 且不超过 100%")
    days = raw["volatility_days"]
    target = raw["target_volatility"]
    trend_days = raw["trend_days"]
    if (type(days) is not int or (days != 0 and not 2 <= days <= 252)
            or type(trend_days) is not int or not 2 <= trend_days <= 504
            or not isinstance(target, (float, int)) or isinstance(target, bool) or not 0 < target <= 1
            or raw["period"] not in ("once", "month", "quarter", "year")
            or raw["trend_basis"] not in ("momentum", "sma")):
        raise ValueError("调仓周期、估计窗口或波动率目标无效")
    if raw["cash_mode"]:
        if (raw["cash_mode"] not in cash_rebalance.RULES
                or any(asset_type(symbol) != "etf" for symbol in weights)
                or type(raw["monthly_contribution"]) is not int
                or not 1 <= raw["monthly_contribution"] <= 1_000_000
                or type(raw["cash_threshold"]) not in (int, float)
                or not 0 < raw["cash_threshold"] <= 1):
            raise ValueError("月投策略仅支持场内 ETF，且月投入和卖出阈值须在有效区间")
        if sum(weights.values()) > 1:
            raise ValueError("月投目标权重合计不能超过 100%")
        raw["weights"] = {symbol: weight for symbol, weight in weights.items() if weight > 0}
    if raw["trend_symbol"] and (raw["trend_symbol"] not in weights
                                or not set(raw["risk_symbols"]) <= weights.keys()):
        raise ValueError("趋势标的与风险资产必须存在于目标仓位")
    return PortfolioPreset(**raw)


def run_portfolio(market, config, preset, days, *, account=None, frozen=None):
    """Run identical execution for historical portfolios and resumable paper portfolios."""
    if preset.conditions:
        return run_conditions(market, config, preset, days, account=account, frozen=frozen)
    if preset.cash_mode:
        result = cash_rebalance.replay(
            market, days, preset.monthly_contribution, preset.cash_mode, config, weights=preset.weights,
            initial=config["initial"], threshold=preset.cash_threshold, liquidate=False, as_account=True,
        )
        if account is not None:
            account.update(result)
            return account
        return result
    engine = BacktestEngine(BacktestConfig(initial_capital=config["initial"]))
    rule = StrategyRegistry.get("session_target_weights")()
    rule.configure(preset, market)
    engine.set_strategy(rule)
    account = account if account is not None else new_account(config["initial"])
    if not days:
        return account
    config = {**config, "retry_targets": True, "reference_sizing": True, "dated_etf_limits": True,
              "liquidation_at": False}
    index = rule.days[days[0]]
    rule.first_index = index
    rule.seeded = bool(account["last_day"])
    if rule.seeded and preset.trend_symbol:
        rule.trend = account.get("trend_state")
    if rule.seeded and index and account["pending"] is None:
        previous = market.calendar[index - 1]
        if previous.date().isoformat() == account["last_day"]:
            targets = rule.on_session((previous, days[0]))
            if targets is not None:
                queue_targets(account, account["last_day"], targets)
    if not rule.seeded and index:
        previous = market.calendar[index - 1]
        if frozen is None or previous >= pd.Timestamp(frozen):
            targets = rule.targets(previous, initial=True)
            if targets is not None:
                queue_targets(account, previous.date().isoformat(), targets)
                rule.seeded = True

    def execute(session, decide):
        if frozen is None and session[0] == days[-1]:
            account["pending"] = None
        step(account, market, session[0], config, decide)
        account["trend_state"] = rule.trend

    pairs = ((day, market.calendar[rule.days[day] + 1] if rule.days[day] + 1 < len(market.calendar) else None)
             for day in days)
    engine.run_sessions(pairs, execute)
    return account


def summary(account):
    result = metrics(account)
    result["estimated_exit_cost"] = account.get("estimated_exit_cost", 0)
    result["cost"] = round(result["cost"] + result["estimated_exit_cost"], 2)
    result["positions"] = account["positions"]
    result["pending"] = account["pending"]
    if "missing_signals" in account:
        result["missing_signals"] = account["missing_signals"]
    if "cash_summary" in account:
        result.update(account["cash_summary"])
    return result
